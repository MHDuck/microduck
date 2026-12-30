//! Read-only hardware findings. None of these change control or update health decisions.
use std::time::{Duration, Instant};

use duck_control::io::{IoError, ServoReadFailure};
use duck_control::model::{
    JOINT_IDS, JOINT_NAMES, MOUTH_CLOSED, MOUTH_INDEX, MOUTH_OPEN, NUM_JOINTS,
};
use duck_ipc_proto::{DiagnosticSeverity as Severity, HardwareDiagnostic};

// Same joint order as JOINT_IDS and the APP's servo adjustment view.
const JOINT_LABELS: [&str; NUM_JOINTS] = [
    "左髋转向",
    "左髋侧摆",
    "左髋俯仰",
    "左膝",
    "左踝",
    "颈部俯仰",
    "头部俯仰",
    "头部左右",
    "头部侧倾",
    "嘴巴",
    "右髋转向",
    "右髋侧摆",
    "右髋俯仰",
    "右膝",
    "右踝",
];

const RATE_WINDOW: Duration = Duration::from_secs(3);
const STARTUP_GRACE: Duration = Duration::from_secs(5);
const DATA_TIMEOUT: Duration = Duration::from_millis(500);
const SNAPSHOT_TIMEOUT: Duration = Duration::from_secs(2);
const RANGE_DEBOUNCE: Duration = Duration::from_millis(200);
// Allow two encoder ticks at a mechanical endpoint, not policy target overshoot.
const RANGE_EPSILON: f64 = std::f64::consts::TAU / 4096.0 * 2.0;

fn finding(code: &str, severity: Severity, device: &str, message: String) -> HardwareDiagnostic {
    HardwareDiagnostic {
        code: code.into(),
        severity,
        device: device.into(),
        message,
        servo_id: None,
    }
}

// Keep the wire response bounded even when the driver includes a long trace of
// failed transactions. Keep the ID and stage outside this UTF-8-safe limit.
fn bounded(detail: &str) -> String {
    const LIMIT: usize = 192;
    let mut chars = detail.chars();
    let mut text: String = chars
        .by_ref()
        .take(LIMIT)
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect();
    if chars.next().is_some() {
        text.push('…');
    }
    text
}

// The HD1910 driver reports decoded feedback in Chinese. Translate its older
// serial/register errors here, leaving the original text in the daemon log.
fn bus_detail(detail: &str) -> String {
    let detail = detail
        .strip_prefix("bus transaction failed: ")
        .unwrap_or(detail);
    if detail == "did not answer ping" {
        return "未收到舵机应答".into();
    }
    let lower = detail.to_ascii_lowercase();
    let cause = if lower.contains("timeout") || lower.contains("timed out") {
        "应答超时"
    } else if lower.contains("checksum") {
        "回包校验失败"
    } else {
        "通信失败"
    };
    for (prefix, op) in [("read reg ", "读取"), ("write reg ", "写入")] {
        if let Some(reg) = detail
            .strip_prefix(prefix)
            .and_then(|suffix| suffix.split([':', ' ']).next())
            .and_then(|addr| addr.parse::<u8>().ok())
        {
            let purpose = match reg {
                8 => "（应答级别）",
                33 => "（运行模式）",
                40 => "（扭矩开关）",
                55 => "（写保护）",
                _ => "",
            };
            return format!("{op}寄存器 {reg}{purpose}时{cause}");
        }
    }
    if detail.starts_with("ping:") {
        return format!("检测舵机时{cause}");
    }
    if detail.starts_with("单独读取失败：") {
        return format!("单独读取时{cause}");
    }
    if detail
        .chars()
        .any(|c| ('\u{4e00}'..='\u{9fff}').contains(&c))
    {
        return bounded(detail);
    }
    cause.into()
}

fn startup_detail(error: &IoError) -> String {
    match error {
        IoError::Port { path, source } => {
            let message = source.to_string().to_ascii_lowercase();
            let reason = if message.contains("permission denied") {
                "没有访问权限"
            } else if message.contains("busy") || message.contains("temporarily unavailable") {
                "已被占用，请关闭其他舵机调试工具"
            } else if message.contains("not found") || message.contains("no such file") {
                "未找到串口设备"
            } else {
                "无法访问串口设备"
            };
            format!("{} {reason}", bounded(path))
        }
        IoError::ShortRead { expected, got, .. } => {
            format!("回包不完整，预期 {expected}，实际 {got}")
        }
        IoError::Servo { detail, .. } | IoError::Bus(detail) => bus_detail(detail),
        IoError::Simulated => "模拟总线故障".into(),
        IoError::ImuInitializing(_) => "传感器正在初始化".into(),
    }
}

fn servo_label(id: u8) -> String {
    match JOINT_IDS.iter().position(|&known| known == id) {
        Some(joint) => format!("舵机 ID{id}（{}）", JOINT_LABELS[joint]),
        None => format!("舵机 ID{id}"),
    }
}

fn servo_findings(failures: &[ServoReadFailure]) -> Vec<HardwareDiagnostic> {
    failures
        .iter()
        .take(NUM_JOINTS)
        .map(|failure| HardwareDiagnostic {
            servo_id: Some(failure.id),
            ..finding(
                "servo_unavailable",
                Severity::Error,
                "servo",
                format!(
                    "{}异常：{}",
                    servo_label(failure.id),
                    bus_detail(&failure.detail)
                ),
            )
        })
        .collect()
}

#[derive(Clone)]
pub(super) struct Snapshot {
    pub captured_at: Instant,
    pub findings: Vec<HardwareDiagnostic>,
    pub consumed_hz: Option<f64>,
    pub expected_hz: Option<f64>,
    pub last_new_sample: Option<Instant>,
}

impl Snapshot {
    /// HTTP polling must not turn a stopped producer's old findings into fresh evidence.
    pub fn as_of(&self, now: Instant) -> Self {
        if now.duration_since(self.captured_at) < SNAPSHOT_TIMEOUT {
            return self.clone();
        }
        Self {
            captured_at: self.captured_at,
            findings: vec![finding(
                "hardware_stale",
                Severity::Warning,
                "hardware",
                "硬件状态未更新，当前连接和故障状态未知".into(),
            )],
            consumed_hz: None,
            expected_hz: self.expected_hz,
            last_new_sample: self.last_new_sample,
        }
    }

    pub fn startup_failure(error: &IoError, attempt: u32) -> Self {
        let stage = match error {
            IoError::Port { .. } => "舵机串口打开失败",
            _ => "舵机总线初始化失败",
        };
        Self::bus_failure(stage, error, Vec::new(), attempt)
    }

    pub fn first_read_failure(
        error: &IoError,
        probes: Vec<ServoReadFailure>,
        attempt: u32,
    ) -> Self {
        Self::bus_failure("舵机首帧读取失败", error, probes, attempt)
    }

    fn bus_failure(
        stage: &str,
        error: &IoError,
        mut failures: Vec<ServoReadFailure>,
        attempt: u32,
    ) -> Self {
        // A decoded packet can identify the affected joint even when each
        // individual probe answered. Prefer the current error for that ID.
        if let IoError::Servo { id, detail } = error {
            failures.retain(|failure| failure.id != *id);
            failures.insert(
                0,
                ServoReadFailure {
                    id: *id,
                    detail: detail.clone(),
                },
            );
        }
        let mut findings = servo_findings(&failures);
        if findings.is_empty() {
            findings.push(finding(
                "servo_bus_unavailable",
                Severity::Error,
                "servo_bus",
                startup_detail(error),
            ));
        } else if !matches!(error, IoError::Servo { .. }) {
            let primary = &mut findings[0];
            primary.message = format!("{}。{}", startup_detail(error), primary.message);
        }
        for item in &mut findings {
            let hint = if matches!(error, IoError::Port { .. }) {
                "如持续失败，请截图联系售后"
            } else if item.message.contains("超出单圈范围") {
                "请勿强扳舵机，若持续异常请截图联系售后"
            } else {
                "若持续失败，请关机后检查舵机供电和接线，或截图联系售后"
            };
            item.message = format!(
                "{stage}，{}。已失败 {attempt} 次，正在自动重试。{hint}",
                item.message
            );
        }
        Self::initializing(findings)
    }

    // Older clients show both reason and the diagnostics list. Keep the text
    // identical so the primary failure can be shown only once.
    pub fn bus_failure_reason(&self) -> Option<&str> {
        self.findings.first().map(|item| item.message.as_str())
    }

    pub fn waiting(bus_failed: bool, failures: &[ServoReadFailure]) -> Self {
        let mut findings = servo_findings(failures);
        findings.push(finding(
            if bus_failed {
                "servo_bus_unavailable"
            } else {
                "hardware_initializing"
            },
            if bus_failed {
                Severity::Error
            } else {
                Severity::Info
            },
            "servo_bus",
            if bus_failed {
                "舵机总线尚无有效回读"
            } else {
                "硬件诊断初始化中"
            }
            .into(),
        ));
        Self::initializing(findings)
    }

    fn initializing(findings: Vec<HardwareDiagnostic>) -> Self {
        Self {
            captured_at: Instant::now(),
            findings,
            consumed_hz: None,
            expected_hz: None,
            last_new_sample: None,
        }
    }
}

pub(super) struct Tracker {
    started: Instant,
    expected_hz: f64,
    ever_ready: bool,
    read: Option<bool>,
    ready: bool,
    last_sequence: Option<u64>,
    last_new_sample: Option<Instant>,
    last_success: Option<Instant>,
    window_start: Option<Instant>,
    window_new: u64,
    consumed_hz: Option<f64>,
    positions: Option<([f64; NUM_JOINTS], Instant)>,
    outside_since: [Option<Instant>; NUM_JOINTS],
    ranges: [Option<(f64, f64)>; NUM_JOINTS],
}

impl Tracker {
    pub fn new(now: Instant, expected_hz: f64) -> Self {
        let model = kinematics::Model::alpha();
        Self {
            started: now,
            expected_hz,
            ever_ready: false,
            read: None,
            ready: false,
            last_sequence: None,
            last_new_sample: None,
            last_success: None,
            window_start: None,
            window_new: 0,
            consumed_hz: None,
            positions: None,
            outside_since: [None; NUM_JOINTS],
            ranges: std::array::from_fn(|joint| {
                // The walking MJCF excludes the beak; use the same range as ftbus.
                if joint == MOUTH_INDEX {
                    return Some((MOUTH_CLOSED, MOUTH_OPEN));
                }
                model
                    .joint_index(JOINT_NAMES[joint])
                    .and_then(|index| model.joint_range(index))
            }),
        }
    }

    /// `read=None` means the servo tick failed, so this loop did not inspect the IMU.
    pub fn observe(
        &mut self,
        now: Instant,
        read: Option<bool>,
        ready: bool,
        sequence: Option<u64>,
        positions: Option<&[f64; NUM_JOINTS]>,
    ) {
        self.read = read;
        self.ready = ready;
        let new_sample = read == Some(true) && sequence.is_some() && sequence != self.last_sequence;
        if read == Some(true) {
            if new_sample {
                self.last_new_sample = Some(now);
            }
            self.last_sequence = sequence;
            if ready {
                self.ever_ready = true;
                self.last_success = Some(now);
            }
        }
        if read.is_none() || !self.ever_ready || sequence.is_none() {
            // Do not label an unobserved IMU as slow, or infer freshness from equal values.
            self.window_start = None;
            self.window_new = 0;
            self.consumed_hz = None;
        } else if let Some(start) = self.window_start {
            self.window_new += u64::from(new_sample);
            let elapsed = now.duration_since(start);
            if elapsed >= RATE_WINDOW {
                self.consumed_hz = Some(self.window_new as f64 / elapsed.as_secs_f64());
                self.window_start = Some(now);
                self.window_new = 0;
            }
        } else {
            self.window_start = Some(now);
        }

        if let Some(positions) = positions {
            self.positions = Some((*positions, now));
            for (joint, position) in positions.iter().enumerate() {
                let outside = self.ranges[joint].is_some_and(|(lo, hi)| {
                    position.is_finite()
                        && (*position < lo - RANGE_EPSILON || *position > hi + RANGE_EPSILON)
                });
                if outside {
                    self.outside_since[joint].get_or_insert(now);
                } else {
                    self.outside_since[joint] = None;
                }
            }
        }
    }

    pub fn snapshot(&self, now: Instant, failures: &[ServoReadFailure]) -> Snapshot {
        let mut findings = servo_findings(failures);
        if self.read.is_none() {
            if failures.is_empty() {
                findings.push(finding(
                    "servo_bus_unavailable",
                    Severity::Error,
                    "servo_bus",
                    "舵机总线无有效回读，尚未定位到具体 ID".into(),
                ));
            }
            findings.push(finding(
                "imu_not_observed",
                Severity::Info,
                "imu",
                "舵机读取失败，当前循环未检查 IMU；连接状态未知".into(),
            ));
        } else if !self.ever_ready {
            let waiting = now.duration_since(self.started) < STARTUP_GRACE;
            findings.push(finding(
                if waiting {
                    "imu_initializing"
                } else {
                    "imu_unavailable"
                },
                if waiting {
                    Severity::Info
                } else {
                    Severity::Error
                },
                "imu",
                if waiting {
                    "IMU 正在初始化和收敛"
                } else {
                    "IMU 尚无有效数据，请检查连接、配置及标定文件"
                }
                .into(),
            ));
        } else {
            let latest = self.last_new_sample.or(self.last_success);
            let age = latest
                .map(|time| now.duration_since(time))
                .unwrap_or(DATA_TIMEOUT);
            if age >= DATA_TIMEOUT {
                findings.push(finding(
                    "imu_disconnected",
                    Severity::Error,
                    "imu",
                    format!("IMU 数据已中断 {} ms，请检查连接", age.as_millis()),
                ));
            } else if !self.ready {
                findings.push(finding(
                    "imu_waiting",
                    Severity::Info,
                    "imu",
                    "IMU 正在等待有效数据".into(),
                ));
            } else if self.last_sequence.is_none() {
                findings.push(finding(
                    "imu_freshness_unknown",
                    Severity::Info,
                    "imu",
                    "当前 IMU 驱动未提供样本序号，无法确认实时更新频率和数据新鲜度".into(),
                ));
            } else if let Some(hz) = self.consumed_hz.filter(|hz| *hz < self.expected_hz * 0.7) {
                findings.push(finding(
                    "imu_rate_low",
                    Severity::Warning,
                    "imu",
                    format!(
                        "IMU 反馈更新过慢：{hz:.1} / {:.1} Hz（最近 3 秒）",
                        self.expected_hz
                    ),
                ));
            }
        }
        if let Some((positions, _)) = self
            .positions
            .filter(|(_, time)| now.duration_since(*time) < DATA_TIMEOUT)
        {
            for (joint, since) in self.outside_since.iter().enumerate() {
                if since.is_some_and(|time| now.duration_since(time) >= RANGE_DEBOUNCE) {
                    let (lo, hi) = self.ranges[joint].expect("range present when outside");
                    findings.push(HardwareDiagnostic {
                        servo_id: Some(JOINT_IDS[joint]),
                        ..finding(
                            "servo_out_of_range",
                            Severity::Error,
                            "servo",
                            format!(
                                "舵机 ID{}（{}）实测角度 {:.1}° 超出机械模型行程 [{:.1}°, {:.1}°]",
                                JOINT_IDS[joint],
                                JOINT_LABELS[joint],
                                positions[joint].to_degrees(),
                                lo.to_degrees(),
                                hi.to_degrees()
                            ),
                        )
                    });
                }
            }
        }
        Snapshot {
            captured_at: now,
            findings,
            consumed_hz: self.consumed_hz,
            expected_hz: self.last_sequence.map(|_| self.expected_hz),
            last_new_sample: self.last_new_sample,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use duck_control::DEFAULT_POSITION;

    fn has(snapshot: &Snapshot, code: &str) -> bool {
        snapshot.findings.iter().any(|item| item.code == code)
    }

    #[test]
    fn expired_snapshots_do_not_republish_old_clear_or_fault_evidence() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        for tick in 0..=150 {
            tracker.observe(
                start + Duration::from_millis(tick * 20),
                Some(true),
                true,
                Some(tick + 1),
                Some(&DEFAULT_POSITION),
            );
        }
        let live = tracker.snapshot(start + RATE_WINDOW, &[]);
        assert!(live.findings.is_empty());
        assert_eq!(
            live.as_of(start + RATE_WINDOW + Duration::from_secs(1))
                .consumed_hz,
            Some(50.0)
        );
        let expired = live.as_of(start + RATE_WINDOW + SNAPSHOT_TIMEOUT);
        assert!(has(&expired, "hardware_stale"));
        assert_eq!(expired.consumed_hz, None);
        let fault = Snapshot::startup_failure(
            &IoError::Servo {
                id: 20,
                detail: "did not answer ping".into(),
            },
            1,
        );
        let expired = fault.as_of(fault.captured_at + SNAPSHOT_TIMEOUT);
        assert!(has(&expired, "hardware_stale"));
        assert!(!has(&expired, "servo_unavailable"));
    }

    #[test]
    fn startup_servo_failure_retains_device_id_without_parsing_error_strings() {
        let failure = Snapshot::startup_failure(
            &IoError::Servo {
                id: 20,
                detail: "did not answer ping".into(),
            },
            1,
        );
        assert!(
            failure
                .findings
                .iter()
                .any(|item| item.servo_id == Some(20) && item.code == "servo_unavailable")
        );
        assert!(
            failure.findings.iter().any(
                |item| item.message.contains("ID20") && item.message.contains("未收到舵机应答")
            )
        );
        let unspecified = Snapshot::startup_failure(&IoError::Bus("read reg 20 failed".into()), 2);
        assert!(
            unspecified
                .findings
                .iter()
                .all(|item| item.servo_id.is_none())
        );
        assert!(
            unspecified
                .findings
                .iter()
                .any(|item| item.message.contains("读取寄存器 20"))
        );
    }

    #[test]
    fn first_read_preserves_current_position_error_and_other_probe_ids_once() {
        let failure = Snapshot::first_read_failure(
            &IoError::Servo {
                id: 22,
                detail: "位置 -1（原始值 32769）超出单圈范围 0–4095".into(),
            },
            vec![
                ServoReadFailure {
                    id: 34,
                    detail: "timed out".into(),
                },
                ServoReadFailure {
                    id: 22,
                    detail: "old fault".into(),
                },
            ],
            478,
        );
        assert_eq!(failure.findings.len(), 2);
        let first = &failure.findings[0];
        assert_eq!(first.servo_id, Some(22));
        assert_eq!(first.code, "servo_unavailable");
        for text in [
            "首帧",
            "ID22（左髋俯仰）",
            "-1",
            "32769",
            "0–4095",
            "478",
            "自动重试",
            "售后",
        ] {
            assert!(first.message.contains(text), "{}", first.message);
        }
        assert!(!first.message.contains("断开"));
        assert!(!first.message.contains("IMU"));
        assert_eq!(failure.bus_failure_reason(), Some(first.message.as_str()));
        let second = &failure.findings[1];
        assert_eq!(second.servo_id, Some(34));
        assert!(second.message.contains("ID34（嘴巴）"));
        assert!(second.message.contains("超时"));
    }

    #[test]
    fn first_read_bounds_long_utf8_and_does_not_invent_a_servo_id() {
        let failure = Snapshot::first_read_failure(
            &IoError::Bus(format!("同步回读失败\n{}", "故障".repeat(4096))),
            Vec::new(),
            7,
        );
        assert_eq!(failure.findings.len(), 1);
        let item = &failure.findings[0];
        assert_eq!(item.code, "servo_bus_unavailable");
        assert_eq!(item.servo_id, None);
        assert!(item.message.chars().count() < 280);
        assert!(!item.message.contains('\n'));
        assert!(item.message.contains("自动重试"));
        assert!(item.message.contains("供电"));
    }

    #[test]
    fn identical_values_with_fresh_sequences_are_live_and_slow_consumption_needs_a_full_window() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        for tick in 0..=150 {
            let now = start + Duration::from_millis(tick * 20);
            tracker.observe(
                now,
                Some(true),
                true,
                Some(tick + 1),
                Some(&DEFAULT_POSITION),
            );
        }
        let live = tracker.snapshot(start + RATE_WINDOW, &[]);
        assert!((live.consumed_hz.unwrap() - 50.0).abs() < 0.01);
        assert!(!has(&live, "imu_rate_low"));
        for tick in 151..=299 {
            let now = start + Duration::from_millis(tick * 20);
            tracker.observe(
                now,
                Some(true),
                true,
                Some(151 + (tick - 150) / 2),
                Some(&DEFAULT_POSITION),
            );
        }
        assert!(!has(
            &tracker.snapshot(start + Duration::from_millis(5980), &[]),
            "imu_rate_low"
        ));
        tracker.observe(
            start + Duration::from_secs(6),
            Some(true),
            true,
            Some(226),
            Some(&DEFAULT_POSITION),
        );
        let slow = tracker.snapshot(start + Duration::from_secs(6), &[]);
        assert!((slow.consumed_hz.unwrap() - 25.0).abs() < 0.01);
        assert!(has(&slow, "imu_rate_low"));
    }

    #[test]
    fn warmup_loss_and_unobserved_bus_are_distinct() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        tracker.observe(start, Some(false), false, None, Some(&DEFAULT_POSITION));
        assert!(has(&tracker.snapshot(start, &[]), "imu_initializing"));
        assert!(has(
            &tracker.snapshot(start + STARTUP_GRACE, &[]),
            "imu_unavailable"
        ));
        tracker.observe(
            start + STARTUP_GRACE,
            Some(true),
            true,
            Some(30),
            Some(&DEFAULT_POSITION),
        );
        tracker.observe(
            start + STARTUP_GRACE + DATA_TIMEOUT,
            Some(false),
            false,
            Some(30),
            Some(&DEFAULT_POSITION),
        );
        assert!(has(
            &tracker.snapshot(start + STARTUP_GRACE + DATA_TIMEOUT, &[]),
            "imu_disconnected"
        ));
        tracker.observe(start + Duration::from_secs(6), None, true, Some(30), None);
        let unknown = tracker.snapshot(start + Duration::from_secs(6), &[]);
        assert!(has(&unknown, "imu_not_observed"));
        assert!(!has(&unknown, "imu_disconnected"));
    }

    #[test]
    fn servo_findings_name_probed_ids_and_check_only_measured_positions() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        tracker.observe(start, Some(true), true, Some(1), Some(&DEFAULT_POSITION));
        assert!(!has(&tracker.snapshot(start, &[]), "servo_out_of_range"));
        let mut positions = DEFAULT_POSITION;
        positions[6] = 181.0_f64.to_radians();
        tracker.observe(start, Some(true), true, Some(2), Some(&positions));
        tracker.observe(
            start + RANGE_DEBOUNCE,
            Some(true),
            true,
            Some(3),
            Some(&positions),
        );
        let failure = ServoReadFailure {
            id: 20,
            detail: "timed out".into(),
        };
        let snapshot = tracker.snapshot(start + RANGE_DEBOUNCE, &[failure]);
        assert!(
            snapshot
                .findings
                .iter()
                .any(|item| item.code == "servo_out_of_range" && item.servo_id == Some(31))
        );
        assert!(
            snapshot
                .findings
                .iter()
                .any(|item| item.code == "servo_unavailable" && item.servo_id == Some(20))
        );
        tracker.observe(
            start + Duration::from_secs(1),
            Some(true),
            true,
            Some(4),
            Some(&DEFAULT_POSITION),
        );
        assert!(!has(
            &tracker.snapshot(start + Duration::from_secs(1), &[]),
            "servo_out_of_range"
        ));
    }

    #[test]
    fn mouth_measurements_respect_both_endpoints_encoder_tolerance_and_debounce() {
        let start = Instant::now();
        for position in [
            MOUTH_CLOSED,
            MOUTH_OPEN,
            MOUTH_CLOSED - RANGE_EPSILON,
            MOUTH_OPEN + RANGE_EPSILON,
        ] {
            let mut tracker = Tracker::new(start, 50.0);
            let mut measured = DEFAULT_POSITION;
            measured[MOUTH_INDEX] = position;
            tracker.observe(start, Some(true), true, Some(1), Some(&measured));
            tracker.observe(
                start + RANGE_DEBOUNCE,
                Some(true),
                true,
                Some(2),
                Some(&measured),
            );
            assert!(!has(
                &tracker.snapshot(start + RANGE_DEBOUNCE, &[]),
                "servo_out_of_range"
            ));
        }
        for position in [
            MOUTH_CLOSED - RANGE_EPSILON * 1.5,
            MOUTH_OPEN + RANGE_EPSILON * 1.5,
        ] {
            let mut tracker = Tracker::new(start, 50.0);
            let mut measured = DEFAULT_POSITION;
            measured[MOUTH_INDEX] = position;
            tracker.observe(start, Some(true), true, Some(1), Some(&measured));
            assert!(!has(
                &tracker.snapshot(start + RANGE_DEBOUNCE - Duration::from_millis(1), &[]),
                "servo_out_of_range"
            ));
            tracker.observe(
                start + RANGE_DEBOUNCE,
                Some(true),
                true,
                Some(2),
                Some(&measured),
            );
            let findings = tracker.snapshot(start + RANGE_DEBOUNCE, &[]).findings;
            assert!(
                findings
                    .iter()
                    .any(|item| item.code == "servo_out_of_range" && item.servo_id == Some(34))
            );
            measured[MOUTH_INDEX] = MOUTH_CLOSED;
            tracker.observe(
                start + Duration::from_millis(220),
                Some(true),
                true,
                Some(3),
                Some(&measured),
            );
            assert!(!has(
                &tracker.snapshot(start + Duration::from_millis(220), &[]),
                "servo_out_of_range"
            ));
        }
    }

    #[test]
    fn backend_without_sequence_does_not_infer_a_frozen_sensor_from_static_values() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        for tick in 0..=300 {
            tracker.observe(
                start + Duration::from_millis(tick * 20),
                Some(true),
                true,
                None,
                Some(&DEFAULT_POSITION),
            );
        }
        let snapshot = tracker.snapshot(start + Duration::from_secs(6), &[]);
        assert!(has(&snapshot, "imu_freshness_unknown"));
        assert!(!has(&snapshot, "imu_rate_low"));
        assert!(!has(&snapshot, "imu_disconnected"));
        assert_eq!(snapshot.consumed_hz, None);
        assert_eq!(snapshot.last_new_sample, None);
    }

    #[test]
    fn missing_sequence_is_unknown_but_does_not_hide_a_read_failure_timeout() {
        let start = Instant::now();
        let mut tracker = Tracker::new(start, 50.0);
        tracker.observe(start, Some(true), true, None, Some(&DEFAULT_POSITION));
        let unavailable_at = start + DATA_TIMEOUT;
        tracker.observe(
            unavailable_at - Duration::from_millis(1),
            Some(false),
            true,
            None,
            Some(&DEFAULT_POSITION),
        );
        let waiting = tracker.snapshot(unavailable_at - Duration::from_millis(1), &[]);
        assert!(has(&waiting, "imu_freshness_unknown"));
        assert!(!has(&waiting, "imu_disconnected"));
        tracker.observe(
            unavailable_at,
            Some(false),
            true,
            None,
            Some(&DEFAULT_POSITION),
        );
        let lost = tracker.snapshot(unavailable_at, &[]);
        assert!(has(&lost, "imu_disconnected"));
        assert!(!has(&lost, "imu_freshness_unknown"));
        assert!(!has(&lost, "imu_rate_low"));
        assert_eq!(lost.consumed_hz, None);
    }
}
