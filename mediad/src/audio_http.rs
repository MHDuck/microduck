//! Bounded file management for the APP's existing 8080 connection. Playback still uses robot.audio
//! on the control channel; these handlers never connect to robotd or touch any servo.

use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::body::to_bytes;
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get};
use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use serde::Deserialize;
use serde_json::{Value, json};
use sounds::audio_library::{Library, MAX_AUDIO_BYTES};

const BODY_LIMIT: usize = MAX_AUDIO_BYTES.div_ceil(3) * 4 + 8192;

#[derive(Clone)]
struct AudioState {
    library: Library,
    uploads: Arc<tokio::sync::Semaphore>,
}

pub fn router(library: Library) -> Router {
    Router::new()
        .route("/api/audio", get(list).post(upload))
        .route("/api/audio/{id}", delete(remove))
        .route("/api/audio/overrides/{tag}", delete(restore))
        .with_state(AudioState {
            library,
            uploads: Arc::new(tokio::sync::Semaphore::new(2)),
        })
}

type ApiResult = Result<Response, ApiError>;

struct ApiError(StatusCode, String);

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        json_response(self.0, json!({"error": self.1}))
    }
}

fn json_response(status: StatusCode, value: Value) -> Response {
    (
        status,
        [
            (header::CONTENT_TYPE, "application/json; charset=utf-8"),
            (header::CACHE_CONTROL, "no-store"),
        ],
        value.to_string(),
    )
        .into_response()
}

fn bad(error: impl std::fmt::Display) -> ApiError {
    ApiError(StatusCode::BAD_REQUEST, error.to_string())
}

fn add_listing(mut response: Value, library: &Library) -> Value {
    match library.list() {
        Ok(listing) => response["audio"] = json!(listing),
        Err(error) => {
            // The mutation already committed. Do not claim a failed upload or imply the old
            // sound survived merely because a subsequent read encountered an I/O error.
            tracing::warn!(%error, "audio saved but listing refresh failed");
            response["warning"] = json!("音频更改已保存，列表暂时无法刷新，请重试刷新。");
        }
    }
    response
}

async fn worker<T: Send + 'static>(
    work: impl FnOnce() -> anyhow::Result<T> + Send + 'static,
) -> Result<T, ApiError> {
    tokio::task::spawn_blocking(work)
        .await
        .map_err(|_| ApiError(StatusCode::INTERNAL_SERVER_ERROR, "音频文件操作失败".into()))?
        .map_err(bad)
}

async fn list(State(state): State<AudioState>) -> ApiResult {
    let listing = worker(move || state.library.list()).await?;
    Ok(json_response(StatusCode::OK, json!(listing)))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Upload {
    name: String,
    data_base64: String,
    replace_id: Option<String>,
    tag: Option<String>,
}

/// Native HTTP requests have no Origin. Browser mutations must originate from this daemon and
/// use JSON, so a form or another website cannot replace files on a robot in the visitor's LAN.
fn allow_mutation(headers: &HeaderMap) -> Result<(), ApiError> {
    if let Some(site) = headers.get("sec-fetch-site") {
        let site = site.to_str().map_err(bad)?;
        if site != "same-origin" && site != "none" {
            return Err(ApiError(
                StatusCode::FORBIDDEN,
                "拒绝跨站音频修改请求".into(),
            ));
        }
    }
    if let Some(origin) = headers.get(header::ORIGIN) {
        let origin = origin.to_str().map_err(bad)?;
        let host = headers
            .get(header::HOST)
            .and_then(|value| value.to_str().ok())
            .unwrap_or("");
        if host.is_empty()
            || (origin != format!("http://{host}") && origin != format!("https://{host}"))
        {
            return Err(ApiError(
                StatusCode::FORBIDDEN,
                "拒绝跨站音频修改请求".into(),
            ));
        }
    }
    Ok(())
}

async fn upload(State(state): State<AudioState>, request: Request) -> ApiResult {
    allow_mutation(request.headers())?;
    if request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|value| value.to_str().ok())
        .is_none_or(|value| value.split(';').next().unwrap_or("").trim() != "application/json")
    {
        return Err(ApiError(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            "上传须使用 application/json".into(),
        ));
    }
    if request
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<usize>().ok())
        .is_some_and(|length| length > BODY_LIMIT)
    {
        return Err(ApiError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "上传文件过大".into(),
        ));
    }
    let permit = state.uploads.clone().try_acquire_owned().map_err(|_| {
        ApiError(
            StatusCode::TOO_MANY_REQUESTS,
            "音频上传忙，请稍后重试".into(),
        )
    })?;
    let bytes = tokio::time::timeout(
        Duration::from_secs(30),
        to_bytes(request.into_body(), BODY_LIMIT),
    )
    .await
    .map_err(|_| ApiError(StatusCode::REQUEST_TIMEOUT, "音频上传超时".into()))?
    .map_err(|_| {
        ApiError(
            StatusCode::PAYLOAD_TOO_LARGE,
            "上传文件为空、过大或已中断".into(),
        )
    })?;
    let response = worker(move || {
        let _permit = permit;
        let upload: Upload = serde_json::from_slice(&bytes)?;
        anyhow::ensure!(
            upload.data_base64.len() <= MAX_AUDIO_BYTES.div_ceil(3) * 4,
            "上传文件过大"
        );
        let data = STANDARD.decode(upload.data_base64)?;
        let item = state.library.upload(
            &upload.name,
            &data,
            upload.replace_id.as_deref(),
            upload.tag.as_deref(),
        )?;
        Ok(add_listing(json!({"item": item}), &state.library))
    })
    .await?;
    Ok(json_response(StatusCode::OK, response))
}

async fn remove(
    State(state): State<AudioState>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> ApiResult {
    allow_mutation(&headers)?;
    let response = worker(move || {
        state.library.delete(&id)?;
        Ok(add_listing(json!({"ok": true}), &state.library))
    })
    .await?;
    Ok(json_response(StatusCode::OK, response))
}

async fn restore(
    State(state): State<AudioState>,
    Path(tag): Path<String>,
    headers: HeaderMap,
) -> ApiResult {
    allow_mutation(&headers)?;
    let response = worker(move || {
        state.library.restore(&tag)?;
        Ok(add_listing(json!({"ok": true}), &state.library))
    })
    .await?;
    Ok(json_response(StatusCode::OK, response))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    async fn request(
        address: std::net::SocketAddr,
        method: &str,
        path: &str,
        headers: &str,
        body: &str,
    ) -> (u16, Value) {
        let mut stream = tokio::net::TcpStream::connect(address).await.unwrap();
        let request = format!(
            "{method} {path} HTTP/1.1\r\nHost: robot:8080\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n{body}",
            body.len()
        );
        stream.write_all(request.as_bytes()).await.unwrap();
        let mut response = String::new();
        stream.read_to_string(&mut response).await.unwrap();
        let (head, body) = response.split_once("\r\n\r\n").unwrap();
        let status = head.split_whitespace().nth(1).unwrap().parse().unwrap();
        (status, serde_json::from_str(body).unwrap())
    }

    fn encoded_wav() -> String {
        // Eight mono PCM16 frames at 8 kHz.
        let mut bytes = b"RIFF\x34\0\0\0WAVEfmt \x10\0\0\0\x01\0\x01\0\x40\x1f\0\0\x80\x3e\0\0\x02\0\x10\0data\x10\0\0\0".to_vec();
        bytes.extend([0; 16]);
        STANDARD.encode(bytes)
    }

    #[tokio::test]
    async fn manages_custom_files_and_overrides_over_http_without_robotd() {
        let dir = tempfile::tempdir().unwrap();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let library = Library::new(dir.path());
        let task = tokio::spawn(async move {
            axum::serve(listener, router(library)).await.unwrap();
        });
        let headers = "Content-Type: application/json\r\n";
        let (status, empty) = request(address, "GET", "/api/audio", "", "").await;
        assert_eq!(status, 200);
        assert_eq!(empty["uploads"], true);
        let body = json!({"name":"first.wav","data_base64":encoded_wav()}).to_string();
        let (status, saved) = request(address, "POST", "/api/audio", headers, &body).await;
        assert_eq!(status, 200, "{saved}");
        let id = saved["item"]["id"].as_str().unwrap();
        let body =
            json!({"name":"second.wav","replace_id":id,"data_base64":encoded_wav()}).to_string();
        let (status, saved) = request(address, "POST", "/api/audio", headers, &body).await;
        assert_eq!(status, 200, "{saved}");
        assert_eq!(saved["item"]["id"], id);
        let broken = json!({"name":"bad.wav","replace_id":id,"data_base64":"AA=="}).to_string();
        assert_eq!(
            request(address, "POST", "/api/audio", headers, &broken)
                .await
                .0,
            400
        );
        assert_eq!(
            request(address, "GET", "/api/audio", "", "").await.1["items"][0]["name"],
            "second.wav"
        );
        let body =
            json!({"name":"hello.wav","tag":"greet","data_base64":encoded_wav()}).to_string();
        assert_eq!(
            request(address, "POST", "/api/audio", headers, &body)
                .await
                .0,
            200
        );
        assert_eq!(
            request(address, "GET", "/api/audio", "", "").await.1["overrides"]["greet"]["name"],
            "hello.wav"
        );
        assert_eq!(
            request(address, "DELETE", "/api/audio/overrides/greet", "", "")
                .await
                .0,
            200
        );
        assert_eq!(
            request(address, "DELETE", &format!("/api/audio/{id}"), "", "")
                .await
                .0,
            200
        );
        assert!(
            request(address, "GET", "/api/audio", "", "").await.1["items"]
                .as_array()
                .unwrap()
                .is_empty()
        );
        task.abort();
    }

    #[tokio::test]
    async fn rejects_cross_origin_and_non_json_before_mutating() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let task = tokio::spawn(async move {
            axum::serve(listener, router(library)).await.unwrap();
        });
        let body = json!({"name":"a.wav","data_base64":encoded_wav()}).to_string();
        assert_eq!(
            request(
                address,
                "POST",
                "/api/audio",
                "Content-Type: application/json\r\nOrigin: https://unrelated.example\r\n",
                &body
            )
            .await
            .0,
            403
        );
        assert_eq!(
            request(
                address,
                "POST",
                "/api/audio",
                "Content-Type: text/plain\r\n",
                &body
            )
            .await
            .0,
            415
        );
        assert_eq!(
            request(
                address,
                "DELETE",
                "/api/audio/overrides/greet",
                "Sec-Fetch-Site: cross-site\r\n",
                ""
            )
            .await
            .0,
            403
        );
        assert!(!dir.path().join("index.json").exists());
        task.abort();
    }

    #[tokio::test]
    async fn rejects_declared_oversize_before_receiving_body() {
        let dir = tempfile::tempdir().unwrap();
        let library = Library::new(dir.path());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let task = tokio::spawn(async move {
            axum::serve(listener, router(library)).await.unwrap();
        });
        let mut stream = tokio::net::TcpStream::connect(address).await.unwrap();
        stream.write_all(format!("POST /api/audio HTTP/1.1\r\nHost: robot\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n", BODY_LIMIT + 1).as_bytes()).await.unwrap();
        let mut response = String::new();
        tokio::time::timeout(Duration::from_secs(2), stream.read_to_string(&mut response))
            .await
            .unwrap()
            .unwrap();
        assert!(response.starts_with("HTTP/1.1 413"), "{response}");
        assert!(!dir.path().join("index.json").exists());
        task.abort();
    }
}
