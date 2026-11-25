// SPDX-License-Identifier: GPL-3.0-or-later
use super::reports::VectorReport;

const NOMINAL_PERIOD_US: i64 = super::REPORT_INTERVAL_US as i64;
const MIN_OBSERVED_PERIOD_US: i64 = 8_000;
const MAX_OBSERVED_PERIOD_US: i64 = 12_000;
const TRUSTED_INTERVALS: u8 = 3;
const MAX_TRACKING_ERROR_US: i64 = 4_000;
const MAX_RECONSTRUCTION_ERROR_US: i64 = 50_000;
const MAX_CONSECUTIVE_RECONSTRUCTIONS: u8 = 8;
const MAX_INTEGRATION_INTERVAL_US: i64 = 30_000;
const MAX_AGE_US: i64 = super::MAX_AGE.as_micros() as i64;
// Bound private integration of a backlog to 25 nominal samples, far short of a sequence wrap.
pub(super) const MAX_GYRO_HISTORY_US: i64 = 250_000;
const MAX_LEAD_US: i64 = 15_000;

pub(super) enum ClockUpdate {
    Duplicate,
    Discontinuity(&'static str),
    Sample(GyroStep),
}

pub(super) struct GyroStep {
    pub(super) integration_interval_us: i64,
    pub(super) sample_time_us: i64,
    pub(super) reconstructed: bool,
    pub(super) publishable: bool,
}

pub(super) struct GyroClock {
    previous: Option<(VectorReport, i64)>,
    estimated_period_us: i64,
    trusted_intervals: u8,
    reconstruction_run: u8,
    // Last trusted sample time and the packet that began the delayed batch.
    catchup: Option<(i64, u64)>,
}

impl Default for GyroClock {
    fn default() -> Self {
        Self {
            previous: None,
            estimated_period_us: NOMINAL_PERIOD_US,
            trusted_intervals: 0,
            reconstruction_run: 0,
            catchup: None,
        }
    }
}

impl GyroClock {
    pub(super) fn clear(&mut self) {
        self.previous = None;
        self.estimated_period_us = NOMINAL_PERIOD_US;
        self.trusted_intervals = 0;
        self.reconstruction_run = 0;
        self.catchup = None;
    }

    fn discontinuity(&mut self, reason: &'static str, seed: Option<VectorReport>) -> ClockUpdate {
        self.clear();
        self.previous = seed
            .filter(|report| fresh_at(report.time_us, report.received_us))
            .map(|report| (report, report.time_us));
        ClockUpdate::Discontinuity(reason)
    }

    pub(super) fn observe(&mut self, report: VectorReport) -> ClockUpdate {
        if self
            .previous
            .is_some_and(|(previous, _)| previous.sequence == report.sequence)
        {
            return ClockUpdate::Duplicate;
        }
        let raw_age = report.received_us.saturating_sub(report.time_us);
        if report.received_us < 0 || !(-MAX_LEAD_US..MAX_GYRO_HISTORY_US).contains(&raw_age) {
            return self.discontinuity("invalid_gyro_report_age", None);
        }
        let raw_fresh = raw_age < MAX_AGE_US;
        if !raw_fresh && self.trusted_intervals < TRUSTED_INTERVALS {
            return self.discontinuity("invalid_gyro_report_age", None);
        }
        let Some((previous, previous_time)) = self.previous else {
            self.previous = Some((report, report.time_us));
            return ClockUpdate::Sample(GyroStep {
                integration_interval_us: 0,
                sample_time_us: report.time_us,
                reconstructed: false,
                publishable: true,
            });
        };
        let transport_interval = report.received_us - previous.received_us;
        if !(0..MAX_GYRO_HISTORY_US).contains(&transport_interval) {
            return self.discontinuity(
                "gyro_transport_gap",
                (transport_interval >= 0).then_some(report),
            );
        }
        let sequence_step = report.sequence.wrapping_sub(previous.sequence);
        let report_interval = report.time_us - previous.time_us;
        if !(1..=2).contains(&sequence_step) {
            return self.discontinuity("gyro_sequence_gap", Some(report));
        }
        let nominal_interval = self.estimated_period_us * i64::from(sequence_step);
        let Some(expected_time) = previous_time.checked_add(nominal_interval) else {
            return self.discontinuity("invalid_gyro_integration_time", Some(report));
        };
        let same_packet = report.packet_sequence == previous.packet_sequence;
        let phase_error = report.time_us.abs_diff(expected_time);
        let delayed = !raw_fresh
            || transport_interval >= MAX_AGE_US
            || (phase_error > MAX_TRACKING_ERROR_US as u64
                && report.received_us.saturating_sub(expected_time) >= MAX_AGE_US);
        if (delayed || self.catchup.is_some()) && sequence_step != 1 {
            return self.discontinuity("gyro_sequence_gap", Some(report));
        }
        if delayed && self.catchup.is_none() {
            // A slow read alone proves nothing about what happened during the gap.
            // SH-2 must also report old data consistent with the pre-gap sample clock.
            if self.trusted_intervals < TRUSTED_INTERVALS
                || raw_age < MAX_INTEGRATION_INTERVAL_US
                || phase_error > MAX_RECONSTRUCTION_ERROR_US as u64
            {
                return self.discontinuity("gyro_transport_gap", Some(report));
            }
            self.catchup = Some((previous_time, report.packet_sequence));
        }
        if let Some((anchor, _)) = self.catchup
            && report.received_us.saturating_sub(anchor) >= MAX_GYRO_HISTORY_US
        {
            return self.discontinuity("gyro_catchup_timeout", Some(report));
        }
        let sample_time = if same_packet {
            // A batch shares one transport reference, so within-packet delays measure
            // elapsed time even when the previous packet shifted the clock phase.
            if report.offset <= previous.offset
                || !(1..=MAX_INTEGRATION_INTERVAL_US).contains(&report_interval)
                || report_interval.abs_diff(nominal_interval)
                    > (MAX_TRACKING_ERROR_US * i64::from(sequence_step)) as u64
            {
                return self.discontinuity("invalid_gyro_batch_spacing", Some(report));
            }
            let Some(time) = previous_time.checked_add(report_interval) else {
                return self.discontinuity("invalid_gyro_integration_time", Some(report));
            };
            time
        } else if phase_error <= MAX_TRACKING_ERROR_US as u64 {
            report.time_us
        } else if self.trusted_intervals >= TRUSTED_INTERVALS
            && phase_error <= MAX_RECONSTRUCTION_ERROR_US as u64
        {
            expected_time
        } else {
            return self.discontinuity("gyro_report_phase_gap", Some(report));
        };
        let integration_interval = sample_time - previous_time;
        let max_age = if self.catchup.is_some() {
            MAX_GYRO_HISTORY_US
        } else {
            MAX_AGE_US
        };
        if !(1..=MAX_INTEGRATION_INTERVAL_US).contains(&integration_interval)
            || !report
                .received_us
                .checked_sub(sample_time)
                .is_some_and(|age| (-MAX_LEAD_US..max_age).contains(&age))
        {
            return self.discontinuity("invalid_gyro_integration_time", Some(report));
        }

        let reconstructed = sample_time != report.time_us;
        if reconstructed {
            if self.catchup.is_none() && self.reconstruction_run >= MAX_CONSECUTIVE_RECONSTRUCTIONS
            {
                return self.discontinuity("unstable_gyro_report_phase", Some(report));
            }
            self.reconstruction_run = self.reconstruction_run.saturating_add(1);
        } else {
            self.reconstruction_run = 0;
        }
        let observed_period = report_interval / i64::from(sequence_step);
        if (same_packet || (!reconstructed && previous_time == previous.time_us))
            && (MIN_OBSERVED_PERIOD_US..=MAX_OBSERVED_PERIOD_US).contains(&observed_period)
        {
            self.estimated_period_us += (observed_period - self.estimated_period_us) / 8;
            self.trusted_intervals = (self.trusted_intervals + 1).min(TRUSTED_INTERVALS);
        }
        if let Some((_, first_packet)) = self.catchup
            && !reconstructed
            && report.packet_sequence > first_packet
            && raw_age <= MAX_INTEGRATION_INTERVAL_US
        {
            self.catchup = None;
        }
        self.previous = Some((report, sample_time));
        ClockUpdate::Sample(GyroStep {
            integration_interval_us: integration_interval,
            sample_time_us: sample_time,
            reconstructed,
            publishable: self.catchup.is_none(),
        })
    }
}

fn fresh_at(sample_time_us: i64, received_us: i64) -> bool {
    received_us
        .checked_sub(sample_time_us)
        .is_some_and(|age| (-MAX_LEAD_US..MAX_AGE_US).contains(&age))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn report(seq: u8, time: i64, received: i64, packet: u64, offset: usize) -> VectorReport {
        VectorReport {
            time_us: time,
            received_us: received,
            sequence: seq,
            status: 3,
            value: [0.0; 3],
            packet_sequence: packet,
            offset,
        }
    }

    fn sample(clock: &mut GyroClock, report: VectorReport) -> GyroStep {
        match clock.observe(report) {
            ClockUpdate::Sample(step) => step,
            ClockUpdate::Duplicate => panic!("unexpected duplicate"),
            ClockUpdate::Discontinuity(reason) => panic!("unexpected discontinuity: {reason}"),
        }
    }

    fn locked() -> GyroClock {
        let mut clock = GyroClock::default();
        for seq in 0..=TRUSTED_INTERVALS {
            let time = 100_000 + i64::from(seq) * 10_000;
            sample(
                &mut clock,
                report(seq, time, time + 1000, u64::from(seq), 5),
            );
        }
        clock
    }

    #[test]
    fn reconstructs_captured_burst_then_relocks_on_measured_time() {
        let mut clock = GyroClock::default();
        for (seq, time, received, packet) in [
            (78, 11_121_711, 11_122_411, 2369),
            (79, 11_133_110, 11_136_910, 2372),
            (80, 11_142_691, 11_146_891, 2374),
            (81, 11_153_162, 11_157_162, 2376),
        ] {
            sample(&mut clock, report(seq, time, received, packet, 5));
        }
        let delayed = sample(&mut clock, report(82, 11_202_139, 11_202_839, 2377, 5));
        assert!(delayed.reconstructed);
        assert_eq!(delayed.integration_interval_us, clock.estimated_period_us);
        assert!((38_000..41_000).contains(&(11_202_839 - delayed.sample_time_us)));

        let recovered = sample(&mut clock, report(83, 11_181_086, 11_215_886, 2378, 25));
        assert!(recovered.reconstructed);
        let batch = sample(&mut clock, report(84, 11_191_186, 11_215_886, 2378, 57));
        assert_eq!(batch.integration_interval_us, 10_100);
        assert!(batch.reconstructed);
        sample(&mut clock, report(85, 11_201_186, 11_215_886, 2378, 77));
        sample(&mut clock, report(86, 11_211_086, 11_215_886, 2378, 97));
        let restored = sample(&mut clock, report(87, 11_213_636, 11_221_536, 2379, 15));
        assert_eq!(restored.sample_time_us, 11_213_636);
        assert!(!restored.reconstructed);
    }

    #[test]
    fn integrates_backlog_privately_until_a_fresh_packet_rejoins_the_clock() {
        // 14:24:27 stand-up. The trace captured 256 of packet 1589's 363 bytes.
        let mut clock = GyroClock::default();
        for (seq, time, received, packet) in [
            (195, 7_168_862, 7_172_462, 1578),
            (196, 7_178_757, 7_180_757, 1580),
            (197, 7_188_818, 7_189_318, 1582),
            (198, 7_198_730, 7_201_930, 1585),
            (199, 7_229_010, 7_233_010, 1587),
        ] {
            assert!(sample(&mut clock, report(seq, time, received, packet, 5)).publishable);
        }
        let mut previous_time = 0;
        for (i, time) in [
            7_249_703, 7_259_703, 7_269_803, 7_279_903, 7_289_703, 7_299_803, 7_309_903, 7_319_803,
            7_329_803,
        ]
        .into_iter()
        .enumerate()
        {
            let step = sample(
                &mut clock,
                report(200 + i as u8, time, 7_382_003, 1589, 5 + i * 20),
            );
            assert!(!step.publishable);
            assert!((9_000..=11_000).contains(&step.integration_interval_us));
            assert!(step.sample_time_us > previous_time);
            previous_time = step.sample_time_us;
        }

        // Model both possible inputs after the recorded prefix. Missing data cannot heal a gap.
        let mut truncated = GyroClock {
            previous: clock.previous,
            catchup: clock.catchup,
            trusted_intervals: clock.trusted_intervals,
            ..GyroClock::default()
        };
        assert!(matches!(
            truncated.observe(report(214, 7_366_862, 7_393_462, 1590, 15)),
            ClockUpdate::Discontinuity("gyro_sequence_gap")
        ));
        // If the full payload contains 209..213 at the sensor cadence, integration is possible.
        for seq in 209..=213u8 {
            let time = 7_329_803 + i64::from(seq - 208) * 10_000;
            assert!(
                !sample(
                    &mut clock,
                    report(
                        seq,
                        time,
                        7_382_003,
                        1589,
                        240 + usize::from(seq - 209) * 20
                    )
                )
                .publishable
            );
        }
        for (seq, time, offset) in [
            (214, 7_366_862, 15),
            (215, 7_376_962, 35),
            (216, 7_387_062, 65),
        ] {
            assert!(!sample(&mut clock, report(seq, time, 7_393_462, 1590, offset)).publishable);
        }
        let fresh = sample(&mut clock, report(217, 7_390_513, 7_398_313, 1591, 5));
        assert!(fresh.publishable);
        assert!(!fresh.reconstructed);
    }

    #[test]
    fn backlog_requires_every_sample_and_a_bounded_time_to_recover() {
        let mut clock = locked();
        let old = sample(&mut clock, report(4, 140_000, 255_000, 4, 5));
        assert!(!old.publishable);
        assert!(matches!(
            clock.observe(report(6, 160_000, 255_000, 4, 45)),
            ClockUpdate::Discontinuity("gyro_sequence_gap")
        ));

        let mut clock = locked();
        sample(&mut clock, report(4, 140_000, 255_000, 4, 5));
        assert!(matches!(
            clock.observe(report(5, 150_000, 381_000, 5, 5)),
            ClockUpdate::Discontinuity("gyro_catchup_timeout")
        ));
    }

    #[test]
    fn duplicate_does_not_refresh_and_wrap_allows_one_missed_report() {
        let mut clock = GyroClock::default();
        sample(&mut clock, report(254, 100_000, 101_000, 1, 5));
        assert!(matches!(
            clock.observe(report(254, 118_000, 120_000, 2, 5)),
            ClockUpdate::Duplicate
        ));
        let step = sample(&mut clock, report(0, 120_000, 122_000, 3, 5));
        assert_eq!(step.integration_interval_us, 20_000);
        assert!(matches!(
            clock.observe(report(3, 150_000, 151_000, 4, 5)),
            ClockUpdate::Discontinuity("gyro_sequence_gap")
        ));
        assert_eq!(
            sample(&mut clock, report(4, 160_000, 161_000, 5, 5)).integration_interval_us,
            10_000
        );
    }

    #[test]
    fn rejects_implausible_cross_packet_phase_before_lock_and_after_long_gaps() {
        let mut clock = GyroClock::default();
        sample(&mut clock, report(0, 100_000, 101_000, 1, 5));
        assert!(matches!(
            clock.observe(report(1, 147_000, 149_000, 2, 5)),
            ClockUpdate::Discontinuity("gyro_report_phase_gap")
        ));
        let mut clock = locked();
        assert!(matches!(
            clock.observe(report(4, 191_000, 192_000, 4, 5)),
            ClockUpdate::Discontinuity("gyro_report_phase_gap")
        ));
        let mut clock = locked();
        assert!(matches!(
            clock.observe(report(4, 230_000, 231_000, 4, 5)),
            ClockUpdate::Discontinuity("gyro_transport_gap")
        ));
        assert_eq!(
            sample(&mut clock, report(5, 240_000, 241_000, 5, 5)).integration_interval_us,
            10_000
        );
    }

    #[test]
    fn persistent_phase_shift_requires_reinitialization() {
        let mut clock = locked();
        for seq in 4..4 + MAX_CONSECUTIVE_RECONSTRUCTIONS {
            let time = 130_000 + i64::from(seq) * 10_000;
            assert!(sample(&mut clock, report(seq, time, time, u64::from(seq), 5)).reconstructed);
        }
        assert!(matches!(
            clock.observe(report(12, 250_000, 250_000, 12, 5)),
            ClockUpdate::Discontinuity("unstable_gyro_report_phase")
        ));
    }

    #[test]
    fn rejects_backward_or_stale_batch_timestamp() {
        let mut clock = locked();
        assert!(matches!(
            clock.observe(report(4, 129_900, 131_000, 3, 15)),
            ClockUpdate::Discontinuity("invalid_gyro_batch_spacing")
        ));
        assert!(matches!(
            clock.observe(report(5, 130_000, 230_000, 4, 5)),
            ClockUpdate::Discontinuity("invalid_gyro_report_age")
        ));
        assert!(matches!(
            clock.observe(report(6, 255_001, 240_000, 5, 5)),
            ClockUpdate::Discontinuity("invalid_gyro_report_age")
        ));
    }

    #[test]
    fn reconstruction_does_not_renew_the_age_of_a_queued_sample() {
        let mut clock = GyroClock::default();
        for seq in 0..=TRUSTED_INTERVALS {
            let time = 100_000 + i64::from(seq) * 10_000;
            sample(
                &mut clock,
                report(seq, time, time + 30_000, u64::from(seq), 5),
            );
        }
        let late = sample(&mut clock, report(4, 190_000, 241_000, 4, 5));
        assert_eq!(late.sample_time_us, 140_000);
        assert!(!late.publishable);
    }
}
