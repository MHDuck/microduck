//! Turning sensors and a command into joint targets — and scheduling the skills.
//!
//! Everything here is pure computation between [`duck_control::io::RobotIo::read`] and the
//! safety layer's `apply`. It holds no IO handle — by construction it cannot command a
//! motor, only propose targets.
//!
//! The tick, in order:
//!
//! ```text
//! skill windows ← advance / expire (roulade window, kick timer, ground-pick phase, sit↔stand rise)
//! command      ← the caller's smoothed command, re-encoded for the active skill
//! net          ← roulade > kick > ground pick > sit/rise > stand-by-magnitude > walk
//! action       ← ONNX
//! targets      ← home pose + action_scale × action
//! filters      ← optional first-order low-pass on head and legs
//! ```
//!
//! The priority chain and every numeric default come from `microduck_runtime`'s
//! `control_step`, which this replaces. Two of its subtleties are worth naming because they
//! are easy to "fix" by accident:
//!
//!  - **A kick window runs at standing tuning.** The kick's observation carries an all-zero
//!    command, and in the prototype the standing transition fires on exactly that — so a
//!    kick runs at `standing_action_scale` and the softened standing gain. Kept, because
//!    the kicks were tuned against it.
//!  - **The sitstand *rise* also runs at the standing gain** (its command is all-zero),
//!    while the *sit* does not (its posture flag makes the twist magnitude 1). Same
//!    mechanism, same reason.
//!
//! One deliberate divergence: the prototype tracks the standing action scale by
//! saving/restoring `action_scale` on transitions, which can leave a stale value behind
//! after a sit→stand cycle until the next walk. Here scale and gain are recomputed from
//! the active state every tick — same values on every path that matters, no leftovers.

use duck_control::model::NUM_JOINTS;
use duck_control::obs::{ACTION_LEN, Command, Observation};
use duck_control::policy::{Net, Policy, PolicyError, RouladeEncoding};
use std::time::{Duration, Instant};

/// Joint indices the head low-pass covers: neck_pitch, head_pitch, head_yaw, head_roll.
const HEAD_JOINTS: std::ops::Range<usize> = 5..9;

/// The ground pick hands back at this fraction of its cycle — the prototype's cutoff.
const GROUND_PICK_END_PHASE: f64 = 0.9;

/// How long the sitstand network rises (posture flag 0) before the main policy takes over.
const RISE_SECS: f64 = 0.5;

const STAND_DELAY_SECS: f64 = 1.0;
const HANDSTAND_SETUP: Duration = Duration::from_secs(5);
const HANDSTAND_DURATION: Duration = Duration::from_secs(30);
const HOP_DURATION: Duration = Duration::from_secs(1);
const HOP_UNWIND: Duration = Duration::from_millis(300);

#[derive(Clone, Copy)]
enum Motion {
    HandstandSetup(Instant),
    Handstand(Instant),
    Hop { until: Instant, pushing: bool },
    Hold,
}

fn upright(gravity_z: f64) -> bool {
    gravity_z.is_finite() && gravity_z <= -0.8
}

fn advance_stand_delay(net: Net, idle: bool, remaining: f64, dt: f64) -> f64 {
    match net {
        Net::Walk if idle => (remaining - dt).max(0.0),
        // After a ground pick, walk through the same idle delay before standing.
        Net::Walk | Net::GroundPick => STAND_DELAY_SECS,
        _ => 0.0,
    }
}

/// How recently a roulade request must have arrived, at the end of a roll, for another to
/// chain. The prototype chains on "X still held at the window boundary"; here the client
/// holds the button by re-sending the request every tick, so "held" is "a request landed
/// within the last few ticks". 150 ms is seven ticks — generous against a dropped packet,
/// far too short to mistake a fresh press for a hold.
const ROULADE_CHAIN_WINDOW: f64 = 0.15;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Tuning {
    /// Scales raw policy output before it becomes a joint offset. The prototype's current
    /// alpha default.
    pub action_scale: f64,
    /// The standing policy is trained to be applied whole.
    pub standing_action_scale: f64,
    /// Standing runs softer, at this fraction of the running gain. `--standing-kp-ratio`.
    pub standing_gain_ratio: f64,
    pub gain: u16,
    /// First-order low-pass on the head joints. `None` is no filtering. The alpha policies
    /// are trained without action filtering.
    pub head_lowpass: Option<f64>,
    /// Same, for the ten leg joints. Training is unfiltered.
    pub legs_lowpass: Option<f64>,
}

impl Default for Tuning {
    fn default() -> Self {
        Self {
            action_scale: 1.0,
            standing_action_scale: 1.0,
            standing_gain_ratio: 1.0,
            gain: 5,
            head_lowpass: None,
            legs_lowpass: None,
        }
    }
}

/// The scripted-skill numbers, resolved per mode by `params`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct SkillTuning {
    /// One ground-pick cycle, seconds.
    pub ground_pick_period: f64,
    pub ground_pick_action_scale: f64,
    /// Gain multiplier while the pick runs.
    pub ground_pick_gain_ratio: f64,
    /// How long a kick window stays on the kick network, seconds.
    pub kick_duration: f64,
    /// How long each requested roulade runs.
    pub roulade_duration: Duration,
    /// Action scale while a roulade runs.
    pub roulade_action_scale: f64,
    /// Gain multiplier while a roulade runs.
    pub roulade_gain_ratio: f64,
}

impl Default for SkillTuning {
    fn default() -> Self {
        Self {
            ground_pick_period: 4.0,
            ground_pick_action_scale: 1.0,
            ground_pick_gain_ratio: 1.0,
            kick_duration: 0.5,
            roulade_duration: Duration::from_secs(1),
            roulade_action_scale: 1.0,
            roulade_gain_ratio: 1.0,
        }
    }
}

/// One tick's worth of decisions, for the caller to act on and report.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Step {
    pub targets: [f64; NUM_JOINTS],
    /// Which network drove, as the wire label: `walk`, `stand`, `ground_pick`, `kick_left`,
    /// `kick_right`, `sit`, `rise`.
    pub label: &'static str,
    /// What the gain should be for this tick.
    pub gain: u16,
    /// A scripted move is mid-flight — the robot is moving regardless of the twist, so
    /// restarting the daemon now would put it on the floor.
    pub busy: bool,
}

/// Where the robot is in the sit↔stand cycle.
#[derive(Debug, Clone, Copy, PartialEq)]
enum Sit {
    Up,
    /// The sitstand network holds the seat (posture flag 1).
    Sitting,
    /// The sitstand network rises (posture flag 0) for the remaining seconds, then the
    /// main policy takes over.
    Rising {
        remaining: f64,
    },
}

pub struct Controller {
    policy: Policy,
    roller_recovery: Option<crate::roller_recovery::RollerRecovery>,
    roller_signal: [f64; 2],
    #[cfg(feature = "testlog")]
    pub testlog: Option<crate::testlog::Capture>,
    tuning: Tuning,
    skills: SkillTuning,
    /// Raw previous policy output, which the observation feeds back. Raw, not scaled: the
    /// policy was trained observing its own output, not the actuator command derived from
    /// it. Shared across every network, as the prototype shares it.
    last_action: [f32; ACTION_LEN],
    /// Previous filtered targets, kept only for the low-pass. `None` until the first tick,
    /// so the filter starts from reality rather than dragging up from zero.
    previous: Option<[f64; NUM_JOINTS]>,
    /// Ground-pick phase, 0..[`GROUND_PICK_END_PHASE`]. `None` when inactive.
    ground_pick: Option<f64>,
    /// An active kick window: which leg, and seconds remaining.
    kick: Option<(bool, f64)>,
    /// Time remaining in the current roll.
    roulade: Option<Duration>,
    motion: Option<Motion>,
    /// Seconds since a roulade request would still count as "the button is held" — counts
    /// down every tick, refreshed by each request that arrives while a roll runs. At the
    /// end of a roll, positive means chain another.
    roulade_chain: f64,
    roulade_reference: Option<[f64; 2]>,
    roulade_geometry: Option<duck_control::policy::RollGeometryState>,
    sit: Sit,
    stand_delay_remaining: f64,
    // Enter can request StandUp even when automatic standing is disabled.
    force_stand: bool,
}

fn roulade_skill_command(
    encoding: duck_control::policy::RouladeEncoding,
    elapsed_s: f64,
    quat: [f64; 4],
    reference: &mut Option<[f64; 2]>,
) -> Command {
    let twist = if matches!(encoding, duck_control::policy::RouladeEncoding::Zero) {
        [0.0; 3]
    } else {
        let axis = *reference
            .get_or_insert_with(|| duck_control::policy::RouladeEncoding::plane_reference(quat));
        encoding.twist(elapsed_s, quat, axis)
    };
    Command {
        twist,
        ..Command::default()
    }
}

fn roulade_state_command(
    elapsed_s: f64,
    quat: [f64; 4],
    geometry: &mut Option<duck_control::policy::RollGeometryState>,
) -> (Command, [f64; 2]) {
    let state = geometry.get_or_insert_with(|| duck_control::policy::RollGeometryState::new(quat));
    state.update(quat);
    let features = state.features(elapsed_s);
    (
        Command {
            twist: [features[0], features[1], features[2]],
            ..Command::default()
        },
        [features[3], features[4]],
    )
}

impl Controller {
    pub fn new(policy: Policy, tuning: Tuning, skills: SkillTuning) -> Self {
        Self {
            policy,
            roller_recovery: None,
            roller_signal: [0.0; 2],
            #[cfg(feature = "testlog")]
            testlog: None,
            tuning,
            skills,
            last_action: [0.0; ACTION_LEN],
            previous: None,
            ground_pick: None,
            kick: None,
            roulade: None,
            motion: None,
            roulade_chain: 0.0,
            roulade_reference: None,
            roulade_geometry: None,
            sit: Sit::Up,
            stand_delay_remaining: 0.0,
            force_stand: false,
        }
    }

    /// Opt in at construction only after the daemon has selected roller mode.
    pub fn with_roller_recovery(mut self, roller_mode: bool) -> Self {
        if roller_mode && self.policy.supports_roller_lift() {
            self.roller_recovery = Some(Default::default());
        }
        self
    }

    pub fn cancel_roller_lift(&mut self, now_us: u64) {
        self.roller_signal = [0.0; 2];
        if let Some(state) = &mut self.roller_recovery {
            state.invalidate(now_us);
        }
    }

    /// Only a fresh, permitted roller frame may extend the dwell or a lift.
    pub fn update_roller_lift(
        &mut self,
        now_us: u64,
        sample: Option<&duck_control::Sensors>,
        requested_vx: f64,
        effective_vx: f64,
    ) {
        let Some(state) = &mut self.roller_recovery else {
            return;
        };
        let Some(sensors) = sample else {
            self.cancel_roller_lift(now_us);
            return;
        };
        // Bus positions include the mouth, unlike the 14 policy actions.
        const LEFT: usize = 1;
        const RIGHT: usize = 11;
        const _: () = assert!(duck_control::model::JOINT_IDS[LEFT] == 21);
        const _: () = assert!(duck_control::model::JOINT_IDS[RIGHT] == 11);
        self.roller_signal = state.update(
            now_us,
            true,
            requested_vx,
            effective_vx,
            sensors.positions[LEFT],
            sensors.positions[RIGHT],
            sensors.imu.gravity,
            sensors.imu.gyro,
        );
    }

    /// Reset the feedback state.
    ///
    /// Called when the policy is re-enabled, so a robot that sat disabled for a minute does
    /// not resume with a stale action in its observation and a filter anchored to wherever
    /// it was before.
    pub fn reset(&mut self) {
        self.roller_signal = [0.0; 2];
        self.roulade_reference = None;
        self.roulade_geometry = None;
        self.last_action = [0.0; ACTION_LEN];
        self.previous = None;
        self.stand_delay_remaining = 0.0;
    }

    pub fn enable(&mut self) {
        self.roller_signal = [0.0; 2];
        self.roulade_reference = None;
        self.roulade_geometry = None;
        self.ground_pick = None;
        self.kick = None;
        self.roulade = None;
        self.motion = None;
        self.roulade_chain = 0.0;
        self.sit = Sit::Up;
        self.stand_delay_remaining = 0.0;
        self.force_stand = false;
    }

    pub fn walk(&mut self) {
        self.force_stand = false;
    }

    pub fn stand_up(&mut self) -> Result<(), &'static str> {
        if !self.policy.has_standing() {
            return Err("no stand-up policy loaded");
        }
        self.enable();
        self.force_stand = true;
        self.reset();
        Ok(())
    }

    pub fn has_sitstand(&self) -> bool {
        self.policy.has_sitstand()
    }

    pub fn is_sitting(&self) -> bool {
        self.sit == Sit::Sitting
    }

    pub fn allows_fall_recovery(&self) -> bool {
        !self.is_sitting()
            && self.ground_pick.is_none()
            && self.kick.is_none()
            && self.roulade.is_none()
            && self.motion.is_none()
    }

    /// A scripted move is mid-flight. Sitting itself is not busy — a seated robot is
    /// parked, not travelling.
    pub fn busy(&self) -> bool {
        self.ground_pick.is_some()
            || self.kick.is_some()
            || self.roulade.is_some()
            || self.motion.is_some()
            || matches!(self.sit, Sit::Rising { .. })
    }

    pub fn in_handstand(&self) -> bool {
        matches!(self.motion, Some(Motion::Handstand(_)))
    }

    pub fn preparing_handstand(&self) -> bool {
        matches!(self.motion, Some(Motion::HandstandSetup(_)))
    }

    pub fn motion_tilts(&self) -> bool {
        matches!(
            self.motion,
            Some(Motion::HandstandSetup(_) | Motion::Handstand(_) | Motion::Hop { .. })
        )
    }

    pub fn update_motion(
        &mut self,
        now: Instant,
        gravity_z: Option<f64>,
        stop: bool,
        obstacle: bool,
    ) {
        let Some(motion) = self.motion else { return };
        let is_upright = gravity_z.is_some_and(upright);
        let hold = (!is_upright).then_some(Motion::Hold);
        self.motion = match motion {
            Motion::Hold => hold,
            _ if stop => hold,
            Motion::HandstandSetup(until) if now >= until => hold,
            Motion::HandstandSetup(_) if gravity_z.is_some_and(|z| z.is_finite() && z >= 0.5) => {
                Some(Motion::Handstand(now + HANDSTAND_DURATION))
            }
            Motion::Handstand(until) if now >= until => hold,
            Motion::Hop { until, .. } if now >= until || obstacle => hold,
            Motion::Hop { until, .. } => Some(Motion::Hop {
                until,
                pushing: until - now > HOP_UNWIND,
            }),
            motion => Some(motion),
        };
    }

    pub fn start_motion(
        &mut self,
        net: Net,
        gravity_z: f64,
        now: Instant,
    ) -> Result<(), &'static str> {
        if !self.policy.has_motion(net) {
            return Err("no policy loaded for that motion");
        }
        if self.busy() || self.is_sitting() {
            return Err("motion requires an idle walking or standing policy");
        }
        if !upright(gravity_z) {
            return Err("stand upright before starting this motion");
        }
        self.walk();
        self.motion = Some(if net == Net::Handstand {
            Motion::HandstandSetup(now + HANDSTAND_SETUP)
        } else {
            Motion::Hop {
                until: now + HOP_DURATION + HOP_UNWIND,
                pushing: true,
            }
        });
        Ok(())
    }

    /// Start a one-shot ground pick. The prototype gates the trigger on nothing but the
    /// network existing and the move not already running — a pick can even preempt a kick's
    /// tail, and that stays as it was.
    pub fn start_ground_pick(&mut self) -> Result<(), &'static str> {
        if !self.policy.has_ground_pick() {
            return Err("no ground-pick policy loaded");
        }
        if self.motion.is_some() {
            return Err("another motion is running");
        }
        if self.ground_pick.is_some() {
            return Err("ground pick already running");
        }
        self.ground_pick = Some(0.0);
        self.force_stand = false;
        Ok(())
    }

    pub fn ground_pick_elapsed(&self) -> Option<f64> {
        self.ground_pick
            .map(|phase| phase * self.skills.ground_pick_period)
    }

    /// Start a kick window. Blocked while any scripted move runs, as the prototype blocks it.
    pub fn start_kick(&mut self, left: bool) -> Result<(), &'static str> {
        if !self.policy.has_kick(left) {
            return Err("no kick policy loaded for that leg");
        }
        if self.motion.is_some()
            || self.kick.is_some()
            || self.ground_pick.is_some()
            || self.roulade.is_some()
        {
            return Err("a scripted move is already running");
        }
        self.kick = Some((left, self.skills.kick_duration));
        Ok(())
    }

    /// A roulade request: start a roll, or — arriving while one runs — keep the chain alive.
    ///
    /// `Ok(true)` started a roll; `Ok(false)` refreshed a running one (the caller should
    /// stay quiet: a held button lands here fifty times a second). The prototype gates the
    /// X press on nothing but the ground pick — a roulade can preempt a kick's tail or roll
    /// out of the seat, and both stay as they were.
    pub fn request_roulade(&mut self) -> Result<bool, &'static str> {
        if self.roulade.is_some() {
            self.roulade_chain = ROULADE_CHAIN_WINDOW;
            return Ok(false);
        }
        if !self.policy.has_roulade() {
            return Err("no roulade policy loaded");
        }
        if self.motion.is_some() {
            return Err("another motion is running");
        }
        if self.ground_pick.is_some() {
            return Err("a ground pick is running");
        }
        self.roulade = Some(self.skills.roulade_duration);
        self.roulade_reference = None;
        self.roulade_geometry = None;
        self.roulade_chain = 0.0;
        Ok(true)
    }

    /// Sit if standing, stand if sitting. Refused mid-rise, as the prototype refuses it
    /// while a stand transition is in flight.
    pub fn sit_toggle(&mut self) -> Result<&'static str, &'static str> {
        if self.motion.is_some() {
            return Err("another motion is running");
        }
        match self.sit {
            Sit::Up => {
                if !self.policy.has_sitstand() {
                    return Err("no sitstand policy loaded");
                }
                self.sit = Sit::Sitting;
                Ok("sit")
            }
            Sit::Sitting => {
                self.sit = Sit::Rising {
                    remaining: RISE_SECS,
                };
                Ok("stand")
            }
            Sit::Rising { .. } => Err("already standing up"),
        }
    }

    /// Engage the sit for the shutdown sequence. The caller owns the timing (sit for a few
    /// seconds, then cut torque and power off); this just puts the sitstand network in
    /// charge with the posture flag at 1.
    pub fn begin_shutdown_sit(&mut self) {
        self.sit = Sit::Sitting;
    }

    /// Seated boot: the robot powered on already sitting, so rise via the sitstand network
    /// instead of dragging the legs through a linear ramp to the standing pose.
    pub fn begin_boot_rise(&mut self) {
        self.sit = Sit::Rising {
            remaining: RISE_SECS,
        };
    }

    /// One tick.
    ///
    /// `body_active` says a client is holding the body-pose mode: the twist is zeroed and
    /// the standing network drives (by magnitude where it is selectable, forced where it is
    /// reserved), exactly as the prototype's B-button mode behaves.
    ///
    /// `scale_mult` multiplies the action scale — voltage adaptation, 1.0 when off.
    pub fn step(
        &mut self,
        sensors: &duck_control::Sensors,
        command: &Command,
        body_active: bool,
        dt: f64,
        scale_mult: f64,
    ) -> Result<Step, PolicyError> {
        // Expire windows first, so a tick after the deadline runs the next thing rather
        // than one more frame of a finished move — the prototype checks its timers at the
        // same point relative to inference.
        if let Some((_, remaining)) = self.kick
            && remaining <= 0.0
        {
            self.kick = None;
        }
        // The end of a roll is a fork, as the prototype forks it: the button still held
        // (a request landed within the chain window) restarts the window — the policy
        // re-initiates a roll from wherever it landed — and released hands back.
        if self.roulade == Some(Duration::ZERO) {
            self.roulade_reference = None;
            self.roulade_geometry = None;
            self.roulade = if self.roulade_chain > 0.0 {
                Some(self.skills.roulade_duration)
            } else {
                None
            };
        }
        if let Sit::Rising { remaining } = self.sit
            && remaining <= 0.0
        {
            self.sit = Sit::Up;
        }

        if matches!(self.motion, Some(Motion::HandstandSetup(_) | Motion::Hold)) {
            return Ok(Step {
                targets: self.previous.unwrap_or(sensors.positions),
                label: if matches!(self.motion, Some(Motion::HandstandSetup(_))) {
                    "handstand_setup"
                } else {
                    "motion_hold"
                },
                gain: self.tuning.gain,
                busy: true,
            });
        }

        // Re-encode the command for the active skill and pick the network.
        let mut roulade_tail = None;
        let (net, effective, label) = if let Some(Motion::Handstand(_)) = self.motion {
            (Net::Handstand, Command::default(), "handstand")
        } else if let Some(Motion::Hop { pushing, .. }) = self.motion {
            let mut command = Command::default();
            command.twist[0] = if pushing { 1.0 } else { 0.0 };
            (Net::HopStable, command, "hop_stable")
        } else if let Some(remaining) = self.roulade {
            let elapsed_s = (self.skills.roulade_duration - remaining).as_secs_f64();
            let encoding = self.policy.roulade_encoding();
            let command = if matches!(encoding, RouladeEncoding::RollState { .. }) {
                let (command, tail) =
                    roulade_state_command(elapsed_s, sensors.imu.quat, &mut self.roulade_geometry);
                roulade_tail = Some(tail);
                command
            } else {
                roulade_skill_command(
                    encoding,
                    elapsed_s,
                    sensors.imu.quat,
                    &mut self.roulade_reference,
                )
            };
            (Net::Roulade, command, "roulade")
        } else if let Some((left, _)) = self.kick {
            // The kick networks are trained with every command slot at zero — head and
            // body included, whatever the client is holding.
            let net = if left { Net::KickLeft } else { Net::KickRight };
            let label = if left { "kick_left" } else { "kick_right" };
            (net, Command::default(), label)
        } else if let Some(phase) = self.ground_pick {
            // The twist slots carry the phase encoding; head and body are zero-padded,
            // mirroring the training env's `zero_command_padding`.
            let angle = std::f64::consts::TAU * phase;
            let c = Command {
                twist: [angle.cos(), angle.sin(), 0.0],
                ..Command::default()
            };
            (Net::GroundPick, c, "ground_pick")
        } else {
            let mut c = *command;
            match self.sit {
                // The posture flag rides the twist vx slot: 1 = sit, 0 = stand. Head and
                // body slots stay live — the prototype keeps them in the buffer too.
                Sit::Sitting => {
                    c.twist = [1.0, 0.0, 0.0];
                    (Net::SitStand, c, "sit")
                }
                Sit::Rising { .. } => {
                    c.twist = [0.0; 3];
                    (Net::SitStand, c, "rise")
                }
                Sit::Up => {
                    if body_active {
                        c.twist = [0.0; 3];
                    }
                    let standing = self.force_stand
                        || (self.policy.will_stand(c.twist_magnitude())
                            && self.stand_delay_remaining <= 0.0)
                        || (body_active && self.policy.has_standing());
                    if standing {
                        (Net::Stand, c, "stand")
                    } else {
                        (Net::Walk, c, "walk")
                    }
                }
            }
        };

        let alignment = self.policy.joint_alignment(net);
        let policy_positions = alignment.policy_positions(&sensors.positions);
        let mut observation = Observation::build(
            &sensors.imu,
            &policy_positions,
            &sensors.velocities,
            &alignment.home,
            &self.last_action,
            &effective,
        );
        let roller_signal = std::mem::take(&mut self.roller_signal);
        if let Some(tail) = roulade_tail {
            observation = observation.with_roulade_state_tail(tail);
        } else if net == Net::Walk && self.roller_recovery.is_some() && !body_active {
            observation = observation.with_roller_lift(roller_signal);
        }

        #[cfg(feature = "testlog")]
        let recording = self
            .testlog
            .as_mut()
            .filter(|capture| capture.enabled)
            .and_then(|capture| {
                let selected = capture.selected(net)?;
                Some((
                    capture,
                    selected,
                    crate::testlog::unix_us(),
                    std::time::Instant::now(),
                ))
            });

        let result = self.policy.infer(&observation, net);
        #[cfg(feature = "testlog")]
        let sample = recording.map(|(capture, (model, kind), unix_us, at)| {
            &mut capture
                .sample
                .insert(crate::testlog::Sample {
                    model,
                    kind,
                    inference: crate::testlog::Inference {
                        unix_us,
                        inference_us: at.elapsed().as_micros() as u64,
                        observation,
                        effective_twist: effective.twist,
                        action: result.as_ref().ok().copied(),
                        inference_error: result.as_ref().err().map(ToString::to_string),
                        scale: None,
                        unfiltered_rad: None,
                        filtered_rad: None,
                    },
                })
                .inference
        });
        let action = result?;
        self.last_action = action;

        // Scale and gain follow the active state, recomputed every tick. "Standing tuning"
        // applies whenever the *effective* command is inside the standing threshold and the
        // standing network exists — which is how a kick window and the sitstand rise end up
        // at standing gain in the prototype, so they do here too.
        let standing_tuned = matches!(net, Net::Stand)
            || (matches!(net, Net::KickLeft | Net::KickRight | Net::SitStand)
                && self.policy.will_stand(effective.twist_magnitude()));
        let (scale, gain) = match net {
            Net::Handstand | Net::HopStable => (1.0, self.tuning.gain),
            Net::Roulade => (
                self.skills.roulade_action_scale,
                (self.tuning.gain as f64 * self.skills.roulade_gain_ratio).round() as u16,
            ),
            Net::GroundPick => (
                self.skills.ground_pick_action_scale,
                (self.tuning.gain as f64 * self.skills.ground_pick_gain_ratio).round() as u16,
            ),
            Net::SitStand => (
                // The prototype's `start_sit_toggle` pins the scale at 1.0 for the whole
                // sit/rise cycle.
                1.0,
                if standing_tuned {
                    (self.tuning.gain as f64 * self.tuning.standing_gain_ratio).round() as u16
                } else {
                    self.tuning.gain
                },
            ),
            _ if standing_tuned => (
                self.tuning.standing_action_scale,
                (self.tuning.gain as f64 * self.tuning.standing_gain_ratio).round() as u16,
            ),
            _ => (self.tuning.action_scale, self.tuning.gain),
        };
        let scale = scale * scale_mult;

        let mut targets = alignment.servo_targets(&action, scale);
        #[cfg(feature = "testlog")]
        let unfiltered = targets;

        if let Some(previous) = self.previous {
            let (head_alpha, legs_alpha) = if net == Net::HopStable {
                // The forward-hop deployment contract specifies these target filters.
                (Some(0.5), None)
            } else {
                (self.tuning.head_lowpass, self.tuning.legs_lowpass)
            };
            if let Some(alpha) = head_alpha {
                for joint in HEAD_JOINTS {
                    targets[joint] = alpha * targets[joint] + (1.0 - alpha) * previous[joint];
                }
            }
            if let Some(alpha) = legs_alpha {
                for (joint, target) in targets.iter_mut().enumerate() {
                    if HEAD_JOINTS.contains(&joint) || joint == duck_control::model::MOUTH_INDEX {
                        continue;
                    }
                    *target = alpha * *target + (1.0 - alpha) * previous[joint];
                }
            }
        }
        self.previous = Some(targets);
        #[cfg(feature = "testlog")]
        if let Some(sample) = sample {
            sample.scale = Some(scale);
            sample.unfiltered_rad = Some(unfiltered);
            sample.filtered_rad = Some(targets);
        }

        // Advance the windows, after the tick that used them — the prototype advances its
        // phase after the motor write.
        self.stand_delay_remaining = advance_stand_delay(
            net,
            self.policy.will_stand(effective.twist_magnitude()),
            self.stand_delay_remaining,
            dt,
        );
        if let Some(phase) = self.ground_pick.as_mut() {
            *phase += dt / self.skills.ground_pick_period;
            if *phase >= GROUND_PICK_END_PHASE {
                self.ground_pick = None;
            }
        }
        if let Some((_, remaining)) = self.kick.as_mut() {
            *remaining -= dt;
        }
        if let Some(remaining) = self.roulade.as_mut() {
            *remaining = remaining.saturating_sub(Duration::from_secs_f64(dt));
            self.roulade_chain = (self.roulade_chain - dt).max(0.0);
        }
        if let Sit::Rising { remaining } = &mut self.sit {
            *remaining -= dt;
        }

        Ok(Step {
            targets,
            label,
            gain,
            busy: self.busy(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use duck_control::model::DEFAULT_POSITION;

    #[test]
    fn roller_lift_is_opt_in_and_reaches_the_walk_model_for_one_tick_only() {
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../policies");
        let lift = std::env::var_os("MICRODUCK_ROLLER_VERIFY_MODEL")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|| root.join("rollerswalk_v2.2.onnx"));
        for (walk, roller, enabled) in [
            (root.join("rollerswalk_v2.1.onnx"), true, false),
            (lift.clone(), false, false),
            (lift, true, true),
        ] {
            if !walk.is_file() {
                continue;
            }
            let paths = duck_control::policy::PolicyPaths {
                walk,
                ..Default::default()
            };
            let policy = match Policy::load(&paths, 0.05) {
                Err(PolicyError::RuntimeMissing { .. }) => return,
                result => result.unwrap(),
            };
            let mut c = Controller::new(policy, Tuning::default(), SkillTuning::default())
                .with_roller_recovery(roller);
            assert_eq!(c.roller_recovery.is_some(), enabled);
            let mut sensors = duck_control::Sensors {
                positions: DEFAULT_POSITION,
                ..Default::default()
            };
            sensors.positions[1] = 0.32;
            sensors.positions[11] = -0.29;
            sensors.imu.gravity = [0.0, 0.0, -1.0];
            let command = Command {
                twist: [0.2, 0.0, 0.0],
                ..Default::default()
            };
            let alignment = c.policy.joint_alignment(Net::Walk);
            for t in 0..70 {
                // Drop the fresh sample halfway through the lift, while the
                // ordinary control loop can still infer from a coasted sample.
                let fresh = (t != 69).then_some(&sensors);
                c.update_roller_lift(t * 20_000, fresh, 0.2, 0.2);
                let expected = if enabled && (59..69).contains(&t) {
                    [(t - 59) as f64 / 18.0, 1.0]
                } else {
                    [0.0; 2]
                };
                assert_eq!(c.roller_signal, expected);
                let obs = Observation::build(
                    &sensors.imu,
                    &alignment.policy_positions(&sensors.positions),
                    &sensors.velocities,
                    &alignment.home,
                    &c.last_action,
                    &command,
                )
                .with_roller_lift(expected);
                let action = c.policy.infer(&obs, Net::Walk).unwrap();
                let step = c.step(&sensors, &command, false, 0.02, 1.0).unwrap();
                assert_eq!(step.label, "walk");
                assert_eq!(c.roller_signal, [0.0; 2]);
                for (actual, expected) in c.last_action.iter().zip(action) {
                    assert!((actual - expected).abs() < 1e-5, "roller tick {t}");
                }
            }
        }
    }

    #[test]
    fn new_motions_use_the_packaged_models_and_return_to_walk() {
        // This is a real inference test when the host ONNX Runtime is available.
        let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../policies");
        let paths = duck_control::policy::PolicyPaths {
            walk: root.join("walk_v2.14.onnx"),
            stand: Some(root.join("standup_v3.4.onnx")),
            handstand: Some(root.join("handstand.onnx")),
            hop_stable: Some(root.join("hop_stable.onnx")),
            ..Default::default()
        };
        let policy = match Policy::load(&paths, 0.05) {
            Err(PolicyError::RuntimeMissing { .. }) => return,
            result => result.unwrap(),
        };
        let mut controller = Controller::new(policy, Tuning::default(), SkillTuning::default());
        let mut sensors = duck_control::Sensors {
            positions: DEFAULT_POSITION,
            ..Default::default()
        };
        let now = Instant::now();
        sensors.imu.gravity = [0.0, 0.0, -1.0];
        let zero = Command::default();
        let label = |controller: &mut Controller, sensors: &duck_control::Sensors| {
            controller
                .step(sensors, &zero, false, 0.02, 1.0)
                .unwrap()
                .label
        };
        controller.stand_up().unwrap();
        assert!(controller.start_motion(Net::HopStable, 0.0, now).is_err());
        controller.start_motion(Net::HopStable, -1.0, now).unwrap();
        assert!(controller.start_motion(Net::Handstand, -1.0, now).is_err());
        for i in 0..65 {
            controller.update_motion(
                now + Duration::from_millis(i * 20),
                Some(-1.0),
                false,
                false,
            );
            let net = Net::HopStable;
            let alignment = controller.policy.joint_alignment(net);
            let observation = Observation::build(
                &sensors.imu,
                &alignment.policy_positions(&sensors.positions),
                &sensors.velocities,
                &alignment.home,
                &controller.last_action,
                &Command {
                    twist: [if i < 50 { 1.0 } else { 0.0 }, 0.0, 0.0],
                    ..zero
                },
            );
            let expected = controller.policy.infer(&observation, net).unwrap();
            assert_eq!(label(&mut controller, &sensors), "hop_stable");
            assert_eq!(controller.last_action, expected, "hop tick {i}");
        }
        let now = now + HOP_DURATION + HOP_UNWIND;
        controller.update_motion(now, Some(-1.0), false, false);
        assert_eq!(label(&mut controller, &sensors), "stand");

        controller.start_motion(Net::Handstand, -1.0, now).unwrap();
        assert_eq!(label(&mut controller, &sensors), "handstand_setup");
        let now = now + HANDSTAND_SETUP;
        controller.update_motion(now, Some(-1.0), false, false);
        assert_eq!(label(&mut controller, &sensors), "stand");

        controller.start_motion(Net::Handstand, -1.0, now).unwrap();
        sensors.imu.gravity[2] = 1.0;
        let inverted_at = now + Duration::from_secs(1);
        controller.update_motion(inverted_at, Some(1.0), false, false);
        assert_eq!(label(&mut controller, &sensors), "handstand");
        assert!(
            matches!(controller.motion, Some(Motion::Handstand(until)) if until == inverted_at + HANDSTAND_DURATION)
        );
        controller.update_motion(inverted_at, Some(1.0), true, false);
        assert!(!controller.motion_tilts());
        assert_eq!(label(&mut controller, &sensors), "motion_hold");
        sensors.imu.gravity[2] = -1.0;
        controller.update_motion(inverted_at, Some(-1.0), false, false);
        assert_eq!(label(&mut controller, &sensors), "stand");
    }

    #[test]
    fn roulade_model_uses_the_roll_clock_and_raw_action_history() {
        let Some(model) = std::env::var_os("MICRODUCK_ROULADE_VERIFY_MODEL") else {
            return;
        };
        let paths = duck_control::policy::PolicyPaths {
            walk: model.clone().into(),
            roulade: Some(model.into()),
            ..Default::default()
        };
        let policy = Policy::load(&paths, 0.05).unwrap();
        let stateful = match policy.roulade_encoding() {
            RouladeEncoding::RollState { period_s: 5.0 } => true,
            RouladeEncoding::ElapsedPlane { period_s: 5.0 } => false,
            encoding => panic!("expected a five-second phase, got {encoding:?}"),
        };
        let mut c = Controller::new(policy, Tuning::default(), SkillTuning::default());
        let mut sensors = duck_control::Sensors {
            positions: DEFAULT_POSITION,
            ..Default::default()
        };
        let command = Command::default();
        c.step(&sensors, &command, false, 0.02, 1.).unwrap();
        let mut previous = c.last_action;
        assert!(c.request_roulade().unwrap());
        for i in 0..50 {
            let degrees = i.min(12) as f64 * 32.;
            let angle = degrees.to_radians();
            sensors.imu.quat = [(angle / 2.).cos(), 0., (angle / 2.).sin(), 0.];
            sensors.imu.gravity = [angle.sin(), 0., -angle.cos()];
            if i == 3 {
                assert!(!c.request_roulade().unwrap());
            }
            let alignment = c.policy.joint_alignment(Net::Roulade);
            let progress = if stateful { degrees / 360. } else { 0. };
            let turn = if stateful && degrees >= 330. { 1. } else { 0. };
            let expected_obs = Observation::build(
                &sensors.imu,
                &alignment.policy_positions(&sensors.positions),
                &sensors.velocities,
                &alignment.home,
                &previous,
                &Command {
                    twist: [i as f64 * 0.02 / 5., progress, 0.],
                    ..Default::default()
                },
            )
            .with_roulade_state_tail([0., turn]);
            let expected = c.policy.infer(&expected_obs, Net::Roulade).unwrap();
            let step = c.step(&sensors, &command, false, 0.02, 1.).unwrap();
            assert_eq!(step.label, "roulade");
            for (actual, expected) in c.last_action.iter().zip(expected) {
                assert!((actual - expected).abs() < 1e-5, "roll tick {i}");
            }
            previous = c.last_action;
        }
        let next = c.step(&sensors, &command, false, 0.02, 1.).unwrap();
        assert_ne!(next.label, "roulade");
        assert!(c.request_roulade().unwrap());
        assert_eq!(c.roulade, Some(Duration::from_secs(1)));
        assert!(c.roulade_reference.is_none() && c.roulade_geometry.is_none());
    }

    #[test]
    fn stateful_roll_packs_all_five_features_and_restarts_only_on_new_geometry() {
        let mut geometry = None;
        let identity = [1.0, 0.0, 0.0, 0.0];
        let (start, tail) = roulade_state_command(0.0, identity, &mut geometry);
        assert_eq!(start, Command::default());
        assert_eq!(tail, [0.0, 0.0]);
        let mut current = start;
        let mut current_tail = tail;
        for degrees in (30..=360).step_by(30) {
            let half = (degrees as f64).to_radians() / 2.0;
            (current, current_tail) =
                roulade_state_command(2.0, [half.cos(), 0.0, half.sin(), 0.0], &mut geometry);
        }
        assert!((current.twist[1] - 1.0).abs() < 1e-12);
        assert_eq!(current_tail[1], 1.0);
        assert_eq!(current.head, [0.0; 4]);
        assert_eq!(current.body, Default::default());
        let imu = duck_control::imu::ImuData {
            quat: identity,
            gyro: [0.0; 3],
            gravity: [0.0, 0.0, -1.0],
        };
        let obs = Observation::build(
            &imu,
            &DEFAULT_POSITION,
            &[0.0; NUM_JOINTS],
            &DEFAULT_POSITION,
            &[0.0; ACTION_LEN],
            &current,
        )
        .with_roulade_state_tail(current_tail);
        let o = obs.as_slice();
        assert_eq!(o[48], 0.4);
        assert_eq!(o[49], 1.0);
        assert_eq!(o[50], 0.0);
        assert_eq!(&o[51..55], &[0.0; 4]);
        assert_eq!(o[55], 0.0);
        assert_eq!(o[56], 1.0);
        assert_eq!(&o[57..61], &[0.0; 4]);
        geometry = None;
        let (restart, tail) = roulade_state_command(0.0, identity, &mut geometry);
        assert_eq!(restart, Command::default());
        assert_eq!(tail, [0.0, 0.0]);
    }

    #[test]
    fn encoded_roll_keeps_first_heading_and_legacy_keeps_zero_commands() {
        use duck_control::policy::RouladeEncoding;
        let encoding = RouladeEncoding::ElapsedPlane { period_s: 5.0 };
        let mut reference = None;
        let identity = [1.0, 0.0, 0.0, 0.0];
        assert_eq!(
            roulade_skill_command(encoding, 0.0, identity, &mut reference).twist,
            [0.0; 3]
        );
        let angle = -std::f64::consts::FRAC_PI_4;
        let yaw = [(angle / 2.0).cos(), 0.0, 0.0, (angle / 2.0).sin()];
        let c = roulade_skill_command(encoding, 2.5, yaw, &mut reference);
        assert_eq!(c.twist[0], 0.5);
        assert!((c.twist[1] - angle.sin()).abs() < 1e-12);
        assert!((c.twist[2] - (angle.cos() - 1.0)).abs() < 1e-12);
        assert_eq!(reference, Some([0.0, 1.0]));
        reference = None;
        assert!(
            roulade_skill_command(encoding, 0.0, yaw, &mut reference)
                .twist
                .iter()
                .all(|v| v.abs() < 1e-12)
        );
        reference = None;
        assert_eq!(
            roulade_skill_command(RouladeEncoding::Zero, 1.0, yaw, &mut reference).twist,
            [0.0; 3]
        );
        assert!(reference.is_none());
    }

    #[test]
    fn ground_pick_waits_for_one_idle_second_before_standing() {
        let dt = 0.02;
        let mut remaining = advance_stand_delay(Net::GroundPick, false, 0.0, dt);
        assert_eq!(remaining, STAND_DELAY_SECS);

        for _ in 0..49 {
            remaining = advance_stand_delay(Net::Walk, true, remaining, dt);
            assert!(remaining > 0.0, "must keep walking until 1 second passes");
        }
        remaining = advance_stand_delay(Net::Walk, true, remaining, dt);
        assert_eq!(remaining, 0.0, "standing is allowed after 1 idle second");
    }

    #[test]
    fn walking_restarts_the_delay_and_other_skills_keep_their_handoff() {
        let dt = 0.04;
        let remaining = advance_stand_delay(Net::GroundPick, false, 0.0, dt);
        let remaining = advance_stand_delay(Net::Walk, true, remaining, 1.0);
        assert_eq!(advance_stand_delay(Net::Walk, false, remaining, dt), 1.0);
        for net in [
            Net::SitStand,
            Net::Stand,
            Net::KickLeft,
            Net::KickRight,
            Net::Roulade,
        ] {
            assert_eq!(advance_stand_delay(net, true, remaining, dt), 0.0);
        }
    }

    /// The prototype's **current alpha configuration** — its built-in defaults, which the
    /// installer deliberately passes no flags to override. The filters are ON at the values
    /// the policies are trained with; changing any of these silently changes how the robot
    /// moves relative to the thing it replaces.
    #[test]
    fn the_defaults_match_the_prototype() {
        let t = Tuning::default();
        assert_eq!(t.action_scale, 1.0);
        assert_eq!(t.standing_action_scale, 1.0);
        assert_eq!(t.standing_gain_ratio, 1.0);
        assert_eq!(t.head_lowpass, None, "training has no action low-pass");
        assert_eq!(t.legs_lowpass, None, "training has no action low-pass");

        let s = SkillTuning::default();
        assert_eq!(s.ground_pick_period, 4.0);
        assert_eq!(s.ground_pick_action_scale, 1.0);
        assert_eq!(s.ground_pick_gain_ratio, 1.0);
        assert_eq!(s.kick_duration, 0.5);
        assert_eq!(s.roulade_duration, Duration::from_secs(1));
        assert_eq!(s.roulade_action_scale, 1.0);
        assert_eq!(
            s.roulade_gain_ratio, 1.0,
            "a roll runs at full walking gain"
        );
    }

    /// Standing must drop the gain. Running the standing policy at walking stiffness is a
    /// visibly different robot, and the ratio is the prototype's.
    #[test]
    fn standing_softens_the_gain() {
        let t = Tuning::default();
        let standing_gain = (t.gain as f64 * t.standing_gain_ratio).round() as u16;
        assert_eq!(standing_gain, 5);
        assert_eq!(standing_gain, t.gain);
    }

    /// Keep the inherited master timings; the Roulade adapter must not retune them.
    #[test]
    fn the_ground_pick_cutoff_is_the_prototypes() {
        assert_eq!(GROUND_PICK_END_PHASE, 0.9);
    }

    #[test]
    fn sitstand_rises_for_half_a_second() {
        assert_eq!(RISE_SECS, 0.5);
    }
}
