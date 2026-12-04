from collections import deque
import hashlib
from pathlib import Path
from queue import Queue
import stat
import sys
import tarfile
import tempfile
from threading import Event
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from board_client import Board, HERE, KEYBOARD, KEYBOARD_MENU_END, PASSWORD, board_address, servo_archive, validate_onnx
from board_console import ENTER_KEY, TESTLOG_DIR, Console, control_key, diagnostic_keyboard, local_directory


class KeyboardChannel:
    def __init__(self, stop, password_required, status):
        self.stop = stop
        self.sent = []
        self.status = status
        self.output = deque([b"[microduck-", b"sudo]"] if password_required else status)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def set_combine_stderr(self, enabled):
        pass

    def settimeout(self, seconds):
        pass

    def get_pty(self, term, width, height):
        self.pty = term

    def exec_command(self, command):
        self.command = command

    def recv_ready(self):
        return bool(self.output)

    def recv(self, size):
        return self.output.popleft()

    def sendall(self, data):
        self.sent.append(data)
        if data == b"   \n":
            self.output.extend(self.status)
        elif data == ENTER_KEY:
            self.stop.set()

    def exit_status_ready(self):
        return self.sent and self.sent[-1] == b"\x1b"

    def recv_exit_status(self):
        return 0


class BoardConsoleTests(unittest.TestCase):
    def test_addresses_and_control_keys(self):
        self.assertEqual(board_address(" radxa@RADXA.local "), "radxa.local")
        self.assertEqual(board_address("192.168.3.9"), "192.168.3.9")
        with self.assertRaises(ValueError):
            board_address("other@192.168.3.9")
        self.assertEqual(control_key("W", "W", 1), b"w")
        self.assertEqual(control_key("w", "", 0), b"w")
        self.assertEqual(control_key("Return", "\r", 0), b"\n")
        self.assertEqual(control_key("KP_Enter", "\r", 0), b"\n")
        self.assertEqual(control_key("space", " ", 0), b" ")
        self.assertEqual(control_key("Escape", "\x1b", 0), b"\x1b")
        self.assertIsNone(control_key("Up", "", 0))
        self.assertIsNone(control_key("w", "\x17", 4))

    @unittest.skipUnless(sys.platform == "win32", "checks Windows Tk bindings")
    def test_keyboard_input_routes_keys_and_single_commits_only_while_focused(self):
        window = tk.Tk()
        self.addCleanup(window.destroy)
        window.withdraw()
        with tempfile.TemporaryDirectory() as temp, patch("board_console.APP_DATA", Path(temp)):
            console = Console(window)
        console.board = SimpleNamespace(connected=True, host="test-board")
        console.stop, console.keys = Event(), Queue()
        entry = console.keyboard_input
        self.assertEqual(str(entry.cget("state")), "disabled")
        with patch.object(entry, "focus_set") as focus:
            console.focus_keyboard()
            focus.assert_called_once_with()
        self.assertEqual(str(entry.cget("state")), "normal")

        key_tag = window.bindtags()[0]
        self.assertIn("key_press", window.bind_class(key_tag, "<KeyPress>"))
        self.assertEqual(entry.bindtags()[:3], (key_tag, str(entry), entry.winfo_class()))
        self.assertIn("keyboard_blur", entry.bind("<FocusOut>"))
        self.assertTrue(entry.bind("<<Paste>>"))
        self.assertTrue(entry.bind("<<PasteSelection>>"))

        with patch.object(window, "focus_get", return_value=entry):
            for key in (*"wasdqe", "space"):
                event = SimpleNamespace(keysym=key, char="", state=0, widget=entry)
                self.assertEqual(console.key_press(event), "break")
            self.assertEqual([console.keys.get_nowait() for _ in range(7)],
                             [b"w", b"a", b"s", b"d", b"q", b"e", b" "])
            entry.insert(0, "Ｗ")
            entry.insert(0, "wa")
            entry.insert(0, "中文")
            self.assertEqual(console.keys.get_nowait(), b"w")
            self.assertTrue(console.keys.empty())
            self.assertEqual(entry.get(), "")
            self.assertEqual(console.key_receipt.get(), "本机收到 W · 8 次")
            console.append("\r指令 VX=+0.10 VY=+0.00\n")
            self.assertEqual(console.keyboard_status.get(), "板端 指令 VX=+0.10 VY=+0.00")

            unrelated_enter = SimpleNamespace(keysym="Return", char="\r", state=0, widget=console.stop_button)
            self.assertIsNone(console.key_press(unrelated_enter))
            self.assertTrue(console.keys.empty())

            keyboard_enter = SimpleNamespace(keysym="Return", char="\r", state=0, widget=entry)
            self.assertEqual(console.key_press(keyboard_enter), "break")
            self.assertEqual(list(console.keys.queue), [ENTER_KEY])
        console.keyboard_blur(None)
        with patch.object(window, "focus_get", return_value=console.log_view):
            for widget in (entry, console.log_view, console.enter_button):
                event = SimpleNamespace(keysym="w", char="", state=0, widget=widget)
                self.assertIsNone(console.key_press(event))
            entry.insert(0, "Ｗ")
            self.assertEqual(list(console.keys.queue), [b" "])

        escape = SimpleNamespace(keysym="Escape", char="", state=0, widget=console.log_view)
        self.assertEqual(console.key_press(escape), "break")
        self.assertTrue(console.stop.is_set())
        self.assertEqual(str(entry.cget("state")), "disabled")

    def test_pty_password_and_control(self):
        for password_required, status in ((True, ["指令".encode(), b" V", b"X=0.00\r\n"]),
                                          (False, [KEYBOARD_MENU_END.encode() + b"\r\n"])):
            with self.subTest(password_required=password_required, status=status):
                stop, keys = Event(), Queue()
                channel = KeyboardChannel(stop, password_required, status)
                board = Board.__new__(Board)
                transport = SimpleNamespace(open_session=lambda **_: channel)
                board.ssh = SimpleNamespace(get_transport=lambda: transport)
                output = []
                keys.put(b"w")
                board.run("python3 -u keyboard-control.py", sudo=True, log=output.append,
                          timeout=2, keys=keys, stop=stop, ready=lambda: keys.put(ENTER_KEY))
                self.assertEqual(PASSWORD, "   ")
                self.assertEqual(channel.pty, "vt100")
                self.assertIn("stty -echo", channel.command)
                expected = [b"   \n"] if password_required else []
                self.assertEqual(channel.sent, expected + [b"w", b"\n", b"\x1b"])
                self.assertNotIn("microduck-sudo", "".join(output))

    def test_standup_click_waits_for_focus_change_and_uses_current_session(self):
        console = Console.__new__(Console)
        console.window = MagicMock()
        console.keyboard_input = MagicMock()
        console.key_receipt = MagicMock()
        console.key_count = 0
        console.append = MagicMock()
        console.stop = Event()
        console.keys = Queue()
        console.keyboard_ready = False
        console.request_standup()
        console.window.after_idle.assert_not_called()

        console.keyboard_ready = True
        console.keys.put(b"w")
        console.request_standup()
        console.keyboard_input.focus_set.assert_called_once()
        callback, keys = console.window.after_idle.call_args.args
        console.keyboard_blur(None)
        callback(keys)
        self.assertEqual(keys.get_nowait(), b" ")
        self.assertEqual(keys.get_nowait(), b"\n")

        console.keys = Queue()
        callback(keys)
        self.assertTrue(keys.empty())
        self.assertTrue(console.keys.empty())

    def test_start_keyboard_stops_servo_web_before_opening_pty(self):
        board = Board.__new__(Board)
        for state, testlog, expected in (("active", False, ["systemctl stop servo-web.service"]),
                                         ("inactive", True, [])):
            with self.subTest(state=state, testlog=testlog):
                board.run = MagicMock(side_effect=[state] + [""] * (1 + len(expected)))
                keys = Queue()
                board.start_keyboard(lambda _: None, keys, Event(), lambda: None, testlog=testlog)
                commands = [call.args[0] for call in board.run.call_args_list]
                suffix = " --testlog" if testlog else ""
                self.assertEqual(commands[1:], expected + [f"python3 -u {KEYBOARD}{suffix}"])
                self.assertTrue(keys.empty())

    def test_diagnostic_build_uses_keyboard_from_same_repo(self):
        with tempfile.TemporaryDirectory(prefix="轮滑 工具 ") as temp:
            repo = Path(temp).resolve()
            (repo / "build.sh").touch()
            keyboard = repo / "scripts/keyboard-control.py"
            keyboard.parent.mkdir()
            keyboard.touch()
            executable = repo / "tools/board-console/dist/MicroDuck-Board-Console-Master.exe"
            with patch("board_console.sys.frozen", create=True, new=True), \
                    patch("board_console.sys.executable", str(executable)):
                self.assertEqual(local_directory(), repo)
            self.assertEqual(diagnostic_keyboard(repo / TESTLOG_DIR / "robotd"), keyboard)

    def test_save_diagnostic_log_uses_application_directory(self):
        console = Console.__new__(Console)
        console.task = MagicMock()
        with tempfile.TemporaryDirectory(prefix="日志 目录 ") as temp:
            executable = Path(temp) / "MicroDuck-Board-Console-Master.exe"
            for frozen, directory in ((False, HERE), (True, executable.resolve().parent)):
                with self.subTest(frozen=frozen):
                    with patch("board_console.sys.frozen", create=True, new=frozen), \
                            patch("board_console.sys.executable", str(executable)):
                        console.save_testlog()
                    label, action = console.task.call_args.args
                    self.assertEqual(label, "保存诊断日志")
                    console.task.reset_mock()
                    board, log = MagicMock(), MagicMock()
                    destination = directory / "walk-testlog-20261203-090000-123456.jsonl"
                    board.download_testlog.return_value = destination
                    action(board, log)
                    board.download_testlog.assert_called_once_with(directory)
                    log.assert_called_once_with(f"诊断日志已保存至 {destination}\n")

    def test_download_latest_regular_diagnostic_log_without_leaving_partial_files(self):
        board = Board.__new__(Board)
        board.home = "/home/radxa"
        board.sftp = MagicMock()
        sftp = board.sftp.return_value.__enter__.return_value
        content = b'{"type":"session_end"}\n'
        log_name = "walk-testlog-20261203-090101-123456.jsonl"
        sftp.listdir_attr.return_value = [
            SimpleNamespace(filename=log_name, st_mode=stat.S_IFREG, st_size=len(content)),
            SimpleNamespace(filename="walk-testlog-20261203-090100-123456.jsonl", st_mode=stat.S_IFREG),
            SimpleNamespace(filename="walk-testlog-20261203-090102-123456.jsonl", st_mode=stat.S_IFLNK),
            SimpleNamespace(filename="../walk-testlog-20261203-090103-123456.jsonl", st_mode=stat.S_IFREG),
        ]

        with tempfile.TemporaryDirectory(prefix="轮滑 日志 ") as temp:
            directory = Path(temp)
            expected = directory / log_name
            sftp.get.side_effect = lambda remote, local, **options: Path(local).write_bytes(content)
            self.assertEqual(board.download_testlog(directory), expected)
            self.assertEqual(expected.read_bytes(), content)
            sftp.listdir_attr.assert_called_once_with("/home/radxa/log")
            self.assertEqual(sftp.get.call_args.args[0], f"/home/radxa/log/{log_name}")

            sftp.get.side_effect = lambda remote, local, **options: Path(local).write_bytes(b"partial")
            with self.assertRaisesRegex(OSError, "日志长度"):
                board.download_testlog(directory)
            self.assertEqual(expected.read_bytes(), content)
            self.assertEqual(list(directory.iterdir()), [expected])

    def test_download_reports_missing_or_empty_log_directory(self):
        board = Board.__new__(Board)
        board.home = "/home/radxa"
        board.sftp = MagicMock()
        sftp = board.sftp.return_value.__enter__.return_value
        sftp.listdir_attr.side_effect = [FileNotFoundError(), []]
        for message in ("还没有 ~/log", "没有诊断 JSONL"):
            with self.assertRaisesRegex(FileNotFoundError, message):
                board.download_testlog(HERE)
        sftp.get.assert_not_called()

    def test_model_slot_page_keeps_configured_and_loaded_files_distinct(self):
        console = Console.__new__(Console)
        console.model_tree = MagicMock()
        console.model_status = MagicMock()
        console.show_model_slots({
            "mode": "roller",
            "configured_mode": "walk",
            "switching": False,
            "live_error": None,
            "slots": {
                "walk": {"configured": "walk_v2.14.onnx", "state": "inactive"},
                "roller": {"configured": "rollerswalk_v1.4.onnx", "loaded": "rollerswalk_v1.3.onnx"},
                "kick_left": {"source": "disabled", "state": "not_loaded"},
            },
        })
        rows = {call.kwargs["text"]: call.kwargs["values"]
                for call in console.model_tree.insert.call_args_list}
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows["walk"], ("walk_v2.14.onnx", "当前模式未启用"))
        self.assertEqual(rows["roller"], ("rollerswalk_v1.4.onnx", "rollerswalk_v1.3.onnx"))
        self.assertEqual(rows["kick_left"], ("已关闭", "未加载"))
        console.model_status.set.assert_called_once_with("运行模式 轮滑 · 配置模式 步行")

    def test_audio_stop_shuts_down_stdin_without_a_pty_and_checks_exit(self):
        for status in (0, -1):
            with self.subTest(status=status):
                stop = Event()
                stop.set()
                channel = MagicMock()
                channel.__enter__.return_value = channel
                channel.recv_ready.return_value = False
                channel.exit_status_ready.side_effect = lambda: channel.shutdown_write.called
                channel.recv_exit_status.return_value = status
                board = Board.__new__(Board)
                board.ssh = SimpleNamespace(get_transport=lambda: SimpleNamespace(open_session=lambda **_: channel))
                if status == 0:
                    board.test_audio(lambda _: None, stop)
                else:
                    with self.assertRaisesRegex(RuntimeError, "-1"):
                        board.test_audio(lambda _: None, stop)
                channel.shutdown_write.assert_called_once()
                channel.get_pty.assert_not_called()
                channel.sendall.assert_not_called()

    def test_board_power_uses_confirmed_sudo_commands(self):
        console = Console.__new__(Console)
        console.window = None
        console.task = MagicMock()
        console.disconnect = MagicMock()
        with patch("board_console.messagebox.askyesno", return_value=False):
            console.board_power("关机", "poweroff")
            console.task.assert_not_called()
        with patch("board_console.messagebox.askyesno", return_value=True):
            for label, command in (("关机", "poweroff"), ("重启主板", "reboot")):
                console.board_power(label, command)
                _, action, done = console.task.call_args.args
                board = MagicMock()
                log = MagicMock()
                action(board, log)
                board.run.assert_called_once_with(command, sudo=True, log=log, timeout=15)
                done(None)
        self.assertEqual(console.disconnect.call_count, 2)

    def test_daemon_upload_stages_both_payloads_and_sends_their_hashes(self):
        board = Board.__new__(Board)
        board.home = "/home/radxa"
        board.helper = MagicMock()
        sftp = MagicMock()
        sftp.__enter__.return_value = sftp
        board.sftp = MagicMock(return_value=sftp)
        log = MagicMock()

        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        header[16:20] = b"\x03\x00\xb7\x00"
        with tempfile.TemporaryDirectory() as temp:
            files = {name: Path(temp) / name for name in ("robotd", "mediad")}
            for name, path in files.items():
                path.write_bytes(header + name.encode())
            board.replace_daemons(files, log)
            stage = sftp.mkdir.call_args.args[0]
            args = [part for name, path in files.items()
                    for part in (name, hashlib.sha256(path.read_bytes()).hexdigest())]
            board.helper.assert_called_once_with("remote_policy.py", "daemons", stage, *args, log=log, timeout=300)
            for call, (name, path) in zip(sftp.putfo.call_args_list, files.items(), strict=True):
                source, remote = call.args
                self.assertEqual(source.read(), path.read_bytes())
                self.assertEqual(remote, f"{stage}/{name}")
            self.assertEqual(sftp.remove.call_count, 2)
            sftp.rmdir.assert_called_once_with(stage)

            board.sftp.reset_mock()
            files["mediad"].write_bytes(b"Windows executable")
            with self.assertRaisesRegex(ValueError, "Linux ARM64"):
                board.replace_daemons(files, log)
            board.sftp.assert_not_called()

    def test_diagnostic_upload_pairs_binary_and_keyboard_before_install(self):
        board = Board.__new__(Board)
        board.home = "/home/radxa"
        board.helper = MagicMock()
        sftp = MagicMock()
        sftp.__enter__.return_value = sftp
        board.sftp = MagicMock(return_value=sftp)
        log = MagicMock()

        header = bytearray(64)
        header[:7] = b"\x7fELF\x02\x01\x01"
        header[16:20] = b"\x03\x00\xb7\x00"
        with tempfile.TemporaryDirectory() as temp:
            robotd = Path(temp) / "robotd"
            keyboard = Path(temp) / "keyboard-control.py"
            robotd.write_bytes(header)
            keyboard.write_text("# robot.testlog.subscribe --testlog\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Roller"):
                board.replace_daemons({"robotd": robotd}, log, keyboard=keyboard)
            board.sftp.assert_not_called()

            robotd.write_bytes(header + b"roller_feedback")
            with self.assertRaisesRegex(ValueError, "配套键盘脚本"):
                board.replace_daemons({"robotd": robotd}, log)
            board.sftp.assert_not_called()
            board.replace_daemons({"robotd": robotd}, log, keyboard=keyboard)
            stage = sftp.mkdir.call_args.args[0]
            hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (robotd, keyboard)]
            board.helper.assert_called_once_with("remote_policy.py", "diagnostic", stage, *hashes, log=log, timeout=300)
            for call, path in zip(sftp.putfo.call_args_list, (robotd, keyboard), strict=True):
                source, remote = call.args
                self.assertEqual(source.read(), path.read_bytes())
                self.assertEqual(remote, f"{stage}/{path.name}")
            self.assertEqual(sftp.remove.call_count, 2)
            sftp.rmdir.assert_called_once_with(stage)

    def test_delete_home_uses_sudo_and_checks_the_parent(self):
        board = Board.__new__(Board)
        board.home = "/home/radxa"
        board.run = MagicMock()
        sftp = MagicMock()
        sftp.__enter__.return_value = sftp
        sftp.normalize.side_effect = [board.home, "/etc"]
        sftp.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR)
        board.sftp = lambda: sftp
        log = MagicMock()
        board.delete_home("ota-backup 0.10.2", True, log)
        board.run.assert_called_once_with("rm -r -- '/home/radxa/ota-backup 0.10.2'", sudo=True, log=log)
        with self.assertRaisesRegex(RuntimeError, "家目录外"):
            board.delete_home("outside/backup", True, log)
        self.assertEqual(board.run.call_count, 1)

    def test_delete_selection_reuses_protected_paths_and_refreshes_after_failure(self):
        console = Console.__new__(Console)
        console.window = None
        console.job = None
        console.relative = "手动备份"
        console.board = MagicMock(connected=True, home="/home/radxa")
        console.tree = MagicMock()
        console.tree.selection.return_value = ("file", "dir")
        console.files = {
            "file": SimpleNamespace(filename="-new.onnx", st_mode=stat.S_IFREG),
            "dir": SimpleNamespace(filename="旧 文件夹", st_mode=stat.S_IFDIR),
        }
        console.file_root = MagicMock()
        console.task = MagicMock()
        console.refresh = MagicMock()
        log = MagicMock()

        with patch("board_console.messagebox.askyesno", return_value=False):
            console.delete_files()
        console.task.assert_not_called()

        with patch("board_console.messagebox.askyesno", return_value=True) as confirm:
            console.file_root.get.return_value = "policies"
            console.delete_files()
            _, action, _ = console.task.call_args.args
            action(console.board, log)
            console.board.helper.assert_called_once_with("remote_policy.py", "delete", "--",
                                                        "手动备份/-new.onnx", "手动备份/旧 文件夹", log=log)
            self.assertIn("旧 文件夹", confirm.call_args.args[1])

            console.file_root.get.return_value = "home"
            console.delete_files()
            console.board.delete_home.side_effect = [PermissionError("protected"), None]
            _, action, _ = console.task.call_args.args
            with self.assertRaisesRegex(RuntimeError, "1/2"):
                action(console.board, log)
            attempts = [call.args[:2] for call in console.board.delete_home.call_args_list]
            self.assertEqual(attempts, [("手动备份/-new.onnx", False), ("手动备份/旧 文件夹", True)])
            console.task.call_args.kwargs["on_error"](None)
            console.refresh.assert_called_once()

    def test_activating_existing_policy_requires_single_selection(self):
        console = Console.__new__(Console)
        console.window = None
        console.relative = ""
        console.file_root = MagicMock()
        console.file_root.get.return_value = "policies"
        console.task = MagicMock()
        console.selected = lambda: [SimpleNamespace(filename=name, st_mode=stat.S_IFREG)
                                    for name in ("walk.onnx", "stand.onnx")]
        with patch("board_console.messagebox.showinfo") as info:
            console.select_policy()
        console.task.assert_not_called()
        self.assertIn("只选中一个", info.call_args.args[1])

    def test_shipped_models(self):
        for path in sorted((HERE.parents[1] / "policies").glob("*.onnx")):
            with self.subTest(path=path.name):
                data = path.read_bytes()
                self.assertEqual(validate_onnx(data), hashlib.sha256(data).hexdigest())

    def test_servo_archive_uses_shared_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "servo-web.tar.gz"
            digest = servo_archive(HERE.parent / "servo-web", archive)
            self.assertEqual(digest, hashlib.sha256(archive.read_bytes()).hexdigest())
            with tarfile.open(archive) as bundle:
                names = bundle.getnames()
            self.assertIn("server.py", names)
            self.assertIn("cn-mirrors.sh", names)
            self.assertIn("assets/hello_loud.wav", names)
            self.assertFalse(any(name.startswith((".venv/", "calib/", "logs/", "data/")) for name in names))


if __name__ == "__main__":
    unittest.main()
