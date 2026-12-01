// SPDX-License-Identifier: GPL-3.0-or-later
// Adapted from imu_reader.py, Copyright 2026 Marc Duclusaud.
mod gyro_clock;
mod host_attitude;
mod reports;

use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use duck_control::imu::ImuData;
use duck_control::io::{ImuIo, ImuStale, IoError};

use host_attitude::{HostAttitude, HostUpdate};
use reports::{ACCELEROMETER, GYROSCOPE, Report};

const MAX_AGE: Duration = Duration::from_millis(100);
const STARTUP_TIMEOUT: Duration = Duration::from_secs(5);
// Oversample the asynchronous 50 Hz consumer, keeping the nominal 0.5 s warmup.
const REPORT_INTERVAL_US: u32 = 10_000;
const RATE_LOG_INTERVAL: Duration = Duration::from_secs(10);
type Sample = Option<(Instant, ImuData, u64)>;

pub struct Bno085 {
    stop: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
    latest: Arc<Mutex<Sample>>,
    last_sequence: u64,
    last_read_ok: bool,
    stale: ImuStale,
    started: Instant,
}

impl Bno085 {
    pub fn open(cfg: &robotd_params::Imu) -> io::Result<Self> {
        // This reader consumes body→sensor; the configuration supplies sensor→body.
        let nominal = cfg.mounting.sensor_to_body(cfg.driver);
        let calibration = crate::imu_calibration::load(
            std::path::Path::new(crate::imu_calibration::PATH),
            nominal,
        );
        let [w, x, y, z] = calibration.sensor_to_body;
        let mount = [w, -x, -y, -z];
        if !matches!(cfg.address, 0x4a | 0x4b) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "BNO085 address must be 0x4A or 0x4B",
            ));
        }
        let file = OpenOptions::new().read(true).write(true).open(&cfg.bus)?;
        // I2C_SLAVE: leave a device already owned by a kernel driver alone.
        if unsafe { libc::ioctl(file.as_raw_fd(), 0x0703, libc::c_ulong::from(cfg.address)) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let stop = Arc::new(AtomicBool::new(false));
        let latest = Arc::new(Mutex::new(None));
        let stopped = Arc::clone(&stop);
        let shared = Arc::clone(&latest);
        let worker = thread::Builder::new()
            .name("bno085".into())
            .spawn(move || {
                let mut sensor = Sensor {
                    file,
                    sequence: [0; 6],
                };
                if let Err(error) = sensor.run(mount, calibration.accel_scale, &stopped, &shared) {
                    tracing::error!(%error, "BNO085 reader stopped");
                }
                *shared.lock().unwrap() = None;
            })?;
        tracing::info!(bus = %cfg.bus.display(), address = cfg.address, "BNO085 reader started");
        Ok(Self {
            stop,
            worker: Some(worker),
            latest,
            last_sequence: 0,
            last_read_ok: false,
            stale: ImuStale::default(),
            started: Instant::now(),
        })
    }
}

impl ImuIo for Bno085 {
    fn sample_sequence(&self) -> Option<u64> {
        (self.last_sequence != 0).then_some(self.last_sequence)
    }

    fn read(&mut self) -> duck_control::io::Result<ImuData> {
        let sample = *self.latest.lock().unwrap();
        if let Some((when, data, sequence)) = sample {
            if when.elapsed() < MAX_AGE {
                if sequence == self.last_sequence {
                    self.stale.total += 1;
                    self.stale.run += 1;
                } else {
                    self.stale.run = 0;
                }
                self.last_sequence = sequence;
                self.last_read_ok = true;
                return Ok(data);
            }
        }
        self.last_read_ok = false;
        self.stale.total += 1;
        self.stale.run += 1;
        if sample.is_none()
            && self.last_sequence == 0
            && self.started.elapsed() < STARTUP_TIMEOUT
            && self
                .worker
                .as_ref()
                .is_some_and(|worker| !worker.is_finished())
        {
            return Err(IoError::ImuInitializing(
                "BNO085 host attitude initializing; keep the robot still",
            ));
        }
        Err(IoError::Bus(
            "BNO085 host attitude unavailable; waiting for fresh gyro and accelerometer".into(),
        ))
    }

    fn ready(&self) -> bool {
        self.last_read_ok
            && self
                .latest
                .lock()
                .unwrap()
                .as_ref()
                .is_some_and(|(when, _, _)| when.elapsed() < MAX_AGE)
    }

    fn stale(&self) -> ImuStale {
        self.stale
    }
}

impl Drop for Bno085 {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

struct Sensor {
    file: File,
    sequence: [u8; 6],
}

impl Sensor {
    fn send(&mut self, channel: usize, payload: &[u8]) -> io::Result<()> {
        let mut packet = Vec::with_capacity(payload.len() + 4);
        packet.extend_from_slice(&((payload.len() + 4) as u16).to_le_bytes());
        packet.extend_from_slice(&[channel as u8, self.sequence[channel]]);
        packet.extend_from_slice(payload);
        if self.file.write(&packet)? != packet.len() {
            return Err(io::Error::new(io::ErrorKind::WriteZero, "short SHTP write"));
        }
        self.sequence[channel] = self.sequence[channel].wrapping_add(1);
        Ok(())
    }

    fn packet(&mut self, buffer: &mut [u8; 8192]) -> io::Result<Option<(u8, usize)>> {
        let mut header = [0_u8; 4];
        if self.file.read(&mut header)? != 4 {
            return Ok(None);
        }
        let length = usize::from(u16::from_le_bytes([header[0], header[1]]) & 0x7fff);
        if length <= 4 || length > buffer.len() || header[2] > 5 {
            return Ok(None);
        }
        // The second I2C read repeats the SHTP header.
        let read = self.file.read(&mut buffer[..length])?;
        if read == length {
            let continuation = [
                header[0],
                header[1] | 0x80,
                header[2],
                header[3].wrapping_add(1),
            ];
            if buffer[..4] != header && buffer[..4] != continuation {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "mismatched SHTP read header",
                ));
            }
            buffer.copy_within(4..length, 0);
        } else if read != length - 4 {
            return Ok(None);
        }
        Ok(Some((header[2], length - 4)))
    }

    fn run(
        &mut self,
        mount: [f64; 4],
        accel_scale: f64,
        stop: &AtomicBool,
        latest: &Mutex<Sample>,
    ) -> io::Result<()> {
        self.send(1, &[1])?;
        thread::sleep(Duration::from_millis(800));
        let mut buffer = [0_u8; 8192];
        let deadline = Instant::now() + Duration::from_millis(400);
        while Instant::now() < deadline && !stop.load(Ordering::Relaxed) {
            let _ = self.packet(&mut buffer);
            thread::sleep(Duration::from_millis(1));
        }
        for report in [ACCELEROMETER, GYROSCOPE] {
            self.send(2, &feature_request(report))?;
        }
        let mut attitude = HostAttitude::new(mount);
        let mut packet_sequence = 0;
        let mut sequence = 0;
        let clock_start = Instant::now();
        let mut last_error = Instant::now();
        let mut rate_start = Instant::now();
        let mut report_counts = [0_u64; 4];
        while !stop.load(Ordering::Relaxed) {
            match self.packet(&mut buffer) {
                Ok(Some((2, length))) => {
                    if let Some((report, interval_us)) = feature_response(&buffer[..length]) {
                        tracing::info!(
                            report,
                            requested_interval_us = REPORT_INTERVAL_US,
                            interval_us,
                            "BNO085 report configured"
                        );
                    }
                }
                Ok(Some((3 | 4, length))) => {
                    let now = Instant::now();
                    let received_us = now.duration_since(clock_start).as_micros() as i64;
                    packet_sequence += 1;
                    reports::decode(packet_sequence, received_us, &buffer[..length], |report| {
                        match report {
                            Report::Accelerometer(mut accel) => {
                                report_counts[0] += 1;
                                accel.value = accel.value.map(|value| value * accel_scale);
                                attitude.observe_accel(accel);
                            }
                            Report::Gyroscope(gyro) => {
                                report_counts[1] += 1;
                                match attitude.observe_gyro(gyro) {
                                    HostUpdate::Ignore => {}
                                    HostUpdate::Unavailable => *latest.lock().unwrap() = None,
                                    HostUpdate::Ready(data, sample_time_us) => {
                                        let age_us = (received_us - sample_time_us).max(0);
                                        let when = now - Duration::from_micros(age_us as u64);
                                        sequence += 1;
                                        report_counts[2] += 1;
                                        *latest.lock().unwrap() = Some((when, data, sequence));
                                    }
                                }
                            }
                        }
                    });
                }
                Err(error) => {
                    report_counts[3] += 1;
                    if last_error.elapsed() >= Duration::from_secs(1) {
                        tracing::warn!(%error, "BNO085 I2C read failed");
                        last_error = Instant::now();
                    }
                    thread::sleep(Duration::from_millis(10));
                }
                _ => {}
            }
            let elapsed = rate_start.elapsed();
            if elapsed >= RATE_LOG_INTERVAL {
                let seconds = elapsed.as_secs_f64();
                tracing::info!(
                    accel_hz = report_counts[0] as f64 / seconds,
                    gyro_hz = report_counts[1] as f64 / seconds,
                    host_hz = report_counts[2] as f64 / seconds,
                    i2c_errors = report_counts[3],
                    "BNO085 report rates"
                );
                let startup = attitude.take_startup_diagnostics();
                if !startup.rejections.is_empty() {
                    tracing::info!(
                        rejections = ?startup.rejections,
                        longest_quiet_ms = startup.longest_quiet_us / 1_000,
                        rejected_accel_m_s2 = ?startup.rejected_accel_m_s2,
                        "BNO085 host attitude startup diagnostics"
                    );
                }
                report_counts = [0; 4];
                rate_start = Instant::now();
            }
            thread::sleep(Duration::from_millis(1));
        }
        Ok(())
    }
}

fn feature_request(report: u8) -> [u8; 17] {
    let mut feature = [0_u8; 17];
    feature[0] = 0xfd;
    feature[1] = report;
    feature[5..9].copy_from_slice(&REPORT_INTERVAL_US.to_le_bytes());
    feature
}

fn feature_response(payload: &[u8]) -> Option<(u8, u32)> {
    if payload.len() != 17 || payload[0] != 0xfc {
        return None;
    }
    Some((
        payload[1],
        u32::from_le_bytes(payload[5..9].try_into().unwrap()),
    ))
}

fn body_sample(q: [f64; 4], gyro: [f64; 3], body_to_sensor: [f64; 4]) -> ImuData {
    let body = multiply(q, body_to_sensor);
    ImuData {
        quat: body,
        gyro: inverse_rotate(body_to_sensor, gyro),
        gravity: inverse_rotate(body, [0.0, 0.0, -1.0]),
    }
}

fn normalize(q: [f64; 4]) -> Option<[f64; 4]> {
    let norm = q.iter().map(|v| v * v).sum::<f64>().sqrt();
    (norm.is_finite() && norm > 1e-9).then(|| q.map(|v| v / norm))
}

fn dot<const N: usize>(a: [f64; N], b: [f64; N]) -> f64 {
    a.iter().zip(b).map(|(x, y)| x * y).sum()
}

fn propagate(q: [f64; 4], rate: [f64; 3], dt_us: i64) -> Option<[f64; 4]> {
    let speed = dot(rate, rate).sqrt();
    if speed == 0.0 || dt_us == 0 {
        return Some(q);
    }
    let (sine, cosine) = (0.5 * speed * dt_us as f64 / 1e6).sin_cos();
    let [x, y, z] = rate.map(|v| sine * v / speed);
    // The increment uses sensor axes, so right-multiply the sensor-to-world rotation.
    normalize(multiply(q, [cosine, x, y, z]))
}

fn multiply([w, x, y, z]: [f64; 4], [a, b, c, d]: [f64; 4]) -> [f64; 4] {
    [
        w * a - x * b - y * c - z * d,
        w * b + x * a + y * d - z * c,
        w * c - x * d + y * a + z * b,
        w * d + x * c - y * b + z * a,
    ]
}

fn inverse_rotate([w, x, y, z]: [f64; 4], v: [f64; 3]) -> [f64; 3] {
    let q = multiply(
        multiply([w, -x, -y, -z], [0.0, v[0], v[1], v[2]]),
        [w, x, y, z],
    );
    [q[1], q[2], q[3]]
}

#[cfg(test)]
mod tests {
    use super::*;
    use robotd_params::{ImuDriver, ImuMounting};

    fn reader(sample: Sample) -> Bno085 {
        let stop = Arc::new(AtomicBool::new(false));
        let stopped = Arc::clone(&stop);
        let worker = thread::spawn(move || {
            while !stopped.load(Ordering::Relaxed) {
                thread::sleep(Duration::from_millis(1));
            }
        });
        Bno085 {
            stop,
            worker: Some(worker),
            latest: Arc::new(Mutex::new(sample)),
            last_sequence: 0,
            last_read_ok: false,
            stale: ImuStale::default(),
            started: Instant::now(),
        }
    }

    #[test]
    fn startup_is_distinct_from_timeout_and_worker_failure() {
        let mut imu = reader(None);
        assert!(matches!(imu.read(), Err(IoError::ImuInitializing(_))));
        assert!(!imu.ready());
        assert_eq!(imu.stale().total, 1);
        imu.started -= STARTUP_TIMEOUT;
        assert!(matches!(imu.read(), Err(IoError::Bus(_))));
        imu.started = Instant::now();
        imu.stop.store(true, Ordering::Relaxed);
        imu.worker.take().unwrap().join().unwrap();
        assert!(matches!(imu.read(), Err(IoError::Bus(_))));
    }

    #[test]
    fn lost_stream_is_not_initialization_and_repeats_stay_stale() {
        let mut imu = reader(Some((Instant::now(), ImuData::default(), 1)));
        assert!(!imu.ready());
        assert!(imu.read().is_ok());
        assert!(imu.ready());
        assert_eq!(imu.sample_sequence(), Some(1));
        assert!(imu.read().is_ok());
        assert_eq!(imu.stale().run, 1);
        *imu.latest.lock().unwrap() = Some((Instant::now() - MAX_AGE, ImuData::default(), 2));
        assert!(!imu.ready());
        assert!(matches!(imu.read(), Err(IoError::Bus(_))));
        *imu.latest.lock().unwrap() = Some((Instant::now(), ImuData::default(), 3));
        assert!(!imu.ready()); // A publication alone cannot validate the failed control tick.
        *imu.latest.lock().unwrap() = None;
        assert!(matches!(imu.read(), Err(IoError::Bus(_))));
    }

    #[test]
    fn report_configuration_uses_microseconds_and_reads_actual_interval() {
        for report in [ACCELEROMETER, GYROSCOPE] {
            let request = feature_request(report);
            assert_eq!(request[0..2], [0xfd, report]);
            assert_eq!(
                u32::from_le_bytes(request[5..9].try_into().unwrap()),
                10_000
            );
            assert_eq!(&request[9..13], &[0; 4]); // No batching.
            assert!(feature_response(&request).is_none());
            let mut response = request;
            response[0] = 0xfc;
            response[5..9].copy_from_slice(&12_500_u32.to_le_bytes());
            assert_eq!(feature_response(&response), Some((report, 12_500)));
            assert!(feature_response(&response[..16]).is_none());
        }
        assert!(feature_response(&[]).is_none());
    }

    #[test]
    fn tilt_reference_removes_roll_pitch_preserves_yaw_and_rotates_gyro() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let nominal = ImuMounting::XUpYLeftZBack.sensor_to_body(ImuDriver::Bno085);
        let (roll, pitch, yaw) = (0.17_f64, -0.24_f64, 0.73_f64);
        std::fs::write(
            &path,
            serde_json::json!({
                "version": 1,
                "driver": "bno085",
                "sensor_to_body": nominal,
                "roll_rad": roll,
                "pitch_rad": pitch,
                "recorded_at": "2026-11-04T12:00:00Z",
                "samples": 80
            })
            .to_string(),
        )
        .unwrap();
        let [w, x, y, z] = crate::imu_calibration::load(&path, nominal).sensor_to_body;
        let (sr, cr) = (roll / 2.0).sin_cos();
        let (sp, cp) = (pitch / 2.0).sin_cos();
        let (sy, cy) = (yaw / 2.0).sin_cos();
        let uncalibrated_body = [
            cr * cp * cy + sr * sp * sy,
            sr * cp * cy - cr * sp * sy,
            cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy,
        ];
        let sensor_q = multiply(uncalibrated_body, nominal);
        let data = body_sample(sensor_q, [1.0, 2.0, 3.0], [w, -x, -y, -z]);
        let (sr, cr) = roll.sin_cos();
        let (sp, cp) = pitch.sin_cos();
        // Nominal maps raw gyro to [-3, 2, 1]; apply Rx then Ry independently.
        let expected_gyro = [
            -3.0 * cp + (2.0 * sr + cr) * sp,
            2.0 * cr - sr,
            3.0 * sp + (2.0 * sr + cr) * cp,
        ];
        for (actual, expected) in data
            .gravity
            .into_iter()
            .zip([0.0, 0.0, -1.0])
            .chain(data.quat.into_iter().zip([cy, 0.0, 0.0, sy]))
            .chain(data.gyro.into_iter().zip(expected_gyro))
        {
            assert!((actual - expected).abs() < 1e-12, "{data:?}");
        }
    }

    #[test]
    fn mounting_rotates_gyro_gravity_and_attitude_together() {
        let h = std::f64::consts::FRAC_1_SQRT_2;
        let sensor_q = [h, 0.0, -h, 0.0];
        for (mounting, expected_gyro, expected_gravity, expected_quat) in [
            (
                ImuMounting::DriverDefault,
                [-3.0, 2.0, 1.0],
                [0.0, 0.0, -1.0],
                [1.0, 0.0, 0.0, 0.0],
            ),
            (
                ImuMounting::XUpYLeftZBack,
                [-3.0, 2.0, 1.0],
                [0.0, 0.0, -1.0],
                [1.0, 0.0, 0.0, 0.0],
            ),
            (
                ImuMounting::XForwardYLeftZUp,
                [1.0, 2.0, 3.0],
                [-1.0, 0.0, 0.0],
                sensor_q,
            ),
        ] {
            let [w, x, y, z] = mounting.sensor_to_body(ImuDriver::Bno085);
            let data = body_sample(sensor_q, [1.0, 2.0, 3.0], [w, -x, -y, -z]);
            for (actual, expected) in data
                .gyro
                .into_iter()
                .zip(expected_gyro)
                .chain(data.gravity.into_iter().zip(expected_gravity))
                .chain(data.quat.into_iter().zip(expected_quat))
            {
                assert!((actual - expected).abs() < 1e-12, "{mounting:?}: {data:?}");
            }
        }
    }
}
