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
const REPORT_TIMEOUT: Duration = Duration::from_secs(2);
const RETRY_MIN: Duration = Duration::from_millis(250);
const RETRY_MAX: Duration = Duration::from_secs(8);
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
        let [w, x, y, z] = crate::imu_calibration::load_mount(
            std::path::Path::new(crate::imu_calibration::PATH),
            nominal,
        );
        let mount = [w, -x, -y, -z];
        if !matches!(cfg.address, 0x4a | 0x4b) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "BNO085 address must be 0x4A or 0x4B",
            ));
        }
        let bus = cfg.bus.clone();
        let address = cfg.address;
        let stop = Arc::new(AtomicBool::new(false));
        let latest = Arc::new(Mutex::new(None));
        let stopped = Arc::clone(&stop);
        let shared = Arc::clone(&latest);
        let worker = thread::Builder::new()
            .name("bno085".into())
            .spawn(move || {
                read_with_retry(&stopped, &shared, |sequence| {
                    Sensor::open(&bus, address)?.run(mount, &stopped, &shared, sequence)
                });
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
            worker.thread().unpark();
            let _ = worker.join();
        }
    }
}

// Retry in the reader only. Never restart the control loop or renew its startup grace period.
fn read_with_retry(
    stop: &AtomicBool,
    latest: &Mutex<Sample>,
    mut attempt: impl FnMut(&mut u64) -> io::Result<()>,
) {
    let mut sequence = 0;
    let mut delay = RETRY_MIN;
    while !stop.load(Ordering::Relaxed) {
        let before = sequence;
        let result = attempt(&mut sequence);
        *latest.lock().unwrap() = None;
        let Err(error) = result else { break };
        if stop.load(Ordering::Relaxed) {
            break;
        }
        // A successful open alone does not mean we recovered. Require a fresh pose.
        if sequence != before {
            delay = RETRY_MIN;
        }
        tracing::warn!(%error, retry_ms = delay.as_millis() as u64, "BNO085 retrying");
        thread::park_timeout(delay);
        delay = (delay * 2).min(RETRY_MAX);
    }
}

// Track the two SH-2 streams separately. Motion can prevent a quiet start even when
// both streams are healthy, so a missing host pose alone must never trigger a reset.
struct ReportWatchdog {
    sequence: Option<u8>,
    advanced: Instant,
    last: Instant,
    zero_since: Option<Instant>,
}

impl ReportWatchdog {
    fn new(now: Instant) -> Self {
        Self {
            sequence: None,
            advanced: now,
            last: now,
            zero_since: None,
        }
    }

    fn observe(&mut self, now: Instant, sequence: u8, status: u8) {
        // A repeated packet still arrives on time. A stationary IMU should
        // advance its report sequence even when the sample values are equal.
        if self.sequence != Some(sequence) {
            self.sequence = Some(sequence);
            self.advanced = now;
        }
        self.last = now;
        if status == 0 {
            self.zero_since.get_or_insert(now);
        } else {
            self.zero_since = None;
        }
    }

    fn check(&self, now: Instant, name: &str) -> io::Result<()> {
        if now.duration_since(self.last) >= REPORT_TIMEOUT {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("BNO085 {name} reports missing"),
            ));
        }
        if self
            .zero_since
            .is_some_and(|start| self.last.duration_since(start) >= REPORT_TIMEOUT)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("BNO085 invalid_{name}_status: sustained accuracy 0"),
            ));
        }
        if now.duration_since(self.advanced) >= REPORT_TIMEOUT {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("BNO085 {name} report sequence stalled"),
            ));
        }
        Ok(())
    }
}

struct Sensor {
    file: File,
    sequence: [u8; 6],
}

impl Sensor {
    fn open(bus: &std::path::Path, address: u8) -> io::Result<Self> {
        let file = OpenOptions::new().read(true).write(true).open(bus)?;
        // I2C_SLAVE: leave a device already owned by a kernel driver alone.
        if unsafe { libc::ioctl(file.as_raw_fd(), 0x0703, libc::c_ulong::from(address)) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self {
            file,
            sequence: [0; 6],
        })
    }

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

    // SH-2 §6.4.6: match the command sequence, not the SHTP packet sequence.
    fn calibration(
        &mut self,
        buffer: &mut [u8; 8192],
        current: Option<[u8; 5]>,
    ) -> io::Result<[u8; 5]> {
        let seq = self.sequence[2];
        self.send(2, &calibration_request(seq, current))?;
        let deadline = Instant::now() + Duration::from_millis(500);
        while Instant::now() < deadline {
            if let Some((2, length)) = self.packet(buffer)?
                && let Some(flags) = calibration_response(&buffer[..length], seq)?
            {
                return Ok(flags);
            }
            thread::sleep(Duration::from_millis(1));
        }
        Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "BNO085 ME calibration response timeout",
        ))
    }

    fn configure_after_reset(
        &mut self,
        buffer: &mut [u8; 8192],
        stop: &AtomicBool,
    ) -> io::Result<()> {
        thread::sleep(Duration::from_millis(800));
        let deadline = Instant::now() + Duration::from_millis(400);
        while Instant::now() < deadline && !stop.load(Ordering::Relaxed) {
            let _ = self.packet(buffer);
            thread::sleep(Duration::from_millis(1));
        }
        if stop.load(Ordering::Relaxed) {
            return Ok(());
        }

        // Reset loses the gyro enable. Preserve the other calibration modes and never save DCD.
        let current = self.calibration(buffer, None)?;
        if current[1] != 1 {
            self.calibration(buffer, Some(current))?;
            if self.calibration(buffer, None)?[1] != 1 {
                return Err(io::Error::other("BNO085 gyro calibration still disabled"));
            }
        }
        tracing::info!("BNO085 gyro dynamic calibration enabled");
        for report in [ACCELEROMETER, GYROSCOPE] {
            self.send(2, &feature_request(report))?;
        }
        Ok(())
    }

    fn run(
        &mut self,
        mount: [f64; 4],
        stop: &AtomicBool,
        latest: &Mutex<Sample>,
        sequence: &mut u64,
    ) -> io::Result<()> {
        self.send(1, &[1])?;
        let mut buffer = [0_u8; 8192];
        self.configure_after_reset(&mut buffer, stop)?;
        let mut attitude = HostAttitude::new(mount);
        let mut packet_sequence = 0;
        let clock_start = Instant::now();
        let mut accel_watch = ReportWatchdog::new(clock_start);
        let mut gyro_watch = ReportWatchdog::new(clock_start);
        let mut last_error = Instant::now();
        let mut rate_start = Instant::now();
        let mut report_counts = [0_u64; 4];
        while !stop.load(Ordering::Relaxed) {
            match self.packet(&mut buffer) {
                Ok(Some((1, 1))) if buffer[0] == 1 => {
                    // Reset complete: discard the previous pose and require a new quiet interval.
                    *latest.lock().unwrap() = None;
                    attitude = HostAttitude::new(mount);
                    tracing::warn!("BNO085 reset detected, reconfiguring");
                    self.configure_after_reset(&mut buffer, stop)?;
                    report_counts = [0; 4];
                    rate_start = Instant::now();
                    accel_watch = ReportWatchdog::new(rate_start);
                    gyro_watch = ReportWatchdog::new(rate_start);
                }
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
                            Report::Accelerometer(accel) => {
                                report_counts[0] += 1;
                                accel_watch.observe(now, accel.sequence, accel.status);
                                attitude.observe_accel(accel);
                            }
                            Report::Gyroscope(gyro) => {
                                report_counts[1] += 1;
                                gyro_watch.observe(now, gyro.sequence, gyro.status);
                                match attitude.observe_gyro(gyro) {
                                    HostUpdate::Ignore => {}
                                    HostUpdate::Unavailable => *latest.lock().unwrap() = None,
                                    HostUpdate::Ready(data, sample_time_us) => {
                                        let age_us = (received_us - sample_time_us).max(0);
                                        let when = now - Duration::from_micros(age_us as u64);
                                        *sequence += 1;
                                        report_counts[2] += 1;
                                        *latest.lock().unwrap() = Some((when, data, *sequence));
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
            let now = Instant::now();
            gyro_watch.check(now, "gyroscope")?;
            accel_watch.check(now, "accelerometer")?;
            let elapsed = now.duration_since(rate_start);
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

fn calibration_request(seq: u8, current: Option<[u8; 5]>) -> [u8; 12] {
    let mut request = [0; 12];
    request[..3].copy_from_slice(&[0xf2, seq, 0x07]);
    if let Some([accel, _, mag, planar, on_table]) = current {
        request[3..9].copy_from_slice(&[accel, 1, mag, 0, planar, on_table]);
    } else {
        request[6] = 1; // Get ME Calibration
    }
    request
}

fn calibration_response(payload: &[u8], seq: u8) -> io::Result<Option<[u8; 5]>> {
    for response in payload.chunks_exact(16) {
        if response[0] == 0xf1 && response[2] == 0x07 && response[3] == seq {
            if response[5] != 0 {
                return Err(io::Error::other(format!(
                    "BNO085 ME calibration failed, status {}",
                    response[5]
                )));
            }
            return Ok(Some(response[6..11].try_into().unwrap()));
        }
    }
    Ok(None)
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
    fn repeated_valid_reports_time_out_but_sequence_wrap_is_progress() {
        let start = Instant::now();
        let mut watch = ReportWatchdog::new(start);
        watch.observe(start, 255, 3);
        let wrapped = start + REPORT_TIMEOUT - Duration::from_millis(10);
        watch.observe(wrapped, 0, 3);
        watch.check(wrapped, "gyroscope").unwrap();
        for ms in (10..2000).step_by(10) {
            let now = wrapped + Duration::from_millis(ms);
            watch.observe(now, 0, 3);
            watch.check(now, "gyroscope").unwrap();
        }
        let end = wrapped + REPORT_TIMEOUT;
        watch.observe(end, 0, 3);
        let err = watch.check(end, "gyroscope").unwrap_err();
        assert!(err.to_string().contains("sequence stalled"));
    }

    #[test]
    fn sustained_zero_accuracy_and_missing_reports_are_distinct() {
        let start = Instant::now();
        let mut watch = ReportWatchdog::new(start);
        let mut now = start;
        for status in 1..=3 {
            watch.observe(now, 0, 0);
            now += REPORT_TIMEOUT - Duration::from_millis(1);
            watch.observe(now, 0, 0);
            watch.check(now, "gyroscope").unwrap();
            watch.observe(now, status, status);
            now += Duration::from_millis(10);
        }
        watch.observe(now, 0, 0);
        now += REPORT_TIMEOUT;
        watch.observe(now, 0, 0);
        let error = watch.check(now, "gyroscope").unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert!(error.to_string().contains("invalid_gyroscope_status"));
        let mut accel = ReportWatchdog::new(now);
        accel.observe(now, 1, 2);
        let error = accel
            .check(now + REPORT_TIMEOUT, "accelerometer")
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    }

    #[test]
    fn failed_attempt_clears_pose_and_retries_without_reusing_sequences() {
        let stop = AtomicBool::new(false);
        let latest = Mutex::new(None);
        let mut attempts = 0;
        read_with_retry(&stop, &latest, |sequence| {
            attempts += 1;
            assert!(latest.lock().unwrap().is_none());
            match attempts {
                1 => Err(io::Error::from_raw_os_error(libc::ENXIO)),
                2 => {
                    assert_eq!(*sequence, 0);
                    *sequence += 1;
                    *latest.lock().unwrap() = Some((Instant::now(), ImuData::default(), *sequence));
                    Err(io::Error::other("lost stream"))
                }
                3 => {
                    assert_eq!(*sequence, 1);
                    stop.store(true, Ordering::Relaxed);
                    Ok(())
                }
                _ => panic!("unexpected retry after shutdown"),
            }
        });
        assert_eq!(attempts, 3);
        assert!(latest.lock().unwrap().is_none());
    }

    #[test]
    fn missing_bus_keeps_worker_alive_but_never_bypasses_startup_timeout() {
        let dir = tempfile::tempdir().unwrap();
        let mut cfg = robotd_params::Imu {
            bus: dir.path().join("missing-bus"),
            address: 0x4b,
            ..Default::default()
        };
        let mut imu = Bno085::open(&cfg).unwrap();
        assert!(matches!(imu.read(), Err(IoError::ImuInitializing(_))));
        imu.started -= STARTUP_TIMEOUT;
        assert!(matches!(imu.read(), Err(IoError::Bus(_))));
        assert!(!imu.ready());
        assert!(imu.sample_sequence().is_none());
        cfg.address = 0x42;
        assert_eq!(
            Bno085::open(&cfg).err().unwrap().kind(),
            io::ErrorKind::InvalidInput
        );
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
    fn gyro_calibration_preserves_the_other_modes_and_checks_reply_identity() {
        assert_eq!(
            calibration_request(4, None),
            [0xf2, 4, 7, 0, 0, 0, 1, 0, 0, 0, 0, 0]
        );
        let mut reply = [0xf1, 93, 7, 4, 0, 0, 0, 0, 1, 1, 1, 0, 0, 0, 0, 0];
        let flags = calibration_response(&reply, 4).unwrap().unwrap();
        assert_eq!(flags, [0, 0, 1, 1, 1]);
        assert_eq!(
            calibration_request(5, Some(flags)),
            [0xf2, 5, 7, 0, 1, 1, 0, 1, 1, 0, 0, 0]
        );
        assert_eq!(calibration_response(&reply, 5).unwrap(), None);
        assert_eq!(calibration_response(&reply[..15], 4).unwrap(), None);
        reply[2] = 6;
        assert_eq!(calibration_response(&reply, 4).unwrap(), None);
        reply[2] = 7;
        reply[5] = 4;
        assert!(calibration_response(&reply, 4).is_err());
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
        let [w, x, y, z] = crate::imu_calibration::load_mount(&path, nominal);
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
