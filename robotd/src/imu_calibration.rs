//! Persistent BNO085 mounting calibration shared with servo-web.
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

pub(super) fn load_mount(path: &Path, nominal: [f64; 4]) -> [f64; 4] {
    let data = match read_file(path) {
        Ok(data) => data,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return nominal,
        Err(error) => {
            tracing::info!(
                path = %path.display(),
                kind = ?error.kind(),
                "BNO085 calibration ignored, using defaults"
            );
            return nominal;
        }
    };

    match data.get("tilt_recorded") {
        Some(Value::Bool(false)) => nominal,
        None | Some(Value::Bool(true)) => match calibrated_mount(&data, path, nominal) {
            Ok(effective) => effective,
            Err(error) => {
                tracing::info!(path = %path.display(), %error,
                    "BNO085 tilt calibration ignored, using zero offset");
                nominal
            }
        },
        Some(_) => {
            tracing::info!(path = %path.display(), "BNO085 invalid tilt_recorded flag");
            nominal
        }
    }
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
        assert_eq!(load_mount(&path, NOMINAL), NOMINAL);
        std::fs::write(&path, record().to_string()).unwrap();
        assert_eq!(load_mount(&path, NOMINAL), NOMINAL);
        let mut value = record();
        value["sensor_to_body"] = json!(NOMINAL.map(|v| -v));
        std::fs::write(&path, value.to_string()).unwrap();
        assert_eq!(load_mount(&path, NOMINAL), NOMINAL);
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
            assert_eq!(load_mount(&path, NOMINAL), NOMINAL, "{field}");
        }
        for field in ["samples", "recorded_at"] {
            let mut record = nonzero.clone();
            record.as_object_mut().unwrap().remove(field);
            std::fs::write(&path, record.to_string()).unwrap();
            assert_eq!(load_mount(&path, NOMINAL), NOMINAL, "missing {field}");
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
            assert_eq!(load_mount(&path, NOMINAL), NOMINAL, "{data:?}");
        }
    }

    #[test]
    fn unreadable_reference_preserves_nominal_mounting() {
        let directory = tempfile::tempdir().unwrap();
        assert_eq!(load_mount(directory.path(), NOMINAL), NOMINAL);
    }

    #[test]
    fn legacy_acceleration_is_ignored_and_mounting_offset_is_kept() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("offset.json");
        let mut value = record();
        value["roll_rad"] = json!(0.1);
        value["pitch_rad"] = json!(0.2);
        std::fs::write(&path, value.to_string()).unwrap();
        let mount = load_mount(&path, NOMINAL);
        assert_ne!(mount, NOMINAL);

        let old_acceleration = json!({
            "mean_g": 1.25,
            "excess_g": 0.25,
            "recorded_at": "2026-12-01T12:00:00Z",
            "samples": 75,
        });
        for acceleration in [old_acceleration.clone(), json!({ "mean_g": "invalid" })] {
            value["acceleration"] = acceleration;
            std::fs::write(&path, value.to_string()).unwrap();
            assert_eq!(load_mount(&path, NOMINAL), mount);
        }

        let acceleration_only = json!({
            "version": 1,
            "driver": "bno085",
            "tilt_recorded": false,
            "acceleration": old_acceleration,
        });
        std::fs::write(&path, acceleration_only.to_string()).unwrap();
        assert_eq!(load_mount(&path, NOMINAL), NOMINAL);
    }
}
