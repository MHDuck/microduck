//! Local-only model maintenance. mediad supplies a bounded JSON body after the
//! READY handshake; PINs and model bytes never pass through the generic RPC logger.
use std::collections::VecDeque;
use std::io;
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use duck_ipc_proto::Request;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::unix::UCred;
use tokio::process::Command;
use tokio::sync::{Mutex as AsyncMutex, OwnedSemaphorePermit, Semaphore};
use tokio::time::timeout;

use super::Service;

const SCRIPT: &str = include_str!("../../APP/board/duck_app_server.py");
// Linux limits each exec argument to 32 pages (128 KiB on the smallest board page size).
const _: () = assert!(SCRIPT.len() < 128 * 1024);
const UPLOAD_LIMIT: usize = 32 * 1024 * 1024 * 4 / 3 + 65536;
const RESPONSE_LIMIT: usize = 2 * 1024 * 1024;
const PIN_WINDOW: Duration = Duration::from_secs(60);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Header {
    op: String,
    length: usize,
    pin: Option<String>,
}

pub(super) struct ModelRequests {
    mediad_uid: Option<u32>,
    permit: Arc<Semaphore>,
    admission: AsyncMutex<(String, Instant)>,
    stopping: AtomicBool,
    failed_pins: Mutex<VecDeque<Instant>>,
}

fn error(status: u16, message: &str) -> Value {
    json!({"status":status, "body":{"ok":false, "error":message}})
}

pub(super) async fn write_reply(
    writer: &mut (impl AsyncWrite + Unpin),
    id: Option<duck_ipc_proto::Id>,
    result: Value,
) -> io::Result<()> {
    let mut line = serde_json::to_vec(&duck_ipc_proto::Response::ok(id.clone(), &result))?;
    if line.len() >= RESPONSE_LIMIT {
        line = serde_json::to_vec(&duck_ipc_proto::Response::ok(
            id,
            &error(502, "模型库响应过大，请检查板端状态"),
        ))?;
    }
    line.push(b'\n');
    timeout(Duration::from_secs(10), writer.write_all(&line)).await?
}

impl ModelRequests {
    pub(super) fn new(mediad_uid: Option<u32>) -> Self {
        Self {
            mediad_uid,
            permit: Arc::new(Semaphore::new(1)),
            admission: AsyncMutex::new((String::new(), Instant::now())),
            stopping: AtomicBool::new(false),
            failed_pins: Mutex::new(VecDeque::new()),
        }
    }

    // The IPC listener may have gone away while a detached worker owns a
    // stopped robotd. Keep the runtime alive until it finishes or rolls back.
    pub(super) async fn drain(&self) -> bool {
        self.stopping.store(true, Ordering::Release);
        // Worker deadline 220 s plus 3 s for kill, systemd TimeoutStopSec 240 s.
        matches!(
            timeout(Duration::from_secs(228), self.permit.acquire()).await,
            Ok(Ok(_))
        )
    }

    async fn admit(&self, op: &str) -> Result<OwnedSemaphorePermit, Value> {
        // Allow one waiter behind a list query. Never queue a second mutation
        // behind a write: it might execute after the operator left the screen.
        let mut active = self
            .admission
            .try_lock()
            .map_err(|_| error(409, "模型库正在处理排队请求，请稍后刷新"))?;
        let permit = match self.permit.clone().try_acquire_owned() {
            Ok(permit) => permit,
            Err(_) if active.0 == "list" => {
                // mediad allows five seconds for READY.
                timeout(Duration::from_secs(2), self.permit.clone().acquire_owned())
                    .await
                    .ok()
                    .and_then(Result::ok)
                    .ok_or_else(|| error(409, "模型库正在读取列表，请稍后刷新"))?
            }
            Err(_) => {
                let activity = match active.0.as_str() {
                    "apply" => "切换模型或恢复配置",
                    "upload" => "接收并应用模型",
                    "delete" => "删除模型",
                    _ => "处理其他请求",
                };
                let seconds = active.1.elapsed().as_secs();
                return Err(error(
                    409,
                    &format!("模型库正在{activity}，已用 {seconds} 秒。请稍后刷新，无需重复提交"),
                ));
            }
        };
        if self.stopping.load(Ordering::Acquire) {
            return Err(error(503, "配置服务正在停止"));
        }
        *active = (op.to_owned(), Instant::now());
        Ok(permit)
    }

    fn authorize(
        &self,
        service: &Service,
        peer: Option<&UCred>,
        header: &Header,
    ) -> Result<(), Value> {
        let allowed = peer.is_some_and(|peer| {
            let uid = peer.uid();
            uid == 0 || uid == service.policy.owner_uid || Some(uid) == self.mediad_uid
        });
        if !allowed {
            return Err(error(403, "此进程无权调用模型管理"));
        }
        let limit = match header.op.as_str() {
            "upload" => UPLOAD_LIMIT,
            "list" | "apply" | "delete" => 8192,
            _ => return Err(error(400, "未知模型操作")),
        };
        if header.length > limit {
            return Err(error(413, "模型请求超出大小限制"));
        }
        if header.op == "list" {
            return Ok(());
        }

        let mut failures = self
            .failed_pins
            .lock()
            .expect("model PIN rate limiter poisoned");
        let now = Instant::now();
        failures.retain(|when| now.duration_since(*when) < PIN_WINDOW);
        if failures.len() >= 5 {
            return Err(error(429, "服务 PIN 错误次数过多，请稍后重试"));
        }
        let pin = service
            .store
            .checked_pairing_pin()
            .map_err(|_| error(503, "无法读取主板配对 PIN"))?;
        let input = header.pin.as_deref().unwrap_or_default().as_bytes();
        if input.len() != 6 || !input.iter().all(u8::is_ascii_digit) || input != pin.as_bytes() {
            failures.push_back(now);
            return Err(error(401, "服务 PIN 不正确"));
        }
        Ok(())
    }

    pub(super) async fn receive(
        &self,
        service: &Service,
        peer: Option<&UCred>,
        request: &Request,
        reader: &mut (impl AsyncRead + Unpin),
        writer: &mut (impl AsyncWrite + Unpin),
    ) -> io::Result<Value> {
        if request.jsonrpc != duck_ipc_proto::JSONRPC_VERSION {
            return Ok(error(400, "无效的模型请求版本"));
        }
        let Ok(header) =
            serde_json::from_value::<Header>(request.params.clone().unwrap_or_default())
        else {
            return Ok(error(400, "无效的模型请求参数"));
        };
        if let Err(refusal) = self.authorize(service, peer, &header) {
            return Ok(refusal);
        }
        let permit = match self.admit(&header.op).await {
            Ok(permit) => permit,
            Err(refusal) => return Ok(refusal),
        };
        timeout(Duration::from_secs(5), async {
            writer.write_all(b"READY\n").await?;
            writer.flush().await
        })
        .await??;
        let mut body = vec![0; header.length];
        let seconds = if header.op == "upload" { 30 } else { 5 };
        match timeout(Duration::from_secs(seconds), reader.read_exact(&mut body)).await {
            Ok(Ok(_)) => {}
            Ok(Err(_)) => return Ok(error(400, "模型请求数据不完整")),
            Err(_) => return Ok(error(408, "接收模型请求超时")),
        }

        if self.stopping.load(Ordering::Acquire) {
            return Ok(error(503, "配置服务正在停止"));
        }
        // The worker owns the permit until Python exits. A disconnected client or an
        // expired reply deadline must never cancel a stopped-robot transaction.
        let work = tokio::spawn(async move {
            let _permit = permit;
            run_worker(&header.op, &body).await
        });
        Ok(match timeout(Duration::from_secs(180), work).await {
            Ok(Ok(Ok(result))) => result,
            Ok(Ok(Err(err))) => {
                tracing::error!(error = %err, "model worker failed");
                error(502, "板端模型管理执行失败，请检查 configd 日志与模型状态")
            }
            Ok(Err(_)) => error(502, "板端模型管理进程异常"),
            Err(_) => error(504, "等待模型处理结果超时，请刷新状态确认"),
        })
    }
}

async fn run_worker(op: &str, body: &[u8]) -> io::Result<Value> {
    // A stuck child must not own the only permit forever. Give rollback longer
    // than the client's 180 s reply deadline, within systemd's 240 s stop budget.
    let seconds = match op {
        "apply" | "upload" => 220,
        "list" => 12,
        _ => 25,
    };
    run_script(SCRIPT, op, body, Duration::from_secs(seconds)).await
}

async fn run_script(script: &str, op: &str, body: &[u8], limit: Duration) -> io::Result<Value> {
    let mut child = Command::new("/usr/bin/python3")
        .args(["-I", "-B", "-c", script, "--model-request", op])
        .kill_on_drop(true)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let result = timeout(limit, async {
        child.stdin.take().unwrap().write_all(body).await?;
        let mut output = Vec::new();
        child
            .stdout
            .take()
            .unwrap()
            .take(RESPONSE_LIMIT as u64 + 1)
            .read_to_end(&mut output)
            .await?;
        if output.len() > RESPONSE_LIMIT {
            return Err(io::Error::other("model reply exceeded size limit"));
        }
        let result: Value = serde_json::from_slice(&output)?;
        if !result["body"].is_object()
            || !result["status"]
                .as_u64()
                .is_some_and(|s| (200..=599).contains(&s))
        {
            return Err(io::Error::other("invalid model worker reply"));
        }
        if !child.wait().await?.success() {
            return Err(io::Error::other("model worker exited unsuccessfully"));
        }
        Ok(result)
    })
    .await;
    // A pipe error or an oversized reply can also leave a child blocked on I/O.
    if !matches!(result, Ok(Ok(_))) {
        let _ = timeout(Duration::from_secs(3), child.kill()).await;
    }
    result.map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "model worker deadline exceeded"))?
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;

    #[tokio::test]
    async fn settings_refresh_allows_one_waiter_and_never_replays_writes() {
        let requests = ModelRequests::new(None);
        let list = requests.admit("list").await.unwrap();
        let mut waiting = Box::pin(requests.admit("apply"));
        let short = Duration::from_millis(15);
        assert!(timeout(short, &mut waiting).await.is_err());
        assert_eq!(requests.admit("delete").await.unwrap_err()["status"], 409);
        drop(list);
        let apply = timeout(Duration::from_secs(1), waiting)
            .await
            .unwrap()
            .unwrap();
        for op in ["list", "apply", "upload", "delete"] {
            let busy = requests.admit(op).await.unwrap_err();
            assert_eq!(busy["status"], 409);
            assert!(busy["body"]["error"].as_str().unwrap().contains("切换模型"));
        }
        drop(apply);
        let upload = requests.admit("upload").await.unwrap();
        let busy = requests.admit("apply").await.unwrap_err();
        assert!(busy["body"]["error"].as_str().unwrap().contains("应用模型"));
        drop(upload);
        assert!(requests.drain().await);
        assert_eq!(requests.admit("list").await.unwrap_err()["status"], 503);
    }

    #[tokio::test]
    async fn abandoned_waiter_cannot_delay_another_request() {
        let requests = ModelRequests::new(None);
        let list = requests.admit("list").await.unwrap();
        assert!(
            timeout(Duration::from_millis(10), requests.admit("apply"))
                .await
                .is_err()
        );
        drop(list);
        assert!(requests.admit("list").await.is_ok());
    }

    #[tokio::test]
    async fn shutdown_waits_for_detached_transaction() {
        let requests = ModelRequests::new(None);
        let permit = requests.permit.clone().try_acquire_owned().unwrap();
        let (finish, wait) = tokio::sync::oneshot::channel();
        tokio::spawn(async move {
            let _permit = permit;
            wait.await.unwrap();
        });
        let mut drain = Box::pin(requests.drain());
        assert!(
            timeout(Duration::from_millis(20), &mut drain)
                .await
                .is_err()
        );
        assert!(requests.stopping.load(Ordering::Acquire));
        finish.send(()).unwrap();
        assert!(timeout(Duration::from_secs(2), drain).await.unwrap());
    }

    #[tokio::test]
    async fn stalled_worker_times_out_and_releases_permit() {
        let requests = ModelRequests::new(None);
        let permit = requests.permit.clone().try_acquire_owned().unwrap();
        let work = tokio::spawn(async move {
            let _permit = permit;
            run_script(
                "import time; time.sleep(30)",
                "list",
                b"{}",
                Duration::from_millis(120),
            )
            .await
        });
        let error = timeout(Duration::from_secs(5), work)
            .await
            .unwrap()
            .unwrap()
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(requests.permit.try_acquire().is_ok());
    }

    #[tokio::test]
    async fn bundled_worker_rejects_malformed_json_without_accessing_model_files() {
        // Parsing happens before opening any board paths. Exercise the exact embedded
        // program, exec flags, stdin and stdout used on the board.
        let reply = run_worker("list", b"not JSON").await.unwrap();
        assert_eq!(reply["status"], 400);
        assert_eq!(reply["body"]["ok"], false);
    }
}
