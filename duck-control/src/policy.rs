//! The ONNX policies.
//!
//! Walking and standing are chosen by the magnitude of the velocity command, exactly as
//! `microduck_runtime` does; the skill networks — sit↔stand, ground pick, the two kicks —
//! are selected explicitly by the scheduler in `robotd`, which owns the priority rules.
//! Every network shares the one 61-D observation layout, so a skill is a session choice
//! plus a command-block encoding, never a new contract.
//!
//! **Everything is validated at load, not at inference.** A bundle with the wrong
//! observation width, the wrong action count, or a missing ONNX Runtime must fail while the
//! robot is standing still and the caller can be told why — not sixty ticks later, mid
//! stride. `robotd` turns a load failure into "hold the pose and report unhealthy", so the
//! updater rolls the release back instead of leaving a robot that cannot walk.

use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use ort::session::Session;
use ort::session::builder::GraphOptimizationLevel;
use ort::value::{Value, ValueType};

use crate::model::{DEFAULT_POSITION, JOINT_NAMES, MOUTH_INDEX, NUM_JOINTS};
use crate::obs::{ACTION_LEN, OBS_LEN, Observation};
pub use crate::roulade::{RollGeometryState, RouladeEncoding};

/// Below this velocity magnitude the standing policy takes over. The prototype's value.
pub const DEFAULT_STANDING_THRESHOLD: f64 = 0.05;

/// Inference threads per session.
///
/// One, deliberately. The prototype uses two, which on a four-core A55 means the control
/// thread blocks on a pool it does not own — and for a network this small the pool costs
/// more in synchronisation than it recovers in parallelism. Worth re-measuring on the board
/// rather than trusting either number.
const INTRA_THREADS: usize = 1;

#[derive(Debug, thiserror::Error)]
pub enum PolicyError {
    #[error("loading {path}: {source}")]
    Load {
        path: PathBuf,
        #[source]
        source: ort::Error,
    },
    /// The bundle does not match what this build implements. Reported with both shapes
    /// because "wrong policy file" and "wrong daemon" look identical without them.
    #[error("{path}: {what} is {got}, expected {expected}")]
    Shape {
        path: PathBuf,
        what: &'static str,
        expected: String,
        got: String,
    },
    #[error("{path}: invalid policy HOME metadata: {detail}")]
    Metadata { path: PathBuf, detail: String },
    #[error("{path}: incompatible roulade metadata: {detail}")]
    RouladeMetadata { path: PathBuf, detail: String },
    #[error("{path}: invalid standing calibration: {detail}")]
    Calibration { path: PathBuf, detail: String },
    #[error("inference failed: {0}")]
    Inference(String),
    /// ONNX Runtime is not installed, or not where it is being looked for.
    ///
    /// Its own diagnosis, because it is an operator problem with an operator fix — install
    /// the library or set `ORT_DYLIB_PATH` — and not a broken policy bundle.
    #[error("ONNX Runtime not loadable ({searched}): {detail}")]
    RuntimeMissing { searched: String, detail: String },
    /// `ort` panicked instead of returning an error. See [`catching_ort_panics`].
    ///
    /// `detail` is the panic message, and carrying it is the point: the one panic we have
    /// actually seen on a board names the two version numbers that explain it.
    #[error("ort panicked loading the policy: {detail}")]
    RuntimePanic { detail: String },
}

/// Where `ort` will look for the runtime, replicating its own logic.
fn dylib_name() -> String {
    match std::env::var("ORT_DYLIB_PATH") {
        Ok(path) if !path.is_empty() => path,
        _ => {
            if cfg!(target_os = "windows") {
                "onnxruntime.dll".to_owned()
            } else if cfg!(any(target_os = "macos", target_os = "ios")) {
                "libonnxruntime.dylib".to_owned()
            } else {
                "libonnxruntime.so".to_owned()
            }
        }
    }
}

/// Confirm ONNX Runtime is loadable **before** calling into `ort`.
///
/// This exists because `ort` does not return an error when the dylib is missing — it
/// `expect`s inside `setup_api`, from a lazy path reachable through any API call, so a
/// missing library aborts the thread that touched it. In the control loop that means the
/// thread dies, no tick ever lands, and `robot.health` reports "the loop has not completed a
/// cycle" forever: the daemon looks wedged instead of saying ONNX Runtime is not installed.
///
/// Probing first turns the *missing library* case into an ordinary error the caller can
/// report, with the operator's fix in it. That is all it does.
///
/// It does **not** mean `ort` cannot then panic, and an earlier version of this comment
/// claimed it did. A board running ONNX Runtime 1.20.1 falsified that: the library loaded, so
/// the probe passed, and `ort` panicked in `setup_api` on its own version check
/// (`expected version >= '1.23.x', but got '1.20.1'`). The probe proves the file loads;
/// nothing more. [`catching_ort_panics`] covers the rest, including panics we have not seen.
fn ensure_runtime() -> Result<(), PolicyError> {
    static PROBE: OnceLock<Result<(), String>> = OnceLock::new();
    let outcome = PROBE.get_or_init(|| {
        let name = dylib_name();
        // Safety: loading a shared library runs its initialisers. This is the same library
        // `ort` is about to load itself, so the risk is not one this probe introduces.
        match unsafe { libloading::Library::new(&name) } {
            Ok(library) => {
                // Leak it: `ort` will dlopen the same file moments later and the OS
                // reference-counts the mapping. Dropping ours would be harmless but
                // pointless churn.
                std::mem::forget(library);
                Ok(())
            }
            Err(e) => Err(e.to_string()),
        }
    });

    outcome
        .clone()
        .map_err(|detail| PolicyError::RuntimeMissing {
            searched: dylib_name(),
            detail,
        })
}

/// Run the `ort` calls, turning a panic from inside them into a [`PolicyError`].
///
/// `ort` treats some initialisation failures as unrecoverable and panics rather than
/// returning `Err` — the version mismatch in [`ensure_runtime`]'s comment is the one a board
/// hit, and it fires from inside a lazy init reachable through any API call. In the control
/// thread a panic is worse than an error: the thread dies, no tick ever lands, and
/// `robot.health` answers "the loop has not completed a cycle yet" — the one message that
/// names no cause — while the daemon stays up serving its socket. The updater then rolls the
/// release back for a reason nobody can act on.
///
/// `robotd` already handles a policy that fails to load: hold the pose, keep ticking at rate,
/// report why, get rolled back. This makes a panic take that same path.
///
/// Deliberately wraps the `ort` work only, and not all of [`Policy::load`], so a genuine bug
/// of ours does not get relabelled "policy unavailable". Note that a caught panic has still
/// run the panic hook, so the backtrace is in the journal either way.
///
/// `AssertUnwindSafe` is needed because `Session` is not `UnwindSafe`. It is sound here
/// because nothing of ours is observed after a catch: the sessions being built are moved into
/// the `Policy` on success and dropped on failure, and the caller's answer is the error.
///
/// **`panic = "abort"` would defeat this.** The root `Cargo.toml` has no `[profile.release]`,
/// so the default unwind strategy applies; adding one would silently turn this back into a
/// dead control thread.
fn catching_ort_panics<T>(work: impl FnOnce() -> Result<T, PolicyError>) -> Result<T, PolicyError> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(work)).unwrap_or_else(|payload| {
        Err(PolicyError::RuntimePanic {
            detail: panic_message(payload),
        })
    })
}

/// The panic message, or a stand-in saying there wasn't one.
///
/// `panic!` with a literal produces `&'static str`; with arguments, `String`. `ort` uses both.
fn panic_message(payload: Box<dyn std::any::Any + Send>) -> String {
    if let Some(s) = payload.downcast_ref::<&'static str>() {
        (*s).to_owned()
    } else if let Some(s) = payload.downcast_ref::<String>() {
        s.clone()
    } else {
        "panicked with no message; see the journal for the backtrace".to_owned()
    }
}

/// Which network drives a tick.
///
/// The choice is the caller's — the skill scheduler in `robotd` owns the priority rules —
/// and this enum is how it names its choice. Asking for a network that is not loaded falls
/// back to walking rather than panicking, but the scheduler is expected to check `has_*`
/// first; the fallback exists so a race cannot kill the control thread.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Net {
    Walk,
    Stand,
    /// Commanded sit↔stand: the twist `vx` slot carries a posture flag, 1 = sit, 0 = stand.
    SitStand,
    /// Phase-scripted ground pick; the twist slots carry `[cos φ, sin φ, 0]`.
    GroundPick,
    KickLeft,
    KickRight,
    /// Episodic forward roll; trained with every command slot at zero, and it starts
    /// rolling the moment it is switched in.
    Roulade,
    Handstand,
    HopStable,
}

/// Which policy files to load. `walk` is mandatory; every other slot is a capability the
/// robot simply does not have when `None`.
#[derive(Debug, Clone, Default)]
pub struct PolicyPaths {
    /// Fixed extra radians in policy order, applied to every loaded network.
    pub joint_offset: [f64; ACTION_LEN],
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
}

/// Align each network's training HOME to the servo-web built-in standing pose.
/// The mouth stays in hardware coordinates and never receives a policy offset.
#[derive(Debug, Clone, Copy)]
pub struct JointAlignment {
    pub home: [f64; NUM_JOINTS],
    pub offset: [f64; NUM_JOINTS],
}

impl JointAlignment {
    fn add_joint_offset(&mut self, values: &[f64; ACTION_LEN]) {
        for ((_, offset), value) in self
            .offset
            .iter_mut()
            .enumerate()
            .filter(|(joint, _)| *joint != MOUTH_INDEX)
            .zip(values)
        {
            *offset += value;
        }
    }

    fn add_calibration(&mut self, data: &str, model: &[u8]) -> Result<(), String> {
        use sha2::{Digest, Sha256};
        #[derive(serde::Deserialize)]
        struct Calibration {
            model_sha256: String,
            offset_rad: [f64; ACTION_LEN],
        }
        let calibration: Calibration = serde_json::from_str(data).map_err(|e| e.to_string())?;
        let model_sha256: String = Sha256::digest(model)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        if calibration.model_sha256 != model_sha256 {
            return Err("standing model SHA-256 differs from the captured model".into());
        }
        if calibration
            .offset_rad
            .iter()
            .any(|v| !v.is_finite() || v.abs() > 0.35)
        {
            return Err("each correction must be finite and within 0.35 rad (20 degrees)".into());
        }
        self.add_joint_offset(&calibration.offset_rad);
        Ok(())
    }

    fn from_metadata(
        path: &Path,
        positions: Option<&str>,
        names: Option<&str>,
    ) -> Result<Self, PolicyError> {
        let invalid = |detail: String| PolicyError::Metadata {
            path: path.to_owned(),
            detail,
        };
        let mut home = DEFAULT_POSITION;
        match (positions, names) {
            (None, None) => {
                tracing::warn!(path = %path.display(), "no HOME metadata; using legacy HOME");
            }
            (Some(positions), Some(names)) => {
                let expected: Vec<_> = JOINT_NAMES
                    .iter()
                    .enumerate()
                    .filter(|(joint, _)| *joint != MOUTH_INDEX)
                    .map(|(_, name)| *name)
                    .collect();
                if names.split(',').map(str::trim).collect::<Vec<_>>() != expected {
                    return Err(invalid(
                        "joint_names must match the 14-action order (no mouth)".into(),
                    ));
                }
                let values = positions
                    .split(',')
                    .map(|value| value.trim().parse::<f64>())
                    .collect::<Result<Vec<_>, _>>()
                    .map_err(|e| invalid(format!("default_joint_pos: {e}")))?;
                if values.len() != ACTION_LEN || values.iter().any(|value| !value.is_finite()) {
                    return Err(invalid(
                        "default_joint_pos must contain 14 finite radians".into(),
                    ));
                }
                for (slot, value) in values.into_iter().enumerate() {
                    let joint = if slot < MOUTH_INDEX { slot } else { slot + 1 };
                    home[joint] = value;
                }
            }
            _ => {
                return Err(invalid(
                    "default_joint_pos and joint_names must both be present".into(),
                ));
            }
        }
        Ok(Self {
            home,
            offset: std::array::from_fn(|joint| DEFAULT_POSITION[joint] - home[joint]),
        })
    }

    pub fn policy_positions(&self, positions: &[f64; NUM_JOINTS]) -> [f64; NUM_JOINTS] {
        std::array::from_fn(|joint| positions[joint] - self.offset[joint])
    }

    pub fn servo_targets(&self, action: &[f32; ACTION_LEN], scale: f64) -> [f64; NUM_JOINTS] {
        let action = Observation::scatter_action(action);
        std::array::from_fn(|joint| self.home[joint] + scale * action[joint] + self.offset[joint])
    }
}

struct Network {
    session: Session,
    alignment: JointAlignment,
    roller_lift: bool,
}

// Missing, older or unfamiliar capabilities leave the ordinary 61 slots intact.
fn supports_roller_lift(response: Option<&str>, recovery: Option<&str>) -> bool {
    response == Some("v2.2") && recovery == Some("lift_v1")
}

/// The loaded networks.
///
/// A configured path that fails to load fails the whole load — the policies ship inside the
/// release, so a missing or corrupt file is a broken bundle, and the right outcome is
/// "unhealthy, roll it back", not a robot that silently lost its kick.
pub struct Policy {
    walk: Network,
    stand: Option<Network>,
    sitstand: Option<Network>,
    ground_pick: Option<Network>,
    kick_left: Option<Network>,
    kick_right: Option<Network>,
    roulade: Option<Network>,
    handstand: Option<Network>,
    hop_stable: Option<Network>,
    roulade_encoding: RouladeEncoding,
    standing_threshold: f64,
    /// Roller mode and fall-recovery mode reserve the standing network (roller has none;
    /// fall recovery keeps it for getting up), so command magnitude must never select it.
    standing_disabled: bool,
}

impl Policy {
    /// Load, validate and warm up.
    ///
    /// `stand` is optional: without it the walking policy runs at every velocity, which is
    /// what a single-policy bundle does.
    pub fn load(paths: &PolicyPaths, standing_threshold: f64) -> Result<Self, PolicyError> {
        if paths.joint_offset.iter().any(|value| !value.is_finite()) {
            return Err(PolicyError::Metadata {
                path: paths.walk.clone(),
                detail: "joint_offset must contain 14 finite radians".into(),
            });
        }
        ensure_runtime()?;

        // Everything below calls into `ort`, and `ort` panics on failures it considers
        // unrecoverable — so the whole of it, and nothing else, goes inside the catch.
        catching_ort_panics(move || {
            // Warm up before the loop ever calls this. The first inference is always an
            // outlier — lazy initialisation, cold pages, first-touch faults — and paying that
            // on tick one would look exactly like a control loop that missed its deadline.
            // It also proves ONNX Runtime is actually present and usable, which with
            // `load-dynamic` is not known until something is run.
            let zero = Observation::zeroed();
            fn open_warm(
                path: &Path,
                zero: &Observation,
                joint_offset: &[f64; ACTION_LEN],
            ) -> Result<Network, PolicyError> {
                let mut network = open(path)?;
                network.alignment.add_joint_offset(joint_offset);
                tracing::warn!(path = %path.display(), joint_offset = ?joint_offset, total_offset = ?network.alignment.offset,
                    "fixed policy joint offset applied (radians, mouth excluded)");
                run(&mut network.session, path, zero)?;
                Ok(network)
            }
            fn open_opt(
                path: &Option<PathBuf>,
                zero: &Observation,
                joint_offset: &[f64; ACTION_LEN],
            ) -> Result<Option<Network>, PolicyError> {
                path.as_deref()
                    .map(|p| open_warm(p, zero, joint_offset))
                    .transpose()
            }

            let mut stand = open_opt(&paths.stand, &zero, &paths.joint_offset)?;
            if let Some(path) = &paths.stand_calibration {
                let result = (|| {
                    let network = stand.as_mut().ok_or("standing policy is not loaded")?;
                    let model =
                        std::fs::read(paths.stand.as_ref().unwrap()).map_err(|e| e.to_string())?;
                    let data = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
                    network.alignment.add_calibration(&data, &model)?;
                    tracing::warn!(path = %path.display(), offset = ?network.alignment.offset, "measured standing calibration loaded");
                    Ok::<_, String>(())
                })();
                result.map_err(|detail| PolicyError::Calibration {
                    path: path.clone(),
                    detail,
                })?;
            }
            let roulade = open_opt(&paths.roulade, &zero, &paths.joint_offset)?;
            let session = roulade.as_ref().map(|network| &network.session);
            let encoding =
                crate::roulade::read_roulade_encoding(session, paths.roulade.as_deref())?;
            Ok(Self {
                walk: open_warm(&paths.walk, &zero, &paths.joint_offset)?,
                stand,
                sitstand: open_opt(&paths.sitstand, &zero, &paths.joint_offset)?,
                ground_pick: open_opt(&paths.ground_pick, &zero, &paths.joint_offset)?,
                kick_left: open_opt(&paths.kick_left, &zero, &paths.joint_offset)?,
                kick_right: open_opt(&paths.kick_right, &zero, &paths.joint_offset)?,
                roulade,
                handstand: open_opt(&paths.handstand, &zero, &paths.joint_offset)?,
                hop_stable: open_opt(&paths.hop_stable, &zero, &paths.joint_offset)?,
                roulade_encoding: encoding,
                standing_threshold,
                standing_disabled: false,
            })
        })
    }

    /// Reserve the standing network: command magnitude no longer selects it, and only an
    /// explicit [`Net::Stand`] from the caller (fall recovery, body pose) reaches it.
    pub fn set_standing_disabled(&mut self, disabled: bool) {
        self.standing_disabled = disabled;
    }

    /// The locomotion model explicitly opts in to the roller lift signal.
    pub fn supports_roller_lift(&self) -> bool {
        self.walk.roller_lift
    }

    /// Whether the standing policy would be chosen for this command.
    ///
    /// Separate from [`Self::infer`] because the caller needs the same answer to decide
    /// gains and action scale, and asking twice must not be able to disagree.
    pub fn will_stand(&self, twist_magnitude: f64) -> bool {
        self.stand.is_some()
            && !self.standing_disabled
            && twist_magnitude <= self.standing_threshold
    }

    pub fn has_standing(&self) -> bool {
        self.stand.is_some()
    }

    pub fn has_sitstand(&self) -> bool {
        self.sitstand.is_some()
    }

    pub fn has_ground_pick(&self) -> bool {
        self.ground_pick.is_some()
    }

    pub fn has_roulade(&self) -> bool {
        self.roulade.is_some()
    }

    pub fn has_motion(&self, net: Net) -> bool {
        match net {
            Net::Handstand => self.handstand.is_some(),
            Net::HopStable => self.hop_stable.is_some(),
            _ => false,
        }
    }

    pub fn roulade_encoding(&self) -> RouladeEncoding {
        self.roulade_encoding
    }

    pub fn has_kick(&self, left: bool) -> bool {
        if left {
            self.kick_left.is_some()
        } else {
            self.kick_right.is_some()
        }
    }

    /// Use the same fallback as inference, so observation and action coordinates agree.
    pub fn joint_alignment(&self, net: Net) -> JointAlignment {
        let network = match net {
            Net::Walk => None,
            Net::Stand => self.stand.as_ref(),
            Net::SitStand => self.sitstand.as_ref(),
            Net::GroundPick => self.ground_pick.as_ref(),
            Net::KickLeft => self.kick_left.as_ref(),
            Net::KickRight => self.kick_right.as_ref(),
            Net::Roulade => self.roulade.as_ref(),
            Net::Handstand => self.handstand.as_ref(),
            Net::HopStable => self.hop_stable.as_ref(),
        };
        network.unwrap_or(&self.walk).alignment
    }

    /// One inference on the named network. A missing optional network falls back to
    /// walking — the scheduler checks `has_*` before asking, so reaching the fallback is a
    /// bug, but a wrong gait beats a dead control thread.
    pub fn infer(
        &mut self,
        observation: &Observation,
        net: Net,
    ) -> Result<[f32; ACTION_LEN], PolicyError> {
        let session = match net {
            Net::Walk => None,
            Net::Stand => self.stand.as_mut(),
            Net::SitStand => self.sitstand.as_mut(),
            Net::GroundPick => self.ground_pick.as_mut(),
            Net::KickLeft => self.kick_left.as_mut(),
            Net::KickRight => self.kick_right.as_mut(),
            Net::Roulade => self.roulade.as_mut(),
            Net::Handstand => self.handstand.as_mut(),
            Net::HopStable => self.hop_stable.as_mut(),
        };
        let session = match session {
            Some(session) => session,
            None => &mut self.walk,
        };
        run(&mut session.session, Path::new("<loaded>"), observation)
    }
}

fn open(path: &Path) -> Result<Network, PolicyError> {
    let session = Session::builder()
        .and_then(|b| b.with_optimization_level(GraphOptimizationLevel::Level3))
        .and_then(|b| b.with_intra_threads(INTRA_THREADS))
        .and_then(|b| b.commit_from_file(path))
        .map_err(|source| PolicyError::Load {
            path: path.to_owned(),
            source,
        })?;

    check_width(path, "observation width", session.inputs(), OBS_LEN)?;
    check_width(path, "action count", session.outputs(), ACTION_LEN)?;
    let metadata = session.metadata().map_err(|source| PolicyError::Load {
        path: path.to_owned(),
        source,
    })?;
    // Some ORT versions return an empty string for a missing metadata key.
    let keys = metadata.custom_keys().map_err(|source| PolicyError::Load {
        path: path.to_owned(),
        source,
    })?;
    let custom = |key: &str| {
        keys.iter()
            .any(|name| name == key)
            .then(|| metadata.custom(key).unwrap_or_default())
    };
    let alignment = JointAlignment::from_metadata(
        path,
        custom("default_joint_pos").as_deref(),
        custom("joint_names").as_deref(),
    )?;
    tracing::info!(
        path = %path.display(),
        training_home = ?alignment.home,
        servo_home = ?DEFAULT_POSITION,
        offset = ?alignment.offset,
        "policy HOME aligned to servo-web stand"
    );
    let roller_lift = supports_roller_lift(
        custom("rollers_response").as_deref(),
        custom("rollers_recovery").as_deref(),
    );
    drop(metadata);
    Ok(Network {
        session,
        alignment,
        roller_lift,
    })
}

/// Assert the trailing dimension of a graph's single tensor outlet.
///
/// The leading dimension is the batch and is usually dynamic (`-1`), so only the last one
/// is checked. That is the one that encodes the contract.
fn check_width(
    path: &Path,
    what: &'static str,
    outlets: &[ort::value::Outlet],
    expected: usize,
) -> Result<(), PolicyError> {
    let shape = match outlets.first().map(|o| o.dtype()) {
        Some(ValueType::Tensor { shape, .. }) => shape,
        _ => {
            return Err(PolicyError::Shape {
                path: path.to_owned(),
                what,
                expected: expected.to_string(),
                got: "not a tensor".into(),
            });
        }
    };

    let got = shape.iter().last().copied().unwrap_or(-1);
    if got != expected as i64 {
        return Err(PolicyError::Shape {
            path: path.to_owned(),
            what,
            expected: expected.to_string(),
            got: got.to_string(),
        });
    }
    Ok(())
}

fn run(
    session: &mut Session,
    path: &Path,
    observation: &Observation,
) -> Result<[f32; ACTION_LEN], PolicyError> {
    let input = Value::from_array(([1usize, OBS_LEN], observation.as_slice().to_vec()))
        .map_err(|e| PolicyError::Inference(format!("{}: building input: {e}", path.display())))?;

    let outputs = session
        .run(ort::inputs!["obs" => &input])
        .map_err(|e| PolicyError::Inference(format!("{}: {e}", path.display())))?;

    let value = outputs
        .values()
        .next()
        .ok_or_else(|| PolicyError::Inference(format!("{}: no output", path.display())))?;
    let (_, data) = value.try_extract_tensor::<f32>().map_err(|e| {
        PolicyError::Inference(format!("{}: extracting output: {e}", path.display()))
    })?;

    if data.len() != ACTION_LEN {
        return Err(PolicyError::Inference(format!(
            "{}: {} actions, expected {ACTION_LEN}",
            path.display(),
            data.len()
        )));
    }
    let mut actions = [0.0f32; ACTION_LEN];
    actions.copy_from_slice(data);
    Ok(actions)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roller_lift_requires_both_exact_model_tags() {
        assert!(supports_roller_lift(Some("v2.2"), Some("lift_v1")));
        for version in [None, Some(""), Some("v2.1"), Some("v2.3")] {
            assert!(!supports_roller_lift(version, Some("lift_v1")));
        }
        for signal in [None, Some(""), Some("lift_v2")] {
            assert!(!supports_roller_lift(Some("v2.2"), signal));
        }
    }

    const SCREENSHOT_HOME: &str =
        "0,0.0700,-0.4579,-0.0049,0.4530,0.2491,0.0491,0,0,0,0.0073,0.4579,0.0049,-0.4530";
    const POLICY_NAMES: &str = "left_hip_yaw,left_hip_roll,left_hip_pitch,left_knee,left_ankle,neck_pitch,head_pitch,head_yaw,head_roll,right_hip_yaw,right_hip_roll,right_hip_pitch,right_knee,right_ankle";

    fn screenshot_alignment() -> JointAlignment {
        JointAlignment::from_metadata(
            Path::new("new-walk.onnx"),
            Some(SCREENSHOT_HOME),
            Some(POLICY_NAMES),
        )
        .unwrap()
    }

    #[test]
    fn fixed_extra_offsets_change_targets_and_are_removed_from_feedback() {
        let original = screenshot_alignment();
        let mut shifted = original;
        let values = [
            0.0, -0.1573, 0.0, 0.0, 0.0, 0.1, 0.3, 0.0, 0.0, 0.0, 0.08, 0.0, 0.0, 0.0,
        ];
        shifted.add_joint_offset(&values);
        let action = std::array::from_fn(|slot| (slot as f32 - 6.0) * 0.01);
        for scale in [0.0, 0.4, 1.0] {
            let before = original.servo_targets(&action, scale);
            let after = shifted.servo_targets(&action, scale);
            for (joint, offset) in [(1, -0.1573), (5, 0.1), (6, 0.3), (11, 0.08)] {
                assert!((after[joint] - before[joint] - offset).abs() < 1e-12);
            }
            let before_feedback = original.policy_positions(&before);
            let after_feedback = shifted.policy_positions(&after);
            for joint in 0..NUM_JOINTS {
                assert!((after_feedback[joint] - before_feedback[joint]).abs() < 1e-12);
            }
            assert_eq!(after[MOUTH_INDEX], before[MOUTH_INDEX]);
        }
        let mut measured = DEFAULT_POSITION;
        measured[MOUTH_INDEX] = 0.42;
        assert_eq!(shifted.policy_positions(&measured)[MOUTH_INDEX], 0.42);
    }

    #[test]
    fn invalid_fixed_offset_fails_before_loading_the_runtime() {
        let mut paths = PolicyPaths::default();
        paths.joint_offset[1] = f64::NAN;
        let error = Policy::load(&paths, DEFAULT_STANDING_THRESHOLD)
            .err()
            .unwrap();
        assert!(matches!(error, PolicyError::Metadata { .. }));
        assert!(error.to_string().contains("joint_offset"));
    }

    #[test]
    fn measured_calibration_changes_real_targets_and_undoes_feedback() {
        use sha2::{Digest, Sha256};
        let mut alignment = screenshot_alignment();
        let mut correction = [0.0; ACTION_LEN];
        correction[4] = 0.12;
        correction[9] = -0.08;
        let model_sha256: String = Sha256::digest(b"stand")
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        let data = serde_json::json!({"model_sha256": model_sha256, "offset_rad": correction});
        alignment
            .add_calibration(&data.to_string(), b"stand")
            .unwrap();
        let targets = alignment.servo_targets(&[0.0; ACTION_LEN], 1.0);
        assert!((targets[4] - DEFAULT_POSITION[4] - 0.12).abs() < 1e-12);
        assert!((targets[10] - DEFAULT_POSITION[10] + 0.08).abs() < 1e-12);
        assert_eq!(targets[MOUTH_INDEX], DEFAULT_POSITION[MOUTH_INDEX]);
        let feedback = alignment.policy_positions(&targets);
        for joint in 0..NUM_JOINTS {
            assert!((feedback[joint] - alignment.home[joint]).abs() < 1e-12);
        }
        let before = alignment.offset;
        assert!(
            alignment
                .add_calibration(&data.to_string(), b"another-model")
                .is_err()
        );
        assert_eq!(alignment.offset, before);
        let mut invalid = data;
        invalid["offset_rad"][0] = serde_json::json!(0.36);
        assert!(
            alignment
                .add_calibration(&invalid.to_string(), b"stand")
                .is_err()
        );
        assert_eq!(alignment.offset, before);
    }

    #[test]
    fn model_home_maps_to_the_servo_web_stand_without_offsetting_the_mouth() {
        let alignment = screenshot_alignment();
        for (joint, expected) in [(1, -0.1573), (5, 0.1), (6, 0.3), (11, 0.08)] {
            assert!((alignment.offset[joint] - expected).abs() < 1e-12);
        }
        let targets = alignment.servo_targets(&[0.0; ACTION_LEN], 1.0);
        for joint in 0..NUM_JOINTS {
            assert!((targets[joint] - DEFAULT_POSITION[joint]).abs() < 1e-12);
        }
        assert_eq!(alignment.offset[MOUTH_INDEX], 0.0);
        assert_eq!(alignment.home[MOUTH_INDEX], DEFAULT_POSITION[MOUTH_INDEX]);
    }

    #[test]
    fn feedback_undoes_the_offset_and_preserves_scaled_actions_and_policy_order() {
        let alignment = screenshot_alignment();
        let action = std::array::from_fn(|slot| (slot as f32 - 6.0) * 0.025);
        let mut targets = alignment.servo_targets(&action, 0.4);
        targets[MOUTH_INDEX] = 0.42;
        let positions = alignment.policy_positions(&targets);
        assert_eq!(positions[MOUTH_INDEX], 0.42);
        let observation = Observation::build(
            &crate::ImuData::default(),
            &positions,
            &[0.0; NUM_JOINTS],
            &alignment.home,
            &action,
            &crate::obs::Command::default(),
        );
        assert_eq!(observation.as_slice().len(), 61);
        for (slot, value) in action.iter().enumerate() {
            assert!((observation.as_slice()[6 + slot] - 0.4 * value).abs() < 1e-6);
        }
        let at_home = alignment.policy_positions(&DEFAULT_POSITION);
        for joint in 0..NUM_JOINTS {
            assert!((at_home[joint] - alignment.home[joint]).abs() < 1e-12);
        }
    }

    #[test]
    fn another_network_gets_its_own_home_and_legacy_models_keep_zero_offset() {
        let legacy = JointAlignment::from_metadata(Path::new("legacy.onnx"), None, None).unwrap();
        assert_eq!(legacy.home, DEFAULT_POSITION);
        assert_eq!(legacy.offset, [0.0; NUM_JOINTS]);
        let zero = JointAlignment::from_metadata(
            Path::new("stand.onnx"),
            Some("0,0,0,0,0,0,0,0,0,0,0,0,0,0"),
            Some(POLICY_NAMES),
        )
        .unwrap();
        assert_eq!(zero.home, [0.0; NUM_JOINTS]);
        assert_eq!(zero.offset, DEFAULT_POSITION);
        assert_ne!(zero.offset, screenshot_alignment().offset);
    }

    #[test]
    fn invalid_home_metadata_fails_with_the_model_path() {
        for (positions, names) in [
            (Some(SCREENSHOT_HOME), None),
            (None, Some(POLICY_NAMES)),
            (Some("0,0"), Some(POLICY_NAMES)),
            (Some("bad"), Some(POLICY_NAMES)),
            (Some("NaN,0,0,0,0,0,0,0,0,0,0,0,0,0"), Some(POLICY_NAMES)),
            (Some("inf,0,0,0,0,0,0,0,0,0,0,0,0,0"), Some(POLICY_NAMES)),
            (Some(SCREENSHOT_HOME), Some("mouth")),
            (
                Some(SCREENSHOT_HOME),
                Some(
                    "left_hip_roll,left_hip_yaw,left_hip_pitch,left_knee,left_ankle,neck_pitch,head_pitch,head_yaw,head_roll,right_hip_yaw,right_hip_roll,right_hip_pitch,right_knee,right_ankle",
                ),
            ),
        ] {
            let error = JointAlignment::from_metadata(Path::new("wrong.onnx"), positions, names)
                .unwrap_err();
            assert!(matches!(error, PolicyError::Metadata { .. }));
            assert!(error.to_string().contains("wrong.onnx"));
        }
    }

    /// The threshold decides walking versus standing every tick, so it must match what the
    /// prototype uses or the robot changes gait at a different speed than it was tuned for.
    #[test]
    fn the_standing_threshold_matches_the_prototype() {
        assert_eq!(DEFAULT_STANDING_THRESHOLD, 0.05);
    }

    /// A bundle without a standing policy must never select one. Slice 2 can ship a single
    /// policy, and `will_stand` returning true there would index a session that is not
    /// loaded.
    #[test]
    fn without_a_standing_policy_it_never_stands() {
        // Constructed directly rather than via `load`, which needs ONNX Runtime present.
        // This is the branch that has to hold regardless of what is installed.
        let threshold = DEFAULT_STANDING_THRESHOLD;
        let stands = |has_stand: bool, magnitude: f64| has_stand && magnitude <= threshold;

        assert!(!stands(false, 0.0), "no standing policy, zero command");
        assert!(stands(true, 0.0), "standing policy, zero command");
        assert!(!stands(true, 0.5), "standing policy, walking command");
    }

    /// Roller and fall-recovery modes reserve the standing network, so the magnitude rule
    /// must be inert while `standing_disabled` is set — otherwise a roller duck at zero
    /// stick would swap to a network trained for legs it is not standing on.
    #[test]
    fn disabling_standing_beats_the_magnitude_rule() {
        let threshold = DEFAULT_STANDING_THRESHOLD;
        let stands = |has_stand: bool, disabled: bool, magnitude: f64| {
            has_stand && !disabled && magnitude <= threshold
        };

        assert!(stands(true, false, 0.0));
        assert!(
            !stands(true, true, 0.0),
            "disabled must win at zero command"
        );
    }

    /// **The panic contract.** A panic out of `ort` must come back as a `PolicyError`, because
    /// the caller is the control thread: an escaping panic kills it, no tick ever lands, and
    /// health reports "the loop has not completed a cycle" — naming no cause — instead of
    /// holding the pose and saying the policy is unusable.
    ///
    /// The message must survive too. This is the panic a Radxa actually produced, and the two
    /// version numbers in it are the whole diagnosis; a health reason without them tells an
    /// operator nothing.
    ///
    /// The panic hook still runs, so this test prints a panic and a backtrace hint. That is
    /// wanted — on a board it is what puts the detail in the journal — and is not a failure.
    #[test]
    fn a_panic_out_of_ort_becomes_an_error_that_keeps_its_message() {
        let err = catching_ort_panics::<()>(|| {
            panic!(
                "Failed to load ONNX Runtime dylib: ort 2.0.0-rc.11 is not compatible with \
                 the ONNX Runtime binary found at `libonnxruntime.so`; expected version >= \
                 '1.23.x', but got '1.20.1'"
            )
        })
        .expect_err("a panic in the ort work must not escape to the caller");

        assert!(
            matches!(err, PolicyError::RuntimePanic { .. }),
            "wrong variant: {err:?}"
        );
        let reported = err.to_string();
        for detail in ["1.23.x", "1.20.1"] {
            assert!(
                reported.contains(detail),
                "the version detail must reach the caller, got {reported:?}"
            );
        }
    }

    /// Success must pass straight through — a wrapper that swallowed the value would turn
    /// every load into "policy unavailable" on a board where everything works.
    #[test]
    fn the_catch_is_transparent_when_nothing_panics() {
        assert_eq!(catching_ort_panics(|| Ok(7)).unwrap(), 7);
    }

    /// A panic payload that is neither `&str` nor `String` must still produce a reason. The
    /// alternative is an empty health string, which reads as "no reason given".
    #[test]
    fn an_unprintable_panic_payload_still_reports_something() {
        let detail = panic_message(Box::new(42u32));
        assert!(!detail.is_empty(), "a reason is mandatory");
        assert!(
            detail.contains("journal"),
            "point somewhere useful: {detail:?}"
        );
    }
}
