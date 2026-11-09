import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

SCRIPT = Path(__file__).with_name("keyboard-control.py")
SPEC = importlib.util.spec_from_file_location("keyboard_control_diagnostics", SCRIPT)
keyboard_control = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = keyboard_control
SPEC.loader.exec_module(keyboard_control)


class KeyboardControlTests(unittest.TestCase):
    def test_journal_byte_arrays_report_the_missing_servo(self):
        plain = "ERROR robotd: cannot open the bus; waiting error=bus transaction failed: servo 15 did not answer ping"
        colored = "\x1b[31m" + plain + "\x1b[0m"
        messages = [list(colored.encode("utf-8")), "INFO robotd: 状态正常", [255]]
        with patch.object(threading.Thread, "start"):
            diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
        diagnostics._process = Mock(stdout=[json.dumps({"MESSAGE": m}) for m in messages])
        diagnostics._follow()
        self.assertEqual(diagnostics.last_error, "舵机 ID 15 通信异常")
        self.assertEqual(diagnostics.messages.get_nowait(), (plain, True, False))
        self.assertEqual(diagnostics.messages.get_nowait(), ("INFO robotd: 状态正常", False, True))
        self.assertEqual(diagnostics.messages.get_nowait(), ("�", False, True))

    def test_all_axes_increment_reverse_and_clamp_independently(self):
        for axis, positive, negative, limit in ((0, "w", "s", .4), (1, "a", "d", .4), (2, "q", "e", .3)):
            velocity = (0., 0., 0.)
            velocity = keyboard_control.adjust_velocity(velocity, positive)
            self.assertEqual(velocity[axis], .1)
            self.assertEqual(keyboard_control.adjust_velocity(velocity, negative), (0., 0., 0.))
            for _ in range(20):
                velocity = keyboard_control.adjust_velocity(velocity, positive)
            self.assertEqual(velocity[axis], limit)
            for _ in range(20):
                velocity = keyboard_control.adjust_velocity(velocity, negative)
            self.assertEqual(velocity[axis], -limit)
            self.assertTrue(all(v == 0 for i, v in enumerate(velocity) if i != axis))

    def test_speed_labels_and_units(self):
        text = keyboard_control.velocity_status((.1, -.2, .3))
        for expected in ("指令", "VX=+0.10", "VY=-0.20", "VTHETA=+0.30", "m/s", "rad/s"):
            self.assertIn(expected, text)

    def test_errors_show_full_paths_and_all_servo_ids_without_verbose(self):
        with patch.object(threading.Thread, "start"):
            diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
        errors = [
            "policy unavailable: loading /opt/robot/policies/missing.onnx: No such file or directory",
            "policy unavailable: loading /opt/robot/policies/other.onnx: No such file or directory",
            "bus read failed: hls servo sync_read: timeout; servo 22 (knee): timed out; servo 32 (head): checksum error",
            "write reg 40 on 14: timed out",
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            for error in errors:
                diagnostics.report(error)
                diagnostics.display()
                diagnostics.report(error)
                diagnostics.display()
        for error in errors:
            self.assertEqual(output.getvalue().count(error), 1)
        self.assertIn("/opt/robot/policies/missing.onnx", diagnostics.brief_error(errors[0]))
        self.assertEqual(diagnostics.brief_error(errors[2]), "舵机 ID 22（左髋俯仰）, 32（头部偏航） 通信异常")
        self.assertEqual(diagnostics.brief_error(errors[3]), "舵机 ID 14（右踝） 通信异常")
        self.assertEqual(diagnostics.brief_error("hls servo sync_read: timeout"), keyboard_control.BUS_ERROR_UNIDENTIFIED)

    def test_real_checksum_frame_names_left_knee_without_verbose_and_survives_generic_warning(self):
        frame = "read crc: 128, computed crc: 61 data: [255, 255, 23, 17, 0, 0, 238, 7, 0, 0, 94, 4, 79, 35, 0, 0, 0, 49, 8, 152, 128]"
        warning = "WARN robotd: bus read failed error=bus transaction failed: hls servo sync_read: Checksum error; individual diagnostics in progress; no failed servo identified yet consecutive=1"
        for message in (frame, list(frame.encode())):
            with self.subTest(message_type=type(message)), patch.object(threading.Thread, "start"):
                diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
            diagnostics._process = Mock(stdout=[json.dumps({"MESSAGE": m}) for m in (message, warning)])
            diagnostics._follow()
            summary = "舵机 ID 23（左膝） 回包校验失败"
            self.assertEqual(diagnostics.last_error, summary)
            self.assertEqual(diagnostics.brief_status(False), summary)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                diagnostics.display()
            self.assertIn("[robotd 故障] " + summary, output.getvalue())
            self.assertIn(frame, output.getvalue())

    def test_checksum_parser_validates_frame_before_naming_a_servo(self):
        def line(frame):
            return f"read crc: {frame[-1]}, computed crc: {~sum(frame[2:-1]) & 0xff} data: {frame}"

        self.assertEqual(set(keyboard_control.JOINT_IDS), set(keyboard_control.SERVO_NAMES))
        for ident in keyboard_control.JOINT_IDS:
            with self.subTest(ident=ident):
                message = line([255, 255, ident, 2, 0, 0])
                self.assertEqual(keyboard_control.checksum_servo_id(message), ident)
                self.assertIn(keyboard_control.servo_label(ident), keyboard_control.RobotdDiagnostics.brief_error(message))
        for message in (
            "read crc: 0, computed crc: 1 data: [255, 255, 23]",
            "read crc: 0, computed crc: 1 data: [255,,255]",
            line([255, 255, 23, 17, 0, 0]),  # truncated payload
            line([0, 255, 23, 2, 0, 0]),  # invalid header
            line([255, 255, 15, 2, 0, 0]),  # not a configured servo
            line([255, 255, 23, 2, 256, 0]),
            line([255, 255, 23, 2, 0, 230]),  # checksum actually matches
            "read crc: 0, computed crc: 1 data: [255, 255, 23, 2, 0, 0]",
        ):
            with self.subTest(message=message):
                self.assertIsNone(keyboard_control.checksum_servo_id(message))
                self.assertEqual(keyboard_control.RobotdDiagnostics.brief_error(message), keyboard_control.CHECKSUM_ERROR_UNIDENTIFIED)


@unittest.skipUnless(sys.platform == "linux", "PTY keyboard integration requires Linux")
class KeyboardTerminalTests(unittest.TestCase):
    def test_turn_persists_without_repeats_and_space_stops_it(self):
        import pty

        commands = []
        stopped = threading.Event()
        connections = []
        workers = []

        def serve(connection):
            try:
                with connection, connection.makefile("rb") as reader:
                    for line in reader:
                        request = json.loads(line)
                        method = request["method"]
                        if method == "robot.move":
                            commands.append((time.monotonic(), request["params"]))
                        if "id" not in request:
                            continue
                        result = {"accepted": True}
                        if method == "robot.health":
                            result.update(healthy=True, imu={"ready": True})
                        if method == "robot.subscribe":
                            result["stand"] = "test-stand.onnx"
                        connection.sendall((json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n").encode())
                        if method == "robot.enable":
                            for policy in ("standup", "stand"):
                                state = {"policy": policy, "safety": {}, "move": {"applied": [0., 0., 0.]}}
                                connection.sendall((json.dumps({"jsonrpc": "2.0", "method": "robot.state", "params": state}) + "\n").encode())
            except (OSError, ValueError):
                pass

        with tempfile.TemporaryDirectory() as temp, socket.socket(socket.AF_UNIX) as server:
            path = str(Path(temp) / "robotd.sock")
            server.bind(path)
            server.listen()
            server.settimeout(.1)

            def accept():
                while not stopped.is_set():
                    try:
                        connection, _ = server.accept()
                    except socket.timeout:
                        continue
                    connections.append(connection)
                    worker = threading.Thread(target=serve, args=(connection,), daemon=True)
                    workers.append(worker)
                    worker.start()

            listener = threading.Thread(target=accept, daemon=True)
            listener.start()
            master, slave = pty.openpty()
            process = subprocess.Popen(
                [sys.executable, str(keyboard_control.__file__), "--socket", path],
                stdin=slave, stdout=slave, stderr=slave,
            )
            os.close(slave)
            output = bytearray()

            def wait_for(predicate, timeout=4.):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if select.select([master], [], [], .02)[0]:
                        output.extend(os.read(master, 65536))
                    if predicate():
                        return
                self.fail(output.decode(errors="replace"))

            try:
                wait_for(lambda: b"VTHETA=" in output)
                os.write(master, b"\n")
                wait_for(lambda: "起身完成".encode() in output)
                os.write(master, b"q")
                wait_for(lambda: any(c["vyaw"] > 0 for _, c in commands))
                first_turn = next(t for t, c in commands if c["vyaw"] > 0)
                wait_for(lambda: any(t - first_turn > .65 and c["vyaw"] == .1 for t, c in commands))
                os.write(master, b"w")
                wait_for(lambda: any(c["vx"] == .1 and c["vyaw"] == .1 for _, c in commands))
                commands.clear()
                os.write(master, b" ")
                wait_for(lambda: any(all(v == 0 for v in c.values()) for _, c in commands))
                os.write(master, b"\x1b")
                process.wait(timeout=5)
                self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                os.close(master)
                stopped.set()
                listener.join(timeout=1)
                for connection in connections:
                    with contextlib.suppress(OSError):
                        connection.shutdown(socket.SHUT_RDWR)
                for worker in workers:
                    worker.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
