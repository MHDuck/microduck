//! Read-only hardware observations, independent of video and WebRTC sessions.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use duck_ipc_proto as proto;
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixStream;

const ROBOT_TIMEOUT: Duration = Duration::from_secs(2);

#[derive(Clone)]
pub struct Diagnostics {
    camera: PathBuf,
    microphone: String,
    asound: PathBuf,
    snd: PathBuf,
    robot_socket: PathBuf,
    pipeline: Arc<Mutex<Value>>,
}

impl Diagnostics {
    pub fn new(camera: PathBuf, microphone: String) -> Self {
        Self {
            camera,
            microphone,
            asound: "/proc/asound".into(),
            snd: "/dev/snd".into(),
            robot_socket: proto::socket::ROBOT.into(),
            pipeline: Arc::new(Mutex::new(json!({"state": "starting"}))),
        }
    }

    pub fn pipeline_running(&self) {
        let mut pipeline = self.pipeline.lock().unwrap_or_else(|e| e.into_inner());
        // A bus error can arrive before start() returns; successful startup must not erase it.
        if pipeline["state"] == "starting" {
            *pipeline = json!({"state": "running"});
        }
    }

    pub fn pipeline_failed(&self, error: String) {
        *self.pipeline.lock().unwrap_or_else(|e| e.into_inner()) =
            json!({"state": "failed", "error": error});
    }

    pub async fn snapshot(&self) -> Value {
        let robot = match tokio::time::timeout(ROBOT_TIMEOUT, self.robot_health()).await {
            Ok(Ok(result)) => robot_diagnostics(result),
            Ok(Err(error)) => robot_unavailable(error),
            Err(_) => robot_unavailable("robot.health 超时，暂时无法检测机器人硬件".into()),
        };
        json!({"robot": robot, "media": self.media()})
    }

    async fn robot_health(&self) -> Result<Value, String> {
        let mut stream = UnixStream::connect(&self.robot_socket)
            .await
            .map_err(|e| format!("robotd 未运行或无法连接，暂时无法检测：{e}"))?;
        stream
            .write_all(
                b"{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"robot.health\",\"params\":{}}\n",
            )
            .await
            .map_err(|e| format!("无法读取 robot.health：{e}"))?;
        // Keep the whole socket in this future: timeout cancellation closes it without a reader task.
        const MAX_HEALTH_BYTES: u64 = 256 * 1024;
        let mut line = String::new();
        let count = BufReader::new(stream.take(MAX_HEALTH_BYTES + 1))
            .read_line(&mut line)
            .await
            .map_err(|e| format!("无法读取 robot.health：{e}"))?;
        if count == 0 || count as u64 > MAX_HEALTH_BYTES {
            return Err("robot.health 响应为空或过大，暂时无法检测".into());
        }
        let reply: Value =
            serde_json::from_str(&line).map_err(|e| format!("robot.health 响应无效：{e}"))?;
        if reply["id"] != 1 || !reply["result"].is_object() || reply.get("error").is_some() {
            return Err("robot.health 未返回有效结果，暂时无法检测".into());
        }
        Ok(reply["result"].clone())
    }

    fn media(&self) -> Value {
        let camera = present(&self.camera);
        let microphone = capture_present(&self.microphone, &self.asound, &self.snd);
        let mut diagnostics: Vec<_> = [
            device_diagnostic("camera", "摄像头", &camera),
            device_diagnostic("microphone", "麦克风采集设备", &microphone),
        ]
        .into_iter()
        .flatten()
        .collect();
        let pipeline = self
            .pipeline
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone();
        if pipeline["state"] == "failed" {
            diagnostics.push(diagnostic(
                "media_pipeline_failed",
                "error",
                "media",
                &format!(
                    "视频管线异常：{}；排除故障后重启 mediad 恢复视频",
                    pipeline["error"].as_str().unwrap_or("原因未知")
                ),
            ));
        }
        json!({
            "diagnostics": diagnostics,
            "camera": {"device": self.camera, "present": camera.as_ref().ok(),
                "note": camera.as_ref().is_ok_and(|present| *present).then_some("已识别摄像头节点；未验证实际画面")},
            "microphone": {"device": self.microphone, "present": microphone.as_ref().ok(),
                "note": microphone.as_ref().is_ok_and(|present| *present).then_some("已识别麦克风采集设备节点；未验证物理接线或实际拾音")},
            "pipeline": pipeline,
        })
    }
}

fn diagnostic(code: &str, severity: &str, device: &str, message: &str) -> Value {
    json!({"code": code, "severity": severity, "device": device, "message": message})
}

fn robot_unavailable(error: String) -> Value {
    json!({
        "available": false, "diagnostics_supported": false, "error": error,
        "diagnostics": [diagnostic("robotd_unavailable", "warning", "robotd",
            "robotd 未运行或暂时无法连接，机器人硬件状态未知")],
    })
}

fn robot_diagnostics(health: Value) -> Value {
    let findings = health.get("diagnostics").and_then(Value::as_array);
    let mut diagnostics = findings.cloned().unwrap_or_else(|| {
        vec![diagnostic(
            "robot_diagnostics_unsupported",
            "info",
            "robotd",
            "当前 robotd 未提供硬件诊断，请更新后查看；硬件状态未知",
        )]
    });
    if health["healthy"] == false {
        let reason = health["reason"]
            .as_str()
            .filter(|reason| !reason.trim().is_empty())
            .unwrap_or("控制服务报告不健康，未提供原因");
        // The phone and web console count each row as a separate fault. A startup
        // error already reported by robotd contains the ID, recovery advice and retry count.
        let already_reported = diagnostics
            .iter()
            .any(|item| item["severity"] == "error" && item["message"].as_str() == Some(reason));
        if !already_reported {
            diagnostics.push(diagnostic(
                "robot_health_unhealthy",
                "warning",
                "robotd",
                &format!("robotd 健康检查异常：{reason}"),
            ));
        }
    }
    json!({
        "available": true,
        "diagnostics_supported": findings.is_some(),
        "diagnostics": diagnostics,
    })
}

fn present(path: &Path) -> Result<bool, String> {
    match fs::metadata(path) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.to_string()),
    }
}

fn device_diagnostic(device: &str, label: &str, state: &Result<bool, String>) -> Option<Value> {
    match state {
        Ok(true) => None,
        Ok(false) => Some(diagnostic(
            &format!("{device}_missing"),
            "warning",
            device,
            &format!("未发现配置的{label}，设备未接入或驱动未枚举"),
        )),
        Err(error) => Some(diagnostic(
            &format!("{device}_unknown"),
            "info",
            device,
            &format!("暂时无法检测{label}：{error}"),
        )),
    }
}

/// Match only hardware ALSA names; aliases such as `default` need opening a PCM to resolve.
fn capture_address(device: &str) -> Option<(String, u32)> {
    let (kind, args) = device.split_once(':')?;
    if !matches!(kind, "hw" | "plughw") {
        return None;
    }
    let mut parts = args.split(',');
    let card = parts.next()?;
    let card = card.strip_prefix("CARD=").unwrap_or(card);
    if card.is_empty() {
        return None;
    }
    let pcm = parts.next().unwrap_or("0");
    let pcm = pcm.strip_prefix("DEV=").unwrap_or(pcm).parse().ok()?;
    Some((card.to_owned(), pcm))
}

fn capture_present(device: &str, asound: &Path, snd: &Path) -> Result<bool, String> {
    let (wanted_card, wanted_pcm) =
        capture_address(device).ok_or_else(|| "该 ALSA 名称无法只读解析为硬件设备".to_owned())?;
    let pcms = match fs::read_to_string(asound.join("pcm")) {
        Ok(pcms) => pcms,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.to_string()),
    };
    for line in pcms.lines() {
        let Some((address, detail)) = line.split_once(':') else {
            continue;
        };
        let Some((card, pcm)) = address.trim().split_once('-') else {
            continue;
        };
        let (Ok(card), Ok(pcm)) = (card.parse::<u32>(), pcm.parse::<u32>()) else {
            continue;
        };
        if pcm != wanted_pcm
            || !detail.split(':').any(|part| {
                part.trim()
                    .strip_prefix("capture ")
                    .and_then(|n| n.parse::<u32>().ok())
                    .is_some_and(|n| n > 0)
            })
        {
            continue;
        }
        let card_matches = if let Ok(number) = wanted_card.parse::<u32>() {
            number == card
        } else {
            match fs::read_to_string(asound.join(format!("card{card}/id"))) {
                Ok(id) => id.trim() == wanted_card,
                Err(error) => return Err(error.to_string()),
            }
        };
        if card_matches {
            return present(&snd.join(format!("pcmC{card}D{pcm}c")));
        }
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    fn fixture() -> (tempfile::TempDir, Diagnostics) {
        let dir = tempfile::tempdir().unwrap();
        let mut state =
            Diagnostics::new(dir.path().join("video0"), "plughw:CARD=duck,DEV=0".into());
        state.asound = dir.path().join("asound");
        state.snd = dir.path().join("snd");
        state.robot_socket = dir.path().join("robotd.sock");
        fs::create_dir_all(state.asound.join("card1")).unwrap();
        fs::create_dir_all(&state.snd).unwrap();
        fs::write(state.asound.join("card1/id"), "duck\n").unwrap();
        (dir, state)
    }

    #[test]
    fn missing_devices_recover_without_starting_capture() {
        let (_dir, state) = fixture();
        let missing = state.media();
        assert_eq!(missing["camera"]["present"], false);
        assert_eq!(missing["microphone"]["present"], false);
        fs::write(&state.camera, "").unwrap();
        fs::write(
            state.asound.join("pcm"),
            "01-00: duck : playback 1 : capture 1\n",
        )
        .unwrap();
        fs::write(state.snd.join("pcmC1D0c"), "").unwrap();
        let found = state.media();
        assert_eq!(found["camera"]["present"], true);
        assert_eq!(found["microphone"]["present"], true);
        assert_eq!(found["diagnostics"], json!([]));
        assert!(
            found["microphone"]["note"]
                .as_str()
                .unwrap()
                .contains("未验证物理接线")
        );
        assert!(
            found["camera"]["note"]
                .as_str()
                .unwrap()
                .contains("未验证实际画面")
        );
        fs::remove_file(state.snd.join("pcmC1D0c")).unwrap();
        assert_eq!(state.media()["microphone"]["present"], false);
    }

    #[test]
    fn playback_only_and_other_cards_are_not_a_microphone() {
        let (_dir, state) = fixture();
        fs::write(state.asound.join("pcm"), "01-00: duck : playback 1\n").unwrap();
        fs::write(state.snd.join("pcmC1D0c"), "").unwrap();
        assert_eq!(state.media()["microphone"]["present"], false);
        fs::write(state.asound.join("pcm"), "01-00: duck : capture 1\n").unwrap();
        assert!(capture_present("hw:1,0", &state.asound, &state.snd).unwrap());
        assert!(!capture_present("hw:2,0", &state.asound, &state.snd).unwrap());
        assert!(!capture_present("plughw:CARD=other,DEV=0", &state.asound, &state.snd).unwrap());
    }

    #[test]
    fn unknown_alias_or_unreadable_inventory_is_not_missing() {
        let (_dir, mut state) = fixture();
        state.microphone = "default".into();
        assert!(state.media()["microphone"]["present"].is_null());
        assert_eq!(
            state.media()["diagnostics"][1]["code"],
            "microphone_unknown"
        );
        state.microphone = "hw:1,0".into();
        fs::create_dir(state.asound.join("pcm")).unwrap();
        assert!(state.media()["microphone"]["present"].is_null());
    }

    #[tokio::test]
    async fn unavailable_robot_and_pipeline_failure_do_not_hide_device_diagnostics() {
        let (_dir, state) = fixture();
        state.pipeline_failed("camera missing".into());
        let result = state.snapshot().await;
        assert_eq!(result["robot"]["available"], false);
        assert_eq!(
            result["robot"]["diagnostics"][0]["code"],
            "robotd_unavailable"
        );
        assert_eq!(result["media"]["pipeline"]["state"], "failed");
        assert_eq!(result["media"]["camera"]["present"], false);
        assert!(!result.to_string().contains("imu_missing"));
        state.pipeline_running();
        assert_eq!(
            state.media()["pipeline"]["state"],
            "failed",
            "startup must not erase an earlier bus error"
        );
        let (_, fresh) = fixture();
        fresh.pipeline_running();
        assert_eq!(fresh.media()["pipeline"]["state"], "running");
    }

    #[tokio::test]
    async fn forwards_robot_diagnostics_through_read_only_health_call() {
        let (_dir, state) = fixture();
        let listener = tokio::net::UnixListener::bind(&state.robot_socket).unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let mut request = String::new();
            stream.read_line(&mut request).await.unwrap();
            let request: Value = serde_json::from_str(&request).unwrap();
            assert_eq!(request["method"], "robot.health");
            stream.get_mut().write_all(b"{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"diagnostics\":[{\"code\":\"servo_missing\",\"severity\":\"error\",\"device\":\"servo\",\"message\":\"missing\",\"servo_id\":34}]}}\n").await.unwrap();
        });
        let result = state.snapshot().await;
        server.await.unwrap();
        assert_eq!(result["robot"]["available"], true);
        assert_eq!(result["robot"]["diagnostics_supported"], true);
        assert_eq!(result["robot"]["diagnostics"][0]["servo_id"], 34);
    }

    #[tokio::test]
    async fn unresponsive_robot_times_out_without_hiding_media() {
        let (_dir, state) = fixture();
        let listener = tokio::net::UnixListener::bind(&state.robot_socket).unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            let mut line = String::new();
            stream.read_line(&mut line).await.unwrap();
            line.clear();
            stream.read_line(&mut line).await.unwrap()
        });
        let result = tokio::time::timeout(Duration::from_secs(3), state.snapshot())
            .await
            .unwrap();
        assert_eq!(result["robot"]["available"], false);
        assert!(result["robot"]["error"].as_str().unwrap().contains("超时"));
        assert_eq!(result["media"]["camera"]["present"], false);
        assert_eq!(
            tokio::time::timeout(Duration::from_secs(1), server)
                .await
                .unwrap()
                .unwrap(),
            0,
            "the timed out request must close its socket"
        );
    }

    #[tokio::test]
    async fn oversized_health_reply_is_rejected() {
        let (_dir, state) = fixture();
        let listener = tokio::net::UnixListener::bind(&state.robot_socket).unwrap();
        let server = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut stream = BufReader::new(stream);
            stream.read_line(&mut String::new()).await.unwrap();
            let _ = stream
                .get_mut()
                .write_all(&vec![b' '; 256 * 1024 + 1])
                .await;
        });
        let result = state.snapshot().await;
        assert_eq!(result["robot"]["available"], false);
        assert!(result["robot"]["error"].as_str().unwrap().contains("过大"));
        server.await.unwrap();
    }

    #[test]
    fn servo_startup_reason_is_displayed_once_and_independent_faults_survive() {
        let detail = "舵机 ID22 位置 -1 超出单圈范围 0–4095，自动重试中";
        let mut health = json!({
            "healthy": false, "degraded": true, "reason": detail,
            "diagnostics": [
                {"code":"servo_unavailable","device":"servo","severity":"error","servo_id":22,"message":detail},
                {"code":"servo_unavailable","device":"servo","severity":"error","servo_id":34,"message":"舵机 ID34 未应答"}
            ]
        });
        let result = robot_diagnostics(health.clone());
        assert_eq!(result["diagnostics"], health["diagnostics"]);
        health["reason"] = json!("control loop stalled");
        let result = robot_diagnostics(health);
        assert_eq!(result["diagnostics"][2]["code"], "robot_health_unhealthy");
    }

    #[test]
    fn unhealthy_robot_keeps_its_reason_even_when_hardware_findings_are_empty() {
        let result = robot_diagnostics(json!({
            "healthy": false, "reason": "control loop at 0 Hz", "diagnostics": []
        }));
        assert_eq!(result["available"], true);
        assert_eq!(result["diagnostics_supported"], true);
        assert_eq!(result["diagnostics"].as_array().unwrap().len(), 1);
        assert_eq!(result["diagnostics"][0]["code"], "robot_health_unhealthy");
        assert_eq!(result["diagnostics"][0]["severity"], "warning");
        assert!(
            result["diagnostics"][0]["message"]
                .as_str()
                .unwrap()
                .contains("control loop at 0 Hz")
        );
        let old = robot_diagnostics(json!({"healthy": false}));
        assert_eq!(old["diagnostics_supported"], false);
        assert_eq!(old["diagnostics"].as_array().unwrap().len(), 2);
        assert!(
            old["diagnostics"][1]["message"]
                .as_str()
                .unwrap()
                .contains("未提供原因")
        );
        assert_eq!(
            robot_diagnostics(json!({"healthy": true, "diagnostics": []}))["diagnostics"],
            json!([])
        );
    }

    #[test]
    fn older_robot_is_unknown_not_healthy_by_omission() {
        let result = robot_diagnostics(json!({"healthy":true}));
        assert_eq!(result["available"], true);
        assert_eq!(result["diagnostics_supported"], false);
        assert_eq!(
            result["diagnostics"][0]["code"],
            "robot_diagnostics_unsupported"
        );
    }
}
