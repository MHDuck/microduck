import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location("capture_stand", Path(__file__).with_name("capture-stand-calibration.py"))
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)


def state(t):
    return {"t": t, "policy": "stand", "joints": [0.0] * 15, "targets": [0.0] * 15,
            "move": {"requested": [0.0] * 3, "applied": [0.0] * 3},
            "safety": {"fallen": False, "limp": False, "gain": 5, "gravity": [0, 0, -1],
                       "fall": {"imu_ready": True, "imu_fresh": True, "recovery_active": False,
                                "recovery_failed": False}}}


class CalibrationTests(unittest.TestCase):
    def test_unstable_or_invalid_states_are_not_calibration_samples(self):
        self.assertTrue(capture.eligible(state(0)))
        for section, key, value in [(None, "policy", "walk"), ("safety", "fallen", True),
                                    ("fall", "recovery_active", True), ("fall", "imu_ready", False),
                                    ("fall", "imu_fresh", False), ("safety", "gravity", [0, 0, 1]),
                                    ("move", "requested", [0.1, 0, 0]), (None, "joints", [float("nan")] * 15)]:
            row = state(0)
            destination = row if section is None else row[section] if section != "fall" else row["safety"]["fall"]
            destination[key] = value
            self.assertFalse(capture.eligible(row))

    def test_difference_is_in_policy_order_and_mouth_is_excluded(self):
        rows = [state(0), state(3)]
        for row in rows:
            row["joints"][10] = row["targets"][10] = 0.1
            row["joints"][9] = 2.0
        report = capture.calculate(rows, [0.0] * 14, "hash")
        self.assertEqual(len(report["offset_rad"]), 14)
        self.assertEqual(report["offset_rad"][9], -0.1)
        rows[1]["joints"][0] = 0.1
        with self.assertRaises(ValueError):
            capture.calculate(rows, [0.0] * 14, "hash")

    def test_socket_sends_only_hello_and_subscription(self):
        rows = [state(i / 10) for i in range(40)]
        messages = [{"id": 2, "result": {"accepted": True, "stand": "stand.onnx"}}]
        messages += [{"method": "robot.state", "params": row} for row in rows]
        class Stream:
            sent = []
            def sendall(self, data): self.sent.append(json.loads(data))
            def makefile(self, mode): return io.BytesIO(b"".join((json.dumps(m) + "\n").encode() for m in messages))
        with tempfile.TemporaryDirectory() as folder:
            model = Path(folder) / "stand.onnx"
            model.write_bytes(b"model")
            stream = Stream()
            report = capture.capture(stream, model, [0.0] * 14)
        self.assertGreaterEqual(report["duration_s"], 3)
        self.assertEqual([m["method"] for m in stream.sent], ["hello", "robot.subscribe"])


if __name__ == "__main__":
    unittest.main()
