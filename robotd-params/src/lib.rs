//! `robotd`'s startup parameters: the schema, the defaults, and the validation.
//!
//! A file rather than a wall of CLI flags — the prototype grew 142 of them and most were
//! variants, dead skills and dead sensors, all of which are gone. **Read once at startup,
//! not watched**; live reload is deferred (`docs/design/robotd-design.md` §4.2). That fact
//! is load-bearing for tooling: *any* change to the file requires a `robotd` restart, so an
//! editor never has to ask which keys are live.
//!
//! It lives outside `releases/<ver>/` so it survives an update *and* a rollback: this is
//! per-robot configuration, not shipped defaults (`architecture.md` §3).
//!
//! A crate of its own rather than a module of `robotd`, for one consumer: `robotctl
//! configure` edits the file interactively, and doing that against a copied schema is how a
//! copied schema drifts. [`registry`] is the machine-readable index of every key — what it
//! is, what it defaults to, what values it takes — and its completeness is enforced by a
//! test that walks [`Params`]'s own serialization, so a new section cannot be added without
//! the registry (and therefore the editor) learning about it.

mod imu_mount;
pub mod registry;
pub use imu_mount::{IMU_MOUNTING_LABELS, ImuMounting};

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// Where a release is mounted. Policy paths default under here, so an ordinary update
/// carries the policy with the binaries that were trained against it.
pub const RELEASE_DIR: &str = "/opt/robot/daemon/current";

/// Where a provisioned robot keeps it, alongside the updater's own config.
pub const DEFAULT_PATH: &str = "/etc/robot/robotd.toml";

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Params {
    pub platform: Platform,
    pub bus: Bus,
    pub imu: Imu,
    pub control: Control,
    pub update_gate: UpdateGate,
    pub policy: PolicyParams,
    pub safety: SafetyParams,
    pub tof: TofParams,
    pub audio: AudioParams,
    pub theremin: ThereminParams,
    pub chorale: ChoraleParams,
    pub media: MediaParams,
    pub detect: DetectParams,
}

/// The one video mode a robot streams in, as a name rather than four numbers.
///
/// **Frame size, rate and a matching bitrate move together or not at all.** They are not
/// independent settings: 1080p at the 2 Mb/s that suits 720p is a smear, and 720p at 6 Mb/s
/// spends a link's headroom on nothing. Offering `width`, `height`, `fps` and `bitrate` as four
/// keys would make every wrong combination of them expressible — including the ones the capture
/// path cannot produce at all, and a pipeline that will not start costs the WebRTC *control*
/// channel along with the video, because the two are bundled (`remote-webrtc.md`).
///
/// So the ladder is fixed, and every rung is 16:9 — the sensor's own aspect. A mode that changed
/// the shape of the picture would be cropping or squashing rather than lowering quality, which is
/// not what anybody picking "smaller" is asking for.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum Quality {
    /// The sensor's full frame. The most detail, and the rung least likely to hold 30 fps on
    /// this ISP path — [`MediaParams`] says what is measured and what is not.
    #[serde(rename = "1080p30")]
    Q1080p30,
    /// What every measurement in `mediad` was taken at, and the default.
    #[default]
    #[serde(rename = "720p30")]
    Q720p30,
    /// Same picture, half the frames: the rung for a link that cannot carry 30.
    #[serde(rename = "720p15")]
    Q720p15,
    /// Small and cheap, for a bad link or a busy CPU.
    #[serde(rename = "360p30")]
    Q360p30,
}

/// Every mode, in the order an editor cycles them — and the strings the file uses.
///
/// One list, so the registry's choices, the file's values and [`Quality`] itself cannot disagree;
/// [`tests::every_quality_label_round_trips`] pins it to the enum in both directions.
pub const QUALITY_LABELS: &[&str] = &["1080p30", "720p30", "720p15", "360p30"];

impl Quality {
    /// The modes, in [`QUALITY_LABELS`] order.
    pub const ALL: [Quality; 4] = [
        Quality::Q1080p30,
        Quality::Q720p30,
        Quality::Q720p15,
        Quality::Q360p30,
    ];

    /// The name this mode has in the file.
    pub fn label(self) -> &'static str {
        match self {
            Quality::Q1080p30 => "1080p30",
            Quality::Q720p30 => "720p30",
            Quality::Q720p15 => "720p15",
            Quality::Q360p30 => "360p30",
        }
    }

    /// Frame size in pixels. Every rung is 16:9 and every dimension is a multiple of 8, which
    /// is what the ISP's scaler and the encoder's macroblocks both want.
    pub fn size(self) -> (u32, u32) {
        match self {
            Quality::Q1080p30 => (1920, 1080),
            Quality::Q720p30 | Quality::Q720p15 => (1280, 720),
            Quality::Q360p30 => (640, 360),
        }
    }

    pub fn width(self) -> u32 {
        self.size().0
    }

    pub fn height(self) -> u32 {
        self.size().1
    }

    pub fn fps(self) -> u32 {
        match self {
            Quality::Q720p15 => 15,
            _ => 30,
        }
    }

    /// What this mode streams at when `[media] bitrate` is unset — bits per second.
    ///
    /// Scaled with the pixel rate rather than picked per rung: 720p30 is the measured 2 Mb/s
    /// `mediad` has always used, and the others are that number times their share of the pixels
    /// per second, rounded to something a human can read. Congestion control moves from here, so
    /// this is a starting point rather than a cap.
    pub fn default_bitrate(self) -> u32 {
        match self {
            Quality::Q1080p30 => 4_000_000,
            Quality::Q720p30 => 2_000_000,
            Quality::Q720p15 => 1_000_000,
            Quality::Q360p30 => 800_000,
        }
    }
}

/// How `mediad` decides what bitrate to actually send at.
///
/// **This is a CPU setting as much as a network one.** The estimator is not free: on the board,
/// with one peer connected, `rtpgccbwe` is the single largest consumer in the process — 7.6% of a
/// core against `v4l2src`'s 0.3% — because it works per packet while capture works per DMABuf
/// handle. Turning it off deletes that thread.
///
/// What it costs is adaptivity, and that is not a small thing: adapting the rate to the link is
/// the whole reason `webrtcsink` is handed raw video rather than pre-encoded H.264
/// (`mediad::pipeline`). On a link that stays good — a robot one hop away on its own LAN — the
/// estimator spends CPU discovering a ceiling it will never hit. On a link that degrades, it is
/// what keeps a picture rather than a stall.
///
/// **It also decides what `bitrate` means.** With an estimator running, `bitrate` is a starting
/// point it ramps away from within seconds. Disabled, nothing moves it, and `bitrate` is the rate.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum CongestionControl {
    /// Nothing adapts. `bitrate` is exactly what is sent, and a link that degrades degrades the
    /// picture rather than the rate.
    Disabled,
    /// `webrtcsink`'s own sender-side heuristic. Cheaper than the estimator, blunter than it.
    Homegrown,
    /// Google Congestion Control, and `webrtcsink`'s own default — so this is what every robot has
    /// been running, and naming it here changes nothing.
    #[default]
    Gcc,
}

/// Every mode, in the order an editor cycles them.
///
/// These are `webrtcsink`'s own property nicknames rather than names of ours: they are what gets
/// set on the element, and a second vocabulary in between would be one more thing to get wrong.
/// Note `gcc`, not `googcc` — [`tests::every_congestion_label_round_trips`] pins the spelling.
pub const CONGESTION_LABELS: &[&str] = &["disabled", "homegrown", "gcc"];

impl CongestionControl {
    pub const ALL: [CongestionControl; 3] = [
        CongestionControl::Disabled,
        CongestionControl::Homegrown,
        CongestionControl::Gcc,
    ];

    /// The `congestion-control` nickname `webrtcsink` knows this by.
    pub fn nick(self) -> &'static str {
        match self {
            CongestionControl::Disabled => "disabled",
            CongestionControl::Homegrown => "homegrown",
            CongestionControl::Gcc => "gcc",
        }
    }
}

/// `[media]` — what `mediad` streams.
///
/// **These were command-line flags in `mediad.service`, and that is why this section exists.**
/// The release installer rewrites that unit file, so the only supported way to change a flag was
/// a systemd drop-in — a mechanism nobody reaches for to answer "why is the video soft?". Here
/// they are three keys in the file `robotctl configure` already edits.
///
/// `mediad` reads this file at startup and nothing else does anything to it, so a change needs
/// `systemctl restart mediad` — not `robotd`. The editor offers the right one.
///
/// **What is measured and what is not.** 720p30 is the rung every number in `mediad::pipeline`
/// comes from: 29.3 fps off the ISP main path, with the capture format and buffer depth that took
/// three bench sessions to find. The sensor is pinned to a 1920x1080 mode that runs at 30 and the
/// ISP scales down from it, so 1080p30 asks for no scaling at all — what is unmeasured there is
/// whether the capture path and the encoder hold 30 fps at 2.25x the pixels. A rung that does not
/// hold runs slower; it is not a pipeline that fails to start.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct MediaParams {
    /// Stream the head camera. `false` streams a test pattern instead, which is what a board
    /// with no camera wants: the pipeline starts, so the WebRTC control channel exists.
    pub camera: bool,
    /// Frame size and rate, as one name. [`Quality`] says why it is one key and not four.
    pub quality: Quality,
    /// Starting video bitrate, bits per second. Unset follows the quality —
    /// [`Quality::default_bitrate`] — which is what almost every robot wants.
    ///
    /// A *starting* point unless `congestion_control` is `disabled`, which is the one setting that
    /// makes this the rate.
    pub bitrate: Option<u32>,
    /// Whether the send rate adapts to the link, and by what. [`CongestionControl`] has the
    /// trade — it is the largest single CPU consumer in this process.
    pub congestion_control: CongestionControl,
}

impl Default for MediaParams {
    fn default() -> Self {
        Self {
            // On, because a robot with a camera is the case, and a board without one shows a
            // test pattern rather than nothing only if somebody turns this off.
            camera: true,
            quality: Quality::default(),
            bitrate: None,
            // `webrtcsink`'s own default, named rather than inherited: what the element defaults
            // to is a fact about a plugin we ship from a pinned release, and the day it changes
            // should not be the day every robot's send rate changes with it.
            congestion_control: CongestionControl::default(),
        }
    }
}

/// `[detect]` — finding other ducks in the camera.
///
/// **Read by `mediad`, not by `robotd`**, which is a first for this file: the frames are on
/// `mediad`'s tee and perception belongs next to the sensor. It lives here anyway, because this is
/// the file `robotctl configure` edits and a robot has one place where its switches are — a second
/// config file for the second daemon that wants one is how a fleet ends up with settings nobody can
/// find.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct DetectParams {
    /// Off by default. The detector costs a model in the release, ~50 ms of CPU per frame and some
    /// heat; a robot that nothing asks to look for ducks should not be paying for it.
    pub enabled: bool,
    /// Where to look, and therefore *what runs it*: a `.rknn` goes to the NPU, an `.onnx` runs on
    /// the CPU. Absent means the release's own model, NPU first — see [`DetectParams::model`].
    pub model: Option<PathBuf>,
    /// Frames per second to run the detector at.
    ///
    /// **2 Hz is a thermal number, not a taste.** Flat out on a Radxa Zero 3 this reaches 95 °C and
    /// the CPU throttles to 408 MHz, which is a robot that walks badly to see well. Two looks a
    /// second is plenty for "is there a duck over there", and costs about a tenth of one core.
    pub hz: f64,
    /// Confidence a detection needs, against **this** model.
    ///
    /// A quantised model's output tensor carries its own scale, so the number that means 0.9 on the
    /// float model does not mean 0.9 here — the INT8 scores of the shipped model saturate around
    /// 1.4. Tuned on the board, not inherited from training.
    pub threshold: f32,
}

impl Default for DetectParams {
    fn default() -> Self {
        Self {
            enabled: false,
            model: None,
            hz: 2.0,
            threshold: 0.35,
        }
    }
}

impl MediaParams {
    /// The bitrate the daemon will actually start at.
    pub fn bitrate_resolved(&self) -> u32 {
        self.bitrate
            .unwrap_or_else(|| self.quality.default_bitrate())
    }
}

impl DetectParams {
    /// The models to try, best first. Empty when the detector is off.
    ///
    /// **A list, not a choice**, because whether the NPU works is not something this file can know.
    /// The `.rknn` is preferred — it is why the detector is cheap — but a board whose NPU is
    /// disabled in its device tree (which is how Armbian ships the Radxa Zero 3) or which never ran
    /// `setup-npu.sh` has no runtime to load it with. Falling through to the `.onnx` means such a
    /// board still sees, on the CPU, instead of logging one warning and doing nothing for ever.
    ///
    /// An explicit `model` is the operator being specific, so it is tried alone.
    pub fn models(&self) -> Vec<PathBuf> {
        if !self.enabled {
            return Vec::new();
        }
        if let Some(path) = &self.model {
            if is_none_sentinel(path) {
                return Vec::new();
            }
            return vec![path.clone()];
        }
        let release = PathBuf::from(RELEASE_DIR).join("models");
        [
            release.join("duck_detect.rknn"),
            release.join("duck_detect.onnx"),
        ]
        .into_iter()
        .filter(|path| path.exists())
        .collect()
    }
}

/// `[chorale]` — several ducks singing one piece.
///
/// `accept` is **false by default, and that is the whole section.** A chorale is not only a sound:
/// it moves the mouth and it moves the head. A robot that began animating because another robot
/// walked into the room would be doing motion nobody asked for, in someone's living room, and two
/// people's ducks in a café have no business pairing up. Off also means *invisible* rather than
/// visibly declining — a duck that has not opted in puts nothing on the air at all.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct ChoraleParams {
    /// Whether this robot may sing with others at all. `false` — and it is derived rather than
    /// written out, so that the default cannot be changed by editing one word.
    pub accept: bool,
}

/// `[tof]` controls how depth readings affect walking.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct TofParams {
    /// Prevent forward walking when ToF detects an obstacle ahead.
    pub stop_on_obstacle: bool,
    /// Closest valid distance that triggers the stop, in millimetres.
    pub obstacle_min_mm: i16,
    /// Farthest valid distance that triggers the stop, in millimetres.
    pub obstacle_max_mm: i16,
    /// Fewest in-range zones required in each frame.
    pub obstacle_min_zones: usize,
    /// How long consecutive qualifying frames must span, in milliseconds.
    pub obstacle_confirm_ms: u64,
    /// Minimum time to block forward walking after an obstacle is confirmed, in milliseconds.
    pub obstacle_hold_ms: u64,
    /// Time to command the beak open for an obstacle warning, in milliseconds (0 disables it).
    pub obstacle_mouth_open_ms: u64,
}

impl Default for TofParams {
    fn default() -> Self {
        Self {
            stop_on_obstacle: true,
            obstacle_min_mm: 150,
            obstacle_max_mm: 200,
            obstacle_min_zones: 10,
            obstacle_confirm_ms: 300,
            obstacle_hold_ms: 3000,
            obstacle_mouth_open_ms: 350,
        }
    }
}

/// `[theremin]` — the ToF theremin: what counts as a hand, and where the depth frames come
/// from.
///
/// The interesting field is `statuses`, and it is the reason this section exists at all. ST
/// documents 5 and 9 as "range valid", and a build that believes only those stops seeing a
/// hand at about 30 cm on this sensor — past that a moving hand comes back as 4 or 13,
/// *consistency failed*, carrying a distance that is fine for a pitch. That took a bench
/// session to find, so the set is configurable: a duck whose theremin has a short reach wants
/// more codes in, and one that plays phantom notes at nothing wants fewer.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct ThereminParams {
    /// Master switch. On by default: the instrument still has to be picked up with
    /// `robot.theremin`, so what this turns off is the *ability* to, on a duck where the
    /// feature is unwanted or the sensor is known bad.
    pub enabled: bool,
    /// `tofd`'s depth stream.
    pub socket: PathBuf,
    /// Nearest playable range, metres.
    pub near_m: f64,
    /// Farthest playable range, metres.
    pub far_m: f64,
    /// Fewest zones that make a hand.
    pub min_zones: usize,
    /// ST status bytes whose distance is believed. See the section docs — this is the one
    /// that decides how far the instrument reaches.
    pub statuses: Vec<u8>,
    /// How long a note is held through a sensor dropout, milliseconds. This is what keeps a
    /// flickering zone from chopping a note into gravel.
    pub hold_ms: u64,
}

impl Default for ThereminParams {
    fn default() -> Self {
        let hand = kinematics::hand::Config::default();
        Self {
            enabled: true,
            socket: PathBuf::from(duck_ipc_proto::socket::TOF),
            near_m: hand.near_m,
            far_m: hand.far_m,
            min_zones: hand.min_zones,
            statuses: hand.statuses,
            hold_ms: hand.hold.as_millis() as u64,
        }
    }
}

impl ThereminParams {
    /// The hand-detection config these params describe.
    pub fn hand(&self) -> kinematics::hand::Config {
        kinematics::hand::Config {
            near_m: self.near_m,
            far_m: self.far_m,
            min_zones: self.min_zones,
            statuses: self.statuses.clone(),
            hold: std::time::Duration::from_millis(self.hold_ms),
        }
    }
}

/// `[audio]` — the voice and the microphone. All optional equipment: a robot without a
/// audio hardware (or a bank) walks identically and stays quiet, so nothing here reaches a health
/// verdict.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct AudioParams {
    /// Master switch: no sounds, no mic worker.
    pub enabled: bool,
    /// ALSA playback device — the board's microducki2s3 I2S card.
    pub device: String,
    /// Where the per-robot voice bank lives. The release's postinstall renders it there
    /// (`sounds ensure-bank`), seeded from the SoC serial.
    pub bank: PathBuf,
    /// Quack once as the control loop comes up. On by default because on a headless board
    /// it is the audible "robotd is running"; off for anyone who restarts the daemon all
    /// day and would rather it did so quietly.
    pub greet: bool,
    /// Listen for petting on the onboard mic and coo about it. Absent means **off**: the
    /// per-mode resolution the prototype shipped (on for walking) cooed at every incidental
    /// head scratch, which wore thin fast. Set `true` to opt in.
    pub pet_detect: Option<bool>,
    /// The petting classifier. Absent means the release's copy; the literal `"none"`
    /// disables it outright.
    pub pet_model: Option<PathBuf>,
    /// Probability above which petting starts, and below which it ends (hysteresis).
    pub pet_enter_threshold: f32,
    pub pet_exit_threshold: f32,
}

impl Default for AudioParams {
    fn default() -> Self {
        Self {
            enabled: true,
            device: "plughw:CARD=microducki2s3,DEV=0".to_owned(),
            bank: PathBuf::from("/var/lib/robot/sounds"),
            greet: true,
            pet_detect: None,
            pet_model: None,
            pet_enter_threshold: 0.95,
            pet_exit_threshold: 0.85,
        }
    }
}

impl AudioParams {
    /// Whether the mic worker runs, resolved against the drive mode.
    pub fn pet_detect_resolved(&self, _mode: Mode) -> bool {
        // Off unless asked for, in either mode. It used to resolve per mode as the prototype's
        // launcher did (on for walking, off for the roller) — and cooing at every incidental
        // head scratch turned out to be more annoying than charming in daily use. The mode is
        // still passed so flipping this back is a one-line change, not a signature change.
        self.pet_detect.unwrap_or(false)
    }

    /// The capture PCM for the mic worker: the playback device with subdevice 0. Only
    /// appended when the operator has not already spelled a subdevice out —
    /// `plughw:CARD=microducki2s3,DEV=0` in `robotd.toml` is the default and needs it, but a
    /// full spec with a subdevice would otherwise gain another subdevice, which no card
    /// answers to. That lands the worker in its restart loop for the life of the daemon.
    pub fn capture_device(&self) -> String {
        if self.device.contains(',') {
            self.device.clone()
        } else {
            format!("{},0", self.device)
        }
    }

    /// The classifier path, or `None` when disabled with the `"none"` sentinel.
    pub fn pet_model_resolved(&self) -> Option<PathBuf> {
        match &self.pet_model {
            Some(p) if is_none_sentinel(p) => None,
            Some(p) => Some(p.clone()),
            None => Some(PathBuf::from(RELEASE_DIR).join("models/pet_detect.onnx")),
        }
    }
}

/// Which drive configuration this robot runs. One robot, two personalities: legs, or the
/// roller. They differ in policies *and* tuning, so the mode is one switch here rather than
/// six paths an operator has to keep consistent — the prototype's launcher kept two whole
/// command lines for the same reason. A live switch can also be remembered across restarts.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    #[default]
    Walk,
    Roller,
}

impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Walk => "walk",
            Mode::Roller => "roller",
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct PolicyParams {
    /// Whether to load a policy at all.
    ///
    /// False means slice 1's behaviour: run the loop, hold the pose, stay healthy. That is a
    /// legitimate configuration — it is the safest thing to be doing while hammering
    /// install/rollback cycles at a bench — and it is distinct from a policy that was wanted
    /// and could not be loaded, which is unhealthy.
    pub enabled: bool,
    /// `walk` (default) or `roller`. Changes which policies load *and* the tuning defaults
    /// below — every unset field resolves per mode, so a roller robot needs one line.
    pub mode: Mode,
    /// Keep the most recent successful drive mode separately from the release config.
    pub remember_mode: bool,
    /// Fixed wheel startup targets in hardware joint order, including the mouth.
    pub roller_home: Option<[f64; 15]>,
    /// Walking locomotion policy. Absent means the release's walk_v2.14.onnx.
    /// Walking and roller paths stay independent when the mode changes; neither accepts `"none"`.
    pub walk: Option<PathBuf>,
    /// Roller locomotion policy. Absent means the release's rollerswalk_v2.8.onnx.
    pub roller: Option<PathBuf>,
    /// Standing policy. Without one the locomotion policy runs at every velocity.
    /// Optional skill paths resolve per mode when absent; `"none"` disables a slot outright.
    pub stand: Option<PathBuf>,
    /// Measured standing-pose correction, bound to the standing model's SHA-256.
    pub stand_calibration: Option<PathBuf>,
    /// Commanded sit↔stand (posture flag in the twist `vx` slot). Sit toggle, shutdown sit
    /// and the seated-boot rise all need it.
    pub sitstand: Option<PathBuf>,
    /// Phase-scripted ground pick, for shoes only.
    pub ground_pick: Option<PathBuf>,
    pub kick_left: Option<PathBuf>,
    pub kick_right: Option<PathBuf>,
    /// Episodic forward roll, for shoes only.
    pub roulade: Option<PathBuf>,
    pub handstand: Option<PathBuf>,
    pub hop_stable: Option<PathBuf>,
    /// Scales raw policy output into a joint offset. Training uses 1.0 in both modes.
    pub action_scale: Option<f64>,
    pub standing_action_scale: f64,
    /// Fixed extra radians in 14-action order; mouth excluded, independent of action scale.
    pub joint_offset: [f64; 14],
    /// Standing runs softer, at this fraction of `gain`.
    pub standing_gain_ratio: f64,
    /// Position P gain while running. Unset resolves per [`Variant`]: 5 OpenMicroDuck
    /// (HD1910 BAM Kp), 200 MicroDuck (XL330 prototype).
    pub gain: Option<u16>,
    /// First-order low-pass on head targets; unset or `1.0` matches unfiltered training.
    pub head_lowpass: Option<f64>,
    /// Same, for the ten leg joints; unset is unfiltered.
    pub legs_lowpass: Option<f64>,
    /// One ground-pick cycle, seconds. The move ends at 70% of the cycle, as the prototype
    /// does. Absent resolves per mode: 4.0 walking, 3.0 roller (the crouch).
    pub ground_pick_period: Option<f64>,
    /// Action scale while the ground pick runs. Training uses 1.0 in both modes.
    pub ground_pick_action_scale: Option<f64>,
    /// Gain multiplier while the ground pick runs.
    pub ground_pick_gain_ratio: f64,
    pub ground_pick_auto_mouth: bool,
    pub ground_pick_mouth_open_s: f64,
    pub ground_pick_mouth_close_s: f64,
    /// How long a kick window stays on the kick network, seconds.
    pub kick_duration: f64,
    /// One roulade — one forward roll, seconds. Holding the button chains rolls; this is
    /// the length of each. The prototype's measured single-roll time.
    pub roulade_duration: f64,
    /// Action scale while a roulade runs.
    pub roulade_action_scale: f64,
    /// Gain multiplier while a roulade runs.
    pub roulade_gain_ratio: f64,
    /// Scale actions with battery voltage: effective scale × (nominal / measured). The
    /// servos' effective kP tracks their supply, so this holds the robot's response steady
    /// as the pack sags. Off by default, as in the prototype.
    pub voltage_adapt: bool,
    /// Reference voltage for `voltage_adapt` — the 2S pack both variants run from.
    /// Unset is 7.4 V (OpenMicroDuck HD1910 and MicroDuck XL330). BAM identified the
    /// HD1910 at `vin=6.0`; that is a model condition, not this default.
    pub nominal_voltage: Option<f64>,
}

/// The literal that disables an optional policy slot, per the prototype's `--x-policy None`.
fn is_none_sentinel(path: &std::path::Path) -> bool {
    path.as_os_str().eq_ignore_ascii_case("none")
}

/// `[policy]` with every absent field resolved against the mode's defaults.
///
/// This is what the rest of `robotd` consumes — nothing downstream should ever have to ask
/// "walk or roller?" to know the action scale.
#[derive(Debug, Clone, PartialEq)]
pub struct ResolvedPolicy {
    pub enabled: bool,
    pub mode: Mode,
    /// Active locomotion model, selected from `PolicyParams::walk` or `PolicyParams::roller`.
    pub walk: PathBuf,
    pub stand: Option<PathBuf>,
    pub stand_calibration: Option<PathBuf>,
    pub sitstand: Option<PathBuf>,
    pub ground_pick: Option<PathBuf>,
    pub kick_left: Option<PathBuf>,
    pub kick_right: Option<PathBuf>,
    pub roulade: Option<PathBuf>,
    pub handstand: Option<PathBuf>,
    pub hop_stable: Option<PathBuf>,
    pub action_scale: f64,
    pub standing_action_scale: f64,
    pub joint_offset: [f64; 14],
    pub standing_gain_ratio: f64,
    pub gain: u16,
    pub head_lowpass: Option<f64>,
    pub legs_lowpass: Option<f64>,
    pub ground_pick_period: f64,
    pub ground_pick_action_scale: f64,
    pub ground_pick_gain_ratio: f64,
    pub ground_pick_auto_mouth: bool,
    pub ground_pick_mouth_open_s: f64,
    pub ground_pick_mouth_close_s: f64,
    pub kick_duration: f64,
    pub roulade_duration: f64,
    pub roulade_action_scale: f64,
    pub roulade_gain_ratio: f64,
    pub voltage_adapt: bool,
    pub nominal_voltage: f64,
}

impl PolicyParams {
    /// Resolve against the default variant ([`Variant::OpenMicroDuck`]). Prefer
    /// [`Self::resolved_for`] when the board's variant is known.
    pub fn resolved(&self) -> ResolvedPolicy {
        self.resolved_for(Variant::default())
    }

    pub fn resolved_for(&self, variant: Variant) -> ResolvedPolicy {
        let release = |name: &str| PathBuf::from(RELEASE_DIR).join("policies").join(name);
        // The same TOML contains both sets of paths. Explicit shoe paths must
        // never override the hardware choice, including the recovery network.
        let shoe = |field: &Option<PathBuf>, default: Option<&str>| -> Option<PathBuf> {
            if self.mode == Mode::Roller {
                return None;
            }
            match field {
                Some(p) if is_none_sentinel(p) => None,
                Some(p) => Some(p.clone()),
                None => default.map(release),
            }
        };
        let (locomotion, walk_default) = match self.mode {
            Mode::Walk => (&self.walk, "walk_v2.14.onnx"),
            Mode::Roller => (&self.roller, "rollerswalk_v2.8.onnx"),
        };

        ResolvedPolicy {
            enabled: self.enabled,
            mode: self.mode,
            walk: locomotion.clone().unwrap_or_else(|| release(walk_default)),
            stand: shoe(&self.stand, Some("standup_v4.4.onnx")),
            stand_calibration: shoe(&self.stand_calibration, None),
            sitstand: shoe(&self.sitstand, Some("sitstand_v3.1.onnx")),
            ground_pick: shoe(&self.ground_pick, Some("ground_pick_v3.2.onnx")),
            kick_left: shoe(&self.kick_left, Some("kick_left_v2.9.onnx")),
            kick_right: shoe(&self.kick_right, Some("kick_right_v2.9.onnx")),
            roulade: shoe(&self.roulade, Some("roulade_v3.22.onnx")),
            handstand: shoe(&self.handstand, None),
            hop_stable: shoe(&self.hop_stable, None),
            action_scale: self.action_scale.unwrap_or(1.0),
            standing_action_scale: self.standing_action_scale,
            joint_offset: self.joint_offset,
            standing_gain_ratio: self.standing_gain_ratio,
            gain: self.gain.unwrap_or(variant.running_gain()),
            head_lowpass: Some(self.head_lowpass.unwrap_or(1.0)).filter(|a| *a < 1.0),
            legs_lowpass: Some(self.legs_lowpass.unwrap_or(1.0)).filter(|a| *a < 1.0),
            ground_pick_period: self.ground_pick_period.unwrap_or(match self.mode {
                Mode::Walk => 4.0,
                Mode::Roller => 3.0,
            }),
            ground_pick_action_scale: self.ground_pick_action_scale.unwrap_or(1.0),
            ground_pick_gain_ratio: self.ground_pick_gain_ratio,
            ground_pick_auto_mouth: self.ground_pick_auto_mouth,
            ground_pick_mouth_open_s: self.ground_pick_mouth_open_s,
            ground_pick_mouth_close_s: self.ground_pick_mouth_close_s,
            kick_duration: self.kick_duration,
            roulade_duration: self.roulade_duration,
            roulade_action_scale: self.roulade_action_scale,
            roulade_gain_ratio: self.roulade_gain_ratio,
            voltage_adapt: self.voltage_adapt,
            nominal_voltage: self.nominal_voltage.unwrap_or(variant.nominal_voltage()),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct SafetyParams {
    /// Latch torque off when a confirmed fall has not recovered by the deadline.
    pub fall_protection: bool,
    /// Latch torque off on sustained estimated servo supply overcurrent.
    pub overcurrent_protection: bool,
    pub overcurrent_cutoff_a: f64,
    pub overcurrent_debounce_ticks: u32,
    /// Tilt from upright at which the fall timer starts, in degrees.
    pub fall_angle_deg: Option<f64>,
    /// How long tilt must stay over the threshold, in seconds.
    pub fall_hold_s: Option<f64>,
    /// Legacy projected-gravity threshold, used when fall_angle_deg is unset.
    pub fall_gravity_z: f64,
    /// Legacy hold time in milliseconds, used when fall_hold_s is unset.
    pub fall_debounce_ms: u64,
    /// Seconds from confirmed fall to protection, also used for manual StandUp.
    pub auto_standup_timeout_s: f64,
    /// Intent age past which the velocity is zeroed. Stop, not limp.
    pub deadman_ms: u64,
    /// The gain limp-fall yields at — low enough to give way rather than fight the floor.
    /// Unset resolves per [`Variant`]: 8 OpenMicroDuck, 50 MicroDuck.
    pub gain_limp: Option<u16>,
    /// Sit down and power the machine off when the battery EMA reaches the empty floor
    /// (6.6 V — `duck_control::model::BATTERY_EMPTY_V`). The EMA moves over ~10 s, so a
    /// load sag cannot trip it.
    pub battery_empty_shutdown: bool,

    /// Go limp *while falling*, to land soft instead of fighting the floor all the way
    /// down. **On by default** since it was validated on a robot — the whole point is that
    /// the fleet lands soft, and a mode every board has to opt into individually is a mode
    /// most boards do not have.
    ///
    /// Used only when `fall_protection` is false. Drop to `gain_limp`, let the robot
    /// collapse, pose it back to standing once it has landed, then hand it to the standing
    /// policy — which stands up far more cleanly from a still robot than from one that has
    /// been thrashing since the fall began. Disable both fall switches to keep driving.
    pub limp_fall: bool,
    /// Projected-gravity z the robot must already be past before a fall prediction counts
    /// — about 26° of tilt, which ordinary walking does not reach.
    pub limp_fall_tilt_z: f64,
    /// Where the extrapolation must reach to count as falling. Same sense as
    /// `fall_gravity_z`, and by default the same number.
    pub limp_fall_predict_z: f64,
    /// How far ahead the tilt rate is extrapolated.
    pub limp_fall_lookahead_ms: u64,
    /// How long the fall verdict must hold before the gains drop. Three ticks at 50 Hz —
    /// longer than a footfall impulse, short enough to leave most of the fall to limp
    /// through.
    pub limp_fall_debounce_ms: u64,
    /// Angular-rate magnitude below which the robot counts as having landed, rad/s.
    pub limp_fall_still_rate: f64,
    /// How long it has to stay that still before the limp ends.
    pub limp_fall_still_ms: u64,
    /// Hard cap on the limp, however the landing reads. A robot that never goes still —
    /// held in someone's hands, or resting against something that keeps nudging it —
    /// must not stay limp forever.
    pub limp_fall_max_ms: u64,
    /// How long the ramp back to the standing pose takes, once the robot has landed.
    /// 0.6 s — settled on at the robot. The joints travel across the floor unloaded rather
    /// than lifting anything, so a full second was mostly dead time before the stand-up;
    /// 0.6 keeps some margin over the 0.3 that also worked.
    pub limp_fall_pose_ms: u64,
    /// Gain for that ramp. The joints have to actually travel across the floor, so it is
    /// not the limp gain; it is capped at the running gain by the control loop.
    pub limp_fall_pose_gain: u16,
}

impl Default for PolicyParams {
    fn default() -> Self {
        Self {
            enabled: true,
            mode: Mode::Walk,
            remember_mode: true,
            roller_home: None,
            walk: None,
            roller: None,
            stand: None,
            stand_calibration: None,
            sitstand: None,
            ground_pick: None,
            kick_left: None,
            kick_right: None,
            roulade: None,
            handstand: None,
            hop_stable: None,
            action_scale: None,
            standing_action_scale: 1.0,
            joint_offset: [0.0; 14],
            // The prototype's `--standing-kp-ratio`.
            standing_gain_ratio: 1.0,
            gain: None,
            head_lowpass: None,
            legs_lowpass: None,
            ground_pick_period: None,
            ground_pick_action_scale: None,
            ground_pick_gain_ratio: 1.0,
            ground_pick_auto_mouth: false,
            ground_pick_mouth_open_s: 0.5,
            ground_pick_mouth_close_s: 1.5,
            kick_duration: 0.5,
            roulade_duration: 1.0,
            roulade_action_scale: 1.0,
            roulade_gain_ratio: 1.0,
            voltage_adapt: false,
            nominal_voltage: None,
        }
    }
}

impl SafetyParams {
    pub fn fall_gravity_z_threshold(&self) -> f64 {
        self.fall_angle_deg
            .map_or(self.fall_gravity_z, |degrees| -degrees.to_radians().cos())
    }

    pub fn fall_debounce(&self) -> std::time::Duration {
        self.fall_hold_s.map_or_else(
            || std::time::Duration::from_millis(self.fall_debounce_ms),
            std::time::Duration::from_secs_f64,
        )
    }
}

impl Default for SafetyParams {
    fn default() -> Self {
        Self {
            fall_protection: true,
            overcurrent_protection: true,
            overcurrent_cutoff_a: 18.0,
            overcurrent_debounce_ticks: 2,
            fall_angle_deg: None,
            fall_hold_s: None,
            fall_gravity_z: -0.5,
            fall_debounce_ms: 200,
            auto_standup_timeout_s: 5.0,
            deadman_ms: 500,
            gain_limp: None,
            battery_empty_shutdown: true,
            limp_fall: true,
            limp_fall_tilt_z: -0.90,
            limp_fall_predict_z: -0.5,
            limp_fall_lookahead_ms: 300,
            limp_fall_debounce_ms: 60,
            limp_fall_still_rate: 1.0,
            limp_fall_still_ms: 200,
            limp_fall_max_ms: 1500,
            limp_fall_pose_ms: 600,
            limp_fall_pose_gain: 160,
        }
    }
}

/// Which physical robot this board is. One switch: servo protocol, IMU source, and the
/// actuator numbers (gain, limp gain) all resolve from here. Both variants use a 2S
/// pack, so unset `policy.nominal_voltage` is 7.4 V either way.
///
/// Analogous to [`Mode`]: one line, not three that an operator has to keep consistent.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum Variant {
    /// OpenMicroDuck: Feetech HD1910 + I²C IMU. The default — this is the robot being
    /// developed. BAM M1 snapshot is `duck_control::HD1910_BAM_M1`.
    #[default]
    #[serde(rename = "open_microduck")]
    OpenMicroDuck,
    /// Original MicroDuck (`2c61dcc` and earlier): Dynamixel XL330 + IMU on the servo bus
    /// (ID 200).
    #[serde(rename = "microduck")]
    MicroDuck,
}

/// Every variant name the file uses, in editor order.
pub const VARIANT_LABELS: &[&str] = &["open_microduck", "microduck"];

impl Variant {
    pub const ALL: [Variant; 2] = [Variant::OpenMicroDuck, Variant::MicroDuck];

    pub fn as_str(self) -> &'static str {
        match self {
            Variant::OpenMicroDuck => "open_microduck",
            Variant::MicroDuck => "microduck",
        }
    }

    /// Servo protocol this variant speaks. `bus.driver` should match; [`Params::driver`]
    /// is the one `robotd` actually opens.
    pub fn driver(self) -> Driver {
        match self {
            Variant::OpenMicroDuck => Driver::Hd1910,
            Variant::MicroDuck => Driver::Xl330,
        }
    }

    /// True when the IMU rides the servo bus (original MicroDuck). False: I²C.
    pub fn imu_on_bus(self) -> bool {
        matches!(self, Variant::MicroDuck)
    }

    /// Default position P gain written to the servos. HD1910 M6 training uses Kp=5;
    /// XL330 prototype used 200.
    pub fn running_gain(self) -> u16 {
        match self {
            Variant::OpenMicroDuck => 5,
            Variant::MicroDuck => 200,
        }
    }

    /// Limp-fall P gain. Same 1/4 ratio as the XL330 50/200 pair.
    pub fn gain_limp(self) -> u16 {
        match self {
            Variant::OpenMicroDuck => 1,
            Variant::MicroDuck => 50,
        }
    }

    /// 2S pack both robots run from (7.4 V).
    pub fn nominal_voltage(self) -> f64 {
        match self {
            Variant::OpenMicroDuck | Variant::MicroDuck => 7.4,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Platform {
    pub variant: Variant,
}

impl Default for Platform {
    fn default() -> Self {
        Self {
            variant: Variant::default(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Bus {
    /// Serial port the servos share. The Radxa Zero 3W wires them to `/dev/ttyS2`.
    pub port: String,
    /// Which servo driver the serial bus speaks. [`Driver::Hd1910`] (the Feetech
    /// HD1910-C001) is the default and the migration target; [`Driver::Xl330`] (the
    /// Dynamixel XL330) is the fallback for a robot whose servos were not migrated.
    pub driver: Driver,
}

/// The servo bus driver — which protocol the serial port speaks.
///
/// A bus can only carry one protocol, so this is a choice rather than free text. The default
/// is [`Driver::Hd1910`], the migration target; an old robot that is still on XL330 servos
/// sets `driver = "xl330"` (the migration doc `docs/design/hd1910-i2c-imu-migration.md` §1
/// keeps it as the fallback).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Driver {
    /// Feetech HD1910-C001 (FT-HLS framing).
    #[default]
    Hd1910,
    /// Dynamixel XL330 (Dynamixel 2.0 framing).
    Xl330,
}

impl Driver {
    /// The name this driver has in the file.
    pub fn as_str(self) -> &'static str {
        match self {
            Driver::Hd1910 => "hd1910",
            Driver::Xl330 => "xl330",
        }
    }
}

/// The selected IMU source on I²C, separate from the servo bus.
///
/// OpenMicroDuck's I²C3 carries both a BNO085 (0x4A/0x4B) and an LSM6DSV16X (0x6A/0x6B).
/// `driver` selects one source for control at a time; the LSM6 driver can scan `/dev/i2c-*`
/// for WHO_AM_I = 0x70 if its configured address misses.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Imu {
    pub driver: ImuDriver,
    /// Physical sensor-axis directions; omitted keeps the selected driver's old mounting.
    pub mounting: ImuMounting,
    /// The i2c-dev device for the selected IMU. The board aliases I²C3 as `/dev/i2c-imu`.
    pub bus: PathBuf,
    /// The selected chip's 7-bit address: BNO085 0x4A/0x4B, LSM6DSV16X 0x6A/0x6B.
    pub address: u8,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Control {
    /// Control loop rate. 50 Hz is inherited from the prototype, where it was chosen on a
    /// Pi Zero 2W — re-derive it on the Radxa rather than trusting it.
    pub hz: u32,
    /// Per-tick EMA on the velocity command: `cmd += α × (target − cmd)`. The prototype's
    /// `--cmd-alpha` — what turns a stick snap into a ramp the gait can follow. `1.0` is
    /// pass-through.
    pub cmd_alpha: f64,
    /// Same, for head targets and the body pose.
    pub head_alpha: f64,
}

/// Thresholds that decide `healthy` — and therefore whether an update is kept.
///
/// **Not** the thresholds for everything `robot.health` reports. That answer also describes the
/// battery, the motor temperatures and the loop counters, and none of those may reach a verdict
/// (`docs/design/robotd-design.md` §3.4) — so none of them has a setting here. Naming this section
/// `[health]` invited exactly that mistake: it reads like "how the robot is doing", when what it
/// configures is the one question auto-rollback turns on.
///
/// Everything here is a property of the *software*. A future `[thermal]` section for a motor
/// temperature that should throttle the robot would be a different thing, and belongs under a
/// different name.
///
/// The section was called `[health]`. Renamed outright rather than aliased: a board carrying
/// the old name gets a parse error naming the section, which is a better outcome than a robot
/// quietly running on default thresholds nobody chose.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct UpdateGate {
    /// Below this achieved rate the robot reports unhealthy, which is what makes the
    /// updater's auto-rollback mean something. A loop running at 60% of target is alive,
    /// answers every request, and is badly broken.
    pub min_achieved_hz: f64,
    /// How many periods may pass with no tick before the loop counts as **wedged**.
    ///
    /// This detects a dead loop, not a slow one — `min_achieved_hz` owns degradation. Keep
    /// the two apart: set this near the period and it fires on ordinary scheduler jitter,
    /// which on a loaded board would report a perfectly good release unhealthy and roll it
    /// back. A loop that has not ticked in half a second is genuinely gone; one that
    /// ticked 80 ms late is just late.
    pub stall_periods: u32,
    /// Consecutive bus read failures tolerated before reporting unhealthy. One dropped
    /// transaction is ordinary; a run of them means the bus is gone.
    pub max_consecutive_errors: u32,
}

impl Default for Bus {
    fn default() -> Self {
        Self {
            port: "/dev/ttyS4".into(),
            driver: Driver::default(),
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ImuDriver {
    Lsm6dsv16x,
    #[default]
    Bno085,
}

impl Default for Imu {
    fn default() -> Self {
        Self {
            driver: ImuDriver::default(),
            mounting: ImuMounting::default(),
            bus: PathBuf::from("/dev/i2c-3"),
            address: 0x4B,
        }
    }
}

impl Default for Control {
    fn default() -> Self {
        Self {
            hz: 50,
            cmd_alpha: 0.2,
            head_alpha: 0.2,
        }
    }
}

impl Default for UpdateGate {
    fn default() -> Self {
        Self {
            // 90% of the default rate. Generous enough not to trip on a slow tick, tight
            // enough that a loop losing every tenth cycle is not called healthy.
            min_achieved_hz: 45.0,
            // 500 ms at the default rate. Deliberately far from the period: three periods
            // is 60 ms, which ordinary scheduler jitter exceeds on a busy machine, and a
            // health check that trips on jitter rolls back good releases.
            stall_periods: 25,
            max_consecutive_errors: 10,
        }
    }
}

#[derive(Debug, thiserror::Error)]
pub enum ParamsError {
    #[error("{path}: policy.{slot} cannot be \"none\"; unset it to use the release's model")]
    LocomotionPolicy { path: String, slot: &'static str },
    #[error("{path}: policy.joint_offset must contain 14 finite radians, with no mouth slot")]
    JointOffset { path: String },
    #[error(
        "{path}: policy.roller_home needs 15 finite joint angles in radians within ±π and mouth (ID 34) in -5°..30°"
    )]
    RollerHome { path: String },
    #[error("reading {path}: {source}")]
    Read {
        path: String,
        #[source]
        source: std::io::Error,
    },
    #[error("parsing {path}: {source}")]
    Parse {
        path: String,
        #[source]
        source: toml::de::Error,
    },
    #[error("{path}: control.hz must be between 1 and 1000, got {got}")]
    Rate { path: String, got: u32 },
    #[error("{path}: invalid safety configuration: {reason}")]
    Safety { path: String, reason: &'static str },
    #[error(
        "{path}: policy ground-pick mouth times must be finite, with 0 <= ground_pick_mouth_open_s < ground_pick_mouth_close_s"
    )]
    GroundPickMouth { path: String },
    #[error("{path}: policy.roulade_duration must be a finite positive duration in seconds")]
    RouladeDuration { path: String },
    #[error(
        "{path}: ToF obstacle range must satisfy 0 < tof.obstacle_min_mm <= tof.obstacle_max_mm"
    )]
    TofObstacleRange { path: String },
    #[error("{path}: tof.obstacle_min_zones must be between 1 and {max}, got {got}")]
    TofObstacleZones {
        path: String,
        got: usize,
        max: usize,
    },
    #[error("{path}: tof.obstacle_confirm_ms must be greater than zero")]
    TofObstacleConfirm { path: String },
    #[error(
        "{path}: media.bitrate must be between {min} and {max} bits per second, got {got} — \
         the unit is bits, so 2 Mb/s is 2000000"
    )]
    Bitrate {
        path: String,
        got: u32,
        min: u32,
        max: u32,
    },
}

/// The band `media.bitrate` is accepted in, bits per second.
///
/// The floor is not taste: it is where a typo lands. `bitrate = 2000` is somebody who meant
/// kilobits, and 2 kb/s is a stream that never produces a picture — far better refused at the
/// editor than debugged off a board. The ceiling is what the link and the VPU are for; above it
/// the encoder is being asked for something no robot's wifi will carry.
pub const BITRATE_MIN: u32 = 100_000;
pub const BITRATE_MAX: u32 = 20_000_000;

impl Params {
    /// Load from `path`. A missing file at the *default* location is not an error — an
    /// unprovisioned board should still come up on defaults rather than refuse to start,
    /// and a daemon that will not start is much harder to diagnose remotely than one
    /// running on known defaults. A file explicitly named on the command line must exist.
    pub fn load(path: &Path, explicit: bool) -> Result<Self, ParamsError> {
        let text = match std::fs::read_to_string(path) {
            Ok(text) => text,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound && !explicit => {
                tracing::warn!(path = %path.display(), "no params file; using defaults");
                return Ok(Self::default());
            }
            Err(source) => {
                return Err(ParamsError::Read {
                    path: path.display().to_string(),
                    source,
                });
            }
        };

        // Strict first. A file this build fully understands parses exactly as it always has —
        // one pass, serde's own spans, no second guess — and that is the overwhelmingly common
        // case. The lenient path below only ever runs on a file that has already failed.
        let params = match toml::from_str::<Params>(&text) {
            Ok(params) => params,
            // Not an unknown-key problem: a syntax error, or a value of the wrong type. The
            // strict error is what gets reported, because it is the one carrying a line and a
            // column.
            Err(source) => {
                let Some((reparsed, ignored)) = without_unknown_keys(&text) else {
                    return Err(ParamsError::Parse {
                        path: path.display().to_string(),
                        source,
                    });
                };
                tracing::warn!(
                    path = %path.display(),
                    ignored = %ignored.join(", "),
                    "this build has no such keys; they are ignored and their values do nothing"
                );
                // Pruned, and what is left still does not parse — a real error sharing a file
                // with an inert one. This reports the real one, which costs the position: serde
                // is now looking at a table rather than at the text. The alternative was worse.
                // Returning the strict error here would name the key this release just declared
                // harmless as the reason the daemon will not start, and send whoever reads it to
                // delete a section that was never the problem.
                reparsed.map_err(|source| ParamsError::Parse {
                    path: path.display().to_string(),
                    source,
                })?
            }
        };
        params.validate(path)?;
        Ok(params)
    }

    /// Reject values that would produce a loop that cannot work, at startup rather than as
    /// a division by zero three seconds later.
    fn validate(&self, path: &Path) -> Result<(), ParamsError> {
        for (slot, model) in [("walk", &self.policy.walk), ("roller", &self.policy.roller)] {
            if model.as_deref().is_some_and(is_none_sentinel) {
                return Err(ParamsError::LocomotionPolicy {
                    path: path.display().to_string(),
                    slot,
                });
            }
        }
        if self
            .policy
            .joint_offset
            .iter()
            .any(|value| !value.is_finite())
        {
            return Err(ParamsError::JointOffset {
                path: path.display().to_string(),
            });
        }
        if let Some(home) = self.policy.roller_home
            && (home
                .iter()
                .any(|v| !v.is_finite() || v.abs() > std::f64::consts::PI)
                || !((-5.0_f64).to_radians()..=30.0_f64.to_radians()).contains(&home[9]))
        {
            return Err(ParamsError::RollerHome {
                path: path.display().to_string(),
            });
        }
        if !self.policy.ground_pick_mouth_open_s.is_finite()
            || !self.policy.ground_pick_mouth_close_s.is_finite()
            || self.policy.ground_pick_mouth_open_s < 0.0
            || self.policy.ground_pick_mouth_close_s <= self.policy.ground_pick_mouth_open_s
        {
            return Err(ParamsError::GroundPickMouth {
                path: path.display().to_string(),
            });
        }
        if !std::time::Duration::try_from_secs_f64(self.policy.roulade_duration)
            .is_ok_and(|duration| !duration.is_zero())
        {
            return Err(ParamsError::RouladeDuration {
                path: path.display().to_string(),
            });
        }
        let safety_error = if !self.safety.overcurrent_cutoff_a.is_finite()
            || self.safety.overcurrent_cutoff_a <= 0.0
        {
            Some("overcurrent_cutoff_a must be finite and greater than zero")
        } else if self.safety.overcurrent_debounce_ticks == 0 {
            Some("overcurrent_debounce_ticks must be at least 1")
        } else if self
            .safety
            .fall_angle_deg
            .is_some_and(|degrees| !(0.0..180.0).contains(&degrees))
        {
            Some("fall_angle_deg must be finite and in [0, 180)")
        } else if self.safety.fall_angle_deg.is_none()
            && !(-1.0..1.0).contains(&self.safety.fall_gravity_z)
        {
            Some("fall_gravity_z must be finite and in [-1, 1)")
        } else if self.safety.fall_hold_s.is_some_and(|seconds| {
            !std::time::Duration::try_from_secs_f64(seconds)
                .is_ok_and(|duration| duration.as_millis() <= u128::from(u64::MAX))
        }) {
            Some("fall_hold_s must be a finite non-negative duration in seconds")
        } else if !std::time::Duration::try_from_secs_f64(self.safety.auto_standup_timeout_s)
            .is_ok_and(|duration| {
                !duration.is_zero() && std::time::Instant::now().checked_add(duration).is_some()
            })
        {
            Some("auto_standup_timeout_s must be a finite positive duration in seconds")
        } else {
            None
        };
        if let Some(reason) = safety_error {
            return Err(ParamsError::Safety {
                path: path.display().to_string(),
                reason,
            });
        }
        if self.control.hz == 0 || self.control.hz > 1000 {
            return Err(ParamsError::Rate {
                path: path.display().to_string(),
                got: self.control.hz,
            });
        }
        if self.tof.obstacle_min_mm <= 0 || self.tof.obstacle_min_mm > self.tof.obstacle_max_mm {
            return Err(ParamsError::TofObstacleRange {
                path: path.display().to_string(),
            });
        }
        let tof_zones = kinematics::tof::ROWS * kinematics::tof::COLS;
        if !(1..=tof_zones).contains(&self.tof.obstacle_min_zones) {
            return Err(ParamsError::TofObstacleZones {
                path: path.display().to_string(),
                got: self.tof.obstacle_min_zones,
                max: tof_zones,
            });
        }
        if self.tof.obstacle_confirm_ms == 0 {
            return Err(ParamsError::TofObstacleConfirm {
                path: path.display().to_string(),
            });
        }
        // Checked here rather than in `mediad`, so `robotctl configure` refuses to write it:
        // the daemon that would choke on this one is not the daemon whose gate the editor runs.
        if let Some(bitrate) = self.media.bitrate
            && !(BITRATE_MIN..=BITRATE_MAX).contains(&bitrate)
        {
            return Err(ParamsError::Bitrate {
                path: path.display().to_string(),
                got: bitrate,
                min: BITRATE_MIN,
                max: BITRATE_MAX,
            });
        }
        Ok(())
    }

    /// Servo driver this board actually opens. [`Platform::variant`] is the switch;
    /// `bus.driver` is kept in the file so an old board still parses, but this is what
    /// `robotd` opens.
    pub fn driver(&self) -> Driver {
        self.platform.variant.driver()
    }

    pub fn resolved_policy(&self) -> ResolvedPolicy {
        self.policy.resolved_for(self.platform.variant)
    }

    pub fn gain(&self) -> u16 {
        self.resolved_policy().gain
    }

    pub fn gain_limp(&self) -> u16 {
        self.safety
            .gain_limp
            .unwrap_or(self.platform.variant.gain_limp())
    }

    pub fn period(&self) -> std::time::Duration {
        std::time::Duration::from_secs_f64(1.0 / self.control.hz as f64)
    }
}

/// Re-parse a file that `deny_unknown_fields` rejected, dropping the keys this build has no
/// place for, and say which they were. `None` when nothing was dropped — the parse failed for
/// some other reason and the caller should report that instead.
///
/// **Why unknown keys are no longer fatal.** They were, and the reasoning was sound as far as it
/// went: a silently ignored `min_acheived_hz` leaves an operator believing they moved a threshold
/// they did not. What that argument missed is the other way a key becomes unknown — the build
/// changed underneath a file nobody typed into. A robot running a branch had `[chorale]` in its
/// `robotd.toml`; updating it to a `main` without that feature produced a `robotd` that would not
/// start, four consecutive rollbacks, and a bench session spent on a robot that was fine. The
/// section was inert. Refusing to run over it is a far larger penalty than the mistake it guards
/// against, and it lands on exactly the transitions — a downgrade, a branch, a release that
/// dropped a feature — where the operator did nothing wrong at all.
///
/// So the value is kept and the enforcement moved: every dropped key is named at `warn`, and
/// `robotctl configure` writes only keys the registry knows. What is gone is a robot that will
/// not walk because of a line in a config file that does nothing.
///
/// **The registry is the authority on what a key is**, not serde. It has to be: serde's answer
/// arrives as prose inside an error, and this needs the question asked per key. That is safe
/// because it is not a second copy of the schema —
/// [`registry::tests::the_registry_covers_every_key_exactly`] pins it to [`Params`] in both
/// directions, so a key the registry does not know is a key `Params` does not have.
///
/// `deny_unknown_fields` stays on the structs. It is what makes that test possible, and it is
/// the backstop here: if the registry ever did drift, the pruned table would still be rejected
/// rather than quietly deserialised into something else.
#[allow(clippy::type_complexity)]
fn without_unknown_keys(text: &str) -> Option<(Result<Params, toml::de::Error>, Vec<String>)> {
    let mut table: toml::Table = text.parse().ok()?;
    let mut ignored: Vec<String> = Vec::new();

    table.retain(|section, value| {
        let Some(fields) = value.as_table_mut() else {
            // A bare value at the top level — `hz = 50` written outside any section, which is
            // the shape a hand-edit takes when someone forgets the header. No registry key can
            // name it, and reporting it by its bare name is what tells them why.
            ignored.push(section.to_string());
            return false;
        };
        if !registry::has_section(section) {
            // Reported as the section rather than as each of its keys: `[chorale]` is one
            // decision someone made, not four mistakes.
            ignored.push(format!("[{section}]"));
            return false;
        }
        fields.retain(|key, _| {
            if registry::entry_for(&format!("{section}.{key}")).is_some() {
                true
            } else {
                ignored.push(format!("{section}.{key}"));
                false
            }
        });
        true
    });

    if ignored.is_empty() {
        // Nothing here was an unknown key, so the strict parse failed for a reason this cannot
        // help with. `None` says exactly that, and keeps the caller's two cases apart.
        return None;
    }
    ignored.sort();
    Some((toml::Value::Table(table).try_into::<Params>(), ignored))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write(dir: &std::path::Path, body: &str) -> std::path::PathBuf {
        let path = dir.join("robotd.toml");
        std::fs::write(&path, body).unwrap();
        path
    }

    /// The capture device is derived from the playback one, and the derivation must be
    /// idempotent: an operator who writes the full ALSA spec gets the device they wrote,
    /// not one with a second subdevice glued on that no card answers to.
    #[test]
    fn the_capture_device_does_not_double_its_subdevice() {
        let plain = AudioParams {
            device: "plughw:aic3104".to_owned(),
            ..AudioParams::default()
        };
        assert_eq!(plain.capture_device(), "plughw:aic3104,0");

        let spelled_out = AudioParams {
            device: "plughw:aic3104,0".to_owned(),
            ..AudioParams::default()
        };
        assert_eq!(spelled_out.capture_device(), "plughw:aic3104,0");
    }

    /// An unprovisioned board must still come up. A daemon that refuses to start because a
    /// config file is absent is far harder to diagnose on a robot than one running on
    /// documented defaults.
    #[test]
    fn a_missing_default_file_falls_back_to_defaults() {
        let dir = tempfile::tempdir().unwrap();
        let p = Params::load(&dir.path().join("absent.toml"), false).unwrap();
        assert_eq!(p.control.hz, 50);
    }

    #[test]
    fn fall_angle_and_seconds_override_their_legacy_keys() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(
            dir.path(),
            "[safety]\nfall_gravity_z = -0.25\nfall_debounce_ms = 350\n",
        );
        let old = Params::load(&path, true).unwrap().safety;
        assert_eq!(old.fall_gravity_z_threshold(), -0.25);
        assert_eq!(old.fall_debounce().as_millis(), 350);

        let path = write(
            dir.path(),
            "[safety]\nfall_angle_deg = 60.0\nfall_hold_s = 0.20\nfall_gravity_z = -0.25\nfall_debounce_ms = 350\nauto_standup_timeout_s = 7.5\n",
        );
        let new = Params::load(&path, true).unwrap().safety;
        assert!((new.fall_gravity_z_threshold() + 0.5).abs() < 1e-12);
        assert_eq!(new.fall_debounce().as_millis(), 200);
        assert_eq!(old.auto_standup_timeout_s, 5.0);
        assert_eq!(new.auto_standup_timeout_s, 7.5);
    }

    #[test]
    fn invalid_fall_and_roll_timing_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        for (section, key, value) in [
            ("safety", "fall_angle_deg", "180.0"),
            ("safety", "fall_angle_deg", "nan"),
            ("safety", "fall_hold_s", "-0.2"),
            ("safety", "fall_hold_s", "inf"),
            ("safety", "auto_standup_timeout_s", "0.0"),
            ("safety", "auto_standup_timeout_s", "nan"),
            ("policy", "roulade_duration", "0.0"),
            ("policy", "roulade_duration", "inf"),
        ] {
            let path = write(dir.path(), &format!("[{section}]\n{key} = {value}\n"));
            let err = Params::load(&path, true).unwrap_err();
            assert!(err.to_string().contains(key), "{err}");
        }
    }

    #[test]
    fn fixed_joint_offsets_require_fourteen_finite_values() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("offset.toml");
        let values = ["0.0"; 14].join(", ");
        std::fs::write(&path, format!("[policy]\njoint_offset = [{values}]\n")).unwrap();
        assert_eq!(
            Params::load(&path, true)
                .unwrap()
                .resolved_policy()
                .joint_offset,
            [0.0; 14]
        );
        for invalid in [
            values.replacen("0.0", "nan", 1),
            values.replacen("0.0", "inf", 1),
            "0.0, 0.0".into(),
        ] {
            std::fs::write(&path, format!("[policy]\njoint_offset = [{invalid}]\n")).unwrap();
            assert!(Params::load(&path, true).is_err());
        }
        let configured: Params =
            toml::from_str("[policy]\njoint_offset = [0,-0.1573,0,0,0,0.1,0.3,0,0,0,0.08,0,0,0]")
                .unwrap();
        assert_eq!(configured.resolved_policy().joint_offset[10], 0.08);
    }

    /// But a file named explicitly on the command line must exist — silently ignoring
    /// `--params /path/typo.toml` would run the robot on settings nobody chose.
    #[test]
    fn an_explicitly_named_missing_file_is_an_error() {
        let dir = tempfile::tempdir().unwrap();
        assert!(Params::load(&dir.path().join("absent.toml"), true).is_err());
    }

    /// Partial files are the normal case — a board overrides the port and nothing else.
    #[test]
    fn absent_sections_take_their_defaults() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[bus]\nport = \"/dev/ttyUSB0\"\n");
        let p = Params::load(&path, true).unwrap();
        assert_eq!(p.bus.port, "/dev/ttyUSB0");
        assert_eq!(p.control.hz, 50);
        assert_eq!(p.update_gate.stall_periods, 25);
        assert!(p.tof.stop_on_obstacle);
        assert_eq!(p.tof.obstacle_min_mm, 150);
        assert_eq!(p.tof.obstacle_max_mm, 200);
        assert_eq!(p.tof.obstacle_min_zones, 10);
        assert_eq!(p.tof.obstacle_confirm_ms, 300);
        assert_eq!(p.tof.obstacle_hold_ms, 3000);
        assert_eq!(p.tof.obstacle_mouth_open_ms, 350);
    }

    #[test]
    fn tof_obstacle_stop_can_be_disabled() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[tof]\nstop_on_obstacle = false\n");
        let params = Params::load(&path, true).unwrap();
        assert!(!params.tof.stop_on_obstacle);
    }

    #[test]
    fn tof_obstacle_range_can_be_configured() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(
            dir.path(),
            "[tof]\nobstacle_min_mm = 400\nobstacle_max_mm = 400\n",
        );
        let params = Params::load(&path, true).unwrap();
        assert_eq!(params.tof.obstacle_min_mm, 400);
        assert_eq!(params.tof.obstacle_max_mm, 400);
    }

    #[test]
    fn tof_obstacle_range_rejects_nonpositive_or_reversed_bounds() {
        let dir = tempfile::tempdir().unwrap();
        for (min, max) in [(0, 300), (-20, 300), (200, 0), (301, 300)] {
            let path = write(
                dir.path(),
                &format!("[tof]\nobstacle_min_mm = {min}\nobstacle_max_mm = {max}\n"),
            );
            assert!(matches!(
                Params::load(&path, true),
                Err(ParamsError::TofObstacleRange { .. })
            ));
        }
    }

    #[test]
    fn tof_obstacle_confirmation_can_be_configured() {
        let dir = tempfile::tempdir().unwrap();
        for zones in [1, 64] {
            let path = write(
                dir.path(),
                &format!("[tof]\nobstacle_min_zones = {zones}\nobstacle_confirm_ms = 1500\n"),
            );
            let params = Params::load(&path, true).unwrap();
            assert_eq!(params.tof.obstacle_min_zones, zones);
            assert_eq!(params.tof.obstacle_confirm_ms, 1500);
            assert_eq!(params.tof.obstacle_hold_ms, 3000);
            assert_eq!(params.tof.obstacle_mouth_open_ms, 350);
        }
    }

    #[test]
    fn tof_obstacle_durations_can_be_configured_or_disabled() {
        let dir = tempfile::tempdir().unwrap();
        for (hold_ms, mouth_open_ms) in [(1500, 700), (0, 350), (3000, 0)] {
            let path = write(
                dir.path(),
                &format!(
                    "[tof]\nobstacle_hold_ms = {hold_ms}\nobstacle_mouth_open_ms = {mouth_open_ms}\n"
                ),
            );
            let params = Params::load(&path, true).unwrap();
            assert_eq!(params.tof.obstacle_hold_ms, hold_ms);
            assert_eq!(params.tof.obstacle_mouth_open_ms, mouth_open_ms);
        }
    }

    #[test]
    fn tof_obstacle_confirmation_rejects_invalid_zone_counts_and_zero_duration() {
        let dir = tempfile::tempdir().unwrap();
        for zones in [0, 65] {
            let path = write(
                dir.path(),
                &format!("[tof]\nobstacle_min_zones = {zones}\n"),
            );
            assert!(matches!(
                Params::load(&path, true),
                Err(ParamsError::TofObstacleZones { .. })
            ));
        }
        let path = write(dir.path(), "[tof]\nobstacle_confirm_ms = 0\n");
        assert!(matches!(
            Params::load(&path, true),
            Err(ParamsError::TofObstacleConfirm { .. })
        ));
    }

    /// [`QUALITY_LABELS`] is what the registry offers and what the file may contain, and
    /// [`Quality::ALL`] is what the daemon can do — a rung in one and not the other is either a
    /// choice the editor writes and `mediad` cannot read, or a mode nobody can select.
    #[test]
    fn every_quality_label_round_trips() {
        assert_eq!(QUALITY_LABELS.len(), Quality::ALL.len());
        for (label, quality) in QUALITY_LABELS.iter().zip(Quality::ALL) {
            assert_eq!(*label, quality.label());
            let parsed: Params =
                toml::from_str(&format!("[media]\nquality = \"{label}\"\n")).expect("parses");
            assert_eq!(parsed.media.quality, quality);
        }
    }

    /// The labels are `webrtcsink`'s own property nicknames — the strings that get set on the
    /// element. `gcc`, not `googcc`: a nickname this file spelled its own way would be a config
    /// key that parses, validates, saves, and then silently leaves the element on its default.
    #[test]
    fn every_congestion_label_round_trips() {
        assert_eq!(CONGESTION_LABELS.len(), CongestionControl::ALL.len());
        for (label, mode) in CONGESTION_LABELS.iter().zip(CongestionControl::ALL) {
            assert_eq!(*label, mode.nick());
            let parsed: Params =
                toml::from_str(&format!("[media]\ncongestion_control = \"{label}\"\n"))
                    .expect("parses");
            assert_eq!(parsed.media.congestion_control, mode);
        }
        // `gcc` is webrtcsink's own default, so a robot with no key set must land there — naming
        // it must not change what every robot has been running.
        assert_eq!(
            MediaParams::default().congestion_control,
            CongestionControl::Gcc
        );
    }

    /// The starting bitrate follows the picture unless somebody says otherwise — the whole
    /// reason `bitrate` is optional rather than a number to keep in step by hand.
    #[test]
    fn an_unset_bitrate_follows_the_quality() {
        let mut media = MediaParams::default();
        for quality in Quality::ALL {
            media.quality = quality;
            assert_eq!(media.bitrate_resolved(), quality.default_bitrate());
        }
        media.bitrate = Some(3_000_000);
        assert_eq!(media.bitrate_resolved(), 3_000_000);
    }

    /// A bitrate in the wrong unit is the mistake this band exists to catch: `2000` is somebody
    /// who meant kilobits, and it would produce a stream with no picture in it.
    #[test]
    fn a_bitrate_in_kilobits_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[media]\nbitrate = 2000\n");
        assert!(Params::load(&path, true).is_err());
        let path = write(dir.path(), "[media]\nbitrate = 2000000\n");
        assert_eq!(
            Params::load(&path, true).unwrap().media.bitrate_resolved(),
            2_000_000
        );
    }

    /// Today's shipped behaviour, pinned: a robot with no `[media]` section streams its camera
    /// at exactly what `mediad`'s flags used to default to. This section changed where those
    /// numbers live and must not have changed the numbers.
    #[test]
    fn the_defaults_are_what_mediad_streamed_before_the_section_existed() {
        let media = Params::default().media;
        assert!(media.camera, "mediad.service carried --camera");
        assert_eq!(media.quality.size(), (1280, 720));
        assert_eq!(media.quality.fps(), 30);
        assert_eq!(media.bitrate_resolved(), 2_000_000);
    }

    /// Pin the factory overrides separately from the fallback values for a missing TOML.
    #[test]
    fn shipped_config_matches_the_packaged_models_and_factory_settings() {
        let shipped = include_str!("../../deploy/robotd.toml");
        let from_file: Params = toml::from_str(shipped).expect("deploy/robotd.toml must parse");
        let built_in = Params::default();

        assert_eq!(from_file.platform.variant, built_in.platform.variant);
        assert_eq!(from_file.bus.port, built_in.bus.port);
        assert_eq!(from_file.control.hz, built_in.control.hz);
        assert_eq!(from_file.control.cmd_alpha, built_in.control.cmd_alpha);
        assert_eq!(from_file.control.head_alpha, built_in.control.head_alpha);
        assert_eq!(
            from_file.tof,
            TofParams {
                obstacle_min_zones: 4,
                obstacle_mouth_open_ms: 2000,
                ..built_in.tof
            }
        );
        let shipped_model = |name: &str| {
            let path = PathBuf::from("policies").join(name);
            assert!(
                PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                    .join("..")
                    .join(&path)
                    .is_file(),
                "missing model: {name}"
            );
            PathBuf::from(RELEASE_DIR).join(path)
        };
        assert_eq!(
            from_file.policy.roller,
            Some(shipped_model("rollerswalk_v2.8.onnx"))
        );
        assert_eq!(
            from_file.policy.resolved(),
            ResolvedPolicy {
                walk: shipped_model("walk_v2.14.onnx"),
                stand: Some(shipped_model("standup_v4.4.onnx")),
                sitstand: Some(shipped_model("sitstand_v3.1.onnx")),
                ground_pick: Some(shipped_model("ground_pick_v3.2.onnx")),
                kick_left: Some(shipped_model("kick_left_v2.9.onnx")),
                kick_right: Some(shipped_model("kick_right_v2.9.onnx")),
                roulade: Some(shipped_model("roulade_v3.22.onnx")),
                handstand: Some(shipped_model("handstand.onnx")),
                hop_stable: Some(shipped_model("hop_stable.onnx")),
                ground_pick_period: 5.0,
                ground_pick_auto_mouth: true,
                ground_pick_mouth_open_s: 1.5,
                ground_pick_mouth_close_s: 2.5,
                roulade_duration: 3.0,
                ..built_in.policy.resolved()
            }
        );
        assert_eq!(from_file.safety.limp_fall, built_in.safety.limp_fall);
        assert_eq!(
            from_file.safety.battery_empty_shutdown,
            built_in.safety.battery_empty_shutdown
        );
        assert_eq!(
            from_file.update_gate.min_achieved_hz,
            built_in.update_gate.min_achieved_hz
        );
        assert_eq!(
            from_file.update_gate.stall_periods,
            built_in.update_gate.stall_periods
        );
        assert_eq!(
            from_file.update_gate.max_consecutive_errors,
            built_in.update_gate.max_consecutive_errors
        );
        assert_eq!(from_file.media.camera, built_in.media.camera);
        assert_eq!(from_file.media.quality, built_in.media.quality);
        assert_eq!(
            from_file.media.bitrate_resolved(),
            built_in.media.bitrate_resolved()
        );
        assert_eq!(
            from_file.media.congestion_control,
            built_in.media.congestion_control
        );
    }

    /// The resolved walk-mode defaults are the prototype's **current alpha configuration**
    /// — the values `microduck_runtime` ships as built-in defaults, which its installer
    /// deliberately passes no flags to override. Changing any of these silently changes how
    /// the robot moves relative to the thing this daemon replaces.
    #[test]
    fn walk_mode_resolves_to_the_prototype_alpha_config() {
        let p = Params::default().policy.resolved();
        assert_eq!(p.mode, Mode::Walk);
        assert_eq!(p.action_scale, 1.0);
        assert_eq!(p.standing_action_scale, 1.0);
        assert_eq!(p.standing_gain_ratio, 1.0, "--standing-kp-ratio");
        assert_eq!(p.gain, 5, "HD1910 BAM Kp");
        assert_eq!(p.head_lowpass, None, "training has no action low-pass");
        assert_eq!(p.legs_lowpass, None, "training has no action low-pass");
        assert_eq!(p.ground_pick_period, 4.0);
        assert_eq!(p.ground_pick_action_scale, 1.0);
        assert_eq!(p.ground_pick_gain_ratio, 1.0);
        assert_eq!(p.kick_duration, 0.5);
        assert_eq!(p.roulade_duration, 1.0, "one roll, the measured time");
        assert_eq!(p.roulade_action_scale, 1.0);
        assert_eq!(p.roulade_gain_ratio, 1.0);
        assert!(!p.voltage_adapt, "off by default in the prototype");
        assert_eq!(p.nominal_voltage, 7.4, "2S pack");

        let name = |p: &Option<std::path::PathBuf>| {
            p.as_ref()
                .and_then(|p| p.file_name())
                .map(|n| n.to_string_lossy().into_owned())
        };
        assert!(p.walk.ends_with("policies/walk_v2.14.onnx"));
        assert_eq!(name(&p.stand).as_deref(), Some("standup_v4.4.onnx"));
        assert_eq!(name(&p.sitstand).as_deref(), Some("sitstand_v3.1.onnx"));
        assert_eq!(
            name(&p.ground_pick).as_deref(),
            Some("ground_pick_v3.2.onnx")
        );
        assert_eq!(name(&p.kick_left).as_deref(), Some("kick_left_v2.9.onnx"));
        assert_eq!(name(&p.kick_right).as_deref(), Some("kick_right_v2.9.onnx"));
        assert_eq!(name(&p.roulade).as_deref(), Some("roulade_v3.22.onnx"));
    }

    /// Command smoothing matches the prototype's `--cmd-alpha` / `--head-alpha`.
    #[test]
    fn command_smoothing_defaults_match_the_prototype() {
        let c = Control::default();
        assert_eq!(c.cmd_alpha, 0.2);
        assert_eq!(c.head_alpha, 0.2);
    }

    fn assert_no_shoe_policies(p: &ResolvedPolicy) {
        assert!(p.stand.is_none() && p.stand_calibration.is_none());
        assert!(p.sitstand.is_none() && p.ground_pick.is_none());
        assert!(p.kick_left.is_none() && p.kick_right.is_none());
        assert!(p.roulade.is_none() && p.handstand.is_none() && p.hop_stable.is_none());
    }

    #[test]
    fn roller_home_checks_width_units_and_mouth() {
        let dir = tempfile::tempdir().unwrap();
        for (n, index, value) in [
            (14, 0, "0.0"),
            (15, 2, "nan"),
            (15, 3, "30.0"),
            (15, 9, "1.0"),
        ] {
            let mut angles = vec!["0.0"; n];
            angles[index] = value;
            let path = write(
                dir.path(),
                &format!("[policy]\nroller_home = [{}]\n", angles.join(", ")),
            );
            assert!(Params::load(&path, true).is_err());
        }
    }

    #[test]
    fn roller_mode_only_loads_locomotion() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[policy]\nmode = \"roller\"\n");
        let p = Params::load(&path, true).unwrap().policy.resolved();

        assert_eq!(p.mode, Mode::Roller);
        assert!(p.walk.ends_with("policies/rollerswalk_v2.8.onnx"));
        assert_no_shoe_policies(&p);
        assert_eq!(p.action_scale, 1.0);
        assert_eq!(p.ground_pick_period, 3.0);
        assert_eq!(p.ground_pick_action_scale, 1.0);
        assert_eq!(p.head_lowpass, None, "training has no action low-pass");
        assert_eq!(p.legs_lowpass, None);
        assert_eq!(p.gain, 5, "variant default, not the drive mode");
    }

    #[test]
    fn default_paths_match_the_release_config() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), include_str!("../../deploy/robotd.toml"));
        let deployed = Params::load(&path, true).unwrap().policy;
        let defaults = PolicyParams::default().resolved();
        assert_eq!(Some(defaults.walk), deployed.walk);
        assert_eq!(defaults.stand, deployed.stand);
        assert_eq!(defaults.sitstand, deployed.sitstand);
        assert_eq!(defaults.ground_pick, deployed.ground_pick);
        assert_eq!(defaults.kick_left, deployed.kick_left);
        assert_eq!(defaults.kick_right, deployed.kick_right);
        assert_eq!(defaults.roulade, deployed.roulade);
        let roller = PolicyParams {
            mode: Mode::Roller,
            ..PolicyParams::default()
        };
        assert_eq!(Some(roller.resolved().walk), deployed.roller);
    }

    #[test]
    fn deployed_modes_keep_independent_locomotion_models() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), include_str!("../../deploy/robotd.toml"));
        let mut params = Params::load(&path, true).unwrap();
        let walking = params.resolved_policy();
        assert_eq!(walking.mode, Mode::Walk);
        assert!(walking.walk.ends_with("walk_v2.14.onnx"));
        let configured_walk = params.policy.walk.clone();
        let configured_roller = params.policy.roller.clone();

        params.policy.mode = Mode::Roller;
        std::fs::write(&path, toml::to_string(&params).unwrap()).unwrap();
        params = Params::load(&path, true).unwrap();
        let roller = params.resolved_policy();
        assert!(roller.walk.ends_with("rollerswalk_v2.8.onnx"));
        assert_no_shoe_policies(&roller);
        assert!(params.policy.remember_mode);
        assert!(params.policy.roller_home.is_some());
        assert_eq!(roller.gain, walking.gain);
        assert_eq!(roller.action_scale, walking.action_scale);
        assert_eq!(params.policy.walk, configured_walk);
        assert_eq!(params.policy.roller, configured_roller);

        params.policy.mode = Mode::Walk;
        assert_eq!(params.resolved_policy(), walking);
    }

    #[test]
    fn each_locomotion_mode_uses_its_own_default() {
        let mut policy = PolicyParams {
            mode: Mode::Roller,
            walk: Some("custom_walk.onnx".into()),
            ..PolicyParams::default()
        };
        assert!(
            policy
                .resolved()
                .walk
                .ends_with("policies/rollerswalk_v2.8.onnx")
        );
        policy.mode = Mode::Walk;
        policy.walk = None;
        policy.roller = Some("custom_roller.onnx".into());
        assert!(policy.resolved().walk.ends_with("policies/walk_v2.14.onnx"));
    }

    #[test]
    fn locomotion_models_cannot_be_disabled_with_none() {
        let dir = tempfile::tempdir().unwrap();
        for mode in ["walk", "roller"] {
            for slot in ["walk", "roller"] {
                for sentinel in ["none", "None", "NONE"] {
                    let path = write(
                        dir.path(),
                        &format!("[policy]\nmode = \"{mode}\"\n{slot} = \"{sentinel}\"\n"),
                    );
                    assert!(matches!(
                        Params::load(&path, true),
                        Err(ParamsError::LocomotionPolicy { slot: rejected, .. }) if rejected == slot
                    ));
                }
            }
        }
    }

    #[test]
    fn microduck_resolves_xl330_actuator_numbers() {
        let mut p = Params::default();
        p.platform.variant = Variant::MicroDuck;
        assert_eq!(p.driver(), Driver::Xl330);
        assert!(p.platform.variant.imu_on_bus());
        let r = p.resolved_policy();
        assert_eq!(r.gain, 200);
        assert_eq!(r.nominal_voltage, 7.4);
        assert_eq!(p.gain_limp(), 50);
    }

    #[test]
    fn every_variant_label_round_trips() {
        assert_eq!(VARIANT_LABELS.len(), Variant::ALL.len());
        for (label, variant) in VARIANT_LABELS.iter().zip(Variant::ALL) {
            assert_eq!(*label, variant.as_str());
            let parsed: Params =
                toml::from_str(&format!("[platform]\nvariant = \"{label}\"\n")).expect("parses");
            assert_eq!(parsed.platform.variant, variant);
        }
        assert_eq!(Params::default().platform.variant, Variant::OpenMicroDuck);
        assert_eq!(Params::default().gain(), 5);
        assert_eq!(Params::default().gain_limp(), 1);
    }

    /// `"none"` disables an optional slot outright — the prototype's `--sitstand-policy None`
    /// convention — and `1.0` turns a low-pass into a pass-through, which is how its preset
    /// spells "off".
    #[test]
    fn none_and_unity_are_the_off_switches() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(
            dir.path(),
            "[policy]\nsitstand = \"None\"\nhead_lowpass = 1.0\n",
        );
        let p = Params::load(&path, true).unwrap().policy.resolved();
        assert_eq!(p.sitstand, None);
        assert_eq!(
            p.head_lowpass, None,
            "alpha 1.0 is a pass-through, so store it as off"
        );
        assert_eq!(p.legs_lowpass, None, "the other filter keeps its default");
    }

    /// A typo in a key is named and ignored, and the setting it was aimed at keeps its default.
    ///
    /// It used to be fatal, on the argument that silently ignoring `min_acheived_hz` leaves the
    /// operator believing they moved a threshold they did not. The value of that is real and is
    /// why the key is named at `warn`; what it does not justify is a robot that will not start.
    /// See [`without_unknown_keys`].
    #[test]
    fn a_typo_is_ignored_and_leaves_the_real_key_alone() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[update_gate]\nmin_acheived_hz = 10.0\n");
        let p = Params::load(&path, true).expect("a typo must not stop the robot starting");
        assert_eq!(
            p.update_gate.min_achieved_hz,
            UpdateGate::default().min_achieved_hz,
            "the misspelt key must not have moved the real one"
        );

        let (_, ignored) = without_unknown_keys("[update_gate]\nmin_acheived_hz = 10.0\n")
            .expect("an unknown key is what this file has");
        assert_eq!(ignored, ["update_gate.min_acheived_hz"]);
    }

    /// The renamed section, reported as the section rather than as each key under it.
    ///
    /// `install.sh` never overwrites `robotd.toml`, so a board carrying `[health]` keeps it
    /// across every update. That used to mean a `robotd` that would not start; it now means a
    /// line in the journal naming the section and a robot that walks.
    #[test]
    fn the_old_health_section_name_is_ignored_by_name() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[health]\nmin_achieved_hz = 40.0\n");
        assert!(Params::load(&path, true).is_ok());

        let (_, ignored) = without_unknown_keys("[health]\nmin_achieved_hz = 40.0\n").unwrap();
        assert_eq!(ignored, ["[health]"], "one decision, not one line per key");
    }

    /// The incident this came from. A robot running the `duck-chorale` branch had `[chorale]`
    /// in its `robotd.toml`; `main` has no such feature, so the update to it produced a `robotd`
    /// that exited on every start, a health gate that timed out, and four rollbacks in a row —
    /// over a section that does nothing.
    #[test]
    fn a_section_from_another_branch_does_not_stop_the_robot() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(
            dir.path(),
            "[control]\nhz = 50\n\n[chorale]\naccept = true\n",
        );
        let p = Params::load(&path, true).expect("an inert section must not be fatal");
        assert_eq!(p.control.hz, 50, "the rest of the file must still be read");
    }

    /// The other half, so leniency cannot become "accept anything". A value of the wrong type is
    /// still an error, with its position, exactly as before.
    #[test]
    fn a_bad_value_is_still_rejected_with_its_position() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[control]\nhz = \"fast\"\n");
        let err = Params::load(&path, true)
            .expect_err("a string where a number belongs is not something to warn about")
            .to_string();
        assert!(err.contains("line"), "{err}");
    }

    /// A real error sharing a file with an inert one. The error must be about `hz`, and must not
    /// be about `[chorale]` — naming the section this release just declared harmless as the
    /// reason the daemon will not start is how someone spends an afternoon deleting the wrong
    /// thing.
    #[test]
    fn a_bad_value_beside_an_unknown_section_names_the_bad_value() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(
            dir.path(),
            "[chorale]\naccept = true\n\n[control]\nhz = \"fast\"\n",
        );
        let err = Params::load(&path, true)
            .expect_err("the file still does not parse")
            .to_string();
        assert!(err.contains("hz"), "{err}");
        assert!(!err.contains("chorale"), "{err}");
    }

    /// And a file that is not TOML at all fails as it always did, rather than being pruned into
    /// something that parses.
    #[test]
    fn a_syntax_error_is_still_a_syntax_error() {
        let dir = tempfile::tempdir().unwrap();
        let path = write(dir.path(), "[control\nhz = 50\n");
        assert!(Params::load(&path, true).is_err());
    }

    /// A file this build understands completely takes the strict path and reports nothing.
    #[test]
    fn a_clean_file_has_nothing_to_report() {
        assert!(without_unknown_keys("[control]\nhz = 50\n").is_none());
    }

    /// Zero would divide by zero when computing the period; absurdly high would spin.
    #[test]
    fn an_impossible_rate_is_rejected_at_startup() {
        let dir = tempfile::tempdir().unwrap();
        for hz in ["0", "5000"] {
            let path = write(dir.path(), &format!("[control]\nhz = {hz}\n"));
            assert!(Params::load(&path, true).is_err(), "hz = {hz} was accepted");
        }
    }
}
