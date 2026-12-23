import contextlib
import hashlib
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
    def diagnostics(self):
        with patch.object(threading.Thread, "start"):
            diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
        diagnostics._state = ({"policy": "stand", "safety": {}}, time.monotonic())
        return diagnostics

    def test_loop_health_warning_clears_after_healthy_update(self):
        diagnostics = self.diagnostics()
        diagnostics._accept_health({"healthy": False, "reason": "control loop at 44.9 Hz (below 45 Hz)"})
        self.assertEqual(diagnostics.brief_status(True), "控制循环异常")
        self.assertEqual(diagnostics.last_error, "")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            diagnostics.display()
        self.assertIn("44.9 Hz", output.getvalue())
        diagnostics._accept_health({"healthy": True})
        self.assertEqual(diagnostics.brief_status(True), "站立中")

    def test_sustained_loop_health_warning_remains_visible(self):
        diagnostics = self.diagnostics()
        for reason in ("control loop at 44.9 Hz (below 45 Hz)", "control loop stalled: last tick 200 ms ago"):
            diagnostics._accept_health({"healthy": False, "reason": reason})
            self.assertEqual(diagnostics.brief_status(True), "控制循环异常")

    def test_loop_health_updates_preserve_latched_hard_faults(self):
        for fault in ("舵机 ID 22 通信异常", "倾倒保护了", "电机过流保护了", keyboard_control.STANDUP_FAILED):
            with self.subTest(fault=fault):
                diagnostics = self.diagnostics()
                diagnostics.report("hardware fault", summary=fault)
                diagnostics._accept_health({"healthy": False, "reason": "control loop at 44.9 Hz (below 45 Hz)"})
                self.assertEqual(diagnostics.last_error, fault)
                self.assertEqual(diagnostics.brief_status(True), fault)
                diagnostics._accept_health({"healthy": True})
                self.assertEqual(diagnostics.last_error, fault)
                self.assertEqual(diagnostics.brief_status(True), fault)

    def test_mode_switch_waits_for_loaded_mode_and_reports_model(self):
        modes = iter(("walk", "walk", "roller"))
        def reply(method, params):
            if method == "robot.mode":
                return {"mode": next(modes)}
            if method == "robot.subscribe":
                return {"walk": "rollerswalk_v1.0.onnx"}
            return {"accepted": True, "healthy": True}
        call, cancel = Mock(side_effect=reply), Mock()
        output = io.StringIO()
        with patch.object(keyboard_control.time, "sleep"), contextlib.redirect_stdout(output):
            mode, models = keyboard_control.switch_drive_mode(call, cancel)
        self.assertEqual(mode, "roller")
        self.assertEqual(models["walk"], "rollerswalk_v1.0.onnx")
        self.assertEqual(cancel.call_count, 2)
        self.assertEqual([args.args for args in call.call_args_list if args.args[0] == "robot.setMode"],
                         [("robot.setMode", {"mode": "roller"})])
        self.assertIn("等待模型加载", output.getvalue())
        self.assertIn("已切换到轮滑（rollers），ONNX=rollerswalk_v1.0.onnx", output.getvalue())

    def test_mode_switch_rejection_and_model_failure_never_report_success(self):
        for replies, reason in (
            ([{"mode": "roller"}, {"accepted": False, "reason": "busy"}], "busy"),
            ([{"mode": "walk"}, {"accepted": True},
              {"mode": "walk", "switching": False},
              {"healthy": False, "reason": "policy unavailable: rollerswalk_v1.0.onnx missing"}], "onnx missing"),
        ):
            with self.subTest(reason=reason):
                output = io.StringIO()
                call = Mock(side_effect=replies)
                with contextlib.redirect_stdout(output), self.assertRaisesRegex(RuntimeError, reason):
                    keyboard_control.switch_drive_mode(call, Mock())
                self.assertNotIn("已切换到", output.getvalue())
                self.assertEqual(sum(args.args[0] == "robot.setMode" for args in call.call_args_list), 1)

    def test_mode_switch_ignores_stale_health_until_loading_completes(self):
        modes = iter(({"mode": "walk"}, {"mode": "roller", "switching": True},
                      {"mode": "roller", "switching": False}))
        pending = True
        def reply(method, params):
            nonlocal pending
            if method == "robot.mode":
                result = next(modes)
                pending = result.get("switching", True)
                return result
            if method == "robot.health":
                return {"healthy": False, "reason": "policy unavailable: stale failure"} if pending else {"healthy": True}
            if method == "robot.subscribe":
                return {"walk": "rollerswalk_v1.0.onnx"}
            return {"accepted": True}
        call = Mock(side_effect=reply)
        with patch.object(keyboard_control.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            mode, _ = keyboard_control.switch_drive_mode(call, Mock())
        self.assertEqual(mode, "roller")
        self.assertEqual(sum(args.args[0] == "robot.health" for args in call.call_args_list), 1)

    def test_mode_switch_timeout_is_unconfirmed_without_retry(self):
        call = Mock(side_effect=[{"mode": "walk"}, {"accepted": True}])
        with patch.object(keyboard_control.time, "monotonic", side_effect=[0., 21.]):
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(TimeoutError, "未确认"):
                keyboard_control.switch_drive_mode(call, Mock())
        self.assertEqual(call.call_count, 2)

    def test_roller_status_uses_mode_even_when_policy_slot_is_walk(self):
        with patch.object(threading.Thread, "start"):
            diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
        diagnostics.drive_mode = "roller"
        diagnostics._state = ({"policy": "walk", "move": {"applied": [.1, 0., 0.]}}, time.monotonic())
        self.assertEqual(diagnostics.brief_status(True), "轮滑中")
        diagnostics._state[0]["move"]["applied"] = [0., 0., 0.]
        self.assertEqual(diagnostics.brief_status(True), "轮滑待命")
        diagnostics._models = {"stand": "fixed_roller_home"}
        diagnostics._state[0]["policy"] = "standup"
        self.assertIn("固定回位", diagnostics.brief_status(True))
        diagnostics._state[0]["safety"] = {"fall": {"recovery_active": True}}
        self.assertIn("扶正", diagnostics.brief_status(True))
        diagnostics._state[0]["safety"] = {}
        diagnostics._state[0]["policy"] = "stand"
        self.assertEqual(diagnostics.brief_status(True), "轮滑待命")
        self.assertIn("固定角度", diagnostics.model_name("stand"))

    def test_fall_status_displays_tilt_and_ms_without_rounding_the_timer(self):
        with patch.object(threading.Thread, "start"):
            diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock")
        diagnostics._accept_state({
            "policy": "stand",
            "safety": {
                "gravity": [1.0, 0.0, 0.0],
                "fall": {
                    "protection_enabled": True,
                    "gravity_z_threshold": -0.5,
                    "debounce_ms": 200,
                    "elapsed_ms": 20,
                },
            },
        })
        self.assertIn("倾角90.0°", diagnostics.state_status())
        self.assertIn("计时 20/200 ms", diagnostics.state_status())
        messages = [entry[0] for entry in list(diagnostics.messages.queue)]
        self.assertTrue(any("倾角超过 60.0° 开始计时" in entry for entry in messages))
        fall = diagnostics._state[0]["safety"]["fall"]
        fall.update(recovery_active=False, recovery_remaining_s=4.98)
        self.assertIn("锁定倒计时 4.98s", diagnostics.state_status())
        fall.update(recovery_active=True, recovery_remaining_s=7.48)
        self.assertIn("起身剩余 7.48s", diagnostics.state_status())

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
            recorder = object.__new__(keyboard_control.WalkTestLog)
            recorder.record = Mock()
            with self.subTest(message_type=type(message)), patch.object(threading.Thread, "start"):
                diagnostics = keyboard_control.RobotdDiagnostics("/tmp/test-only.sock", on_checksum=recorder.servo_checksum)
            diagnostics._process = Mock(stdout=[json.dumps({"MESSAGE": m, "__REALTIME_TIMESTAMP": "123"})
                                                for m in (message, warning)])
            diagnostics._follow()
            recorder.record.assert_called_once()
            captured = recorder.record.call_args.kwargs
            self.assertEqual(captured["unix_us"], 123)
            self.assertEqual(captured["servos"][0]["id"], 23)
            self.assertEqual(captured["servos"][0]["evidence"], "checksum_header")
            summary = "舵机 ID 23（左膝） 回包校验失败"
            self.assertEqual(diagnostics.last_error, summary)
            self.assertEqual(diagnostics.brief_status(False), summary)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                diagnostics.display()
            self.assertIn("[robotd 故障] " + summary, output.getvalue())
            self.assertIn(frame, output.getvalue())

    def test_motion_log_syncs_first_frame_and_limits_sync_frequency(self):
        recorder = object.__new__(keyboard_control.WalkTestLog)
        recorder.file_lock = threading.Lock()
        for motion in (b"roulade", b"roller"):
            lines = [
                b'{"type":"walk","tick":1}\n',
                b'{"type":"%s","tick":2}\n' % motion,
                b'{"type":"%s","tick":3}\n' % motion,
                b'{"type":"servo_error","tick":4}\n',
                b'{"type":"stream_end"}\n',
            ]
            with self.subTest(motion=motion), tempfile.TemporaryFile() as output:
                recorder.file = output
                with patch.object(time, "monotonic", side_effect=(1.0, 1.2, 1.5)), \
                        patch.object(os, "fdatasync", create=True) as sync:
                    recorder.read(iter(lines))
                    self.assertEqual(sync.call_count, 2)
                    sync.assert_called_with(output.fileno())
                output.seek(0)
                self.assertEqual(output.read(), b"".join(lines))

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
    def test_turn_persists_and_mode_switch_keeps_command_socket_responsive(self):
        self.check_mode_switch_commands(testlog=True)

    def test_failed_model_query_also_keeps_command_socket_responsive(self):
        self.check_mode_switch_commands(model_unavailable=True)

    def test_standup_failure_is_saved_without_walk_frames(self):
        self.check_mode_switch_commands(testlog=True, standup_failed=True)

    def test_second_fall_after_idle_stand_does_not_request_relax(self):
        self.check_mode_switch_commands(repeat_fall=True)

    def check_mode_switch_commands(self, model_unavailable=False, testlog=False, standup_failed=False,
                                   repeat_fall=False):
        import pty

        commands = []
        motions = []
        stopped = threading.Event()
        connections = []
        workers = []
        robot = {"mode": "walk", "policy": "held"}

        def serve(connection):
            def reply(message):
                connection.sendall((json.dumps(message) + "\n").encode())

            try:
                with connection:
                    # Like robotd, a state write and command reads share this loop. Small buffers
                    # expose an undrained subscription promptly, without a robot or a long soak.
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                    connection.settimeout(2.)
                    buffer = b""
                    subscribed = False
                    next_state = 0.
                    while not stopped.is_set():
                        if subscribed and time.monotonic() >= next_state:
                            reply({"jsonrpc": "2.0", "method": "robot.state", "params": {
                                "policy": robot["policy"], "safety": robot.get("safety", {}),
                                "move": {"applied": [0., 0., 0.]},
                                "padding": " " * 16384,
                            }})
                            next_state = time.monotonic() + .02
                        if b"\n" not in buffer:
                            if not select.select([connection], [], [], .01)[0]:
                                continue
                            chunk = connection.recv(65536)
                            if not chunk:
                                return
                            buffer += chunk
                        if b"\n" not in buffer:
                            continue
                        line, buffer = buffer.split(b"\n", 1)
                        request = json.loads(line)
                        method = request["method"]
                        if method == "robot.move":
                            commands.append((time.monotonic(), request["params"]))
                        if method in ("robot.do", "robot.stop", "robot.relax"):
                            motions.append((method, request["params"]))
                        if "id" not in request:
                            continue
                        if method == "robot.testlog.subscribe":
                            streams = ["walk", "standup"] if standup_failed else ["walk", "standup", "roulade"]
                            reply({"jsonrpc": "2.0", "id": request["id"],
                                   "result": {"type": "robotd", "schema": 1, "streams": streams}})
                            if not standup_failed:
                                reply({"type": "walk", "marker": "PRIVATE_WALK_FRAME"})
                                reply({"type": "roulade", "tick": 51})
                            connection.settimeout(None)
                            if not connection.recv(1):
                                connection.sendall(b'{"type":"stream_end"}\n')
                            return
                        result = {"accepted": True}
                        if method == "robot.health":
                            result.update(healthy=True, imu={"ready": True})
                        if method == "robot.subscribe":
                            subscribed = True
                            result.update(stand="test-stand.onnx", walk="rollerswalk_v1.0.onnx" if robot["mode"] == "roller" else "walk.onnx")
                            if model_unavailable and robot["mode"] == "roller":
                                result["unavailable"] = "policy unavailable: model query failed"
                        if method == "robot.setMode":
                            robot.update(mode=request["params"]["mode"], policy="walk")
                        if method == "robot.mode":
                            result = {"mode": robot["mode"], "switching": False}
                        reply({"jsonrpc": "2.0", "id": request["id"], "result": result})
                        if method == "robot.enable":
                            for policy in ("standup", "protection" if standup_failed else "stand"):
                                robot["policy"] = policy
                                state = {"policy": policy, "safety": {}, "move": {"applied": [0., 0., 0.]}}
                                if policy == "protection":
                                    state["safety"]["fall"] = {"recovery_failed": True}
                                reply({"jsonrpc": "2.0", "method": "robot.state", "params": state})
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
                [sys.executable, str(keyboard_control.__file__), "--socket", path,
                 *(["--testlog"] if testlog else [])],
                stdin=slave, stdout=slave, stderr=slave, env={**os.environ, "HOME": temp},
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

            def finish_recording():
                os.write(master, b"\x1b")
                process.wait(timeout=5)
                self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
                if not testlog:
                    return []
                logs = list((Path(temp) / "log").glob("walk-testlog-*.jsonl"))
                self.assertEqual(len(logs), 1)
                records = [json.loads(line) for line in logs[0].read_text().splitlines()]
                self.assertEqual(records[-1]["type"], "session_end")
                return records

            try:
                wait_for(lambda: b"VTHETA=" in output)
                os.write(master, b"\n")
                if standup_failed:
                    wait_for(lambda: "起身失败".encode() in output)
                    self.assertIn("X 前翻滚不会写入".encode(), output)
                    time.sleep(.1)  # Enter recovery flushes keys before returning to the main loop.
                    records = finish_recording()
                    self.assertFalse(any(r["type"] == "walk" for r in records))
                    failure = next(r for r in records if r.get("phase") == "failed")
                    self.assertEqual(failure["stage"], "wait_for_completion")
                    self.assertTrue(failure["state"]["safety"]["fall"]["recovery_failed"])
                    return
                wait_for(lambda: "起身完成".encode() in output)
                # The first move frame confirms that the terminal input flush finished.
                wait_for(lambda: bool(commands))
                if repeat_fall:
                    identity = f"PID={process.pid} SHA256={hashlib.sha256(SCRIPT.read_bytes()).hexdigest()[:12]}"
                    self.assertIn(identity.encode(), output)
                    output.clear()
                    os.write(master, b"l")
                    wait_for(lambda: identity.encode() in output)
                    self.assertIn(str(SCRIPT.resolve()).encode(), output)
                    # Old clients retained the first fall's timer across stationary stand.
                    # Mirror a 2.44 s recovery followed by 4.62 s upright, then fall again.
                    fallen = {"fallen": True, "fall": {"recovery_active": True, "recovery_remaining_s": 4.98,
                              "protection_enabled": True, "debounce_ms": 200, "elapsed_ms": 200}}
                    robot.update(policy="standup", safety=fallen)
                    wait_for(lambda: "起身剩余 4.98s".encode() in output)
                    first = time.monotonic()
                    wait_for(lambda: time.monotonic() - first >= 2.44)
                    robot.update(policy="stand", safety={})
                    wait_for(lambda: time.monotonic() - first >= 7.06, timeout=6.)
                    output.clear()
                    robot.update(policy="standup", safety=fallen)
                    wait_for(lambda: "起身剩余 4.98s".encode() in output)
                    second = time.monotonic()
                    wait_for(lambda: commands[-1][0] > second + .35 or ("robot.relax", {}) in motions)
                    self.assertNotIn(("robot.relax", {}), motions)
                    finish_recording()
                    self.assertIn(("robot.relax", {}), motions)
                    return
                os.write(master, b"q")
                wait_for(lambda: any(c["vyaw"] > 0 for _, c in commands))
                first_turn = next(t for t, c in commands if c["vyaw"] > 0)
                wait_for(lambda: any(t - first_turn > .65 and c["vyaw"] == .1 for t, c in commands))
                os.write(master, b"w")
                wait_for(lambda: any(c["vx"] == .1 and c["vyaw"] == .1 for _, c in commands))
                commands.clear()
                os.write(master, b" ")
                wait_for(lambda: any(all(v == 0 for v in c.values()) for _, c in commands))
                if testlog:
                    motions.clear()
                    os.write(master, b"Nn ")
                    wait_for(lambda: len(motions) >= 2)
                    os.write(master, b"Uu ")
                    wait_for(lambda: len(motions) >= 4)
                    self.assertEqual(motions, [
                        ("robot.do", {"skill": "handstand"}), ("robot.stop", {}),
                        ("robot.do", {"skill": "hop_stable"}), ("robot.stop", {}),
                    ])
                hold_started = time.monotonic()
                while time.monotonic() - hold_started < 3.2:
                    os.write(master, b"m")
                    pause_until = time.monotonic() + .1
                    wait_for(lambda: time.monotonic() >= pause_until)
                outcome = "模式切换失败或未确认" if model_unavailable else "已切换到轮滑（rollers），ONNX=rollerswalk_v1.0.onnx"
                wait_for(lambda: outcome.encode() in output)
                # Remain idle long enough for an accidental state stream to fill its buffers.
                pause_until = time.monotonic() + 2.5
                wait_for(lambda: time.monotonic() >= pause_until)
                for key, expected in ((b"w", (.1, 0., 0.)), (b"s", (0., 0., 0.)),
                                      (b"a", (0., .1, 0.)), (b"d", (0., 0., 0.)),
                                      (b"q", (0., 0., .1)), (b"e", (0., 0., 0.)),
                                      (b"waq", (.1, .1, .1)), (b" ", (0., 0., 0.))):
                    commands.clear()
                    output.clear()
                    os.write(master, key)
                    wait_for(lambda: any(tuple(c[axis] for axis in ("vx", "vy", "vyaw")) == expected for _, c in commands))
                    wait_for(lambda: keyboard_control.velocity_status(expected).encode() in output)
                records = finish_recording()
                if testlog:
                    self.assertEqual([r["type"] for r in records if r["type"] != "standup_client"], [
                        "session", "robotd", "walk", "roulade", "stream_end", "session_end",
                    ])
                    self.assertEqual([r["phase"] for r in records if r["type"] == "standup_client"],
                                     ["requested", "health", "models", "request_accepted", "completed"])
                    self.assertNotIn(b"PRIVATE_WALK_FRAME", output)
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
