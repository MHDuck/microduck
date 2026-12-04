import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

import remote_audio

if os.name == "posix":
    import remote_policy
    import remote_servo_web


def arm64(data=b""):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:20] = b"\x03\0\xb7\0"
    return bytes(header) + data


@unittest.skipUnless(os.name == "posix", "Board helpers run on Linux")
class MasterUpdates(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(prefix="master-console 机器鸭 "))
        self.root = Path(temporary)
        self.release = self.root / "releases/0.10.7"
        self.current = self.root / "current"
        self.backups = self.root / "backups"
        self.staged = self.root / "staged"
        for directory in (self.release / "bin", self.release / "scripts", self.backups, self.staged):
            directory.mkdir(parents=True)
        self.current.symlink_to(self.release, target_is_directory=True)
        self.binary = self.release / "bin/robotd"
        self.keyboard = self.release / "scripts/keyboard-control.py"
        self.binary.write_bytes(b"old robotd")
        self.keyboard.write_bytes(b"# old keyboard")
        self.keyboard.chmod(0o640)
        self.config = self.root / "robotd.toml"
        self.config.write_text('[bus]\nport = "/dev/ttyS4"\n[imu]\ndriver = "bno085"\n', encoding="utf-8")
        self.uart = SimpleNamespace(is_char_device=lambda: True)
        self.updater = {"component": {"daemon": {"install_dir": str(self.root)}}}
        self.service_calls = []
        self.protected = {self.binary.parent, self.binary, self.keyboard}
        self.enterContext(patch.dict(os.environ, SUDO_UID=str(os.getuid())))
        self.enterContext(patch.multiple(remote_policy, CURRENT=self.current, CONFIG=self.config,
                                        DAEMON_BACKUPS=self.backups, MASTER_DEVICE=self.uart))
        self.enterContext(patch.object(remote_policy, "systemctl", side_effect=self.systemctl))
        self.enterContext(patch.object(remote_policy, "is_immutable", side_effect=self.protected.__contains__))
        self.enterContext(patch.object(remote_policy.subprocess, "run", side_effect=self.chattr))

    def systemctl(self, *args):
        self.service_calls.append(args)
        if args[0] == "show" and "ExecStart" in args:
            unit = args[1].removesuffix(".service")
            return f"{{ path={self.current / 'bin' / unit} ; argv[]=... ; }}"
        self.fail(f"Unexpected systemctl operation: {args}")

    def chattr(self, args, **kwargs):
        program, operation, _separator, target = args
        self.assertEqual(program, "chattr")
        if operation == "-i":
            self.protected.remove(Path(target))
        else:
            self.assertEqual(operation, "+i")
            self.protected.add(Path(target))

    def stage_pair(self, binary=None, keyboard=b"# --testlog\n"):
        binary = arm64(b"roller_feedback") if binary is None else binary
        args = []
        for name, data in (("robotd", binary), (self.keyboard.name, keyboard)):
            (self.staged / name).write_bytes(data)
            args.extend((name, hashlib.sha256(data).hexdigest()))
        return args

    def test_diagnostic_writes_pair_with_backups_and_defers_service_restart(self):
        args = self.stage_pair()
        original_protection = set(self.protected)
        with patch.object(remote_policy, "wait_safe_to_restart") as gate:
            remote_policy.install_daemons(self.staged, args, self.updater, diagnostic=True)
            gate.assert_not_called()
        backup, = self.backups.iterdir()
        self.assertEqual((backup / "robotd").read_bytes(), b"old robotd")
        self.assertEqual((backup / self.keyboard.name).read_bytes(), b"# old keyboard")
        self.assertEqual(self.binary.read_bytes(), arm64(b"roller_feedback"))
        self.assertEqual(self.keyboard.read_bytes(), b"# --testlog\n")
        self.assertEqual(self.keyboard.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.protected, original_protection)
        self.assertEqual(len(self.service_calls), 2)

    def test_diagnostic_second_write_failure_rolls_back_pair_and_protection(self):
        args = self.stage_pair()
        original_protection = set(self.protected)
        atomic_write = remote_policy.atomic_write

        def write(path, data, info, **options):
            atomic_write(path, data, info, **options)
            if path == self.keyboard and data == b"# --testlog\n":
                raise OSError("fixture failure after second rename")

        with patch.object(remote_policy, "atomic_write", side_effect=write):
            with self.assertRaisesRegex(OSError, "已恢复原文件及服务状态"):
                remote_policy.install_daemons(self.staged, args, self.updater, diagnostic=True)
        self.assertEqual(self.binary.read_bytes(), b"old robotd")
        self.assertEqual(self.keyboard.read_bytes(), b"# old keyboard")
        self.assertEqual(self.protected, original_protection)

    def test_invalid_diagnostic_payload_never_changes_either_target(self):
        invalid = ((arm64(), b"# --testlog\n", ValueError),
                   (arm64(b"roller_feedback"), b"# --testlog\ndef", SyntaxError))
        for binary, keyboard, error in invalid:
            with self.subTest(error=error), self.assertRaises(error):
                args = self.stage_pair(binary, keyboard)
                remote_policy.install_daemons(self.staged, args, self.updater, diagnostic=True)
        self.assertEqual(self.binary.read_bytes(), b"old robotd")
        self.assertEqual(self.keyboard.read_bytes(), b"# old keyboard")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_normal_daemon_update_still_restarts_running_services(self):
        def systemctl(*args):
            if "ActiveState" in args:
                return "active" if args[1] in ("robotd.service", "mediad.service") else "inactive"
            if args[0] == "stop":
                self.service_calls.append(args)
                return ""
            return self.systemctl(*args)

        with (patch.object(remote_policy, "systemctl", side_effect=systemctl),
              patch.object(remote_policy, "start_daemon_service") as start,
              patch.object(remote_policy, "wait_safe_to_restart") as gate):
            remote_policy.install_daemons(self.staged, self.stage_pair(arm64())[:2], self.updater)
        self.assertEqual(gate.call_count, 2)
        self.assertEqual([args for args in self.service_calls if args[0] == "stop"],
                         [("stop", "mediad.service"), ("stop", "robotd.service")])
        self.assertEqual(start.call_args_list, [call("robotd", self.binary), call("mediad", None)])
        self.assertEqual(self.binary.read_bytes(), arm64())
        self.assertEqual(self.keyboard.read_bytes(), b"# old keyboard")

    def test_missing_master_uart_leaves_both_update_types_untouched(self):
        self.uart.is_char_device = lambda: False
        with self.assertRaisesRegex(ValueError, "/dev/ttyS4"):
            remote_policy.install_daemons(self.staged, self.stage_pair(), self.updater, diagnostic=True)
        with patch.multiple(remote_servo_web, MASTER_DEVICE=self.uart, ROBOT_CONFIG=self.config):
            with self.assertRaisesRegex(RuntimeError, "/dev/ttyS4"):
                remote_servo_web.update(self.staged / "servo-web.tar.gz", "unused")
        self.assertEqual(self.service_calls, [])
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_v2_bot_config_rejected_by_daemon_and_servo_web_updates(self):
        self.config.write_text('[imu]\ndriver = "hd1910"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "V2 .*BOT IMU"):
            remote_policy.install_daemons(self.staged, self.stage_pair(), self.updater, diagnostic=True)
        with patch.multiple(remote_servo_web, MASTER_DEVICE=self.uart, ROBOT_CONFIG=self.config):
            with self.assertRaisesRegex(RuntimeError, "V2 .*BOT IMU"):
                remote_servo_web.update(self.staged / "servo-web.tar.gz", "unused")
        self.assertEqual(self.service_calls, [])
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_servo_web_master_uart_passes_to_bundle_validation(self):
        archive = self.staged / "servo-web.tar.gz"
        archive.write_bytes(b"fixture")
        with patch.multiple(remote_servo_web, MASTER_DEVICE=self.uart, ROBOT_CONFIG=self.config):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                remote_servo_web.update(archive, "wrong digest")


class AudioSample(unittest.TestCase):
    def test_uses_master_release_sample_when_service_assets_are_missing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sample = root / "installed-release.wav"
            sample.touch()
            working = SimpleNamespace(stdout=str(root / "servo-web"))
            with (patch.object(Path, "home", return_value=root),
                  patch.object(remote_audio, "RELEASE_SAMPLE", sample),
                  patch.object(remote_audio.subprocess, "run", return_value=working)):
                self.assertEqual(remote_audio.sample_path(), sample)


if __name__ == "__main__":
    unittest.main()
