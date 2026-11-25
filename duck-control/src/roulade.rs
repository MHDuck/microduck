//! Explicit Roulade input contracts; 61D/14D and raw action history remain unchanged.
use crate::policy::PolicyError;
use ort::session::Session;
use std::path::Path;
fn nonempty_metadata(value: Option<&str>) -> Option<&str> {
    value.map(str::trim).filter(|s| !s.is_empty())
}

/// Legacy rolls keep all command slots zero. Tagged models observe elapsed
/// fraction, relative roll-plane direction, and optionally geometric roll history.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum RouladeEncoding {
    Zero,
    ElapsedPlane { period_s: f64 },
    RollState { period_s: f64 },
}

impl RouladeEncoding {
    fn axis(quat: [f64; 4]) -> ([f64; 2], f64) {
        let length = quat.iter().map(|x| x * x).sum::<f64>().sqrt();
        if !length.is_finite() || length < 1e-9 {
            return ([0.0, 1.0], 0.0);
        }
        let [w, x, y, z] = quat.map(|v| v / length);
        let axis = [2.0 * (x * y - w * z), 1.0 - 2.0 * (x * x + z * z)];
        let norm = axis[0].hypot(axis[1]);
        if norm < 1e-9 {
            return ([0.0, 1.0], 0.0);
        }
        (
            [axis[0] / norm, axis[1] / norm],
            (norm / 0.5).clamp(0.0, 1.0),
        )
    }

    pub fn plane_reference(quat: [f64; 4]) -> [f64; 2] {
        Self::axis(quat).0
    }

    pub fn twist(self, elapsed_s: f64, quat: [f64; 4], reference: [f64; 2]) -> [f64; 3] {
        match self {
            // roll_state_v2 is encoded by RollGeometryState, including two tail
            // slots that cannot be represented by this legacy stateless helper.
            Self::Zero | Self::RollState { .. } => [0.0; 3],
            Self::ElapsedPlane { period_s } => {
                let (axis, confidence) = Self::axis(quat);
                let sin = (reference[0] * axis[1] - reference[1] * axis[0]).clamp(-1.0, 1.0);
                let cos = (reference[0] * axis[0] + reference[1] * axis[1]).clamp(-1.0, 1.0);
                [
                    (elapsed_s / period_s).clamp(0.0, 1.0),
                    sin * confidence,
                    (cos - 1.0) * confidence,
                ]
            }
        }
    }
}

/// Observable forward-roll history. Geometry is never discounted by contacts or
/// route quality: those qualify the maneuver in training, not its rotation count.
/// The five features occupy actor slots 48, 49, 50, 55 and 56 in roll_state_v2.
#[derive(Debug, Clone, Copy)]
pub struct RollGeometryState {
    reference: [f64; 2],
    previous_pitch: f64,
    previous_valid: bool,
    accumulated: f64,
    seen_turn: bool,
    heading_sin: f64,
    heading_cos: f64,
    confidence: f64,
}

impl RollGeometryState {
    // wxyz is the mounted body-to-world quaternion, as in the shared IMU obs.
    fn sample(quat: [f64; 4]) -> Option<(f64, bool, [f64; 2], f64)> {
        let length = quat.iter().map(|x| x * x).sum::<f64>().sqrt();
        if !length.is_finite() || length <= 1e-9 {
            return None;
        }
        let [w, x, y, z] = quat.map(|v| v / length);
        let gx = 2.0 * (w * y - x * z);
        let gz = -(1.0 - 2.0 * (x * x + y * y));
        let pitch = gx.atan2(-gz);
        let valid = gx.hypot(gz) >= 0.5;
        let (axis, confidence) = RouladeEncoding::axis([w, x, y, z]);
        Some((pitch, valid, axis, confidence))
    }

    pub fn new(quat: [f64; 4]) -> Self {
        let sample = Self::sample(quat);
        Self {
            reference: sample.map_or([0.0, 1.0], |(_, _, axis, _)| axis),
            previous_pitch: sample.map_or(0.0, |(pitch, _, _, _)| pitch),
            previous_valid: sample.is_some_and(|(_, valid, _, _)| valid),
            accumulated: 0.0,
            seen_turn: false,
            heading_sin: 0.0,
            heading_cos: 1.0,
            confidence: sample.map_or(0.0, |(_, _, _, confidence)| confidence),
        }
    }

    /// Count only valid adjacent samples; identical samples contribute zero.
    /// A bad projection breaks continuity. Its first good successor reanchors
    /// without bridging the unknown gap. Large jumps are discarded and reanchored.
    pub fn update(&mut self, quat: [f64; 4]) -> bool {
        let Some((pitch, valid, axis, confidence)) = Self::sample(quat) else {
            self.previous_valid = false;
            self.heading_sin = 0.0;
            self.heading_cos = 1.0;
            self.confidence = 0.0;
            return false;
        };
        let delta = pitch - self.previous_pitch;
        let delta = delta.sin().atan2(delta.cos());
        let accepted = valid && self.previous_valid && delta.abs() <= 1.2;
        if accepted {
            self.accumulated += delta;
        }
        // A rejected large delta still replaces the old angle. Subsequent small
        // deltas may resume; never integrate a delayed jump across invalid data.
        if valid {
            self.previous_pitch = pitch;
        }
        self.previous_valid = valid;
        self.seen_turn |= self.accumulated >= 330.0f64.to_radians();
        self.heading_sin =
            (self.reference[0] * axis[1] - self.reference[1] * axis[0]).clamp(-1.0, 1.0);
        self.heading_cos =
            (self.reference[0] * axis[0] + self.reference[1] * axis[1]).clamp(-1.0, 1.0);
        self.confidence = confidence;
        accepted
    }

    /// `seen_turn` is rotation history, never a claim of foot support or balance.
    pub fn features(&self, elapsed_s: f64) -> [f64; 5] {
        let elapsed_s = if elapsed_s.is_nan() { 0.0 } else { elapsed_s };
        [
            (elapsed_s / 5.0).clamp(0.0, 1.0),
            (self.accumulated / std::f64::consts::TAU).clamp(-0.25, 1.5),
            self.heading_sin * self.confidence,
            (self.heading_cos - 1.0) * self.confidence,
            if self.seen_turn { 1.0 } else { 0.0 },
        ]
    }
}

fn parse_roulade_encoding(
    path: &Path,
    encoding: Option<&str>,
    period: Option<&str>,
) -> Result<RouladeEncoding, PolicyError> {
    let fail = |detail: &str| PolicyError::RouladeMetadata {
        path: path.to_owned(),
        detail: detail.into(),
    };
    match nonempty_metadata(encoding) {
        None | Some("zero_command") => Ok(RouladeEncoding::Zero),
        Some(encoding @ ("elapsed_plane_v1" | "roll_state_v2")) => {
            let period = nonempty_metadata(period).and_then(|s| s.parse::<f64>().ok());
            if period.is_none_or(|p| !p.is_finite() || (p - 5.0).abs() > 1e-6) {
                return Err(fail(&format!("{encoding} requires roulade_period_s=5")));
            }
            if encoding == "roll_state_v2" {
                Ok(RouladeEncoding::RollState { period_s: 5.0 })
            } else {
                Ok(RouladeEncoding::ElapsedPlane { period_s: 5.0 })
            }
        }
        Some(_) => Err(fail("unknown roulade_command_encoding")),
    }
}

pub(crate) fn read_roulade_encoding(
    session: Option<&Session>,
    path: Option<&Path>,
) -> Result<RouladeEncoding, PolicyError> {
    let (Some(session), Some(path)) = (session, path) else {
        return Ok(RouladeEncoding::Zero);
    };
    let meta = session.metadata().map_err(|source| PolicyError::Load {
        path: path.to_owned(),
        source,
    })?;
    parse_roulade_encoding(
        path,
        meta.custom("roulade_command_encoding").as_deref(),
        meta.custom("roulade_period_s").as_deref(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pitch_quaternion(degrees: f64) -> [f64; 4] {
        let half = degrees.to_radians() / 2.0;
        [half.cos(), 0.0, half.sin(), 0.0]
    }

    #[test]
    fn roll_state_metadata_requires_the_matching_five_second_contract() {
        let path = Path::new("rebuild.onnx");
        assert_eq!(
            parse_roulade_encoding(path, Some("roll_state_v2"), Some("5")).unwrap(),
            RouladeEncoding::RollState { period_s: 5.0 }
        );
        for period in [
            None,
            Some(""),
            Some("NaN"),
            Some("inf"),
            Some("3"),
            Some("0"),
        ] {
            assert!(parse_roulade_encoding(path, Some("roll_state_v2"), period).is_err());
        }
    }

    #[test]
    fn geometric_roll_counts_one_turn_and_keeps_its_history_after_reversal() {
        let mut state = RollGeometryState::new(pitch_quaternion(15.0));
        for degrees in (45..=375).step_by(30) {
            assert!(state.update(pitch_quaternion(degrees as f64)));
        }
        let full = state.features(2.0);
        assert!((full[1] - 1.0).abs() < 1e-12);
        assert_eq!(full[4], 1.0);
        assert!(full[2].abs() < 1e-12 && full[3].abs() < 1e-12);
        // The repeated 25Hz IMU sample contributes nothing at the 50Hz control rate.
        state.update(pitch_quaternion(375.0));
        assert!((state.features(2.02)[1] - 1.0).abs() < 1e-12);
        for degrees in (15u16..=345).step_by(30).rev() {
            state.update(pitch_quaternion(degrees as f64));
        }
        assert!(state.features(4.0)[1].abs() < 1e-12);
        assert_eq!(state.features(4.0)[4], 1.0);
    }

    #[test]
    fn geometric_roll_is_relative_to_initial_heading_and_counts_past_one_turn() {
        let yaw = -std::f64::consts::FRAC_PI_4;
        let cy = (yaw / 2.0).cos();
        let sy = (yaw / 2.0).sin();
        let quaternion = |degrees: f64| {
            let half = degrees.to_radians() / 2.0;
            [
                cy * half.cos(),
                -sy * half.sin(),
                cy * half.sin(),
                sy * half.cos(),
            ]
        };
        let mut state = RollGeometryState::new(quaternion(0.0));
        for degrees in (30..=720).step_by(30) {
            state.update(quaternion(degrees as f64));
        }
        let f = state.features(6.0);
        assert_eq!(f[0], 1.0);
        assert_eq!(f[1], 1.5); // Input cap only; geometric count is still two turns.
        assert!(f[2].abs() < 1e-12 && f[3].abs() < 1e-12);
        assert!((state.accumulated - 4.0 * std::f64::consts::PI).abs() < 1e-12);
    }

    #[test]
    fn geometric_roll_does_not_bridge_invalid_projections_or_large_jumps() {
        let mut state = RollGeometryState::new(pitch_quaternion(0.0));
        assert!(!state.update(pitch_quaternion(100.0))); // >1.2rad jump.
        assert_eq!(state.features(0.02)[1], 0.0);
        assert!(state.update(pitch_quaternion(110.0))); // Reanchored, now +10deg.
        let before = state.features(0.04)[1];
        // Body lateral axis is vertical: no trustworthy sagittal projection.
        state.update([
            std::f64::consts::FRAC_1_SQRT_2,
            std::f64::consts::FRAC_1_SQRT_2,
            0.0,
            0.0,
        ]);
        assert!(!state.update(pitch_quaternion(170.0)));
        assert_eq!(state.features(0.08)[1], before);
        assert!(state.update(pitch_quaternion(180.0)));
        assert!((state.features(0.10)[1] - 20.0 / 360.0).abs() < 1e-12);
        state.update([f64::NAN, 0.0, 0.0, 0.0]);
        assert!(state.features(0.12).iter().all(|v| v.is_finite()));
        assert!(!state.update(pitch_quaternion(210.0)));
        assert!((state.features(0.14)[1] - 20.0 / 360.0).abs() < 1e-12);
    }

    #[test]
    fn geometric_roll_yaw_changes_heading_without_creating_forward_progress() {
        let mut state = RollGeometryState::new(pitch_quaternion(0.0));
        let half = -std::f64::consts::FRAC_PI_4 / 2.0;
        state.update([half.cos(), 0.0, 0.0, half.sin()]);
        let f = state.features(1.0);
        assert_eq!(f[1], 0.0);
        assert!((f[2] + std::f64::consts::FRAC_1_SQRT_2).abs() < 1e-12);
        assert!((f[3] - (std::f64::consts::FRAC_1_SQRT_2 - 1.0)).abs() < 1e-12);
        assert_eq!(f[4], 0.0);
        assert_eq!(state.features(f64::NAN)[0], 0.0);
        assert_eq!(state.features(f64::INFINITY)[0], 1.0);
        assert_eq!(state.features(f64::NEG_INFINITY)[0], 0.0);
    }

    #[test]
    fn encoded_roulade_validates_its_explicit_five_second_contract() {
        let path = Path::new("once.onnx");
        assert_eq!(
            parse_roulade_encoding(path, None, None).unwrap(),
            RouladeEncoding::Zero
        );
        assert_eq!(
            parse_roulade_encoding(path, Some(" "), Some("")).unwrap(),
            RouladeEncoding::Zero
        );
        assert_eq!(
            parse_roulade_encoding(path, Some("elapsed_plane_v1"), Some("5")).unwrap(),
            RouladeEncoding::ElapsedPlane { period_s: 5.0 }
        );
        for (encoding, period) in [
            (Some("unknown"), Some("5")),
            (Some("elapsed_plane_v1"), None),
            (Some("elapsed_plane_v1"), Some("NaN")),
            (Some("elapsed_plane_v1"), Some("3")),
        ] {
            assert!(parse_roulade_encoding(path, encoding, period).is_err());
        }
    }

    #[test]
    fn roulade_plane_reference_does_not_flip_at_inverted_pitch() {
        let enc = RouladeEncoding::ElapsedPlane { period_s: 5.0 };
        for degrees in [0.0f64, 90.0, 180.0, 270.0, 360.0] {
            let a = degrees.to_radians() / 2.0;
            let q = [a.cos(), 0.0, a.sin(), 0.0];
            assert_eq!(enc.twist(2.0, q, [0.0, 1.0]), [0.4, 0.0, 0.0]);
        }
        let yaw = -std::f64::consts::FRAC_PI_4;
        let cy = (yaw / 2.0).cos();
        let sy = (yaw / 2.0).sin();
        for pitch in [0.0f64, std::f64::consts::FRAC_PI_2, std::f64::consts::PI] {
            let cp = (pitch / 2.0).cos();
            let sp = (pitch / 2.0).sin();
            let q = [cy * cp, -sy * sp, cy * sp, sy * cp];
            let c = enc.twist(2.5, q, [0.0, 1.0]);
            assert!((c[1] - yaw.sin()).abs() < 1e-12);
            assert!((c[2] - (yaw.cos() - 1.0)).abs() < 1e-12);
        }
    }
}
