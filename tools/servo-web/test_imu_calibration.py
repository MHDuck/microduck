"""Synthetic BNO085 samples only; no sensor worker, I²C, robotd or servo connection."""
import contextlib
import json
import math
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from board_sensors import BoardSensors
import imu_calibration as calibration
import server


def quaternion(roll=0, pitch=0, yaw=0):
    r, p, y = [math.radians(degrees) / 2 for degrees in (roll, pitch, yaw)]
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return [cr*cp*cy+sr*sp*sy, sr*cp*cy-cr*sp*sy,
            cr*sp*cy+sr*cp*sy, cr*cp*sy-sr*sp*cy]


def frame(count, roll=4, pitch=-7, yaw=0, mounting=None, **overrides):
    body = quaternion(roll, pitch, yaw)
    raw = calibration.multiply(body, mounting or calibration.MOUNTINGS["driver_default"])
    value = {"backend": "bno085", "mode": "live", "status": "live", "live": True,
             "age_ms": 10, "sample_count": count, "gyro_dps": [0, 0, 0],
             "quaternion_xyzw": raw[1:] + raw[:1]}
    value.update(overrides)
    return value


def acceleration_frame(count, accel=(0, 0, 1.114), **overrides):
    fields = {"accel_g": accel, "accel_age_ms": 10, "gyro_age_ms": 5, "accel_sample_count": count}
    return frame(1, **{**fields, **overrides})


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.path = self.tmp / "offset.json"
        self.config = self.tmp / "robotd.toml"
        self.config.write_text('[imu]\ndriver="bno085"\n', encoding="utf-8")
        self.now = 0.0

        def sleep(seconds):
            self.now += seconds

        stack.enter_context(patch.multiple(calibration, CALIBRATION_PATH=self.path,
                                          CONFIG_PATH=self.config, _LOCK=threading.Lock(),
                                          time=SimpleNamespace(monotonic=lambda: self.now, sleep=sleep)))
        self.service = BoardSensors()
        self.service.get_status = Mock(side_effect=lambda: frame(int(self.now * 50)))
        self.old = {"version": 1, "driver": "bno085", "sensor_to_body": calibration.MOUNTINGS["driver_default"],
                    "roll_rad": 0.1, "pitch_rad": 0.2, "recorded_at": "2026-11-04T00:00:00+00:00", "samples": 50}
        self.path.write_text(json.dumps(self.old), encoding="utf-8")
        self.old_bytes = self.path.read_bytes()

    def assert_unchanged(self):
        self.assertEqual(self.path.read_bytes(), self.old_bytes)
        self.assertFalse(list(self.tmp.glob(".offset-*.tmp")))

    def test_collect_raw_mounting_and_ignore_yaw(self):
        self.service.get_status.side_effect = lambda: frame(int(self.now * 50), yaw=self.now * 70)
        value = calibration.calibrate(self.service)
        self.assertAlmostEqual(value["roll_rad"], math.radians(4), places=12)
        self.assertAlmostEqual(value["pitch_rad"], math.radians(-7), places=12)
        self.assertGreaterEqual(value["samples"], 20)
        self.assertEqual(calibration.read_calibration(), value)
        self.assertFalse(self.service.threads)

    def test_repeated_recording_does_not_accumulate_existing_offset(self):
        first = calibration.calibrate(self.service)
        second = calibration.calibrate(self.service)
        for name in ("roll_rad", "pitch_rad"):
            self.assertAlmostEqual(first[name], second[name], places=12)
        self.assertEqual(first["sensor_to_body"], second["sensor_to_body"])

    def test_all_named_mountings_map_sensor_axes_correctly(self):
        directions = {"forward": [1, 0, 0], "back": [-1, 0, 0], "left": [0, 1, 0],
                      "right": [0, -1, 0], "up": [0, 0, 1], "down": [0, 0, -1]}
        self.assertEqual(len(calibration.MOUNTINGS), 25)
        for label, mount in calibration.MOUNTINGS.items():
            if label == "driver_default":
                continue
            for axis, direction in enumerate(label.split("_")[1::2]):
                vector = [0, 0, 0, 0]
                vector[axis + 1] = 1
                actual = calibration.multiply(calibration.multiply(mount, vector), [mount[0], *[-v for v in mount[1:]]])[1:]
                for got, expected in zip(actual, directions[direction]):
                    self.assertAlmostEqual(got, expected, msg=label)
            self.config.write_text(f'[imu]\nmounting="{label}"\n', encoding="utf-8")
            self.assertEqual(calibration.nominal_mounting(self.service), mount)
            self.service.get_status.side_effect = lambda m=mount: frame(int(self.now * 50), mounting=m)
            _, _, roll, pitch = calibration.sample(self.service, mount)
            self.assertAlmostEqual(roll, math.radians(4))
            self.assertAlmostEqual(pitch, math.radians(-7))

    def test_stationary_duplicate_frames_are_skipped(self):
        self.service.get_status.side_effect = lambda: frame(int(self.now * 20))
        result = calibration.calibrate(self.service)
        self.assertGreaterEqual(result["samples"], 20)
        self.assertLess(result["samples"], self.service.get_status.call_count - 1)

    def test_insufficient_new_samples_preserves_old_file(self):
        self.service.get_status.side_effect = lambda: frame(1)
        with self.assertRaisesRegex(calibration.CalibrationError, "不足 20"):
            calibration.calibrate(self.service)
        self.assert_unchanged()

    def test_jitter_preserves_old_file(self):
        self.service.get_status.side_effect = lambda: frame(int(self.now * 50), roll=4 if self.now < 0.5 else 5.1)
        with self.assertRaisesRegex(calibration.CalibrationError, "超过 1°"):
            calibration.calibrate(self.service)
        self.assert_unchanged()

    def test_bad_samples_preserve_old_file(self):
        cases = [({"age_ms": 101}, "100 ms"), ({"gyro_dps": [0, 3.01, 0]}, "3°/s"),
                 ({"quaternion_xyzw": [0, 0, 0, 0]}, "四元数"),
                 ({"gyro_dps": [math.nan, 0, 0]}, "无效"), ({"mode": "demo"}, "实机")]
        for values, error in cases:
            with self.subTest(values=values):
                self.service.get_status.side_effect = lambda v=values: frame(1, **v)
                with self.assertRaisesRegex(calibration.CalibrationError, error):
                    calibration.calibrate(self.service)
                self.assert_unchanged()

    def test_excess_tilt_and_sensor_restart_preserve_old_file(self):
        self.service.get_status.side_effect = lambda: frame(1, roll=31)
        with self.assertRaisesRegex(calibration.CalibrationError, "30°"):
            calibration.calibrate(self.service)
        self.service.get_status.side_effect = [frame(20), frame(1)]
        with self.assertRaisesRegex(calibration.CalibrationError, "重新启动"):
            calibration.calibrate(self.service)
        self.assert_unchanged()

    def test_atomic_write_failure_preserves_old_file(self):
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation), patch.object(calibration.os, operation, side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    calibration.calibrate(self.service)
            self.assert_unchanged()

    def test_busy_nonhardware_and_wrong_robot_config_are_rejected(self):
        calibration._LOCK.acquire()
        try:
            with self.assertRaisesRegex(calibration.CalibrationError, "正在采集"):
                calibration.calibrate(self.service)
        finally:
            calibration._LOCK.release()
        for service in (None, SimpleNamespace(backend="bno085", demo=False)):
            with self.assertRaisesRegex(calibration.CalibrationError, "实机"):
                calibration.calibrate(service)
        for fields in ('driver="lsm6dsv16x"', 'bus="/dev/i2c-4"', 'address=0x4A', 'mounting="nope"'):
            self.config.write_text("[imu]\n" + fields, encoding="utf-8")
            with self.assertRaises(calibration.CalibrationError):
                calibration.calibrate(self.service)
        self.assert_unchanged()

    def test_http_get_and_post_use_only_existing_worker(self):
        with patch.object(server, "IMU_SERVICE", self.service), patch.object(self.service, "start") as start:
            client = TestClient(server.app)
            before = client.get("/api/imu/calibration")
            self.assertEqual(before.json(), {"supported": True, "calibration": self.old})
            response = client.post("/api/imu/calibration", json={}, headers={"Origin": "http://testserver"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn("下次启动", response.json()["message"])
            self.assertEqual(response.json()["calibration"], calibration.read_calibration())
            start.assert_not_called()

    def test_http_refuses_client_angles_cross_origin_and_busy(self):
        with patch.object(server, "IMU_SERVICE", self.service):
            client = TestClient(server.app)
            self.assertEqual(client.post("/api/imu/calibration", json={"pitch_rad": 0}).status_code, 400)
            self.assertEqual(client.post("/api/imu/calibration", json={}, headers={"Origin": "http://elsewhere"}).status_code, 403)
            self.assertEqual(client.post("/api/imu/calibration", content="{}").status_code, 415)
            calibration._LOCK.acquire()
            try:
                self.assertEqual(client.post("/api/imu/calibration", json={}).status_code, 409)
            finally:
                calibration._LOCK.release()
        self.assert_unchanged()

    def test_acceleration_http_records_only_its_new_samples_and_preserves_tilt(self):
        self.service.get_status.side_effect = lambda: acceleration_frame(
            1 + int(self.now * 25), quaternion_xyzw=[0, 0, 0, 0])
        with patch.object(server, "IMU_SERVICE", self.service):
            response = TestClient(server.app).post("/api/imu/calibration", json={"kind": "acceleration"})
        self.assertEqual(response.status_code, 200, response.text)
        value = response.json()["calibration"]
        record = value.pop("acceleration")
        self.assertEqual(value, self.old)
        self.assertAlmostEqual(record["mean_g"], 1.114)
        self.assertAlmostEqual(record["excess_g"], 0.114)
        self.assertGreaterEqual(record["samples"], 20)
        self.assertLess(record["samples"], self.service.get_status.call_count - 1)
        self.assertEqual(calibration.read_calibration()["acceleration"], record)
        self.service.get_status.side_effect = lambda: frame(int(self.now * 50))
        self.assertEqual(calibration.calibrate(self.service)["acceleration"], record)

    def test_acceleration_first_creates_legacy_identity_without_tilt(self):
        self.path.unlink()
        self.service.get_status.side_effect = lambda: acceleration_frame(
            1 + int(self.now * 50), (0, 0, 0.95))
        value = calibration.calibrate(self.service, "acceleration")
        self.assertFalse(value["tilt_recorded"])
        self.assertEqual((value["roll_rad"], value["pitch_rad"]), (0, 0))
        self.assertEqual(value["sensor_to_body"], calibration.MOUNTINGS["driver_default"])
        self.assertAlmostEqual(value["acceleration"]["mean_g"], 0.95)
        self.assertEqual(value["acceleration"]["excess_g"], 0)
        self.service.get_status.side_effect = lambda: frame(int(self.now * 50))
        result = calibration.calibrate(self.service)
        self.assertTrue(result.get("tilt_recorded", True))
        self.assertNotEqual(result["roll_rad"], 0)
        self.assertEqual(result["acceleration"], value["acceleration"])

    def test_acceleration_failures_preserve_previous_file(self):
        cases = [
            (lambda: acceleration_frame(1), "不足 20"),
            (lambda: acceleration_frame(1 + int(self.now * 50), (0.05 if self.now >= 0.1 else 0, 0, 1)), "0.03g"),
            (lambda: acceleration_frame(1 + int(self.now * 50), (0, 0, 1.26)), "0.8–1.25g"),
            (lambda: acceleration_frame(1, accel_age_ms=101), "100 ms"),
            (lambda: acceleration_frame(1, gyro_age_ms=101), "100 ms"),
            (lambda: acceleration_frame(1, gyro_dps=[0, 3.01, 0]), "3°/s"),
        ]
        for sample, message in cases:
            with self.subTest(message=message):
                self.now = 0
                self.service.get_status.side_effect = sample
                with self.assertRaisesRegex(calibration.CalibrationError, message):
                    calibration.calibrate(self.service, "acceleration")
                self.assert_unchanged()

    def test_saved_acceleration_requires_matching_excess_and_provenance(self):
        record = {"mean_g": 1.114, "excess_g": 0.114, "recorded_at": "2026-12-01", "samples": 20}
        for bad in ({"mean_g": 1.3}, {"excess_g": 0.1}, {"samples": 19}, {"recorded_at": ""},
                    {"mean_g": 0.95, "excess_g": -1e-7}, {"mean_g": 1.25, "excess_g": 0.2500001}):
            self.path.write_text(json.dumps({**self.old, "acceleration": {**record, **bad}}), encoding="utf-8")
            with self.assertRaises(calibration.CalibrationError):
                calibration.read_calibration()

    def test_each_button_repairs_unparseable_file(self):
        self.service.get_status.side_effect = lambda: {
            **acceleration_frame(1 + int(self.now * 50)), "sample_count": int(self.now * 50),
        }
        for body in ({}, {"kind": "acceleration"}):
            self.path.write_text('{"version":', encoding="utf-8")
            with patch.object(server, "IMU_SERVICE", self.service):
                client = TestClient(server.app)
                invalid = client.get("/api/imu/calibration").json()
                self.assertIn("无法解析", invalid["error"])
                self.assertIsNone(invalid["calibration"])
                response = client.post("/api/imu/calibration", json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["calibration"], calibration.read_calibration())

    def test_repair_one_record_preserves_the_other_valid_record(self):
        accel = {"mean_g": 1.114, "excess_g": 0.114, "recorded_at": "2026-12-01", "samples": 20}
        self.path.write_text(json.dumps({**self.old, "acceleration": accel, "roll_rad": None}), encoding="utf-8")
        before = calibration.status(self.service)
        self.assertIn("姿态标定无效", before["error"])
        self.assertEqual(before["calibration"], {"tilt_recorded": False, "acceleration": accel})
        self.assertEqual(calibration.calibrate(self.service)["acceleration"], accel)

        self.path.write_text(json.dumps({**self.old, "acceleration": {**accel, "excess_g": 0.1}}), encoding="utf-8")
        before = calibration.status(self.service)
        self.assertIn("加速度标定无效", before["error"])
        self.assertEqual(before["calibration"], self.old)
        self.service.get_status.side_effect = lambda: acceleration_frame(1 + int(self.now * 50))
        updated = calibration.calibrate(self.service, "acceleration")
        self.assertAlmostEqual(updated.pop("acceleration")["excess_g"], 0.114)
        self.assertEqual(updated, self.old)

    def test_board_reports_live_uncompensated_tilt_and_independent_accel_age(self):
        raw = frame(3, roll=42, pitch=-12, gyro_dps=[0, 50, 0])
        self.service._publish("bno085", **raw, updated=9.98, accel_updated=9.93, gyro_updated=9.99)
        with patch("board_sensors.time.monotonic", return_value=10.0):
            sensors = self.service.get_board_status()
        self.assertEqual(sensors["bno085"]["accel_age_ms"], 70)
        self.assertEqual(sensors["bno085"]["gyro_age_ms"], 10)
        self.assertNotIn("accel_updated", sensors["bno085"])
        media = Mock()
        media.get_status.return_value = {}
        with patch.multiple(server, IMU_SERVICE=self.service, BOARD_MEDIA=media), \
                patch.object(self.service, "get_board_status", return_value=sensors):
            client = TestClient(server.app)
            tilt = client.get("/api/board").json()["sensors"]["bno085"]["tilt"]
            self.assertAlmostEqual(tilt["roll_rad"], math.radians(42))
            self.assertAlmostEqual(tilt["pitch_rad"], math.radians(-12))
            sensors["bno085"]["age_ms"] = 101
            self.assertIsNone(client.get("/api/board").json()["sensors"]["bno085"]["tilt"])

    def test_status_accepts_equivalent_mounting_and_rerecords_changed_mounting(self):
        opposite = {**self.old, "sensor_to_body": [-v for v in self.old["sensor_to_body"]]}
        self.path.write_text(json.dumps(opposite), encoding="utf-8")
        self.assertNotIn("error", calibration.status(self.service))
        mounting = calibration.MOUNTINGS["x_forward_y_left_z_up"]
        self.config.write_text('[imu]\nmounting="x_forward_y_left_z_up"\n', encoding="utf-8")
        self.service.get_status.side_effect = lambda: frame(int(self.now * 50), mounting=mounting)
        with patch.object(server, "IMU_SERVICE", self.service):
            client = TestClient(server.app)
            before = client.get("/api/imu/calibration").json()
            self.assertTrue(before["supported"])
            self.assertEqual(before["calibration"], opposite)
            self.assertIn("安装方向已变化", before["error"])
            recorded = client.post("/api/imu/calibration", json={})
            self.assertEqual(recorded.status_code, 200, recorded.text)
            after = client.get("/api/imu/calibration").json()
            self.assertNotIn("error", after)
            self.assertEqual(after["calibration"]["sensor_to_body"], mounting)

    def test_http_errors_leave_previous_calibration_readable(self):
        with patch.object(server, "IMU_SERVICE", None):
            response = TestClient(server.app).post("/api/imu/calibration", json={})
            self.assertEqual(response.status_code, 503)
            self.assertFalse(response.json()["supported"])
        with patch.object(server, "IMU_SERVICE", self.service), patch.object(calibration.os, "replace", side_effect=OSError("write failed")):
            response = TestClient(server.app).post("/api/imu/calibration", json={})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json()["calibration"], self.old)
        self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
