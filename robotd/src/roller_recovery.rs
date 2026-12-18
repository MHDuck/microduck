//! One-shot request to the v2.2 roller policy. No servo targets, command edits
//! or inferred ground speed. The feet are passive, so the only trigger is
//! sustained measured hip spread while the operator is asking to move forward.

const QUIET: [f64; 2] = [0.0, 0.0];
const MAX_GAP_US: u64 = 32_000;
const LIFT_US: u64 = 360_000;
const COOLDOWN_US: u64 = 2_000_000;
const MIN_SPEED: f64 = 0.075;

#[derive(Default)]
pub struct RollerRecovery {
    last_us: Option<u64>,
    wide_since: Option<u64>,
    wide_frames: u32,
    min_spread: f64,
    max_spread: f64,
    stable_frames: u32,
    clear_since: Option<u64>,
    started_us: Option<u64>,
    last_side: f64,
    attempts: u8,
    ready_us: u64,
}

impl RollerRecovery {
    fn clear_dwell(&mut self) {
        self.wide_since = None;
        self.wide_frames = 0;
        self.stable_frames = 0;
    }

    fn cancel(&mut self, now_us: u64) {
        self.clear_dwell();
        if self.started_us.take().is_some() {
            self.ready_us = now_us.saturating_add(COOLDOWN_US);
        }
    }

    /// Drop the active request without resetting the cooldown or retry budget.
    pub fn invalidate(&mut self, now_us: u64) {
        self.clear_since = None;
        self.cancel(now_us);
    }

    /// Run once per tick with the monotonic timestamp, even on missing reads.
    /// `valid` includes fresh servos, fresh IMU, roller mode and drive permission.
    /// Angles are absolute encoder radians. Output is [phase, side], where +1
    /// lifts the left leg and -1 the right. ONNX supplies the lift envelope.
    #[allow(clippy::too_many_arguments)]
    pub fn update(
        &mut self,
        now_us: u64,
        valid: bool,
        requested_vx: f64,
        effective_vx: f64,
        left_roll: f64,
        right_roll: f64,
        gravity: [f64; 3],
        gyro: [f64; 3],
    ) -> [f64; 2] {
        let gap = self
            .last_us
            .replace(now_us)
            .is_some_and(|last| now_us <= last || now_us.saturating_sub(last) > MAX_GAP_US);
        let [x, y, z] = gravity;
        let g2 = x * x + y * y + z * z;
        let rate2: f64 = gyro.into_iter().map(|v| v * v).sum();
        if !valid
            || gap
            || !requested_vx.is_finite()
            || !effective_vx.is_finite()
            || !left_roll.is_finite()
            || !right_roll.is_finite()
            || !(0.90..=1.10).contains(&g2)
            || !rate2.is_finite()
        {
            self.invalidate(now_us);
            return QUIET;
        }

        // A dropout or a single oscillation around the trigger cannot reset
        // the two-attempt budget. Ignore leg position during the intentional lift.
        let stopped = requested_vx.abs() < 0.02 && effective_vx.abs() < 0.02;
        let closed = left_roll < 0.16 && right_roll > -0.16;
        if self.started_us.is_none() && (stopped || closed) {
            if now_us - *self.clear_since.get_or_insert(now_us) >= 240_000 {
                self.attempts = 0;
            }
        } else {
            self.clear_since = None;
        }

        // Lifting a wheel while reversing destabilized the robot in simulation.
        if requested_vx < MIN_SPEED
            || effective_vx < MIN_SPEED
            || z > -0.945
            || x > 0.145
            || y.abs() > 0.30
            || rate2 > 9.0
        {
            self.cancel(now_us);
            return QUIET;
        }
        if let Some(start) = self.started_us {
            // Once unloading starts, the measured spread is expected to shrink.
            let elapsed = now_us - start;
            if elapsed >= LIFT_US {
                self.cancel(now_us);
                return [1.0, self.last_side];
            }
            return [elapsed as f64 / LIFT_US as f64, self.last_side];
        }

        let spread = (left_roll - right_roll) * 0.5;
        if self.attempts >= 2 || spread <= 0.25 {
            self.clear_dwell();
            return QUIET;
        }
        // A turn can keep both legs wide while they still stroke normally.
        // Require a narrow range of measured spread throughout the dwell.
        if self.wide_since.is_none()
            || self.max_spread.max(spread) - self.min_spread.min(spread) > 0.07
        {
            self.clear_dwell();
            self.min_spread = spread;
            self.max_spread = spread;
        } else {
            self.min_spread = self.min_spread.min(spread);
            self.max_spread = self.max_spread.max(spread);
        }
        let since = *self.wide_since.get_or_insert(now_us);
        self.wide_frames = self.wide_frames.saturating_add(1);
        // Stricter at takeoff than in motion, which involves a lateral weight shift.
        self.stable_frames = if z <= -0.98 && x <= 0.10 && y.abs() <= 0.16 && rate2 <= 2.25 {
            self.stable_frames.saturating_add(1)
        } else {
            0
        };
        // At 50 Hz the 60th fresh sample is 59 intervals after the first.
        if self.wide_frames < 60
            || now_us - since < 1_180_000
            || self.stable_frames < 5
            || now_us < self.ready_us
        {
            return QUIET;
        }
        self.last_side = if self.attempts == 1 {
            -self.last_side
        } else if y.abs() > 0.025 {
            -y.signum()
        } else if left_roll >= -right_roll {
            1.0
        } else {
            -1.0
        };
        self.attempts += 1;
        self.started_us = Some(now_us);
        self.clear_dwell();
        [0.0, self.last_side]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const UP: [f64; 3] = [0.0, 0.0, -1.0];
    const STILL: [f64; 3] = [0.0; 3];

    fn tick(state: &mut RollerRecovery, t: u64, vx: f64, roll: f64) -> [f64; 2] {
        state.update(t * 20_000, true, vx, vx, roll, -roll, UP, STILL)
    }

    fn begin() -> RollerRecovery {
        let mut state = RollerRecovery::default();
        for t in 0..59 {
            assert_eq!(tick(&mut state, t, 0.1, 0.3), QUIET);
        }
        assert_eq!(tick(&mut state, 59, 0.1, 0.3), [0.0, 1.0]);
        state
    }

    #[test]
    fn ignore_normal_skating_and_short_wide_strokes() {
        let mut state = RollerRecovery::default();
        for t in 0..600 {
            let roll = if t % 60 == 59 { 0.25 } else { 0.32 };
            assert_eq!(tick(&mut state, t, 0.1, roll), QUIET);
        }
        for t in 600..780 {
            assert_eq!(tick(&mut state, t, 0.074, 0.3), QUIET);
        }
    }

    #[test]
    fn wide_but_moving_legs_only_arm_after_motion_stops() {
        let mut state = RollerRecovery::default();
        for t in 0..300 {
            let roll = if t % 40 < 20 { 0.27 } else { 0.37 };
            assert_eq!(tick(&mut state, t, 0.2, roll), QUIET);
        }
        for t in 300..359 {
            assert_eq!(tick(&mut state, t, 0.2, 0.38), QUIET);
        }
        assert_eq!(tick(&mut state, 359, 0.2, 0.38), [0.0, 1.0]);
    }

    #[test]
    fn requires_elapsed_time_and_fresh_samples() {
        let mut state = RollerRecovery::default();
        for t in 0..118 {
            assert_eq!(
                state.update(t * 10_000, true, 0.2, 0.2, 0.3, -0.3, UP, STILL),
                QUIET
            );
        }
        assert_eq!(
            state.update(1_180_000, true, 0.2, 0.2, 0.3, -0.3, UP, STILL),
            [0.0, 1.0]
        );
        let mut state = RollerRecovery::default();
        for t in 0..59 {
            assert_eq!(
                state.update(t * 25_000, true, 0.2, 0.2, 0.3, -0.3, UP, STILL),
                QUIET
            );
        }
        assert_eq!(
            state.update(59 * 25_000, true, 0.2, 0.2, 0.3, -0.3, UP, STILL),
            [0.0, 1.0]
        );
    }

    #[test]
    fn never_lift_in_reverse_or_during_a_direction_change() {
        for (requested, effective) in [(-0.1, -0.1), (-0.1, 0.1), (0.1, -0.1)] {
            let mut state = RollerRecovery::default();
            for t in 0..300 {
                assert_eq!(
                    state.update(t * 20_000, true, requested, effective, 0.3, -0.3, UP, STILL),
                    QUIET
                );
            }
            for t in 300..359 {
                assert_eq!(tick(&mut state, t, MIN_SPEED, 0.3), QUIET);
            }
            assert_eq!(tick(&mut state, 359, MIN_SPEED, 0.3), [0.0, 1.0]);
        }
    }

    #[test]
    fn choose_unloaded_side() {
        for (gy, left, right, side) in [
            (0.05, 0.32, -0.29, -1.0),
            (-0.05, 0.29, -0.32, 1.0),
            (0.0, 0.26, -0.31, -1.0),
        ] {
            let mut state = RollerRecovery::default();
            for t in 0..60 {
                let result = state.update(
                    t * 20_000,
                    true,
                    0.1,
                    0.1,
                    left,
                    right,
                    [0.0, gy, -0.999],
                    STILL,
                );
                assert_eq!(result, if t == 59 { [0.0, side] } else { QUIET });
            }
        }
    }

    #[test]
    fn one_lift_lasts_360_ms_even_if_the_feet_close() {
        let mut state = begin();
        for i in 1..=18 {
            let result = state.update(
                (59 + i) * 20_000,
                true,
                0.1,
                0.1,
                0.05,
                -0.05,
                [0.0, 0.22, -0.975],
                STILL,
            );
            assert_eq!(result, [i as f64 / 18.0, 1.0]);
        }
        assert_eq!(tick(&mut state, 78, 0.1, 0.3), QUIET);
    }

    #[test]
    fn abort_on_dropout_stop_reversal_or_loss_of_balance() {
        for (us, valid, requested, effective, g, w) in [
            (1_220_000, true, 0.1, 0.1, UP, STILL),
            (1_180_000, true, 0.1, 0.1, UP, STILL),
            (1_200_000, false, 0.1, 0.1, UP, STILL),
            (1_200_000, true, 0.0, 0.1, UP, STILL),
            (1_200_000, true, 0.1, 0.05, UP, STILL),
            (1_200_000, true, -0.1, 0.1, UP, STILL),
            (1_200_000, true, -0.1, -0.1, UP, STILL),
            (1_200_000, true, 0.1, 0.1, [0.16, 0.0, -0.987], STILL),
            (1_200_000, true, 0.1, 0.1, [0.0, 0.36, -0.93], STILL),
            (1_200_000, true, 0.1, 0.1, UP, [0.0, 3.1, 0.0]),
            (1_200_000, true, 0.1, 0.1, UP, [0.0, f64::NAN, 0.0]),
        ] {
            let mut state = begin();
            assert_eq!(
                state.update(us, valid, requested, effective, 0.3, -0.3, g, w),
                QUIET
            );
            for i in 1..100 {
                assert_eq!(
                    state.update(us + i * 20_000, true, 0.1, 0.1, 0.3, -0.3, UP, STILL),
                    QUIET
                );
            }
        }
    }

    #[test]
    fn no_takeoff_while_leaning_or_turning_fast() {
        for (g, w) in [([0.125, 0.0, -0.992], STILL), (UP, [0.0, 0.0, 1.8])] {
            let mut state = RollerRecovery::default();
            for t in 0..100 {
                assert_eq!(
                    state.update(t * 20_000, true, 0.1, 0.1, 0.3, -0.3, g, w),
                    QUIET
                );
            }
            for t in 100..104 {
                assert_eq!(tick(&mut state, t, 0.1, 0.3), QUIET);
            }
            assert_eq!(tick(&mut state, 104, 0.1, 0.3), [0.0, 1.0]);
        }
    }

    #[test]
    fn cooldown_alternate_and_lock_until_real_release_or_retraction() {
        for (speed, roll) in [(0.0, 0.3), (0.1, 0.08)] {
            let mut state = begin();
            for t in 60..=77 {
                tick(&mut state, t, 0.1, 0.3);
            }
            for t in 78..177 {
                assert_eq!(tick(&mut state, t, 0.1, 0.3), QUIET);
            }
            assert_eq!(tick(&mut state, 177, 0.1, 0.3), [0.0, -1.0]);
            for t in 178..=195 {
                tick(&mut state, t, 0.1, 0.3);
            }
            for t in 196..500 {
                if t == 300 {
                    state.invalidate(t * 20_000);
                }
                let signal = if t == 350 {
                    tick(&mut state, t, speed, roll)
                } else {
                    tick(&mut state, t, 0.1, 0.3)
                };
                assert_eq!(signal, QUIET);
            }
            for t in 500..513 {
                assert_eq!(tick(&mut state, t, speed, roll), QUIET);
            }
            for t in 513..572 {
                assert_eq!(tick(&mut state, t, 0.1, 0.3), QUIET);
            }
            assert_eq!(tick(&mut state, 572, 0.1, 0.3), [0.0, 1.0]);
        }
    }
}
