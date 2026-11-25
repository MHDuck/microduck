// SPDX-License-Identifier: GPL-3.0-or-later
pub(super) const ACCELEROMETER: u8 = 0x01;
pub(super) const GYROSCOPE: u8 = 0x02;
const MAX_HOST_AGE_US: i64 = 100_000;
const MAX_HOST_LEAD_US: i64 = 15_000;

#[derive(Clone, Copy)]
pub(super) struct VectorReport {
    pub time_us: i64,
    pub received_us: i64,
    pub sequence: u8,
    pub status: u8,
    pub value: [f64; 3],
    pub packet_sequence: u64,
    pub offset: usize,
}

#[derive(Clone, Copy)]
pub(super) enum Report {
    Accelerometer(VectorReport),
    Gyroscope(VectorReport),
}

pub(super) fn decode(
    packet_sequence: u64,
    received_us: i64,
    payload: &[u8],
    mut observe: impl FnMut(Report),
) {
    // SH-2 uses the H_INT assertion. The polling reader approximates it with host
    // receive time and applies the signed base, rebases and each report's delay.
    let mut clock = None;
    let mut offset = 0;
    while offset < payload.len() {
        let id = payload[offset];
        let length = match id {
            0xfb | 0xfa => 5,
            ACCELEROMETER | GYROSCOPE => 10,
            0x08 => 12,
            0x05 => 14,
            _ => break, // An unknown length gives no trustworthy next boundary.
        };
        let Some(data) = payload.get(offset..offset + length) else {
            break;
        };
        match id {
            0xfb => {
                let base = i32::from_le_bytes([data[1], data[2], data[3], data[4]]);
                clock = (base != i32::MAX).then_some(-i64::from(base));
            }
            0xfa => {
                let delta = i32::from_le_bytes([data[1], data[2], data[3], data[4]]);
                clock = clock.map(|base| base + i64::from(delta));
            }
            ACCELEROMETER | GYROSCOPE if let Some(base) = clock => {
                let delay = (i64::from(data[2] & 0xfc) << 6) | i64::from(data[3]);
                let offset_us = (base + delay) * 100;
                let max_age = if id == GYROSCOPE {
                    super::gyro_clock::MAX_GYRO_HISTORY_US
                } else {
                    MAX_HOST_AGE_US
                };
                if !(-max_age..=MAX_HOST_LEAD_US).contains(&offset_us) {
                    offset += length;
                    continue;
                }
                let time_us = received_us + offset_us;
                let sequence = data[1];
                let status = data[2] & 3;
                let word = |i: usize| f64::from(i16::from_le_bytes([data[i], data[i + 1]]));
                let scale = if id == ACCELEROMETER { 256.0 } else { 512.0 };
                let value = [word(4), word(6), word(8)].map(|v| v / scale);
                let report = VectorReport {
                    time_us,
                    received_us,
                    sequence,
                    status,
                    value,
                    packet_sequence,
                    offset,
                };
                observe(if id == ACCELEROMETER {
                    Report::Accelerometer(report)
                } else {
                    Report::Gyroscope(report)
                });
            }
            _ => {}
        }
        offset += length;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn batched_vectors_use_signed_clock_and_sensor_scales() {
        let payload = [
            0xfb, 20, 0, 0, 0, 0x01, 255, 3, 10, 0, 1, 0, 255, 0, 0, 0xfa, 100, 0, 0, 0, 0x02, 0,
            3, 15, 0, 2, 0, 254, 0, 0,
        ];
        let mut reports = Vec::new();
        decode(7, 100_000, &payload, |report| reports.push(report));
        let [Report::Accelerometer(accel), Report::Gyroscope(gyro)] = reports.as_slice() else {
            panic!("expected a calibrated accelerometer and gyro report");
        };
        assert_eq!(
            (accel.time_us, accel.sequence, accel.status),
            (99_000, 255, 3)
        );
        assert_eq!((gyro.time_us, gyro.sequence), (109_500, 0));
        assert_eq!(accel.received_us, 100_000);
        assert_eq!(gyro.received_us, 100_000);
        assert_eq!(accel.value, [1.0, -1.0, 0.0]);
        assert_eq!(gyro.value, [1.0, -1.0, 0.0]);
        assert_eq!(gyro.offset, 20);
        assert_eq!(gyro.packet_sequence, 7);
    }

    #[test]
    fn unknown_boundaries_and_invalid_time_do_not_emit_reports() {
        for prefix in [[0xfb, 1, 0, 0, 0, 0xff], [0xfb, 255, 255, 255, 127, 0xfa]] {
            let mut payload = prefix.to_vec();
            if prefix[5] == 0xfa {
                payload.extend([0, 0, 0, 0]);
            }
            payload.extend([0x02, 0, 3, 0, 0, 0, 0, 0, 0, 0]);
            decode(1, 0, &payload, |_| {
                panic!("unverified payload emitted a report")
            });
        }
    }
}
