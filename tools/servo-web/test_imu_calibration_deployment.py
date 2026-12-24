"""No hardware: persistent IMU calibration survives install and stays out of packages."""
import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest


WEB = Path(__file__).resolve().parent


class PackageTests(unittest.TestCase):
    def test_package_includes_calibration_code_but_not_machine_data(self):
        with tempfile.TemporaryDirectory(prefix="servo-web-package-") as folder:
            root = Path(folder) / "tools/servo-web"
            root.mkdir(parents=True)
            (root.parents[1] / "scripts").mkdir()
            shutil.copyfile(WEB.parents[1] / "scripts/cn-mirrors.sh", root.parents[1] / "scripts/cn-mirrors.sh")
            source = (WEB / "package.py").read_text(encoding="utf-8")
            files = next(ast.literal_eval(node.value) for node in ast.parse(source).body
                         if isinstance(node, ast.Assign)
                         and any(isinstance(target, ast.Name) and target.id == "files"
                                 for target in node.targets))
            for name in files:
                (root / name).write_text("fixture", encoding="utf-8")
            for name in ("offset.json", "calib/offset.json", "imu-calibration/offset.json",
                         "var/lib/robot/imu-calibration/offset.json", "defaults/imu-calibration/offset.json",
                         "directions.json", "poses/local.json", "data/mic.wav", "logs/old.log", ".venv/local"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{"pitch_deg": -4.32}', encoding="utf-8")
            (root / "package.py").write_text(source, encoding="utf-8")
            result = subprocess.run([sys.executable, str(root / "package.py")],
                                    capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            archive = root / "dist/servo-web-board.tar.gz"
            with tarfile.open(archive) as bundle:
                names = bundle.getnames()
            self.assertIn("imu_calibration.py", names)
            self.assertTrue({"server.py", "index.html", "board_panel.js", "name-access.sh"} <= set(names))
            self.assertIn("cn-mirrors.sh", names)
            self.assertFalse(any(Path(name).name == "offset.json" for name in names))
            result = subprocess.run([sys.executable, str(root / "package.py"), "--ota-includes"],
                                    capture_output=True, text=True, timeout=20, check=True)
            ota_names = {line.split('=')[1].removeprefix('tools/servo-web/')
                         for line in result.stdout.splitlines()}
            self.assertEqual(ota_names, set(names))
            self.assertFalse(ota_names & {"directions.json", "poses/local.json", "data/mic.wav",
                                         "logs/old.log", ".venv/local"})
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual((archive.parent / (archive.name + ".sha256")).read_text(),
                             f"{digest}  {archive.name}\n")


@unittest.skipUnless(sys.platform == "linux", "Installer runs on Linux/WSL")
class InstallerTests(unittest.TestCase):
    def test_install_prepares_owned_directory_and_upgrade_preserves_offset(self):
        with tempfile.TemporaryDirectory(prefix="servo-web-install-") as folder:
            root = Path(folder)
            app = root / "app"
            app.mkdir()
            (app / "cn-mirrors.sh").write_text("#!/bin/sh\nexport PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple\n", encoding="utf-8")
            (root / "home").mkdir()
            (root / "bin").mkdir()
            for name in ("etc/udev/rules.d", "etc/sudoers.d", "etc/systemd/system"):
                (root / name).mkdir(parents=True, exist_ok=True)
            source = (WEB / "deploy-board.sh").read_text(encoding="utf-8")
            source = source.replace("/var/lib/robot", str(root / "state"))
            source = source.replace("/etc/", str(root / "etc") + "/")
            script = app / "deploy-board.sh"
            script.write_text(source, encoding="utf-8")
            access = (WEB / "name-access.sh").read_text().replace("/etc/", str(root / "etc") + "/")
            (app / "name-access.sh").write_text(access.replace("/usr/sbin/visudo", "visudo"))
            stub = f"#!{sys.executable}\n" + r'''
import json, os, pathlib, shutil, subprocess, sys
root = pathlib.Path(os.environ["FIXTURE_ROOT"])
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
with (root / "calls").open("a") as log:
    log.write(json.dumps([name, *args]) + "\n")
if name == "visudo":
    assert 'system set-name --json -- *' in sys.stdin.read()
elif name == "id":
    print({"-un": "fixture_user", "-gn": "fixture_group", "-u": "1000"}[args[0]])
elif name == "python3" and args[:2] == ["-m", "venv"]:
    target = pathlib.Path(args[2]) / "bin/python"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sys.argv[0], target)
    target.chmod(0o755)
elif name == "python" and args[:2] == ["-m", "pip"]:
    pass
elif name == "systemctl":
    sys.exit(3 if args[:1] == ["is-active"] else 0)
elif name == "getent":
    pass
elif name == "sudo":
    if args[0] == "install":
        safe_args = []
        i = 1
        while i < len(args):
            if args[i] in ("-o", "-g"):
                i += 2
            else:
                safe_args.append(args[i])
                i += 1
        assert pathlib.Path(args[-1]).is_relative_to(root), args
        sys.exit(subprocess.run(["/usr/bin/install", *safe_args]).returncode)
    elif args[0] == "tee":
        assert all(pathlib.Path(a).is_relative_to(root) for a in args[1:]), args
        sys.exit(subprocess.run(["/usr/bin/tee", *args[1:]]).returncode)
    elif args[0] not in ("sh", "apt-get", "udevadm", "visudo", "systemd-analyze", "systemctl", "cmp"):
        raise AssertionError(args)
else:
    raise AssertionError((name, args))
'''
            for name in ("id", "python3", "sudo", "systemctl", "getent", "visudo"):
                path = root / "bin" / name
                path.write_text(stub, encoding="utf-8")
                path.chmod(0o755)
            env = dict(os.environ, HOME=str(root / "home"), FIXTURE_ROOT=str(root),
                       PATH=f"{root / 'bin'}:/usr/bin:/bin")
            calibration = root / "state/imu-calibration"
            offset = calibration / "offset.json"
            original = b'{"pitch_deg":-4.32,"roll_deg":0.25}\n'
            for upgrade in (False, True):
                with self.subTest(upgrade=upgrade):
                    result = subprocess.run(["bash", str(script), "--install-only"],
                                            env=env, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    rule = root / "etc/sudoers.d/servo-web-name"
                    self.assertEqual(stat.S_IMODE(rule.stat().st_mode), 0o440)
                    self.assertEqual(rule.read_text(), "#1000 ALL=(btd:robot) NOPASSWD: "
                                     "/opt/robot/daemon/current/bin/robotctl system info --json, "
                                     "/opt/robot/daemon/current/bin/robotctl system set-name --json -- *\n")
                    self.assertTrue(calibration.is_dir())
                    self.assertEqual(stat.S_IMODE(calibration.stat().st_mode), 0o755)
                    if upgrade:
                        self.assertEqual(offset.read_bytes(), original)
                        self.assertEqual(offset.stat().st_mtime_ns, saved_mtime)
                        self.assertEqual(stat.S_IMODE(offset.stat().st_mode), 0o644)
                    else:
                        self.assertFalse(offset.exists(), "install must not invent a calibration")
                        offset.write_bytes(original)
                        offset.chmod(0o644)
                        saved_mtime = offset.stat().st_mtime_ns
            calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
            expected = ["sudo", "install", "-d", "-o", "fixture_user", "-g", "fixture_group",
                        "-m", "0755", str(calibration)]
            self.assertEqual(calls.count(expected), 2)


if __name__ == "__main__":
    unittest.main()
