//! Persistent BNO085 calibration shared with servo-web.
use std::io;
use std::path::Path;

use serde::Deserialize;
use serde_json::Value;

pub(super) const PATH: &str = "/var/lib/robot/imu-calibration/offset.json";

#[derive(Deserialize)]
struct TiltReference {
    sensor_to_body: [f64; 4],
    roll_rad: f64,
    pitch_rad: f64,
    recorded_at: String,
    samples: u64,
}

#[derive(Deserialize)]
struct AccelerationReference {
    mean_g: f64,
    excess_g: f64,
    recorded_at: String,
    samples: u64,
}

pub(super) struct ImuCalibration {
    pub(super) sensor_to_body: [f64; 4],
    pub(super) accel_scale: f64,
}

pub(super) fn load(path: &Path, nominal: [f64; 4]) -> ImuCalibration {
    let mut result = ImuCalibration {
        sensor_to_body: nominal,
        accel_scale: 1.0,
    };
    let data = match read_file(path) {
        Ok(data) => data,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return result,
        Err(error) => {
            tracing::info!(
                path = %path.display(),
                kind = ?error.kind(),
                "BNO085 calibration ignored, using defaults"
            );
            return result;
        }
    };

    match data.get("tilt_recorded") {
        Some(Value::Bool(false)) => {}
        None | Some(Value::Bool(true)) => match calibrated_mount(&data, path, nominal) {
            Ok(effective) => result.sensor_to_body = effective,
            Err(error) => {
                tracing::info!(path = %path.display(), %error,
                    "BNO085 tilt calibration ignored, using zero offset");
            }
        },
        Some(_) => tracing::info!(path = %path.display(), "BNO085 invalid tilt_recorded flag"),
    }

    if let Some(record) = data.get("acceleration").filter(|record| !record.is_null()) {
        match acceleration_scale(record) {
            Ok(scale) => {
                result.accel_scale = scale;
                tracing::info!(path = %path.display(), scale, "BNO085 acceleration calibration loaded");
            }
            Err(error) => {
                tracing::warn!(path = %path.display(), %error,
                    "BNO085 acceleration calibration ignored, using scale 1.0");
            }
        }
    }
    result
}

fn read_file(path: &Path) -> io::Result<Value> {
    let data = std::fs::read(path)?;
    let value: Value = serde_json::from_slice(&data)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    if value.get("version").and_then(Value::as_u64) != Some(1)
        || value.get("driver").and_then(Value::as_str) != Some("bno085")
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "expected version 1 and driver bno085",
        ));
    }
    Ok(value)
}

fn acceleration_scale(data: &Value) -> io::Result<f64> {
    let record = AccelerationReference::deserialize(data)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    if !(0.8..=1.25).contains(&record.mean_g)
        || !(0.0..=0.25).contains(&record.excess_g)
        || (record.excess_g - (record.mean_g - 1.0).max(0.0)).abs() > 1e-6
        || record.samples < 20
        || record.recorded_at.is_empty()
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid static acceleration measurement",
        ));
    }
    Ok(1.0 / (1.0 + record.excess_g))
}

fn calibrated_mount(data: &Value, path: &Path, nominal: [f64; 4]) -> io::Result<[f64; 4]> {
    let invalid = |detail| io::Error::new(io::ErrorKind::InvalidData, detail);
    let calibration = TiltReference::deserialize(data)
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
    if calibration.samples < 20 || calibration.recorded_at.is_empty() {
        return Err(invalid(
            "expected at least 20 samples and a nonempty recorded_at",
        ));
    }
    if [calibration.roll_rad, calibration.pitch_rad]
        .iter()
        .any(|angle| !angle.is_finite() || angle.abs() > std::f64::consts::FRAC_PI_6)
    {
        return Err(invalid(
            "roll_rad and pitch_rad must be finite and within 30 degrees",
        ));
    }
    // Opposite quaternion signs describe the same nominal mounting.
    let matches = |sign: f64| {
        calibration
            .sensor_to_body
            .iter()
            .zip(nominal)
            .all(|(saved, expected)| saved.is_finite() && (saved * sign - expected).abs() <= 1e-6)
    };
    if !matches(1.0) && !matches(-1.0) {
        return Err(invalid(
            "sensor_to_body does not match the configured nominal mounting",
        ));
    }

    let (sr, cr) = (calibration.roll_rad / 2.0).sin_cos();
    let (sp, cp) = (calibration.pitch_rad / 2.0).sin_cos();
    // Ry(pitch) * Rx(roll), before nominal mounting: the inverse on the read side
    // removes the recorded tilt while preserving yaw and rotating gyro consistently.
    let [w, x, y, z] = [cp * cr, cp * sr, sp * cr, -sp * sr];
    let [a, b, c, d] = nominal;
    let effective = [
        w * a - x * b - y * c - z * d,
        w * b + x * a + y * d - z * c,
        w * c - x * d + y * a + z * b,
        w * d + x * c - y * b + z * a,
    ];
    tracing::info!(
        path = %path.display(),
        roll_rad = calibration.roll_rad,
        pitch_rad = calibration.pitch_rad,
        "BNO085 tilt calibration loaded"
    );
    Ok(effective)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const NOMINAL: [f64; 4] = [
        std::f64::consts::FRAC_1_SQRT_2,
        0.0,
        -std::f64::consts::FRAC_1_SQRT_2,
        0.0,
    ];

    fn record() -> serde_json::Value {
        json!({
            "version": 1,
            "driver": "bno085",
            "sensor_to_body": NOMINAL,
            "roll_rad": 0.0,
            "pitch_rad": 0.0,
            "recorded_at": "2026-11-04T12:00:00Z",
            "samples": 80,
            "future_diagnostic": true
        })
    }

    #[test]
    fn absent_file_and_zero_reference_preserve_nominal_mounting() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let absent = load(&path, NOMINAL);
        assert_eq!(absent.sensor_to_body, NOMINAL);
        assert_eq!(absent.accel_scale, 1.0);
        std::fs::write(&path, record().to_string()).unwrap();
        let legacy = load(&path, NOMINAL);
        assert_eq!(legacy.sensor_to_body, NOMINAL);
        assert_eq!(legacy.accel_scale, 1.0);
        let mut value = record();
        value["sensor_to_body"] = json!(NOMINAL.map(|v| -v));
        std::fs::write(&path, value.to_string()).unwrap();
        assert_eq!(load(&path, NOMINAL).sensor_to_body, NOMINAL);
    }

    #[test]
    fn invalid_or_incompatible_reference_preserves_nominal_mounting() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let mut nonzero = record();
        nonzero["roll_rad"] = json!(0.1);
        nonzero["pitch_rad"] = json!(0.2);
        for (field, value) in [
            ("version", json!(2)),
            ("driver", json!("lsm6dsv16x")),
            ("sensor_to_body", json!([1.0, 0.0, 0.0, 0.0])),
            ("sensor_to_body", json!([0.0, 0.0, 0.0, 0.0])),
            ("roll_rad", json!(30.1_f64.to_radians())),
            ("pitch_rad", json!(-30.1_f64.to_radians())),
            ("pitch_rad", serde_json::Value::Null),
            ("samples", json!(19)),
            ("samples", json!(-1)),
            ("samples", json!(20.0)),
            ("recorded_at", json!("")),
            ("recorded_at", serde_json::Value::Null),
        ] {
            let mut record = nonzero.clone();
            record[field] = value;
            std::fs::write(&path, record.to_string()).unwrap();
            assert_eq!(load(&path, NOMINAL).sensor_to_body, NOMINAL, "{field}");
        }
        for field in ["samples", "recorded_at"] {
            let mut record = nonzero.clone();
            record.as_object_mut().unwrap().remove(field);
            std::fs::write(&path, record.to_string()).unwrap();
            assert_eq!(
                load(&path, NOMINAL).sensor_to_body,
                NOMINAL,
                "missing {field}"
            );
        }
        for data in [
            String::new(),
            " \r\n".to_owned(),
            "{\"version\":1,".to_owned(),
            "not json".to_owned(),
            record()
                .to_string()
                .replace("\"pitch_rad\":0.0", "\"pitch_rad\":NaN"),
            record()
                .to_string()
                .replace("\"pitch_rad\":0.0", "\"pitch_rad\":1e999"),
            record()
                .to_string()
                .replace("\"sensor_to_body\":[", "\"sensor_to_body\":[NaN,"),
        ] {
            std::fs::write(&path, &data).unwrap();
            assert_eq!(load(&path, NOMINAL).sensor_to_body, NOMINAL, "{data:?}");
        }
    }

    #[test]
    fn unreadable_reference_preserves_nominal_mounting() {
        let directory = tempfile::tempdir().unwrap();
        assert_eq!(load(directory.path(), NOMINAL).sensor_to_body, NOMINAL);
    }

    fn acceleration_record(mean_g: f64, excess_g: f64) -> Value {
        json!({
            "mean_g": mean_g,
            "excess_g": excess_g,
            "recorded_at": "2026-12-01T12:00:00Z",
            "samples": 75
        })
    }

    #[test]
    fn acceleration_and_tilt_share_one_file_and_apply_independently() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let mut value = record();
        value["roll_rad"] = json!(0.1);
        value["pitch_rad"] = json!(0.2);
        std::fs::write(&path, value.to_string()).unwrap();
        let mount = load(&path, NOMINAL).sensor_to_body;
        assert_ne!(mount, NOMINAL);

        value["acceleration"] = acceleration_record(1.114, 0.114);
        std::fs::write(&path, value.to_string()).unwrap();
        let calibrated = load(&path, NOMINAL);
        assert_eq!(calibrated.sensor_to_body, mount);
        assert!((1.114 * calibrated.accel_scale - 1.0).abs() < 1e-12);
        assert!(2.0 * calibrated.accel_scale > 1.2);

        value["sensor_to_body"] = json!([1.0, 0.0, 0.0, 0.0]);
        std::fs::write(&path, value.to_string()).unwrap();
        let different_mount = load(&path, NOMINAL);
        assert_eq!(different_mount.sensor_to_body, NOMINAL);
        assert_eq!(different_mount.accel_scale, calibrated.accel_scale);

        value["tilt_recorded"] = json!(false);
        std::fs::write(&path, value.to_string()).unwrap();
        let acceleration_only = load(&path, [1.0, 0.0, 0.0, 0.0]);
        assert_eq!(acceleration_only.sensor_to_body, [1.0, 0.0, 0.0, 0.0]);
        assert_eq!(acceleration_only.accel_scale, calibrated.accel_scale);
    }

    #[test]
    fn invalid_or_low_acceleration_reference_keeps_unity_scale() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let mut value = record();
        value["roll_rad"] = json!(0.1);
        std::fs::write(&path, value.to_string()).unwrap();
        let mount = load(&path, NOMINAL).sensor_to_body;
        for acceleration in [
            acceleration_record(0.95, 0.0),
            acceleration_record(0.95, -0.05),
            acceleration_record(1.114, 0.0),
            acceleration_record(1.4, 0.4),
            Value::Null,
            json!({ "mean_g": 1.05, "excess_g": 0.05 }),
        ] {
            value["acceleration"] = acceleration;
            std::fs::write(&path, value.to_string()).unwrap();
            let calibration = load(&path, NOMINAL);
            assert_eq!(calibration.sensor_to_body, mount);
            assert_eq!(calibration.accel_scale, 1.0);
        }
    }
}
