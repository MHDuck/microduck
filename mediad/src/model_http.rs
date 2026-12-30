//! Model uploads use one bounded, dedicated connection to configd. The web process never writes
//! robotd.toml, changes inode flags, or runs systemctl.

use std::{path::PathBuf, sync::Arc, time::Duration};

use axum::Router;
use axum::body::Body;
use axum::extract::{Path, Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::routing::{delete, get, post};
use futures_util::StreamExt;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;
use tokio::sync::Semaphore;
use tokio::time::timeout;

use crate::web_api::{ApiError, ApiResult, allow_mutation, bad, json_response};

// Android streams a 32 MiB ONNX as base64 JSON with a known Content-Length.
const UPLOAD_LIMIT: usize = (32 * 1024 * 1024 * 4 / 3) + 65536;
const COMMAND_LIMIT: usize = 8192;
const REPLY_LIMIT: usize = 2 * 1024 * 1024;

#[derive(Clone)]
struct Gateway {
    socket: PathBuf,
    requests: Arc<Semaphore>,
}

pub(crate) fn router(socket: PathBuf) -> Router {
    Router::new()
        .route("/api/models", get(list).post(upload))
        .route("/api/models/apply", post(apply))
        .route("/api/models/{id}", delete(remove))
        .with_state(Gateway {
            socket,
            requests: Arc::new(Semaphore::new(4)),
        })
}

async fn list(State(state): State<Gateway>) -> ApiResult {
    state.forward("list", None, 2, Body::from("{}")).await
}

async fn upload(State(state): State<Gateway>, req: Request) -> ApiResult {
    state.post("upload", UPLOAD_LIMIT, req).await
}

async fn apply(State(state): State<Gateway>, req: Request) -> ApiResult {
    state.post("apply", COMMAND_LIMIT, req).await
}

async fn remove(
    State(state): State<Gateway>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> ApiResult {
    let pin = mutation_pin(&headers)?;
    if id.len() != 24
        || !id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    {
        return Err(bad("模型标识无效"));
    }
    let body = json!({"id": id}).to_string();
    state
        .forward("delete", Some(pin), body.len(), Body::from(body))
        .await
}

fn mutation_pin(headers: &HeaderMap) -> Result<&str, ApiError> {
    allow_mutation(headers)?;
    headers
        .get("x-duck-pin")
        .and_then(|h| h.to_str().ok())
        .filter(|v| v.len() == 6 && v.bytes().all(|b| b.is_ascii_digit()))
        .ok_or_else(|| ApiError(StatusCode::UNAUTHORIZED, "模型管理需要六位鸭子 PIN".into()))
}

fn gateway_error(error: impl std::fmt::Display) -> ApiError {
    ApiError(
        StatusCode::BAD_GATEWAY,
        format!("模型服务通信失败：{error}"),
    )
}

fn timed_out(_: tokio::time::error::Elapsed) -> ApiError {
    ApiError(
        StatusCode::GATEWAY_TIMEOUT,
        "模型请求超时，请刷新模型状态后再操作".into(),
    )
}

async fn read_line(stream: &mut BufReader<UnixStream>) -> Result<Vec<u8>, ApiError> {
    let mut line = Vec::new();
    stream
        .take(REPLY_LIMIT as u64 + 1)
        .read_until(b'\n', &mut line)
        .await
        .map_err(gateway_error)?;
    if line.len() > REPLY_LIMIT || line.pop() != Some(b'\n') {
        return Err(gateway_error("configd 应答不完整或过大"));
    }
    Ok(line)
}

#[derive(Deserialize)]
struct ModelReply {
    status: u16,
    body: Value,
}

fn reply(line: &[u8]) -> ApiResult {
    let value: Value = serde_json::from_slice(line).map_err(gateway_error)?;
    if value["id"] != 1 || value["jsonrpc"] != "2.0" {
        return Err(gateway_error("configd 应答标识不匹配"));
    }
    if value.pointer("/error/code").and_then(Value::as_i64) == Some(-32601) {
        return Err(ApiError(
            StatusCode::NOT_IMPLEMENTED,
            "请同步更新板端 configd 和 mediad 以使用模型管理".into(),
        ));
    }
    let ModelReply { status, body } =
        serde_json::from_value(value["result"].clone()).map_err(gateway_error)?;
    if !body.is_object() || !(status == 200 || (400..=599).contains(&status)) {
        return Err(gateway_error("configd 的模型响应无效"));
    }
    Ok(json_response(
        StatusCode::from_u16(status).map_err(gateway_error)?,
        body,
    ))
}

impl Gateway {
    async fn post(&self, op: &str, limit: usize, req: Request) -> ApiResult {
        let (parts, body) = req.into_parts();
        let pin = mutation_pin(&parts.headers)?;
        if !parts
            .headers
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .is_some_and(|v| {
                v.split(';')
                    .next()
                    .unwrap_or("")
                    .trim()
                    .eq_ignore_ascii_case("application/json")
            })
        {
            return Err(ApiError(
                StatusCode::UNSUPPORTED_MEDIA_TYPE,
                "模型请求须使用 application/json".into(),
            ));
        }
        let length = parts
            .headers
            .get(header::CONTENT_LENGTH)
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<usize>().ok())
            .ok_or_else(|| ApiError(StatusCode::LENGTH_REQUIRED, "缺少模型请求长度".into()))?;
        if length == 0 || length > limit {
            return Err(ApiError(
                StatusCode::PAYLOAD_TOO_LARGE,
                "模型请求为空或过大".into(),
            ));
        }
        self.forward(op, Some(pin), length, body).await
    }

    async fn forward(&self, op: &str, pin: Option<&str>, length: usize, body: Body) -> ApiResult {
        let _permit = self.requests.try_acquire().map_err(|_| {
            ApiError(
                StatusCode::TOO_MANY_REQUESTS,
                "模型服务忙，请稍后重试".into(),
            )
        })?;
        let mut params = json!({"op":op, "length":length});
        if let Some(pin) = pin {
            params["pin"] = json!(pin);
        }
        let header = json!({"jsonrpc":"2.0","id":1,"method":"models.request","params":params})
            .to_string()
            + "\n";
        let (mut stream, first) = timeout(Duration::from_secs(5), async {
            let mut stream = BufReader::new(
                UnixStream::connect(&self.socket)
                    .await
                    .map_err(gateway_error)?,
            );
            stream
                .get_mut()
                .write_all(header.as_bytes())
                .await
                .map_err(gateway_error)?;
            let first = read_line(&mut stream).await?;
            Ok::<_, ApiError>((stream, first))
        })
        .await
        .map_err(timed_out)??;
        // A previous configd may answer "method not found". Never feed a model body to its
        // ordinary newline-delimited RPC parser. A wrong PIN also returns before body transfer.
        if first != b"READY" {
            return reply(&first);
        }
        timeout(Duration::from_secs(60), async {
            let mut remaining = length;
            let mut chunks = body.into_data_stream();
            while let Some(chunk) = chunks.next().await {
                let chunk = chunk.map_err(bad)?;
                remaining = remaining
                    .checked_sub(chunk.len())
                    .ok_or_else(|| bad("实际模型数据超过声明长度"))?;
                stream
                    .get_mut()
                    .write_all(&chunk)
                    .await
                    .map_err(gateway_error)?;
            }
            if remaining != 0 {
                return Err(bad("模型请求被中断"));
            }
            stream.get_mut().shutdown().await.map_err(gateway_error)
        })
        .await
        .map_err(timed_out)??;
        let wait = Duration::from_secs(if matches!(op, "apply" | "upload") {
            195
        } else {
            30
        });
        reply(
            &timeout(wait, read_line(&mut stream))
                .await
                .map_err(timed_out)??,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::web_api::request;
    use tokio::net::{TcpListener, UnixListener};

    #[tokio::test]
    async fn routes_only_admitted_model_requests_to_configd() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join("configd.sock");
        let local = UnixListener::bind(&socket).unwrap();
        let http = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = http.local_addr().unwrap();
        let server = tokio::spawn(async move { axum::serve(http, router(socket)).await.unwrap() });
        const JSON: &str = "Content-Type: application/json\r\n";
        let headers = format!("{JSON}X-Duck-Pin: 001987\r\n");
        let cross_site = format!("{headers}Origin: http://elsewhere\r\n");
        assert_eq!(
            request(addr, "POST", "/api/models", JSON, "{}").await.0,
            401
        );
        assert_eq!(
            request(addr, "POST", "/api/models", &cross_site, "{}")
                .await
                .0,
            403
        );
        assert_eq!(
            request(addr, "DELETE", "/api/models/invalid", &headers, "")
                .await
                .0,
            400
        );

        const ID: &str = "0123456789abcdef01234567";
        let worker = tokio::spawn(async move {
            for (op, expected) in [
                ("list", json!({})),
                ("upload", json!({"name":"a.onnx"})),
                ("apply", json!({"rollback":true})),
                ("delete", json!({"id":ID})),
            ] {
                let mut io = BufReader::new(local.accept().await.unwrap().0);
                let header: Value =
                    serde_json::from_slice(&read_line(&mut io).await.unwrap()).unwrap();
                assert_eq!(header["method"], "models.request");
                assert_eq!(header["params"]["op"], op);
                assert_eq!(
                    header["params"]["pin"].as_str(),
                    (op != "list").then_some("001987")
                );
                io.get_mut().write_all(b"READY\n").await.unwrap();
                let mut body = vec![0; header["params"]["length"].as_u64().unwrap() as usize];
                io.read_exact(&mut body).await.unwrap();
                assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), expected);
                let res = json!({"jsonrpc":"2.0","id":1,"result":{"status":200,"body":{"models_manage":true}}});
                io.get_mut()
                    .write_all((res.to_string() + "\n").as_bytes())
                    .await
                    .unwrap();
            }
            // Old firmware only knows newline-delimited JSON-RPC. Its rejection must never be
            // followed by a request body on that connection.
            let mut io = BufReader::new(local.accept().await.unwrap().0);
            read_line(&mut io).await.unwrap();
            let error = json!({"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"method not found"}});
            io.get_mut()
                .write_all((error.to_string() + "\n").as_bytes())
                .await
                .unwrap();
            assert_eq!(io.read(&mut [0; 1]).await.unwrap(), 0);
        });
        let url = format!("/api/models/{ID}");
        for (method, path, body) in [
            ("GET", "/api/models", ""),
            ("POST", "/api/models", r#"{"name":"a.onnx"}"#),
            ("POST", "/api/models/apply", r#"{"rollback":true}"#),
            ("DELETE", &url, ""),
        ] {
            let (status, value) = request(addr, method, path, &headers, body).await;
            assert_eq!(status, 200, "{value}");
            assert_eq!(value["models_manage"], true);
        }
        assert_eq!(
            request(addr, "POST", "/api/models", &headers, "{}").await.0,
            501
        );
        worker.await.unwrap();
        server.abort();
    }
}
