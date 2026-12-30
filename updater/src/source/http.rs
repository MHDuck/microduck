//! Shared HTTP plumbing for the network sources.
//!
//! TLS is rustls via `rustls-platform-verifier`, so certificate roots come from the
//! **OS trust store** rather than a bundled copy. That matters for a robot: roots
//! then follow Debian's security updates instead of needing a daemon release, and an
//! operator-installed CA works without a rebuild.
//!
//! Two properties everything here must have:
//!
//!  - **Bounded.** Every request has a connect timeout, and every download has a
//!    per-chunk stall timeout. A hung mirror must not hold an update open forever —
//!    but a slow one on a big artifact must not be killed by a total deadline either,
//!    which is why the timeout is per-chunk rather than overall.
//!  - **Resumable.** A dropped connection on a large artifact retries with a `Range`
//!    header instead of starting over. Robots are on domestic wifi.

use std::path::Path;
use std::time::Duration;

use futures_util::StreamExt;
use tokio::io::AsyncWriteExt;

use crate::Error;
use crate::source::ProgressSink;

/// Connect timeout. Generous enough for a slow uplink, short enough that an
/// unreachable host fails promptly.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(15);

/// Whole-request timeout for small JSON/metadata fetches.
const METADATA_TIMEOUT: Duration = Duration::from_secs(30);

/// Also bound the gap between a successful connect and the first response headers.
/// The per-chunk timer cannot run until send() has returned.
const HEADER_TIMEOUT: Duration = Duration::from_secs(60);

/// Longest gap between two chunks of a download before we call it stalled.
///
/// Deliberately not a total deadline: a legitimately slow download of a large model
/// bundle must be allowed to take as long as it takes.
const CHUNK_STALL_TIMEOUT: Duration = Duration::from_secs(60);

/// Attempts per artifact, including the first. Retries resume via `Range`.
const DOWNLOAD_ATTEMPTS: usize = 4;

/// Whether a failure is worth retrying.
///
/// A wrong repo, tag or asset name (404) will be just as wrong in half a second, so
/// retrying only delays a clear error by the whole backoff budget. Transport errors
/// and server-side faults are the opposite: domestic wifi drops connections and
/// mirrors have bad minutes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Retry {
    Worth,
    Pointless,
}

fn classify(status: reqwest::StatusCode) -> Retry {
    match status.as_u16() {
        // Timeouts and rate limits are explicitly "come back later".
        408 | 429 => Retry::Worth,
        // Everything else in 4xx is a request we got wrong; repeating it won't help.
        400..=499 => Retry::Pointless,
        500..=599 => Retry::Worth,
        _ => Retry::Worth,
    }
}

/// Cap on a metadata response. A manifest is a few hundred bytes; anything near this
/// means we are talking to the wrong thing.
const MAX_METADATA_BYTES: u64 = 1024 * 1024;

/// Absolute ceiling on an artifact download, so a wrong URL cannot fill the eMMC
/// before the hash check gets a chance to reject it.
const MAX_ARTIFACT_BYTES: u64 = 4 * 1024 * 1024 * 1024;

pub fn user_agent() -> String {
    format!("updaterd/{}", env!("CARGO_PKG_VERSION"))
}

/// Build the shared client.
pub fn client() -> Result<reqwest::Client, Error> {
    reqwest::Client::builder()
        .user_agent(user_agent())
        .connect_timeout(CONNECT_TIMEOUT)
        // Redirects are followed, but not indefinitely: a redirect loop is a
        // misconfigured mirror, not something to chase.
        .redirect(reqwest::redirect::Policy::limited(5))
        .build()
        .map_err(|e| Error::Network(format!("could not build HTTP client: {e}")))
}

/// Fetch a small resource whole (manifests, signatures, API responses).
pub async fn get_bytes(
    client: &reqwest::Client,
    url: &str,
    accept: Option<&str>,
) -> Result<Vec<u8>, Error> {
    let mut request = client.get(url).timeout(METADATA_TIMEOUT);
    if let Some(accept) = accept {
        request = request.header(reqwest::header::ACCEPT, accept);
    }

    let response = request
        .send()
        .await
        .map_err(|e| Error::Network(format!("GET {url}: {}", e.without_url())))?;

    let status = response.status();
    if !status.is_success() {
        return Err(response_failure(url, response).await);
    }

    if let Some(len) = response.content_length()
        && len > MAX_METADATA_BYTES
    {
        return Err(Error::Network(format!(
            "GET {url}: {len} bytes is implausibly large for metadata"
        )));
    }

    let bytes = response
        .bytes()
        .await
        .map_err(|e| Error::Network(format!("reading {url}: {e}")))?;

    if bytes.len() as u64 > MAX_METADATA_BYTES {
        return Err(Error::Network(format!("GET {url}: response too large")));
    }
    Ok(bytes.to_vec())
}

/// Stream a URL to `dest`, reporting progress and resuming across retries.
///
/// Returns the number of bytes written. Integrity is **not** checked here — the
/// caller verifies the hash and signature, which is the authoritative check.
/// Stream `url` to `dest`, resuming a partial file if one is there.
///
/// Optional Accept header for callers that need a specific response type.
pub async fn download_to(
    client: &reqwest::Client,
    url: &str,
    dest: &Path,
    accept: Option<&str>,
    progress: &ProgressSink,
) -> Result<u64, Error> {
    download_with_header_timeout(client, url, dest, accept, progress, HEADER_TIMEOUT).await
}

async fn download_with_header_timeout(
    client: &reqwest::Client,
    url: &str,
    dest: &Path,
    accept: Option<&str>,
    progress: &ProgressSink,
    header_timeout: Duration,
) -> Result<u64, Error> {
    let mut last_error = None;

    for attempt in 1..=DOWNLOAD_ATTEMPTS {
        // Resume from whatever a previous attempt managed to write.
        let already = std::fs::metadata(dest).map(|m| m.len()).unwrap_or(0);
        if already > 0 {
            tracing::info!(url, already, attempt, "resuming download");
        }

        match attempt_download(client, url, dest, already, accept, progress, header_timeout).await {
            Ok(total) => return Ok(total),
            Err(e) => {
                let retry = e.retry;
                tracing::warn!(url, attempt, error = %e.error, ?retry, "download attempt failed");
                let error = e.error;

                if retry == Retry::Pointless {
                    // Nothing about waiting would change the answer, and a partial
                    // file from a rejected request is only misleading.
                    let _ = std::fs::remove_file(dest);
                    return Err(error);
                }

                last_error = Some(error);
                // Brief, increasing backoff: a mirror that just dropped us is often
                // fine a moment later.
                tokio::time::sleep(Duration::from_millis(500 * attempt as u64)).await;
            }
        }
    }

    Err(last_error
        .unwrap_or_else(|| Error::Network(format!("{url}: download failed with no error"))))
}

/// An error plus whether retrying it could help.
struct AttemptError {
    error: Error,
    retry: Retry,
}

impl AttemptError {
    /// Transport-level failures (reset, DNS, TLS, stall) are always worth a retry.
    fn transient(error: Error) -> Self {
        Self {
            error,
            retry: Retry::Worth,
        }
    }
}

async fn attempt_download(
    client: &reqwest::Client,
    url: &str,
    dest: &Path,
    resume_from: u64,
    accept: Option<&str>,
    progress: &ProgressSink,
    header_timeout: Duration,
) -> Result<u64, AttemptError> {
    let mut request = client.get(url);
    if resume_from > 0 {
        request = request.header(reqwest::header::RANGE, format!("bytes={resume_from}-"));
    }
    if let Some(accept) = accept {
        request = request.header(reqwest::header::ACCEPT, accept);
    }

    let response = tokio::time::timeout(header_timeout, request.send())
        .await
        .map_err(|_| {
            AttemptError::transient(Error::Network(format!(
                "GET {url}: no response headers within {header_timeout:?}"
            )))
        })?
        .map_err(|e| {
            AttemptError::transient(Error::Network(format!("GET {url}: {}", e.without_url())))
        })?;

    let status = response.status();
    if !status.is_success() {
        return Err(AttemptError {
            error: response_failure(url, response).await,
            retry: classify(status),
        });
    }

    // A server that ignores `Range` sends 200 with the whole body; starting over is
    // correct then, and appending would corrupt the file.
    let resuming = resume_from > 0 && status == reqwest::StatusCode::PARTIAL_CONTENT;
    let start = if resuming { resume_from } else { 0 };

    let remaining = response.content_length();
    let total = remaining.map(|r| start + r);
    if let Some(total) = total
        && total > MAX_ARTIFACT_BYTES
    {
        // A ceiling breach is a publishing mistake, not a bad minute.
        return Err(AttemptError {
            error: Error::Network(format!(
                "{url}: {total} bytes exceeds the {MAX_ARTIFACT_BYTES}-byte ceiling"
            )),
            retry: Retry::Pointless,
        });
    }

    let mut file = tokio::fs::OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(!resuming)
        .open(dest)
        .await
        .map_err(|e| {
            AttemptError::transient(Error::Io {
                path: dest.to_path_buf(),
                source: e,
            })
        })?;
    if resuming {
        file.seek(std::io::SeekFrom::Start(start))
            .await
            .map_err(|e| {
                AttemptError::transient(Error::Io {
                    path: dest.to_path_buf(),
                    source: e,
                })
            })?;
    }

    let mut written = start;
    let mut stream = response.bytes_stream();

    loop {
        // Per-chunk, so a stalled connection is caught without capping how long a
        // legitimately slow download may take.
        let next = tokio::time::timeout(CHUNK_STALL_TIMEOUT, stream.next()).await;
        let chunk = match next {
            Ok(Some(Ok(chunk))) => chunk,
            Ok(Some(Err(e))) => {
                return Err(AttemptError::transient(Error::Network(format!(
                    "reading {url}: {e}"
                ))));
            }
            Ok(None) => break,
            Err(_elapsed) => {
                return Err(AttemptError::transient(Error::Network(format!(
                    "{url}: no data for {}s; treating as stalled",
                    CHUNK_STALL_TIMEOUT.as_secs()
                ))));
            }
        };

        written += chunk.len() as u64;
        if written > MAX_ARTIFACT_BYTES {
            return Err(AttemptError {
                error: Error::Network(format!(
                    "{url}: exceeded the {MAX_ARTIFACT_BYTES}-byte ceiling mid-download"
                )),
                retry: Retry::Pointless,
            });
        }

        file.write_all(&chunk).await.map_err(|e| {
            AttemptError::transient(Error::Io {
                path: dest.to_path_buf(),
                source: e,
            })
        })?;

        // Send failures mean nobody is watching; never a reason to stop.
        let _ = progress.send((written, total));
    }

    file.flush().await.map_err(|e| {
        AttemptError::transient(Error::Io {
            path: dest.to_path_buf(),
            source: e,
        })
    })?;
    // The hash is read back from this file, so the data must actually be on disk.
    file.sync_data().await.map_err(|e| {
        AttemptError::transient(Error::Io {
            path: dest.to_path_buf(),
            source: e,
        })
    })?;

    if let Some(expected) = total
        && written != expected
    {
        // A truncated transfer: worth another go.
        return Err(AttemptError::transient(Error::Network(format!(
            "{url}: expected {expected} bytes, wrote {written}"
        ))));
    }

    Ok(written)
}

async fn response_failure(url: &str, mut response: reqwest::Response) -> Error {
    let status = response.status();
    if status == reqwest::StatusCode::FORBIDDEN {
        // Gitee reports rate limits as 403 in a small text body, without Retry-After.
        let read_hint = async {
            let mut body = Vec::new();
            while body.len() < 4096 {
                let Some(chunk) = response.chunk().await.ok().flatten() else {
                    break;
                };
                body.extend_from_slice(&chunk[..chunk.len().min(4096 - body.len())]);
            }
            String::from_utf8_lossy(&body)
                .to_ascii_lowercase()
                .contains("rate limit exceeded")
        };
        if tokio::time::timeout(METADATA_TIMEOUT, read_hint)
            .await
            .unwrap_or(false)
        {
            return Error::Network(format!(
                "GET {url}: HTTP {status} (rate limit exceeded; wait before checking again; repository visibility is not determined by this response)"
            ));
        }
    }
    Error::Network(describe_failure(url, status))
}

/// Turn a status code into something diagnosable from a support ticket.
fn describe_failure(url: &str, status: reqwest::StatusCode) -> String {
    let hint = match status.as_u16() {
        401 | 403 => " (access denied; check public repository access and API rate limits)",
        404 => " (wrong repo, tag, or asset name? repository must be public)",
        429 => " (rate-limited; retry later)",
        500..=599 => " (server-side; retry later)",
        _ => "",
    };
    format!("GET {url}: HTTP {status}{hint}")
}

use tokio::io::AsyncSeekExt;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_builds() {
        assert!(client().is_ok());
    }

    #[tokio::test]
    async fn retries_a_connection_that_never_sends_headers() {
        use axum::{Router, routing::get};
        use std::sync::atomic::{AtomicUsize, Ordering};

        let attempts = std::sync::Arc::new(AtomicUsize::new(0));
        let requests = attempts.clone();
        let app = Router::new().route(
            "/",
            get(move || {
                let attempt = requests.fetch_add(1, Ordering::Relaxed);
                async move {
                    if attempt == 0 {
                        std::future::pending::<()>().await;
                    }
                    "complete"
                }
            }),
        );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/", listener.local_addr().unwrap());
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("artifact");
        let (progress, _rx) = tokio::sync::mpsc::unbounded_channel();
        tokio::time::timeout(
            Duration::from_secs(5),
            download_with_header_timeout(
                &client().unwrap(),
                &url,
                &dest,
                None,
                &progress,
                Duration::from_millis(250),
            ),
        )
        .await
        .expect("header timeout did not fire")
        .unwrap();
        task.abort();
        assert_eq!(std::fs::read(dest).unwrap(), b"complete");
        assert_eq!(attempts.load(Ordering::Relaxed), 2);
    }

    #[test]
    fn user_agent_identifies_us() {
        assert!(user_agent().starts_with("updaterd/"));
    }

    #[test]
    fn failures_carry_a_hint() {
        let msg = describe_failure("https://gitee.com/x/y", reqwest::StatusCode::NOT_FOUND);
        assert!(
            msg.contains("wrong repo") && msg.contains("public"),
            "{msg}"
        );
        let msg = describe_failure("https://gitee.com/x/y", reqwest::StatusCode::FORBIDDEN);
        assert!(msg.contains("public"), "{msg}");
    }

    #[tokio::test]
    async fn identifies_gitee_rate_limits_without_retrying_or_exposing_response_body() {
        use axum::{Router, extract::State, http::StatusCode, routing::get};
        use std::sync::{
            Arc,
            atomic::{AtomicUsize, Ordering},
        };

        let requests = Arc::new(AtomicUsize::new(0));
        let app = Router::new()
            .route(
                "/limited",
                get(|State(requests): State<Arc<AtomicUsize>>| async move {
                    requests.fetch_add(1, Ordering::SeqCst);
                    (
                        StatusCode::FORBIDDEN,
                        "403 Forbidden (Rate Limit Exceeded)\nprivate server detail",
                    )
                }),
            )
            .route(
                "/denied",
                get(|| async { (StatusCode::FORBIDDEN, "permission denied") }),
            )
            .with_state(Arc::clone(&requests));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let task = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let client = client().unwrap();
        let url = format!("http://{address}/limited");
        let metadata = get_bytes(&client, &url, None)
            .await
            .unwrap_err()
            .to_string();
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("artifact");
        let (progress, _rx) = tokio::sync::mpsc::unbounded_channel();
        let artifact = download_to(&client, &url, &dest, None, &progress)
            .await
            .unwrap_err()
            .to_string();
        for message in [metadata, artifact] {
            assert!(message.contains("rate limit exceeded"), "{message}");
            assert!(message.contains("wait before checking again"), "{message}");
            assert!(!message.contains("private server detail"));
        }
        assert_eq!(requests.load(Ordering::SeqCst), 2);
        assert!(!dest.exists());
        let denied = get_bytes(&client, &format!("http://{address}/denied"), None)
            .await
            .unwrap_err()
            .to_string();
        assert!(denied.contains("access denied"), "{denied}");
        assert!(!denied.contains("rate limit exceeded"), "{denied}");
        task.abort();
    }
}
