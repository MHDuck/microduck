//! Local-only model maintenance. mediad supplies a bounded JSON body after the
//! READY handshake; PINs and model bytes never pass through the generic RPC logger.
use std::collections::VecDeque;
use std::io::{self, Read, Write};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use duck_ipc_proto::Request;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::unix::UCred;
use tokio::sync::Semaphore;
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
            failed_pins: Mutex::new(VecDeque::new()),
        }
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
        let Ok(permit) = self.permit.clone().try_acquire_owned() else {
            return Ok(error(409, "模型维护正在进行"));
        };
        writer.write_all(b"READY\n").await?;
        writer.flush().await?;
        let mut body = vec![0; header.length];
        match timeout(Duration::from_secs(30), reader.read_exact(&mut body)).await {
            Ok(Ok(_)) => {}
            Ok(Err(_)) => return Ok(error(400, "模型请求数据不完整")),
            Err(_) => return Ok(error(408, "接收模型请求超时")),
        }

        // The worker owns the permit until Python exits. A disconnected client or an
        // expired reply deadline must never cancel a stopped-robot transaction.
        let work = tokio::task::spawn_blocking(move || {
            let _permit = permit;
            run_worker(&header.op, &body)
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

fn run_worker(op: &str, body: &[u8]) -> io::Result<Value> {
    let mut child = Command::new("/usr/bin/python3")
        .args(["-I", "-B", "-c", SCRIPT, "--model-request", op])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let result = (|| {
        child.stdin.take().unwrap().write_all(body)?;
        let mut output = Vec::new();
        child
            .stdout
            .take()
            .unwrap()
            .take(RESPONSE_LIMIT as u64 + 1)
            .read_to_end(&mut output)?;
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
        Ok(result)
    })();
    if !child.wait()?.success() {
        return Err(io::Error::other("model worker exited unsuccessfully"));
    }
    result
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;

    #[test]
    fn bundled_worker_rejects_malformed_json_without_accessing_model_files() {
        // Parsing happens before opening any board paths. Exercise the exact embedded
        // program, exec flags, stdin and stdout used on the board.
        let reply = run_worker("list", b"not JSON").unwrap();
        assert_eq!(reply["status"], 400);
        assert_eq!(reply["body"]["ok"], false);
    }
}
