"""Record stationary BNO085 tilt and acceleration from the existing sensor worker."""
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
import tomllib

from board_sensors import BoardSensors


CALIBRATION_PATH = Path("/var/lib/robot/imu-calibration/offset.json")
CONFIG_PATH = Path("/etc/robot/robotd.toml")
SAMPLE_SECONDS = 2.0
MIN_SAMPLES = 20
MAX_ANGLE = math.radians(30)
MAX_SPREAD = math.radians(1)
MAX_ACCEL_SPREAD_G = 0.03
MIN_MEAN_G, MAX_MEAN_G = 0.8, 1.25
_LOCK = threading.Lock()
_H = math.sqrt(0.5)
# Same sensor-to-body rotations as robotd-params/src/imu_mount.rs, scalar first.
MOUNTINGS = {
    "driver_default": [_H, 0, -_H, 0],
    "x_forward_y_left_z_up": [1, 0, 0, 0],
    "x_forward_y_right_z_down": [0, 1, 0, 0],
    "x_forward_y_up_z_right": [_H, _H, 0, 0],
    "x_forward_y_down_z_left": [_H, -_H, 0, 0],
    "x_back_y_left_z_down": [0, 0, 1, 0],
    "x_back_y_right_z_up": [0, 0, 0, 1],
    "x_back_y_up_z_left": [0, 0, _H, _H],
    "x_back_y_down_z_right": [0, 0, _H, -_H],
    "x_left_y_forward_z_down": [0, _H, _H, 0],
    "x_left_y_back_z_up": [_H, 0, 0, _H],
    "x_left_y_up_z_forward": [0.5, 0.5, 0.5, 0.5],
    "x_left_y_down_z_back": [0.5, -0.5, -0.5, 0.5],
    "x_right_y_forward_z_up": [_H, 0, 0, -_H],
    "x_right_y_back_z_down": [0, _H, -_H, 0],
    "x_right_y_up_z_back": [0.5, 0.5, -0.5, -0.5],
    "x_right_y_down_z_forward": [0.5, -0.5, 0.5, -0.5],
    "x_up_y_forward_z_left": [0.5, -0.5, -0.5, -0.5],
    "x_up_y_back_z_right": [0.5, 0.5, -0.5, 0.5],
    "x_up_y_left_z_back": [_H, 0, -_H, 0],
    "x_up_y_right_z_forward": [0, _H, 0, _H],
    "x_down_y_forward_z_right": [0.5, 0.5, 0.5, -0.5],
    "x_down_y_back_z_left": [0.5, -0.5, 0.5, 0.5],
    "x_down_y_left_z_forward": [_H, 0, _H, 0],
    "x_down_y_right_z_back": [0, _H, 0, -_H],
}


class CalibrationError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def nominal_mounting(service):
    if not isinstance(service, BoardSensors) or service.demo or service.backend != "bno085":
        raise CalibrationError("仅支持 --board-hardware 的 BNO085 实机采样", 503)
    try:
        with CONFIG_PATH.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    imu = config.get("imu", {})
    platform = config.get("platform", {})
    if not isinstance(imu, dict) or not isinstance(platform, dict):
        raise CalibrationError("robotd 的 IMU/platform 配置无效", 503)
    if (platform.get("variant", "open_microduck") != "open_microduck"
            or imu.get("driver", "bno085") != "bno085"
            or imu.get("bus", "/dev/i2c-3") != "/dev/i2c-3"
            or imu.get("address", 0x4B) != 0x4B):
        raise CalibrationError("robotd 必须使用 BNO085 /dev/i2c-3 / 0x4B 才能记录此标定", 503)
    label = imu.get("mounting", "driver_default")
    if not isinstance(label, str) or label not in MOUNTINGS:
        raise CalibrationError("robotd 的 IMU mounting 配置无效", 503)
    return list(MOUNTINGS[label])


def multiply(q, r):
    w, x, y, z = q
    a, b, c, d = r
    return [w*a-x*b-y*c-z*d, w*b+x*a+y*d-z*c,
            w*c-x*d+y*a+z*b, w*d+x*c-y*b+z*a]


def finite_vector(value, length, name):
    if (not isinstance(value, (list, tuple)) or len(value) != length
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                   for v in value)):
        raise CalibrationError(f"{name} 数据无效")
    return value


def angles(gravity):
    x, y, z = gravity
    return math.atan2(-y, -z), math.atan2(x, math.hypot(y, z))


def live_frame(service):
    frame = service.get_status()
    if (frame.get("backend") != "bno085" or frame.get("mode") != "live"
            or frame.get("status") != "live" or not frame.get("live")):
        raise CalibrationError("BNO085 尚未提供有效实机数据")
    return frame


def fresh_age(age):
    return type(age) in (int, float) and 0 <= age <= 100


def check_stationary_gyro(frame):
    gyro = finite_vector(frame.get("gyro_dps"), 3, "角速度")
    if math.hypot(*gyro) > 3:
        raise CalibrationError("机器人仍在运动：角速度超过 3°/s，未保存标定")


def raw_gravity(frame, mounting):
    x, y, z, w = finite_vector(frame.get("quaternion_xyzw"), 4, "姿态四元数")
    norm = math.hypot(w, x, y, z)
    if not 0.5 < norm < 1.5:
        raise CalibrationError("BNO085 姿态四元数长度无效")
    # Always use uncompensated sensor data; an existing offset is never applied here.
    body = multiply([w/norm, x/norm, y/norm, z/norm],
                    [mounting[0], -mounting[1], -mounting[2], -mounting[3]])
    w, x, y, z = body
    return [2*(w*y-x*z), -2*(y*z+w*x), 2*(x*x+y*y)-1]


def live_tilt(service, frame):
    if frame.get("status") != "live" or not fresh_age(frame.get("age_ms")):
        return None
    try:
        roll, pitch = angles(raw_gravity(frame, nominal_mounting(service)))
    except (OSError, ValueError):
        return None
    return {"roll_rad": roll, "pitch_rad": pitch}


def sample(service, mounting):
    frame = live_frame(service)
    if not fresh_age(frame.get("age_ms")):
        raise CalibrationError("BNO085 数据超过 100 ms，未保存标定")
    count = frame.get("sample_count")
    if type(count) is not int or count < 0:
        raise CalibrationError("BNO085 sample_count 无效")
    check_stationary_gyro(frame)
    gravity = raw_gravity(frame, mounting)
    roll, pitch = angles(gravity)
    if abs(roll) > MAX_ANGLE or abs(pitch) > MAX_ANGLE:
        raise CalibrationError("横滚或俯仰超过 30°，请检查机器人摆放与 IMU 安装方向")
    return count, gravity, roll, pitch


def collect(service, mounting):
    previous, _, _, _ = sample(service, mounting)
    started = time.monotonic()
    gravities, rolls, pitches = [], [], []
    while time.monotonic() - started < SAMPLE_SECONDS:
        time.sleep(0.02)
        count, gravity, roll, pitch = sample(service, mounting)
        if count < previous:
            raise CalibrationError("采样中 BNO085 重新启动，未保存标定")
        if count == previous:
            continue
        previous = count
        gravities.append(gravity)
        rolls.append(roll)
        pitches.append(pitch)
        if max(rolls) - min(rolls) > MAX_SPREAD or max(pitches) - min(pitches) > MAX_SPREAD:
            raise CalibrationError("采样时姿态变化超过 1°，请保持静止后重试")
    if len(gravities) < MIN_SAMPLES:
        raise CalibrationError("2 秒内不足 20 帧新姿态数据，未保存标定")
    mean = [sum(g[i] for g in gravities) / len(gravities) for i in range(3)]
    roll, pitch = angles(mean)
    return {"version": 1, "driver": "bno085", "sensor_to_body": mounting,
            "roll_rad": roll, "pitch_rad": pitch,
            "recorded_at": datetime.now(timezone.utc).isoformat(), "samples": len(gravities)}


def acceleration_sample(service):
    frame = live_frame(service)
    accel = finite_vector(frame.get("accel_g"), 3, "加速度")
    if not fresh_age(frame.get("accel_age_ms")) or not fresh_age(frame.get("gyro_age_ms")):
        raise CalibrationError("BNO085 加速度或角速度数据超过 100 ms，未保存标定")
    count = frame.get("accel_sample_count")
    if type(count) is not int or count < 1:
        raise CalibrationError("BNO085 加速度采样计数无效")
    check_stationary_gyro(frame)
    return count, accel


def collect_acceleration(service):
    previous, reference = acceleration_sample(service)
    started = time.monotonic()
    norms = []
    while time.monotonic() - started < SAMPLE_SECONDS:
        time.sleep(0.02)
        count, accel = acceleration_sample(service)
        if count < previous:
            raise CalibrationError("采样中 BNO085 重新启动，未保存标定")
        if count == previous:
            continue
        previous = count
        if math.dist(accel, reference) > MAX_ACCEL_SPREAD_G:
            raise CalibrationError("采样时加速度变化超过 0.03g，请保持静止后重试")
        norms.append(math.hypot(*accel))
    if len(norms) < MIN_SAMPLES:
        raise CalibrationError("2 秒内不足 20 帧新加速度数据，未保存标定")
    mean = math.fsum(norms) / len(norms)
    if not MIN_MEAN_G <= mean <= MAX_MEAN_G:
        raise CalibrationError("静止加速度平均模长超出 0.8–1.25g，未保存标定")
    return {"mean_g": mean, "excess_g": max(0.0, mean - 1),
            "recorded_at": datetime.now(timezone.utc).isoformat(), "samples": len(norms)}


def valid_record_info(record):
    return (type(record.get("samples")) is int and record["samples"] >= MIN_SAMPLES
            and isinstance(record.get("recorded_at"), str) and bool(record["recorded_at"]))


def validate_tilt(result):
    mount = finite_vector(result.get("sensor_to_body"), 4, "已有安装方向")
    if abs(math.hypot(*mount) - 1) > 1e-6:
        raise CalibrationError("已有 IMU 标定安装四元数无效", 500)
    roll, pitch = finite_vector([result.get("roll_rad"), result.get("pitch_rad")], 2, "已有标定角度")
    if abs(roll) > MAX_ANGLE or abs(pitch) > MAX_ANGLE:
        raise CalibrationError("已有 IMU 标定角度超出范围", 500)
    if not valid_record_info(result) or type(result.get("tilt_recorded", True)) is not bool:
        raise CalibrationError("已有 IMU 标定记录信息无效", 500)


def validate_acceleration(record):
    if not isinstance(record, dict) or not valid_record_info(record):
        raise CalibrationError("已有 IMU 加速度标定记录信息无效", 500)
    mean, excess = finite_vector([record.get("mean_g"), record.get("excess_g")], 2, "已有加速度标定模长")
    if (not MIN_MEAN_G <= mean <= MAX_MEAN_G or not 0.0 <= excess <= 0.25
            or abs(excess - max(0.0, mean - 1)) > 1e-6):
        raise CalibrationError("已有 IMU 加速度标定模长无效", 500)


def read_calibration(errors=None):
    def invalid(message):
        if errors is None:
            raise CalibrationError(message, 500)
        errors.append(message)

    try:
        result = json.loads(CALIBRATION_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, UnicodeDecodeError):
        invalid("已有 IMU 标定文件无法解析，请重新记录")
        return None
    if (not isinstance(result, dict) or type(result.get("version")) is not int
            or result["version"] != 1 or result.get("driver") != "bno085"):
        invalid("已有 IMU 标定文件格式无效，请重新记录")
        return None
    acceleration = result.get("acceleration")
    if acceleration is not None:
        try:
            validate_acceleration(acceleration)
        except (CalibrationError, OverflowError) as error:
            invalid(f"已有加速度标定无效，请重新记录（{error}）")
            result.pop("acceleration")
            acceleration = None
    try:
        validate_tilt(result)
    except (CalibrationError, OverflowError) as error:
        invalid(f"已有姿态标定无效，请重新记录（{error}）")
        return None if acceleration is None else {"tilt_recorded": False, "acceleration": acceleration}
    return result


def write_calibration(value):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=CALIBRATION_PATH.parent, prefix=".offset-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o644)
            json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, CALIBRATION_PATH)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def calibrate(service, kind="tilt"):
    if not _LOCK.acquire(blocking=False):
        raise CalibrationError("正在采集 IMU 标定，请等待完成")
    try:
        mounting = nominal_mounting(service)
        value = read_calibration(errors=[]) or {}
        if kind == "acceleration":
            acceleration = collect_acceleration(service)
            if "sensor_to_body" not in value:
                value.update({"version": 1, "driver": "bno085", "sensor_to_body": mounting,
                              "roll_rad": 0.0, "pitch_rad": 0.0, "tilt_recorded": False,
                              "recorded_at": acceleration["recorded_at"], "samples": acceleration["samples"]})
            value["acceleration"] = acceleration
        else:
            value.update(collect(service, mounting))
            value.pop("tilt_recorded", None)
        # Refuse a configuration change during the sampling window.
        if nominal_mounting(service) != mounting:
            raise CalibrationError("采样中 IMU 安装配置已更改，未保存标定")
        write_calibration(value)
        return value
    finally:
        _LOCK.release()


def status(service):
    result = {"supported": False, "calibration": None}
    errors = []
    mounting = None
    try:
        mounting = nominal_mounting(service)
        result["supported"] = True
    except (CalibrationError, OSError, ValueError) as exc:
        errors.append(str(exc))
    try:
        result["calibration"] = read_calibration(errors=errors)
    except (CalibrationError, OSError, ValueError) as exc:
        errors.append(str(exc))
    recorded = result["calibration"]
    if mounting is not None and recorded is not None and recorded.get("tilt_recorded", True):
        saved = recorded["sensor_to_body"]
        if not any(all(abs(value * sign - expected) <= 1e-6 for value, expected in zip(saved, mounting))
                   for sign in (-1, 1)):
            errors.append("IMU 安装方向已变化，已有姿态标定不再适用，请重新记录")
    if errors:
        result["error"] = "；".join(errors)
    return result
