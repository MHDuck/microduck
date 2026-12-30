//! Exclusive servo adjustment and calibration. Only the control thread performs IO.
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use duck_control::Sensors;
use duck_control::io::{ImuIo, RobotIo};
use duck_control::model::{
    JOINT_IDS, JOINT_NAMES, MOUTH_CLOSED, MOUTH_INDEX, MOUTH_OPEN, NUM_JOINTS,
};
use duck_control::safety::{Limit, Safety};
use duck_ipc_proto::{Call, IntentResult, JointStatus, JointsOp, JointsParams, JointsResult};
use tokio::sync::oneshot;

pub const LEASE: Duration = Duration::from_millis(1500);
const FRESH: Duration = Duration::from_millis(200);
// Adjustment is deliberately slow, irrespective of the client's update frequency.
const SPEED: f64 = 0.5;

struct Session {
    token: String,
    last: Option<JointsParams>,
    seen: Instant,
    entered: bool,
}

enum Calibration {
    Pending(oneshot::Sender<IntentResult>),
    Running,
}

struct Inner {
    session: Option<Session>,
    calibration: Option<Calibration>,
    sample: Option<([f64; NUM_JOINTS], Instant)>,
    blocked: Option<&'static str>,
    desired: [Option<f64>; NUM_JOINTS],
    written: [Option<f64>; NUM_JOINTS],
    powered: [bool; NUM_JOINTS],
    off: [bool; NUM_JOINTS],
    serial: u64,
    error: Option<String>,
}

impl Default for Inner {
    fn default() -> Self {
        Self {
            session: None,
            calibration: None,
            sample: None,
            blocked: Some("正在等待运动控制循环就绪"),
            desired: [None; NUM_JOINTS],
            written: [None; NUM_JOINTS],
            powered: [false; NUM_JOINTS],
            off: [false; NUM_JOINTS],
            serial: 0,
            error: None,
        }
    }
}
fn range(index: usize) -> (f64, f64) {
    if index == MOUTH_INDEX {
        return (MOUTH_CLOSED, MOUTH_OPEN);
    }
    let model = kinematics::Model::alpha();
    model
        .joint_range(
            model
                .joint_index(JOINT_NAMES[index])
                .expect("alpha joint exists"),
        )
        .expect("alpha joint has mechanical limits")
}
impl Inner {
    fn active(&self) -> bool {
        self.adjusting() || self.calibration.is_some()
    }
    fn adjusting(&self) -> bool {
        self.session.is_some() || self.powered.iter().any(|on| *on)
    }
    fn take_calibration(&mut self) -> Option<oneshot::Sender<IntentResult>> {
        match self.calibration.take() {
            Some(Calibration::Pending(reply)) => Some(reply),
            state => {
                self.calibration = state;
                None
            }
        }
    }
    fn fresh(&self, now: Instant) -> bool {
        self.sample
            .as_ref()
            .is_some_and(|(_, at)| now.saturating_duration_since(*at) < FRESH)
    }
    fn stop(&mut self, error: Option<String>) {
        self.session = None;
        self.desired.fill(None);
        self.off = self.powered;
        if error.is_some() {
            self.error = error;
        }
    }
    fn expire(&mut self, now: Instant) {
        if self
            .session
            .as_ref()
            .is_some_and(|s| now.saturating_duration_since(s.seen) >= LEASE)
        {
            self.stop(Some("舵机调试会话超时，正在卸力".into()));
        }
    }
    fn result(&self, now: Instant, reason: Option<String>, token: Option<String>) -> JointsResult {
        JointsResult {
            accepted: reason.is_none(),
            reason,
            active: self.active(),
            token,
            lease_ms: LEASE.as_millis() as u64,
            fresh: self.fresh(now),
            blocked_reason: self.blocked.map(str::to_owned),
            error: self.error.clone(),
            joints: (0..NUM_JOINTS)
                .map(|index| {
                    let (min, max) = range(index);
                    JointStatus {
                        index,
                        id: JOINT_IDS[index],
                        name: JOINT_NAMES[index].into(),
                        min,
                        max,
                        position: self.sample.as_ref().map(|(positions, _)| positions[index]),
                        target: self.written[index],
                        enabled: self.powered[index],
                    }
                })
                .collect(),
        }
    }
}

#[derive(Default)]
pub struct Joints {
    inner: Mutex<Inner>,
}
impl Joints {
    pub fn active(&self) -> bool {
        self.inner.lock().unwrap().active()
    }
    pub fn cancel(&self) {
        let mut s = self.inner.lock().unwrap();
        s.stop(None);
        if let Some(reply) = s.take_calibration() {
            let _ = reply.send(IntentResult::refused(
                "收到停止、卸力或关机请求，校零未开始",
            ));
        }
    }
    /// A timeout while the bus is still opening drops the receiver. Cancel
    /// only that abandoned request, never a calibration already touching IO.
    pub fn discard_abandoned_calibration(&self) {
        let mut s = self.inner.lock().unwrap();
        if matches!(&s.calibration, Some(Calibration::Pending(reply)) if reply.is_closed()) {
            s.calibration = None;
        }
    }
    pub fn calibrating(&self) -> bool {
        self.inner.lock().unwrap().calibration.is_some()
    }
    pub fn request_calibration(&self) -> Result<oneshot::Receiver<IntentResult>, &'static str> {
        let mut s = self.inner.lock().unwrap();
        if s.active() {
            return Err("舵机正在调节、卸力或校零，请等待结束");
        }
        let (reply, result) = oneshot::channel();
        s.calibration = Some(Calibration::Pending(reply));
        Ok(result)
    }
    pub fn run_calibration(&self, run: impl FnOnce() -> IntentResult) -> bool {
        let mut s = self.inner.lock().unwrap();
        let Some(reply) = s.take_calibration() else {
            return false;
        };
        if reply.is_closed() {
            return false;
        }
        s.sample = None;
        s.error = None;
        s.calibration = Some(Calibration::Running);
        drop(s);

        let result = run();
        self.inner.lock().unwrap().calibration = None;
        let _ = reply.send(result);
        true
    }
    pub fn blocks(&self, call: &Call) -> bool {
        self.active()
            && matches!(
                call,
                Call::RobotMove(_)
                    | Call::RobotHead(_)
                    | Call::RobotLook(_)
                    | Call::RobotPose(_)
                    | Call::RobotMouth(_)
                    | Call::RobotDo(_)
                    | Call::RobotSound(_)
                    | Call::RobotEnable(_)
                    | Call::RobotInit
                    | Call::RobotSetMode(_)
                    | Call::RobotTheremin(_)
                    | Call::RobotChorale(_)
                    | Call::RobotSpeech(duck_ipc_proto::FeatureParams {
                        enabled: Some(true)
                    })
            )
    }
    pub fn request(&self, p: &JointsParams) -> JointsResult {
        self.request_at(p, Instant::now())
    }
    fn request_at(&self, p: &JointsParams, now: Instant) -> JointsResult {
        let mut s = self.inner.lock().unwrap();
        s.expire(now);
        let result = (|| -> Result<Option<String>, String> {
            match p.op {
                JointsOp::Status | JointsOp::Begin => {
                    if p.token.is_some() || p.seq.is_some() || p.id.is_some() || p.radians.is_some()
                    {
                        return Err("status/begin 不接受舵机目标或会话参数".into());
                    }
                    if p.op == JointsOp::Status {
                        return Ok(None);
                    }
                    if s.active() {
                        return Err("已有舵机调试会话或卸力尚未完成".into());
                    }
                    if let Some(reason) = s.blocked {
                        return Err(reason.into());
                    }
                    s.serial += 1;
                    let token = format!(
                        "{:x}-{:x}",
                        SystemTime::now()
                            .duration_since(UNIX_EPOCH)
                            .unwrap_or_default()
                            .as_nanos(),
                        s.serial
                    );
                    s.session = Some(Session {
                        token: token.clone(),
                        last: None,
                        seen: now,
                        entered: false,
                    });
                    s.desired.fill(None);
                    s.written.fill(None);
                    s.off.fill(false);
                    s.error = None;
                    Ok(Some(token))
                }
                op => {
                    let session = s.session.as_ref().ok_or_else(|| {
                        s.error
                            .clone()
                            .unwrap_or_else(|| "舵机调试会话未开启或已过期".into())
                    })?;
                    if p.token.as_deref() != Some(session.token.as_str()) {
                        return Err("舵机调试会话不匹配".into());
                    }
                    let seq = p.seq.ok_or("缺少 seq")?;
                    if session.last.as_ref() == Some(p) {
                        // The previous acknowledgement may have been lost. No write or lease renewal.
                        return Ok(None);
                    }
                    if seq <= session.last.as_ref().and_then(|last| last.seq).unwrap_or(0) {
                        return Err("已忽略过期或重复的舵机指令".into());
                    }
                    let joint =
                        p.id.map(|id| {
                            JOINT_IDS
                                .iter()
                                .position(|value| *value == id)
                                .ok_or("未知舵机 ID")
                        })
                        .transpose()?;
                    match op {
                        JointsOp::Keepalive => {
                            if p.id.is_some() || p.radians.is_some() {
                                return Err("keepalive 不接受舵机目标".into());
                            }
                        }
                        JointsOp::Set => {
                            let index = joint.ok_or("set 必须指定 id")?;
                            let radians = p.radians.ok_or("set 必须指定 radians")?;
                            let (min, max) = range(index);
                            if !radians.is_finite() || radians < min - 1e-9 || radians > max + 1e-9
                            {
                                return Err(format!(
                                    "舵机 {} 目标超出机械限位 [{min:.6}, {max:.6}] rad",
                                    JOINT_IDS[index]
                                ));
                            }
                            if s.fresh(now)
                                && s.sample.is_some_and(|(positions, _)| {
                                    positions[index] < min - 0.002 || positions[index] > max + 0.002
                                })
                            {
                                return Err("当前实测角度超出机械限位，请先检查姿态和校准".into());
                            }
                            s.desired[index] = Some(radians.clamp(min, max));
                            s.off[index] = false;
                        }
                        JointsOp::Release => {
                            if p.radians.is_some() {
                                return Err("release 不接受角度".into());
                            }
                            if let Some(index) = joint {
                                s.desired[index] = None;
                                s.off[index] = s.powered[index];
                            } else {
                                s.stop(None);
                                return Ok(None);
                            }
                        }
                        _ => unreachable!(),
                    }
                    let session = s.session.as_mut().unwrap();
                    session.last = Some(p.clone());
                    session.seen = now;
                    Ok(None)
                }
            }
        })();
        match result {
            Ok(token) => s.result(now, None, token),
            Err(reason) => s.result(now, Some(reason), None),
        }
    }

    /// Publish admission from the IO owner and recheck it when transferring control.
    pub fn prepare(
        &self,
        sample: Option<&Sensors>,
        blocked: Option<&'static str>,
        now: Instant,
        take_bus: impl FnOnce() -> duck_control::io::Result<()>,
    ) -> bool {
        let mut s = self.inner.lock().unwrap();
        s.expire(now);
        s.blocked = blocked;
        if sample.is_some_and(|sample| sample.positions.iter().any(|v| !v.is_finite())) {
            s.sample = None;
        }
        let sample = sample.filter(|sample| sample.positions.iter().all(|v| v.is_finite()));
        if let Some(sample) = sample {
            s.sample = Some((sample.positions, now));
        }
        if s.session.as_ref().is_some_and(|session| !session.entered) {
            if let Some(reason) = blocked {
                s.stop(Some(reason.into()));
            } else if let Err(error) = take_bus() {
                s.stop(Some(format!("接管舵机时卸力失败：{error}")));
            } else {
                s.session.as_mut().unwrap().entered = true;
            }
        }
        s.adjusting()
    }

    pub fn tick<T: RobotIo, U: ImuIo>(
        &self,
        safety: &mut Safety<T, U>,
        fresh: bool,
        dt: Duration,
        now: Instant,
    ) {
        let mut s = self.inner.lock().unwrap();
        s.expire(now);
        if safety.protection() == Some(Limit::Overcurrent) {
            s.stop(Some("触发过流保护，已取消调节并请求卸力".into()));
        }
        Self::power_off(&mut s, safety);
        let measured = s
            .sample
            .filter(|_| fresh && s.fresh(now))
            .map(|(positions, _)| positions);
        if s.session.as_ref().is_some_and(|session| session.entered) {
            for index in 0..NUM_JOINTS {
                let Some(goal) = s.desired[index] else {
                    continue;
                };
                let (min, max) = range(index);
                let position = measured.map(|positions| positions[index]);
                if position.is_some_and(|v| v < min - 0.002 || v > max + 0.002) {
                    s.stop(Some("当前实测角度超出机械限位，已取消目标并卸力".into()));
                    break;
                }
                if s.written[index] == Some(goal) {
                    continue;
                }
                let result = (|| {
                    let enable = !s.powered[index];
                    if let Some(result) = safety.adjust_profiled_joint(index, goal, SPEED, enable) {
                        // A failed write may still have armed the servo before its ACK was lost.
                        s.powered[index] = true;
                        result?;
                        s.written[index] = Some(goal);
                        return Ok(());
                    }
                    // Buses without a hardware velocity profile need a measured pose for the ramp.
                    let Some(measured) = position else {
                        return Ok(());
                    };
                    if !s.powered[index] {
                        let initial = measured.clamp(min, max);
                        // WritePosEx itself can power HD1910: own it before any attempted write.
                        s.powered[index] = true;
                        safety.adjust_joint(index, initial, true)?;
                        s.written[index] = Some(initial);
                    }
                    let previous = s.written[index].unwrap();
                    let step = SPEED * dt.as_secs_f64().min(0.1);
                    let next = previous + (goal - previous).clamp(-step, step);
                    if next != previous {
                        safety.adjust_joint(index, next, false)?;
                        s.written[index] = Some(next);
                    }
                    Ok::<_, duck_control::io::IoError>(())
                })();
                if let Err(error) = result {
                    s.stop(Some(format!("舵机写入失败，正在卸力：{error}")));
                    break;
                }
            }
        }
        Self::power_off(&mut s, safety);
    }
    fn power_off<T: RobotIo, U: ImuIo>(s: &mut Inner, safety: &mut Safety<T, U>) {
        for index in 0..NUM_JOINTS {
            if !s.off[index] {
                continue;
            }
            match safety.set_joint_torque(index, false) {
                Ok(()) => {
                    s.off[index] = false;
                    s.powered[index] = false;
                    s.written[index] = None;
                }
                Err(error) => {
                    s.stop(Some(format!(
                        "舵机 {} 卸力未确认，将继续重试：{error}",
                        JOINT_IDS[index]
                    )));
                }
            }
        }
    }
    pub fn targets(&self, positions: [f64; NUM_JOINTS]) -> Vec<f64> {
        let s = self.inner.lock().unwrap();
        positions
            .iter()
            .enumerate()
            .map(|(index, value)| s.written[index].unwrap_or(*value))
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use duck_control::io::{IoError, Result};
    use duck_control::safety::SafetyConfig;
    use duck_control::{FakeImu, JointTargets, SlowSensors};
    use std::sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    };

    #[derive(Debug, PartialEq)]
    enum Event {
        Position(usize, f64),
        Torque(usize, bool),
    }
    #[derive(Default)]
    struct Bus {
        events: Mutex<Vec<Event>>,
        profiled: AtomicBool,
        fail_write: AtomicBool,
        fail_off: AtomicBool,
    }
    struct Io(Arc<Bus>);
    impl RobotIo for Io {
        fn read(&mut self) -> Result<Sensors> {
            Ok(Sensors::default())
        }
        fn write(&mut self, _: &JointTargets) -> Result<()> {
            panic!("must not write unchecked joints")
        }
        fn set_torque(&mut self, _: bool) -> Result<()> {
            panic!("must not power unchecked joints")
        }
        fn set_gain(&mut self, _: u16) -> Result<()> {
            panic!("debug does not alter gains")
        }
        fn slow_sensors(&mut self) -> Result<SlowSensors> {
            Err(IoError::Simulated)
        }
        fn write_joint(&mut self, index: usize, radians: f64) -> Result<()> {
            self.0
                .events
                .lock()
                .unwrap()
                .push(Event::Position(index, radians));
            if self.0.fail_write.swap(false, Ordering::SeqCst) {
                Err(IoError::Simulated)
            } else {
                Ok(())
            }
        }
        fn write_profiled_joint(
            &mut self,
            index: usize,
            goal: f64,
            speed: f64,
        ) -> Option<Result<()>> {
            assert_eq!(speed, SPEED);
            self.0
                .profiled
                .load(Ordering::SeqCst)
                .then(|| self.write_joint(index, goal))
        }
        fn set_joint_torque(&mut self, index: usize, on: bool) -> Result<()> {
            self.0.events.lock().unwrap().push(Event::Torque(index, on));
            if !on && self.0.fail_off.swap(false, Ordering::SeqCst) {
                Err(IoError::Simulated)
            } else {
                Ok(())
            }
        }
    }
    fn fixture() -> (Joints, Safety<Io, FakeImu>, Arc<Bus>, Instant, String) {
        let joints = Joints::default();
        let now = Instant::now();
        joints.prepare(Some(&Sensors::default()), None, now, || Ok(()));
        let begin = joints.request_at(
            &JointsParams {
                op: JointsOp::Begin,
                ..Default::default()
            },
            now,
        );
        assert!(begin.accepted);
        joints.prepare(Some(&Sensors::default()), None, now, || Ok(()));
        let bus = Arc::new(Bus::default());
        let safety = Safety::new(Io(bus.clone()), FakeImu::new(), SafetyConfig::default());
        (joints, safety, bus, now, begin.token.unwrap())
    }
    fn op(
        op: JointsOp,
        token: &str,
        seq: u64,
        id: Option<u8>,
        radians: Option<f64>,
    ) -> JointsParams {
        JointsParams {
            op,
            token: Some(token.into()),
            seq: Some(seq),
            id,
            radians,
        }
    }
    fn status(joints: &Joints, now: Instant) -> JointsResult {
        joints.request_at(&JointsParams::default(), now)
    }

    #[test]
    fn admission_uses_the_control_loop_reason_even_without_positions() {
        let joints = Joints::default();
        let now = Instant::now();
        let begin = JointsParams {
            op: JointsOp::Begin,
            ..Default::default()
        };
        assert!(!joints.request_at(&begin, now).accepted);
        let blocked = "ONNX 策略正在控制舵机，请先卸力";
        let sample = Sensors::default();
        joints.prepare(Some(&sample), Some(blocked), now, || panic!());
        assert_eq!(
            status(&joints, now).blocked_reason.as_deref(),
            Some(blocked)
        );
        assert_eq!(
            joints.request_at(&begin, now).reason.as_deref(),
            Some(blocked)
        );
        joints.prepare(Some(&sample), None, now, || panic!());
        let accepted = joints.request_at(&begin, now + FRESH);
        assert!(accepted.accepted);
        assert!(!accepted.fresh);
        assert!(
            accepted
                .joints
                .iter()
                .all(|j| !j.enabled && j.target.is_none())
        );
        assert!(status(&joints, now).token.is_none());
        assert!(!joints.prepare(Some(&sample), Some(blocked), now, || panic!()));
        assert_eq!(status(&joints, now).error.as_deref(), Some(blocked));

        joints.prepare(Some(&sample), None, now, || panic!());
        assert!(joints.request_at(&begin, now).accepted);
        assert!(!joints.prepare(Some(&sample), None, now, || Err(IoError::Simulated)));
        assert!(status(&joints, now).error.unwrap().contains("卸力失败"));
    }

    #[test]
    fn one_explicit_target_only_powers_that_joint_and_slews_from_actual_position() {
        let (joints, mut safety, bus, now, token) = fixture();
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(
            bus.events.lock().unwrap().is_empty(),
            "begin and heartbeats never move anything"
        );
        assert!(
            joints
                .request_at(&op(JointsOp::Set, &token, 1, Some(30), Some(0.5)), now)
                .accepted
        );
        assert!(
            !status(&joints, now).joints[5].enabled,
            "accepted is queued, not completed IO"
        );
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert_eq!(
            *bus.events.lock().unwrap(),
            vec![
                Event::Position(5, 0.0),
                Event::Torque(5, true),
                Event::Position(5, 0.01)
            ]
        );
        let result = status(&joints, now);
        assert_eq!(result.joints.iter().filter(|j| j.enabled).count(), 1);
        assert_eq!(result.joints[5].target, Some(0.01));
        assert!(result.token.is_none());
    }

    #[test]
    fn rejects_limits_unknown_ids_stale_sequences_and_other_sessions_without_io() {
        let (joints, mut safety, bus, now, token) = fixture();
        for p in [
            op(
                JointsOp::Set,
                &token,
                1,
                Some(34),
                Some(std::f64::consts::PI),
            ),
            op(JointsOp::Set, &token, 1, Some(15), Some(0.0)),
            op(JointsOp::Set, &token, 1, Some(34), Some(f64::NAN)),
            op(JointsOp::Set, "old-token", 1, Some(34), Some(0.0)),
        ] {
            assert!(!joints.request_at(&p, now).accepted);
        }
        assert!(
            joints
                .request_at(&op(JointsOp::Keepalive, &token, 2, None, None), now)
                .accepted
        );
        assert!(
            !joints
                .request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.1)), now)
                .accepted
        );
        assert!(
            joints
                .request_at(&op(JointsOp::Keepalive, &token, 2, None, None), now)
                .accepted
        );
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(bus.events.lock().unwrap().is_empty());
        let result = status(&joints, now);
        assert_eq!(result.joints.len(), 15);
        assert_eq!(result.joints[MOUTH_INDEX].id, 34);
        assert_eq!(result.joints[MOUTH_INDEX].max, MOUTH_OPEN);
    }

    #[test]
    fn release_only_cuts_its_joint_and_old_session_cannot_release_a_new_one() {
        let (joints, mut safety, bus, now, token) = fixture();
        for (seq, id) in [(1, 30), (2, 34)] {
            assert!(
                joints
                    .request_at(&op(JointsOp::Set, &token, seq, Some(id), Some(0.0)), now)
                    .accepted
            );
        }
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        bus.events.lock().unwrap().clear();
        assert!(
            joints
                .request_at(&op(JointsOp::Release, &token, 3, Some(30), None), now)
                .accepted
        );
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert_eq!(*bus.events.lock().unwrap(), vec![Event::Torque(5, false)]);
        assert!(status(&joints, now).joints[MOUTH_INDEX].enabled);
        assert!(
            joints
                .request_at(&op(JointsOp::Release, &token, 4, None, None), now)
                .accepted
        );
        assert!(joints.active(), "reserve bus until shutdown completes");
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(!joints.active());
        let new = joints.request_at(
            &JointsParams {
                op: JointsOp::Begin,
                ..Default::default()
            },
            now,
        );
        assert!(new.accepted);
        assert_ne!(new.token.as_ref(), Some(&token));
        assert!(
            !joints
                .request_at(&op(JointsOp::Release, &token, 5, None, None), now)
                .accepted
        );
        assert!(joints.active());
    }

    #[test]
    fn lease_expiry_cuts_power_even_without_feedback() {
        for fresh in [true, false] {
            let (joints, mut safety, bus, now, token) = fixture();
            joints.request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.2)), now);
            joints.tick(&mut safety, true, Duration::from_millis(20), now);
            bus.events.lock().unwrap().clear();
            joints.tick(&mut safety, fresh, Duration::from_millis(20), now + LEASE);
            assert_eq!(
                *bus.events.lock().unwrap(),
                vec![Event::Torque(MOUTH_INDEX, false)]
            );
            assert!(!joints.active());
            assert!(
                !joints
                    .request_at(&op(JointsOp::Keepalive, &token, 2, None, None), now + LEASE)
                    .accepted
            );
        }
    }

    #[test]
    fn failed_seed_write_still_owns_possible_torque_and_retries_failed_shutdown() {
        let (joints, mut safety, bus, now, token) = fixture();
        bus.fail_write.store(true, Ordering::SeqCst);
        bus.fail_off.store(true, Ordering::SeqCst);
        joints.request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.1)), now);
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(joints.active());
        assert!(status(&joints, now).error.is_some());
        assert!(joints.blocks(&Call::RobotInit));
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(!joints.active());
        assert_eq!(
            *bus.events.lock().unwrap(),
            vec![
                Event::Position(MOUTH_INDEX, 0.0),
                Event::Torque(MOUTH_INDEX, false),
                Event::Torque(MOUTH_INDEX, false)
            ]
        );
    }

    #[test]
    fn software_ramp_waits_for_a_valid_read_without_losing_the_target() {
        for invalid in [false, true] {
            let (joints, mut safety, bus, now, token) = fixture();
            joints.request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.2)), now);
            joints.tick(&mut safety, true, Duration::from_millis(20), now);
            bus.events.lock().unwrap().clear();
            let at = if invalid {
                let mut sample = Sensors::default();
                sample.positions[0] = f64::NAN;
                joints.prepare(Some(&sample), None, now, || Ok(()));
                now
            } else {
                now + FRESH
            };
            // A transport-success flag cannot override an invalid/old measurement.
            joints.tick(&mut safety, true, Duration::from_millis(20), at);
            assert!(bus.events.lock().unwrap().is_empty());
            assert!(joints.active());
            joints.prepare(Some(&Sensors::default()), None, at, || panic!());
            joints.tick(&mut safety, true, Duration::from_millis(20), at);
            assert_eq!(
                *bus.events.lock().unwrap(),
                vec![Event::Position(MOUTH_INDEX, 0.02)]
            );
        }
    }

    #[test]
    fn profiled_servo_accepts_a_target_without_any_position_and_deduplicates_lost_replies() {
        let joints = Joints::default();
        let now = Instant::now();
        joints.prepare(None, None, now, || panic!());
        let begin = joints.request_at(
            &JointsParams {
                op: JointsOp::Begin,
                ..Default::default()
            },
            now,
        );
        let token = begin.token.unwrap();
        assert!(begin.joints.iter().all(|j| j.position.is_none()));
        joints.prepare(None, None, now, || Ok(()));
        let bus = Arc::new(Bus::default());
        bus.profiled.store(true, Ordering::SeqCst);
        let mut safety = Safety::new(Io(bus.clone()), FakeImu::new(), SafetyConfig::default());
        let set = op(JointsOp::Set, &token, 1, Some(34), Some(0.2));
        assert!(joints.request_at(&set, now).accepted);
        joints.tick(&mut safety, false, Duration::from_millis(20), now);
        let later = now + Duration::from_millis(500);
        assert!(joints.request_at(&set, later).accepted);
        assert!(
            !joints
                .request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.1)), later)
                .accepted
        );
        joints.tick(&mut safety, false, Duration::from_millis(20), later);
        assert_eq!(
            *bus.events.lock().unwrap(),
            vec![
                Event::Position(MOUTH_INDEX, 0.2),
                Event::Torque(MOUTH_INDEX, true)
            ]
        );
        assert!(
            joints
                .request_at(&op(JointsOp::Release, &token, 2, None, None), later)
                .accepted
        );
        joints.tick(&mut safety, false, Duration::from_millis(20), later);
        assert!(!joints.request_at(&set, later).accepted);
        assert_eq!(
            bus.events.lock().unwrap().last(),
            Some(&Event::Torque(MOUTH_INDEX, false))
        );
    }

    #[test]
    fn changed_measured_position_is_revalidated_before_first_power_or_position_write() {
        let (joints, mut safety, bus, now, token) = fixture();
        assert!(
            joints
                .request_at(&op(JointsOp::Set, &token, 1, Some(34), Some(0.2)), now)
                .accepted
        );
        let mut sample = Sensors::default();
        sample.positions[MOUTH_INDEX] = MOUTH_OPEN + 0.2;
        joints.prepare(Some(&sample), None, now, || Ok(()));
        joints.tick(&mut safety, true, Duration::from_millis(20), now);
        assert!(
            bus.events.lock().unwrap().is_empty(),
            "do not snap back from an invalid measured pose"
        );
        assert!(!joints.active());
        assert!(status(&joints, now).error.is_some());
    }

    #[test]
    fn blocks_all_other_motion_sources_but_keeps_status_stop_and_speech_off() {
        let (joints, _, _, _, _) = fixture();
        for (method, params) in [
            ("robot.move", serde_json::json!({})),
            ("robot.head", serde_json::json!({})),
            ("robot.pose", serde_json::json!({})),
            ("robot.mouth", serde_json::json!({})),
            ("robot.sound", serde_json::json!({"tag":"chirp"})),
            ("robot.do", serde_json::json!({"skill":"ground_pick"})),
            ("robot.enable", serde_json::json!({"on":true})),
            ("robot.init", serde_json::json!({})),
            ("robot.look", serde_json::json!({"x":1,"y":0,"z":0})),
            ("robot.setMode", serde_json::json!({"mode":"walk"})),
            ("robot.theremin", serde_json::json!({"active":true})),
            ("robot.chorale", serde_json::json!({"active":true})),
        ] {
            let request: duck_ipc_proto::Request = serde_json::from_value(
                serde_json::json!({"jsonrpc":"2.0","id":1,"method":method,"params":params}),
            )
            .unwrap();
            let call = request.as_call().unwrap();
            assert!(joints.blocks(&call), "{method}");
        }
        assert!(
            joints.blocks(&Call::RobotSpeech(duck_ipc_proto::FeatureParams {
                enabled: Some(true)
            }))
        );
        for call in [
            Call::RobotStop,
            Call::RobotHealth,
            Call::RobotRelax,
            Call::RobotSpeech(duck_ipc_proto::FeatureParams {
                enabled: Some(false),
            }),
        ] {
            assert!(!joints.blocks(&call));
        }
    }
}
