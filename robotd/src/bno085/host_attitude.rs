// SPDX-License-Identifier: GPL-3.0-or-later
use std::collections::{BTreeMap, VecDeque};

use duck_control::imu::ImuData;

use super::gyro_clock::{ClockUpdate, GyroClock, MAX_GYRO_HISTORY_US};
use super::reports::VectorReport;
use super::{body_sample, dot, inverse_rotate, propagate};

const GRAVITY_M_S2: f64 = 9.80665;
const MAX_ACCEL_AGE_US: i64 = 100_000;
const MAX_ACCEL_FUTURE_US: i64 = 15_000;
// Covers the 100 ms alignment window at the observed ~125 Hz accelerometer rate.
const ACCEL_HISTORY: usize = 16;
const CORRECTION_ACCEL_AGE_US: i64 = 30_000;
const QUIET_TIME_US: i64 = 500_000;
const QUIET_GYRO_RAD_S: f64 = 0.15;
const QUIET_ATTITUDE_DEG: f64 = 2.0;
const CORRECTION_GYRO_RAD_S: f64 = 0.5;
const CORRECTION_ATTITUDE_DEG: f64 = 20.0;
const CORRECTION_GAIN: f64 = 0.5;
const WORLD_UP: [f64; 3] = [0.0, 0.0, 1.0];

pub(super) enum HostUpdate {
    Ignore,
    Unavailable,
    Ready(ImuData, i64),
}

#[derive(Default)]
pub(super) struct StartupDiagnostics {
    pub(super) rejections: BTreeMap<&'static str, u32>,
    pub(super) longest_quiet_us: i64,
    pub(super) rejected_accel_m_s2: Option<[f64; 3]>,
}

pub(super) struct HostAttitude {
    body_to_sensor: [f64; 4],
    accelerometers: VecDeque<VectorReport>,
    last_aligned_us: Option<i64>,
    gyro: Option<VectorReport>,
    gyro_clock: GyroClock,
    quiet_since: Option<(i64, [f64; 3])>,
    sensor_to_world: Option<[f64; 4]>,
    startup: StartupDiagnostics,
}

impl HostAttitude {
    pub(super) fn new(body_to_sensor: [f64; 4]) -> Self {
        Self {
            body_to_sensor,
            accelerometers: VecDeque::with_capacity(ACCEL_HISTORY),
            last_aligned_us: None,
            gyro: None,
            gyro_clock: GyroClock::default(),
            quiet_since: None,
            sensor_to_world: None,
            startup: StartupDiagnostics::default(),
        }
    }

    pub(super) fn take_startup_diagnostics(&mut self) -> StartupDiagnostics {
        std::mem::take(&mut self.startup)
    }

    fn note_startup_rejection(&mut self, reason: &'static str) {
        if self.sensor_to_world.is_none() {
            *self.startup.rejections.entry(reason).or_default() += 1;
        }
    }

    fn invalidate(&mut self, reason: &'static str) {
        self.quiet_since = None;
        self.last_aligned_us = None;
        if self.sensor_to_world.take().is_some() {
            tracing::warn!(reason, "BNO085 host attitude reset");
        }
    }

    pub(super) fn observe_accel(&mut self, report: VectorReport) {
        if !valid(report) {
            self.note_startup_rejection("invalid_accelerometer_status");
            self.accelerometers.clear();
            self.quiet_since = None;
            return;
        }
        if self.accelerometers.back().is_some_and(|prev| {
            prev.sequence == report.sequence
                && report.received_us - prev.received_us <= MAX_ACCEL_AGE_US
        }) {
            return;
        }
        if self.accelerometers.len() == ACCEL_HISTORY {
            self.accelerometers.pop_front();
        }
        self.accelerometers.push_back(report);
    }

    pub(super) fn observe_gyro(&mut self, report: VectorReport) -> HostUpdate {
        if !valid(report) {
            self.note_startup_rejection("invalid_gyroscope_status");
            self.gyro = None;
            self.gyro_clock.clear();
            self.invalidate("invalid gyroscope");
            return HostUpdate::Unavailable;
        }
        let timing = match self.gyro_clock.observe(report) {
            ClockUpdate::Duplicate => return HostUpdate::Ignore,
            ClockUpdate::Discontinuity(reason) => {
                self.note_startup_rejection(reason);
                self.gyro = Some(report);
                self.invalidate(reason);
                return HostUpdate::Unavailable;
            }
            ClockUpdate::Sample(timing) => timing,
        };
        let previous = self.gyro.replace(report);
        let rate = previous.map_or(report.value, |previous| {
            std::array::from_fn(|i| (previous.value[i] + report.value[i]) * 0.5)
        });
        // Historical samples advance the retained pose but never enter the control cache.
        if !timing.publishable {
            self.note_startup_rejection("historical_gyroscope");
            self.quiet_since = None;
            if let Some(attitude) = self.sensor_to_world {
                if let Some(next) = propagate(attitude, rate, timing.integration_interval_us) {
                    self.sensor_to_world = Some(next);
                } else {
                    self.invalidate("invalid propagated attitude");
                }
            }
            return HostUpdate::Unavailable;
        }
        if self
            .last_aligned_us
            .is_some_and(|last| timing.sample_time_us - last > MAX_GYRO_HISTORY_US)
        {
            self.invalidate("prolonged accelerometer loss");
        }
        let mut recent = self
            .accelerometers
            .iter()
            .rev()
            .copied()
            .filter(|a| (0..=MAX_ACCEL_AGE_US).contains(&(report.received_us - a.received_us)));
        let aligned = recent
            .clone()
            .filter(|a| {
                (-MAX_ACCEL_FUTURE_US..=MAX_ACCEL_AGE_US)
                    .contains(&(timing.sample_time_us - a.time_us))
            })
            .min_by_key(|a| timing.sample_time_us.abs_diff(a.time_us));
        if aligned.is_some() {
            self.last_aligned_us = Some(timing.sample_time_us);
        }
        // A short phase mismatch can use gyro-only propagation if a recent pair was valid.
        let usable = aligned.is_some()
            || recent.next().is_some_and(|a| {
                a.time_us > timing.sample_time_us
                    && self
                        .last_aligned_us
                        .is_some_and(|last| timing.sample_time_us - last <= MAX_ACCEL_AGE_US)
            });
        let low_rate = |rate: [f64; 3]| dot(rate, rate) <= CORRECTION_GYRO_RAD_S.powi(2);

        let measured_up = match aligned {
            None => Err("accelerometer_not_aligned"),
            Some(_) if timing.reconstructed => Err("reconstructed_gyroscope_time"),
            Some(a) if timing.sample_time_us - a.time_us > CORRECTION_ACCEL_AGE_US => {
                Err("accelerometer_too_old_for_correction")
            }
            Some(a) => {
                let magnitude = dot(a.value, a.value).sqrt();
                if (0.8 * GRAVITY_M_S2..=1.2 * GRAVITY_M_S2).contains(&magnitude) {
                    Ok(a.value.map(|v| v / magnitude))
                } else {
                    if self.sensor_to_world.is_none() {
                        self.startup.rejected_accel_m_s2 = Some(a.value);
                    }
                    Err("acceleration_outside_gravity_range")
                }
            }
        };

        let attitude = if let Some(estimate) = self.sensor_to_world {
            let predicted_up = inverse_rotate(estimate, WORLD_UP);
            let rate = if let Ok(up) = measured_up
                && low_rate(report.value)
                && previous.is_none_or(|sample| low_rate(sample.value))
                && dot(up, predicted_up) >= CORRECTION_ATTITUDE_DEG.to_radians().cos()
            {
                // The innovation gate and gain cap the correction at about 0.17 rad/s.
                let error = cross(up, predicted_up);
                std::array::from_fn(|i| rate[i] + CORRECTION_GAIN * error[i])
            } else {
                rate
            };
            propagate(estimate, rate, timing.integration_interval_us)
        } else {
            self.initialize(timing.sample_time_us, report.value, measured_up)
        };
        let Some(attitude) = attitude else {
            if self.sensor_to_world.is_some() {
                self.invalidate("invalid propagated attitude");
            }
            return HostUpdate::Unavailable;
        };
        self.sensor_to_world = Some(attitude);
        if usable {
            // Keep the older time so reconstruction never makes a sample fresher.
            HostUpdate::Ready(
                body_sample(attitude, report.value, self.body_to_sensor),
                timing.sample_time_us.min(report.time_us),
            )
        } else {
            HostUpdate::Unavailable
        }
    }

    fn initialize(
        &mut self,
        sample_time_us: i64,
        rate: [f64; 3],
        measured_up: Result<[f64; 3], &'static str>,
    ) -> Option<[f64; 4]> {
        let candidate = measured_up.and_then(|up| {
            (dot(rate, rate) <= QUIET_GYRO_RAD_S.powi(2))
                .then_some(up)
                .ok_or("gyroscope_not_quiet")
        });
        let up = match candidate {
            Ok(up) => up,
            Err(reason) => {
                self.note_startup_rejection(reason);
                self.quiet_since = None;
                return None;
            }
        };
        let quiet = self.quiet_since.get_or_insert((sample_time_us, up));
        let direction_changed = dot(quiet.1, up) < QUIET_ATTITUDE_DEG.to_radians().cos();
        if direction_changed {
            *quiet = (sample_time_us, up);
        }
        let quiet_us = sample_time_us - quiet.0;
        self.startup.longest_quiet_us = self.startup.longest_quiet_us.max(quiet_us);
        if direction_changed {
            self.note_startup_rejection("gravity_direction_changed");
        }
        if quiet_us < QUIET_TIME_US {
            return None;
        }
        self.quiet_since = None;
        Some(align_up(up))
    }
}

fn valid(report: VectorReport) -> bool {
    (1..=3).contains(&report.status) && report.value.into_iter().all(f64::is_finite)
}

fn cross([ax, ay, az]: [f64; 3], [bx, by, bz]: [f64; 3]) -> [f64; 3] {
    [ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx]
}

fn align_up([x, y, z]: [f64; 3]) -> [f64; 4] {
    let horizontal = x.hypot(y);
    if horizontal == 0.0 {
        return if z > 0.0 {
            [1.0, 0.0, 0.0, 0.0]
        } else {
            [0.0, 1.0, 0.0, 0.0]
        };
    }
    let (sine, cosine) = (0.5 * horizontal.atan2(z)).sin_cos();
    [
        cosine,
        sine * (y / horizontal),
        sine * (-x / horizontal),
        0.0,
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    const IDENTITY: [f64; 4] = [1.0, 0.0, 0.0, 0.0];
    const UP: [f64; 3] = [0.0, 0.0, GRAVITY_M_S2];

    fn report(index: u64, value: [f64; 3]) -> VectorReport {
        VectorReport {
            time_us: index as i64 * 10_000,
            received_us: index as i64 * 10_000,
            sequence: index as u8,
            status: 3,
            value,
            packet_sequence: index,
            offset: 5,
        }
    }

    fn start_gyro(estimator: &mut HostAttitude, first: u64, accel: [f64; 3]) -> ImuData {
        for index in first..first + 50 {
            estimator.observe_accel(report(index, accel));
            assert!(matches!(
                estimator.observe_gyro(report(index, [0.0; 3])),
                HostUpdate::Unavailable
            ));
        }
        estimator.observe_accel(report(first + 50, accel));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(first + 50, [0.0; 3]))
        else {
            panic!("quiet accelerometer and gyro did not initialize");
        };
        data
    }

    fn check_vector(actual: [f64; 3], expected: [f64; 3]) {
        assert!(
            actual
                .into_iter()
                .zip(expected)
                .all(|(a, b)| (a - b).abs() < 1e-9),
            "{actual:?} != {expected:?}"
        );
    }

    #[test]
    fn diagnostics_explain_unavailable_startup_and_reset_between_logs() {
        let mut estimator = HostAttitude::new(IDENTITY);
        let zero = [0.0; 3];
        estimator.observe_accel(VectorReport {
            status: 0,
            ..report(0, UP)
        });
        assert!(matches!(
            estimator.observe_gyro(report(0, zero)),
            HostUpdate::Unavailable
        ));
        let out_of_range = [0.0, 0.0, 1.3 * GRAVITY_M_S2];
        estimator.observe_accel(report(1, out_of_range));
        estimator.observe_gyro(report(1, zero));
        estimator.observe_accel(report(2, UP));
        estimator.observe_gyro(report(2, [1.0, 0.0, 0.0]));
        for index in 3..=5 {
            estimator.observe_accel(report(index, UP));
            estimator.observe_gyro(report(index, zero));
        }

        let startup = estimator.take_startup_diagnostics();
        assert_eq!(
            startup.rejections,
            BTreeMap::from([
                ("acceleration_outside_gravity_range", 1),
                ("accelerometer_not_aligned", 1),
                ("gyroscope_not_quiet", 1),
                ("invalid_accelerometer_status", 1),
            ])
        );
        assert_eq!(startup.longest_quiet_us, 20_000);
        assert_eq!(startup.rejected_accel_m_s2, Some(out_of_range));
        let startup = estimator.take_startup_diagnostics();
        assert!(startup.rejections.is_empty());
        assert_eq!(startup.longest_quiet_us, 0);
        assert_eq!(startup.rejected_accel_m_s2, None);
    }

    #[test]
    fn initializes_without_chip_attitude_on_all_six_faces() {
        for axis in 0..3 {
            for sign in [-1.0, 1.0] {
                let mut up = [0.0; 3];
                up[axis] = sign;
                let mut estimator = HostAttitude::new(IDENTITY);
                let data = start_gyro(&mut estimator, 0, up.map(|v| v * GRAVITY_M_S2));
                check_vector(data.gravity, up.map(|v| -v));
                assert!((dot(data.quat, data.quat) - 1.0).abs() < 1e-9);
            }
        }
    }

    #[test]
    fn host_pose_drives_existing_gravity_and_roll_observations_without_chip_quaternions() {
        use duck_control::roulade::RollGeometryState;
        use duck_control::{Command, Observation};
        use std::f64::consts::TAU;

        let mut estimator = HostAttitude::new(IDENTITY);
        let data = start_gyro(&mut estimator, 0, UP);
        let mut roll = RollGeometryState::new(data.quat);
        for i in 51..=151 {
            let rate = if i == 151 { 0.0 } else { TAU };
            estimator.observe_accel(report(i, [0.0, 0.0, 2.0 * GRAVITY_M_S2]));
            let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(i, [0.0, rate, 0.0]))
            else {
                panic!("lost attitude during a continuous rotation");
            };
            assert!(roll.update(data.quat));
            if i == 101 {
                let observation = Observation::build(
                    &data,
                    &[0.0; 15],
                    &[0.0; 15],
                    &[0.0; 15],
                    &[0.0; 14],
                    &Command::default(),
                );
                assert_eq!(observation.as_slice().len(), 61);
                assert!(
                    observation.as_slice()[5] > 0.99,
                    "half turn must flip observed gravity"
                );
            }
        }
        let features = roll.features(1.01);
        assert!((features[1] - 1.0).abs() < 1e-9);
        assert_eq!(features[4], 1.0);
    }

    #[test]
    fn applies_mounting_to_gravity_and_gyro_once() {
        let a = std::f64::consts::FRAC_1_SQRT_2;
        let mut estimator = HostAttitude::new([a, 0.0, 0.0, a]);
        let accel = [GRAVITY_M_S2, 0.0, 0.0];
        let data = start_gyro(&mut estimator, 0, accel);
        check_vector(data.gravity, [0.0, 1.0, 0.0]);
        estimator.observe_accel(report(51, accel));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(51, [0.0, 2.0, 0.0])) else {
            panic!("expected fresh gyro propagation");
        };
        check_vector(data.gyro, [2.0, 0.0, 0.0]);
    }

    #[test]
    fn integrates_through_shock_and_applies_only_small_quiet_corrections() {
        let mut estimator = HostAttitude::new(IDENTITY);
        start_gyro(&mut estimator, 0, UP);
        let gyro = report(51, [2.0, 0.0, 0.0]);
        estimator.observe_accel(report(51, [2.0 * GRAVITY_M_S2, 0.0, 0.0]));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(gyro) else {
            panic!("expected gyro-only sample during acceleration shock");
        };
        check_vector(data.gravity, [0.0, -0.01_f64.sin(), -0.01_f64.cos()]);

        let mut estimator = HostAttitude::new(IDENTITY);
        start_gyro(&mut estimator, 0, UP);
        estimator.observe_accel(report(51, [GRAVITY_M_S2, 0.0, 0.0]));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(51, [0.0; 3])) else {
            panic!("expected gyro-only sample during inconsistent acceleration");
        };
        check_vector(data.gravity, [0.0, 0.0, -1.0]);

        let tilt = 0.1_f64;
        estimator.observe_accel(report(
            52,
            [0.0, GRAVITY_M_S2 * tilt.sin(), GRAVITY_M_S2 * tilt.cos()],
        ));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(52, [0.0; 3])) else {
            panic!("expected quiet correction");
        };
        assert!(data.gravity[1] < 0.0 && data.gravity[1] > -0.002);
        check_vector(data.gyro, [0.0; 3]);
    }

    #[test]
    fn captured_standup_batch_preserves_host_attitude() {
        use super::super::reports::{Report, decode};

        // Raw SH-2 payloads from the stand-up with the 1.66 s attitude loss.
        let burst: &[(u64, i64, &[u8])] = &[
            (
                2376,
                11_157_162,
                &[
                    0xfb, 0x28, 0x00, 0x00, 0x00, 0x02, 0x51, 0x03, 0x00, 0x56, 0x00, 0x04, 0x01,
                    0x70, 0x00, 0x01, 0x7d, 0x02, 0x1d, 0xe0, 0xfd, 0x02, 0x04, 0x3d, 0xf4,
                ],
            ),
            (
                2377,
                11_202_839,
                &[
                    0xfb, 0x07, 0x00, 0x00, 0x00, 0x02, 0x52, 0x03, 0x00, 0x4b, 0x00, 0xaf, 0x00,
                    0x18, 0x00,
                ],
            ),
            (
                2378,
                11_215_886,
                &[
                    0xfb, 0xb7, 0x01, 0x00, 0x00, 0x01, 0x7e, 0x02, 0x00, 0x7f, 0xfd, 0x20, 0x04,
                    0xf6, 0xf4, 0x01, 0x7f, 0x02, 0x50, 0x8f, 0xfd, 0xa9, 0x03, 0x67, 0xf5, 0x02,
                    0x53, 0x03, 0x5b, 0x48, 0x00, 0x89, 0x00, 0xe6, 0xff, 0x01, 0x80, 0x02, 0x9f,
                    0xd3, 0xfd, 0xc9, 0x03, 0x58, 0xf5, 0x08, 0x14, 0x03, 0xc0, 0x7f, 0x38, 0xcf,
                    0x1b, 0x55, 0xfe, 0x51, 0x0b, 0x02, 0x54, 0x03, 0xc0, 0x2a, 0x00, 0x49, 0x00,
                    0xc5, 0xff, 0x01, 0x81, 0x02, 0xed, 0xa4, 0xfd, 0x99, 0x03, 0x1f, 0xf6, 0x02,
                    0x55, 0x07, 0x24, 0x6b, 0x00, 0x2c, 0x00, 0xb1, 0xff, 0x01, 0x82, 0x06, 0x3c,
                    0x2b, 0xfd, 0x30, 0x03, 0xc0, 0xf6, 0x02, 0x56, 0x07, 0x87, 0xb2, 0x00, 0x22,
                    0x00, 0xab, 0xff, 0x01, 0x83, 0x06, 0x8d, 0xea, 0xfc, 0x7e, 0x03, 0x4f, 0xf6,
                ],
            ),
            (
                2379,
                11_221_536,
                &[
                    0xfb, 0x5f, 0x00, 0x00, 0x00, 0x01, 0x84, 0x02, 0x00, 0x94, 0xfc, 0x43, 0x03,
                    0x58, 0xf6, 0x02, 0x57, 0x03, 0x10, 0xe3, 0x00, 0x35, 0x00, 0xa7, 0xff, 0x01,
                    0x85, 0x02, 0x4e, 0x69, 0xfc, 0x1c, 0x03, 0x96, 0xf6,
                ],
            ),
        ];
        let mut estimator = HostAttitude::new(IDENTITY);
        for index in 30..=80 {
            let mut accel = report(index, UP);
            accel.time_us += 10_342_691;
            accel.received_us = accel.time_us;
            estimator.observe_accel(accel);
            estimator.observe_gyro(VectorReport {
                value: [0.0; 3],
                ..accel
            });
        }

        let mut steps = Vec::new();
        for &(sequence, received_us, payload) in burst {
            decode(sequence, received_us, payload, |report| match report {
                Report::Accelerometer(accel) => estimator.observe_accel(accel),
                Report::Gyroscope(gyro) => {
                    let HostUpdate::Ready(data, sample_time_us) = estimator.observe_gyro(gyro)
                    else {
                        panic!("lost host attitude at gyro sequence {}", gyro.sequence);
                    };
                    assert_eq!(data.gyro, gyro.value);
                    steps.push((received_us, sample_time_us));
                }
            });
        }
        assert_eq!(steps.len(), 7);
        assert!((38_000..41_000).contains(&(steps[1].0 - steps[1].1)));
        assert!(steps.windows(2).all(|pair| pair[0].1 < pair[1].1));
        assert_eq!(steps[3].1 - steps[2].1, 10_100);
        assert_eq!(steps[6].1, 11_213_636);
    }

    #[test]
    fn handles_gyro_wrap_one_missed_sample_and_stream_loss() {
        let mut estimator = HostAttitude::new(IDENTITY);
        start_gyro(&mut estimator, 205, UP);
        for index in [256, 258] {
            estimator.observe_accel(report(index, UP));
            assert!(matches!(
                estimator.observe_gyro(report(index, [0.0; 3])),
                HostUpdate::Ready(..)
            ));
        }
        assert!(matches!(
            estimator.observe_gyro(report(258, [0.0; 3])),
            HostUpdate::Ignore
        ));
        estimator.observe_accel(report(261, UP));
        assert!(matches!(
            estimator.observe_gyro(report(261, [0.0; 3])),
            HostUpdate::Unavailable
        ));
        start_gyro(&mut estimator, 262, UP);
        for index in 313..=322 {
            assert!(matches!(
                estimator.observe_gyro(report(index, [0.0; 3])),
                HostUpdate::Ready(..)
            ));
        }
        assert!(matches!(
            estimator.observe_gyro(report(323, [0.0; 3])),
            HostUpdate::Unavailable
        ));
    }

    #[test]
    fn requires_quiet_start_and_preserves_pose_across_a_bad_accelerometer_sample() {
        let mut estimator = HostAttitude::new(IDENTITY);
        for index in 0..60 {
            estimator.observe_accel(report(index, UP));
            assert!(matches!(
                estimator.observe_gyro(report(index, [0.3, 0.0, 0.0])),
                HostUpdate::Unavailable
            ));
        }
        start_gyro(&mut estimator, 60, UP);
        let mut bad = report(111, UP);
        bad.status = 0;
        estimator.observe_accel(bad);
        assert!(matches!(
            estimator.observe_gyro(report(111, [0.0; 3])),
            HostUpdate::Unavailable
        ));
        estimator.observe_accel(report(112, UP));
        let HostUpdate::Ready(_, _) = estimator.observe_gyro(report(112, [0.0; 3])) else {
            panic!("valid gyro history should survive a transient accelerometer failure");
        };
    }

    #[test]
    fn delayed_gyro_batch_advances_pose_without_publishing_old_samples() {
        let mut estimator = HostAttitude::new(IDENTITY);
        start_gyro(&mut estimator, 0, UP);
        let rate = [2.0, 0.0, 0.0];
        estimator.observe_accel(report(51, UP));
        assert!(matches!(
            estimator.observe_gyro(report(51, rate)),
            HostUpdate::Ready(..)
        ));

        // A 145 ms transport delay. All measured angular rates are present in order.
        for index in 52..=65 {
            let mut old = report(index, rate);
            old.received_us = 655_000;
            old.packet_sequence = 60;
            old.offset = 5 + (index as usize - 52) * 10;
            assert!(matches!(
                estimator.observe_gyro(old),
                HostUpdate::Unavailable
            ));
        }
        estimator.observe_accel(report(66, UP));
        let HostUpdate::Ready(data, _) = estimator.observe_gyro(report(66, rate)) else {
            panic!("complete measured gyro history should resume without quiet initialization");
        };
        check_vector(data.gravity, [0.0, -0.31_f64.sin(), -0.31_f64.cos()]);
    }

    #[test]
    fn pairs_reconstructed_gyro_with_accelerometer_history_from_standup() {
        // Packets 1051–1054 of the 14:24:52 reset, with the preceding clock locked.
        fn captured(seq: u8, recv: i64, time: i64, packet: u64, value: [f64; 3]) -> VectorReport {
            let mut r = report(u64::from(seq), value);
            r.time_us = time;
            r.received_us = recv;
            r.packet_sequence = packet;
            r
        }
        let mut estimator = HostAttitude::new(IDENTITY);
        for seq in 166..=216 {
            let t = 4_805_209 - i64::from(216 - seq) * 10_000;
            estimator.observe_accel(captured(seq, t, t, u64::from(seq), UP));
            estimator.observe_gyro(captured(seq, t, t, u64::from(seq), [0.0; 3]));
        }
        estimator.observe_accel(captured(104, 4_811_000, 4_809_200, 1051, UP));
        let rate = [2.0, 0.0, 0.0];
        assert!(matches!(
            estimator.observe_gyro(captured(217, 4_851_041, 4_849_041, 1052, rate)),
            HostUpdate::Ready(..)
        ));
        estimator.observe_accel(captured(105, 4_854_879, 4_853_279, 1053, UP));
        let HostUpdate::Ready(data, _) =
            estimator.observe_gyro(captured(218, 4_867_241, 4_832_641, 1054, rate))
        else {
            panic!("misaligned latest acceleration reset the host attitude");
        };
        check_vector(data.gravity, [0.0, -0.03_f64.sin(), -0.03_f64.cos()]);
    }
}
