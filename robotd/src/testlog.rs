//! Opt-in locomotion, StandUp and Roulade telemetry. Only subscribers serialize records.

mod recorder;
pub use recorder::Recorder;

use std::io;
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use duck_control::io::{IoError, ServoReadFailure};
use duck_control::model::MOUTH_INDEX;
use duck_control::policy::{JointAlignment, Net};
use duck_control::{ACTION_LEN, ImuData, JOINT_IDS, JOINT_NAMES, NUM_JOINTS, OBS_LEN, Observation};
use duck_ipc_proto as proto;
use robotd_params::Mode;
use serde::{Serialize, Serializer};
use sha2::{Digest, Sha256};
use tokio::io::{BufReader, Lines};
use tokio::net::unix::{OwnedReadHalf, OwnedWriteHalf};
use tokio::sync::broadcast::{Receiver, error::RecvError};

pub const SUBSCRIBE: &str = "robot.testlog.subscribe";
pub const BUFFER: usize = 128;

pub struct Capture {
    locomotion_model: Arc<Model>,
    locomotion_kind: FrameKind,
    stand_model: Option<Arc<Model>>,
    roulade_model: Option<Arc<Model>>,
    pub enabled: bool,
    pub standup: bool,
    pub sample: Option<Sample>,
}

pub struct Sample {
    pub model: Arc<Model>,
    pub kind: FrameKind,
    pub inference: Inference,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum FrameKind {
    Walk,
    Roller,
    Standup,
    Roulade,
}

#[derive(Serialize)]
pub struct Model {
    path: String,
    sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    home_rad: Option<[f64; NUM_JOINTS]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    offset_rad: Option<[f64; NUM_JOINTS]>,
}

impl Capture {
    pub fn new(
        mode: Mode,
        locomotion: &Path,
        alignment: JointAlignment,
        stand: Option<&Path>,
        roulade: Option<&Path>,
    ) -> Self {
        let (locomotion_kind, alignment) = match mode {
            Mode::Walk => (FrameKind::Walk, None),
            Mode::Roller => (FrameKind::Roller, Some(alignment)),
        };
        Self {
            locomotion_model: Model::load(locomotion, alignment),
            locomotion_kind,
            stand_model: stand.map(|path| Model::load(path, None)),
            roulade_model: roulade.map(|path| Model::load(path, None)),
            enabled: false,
            standup: false,
            sample: None,
        }
    }

    pub fn selected(&self, net: Net) -> Option<(Arc<Model>, FrameKind)> {
        let (model, kind) = match net {
            Net::Walk => return Some((Arc::clone(&self.locomotion_model), self.locomotion_kind)),
            Net::Stand if self.standup => (&self.stand_model, FrameKind::Standup),
            Net::Roulade => (&self.roulade_model, FrameKind::Roulade),
            _ => return None,
        };
        model.as_ref().map(|model| (Arc::clone(model), kind))
    }
}

impl Model {
    fn load(path: &Path, alignment: Option<JointAlignment>) -> Arc<Self> {
        Arc::new(Self {
            path: path.display().to_string(),
            sha256: std::fs::read(path).ok().map(|bytes| {
                Sha256::digest(bytes)
                    .iter()
                    .map(|b| format!("{b:02x}"))
                    .collect()
            }),
            home_rad: alignment.map(|alignment| alignment.home),
            offset_rad: alignment.map(|alignment| alignment.offset),
        })
    }
}

#[cfg(test)]
#[test]
fn locomotion_capture_uses_the_active_mode_and_model_alignment() {
    let model = tempfile::NamedTempFile::new().unwrap();
    std::fs::write(model.path(), b"test model").unwrap();
    let alignment = JointAlignment {
        home: [0.25; NUM_JOINTS],
        offset: [0.125; NUM_JOINTS],
    };
    let capture = Capture::new(
        robotd_params::Mode::Roller,
        model.path(),
        alignment,
        None,
        None,
    );
    let (meta, kind) = capture.selected(Net::Walk).unwrap();
    assert!(kind == FrameKind::Roller);
    assert_eq!(meta.path, model.path().display().to_string());
    assert_eq!(meta.sha256.as_ref().unwrap().len(), 64);
    assert_eq!(meta.home_rad, Some(alignment.home));
    assert_eq!(meta.offset_rad, Some(alignment.offset));

    let capture = Capture::new(
        robotd_params::Mode::Walk,
        model.path(),
        alignment,
        None,
        None,
    );
    let (meta, kind) = capture.selected(Net::Walk).unwrap();
    assert!(kind == FrameKind::Walk);
    assert!(meta.home_rad.is_none() && meta.offset_rad.is_none());
}

fn serialize_observation<S: Serializer>(
    obs: &Observation,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    obs.as_slice().serialize(serializer)
}

pub fn unix_us() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_micros() as u64
}

#[derive(Serialize, Clone)]
pub struct Inference {
    pub unix_us: u64,
    pub inference_us: u64,
    #[serde(serialize_with = "serialize_observation")]
    pub observation: Observation,
    pub effective_twist: [f64; 3],
    pub action: Option<[f32; ACTION_LEN]>,
    pub inference_error: Option<String>,
    pub scale: Option<f64>,
    pub unfiltered_rad: Option<[f64; NUM_JOINTS]>,
    pub filtered_rad: Option<[f64; NUM_JOINTS]>,
}

// The fixed roller ramp has no model input or action to replay.
#[derive(Serialize, Clone)]
pub struct RollerHome {
    pub unix_us: u64,
    pub tick: u64,
    pub policy: &'static str,
    pub positions_rad: [f64; NUM_JOINTS],
    pub requested_rad: [f64; NUM_JOINTS],
    pub written_rad: Option<[f64; NUM_JOINTS]>,
    pub write_error: Option<String>,
    pub currents_ma: Option<[f64; NUM_JOINTS]>,
    pub imu: ImuData,
    pub imu_fresh: bool,
}

#[derive(Serialize, Clone)]
pub struct Frame {
    pub tick: u64,
    pub monotonic_us: u64,
    pub period_us: u64,
    pub model: Arc<Model>,
    pub drive_mode: &'static str,
    pub policy: &'static str,
    #[serde(flatten)]
    pub inference: Inference,
    pub requested_twist: [f64; 3],
    pub positions_rad: [f64; NUM_JOINTS],
    pub velocities_rad_s: [f64; NUM_JOINTS],
    pub currents_ma: Option<[f64; NUM_JOINTS]>,
    pub imu_fresh: bool,
    pub gain: u16,
    pub requested_rad: [f64; NUM_JOINTS],
    pub written_rad: Option<[f64; NUM_JOINTS]>,
    pub goal_counts: Option<[u16; NUM_JOINTS]>,
    pub write_error: Option<String>,
    pub limits: Vec<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub roll_feedback: Option<MotionFeedback>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub roller_feedback: Option<MotionFeedback>,
}

#[derive(Serialize, Clone, Copy)]
pub struct MotionFeedback {
    pub imu_used: ImuData,
    pub imu_before_filter: Option<ImuData>,
    pub imu_sequence: Option<u64>,
    pub imu_stale_run: u64,
    pub servo_fresh: bool,
    pub servo_supply_current_a: Option<f64>,
    pub cached_battery_v: Option<f64>,
}

#[derive(Serialize, Clone)]
pub struct StandupStatus {
    pub unix_us: u64,
    pub tick: u64,
    pub phase: &'static str,
    pub reason: Option<&'static str>,
    pub automatic: bool,
    pub model_path: Option<String>,
    pub remaining_ms: Option<u64>,
    pub upright_ms: u64,
    pub gravity: [f64; 3],
    pub angular_speed: f64,
    pub imu_ready: bool,
    pub imu_stale_run: u64,
    pub imu_read_errors: u32,
    pub servo_fresh: bool,
    pub bus_error: Option<Arc<String>>,
    pub protection: Option<&'static str>,
    pub was_driving: bool,
}

#[derive(Serialize, Clone)]
pub struct ServoError {
    unix_us: u64,
    tick: u64,
    operation: &'static str,
    error: String,
    servos: Vec<ServoEvidence>,
}

#[derive(Serialize, Clone)]
struct ServoEvidence {
    id: u8,
    joint: &'static str,
    evidence: &'static str,
    detail: String,
}

pub fn record_servo_error(
    state: &super::RobotState,
    operation: &'static str,
    target: Option<u8>,
    error: &IoError,
    probes: Vec<ServoReadFailure>,
) {
    if state.testlog_tx.receiver_count() == 0 {
        return;
    }
    let mut servos = Vec::new();
    let mut add = |id, evidence, detail| {
        if let Some(index) = JOINT_IDS.iter().position(|&candidate| candidate == id) {
            servos.push(ServoEvidence {
                id,
                joint: JOINT_NAMES[index],
                evidence,
                detail,
            });
        }
    };
    match (error, target) {
        (IoError::Servo { id, detail }, _) => add(*id, "reply_or_target", detail.clone()),
        (_, Some(id)) => add(id, "single_target", error.to_string()),
        _ => {}
    }
    for probe in probes {
        add(probe.id, "read_probe", probe.detail);
    }
    let _ = state.testlog_tx.send(Record::ServoError(ServoError {
        unix_us: unix_us(),
        tick: state.ticks.load(std::sync::atomic::Ordering::Relaxed),
        operation,
        error: error.to_string(),
        servos,
    }));
}

#[derive(Serialize, Clone, Default)]
pub struct ImuDiagnostic {
    pub unix_us: u64,
    pub tick: u64,
    pub ready: bool,
    pub sequence: Option<u64>,
    pub stale_run: u64,
    pub read_error: Option<String>,
    pub initializing: bool,
    pub control_sample: Option<ImuData>,
    pub before_filter: Option<ImuData>,
    pub previous: Option<ImuData>,
    pub dt_ms: Option<f64>,
    pub attitude_delta_deg: Option<f64>,
    pub gravity_delta_deg: Option<f64>,
    pub gyro_delta_rad_s: Option<f64>,
    pub findings: Vec<&'static str>,
}

#[derive(Default)]
pub struct ImuMonitor {
    previous: Option<(Instant, ImuData)>,
    sequence: Option<u64>,
}

impl ImuMonitor {
    pub fn check(&mut self, now: Instant, row: &mut ImuDiagnostic) -> bool {
        let repeated = row.sequence.is_some() && row.sequence == self.sequence;
        self.sequence = row.sequence;
        let sample = row.before_filter.or(row.control_sample);
        if row.read_error.is_some() {
            row.findings.push(if row.initializing {
                "initializing"
            } else {
                "read_error"
            });
        } else if sample.is_none() {
            row.findings.push("skipped_servo_read");
        } else if row.stale_run > 0 || repeated {
            row.findings.push("reused_sample");
        } else if !row.ready {
            row.findings.push("not_ready");
        }
        if let Some(sample) = sample {
            if !sample
                .gyro
                .iter()
                .chain(&sample.gravity)
                .chain(&sample.quat)
                .all(|v| v.is_finite())
            {
                row.findings.push("nonfinite_sample");
            } else {
                if !(0.9..=1.1).contains(&norm(sample.gravity)) {
                    row.findings.push("invalid_gravity_norm");
                }
                if !(0.9..=1.1).contains(&norm(sample.quat)) {
                    row.findings.push("invalid_quaternion_norm");
                }
            }
        }
        if !row.findings.is_empty() {
            self.previous = None;
            return true;
        }
        let sample = sample.expect("missing sample is a finding");
        if let Some((at, previous)) = self.previous.replace((now, sample)) {
            let dt = now.duration_since(at);
            if dt > Duration::ZERO && dt <= Duration::from_millis(60) {
                check_imu_jump(previous, sample, dt.as_secs_f64(), row);
            }
        }
        !row.findings.is_empty()
    }
}

fn norm<const N: usize>(values: [f64; N]) -> f64 {
    values.iter().map(|v| v * v).sum::<f64>().sqrt()
}

fn cosine<const N: usize>(a: [f64; N], b: [f64; N]) -> f64 {
    let dot = a.iter().zip(b).map(|(a, b)| a * b).sum::<f64>();
    (dot / (norm(a) * norm(b))).clamp(-1.0, 1.0)
}

fn check_imu_jump(previous: ImuData, sample: ImuData, dt: f64, row: &mut ImuDiagnostic) {
    let attitude = 2.0 * cosine(previous.quat, sample.quat).abs().acos().to_degrees();
    let gravity = cosine(previous.gravity, sample.gravity).acos().to_degrees();
    let gyro_delta = norm::<3>(std::array::from_fn(|i| sample.gyro[i] - previous.gyro[i]));
    // The gyroscope sets an expected rotation budget during a genuine fall or roll.
    let expected = (norm(previous.gyro).max(norm(sample.gyro)) * dt).to_degrees();
    let orientation_limit = 15.0_f64.max(expected + 8.0);
    if attitude > orientation_limit {
        row.findings.push("attitude_jump");
    }
    if gravity > orientation_limit {
        row.findings.push("gravity_jump");
    }
    if gyro_delta > 3.0_f64.max(160.0 * dt) {
        row.findings.push("gyro_jump");
    }
    if !row.findings.is_empty() {
        row.previous = Some(previous);
        row.dt_ms = Some(dt * 1000.0);
        row.attitude_delta_deg = Some(attitude);
        row.gravity_delta_deg = Some(gravity);
        row.gyro_delta_rad_s = Some(gyro_delta);
    }
}

#[cfg(test)]
mod imu_tests {
    use super::*;

    fn reading(sample: ImuData) -> ImuDiagnostic {
        ImuDiagnostic {
            ready: true,
            control_sample: Some(sample),
            ..Default::default()
        }
    }

    #[test]
    fn marks_a_jump_in_the_prefilter_sample_that_control_never_saw() {
        let mut monitor = ImuMonitor::default();
        let start = Instant::now();
        let still = ImuData::default();
        assert!(!monitor.check(start, &mut reading(still)));
        let angle = 50.0_f64.to_radians();
        let mut row = reading(still);
        row.before_filter = Some(ImuData {
            gyro: [4.0, 0.0, 0.0],
            gravity: [0.0, angle.sin(), -angle.cos()],
            quat: [(angle / 2.0).cos(), (angle / 2.0).sin(), 0.0, 0.0],
        });
        assert!(monitor.check(start + Duration::from_millis(20), &mut row));
        assert_eq!(row.findings, ["attitude_jump", "gravity_jump", "gyro_jump"]);
        assert!(row.attitude_delta_deg.unwrap() > 49.0);
        assert_eq!(row.control_sample, Some(still));
    }

    #[test]
    fn ignores_quaternion_sign_flips_and_breaks_comparison_on_reuse_and_invalid_data() {
        let mut monitor = ImuMonitor::default();
        let start = Instant::now();
        let still = ImuData::default();
        let mut row = reading(still);
        row.sequence = Some(1);
        assert!(!monitor.check(start, &mut row));
        let mut row = reading(ImuData {
            quat: [-1.0, 0.0, 0.0, 0.0],
            ..still
        });
        row.sequence = Some(2);
        assert!(!monitor.check(start + Duration::from_millis(20), &mut row));
        assert!(monitor.check(start + Duration::from_millis(40), &mut row));
        assert_eq!(row.findings, ["reused_sample"]);
        let mut row = reading(ImuData {
            gravity: [0.0; 3],
            ..still
        });
        row.sequence = Some(3);
        assert!(monitor.check(start + Duration::from_millis(60), &mut row));
        assert_eq!(row.findings, ["invalid_gravity_norm"]);
        let mut row = reading(ImuData {
            gyro: [4.0, 0.0, 0.0],
            ..still
        });
        assert!(!monitor.check(start + Duration::from_millis(80), &mut row));
    }
}

#[derive(Serialize, Clone)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Record {
    Walk(Frame),
    Roller(Frame),
    RollerHome(RollerHome),
    Standup(Frame),
    Roulade(Frame),
    StandupStatus(StandupStatus),
    ServoError(ServoError),
    ImuDiagnostic(ImuDiagnostic),
}

fn header(mode: Mode) -> serde_json::Value {
    serde_json::json!({
        "type": "robotd",
        "schema": 1,
        "unix_us": unix_us(),
        "pid": std::process::id(),
        "build": proto::build_info!(),
        "drive_mode": mode.as_str(),
        "streams": ["walk", "roller", "roller_home", "standup", "roulade", "standup_status", "servo_error", "imu_diagnostic"],
        "joint_ids": JOINT_IDS,
        "joint_names": JOINT_NAMES,
        "action_joint_ids": JOINT_IDS.into_iter().enumerate()
            .filter_map(|(i, id)| (i != MOUTH_INDEX).then_some(id)).collect::<Vec<_>>(),
        "observation_len": OBS_LEN,
        "action_len": ACTION_LEN,
    })
}

pub async fn stream(
    id: proto::Id,
    mode: Mode,
    mut rx: Receiver<Record>,
    mut lines: Lines<BufReader<OwnedReadHalf>>,
    mut writer: OwnedWriteHalf,
) -> io::Result<()> {
    super::write_line(&mut writer, &proto::Response::ok(Some(id), &header(mode))).await?;

    loop {
        tokio::select! {
            biased;
            line = lines.next_line() => {
                line?;
                // The recorder half-closes its socket to flush samples already queued.
                for _ in 0..rx.len().min(BUFFER) {
                    match rx.try_recv() {
                        Ok(record) => super::write_line(&mut writer, &record).await?,
                        Err(tokio::sync::broadcast::error::TryRecvError::Lagged(n)) => {
                            super::write_line(&mut writer, &serde_json::json!({"type": "dropped", "count": n})).await?;
                        }
                        Err(_) => break,
                    }
                }
                return super::write_line(&mut writer, &serde_json::json!({"type": "stream_end"})).await;
            }
            received = rx.recv() => match received {
                Ok(record) => super::write_line(&mut writer, &record).await?,
                Err(RecvError::Lagged(n)) => {
                    super::write_line(&mut writer, &serde_json::json!({"type": "dropped", "count": n})).await?;
                }
                Err(RecvError::Closed) => return Ok(()),
            }
        }
    }
}
