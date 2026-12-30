"""Run with Linux/WSL unittest. SSH, sudo and installers are isolated fakes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "linux", "Deployment scripts run on Linux/WSL")
class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="duck deployment ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.remote = self.root / "remote"
        self.remote.mkdir()
        self.log = self.root / "calls"
        self.env = dict(os.environ, HOME=str(self.home), REMOTE=str(self.remote), STUB_BIN=str(self.bin),
                        CALLS=str(self.log), PATH=f"{self.bin}:/usr/bin:/bin")
        for key in ("PYTHON", "VIRTUAL_ENV", "PYTHONPATH", "DUCK_DEV_SECRET_KEY", "DUCK_PACKAGE_OUT",
                    "DUCK_BUILD_TESTLOG", "DUCK_TESTLOG_USER"):
            self.env.pop(key, None)

    def write(self, path, contents):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
        path.chmod(0o755)
        return path

    def fake(self, name, body):
        return self.write(self.bin / name, f"#!{sys.executable}\n"
                          "import os, sys, subprocess, pathlib, json, shutil\n"
                          "with open(os.environ['CALLS'], 'a') as f:\n"
                          "    f.write(json.dumps([pathlib.Path(sys.argv[0]).name, *sys.argv[1:]]) + '\\n')\n"
                          + body)

    def run_script(self, path, *args, success=True):
        result = subprocess.run(["bash", str(path), *args], env=self.env,
                                text=True, capture_output=True, timeout=30)
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_ota_installs_voice_once_with_shared_installer(self):
        release = self.root / "release"
        self.write(release / "systemd/voiced.service", "[Install]\n")
        self.write(release / "bin/voiced", "new binary")
        self.write(release / "scripts/setup-voiced.py", """
from pathlib import Path
import sys
assert sys.argv[1:] == ['--voice-only', 'bin/voiced', 'systemd/voiced.service']
Path('voice-installed').touch()
""")
        hook = self.write(release / "postinstall", (ROOT / "hooks/postinstall").read_text()
                          .replace("UNIT_DIR=/etc/systemd/system", 'UNIT_DIR="$REMOTE/../units"'))
        subprocess.run(["sh", str(hook)], cwd=release, env=self.env, check=True)
        self.assertTrue((release / "voice-installed").exists())
        self.assertFalse((self.root / "units/voiced.service").exists())

    def test_ota_updates_protected_sync_helper_and_legacy_runtime(self):
        release = self.root / "release"
        units = self.root / "units"
        self.write(units / "robotd.service.d/90-duck-app-runtime.conf", "old runtime")
        self.write(release / "scripts/setup-voiced.py", """
from pathlib import Path
import sys
assert sys.argv[1] == '--migrate-app-runtime'
(Path(sys.argv[2]) / 'migration-called').touch()
""")
        self.write(release / "scripts/robot-sync-config", "#!/bin/sh\ntouch ran-sync\n")
        self.write(release / "deploy/robotd.toml", "[policy]\n")
        self.write(release / "systemd/placeholder", "fixture")
        helper = self.write(self.root / "sbin/robot-sync-config", "old")
        hook = self.write(release / "postinstall", (ROOT / "hooks/postinstall").read_text()
                          .replace("UNIT_DIR=/etc/systemd/system", 'UNIT_DIR="$REMOTE/../units"')
                          .replace("SBIN_DIR=/usr/local/sbin", 'SBIN_DIR="$REMOTE/../sbin"'))
        self.fake("lsattr", "print('----i-------- ' + sys.argv[-1])")
        self.fake("chattr", "")
        self.fake("systemctl", "")
        subprocess.run(["sh", str(hook)], cwd=release, env=self.env, check=True)
        self.assertTrue((release / "ran-sync").is_file())
        self.assertTrue((units / "migration-called").is_file())
        self.assertEqual(helper.stat().st_mode & 0o777, 0o755)
        self.assertEqual([c[1] for c in self.calls() if c[0] == "chattr"], ["-i", "+i"])
        for service in ("robotd", "mediad"):
            drop = units / f"{service}.service.d/50-ota-robotd-config.conf"
            self.assertIn("ExecStartPre=+/usr/local/sbin/robot-sync-config", drop.read_text())

    def test_ota_unit_recovers_immutable_protection_if_replacement_fails(self):
        release = self.root / "release"
        source = self.write(release / "systemd/configd.service", "[Install]\n# new unit\n")
        unit = self.write(self.root / "units/configd.service", "# old unit\n")
        hook = self.write(release / "postinstall", (ROOT / "hooks/postinstall").read_text()
                          .replace("UNIT_DIR=/etc/systemd/system", 'UNIT_DIR="$REMOTE/../units"'))
        self.fake("lsattr", "print('----i-------- ' + sys.argv[-1])")
        self.fake("chattr", "")
        self.fake("systemctl", "")
        self.fake("mv", "sys.exit(1) if os.environ.get('FAIL_UNIT_MV') else os.execv('/bin/mv', sys.argv)")
        for failed in (True, False):
            with self.subTest(failed=failed):
                self.log.unlink(missing_ok=True)
                result = subprocess.run(["sh", str(hook)], cwd=release, capture_output=True, text=True,
                                        env={**self.env, "FAIL_UNIT_MV": "1" if failed else ""})
                self.assertEqual(result.returncode == 0, not failed, result.stderr)
                changes = [args[1] for args in self.calls() if args[0] == "chattr"]
                self.assertEqual(changes, ["-i", "+i"])
                self.assertEqual(unit.read_text(), "# old unit\n" if failed else source.read_text())
                self.assertEqual(list(unit.parent.iterdir()), [unit])

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_release_entrypoints_accept_sh_and_bash_from_another_directory(self):
        for name in ("xh_push_factory.sh", "xh_push_gitee.sh"):
            script = self.write(self.root / "source with spaces" / name, (ROOT / name).read_text())
            for shell in ("sh", "bash"):
                with self.subTest(script=name, shell=shell):
                    result = subprocess.run(
                        [shell, str(script), "--apk", "unused path.apk", "--help"],
                        cwd=self.home, env=self.env, text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn(f"Usage: bash {name}", result.stdout)
                    self.assertEqual(result.stderr, "")
        self.assertEqual(self.calls(), [])

    def test_unsigned_package_needs_no_key_and_cannot_deploy(self):
        script = self.write(self.root / "scripts/dev-push.sh", (ROOT / "scripts/dev-push.sh").read_text())
        result = self.run_script(script, "--unsigned", "radxa@board", success=False)
        self.assertIn("only allowed with --package-only", result.stderr)
        self.assertEqual(self.calls(), [])

        speech, model = self.speech_model_fixture(keywords="前进 @前进\r\n".encode())
        (speech / "keywords_raw.txt").write_bytes("前进 @前进\n".encode())
        self.write(self.root / "scripts/fetch-board-deps.sh", "exit 0\n")
        self.write(self.root / "scripts/cross-sysroot.sh", "echo 'export DUCK_TEST_SYSROOT=1'\n")
        self.write(self.root / "tools/servo-web/package.py", "")
        self.fake("cargo-zigbuild", "pass\n")
        self.fake("git", "print('https://gitee.com/offerexe/microduck_rust' if 'remote' in sys.argv else 'abcdef0')\n")
        self.fake("cargo", """
if sys.argv[1] == 'metadata':
    print(json.dumps({'packages': [{'name': 'updater', 'version': '0.10.6'}]}))
elif sys.argv[1] == 'board':
    target = pathlib.Path(os.environ['CARGO_TARGET_DIR']) / 'aarch64-unknown-linux-gnu/release'
    target.mkdir(parents=True, exist_ok=True)
    for name in ('updaterd', 'robotctl', 'robotd', 'configd', 'btd', 'padd', 'mediad', 'voiced',
                 'sounds', 'pet-detect', 'pet-features', 'tofd'):
        (target / name).write_bytes(b'stub binary')
elif 'package' in sys.argv:
    import io, tarfile
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode='w') as archive:
        for i, flag in enumerate(sys.argv):
            if flag == '--include':
                source, destination = sys.argv[i + 1].split('=', 1)
                if destination.startswith('speech/'):
                    archive.add(source, arcname=destination)
    out = pathlib.Path(sys.argv[sys.argv.index('--out') + 1])
    out.mkdir()
    compressed = subprocess.check_output(['zstd', '-q', '-c'], input=body.getvalue())
    (out / 'daemon-0.10.6.tar.zst').write_bytes(compressed)
else:
    sys.exit('unsigned package must not generate keys or sign')
""")
        factory_marker = self.write(self.root / "dist/MicroDuck-Factory/factory-edit.txt", "keep factory")
        package_output = self.root / "isolated artifacts"
        self.env.update(DUCK_RELEASE_VERSION="0.10.6", DUCK_CHANGELOG_FILE="notes.txt",
                        CARGO_TARGET_DIR=str(self.root / "build"), DUCK_PACKAGE_OUT=str(package_output))
        self.run_script(script, "--unsigned", "--package-only")
        package_call = next(call for call in self.calls() if call[0] == "cargo" and "package" in call)
        build = next(call for call in self.calls() if call[:2] == ["cargo", "board"])
        self.assertNotIn("--features=robotd/testlog", build)
        self.assertEqual(package_call[package_call.index("--out") + 1], str(package_output))
        for source, destination in (
            ("voiced/systemd/voiced.service", "systemd/auxiliary/voiced.service"),
            ("tools/factory-update/Install-Board.py", "scripts/setup-voiced.py"),
            ("docs/robot/app-xiaozhi-protocol.md", "docs/robot/app-xiaozhi-protocol.md"),
            ("docs/robot/walk-testlog.md", "docs/walk-testlog.md"),
            ("scripts/analyze-walk-testlog.py", "docs/walk-testlog/analyze-walk-testlog.py"),
            ("Get-Walk-TestLog.bat", "docs/walk-testlog/Get-Walk-TestLog.bat"),
            ("Get-Walk-TestLog.sh", "docs/walk-testlog/Get-Walk-TestLog.sh"),
            ("APP/board/duck_app_server.py", "scripts/duck_app_server.py"),
        ):
            self.assertTrue((ROOT / source).is_file())
            self.assertIn(f"{source}={destination}", package_call)
        raw = (model / "keywords_raw.txt").relative_to(self.root).as_posix()
        self.assertIn(f"{raw}=speech/keywords_raw.txt", package_call)
        self.assertIn(f"{raw}={raw}", package_call)
        self.assertNotIn("speech/keywords_raw.txt=speech/keywords_raw.txt", package_call)
        self.assertEqual(factory_marker.read_text(), "keep factory")
        self.assertFalse(any(call[0] in ("ssh", "scp") for call in self.calls()))
        self.assertFalse((self.home / ".duck-keys").exists())
        self.env["DUCK_BUILD_TESTLOG"] = "1"
        self.env["DUCK_PACKAGE_OUT"] = str(self.root / "diagnostic artifacts")
        self.run_script(script, "--unsigned", "--package-only")
        builds = [call for call in self.calls() if call[:2] == ["cargo", "board"]]
        self.assertIn("--features=robotd/testlog", builds[-1])
        del self.env["DUCK_BUILD_TESTLOG"]
        self.env["DUCK_PACKAGE_OUT"] = str(self.root / "signed artifacts")
        result = self.run_script(script, "--package-only", success=False)
        self.assertIn("set DUCK_DEV_SECRET_KEY", result.stderr)

    def test_isolated_package_output_rejects_deployment_and_existing_paths(self):
        script = self.write(self.root / "scripts/dev-push.sh", (ROOT / "scripts/dev-push.sh").read_text())
        self.env["DUCK_PACKAGE_OUT"] = str(self.root / "fresh output")
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("requires --package-only", result.stderr)
        existing = self.root / "existing output"
        marker = self.write(existing / "keep", "existing kit")
        self.env["DUCK_PACKAGE_OUT"] = str(existing)
        result = self.run_script(script, "--package-only", "--unsigned", success=False)
        self.assertIn("must be a new directory", result.stderr)
        self.assertEqual(marker.read_text(), "existing kit")
        self.assertEqual(self.calls(), [])

    def speech_model_fixture(self, *, keywords=None):
        speech = self.root / "speech"
        speech.mkdir()
        for path in (ROOT / "speech").iterdir():
            if path.is_file():
                shutil.copyfile(path, speech / path.name)
        catalog = json.loads((speech / "catalog.json").read_text())
        model_id = catalog["default"]
        spec = catalog["models"][model_id]
        model = speech / "models" / model_id
        names = [spec[k] for k in ("encoder", "decoder", "joiner", "tokens", "lexicon")]
        names += ["keywords.txt", "keywords_raw.txt"]
        for name in names:
            self.write(model / name, "fixture")
        if keywords is not None:
            (speech / "keywords_raw.txt").write_bytes(keywords)
        shutil.copyfile(speech / "keywords_raw.txt", model / "keywords_raw.txt")
        self.write(model / "manifest.json", json.dumps({
            "model_id": model_id, "source_url": spec["url"],
            "files": {name: hashlib.sha256((model / name).read_bytes()).hexdigest() for name in names},
        }))
        return speech, model

    def test_packaging_rejects_stale_keywords_and_damaged_model_before_build(self):
        script = self.write(self.root / "scripts/dev-push.sh", (ROOT / "scripts/dev-push.sh").read_text())
        speech, model = self.speech_model_fixture()
        self.write(speech / "keywords_raw.txt", "changed")
        result = self.run_script(script, "--package-only", "--unsigned", success=False)
        self.assertIn("speech/prepare.py", result.stderr)
        shutil.copyfile(model / "keywords_raw.txt", speech / "keywords_raw.txt")
        self.write(model / "keywords.txt", "damaged tokens")
        result = self.run_script(script, "--package-only", "--unsigned", success=False)
        self.assertIn("SHA256 mismatch: keywords.txt", result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.root / "dist").exists())

    def speech_fixture(self):
        speech, _ = self.speech_model_fixture()
        self.write(speech / "setup.sh", '#!/bin/sh\nexit "${SETUP_EXIT:-0}"\n')
        self.fake("ssh", """
env = dict(os.environ, HOME=os.environ['REMOTE'])
sys.exit(subprocess.run(['sh', '-c', sys.argv[-1]], cwd=env['HOME'], env=env).returncode)
""")
        self.fake("scp", """
target = pathlib.Path(os.environ['REMOTE']) / sys.argv[-1].rsplit(':', 1)[1]
shutil.copyfile(sys.argv[-2], target)
""")
        self.fake("sudo", "sys.exit(int(os.environ.get('APT_EXIT', '0')))\n")
        current = self.remote / "microduck-speech/current"
        self.write(current.parent / "releases/old/keep", "old")
        current.symlink_to("releases/old")
        return speech, current

    def test_speech_upload_only_and_payload(self):
        speech, current = self.speech_fixture()
        self.write(speech / "dist/wheels-cp313-aarch64/cached.whl", "wheel")
        self.write(speech / "dist/wheels-cp313-aarch64/incomplete.whl.part", "partial")
        self.write(speech / ".venv/secret", "never upload")
        self.run_script(speech / "sync.sh", "radxa@2001:db8::1")
        self.assertEqual(os.readlink(current), "releases/old")
        self.assertFalse(any(call[0] == "sudo" for call in self.calls()))
        scp = next(call for call in self.calls() if call[0] == "scp")
        self.assertTrue(scp[-1].startswith("radxa@[2001:db8::1]:"))
        with tarfile.open(next((speech / "dist").glob("*.tar.gz"))) as bundle:
            names = bundle.getnames()
        self.assertIn("dist/wheels-cp313-aarch64/cached.whl", names)
        self.assertFalse(any(".venv" in name or name.endswith(".part") for name in names))

    def test_speech_install_switches_only_after_success(self):
        speech, current = self.speech_fixture()
        for failure in ("APT_EXIT", "SETUP_EXIT"):
            with self.subTest(failure=failure):
                self.env[failure] = "7"
                self.run_script(speech / "sync.sh", "--install", "radxa@board", success=False)
                self.assertEqual(os.readlink(current), "releases/old")
                self.env.pop(failure)
        self.run_script(speech / "sync.sh", "--install", "radxa@board")
        self.assertTrue(current.is_dir())
        self.assertNotEqual(os.readlink(current), "releases/old")
        self.assertTrue(any("libportaudio2" in call for call in self.calls()))

    def test_stale_keywords_stop_before_network(self):
        speech, _ = self.speech_fixture()
        self.write(speech / "keywords_raw.txt", "changed")
        self.run_script(speech / "sync.sh", "--install", "radxa@board", success=False)
        self.assertEqual(self.calls(), [])

    def python_fixture(self):
        return self.fake("python3", """
name = pathlib.Path(sys.argv[0])
version = os.environ.get('SYSTEM_PYTHON', '3.14') if name.parent == pathlib.Path(os.environ['STUB_BIN']) or 'duck-build' in str(name) else '3.12'
if sys.argv[1] == '-c':
    if 'import pip' in sys.argv[2]: sys.exit(0)
    sys.version_info = tuple(map(int, version.split('.'))) + (0,)
    exec(sys.argv[2])
elif sys.argv[1:3] == ['-m', 'venv']:
    target = pathlib.Path(sys.argv[3]) / 'bin'
    target.mkdir(parents=True)
    shutil.copyfile(name, target / 'python')
    (target / 'python').chmod(0o755)
    (target / 'python3').symlink_to('python')
    import shlex
    (target / 'activate').write_text('export VIRTUAL_ENV=' + shlex.quote(str(target.parent)) + '\\nexport PATH=' + shlex.quote(str(target)) + ':"$PATH"\\n')
elif sys.argv[1:3] == ['-m', 'pip']:
    sys.exit(int(os.environ.get('PIP_EXIT', '0')))
""")

    def test_setup_uses_managed_python_and_reuses_environment(self):
        setup = self.root / "speech/setup.sh"
        self.write(setup, (ROOT / "speech/setup.sh").read_text())
        python = self.python_fixture()
        managed = self.root / "managed/python"
        self.write(managed, python.read_text())
        self.fake("uv", f"print({str(managed)!r})\n")
        self.run_script(setup)
        self.run_script(setup)
        self.assertEqual(sum(call[1:3] == ["-m", "venv"] for call in self.calls()), 1)
        self.assertEqual(sum(call[0] == "uv" for call in self.calls()), 1)
        self.assertTrue(any(call[1:] == ["recognize.py", "--check"] for call in self.calls()))
        self.log.unlink()
        self.env["PIP_EXIT"] = "8"
        self.run_script(setup, success=False)
        self.assertFalse(any("prepare.py" in call for call in self.calls()))

    def test_setup_rejects_windows_environment_without_changing_it(self):
        setup = self.write(self.root / "speech/setup.sh", (ROOT / "speech/setup.sh").read_text())
        marker = self.write(setup.parent / ".venv/Scripts/python.exe", "existing Windows environment")
        self.run_script(setup, success=False)
        self.assertEqual(marker.read_text(), "existing Windows environment")
        self.assertFalse((setup.parent / ".venv/bin").exists())

    def test_host_bootstrap_installs_missing_tools_and_reuses_them(self):
        script = self.write(self.root / "setup-build.sh", (ROOT / "setup-build.sh").read_text())
        self.write(self.root / "scripts/cn-mirrors.sh", (ROOT / "scripts/cn-mirrors.sh").read_text()
                   .replace("/etc/apt", '"' + str(self.root / "apt") + '"'))
        self.python_fixture()
        self.fake("id", "print('0' if os.environ.get('FAKE_ROOT') else '1000')\n")
        self.fake("sudo", "sys.exit(subprocess.run(sys.argv[1:], env=dict(os.environ, FAKE_ROOT='1')).returncode)\n")
        self.fake("dpkg-query", "print('installed' if pathlib.Path(os.environ['HOME'], 'apt-done').exists() else '')\n")
        self.fake("apt-get", "if 'openssh-client' in sys.argv: pathlib.Path(os.environ['HOME'], 'apt-done').touch()\n")
        self.fake("add-apt-repository", "pass\n")
        installer = '''mkdir -p "$HOME/.cargo/bin"
ln -s "$STUB_BIN/rustup" "$HOME/.cargo/bin/rustup"
printf ':\\n' > "$HOME/.cargo/env"
'''
        self.fake("curl", f"print({installer!r})\n")
        self.fake("rustup", "if 'install' in sys.argv: pathlib.Path(os.environ['HOME'], 'rust-ready').touch()\n")
        self.fake("rustc", "print('rustc 1.90.0' if pathlib.Path(os.environ['HOME'], 'rust-ready').exists() else 'rustc 1.88.0')\n")
        self.fake("cargo", "pass\n")
        self.fake("cargo-zigbuild", "pass\n")
        self.fake("uv", "assert os.environ['UV_DEFAULT_INDEX'] == os.environ['PIP_INDEX_URL']\n"
                  "assert os.environ['UV_PYTHON_INSTALL_MIRROR'].startswith('https://mirror.nju.edu.cn/')\n")
        self.env["SYSTEM_PYTHON"] = "3.10"
        self.run_script(script)
        calls = self.calls()
        self.assertTrue(any(call[0] == "apt-get" and "openssh-client" in call and "python3-venv" in call for call in calls))
        self.assertIn(["rustup", "toolchain", "install", "stable", "--profile", "minimal"], calls)
        self.assertIn(["uv", "python", "install", "3.12", "--no-bin"], calls)
        self.assertEqual(calls[-1], ["cargo", "fetch", "--locked"])
        self.log.unlink()
        self.env["SYSTEM_PYTHON"] = "3.14"
        self.run_script(script)
        self.assertFalse(any(call[0] in ("apt-get", "curl") or call[1:3] == ["-m", "venv"] for call in self.calls()))
        self.assertIn(["uv", "python", "install", "3.12", "--no-bin"], self.calls())
        self.log.unlink()
        self.env["SYSTEM_PYTHON"] = "3.12"
        self.run_script(script)
        self.assertFalse(any(call[0] == "uv" for call in self.calls()))

    def boot_fixture(self, name):
        # Relocate all writable system paths; no root access or real inode changes.
        board_temp = tempfile.TemporaryDirectory(prefix="duck-board-")
        self.addCleanup(board_temp.cleanup)
        self.root = Path(board_temp.name)
        source = (ROOT / "scripts" / name).read_text()
        for prefix in ("/boot", "/etc", "/usr/local", "/usr/lib", "/proc/rknpu", "/proc/device-tree"):
            source = source.replace(prefix, str(self.root / prefix.lstrip("/")))
        if name == "setup-board.sh":
            source = source.rsplit('\nmain "$@"', 1)[0] + '''
check_network() { echo network >> "$CALLS.steps"; }
install_onnxruntime() { echo runtime >> "$CALLS.steps"; }
main "$@"
'''
        script = self.write(self.root / "scripts" / name, source)
        self.fake("id", "print('0')\n")
        self.fake("uname", "print('aarch64' if '-m' in sys.argv else 'fixture')\n")
        self.fake("lsattr", "sys.exit(5) if os.environ.get('LSATTR_FAIL') else print(os.environ['BOOT_ATTRS'] + ' ' + sys.argv[-1])\n")
        self.fake("chattr", "sys.exit('must never change boot protection')\n")
        for name in ("systemctl", "modprobe", "udevadm", "aplay", "i2cdetect", "dmesg"):
            self.fake(name, "pass\n")
        self.fake("apt-get", "sys.exit('unexpected apt install in fixture')\n")
        self.fake("dtc", "pathlib.Path(sys.argv[sys.argv.index('-o') + 1]).write_bytes(b'compiled fixture')\n")
        self.env.update(BOOT_ATTRS="----i---------e-------", DUCK_BOARD_STAGING="1",
                        MOTOR_PORT="/dev/ttyS4", DUCK_LOCAL_DIR=str(self.root))
        self.env["CMDLINE"] = str(self.write(self.root / "cmdline", "console=ttyS4,1500000\n"))
        self.write(self.root / "usr/local/sbin/fixture", "")
        self.write(self.root / "usr/local/lib/fixture", "")
        boot = self.root / "boot"
        self.write(boot / "armbianEnv.txt", "fdtfile=rockchip/rk3566-radxa-zero3.dtb\noverlay_prefix=rk35xx\n"
                   "console=both\noverlays=i2c4-imu custom-overlay\nuser_overlays=custom-user\n")
        overlays = boot / "dtb-fixture/rockchip/overlay"
        for name in ("i2c3-m0", "i2c4-m0", "uart4-m1"):
            self.write(overlays / f"rk3568-{name}.dtbo", "fixture")
        self.write(overlays / "radxa-zero3-rpi-camera-v2.dtbo", "camera fixture")
        self.write(self.root / "deploy/overlays/microduck-i2s3-m0.dts", "audio fixture")
        return script, boot

    def boot_snapshot(self, boot):
        return {str(p.relative_to(boot)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in boot.rglob("*") if p.is_file()}

    def test_immutable_boot_skips_all_writes_but_configures_runtime(self):
        script, boot = self.boot_fixture("setup-board.sh")
        before = self.boot_snapshot(boot)
        result = self.run_script(script)
        self.assertIn("keeping existing device-tree", result.stdout)
        self.assertEqual(self.boot_snapshot(boot), before)
        self.assertFalse(any(call[0] in ("chattr", "dtc") for call in self.calls()))
        self.assertTrue((self.root / "etc/udev/rules.d/99-robot-i2c-imu.rules").is_file())
        self.assertTrue((self.root / "etc/systemd/system/tofd.service.d/10-i2c4.conf").is_file())
        self.assertIn(["systemctl", "mask", "serial-getty@ttyS4.service"], self.calls())
        self.assertEqual(Path(str(self.log) + ".steps").read_text(), "network\nruntime\n")

    def test_unlocked_boot_configures_device_tree_and_console(self):
        script, boot = self.boot_fixture("setup-board.sh")
        self.env["BOOT_ATTRS"] = "--------------e-------"
        self.run_script(script)
        config = (boot / "armbianEnv.txt").read_text()
        for value in ("overlay_prefix=rk3568", "console=display", "microduck-uart4-m1", "radxa-zero3-rpi-camera-v2", "custom-overlay", "custom-user"):
            self.assertIn(value, config)
        self.assertNotIn("i2c4-imu", config)
        self.assertTrue((boot / "overlay-user/microduck-i2s3-m0.dtbo").is_file())
        self.assertFalse(any(call[0] == "chattr" for call in self.calls()))

    def test_unreadable_boot_attributes_stop_before_changes(self):
        script, boot = self.boot_fixture("setup-board.sh")
        before = self.boot_snapshot(boot)
        self.env["LSATTR_FAIL"] = "1"
        result = self.run_script(script, success=False)
        self.assertIn("cannot read attributes", result.stderr)
        self.assertEqual(self.boot_snapshot(boot), before)
        self.assertFalse((self.root / "etc/udev").exists())

    def test_npu_install_respects_immutable_boot_and_keeps_runtime(self):
        script, boot = self.boot_fixture("setup-npu.sh")
        self.write(self.root / "usr/lib/librknnrt.so", "cached runtime")
        self.write(self.root / "usr/lib/librknnrt.version", "v2.3.2\n")
        self.write(self.root / "scripts/rk3568-npu-enable.dts", "npu fixture")
        (boot / "dtb/rockchip/overlay").mkdir(parents=True)
        before = self.boot_snapshot(boot)
        result = self.run_script(script)
        self.assertEqual(self.boot_snapshot(boot), before)
        self.assertIn("already installed", result.stdout)
        self.assertFalse(any(call[0] in ("dtc", "chattr") for call in self.calls()))
        self.env["BOOT_ATTRS"] = "--------------e-------"
        self.run_script(script)
        self.assertIn("npu-enable", (boot / "armbianEnv.txt").read_text())
        self.assertTrue((boot / "dtb/rockchip/overlay/rk3568-npu-enable.dtbo").is_file())

    push_connection_stub = """
if '-fNM' in sys.argv:
    import socket
    control = pathlib.Path(sys.argv[sys.argv.index('-S') + 1])
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(control))
    if 'PUSH_PASSWORD' in os.environ:
        control.with_name('password').write_text(os.environ['PUSH_PASSWORD'] + '\\n')
        control.with_name('used').touch()
    sys.exit(0)
if '-O' in sys.argv:
    pathlib.Path(sys.argv[sys.argv.index('-S') + 1]).unlink()
    sys.exit(0)
"""

    def push_fixture(self):
        script = self.write(self.root / "xh_push.sh", (ROOT / "xh_push.sh").read_text())
        binaries = self.root / "target/native/aarch64-unknown-linux-gnu/release"
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.write(binaries / name, f"new {name}")
        self.env["XH_BIN_DIR"] = str(binaries)
        self.write(self.root / "deploy/robotd.toml", 'fixture = "new config"')
        self.write(self.root / "mediad/systemd/60-duck-audio.conf", (ROOT / "mediad/systemd/60-duck-audio.conf").read_text())
        self.write(self.root / "configd/systemd/configd.service", (ROOT / "configd/systemd/configd.service").read_text())
        self.write(self.root / "policies/walk.onnx", "model")
        self.write(self.root / "APP/board/duck_app_server.py", "new model worker")
        self.write(self.root / "voiced/systemd/voiced.service", "new voiced service")
        self.write(self.root / "scripts/robot-sync-config",
                   "def merge_policy_bindings(before, after): return after\n")
        # Run the real transaction with file destinations inside the fake board.
        installer = (ROOT / "tools/factory-update/Install-Board.py").read_text()
        installer = installer.replace("'/usr/bin/systemctl'", "'systemctl'")
        inject = """
root = Path(os.environ['BOARD_ROOT'])
for name in ('CURRENT', 'CONFIG', 'UPDATER', 'BACKUPS', 'UNIT_DIR', 'SYSUSERS_DIR',
             'SBIN_DIR', 'COMPANION_SCRIPT', 'VOICE_BIN', 'VOICE_CONFIG', 'VOICE_SOCKET',
             'LEGACY_VOICE', 'AUDIO_DIR'):
    globals()[name] = root / globals()[name].relative_to('/')
device_mac = lambda: '02:00:00:00:00:01'
prepare_voice_runtime = wait_voice = lambda: None
shutil.chown = check_voice_access = lambda *a, **k: None
rpc = lambda *a, **k: dict(healthy=True, safe=True)
os.environ['INSTALLER_PID'] = str(os.getpid())
"""
        entry = "if __name__ == '__main__':"
        self.assertIn(entry, installer)
        self.write(self.root / "tools/factory-update/Install-Board.py", installer.replace(entry, inject + entry))
        for name in ("keyboard-control.py", "duck-voice.py", "camera-detect-test.py", "standup-test.py", "capture-stand-calibration.py"):
            self.write(self.root / "scripts" / name, f"new {name}")
        board_temp = tempfile.TemporaryDirectory(prefix="duck-push-")
        self.addCleanup(board_temp.cleanup)
        board_root = Path(board_temp.name)
        self.env["BOARD_ROOT"] = str(board_root)
        release = board_root / "opt/robot/daemon/releases/old"
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.write(release / "bin" / name, f"old {name}")
        self.write(release / "policies/walk.onnx", "old model")
        self.write(board_root / "etc/robot/robotd.toml", 'fixture = "old config"')
        self.write(board_root / "etc/systemd/system/configd.service", "[Service]\nExecStart=/old/configd --allow-user btd\n")
        (board_root / "var/backups").mkdir(parents=True)
        (board_root / "var/lib/robot/updater").mkdir(parents=True)
        self.write(board_root / "etc/robot/updater.toml",
                   f'state_dir = "{board_root}/var/lib/robot/updater"\n'
                   f'[component.daemon]\ninstall_dir = "{board_root}/opt/robot/daemon"\n')
        self.write(board_root / "boot/armbianEnv.txt", "overlays=fixture\n")
        self.write(release / "deploy/robotd.toml", "protected template outside this upload")
        self.write(release / "speech/models/voice.onnx", "protected speech outside this upload")
        self.protected_push_targets = [str(board_root / "etc/robot/robotd.toml"),
                                       str(release / "bin/robotd"), str(release / "policies/walk.onnx")]
        self.push_initial_attrs = {path: True for path in self.protected_push_targets}
        self.push_initial_attrs.update({str(board_root / "boot/armbianEnv.txt"): True,
                                        str(release / "deploy/robotd.toml"): True,
                                        str(release / "speech/models/voice.onnx"): True,
                                        str(release / "bin/mediad"): False, str(release / "bin/padd"): False})
        attrs = self.write(board_root / "file-attrs.json", json.dumps(self.push_initial_attrs))
        self.env["FILE_ATTRS"] = str(attrs)
        (release.parent.parent / "current").symlink_to("releases/old")
        states = self.write(board_root / "states.json", json.dumps({"robotd": True, "mediad": True, "padd": True, "configd": True}))
        self.env["SERVICE_STATES"] = str(states)
        self.fake("ssh", self.push_connection_stub + """
cmd = sys.argv[-1]
root = pathlib.Path(os.environ['BOARD_ROOT'])
if 'sha256sum robotd mediad padd' in cmd and os.environ.get('CORRUPT_BINARY'):
    (root / 'opt/robot/daemon/current/bin' / os.environ['CORRUPT_BINARY']).write_text('corrupt')
if 'sha256sum /etc/systemd/system/configd.service' in cmd and os.environ.get('CORRUPT_CONFIGD_UNIT'):
    (root / 'etc/systemd/system/configd.service').write_text('corrupt unit')
for prefix in ('/opt/robot', '/opt/duck-app', '/etc/robot', '/boot/armbianEnv.txt', '/etc/systemd/system', '/var/lib/duck-audio'):
    cmd = cmd.replace(prefix, str(root / prefix.lstrip('/')))
env = dict(os.environ, HOME=os.environ['REMOTE'])
sys.exit(subprocess.run(['sh', '-c', 'PUSH_SHELL_PID=$$; export PUSH_SHELL_PID; ' + cmd], cwd=env['HOME'], env=env).returncode)
""")
        self.fake("scp", """
target = pathlib.Path(os.environ['REMOTE']) / sys.argv[-1].rsplit(':', 1)[1]
args = sys.argv[1:-1]
while args and args[0] == '-o':
    args = args[2:]
for source in args: shutil.copy(source, target)
if os.environ.get('CORRUPT_KEYBOARD_UPLOAD'):
    (target / 'keyboard-control.py').write_text('truncated')
""")
        self.fake("sudo", """
args = sys.argv[1:]
if 'PUSH_PASSWORD' in os.environ:
    assert args[:3] == ['-S', '-p', '']
    if sys.stdin.readline() != os.environ.get('SUDO_PASSWORD', os.environ['PUSH_PASSWORD']) + '\\n':
        sys.exit('sudo: authentication failed')
    args = args[3:]
if args != ['-v']: sys.exit(subprocess.run(args).returncode)
""")
        self.fake("lsattr", """
assert sys.argv[1] == '-d'
path = pathlib.Path(sys.argv[2])
assert path.is_file() and path.is_relative_to(pathlib.Path(os.environ['BOARD_ROOT']))
if os.environ.get('FAIL_LSATTR'): sys.exit(7)
attrs = json.loads(pathlib.Path(os.environ['FILE_ATTRS']).read_text())
print(('----i---------e-------' if attrs.get(str(path), False) else '--------------e-------') + ' ' + str(path))
""")
        self.fake("chattr", """
root = pathlib.Path(os.environ['BOARD_ROOT'])
assert sys.argv[1] in ('-i', '+i')
target = pathlib.Path(sys.argv[2])
assert target.is_file() and target.is_relative_to(root)
if (os.environ.get('FAIL_CHATTR') == sys.argv[1]
        and (not os.environ.get('FAIL_CHATTR_TARGET') or str(target).endswith(os.environ['FAIL_CHATTR_TARGET']))): sys.exit(7)
path = pathlib.Path(os.environ['FILE_ATTRS'])
attrs = json.loads(path.read_text())
attrs[str(target)] = sys.argv[1] == '+i'
path.write_text(json.dumps(attrs))
""")
        self.fake("mv", """
target = pathlib.Path(sys.argv[-1])
assert target.is_relative_to(pathlib.Path(os.environ['BOARD_ROOT']))
attrs = json.loads(pathlib.Path(os.environ['FILE_ATTRS']).read_text())
if attrs.get(str(target), False): sys.exit('Operation not permitted: immutable target ' + str(target))
sys.exit(subprocess.run(['/usr/bin/mv', *sys.argv[1:]]).returncode)
""")
        self.fake("systemctl", """
path = pathlib.Path(os.environ['SERVICE_STATES'])
states = json.loads(path.read_text())
action = sys.argv[1]
def normalize(unit):
    return unit if unit == 'duck-app.service' else unit.removesuffix('.service')
if action == 'is-active': sys.exit(0 if states.get(normalize(sys.argv[-1]), False) else 3)
if action == 'show':
    if sys.argv[3] == 'MainPID':
        print(1234)
    elif sys.argv[3] == 'ActiveState':
        print('active' if states.get(normalize(sys.argv[-1])) else 'inactive')
    elif sys.argv[3] == 'UnitFileState':
        print('enabled')
    else:
        sys.exit('unexpected property')
    sys.exit(0)
if action in ('enable', 'disable'): sys.exit(0)
if action == 'daemon-reload':
    root = pathlib.Path(os.environ['BOARD_ROOT'])
    (root / 'systemd-reloaded').write_text('yes')
    sys.exit(0)
if action not in ('stop', 'start', 'restart'): sys.exit('unexpected systemctl operation')
once = path.with_name('fault-injected')
if action == 'start' and os.environ.get('INTERRUPT_PUSH') and not once.exists():
    import signal
    once.touch()
    os.kill(int(os.environ['INSTALLER_PID']), signal.SIGTERM)
    sys.exit(0)
for service in sys.argv[2:]:
    if service.startswith('--'): continue
    service = normalize(service)
    if action in ('start', 'restart') and service == os.environ.get('FAIL_SERVICE') and not once.exists():
        once.touch()
        sys.exit(1)
    if action == 'start' and service == 'robotd':
        daemon = pathlib.Path(os.environ['BOARD_ROOT']) / 'opt/robot/daemon/current/bin/robotd'
        if daemon.read_text() == 'recording robotd':
            logs = pathlib.Path.home() / 'log'
            logs.mkdir(exist_ok=True)
            header = dict(type='robotd', schema=1, pid=int(os.environ.get('LOG_PID', '1234')),
                          observation_len=61, action_len=14)
            (logs / 'walk-testlog-20261218-075959-123456.jsonl').write_text(
                json.dumps(dict(type='session', recorder='robotd')) + '\\n' + json.dumps(header) + '\\n')
    if action in ('start', 'restart') and service in ('configd', 'mediad'):
        root = pathlib.Path(os.environ['BOARD_ROOT'])
        assert (root / 'systemd-reloaded').is_file(), 'service started before daemon-reload'
        if service == 'mediad':
            assert states.get('configd'), 'mediad started without configd'
    states[service] = action != 'stop'
path.write_text(json.dumps(states))
""")
        return script, binaries, release, states

    def test_push_updates_seven_binaries_and_restarts_in_order(self):
        script, binaries, release, states = self.push_fixture()
        self.run_script(script, "radxa@board")
        self.assertTrue((release / "scripts/capture-stand-calibration.py").is_file())
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.assertEqual((release / "bin" / name).read_bytes(), (binaries / name).read_bytes())
            if name != "robotctl":
                self.assertTrue(json.loads(states.read_text())[name])
        calls = self.calls()
        scp = next(call for call in calls if call[0] == "scp")
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.assertIn(str(binaries / name), scp)
        self.assertIn("configd/systemd/configd.service", scp)
        self.assertIn("voiced/systemd/voiced.service", scp)
        self.assertEqual((Path(self.env["BOARD_ROOT"]) / "opt/robot/voice/bin/voiced").read_bytes(),
                         (binaries / "voiced").read_bytes())
        transitions = [call[1:] for call in calls if call[0] == "systemctl" and call[1] in ("start", "stop", "restart")]
        self.assertEqual(transitions, [["stop", "padd.service", "mediad.service", "configd.service"],
                                       ["stop", "robotd.service"], ["start", "voiced.service"],
                                       *[["start", "--job-mode=ignore-requirements", unit + ".service"]
                                         for unit in ("configd", "robotd", "updaterd", "mediad", "padd")]])
        self.assertEqual([call[1:] for call in calls if call[0] == "chattr"],
                         [[flag, target] for flag in ("-i", "+i") for target in self.protected_push_targets])
        relock = next(i for i, call in enumerate(calls) if call[:2] == ["chattr", "+i"])
        self.assertLess(relock, next(i for i, call in enumerate(calls) if call[:2] == ["systemctl", "start"]))
        root = Path(self.env["BOARD_ROOT"])
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)
        self.assertEqual((root / "boot/armbianEnv.txt").read_text(), "overlays=fixture\n")
        self.assertEqual((release / "deploy/robotd.toml").read_text(), "protected template outside this upload")
        self.assertEqual((release / "speech/models/voice.onnx").read_text(), "protected speech outside this upload")
        dropin = root / "etc/systemd/system/mediad.service.d/60-duck-audio.conf"
        self.assertEqual(dropin.read_bytes(), (self.root / "mediad/systemd/60-duck-audio.conf").read_bytes())
        unit = root / "etc/systemd/system/configd.service"
        self.assertEqual(unit.read_bytes(), (self.root / "configd/systemd/configd.service").read_bytes())
        backup, = (root / "var/backups").glob("microduck-direct-*")
        self.assertEqual((root / "usr/local/sbin/robot-sync-config").read_bytes(),
                         (self.root / "scripts/robot-sync-config").read_bytes())
        self.assertEqual((backup / unit.relative_to("/")).read_text(),
                         "[Service]\nExecStart=/old/configd --allow-user btd\n")
        reload_at = calls.index(["systemctl", "daemon-reload"])
        self.assertLess(reload_at, calls.index(["systemctl", "start", "--job-mode=ignore-requirements", "configd.service"]))

    def test_push_keeps_stopped_clients_stopped(self):
        script, _, release, states = self.push_fixture()
        states.write_text(json.dumps({"robotd": True, "mediad": False, "padd": False, "configd": False}))
        self.run_script(script, "radxa@board")
        self.assertEqual(json.loads(states.read_text()), {"robotd": True, "mediad": False, "padd": False, "configd": True, "updaterd": True, "voiced": True})
        for name in ("mediad", "padd"):
            self.assertEqual((release / "bin" / name).read_text(), f"new {name}")

    def test_push_reuses_login_password_and_connection(self):
        script, _, release, _ = self.push_fixture()
        password = self.env["PUSH_PASSWORD"] = " test ' \\ $ password "
        self.env["SUDO_PASSWORD"] = "different"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("sudo: authentication failed", result.stderr)
        self.assertEqual((release / "bin/robotd").read_text(), "old robotd")
        self.assertFalse(any(call[0] == "chattr" for call in self.calls()))

        del self.env["SUDO_PASSWORD"]
        self.log.unlink()
        result = self.run_script(script, "radxa@board")
        calls = [call for call in self.calls() if call[0] in ("ssh", "scp")]
        control = calls[0][calls[0].index("-S") + 1]
        self.assertIn("-fNM", calls[0])
        self.assertIn("-O", calls[-1])
        self.assertIn("exit", calls[-1])
        self.assertFalse(Path(control).parent.exists())
        self.assertTrue(all(f"ControlPath={control}" in call and "BatchMode=yes" in call for call in calls[1:-1]))
        self.assertEqual(sum("-T" in call for call in calls), 1)
        self.assertNotIn(password, result.stdout + result.stderr + self.log.read_text())
        self.assertEqual((release / "bin/robotd").read_text(), "new robotd")

    def test_push_missing_binary_stops_before_ssh(self):
        script, binaries, _, _ = self.push_fixture()
        for name in ("padd", "configd", "voiced", "updaterd", "robotctl"):
            with self.subTest(binary=name):
                (binaries / name).unlink()
                result = self.run_script(script, "radxa@board", success=False)
                self.assertIn(f"/{name}", result.stderr)
                self.assertEqual(self.calls(), [])
                self.write(binaries / name, f"new {name}")

    def test_push_checks_new_binary_hashes(self):
        script, _, _, _ = self.push_fixture()
        for name in ("mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            with self.subTest(binary=name):
                self.env["CORRUPT_BINARY"] = name
                result = self.run_script(script, "radxa@board", success=False)
                self.assertIn("Binary verification failed", result.stderr)
                self.assertNotIn("==> verified:", result.stdout)

    def test_push_checks_configd_unit_hash(self):
        script, _, _, _ = self.push_fixture()
        self.env["CORRUPT_CONFIGD_UNIT"] = "1"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("verification failed", result.stderr)
        self.assertNotIn("==> verified:", result.stdout)

    def test_push_configd_failure_rolls_back_before_restoring_clients(self):
        script, _, release, _ = self.push_fixture()
        unit = Path(self.env["BOARD_ROOT"]) / "etc/systemd/system/configd.service"
        attrs = {**self.push_initial_attrs, str(unit): True, str(release / "bin/configd"): True}
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        self.env["FAIL_SERVICE"] = "configd"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertNotIn("==> verified:", result.stdout)
        self.assertIn("Restored the previous files", result.stdout)
        self.assertEqual((release / "bin/robotd").read_text(), "old robotd")
        self.assertEqual((release / "bin/updaterd").read_text(), "old updaterd")
        self.assertFalse((Path(self.env["BOARD_ROOT"]) / "usr/local/sbin/robot-sync-config").exists())
        self.assertTrue(json.loads(Path(self.env["SERVICE_STATES"]).read_text())["mediad"])
        self.assertEqual(list((self.remote / ".cache/xh-push").iterdir()), [])
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)

    def test_push_restart_failure_does_not_report_success(self):
        script, _, _, _ = self.push_fixture()
        self.env["FAIL_SERVICE"] = "mediad"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertNotIn("==> verified:", result.stdout)
        self.assertTrue(json.loads(Path(self.env["SERVICE_STATES"]).read_text())["padd"])
        self.assertTrue(json.loads(Path(self.env["SERVICE_STATES"]).read_text())["mediad"])
        self.assertIn("Restored the previous files", result.stdout)
        self.run_script(script, "radxa@board")
        self.assertTrue(json.loads(Path(self.env["SERVICE_STATES"]).read_text())["mediad"])
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)

    def test_push_unlock_failure_restores_services_before_replacement(self):
        script, _, _, _ = self.push_fixture()
        self.env["FAIL_CHATTR"] = "-i"
        self.env["FAIL_CHATTR_TARGET"] = "/bin/robotd"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("Restored the previous files", result.stdout)
        self.assertEqual((Path(self.env["BOARD_ROOT"]) / "opt/robot/daemon/current/bin/robotd").read_text(), "old robotd")
        self.assertEqual([call[1:] for call in self.calls() if call[0] == "chattr"],
                         [["-i", target] for target in self.protected_push_targets[:2]]
                         + [["+i", target] for target in self.protected_push_targets])
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)

    def test_push_relock_failure_is_reported_as_failure(self):
        script, _, _, _ = self.push_fixture()
        self.env["FAIL_CHATTR"] = "+i"
        self.env["FAIL_CHATTR_TARGET"] = "/etc/robot/robotd.toml"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("Could not restore +i", result.stdout)
        self.assertNotIn("==> verified:", result.stdout)
        attrs = json.loads(Path(self.env["FILE_ATTRS"]).read_text())
        self.assertFalse(attrs[self.protected_push_targets[0]])
        self.assertTrue(all(attrs[target] for target in self.protected_push_targets[1:]))

    def test_push_termination_restores_file_locks(self):
        script, _, _, _ = self.push_fixture()
        self.env["INTERRUPT_PUSH"] = "1"
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("Interrupted by signal", result.stdout)
        self.assertIn("Restored the previous files", result.stdout)
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)

    def test_push_unprotected_and_new_files_stay_writable(self):
        script, _, release, _ = self.push_fixture()
        self.write(self.root / "policies/new.onnx", "new model")
        attrs = {path: False for path in self.push_initial_attrs}
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        self.run_script(script, "radxa@board")
        self.assertFalse(any(call[0] == "chattr" for call in self.calls()))
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)
        self.assertEqual((release / "policies/new.onnx").read_text(), "new model")

    def test_push_protected_script_and_model_with_spaces_are_relocked(self):
        script, _, release, _ = self.push_fixture()
        model_name = "dance happy.onnx"
        self.write(self.root / "policies" / model_name, "new dance")
        self.write(release / "policies" / model_name, "old dance")
        self.write(release / "scripts/keyboard-control.py", "old script")
        attrs = dict(self.push_initial_attrs)
        for target in (release / "policies" / model_name, release / "scripts/keyboard-control.py"):
            attrs[str(target)] = True
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        self.run_script(script, "radxa@board")
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)
        self.assertEqual((release / "policies" / model_name).read_text(), "new dance")
        self.assertEqual((release / "scripts/keyboard-control.py").read_text(), "new keyboard-control.py")

    def test_push_attribute_read_failure_stops_before_any_write_or_unlock(self):
        script, _, _, _ = self.push_fixture()
        self.env["FAIL_LSATTR"] = "1"
        self.run_script(script, "radxa@board", success=False)
        self.assertFalse(any(call[0] in ("chattr", "mv") for call in self.calls()))

    def test_push_refuses_symlink_target_without_unlocking_its_destination(self):
        script, _, release, _ = self.push_fixture()
        path = release / "bin/robotd"
        path.unlink()
        path.symlink_to(release / "bin/padd")
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("Unexpected destination", result.stdout)
        self.assertFalse(any(call[0] in ("chattr", "systemctl", "mv") for call in self.calls()))

    def test_push_refuses_symlinked_audio_directory_before_installing(self):
        script, _, _, _ = self.push_fixture()
        root = Path(self.env["BOARD_ROOT"])
        directory = root / "var/lib/duck-audio"
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.symlink_to(root / "etc/robot", target_is_directory=True)
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("invalid audio-library deployment directory", result.stdout)
        self.assertFalse(any(call[0] in ("chattr", "systemctl", "mv") for call in self.calls()))

    def test_push_updates_and_relocks_protected_audio_dropin(self):
        script, _, _, _ = self.push_fixture()
        path = Path(self.env["BOARD_ROOT"]) / "etc/systemd/system/mediad.service.d/60-duck-audio.conf"
        self.write(path, "[Service]\n# old\n")
        attrs = {**self.push_initial_attrs, str(path): True}
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        self.run_script(script, "radxa@board")
        self.assertEqual(path.read_bytes(), (self.root / "mediad/systemd/60-duck-audio.conf").read_bytes())
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)

    def test_push_updates_and_relocks_protected_configd_binary_and_unit(self):
        script, binaries, release, states = self.push_fixture()
        unit = Path(self.env["BOARD_ROOT"]) / "etc/systemd/system/configd.service"
        companion = self.write(Path(self.env["BOARD_ROOT"]) / "opt/duck-app/duck_app_server.py", "old worker")
        states.write_text(json.dumps({**json.loads(states.read_text()), "duck-app.service": True}))
        attrs = {**self.push_initial_attrs, str(unit): True, str(release / "bin/configd"): True, str(companion): True}
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        self.run_script(script, "radxa@board")
        self.assertEqual(unit.read_bytes(), (self.root / "configd/systemd/configd.service").read_bytes())
        self.assertEqual((release / "bin/configd").read_bytes(), (binaries / "configd").read_bytes())
        self.assertEqual(companion.read_text(), "new model worker")
        backup, = (Path(self.env["BOARD_ROOT"]) / "var/backups").glob("microduck-direct-*")
        self.assertEqual((backup / companion.relative_to("/")).read_text(), "old worker")
        self.assertIn(["systemctl", "start", "--job-mode=ignore-requirements", "duck-app.service"], self.calls())
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)

    def test_push_build_includes_configd(self):
        script, binaries, release, _ = self.push_fixture()
        self.write(self.root / "build.sh", (ROOT / "build.sh").read_text())
        self.write(self.root / "scripts/cross-sysroot.sh", "#!/bin/sh\necho 'export PKG_CONFIG_SYSROOT_DIR=/fixture'\n")
        for binary in binaries.iterdir():
            binary.unlink()
        self.fake("cargo", """
assert sys.argv[1:4] == ['board', '--locked', '--bins']
assert '--offline' in sys.argv
target = pathlib.Path(os.environ['CARGO_TARGET_DIR']) / 'aarch64-unknown-linux-gnu/release'
for i, arg in enumerate(sys.argv):
    if arg == '-p':
        name = sys.argv[i + 1]
        if name == 'updater': name = 'updaterd'
        (target / name).write_text('built ' + name)
""")
        self.run_script(script, "--build", "radxa@board")
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.assertEqual((release / "bin" / name).read_text(), f"built {name}")

    def recording_push_fixture(self):
        script, _, release, services = self.push_fixture()
        self.write(self.root / "build.sh", (ROOT / "build.sh").read_text())
        self.write(self.root / "scripts/cross-sysroot.sh", "echo 'export PKG_CONFIG_SYSROOT_DIR=/fixture'\n")
        self.fake("git", "print('abcdef0') if sys.argv[1] == 'rev-parse' else None\n")
        self.fake("cargo", """
recording = 'robotd/testlog' in sys.argv
assert sys.argv[1:4] == ['board', '--locked', '--bins'] and '--offline' in sys.argv
assert ('--features' in sys.argv) == recording
target = pathlib.Path(os.environ['CARGO_TARGET_DIR'])
assert target.name == ('native-testlog' if recording else 'native')
if recording:
    assert os.environ['DUCK_TESTLOG_USER'] == 'tester'
    assert os.environ['DUCK_REVISION'] == 'abcdef0'
out = target / 'aarch64-unknown-linux-gnu/release'
out.mkdir(parents=True, exist_ok=True)
for i, arg in enumerate(sys.argv):
    if arg == '-p':
        name = sys.argv[i + 1]
        if name == 'updater': name = 'updaterd'
        (out / name).write_text(('recording ' if recording else 'plain ') + name)
""")
        return script, release, services

    def test_full_recording_build_then_plain_build(self):
        script, release, services = self.recording_push_fixture()
        self.write(self.root / "policies/new roller.onnx", "trained model")
        self.write(Path(self.env["BOARD_ROOT"]) / "opt/duck-app/duck_app_server.py", "old worker")
        services.write_text(json.dumps({"mediad": True, "duck-app.service": True, "padd": False}))
        result = self.run_script(script, "--build", "--testlog", "tester@board")
        self.assertIn("verified automatic testlog for robotd 1234", result.stdout)
        self.assertIn("Get-Walk-TestLog.sh tester@board", result.stdout)
        self.assertIn(["systemctl", "start", "--job-mode=ignore-requirements", "duck-app.service"], self.calls())
        self.assertFalse(json.loads(services.read_text())["padd"])
        self.assertEqual((release / "policies/new roller.onnx").read_text(), "trained model")
        self.assertEqual((Path(self.env["BOARD_ROOT"]) / "etc/robot/robotd.toml").read_text(), 'fixture = "new config"')
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.assertEqual((release / "bin" / name).read_text(), "recording " + name)
        log, = (self.remote / "log").glob("walk-testlog-*.jsonl")
        original = log.read_bytes()
        self.log.unlink()
        result = self.run_script(script, "--build", "tester@board")
        self.assertIn("policy recording disabled", result.stdout)
        self.assertFalse(any(call[:2] == ["systemctl", "show"] and "MainPID" in call for call in self.calls()))
        self.assertEqual(log.read_bytes(), original)
        for name in ("robotd", "mediad", "padd", "configd", "voiced", "updaterd", "robotctl"):
            self.assertEqual((release / "bin" / name).read_text(), "plain " + name)
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)

    def test_recording_push_rejects_a_log_from_another_robotd(self):
        script, _, _ = self.recording_push_fixture()
        self.env["LOG_PID"] = "5678"
        result = self.run_script(script, "--testlog", "--build", "tester@board", success=False)
        self.assertIn("Automatic testlog verification failed", result.stderr)
        self.assertNotIn("==> verified:", result.stdout)
        self.assertEqual(list((self.remote / ".cache/xh-push").iterdir()), [])
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)

    def test_partial_upload_does_not_resolve_or_modify_release_while_ota_is_busy(self):
        import fcntl
        script, _, release, _ = self.push_fixture()
        target = self.write(release / "scripts/keyboard-control.py", "keep")
        lock = Path(self.env["BOARD_ROOT"]) / "var/lib/robot/updater/update.lock"
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            for args in (("--keyboard-only",), ()):
                result = self.run_script(script, *args, "radxa@board", success=False)
                self.assertIn("Another update", result.stdout + result.stderr)
        self.assertEqual(target.read_text(), "keep")
        self.assertFalse(any(call[0] in ("systemctl", "chattr") for call in self.calls()))

    def test_keyboard_only_installs_verified_script_without_build_or_restart(self):
        script, binaries, release, _ = self.push_fixture()
        shutil.rmtree(binaries)
        source = ROOT / "scripts/keyboard-control.py"
        shutil.copyfile(source, self.root / "scripts" / source.name)
        target = self.write(release / "scripts" / source.name, "old keyboard")
        self.write(target.with_name("duck-voice.py"), "old voice")
        self.fake("pgrep", """
cmd = ['grep', '-Eq', sys.argv[-1]]
assert subprocess.run(cmd, input=b'/usr/bin/python3 -u /opt/robot/daemon/current/scripts/keyboard-control.py --testlog').returncode == 0
assert subprocess.run(cmd, input=b'sh -c sudo install keyboard-control.py').returncode == 1
print(2345)
""")
        attrs = {**self.push_initial_attrs, str(target): True}
        Path(self.env["FILE_ATTRS"]).write_text(json.dumps(attrs))
        result = self.run_script(script, "--keyboard-only", "radxa@board")
        self.assertIn("PID=2345", result.stdout)
        self.assertIn("SHA256=" + hashlib.sha256(b"old keyboard").hexdigest()[:12], result.stdout)
        self.assertIn("SHA256=" + hashlib.sha256(source.read_bytes()).hexdigest()[:12], result.stdout)
        self.assertEqual(target.read_bytes(), source.read_bytes())
        backup, = release.glob(".xh-keyboard-backup.*")
        self.assertEqual((backup / source.name).read_text(), "old keyboard")
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), attrs)
        self.assertEqual((release / "bin/robotd").read_text(), "old robotd")
        self.assertEqual((release / "policies/walk.onnx").read_text(), "old model")
        self.assertEqual((Path(self.env["BOARD_ROOT"]) / "etc/robot/robotd.toml").read_text(), 'fixture = "old config"')
        self.assertFalse(any(call[0] == "systemctl" for call in self.calls()))
        self.assertEqual([call[1:] for call in self.calls() if call[0] == "chattr"],
                         [["-i", str(target)], ["+i", str(target)]])
        scp, = [call for call in self.calls() if call[0] == "scp"]
        sources = [arg for arg in scp[1:-1] if arg != "-o" and "=" not in arg]
        self.assertEqual(sources, ["scripts/keyboard-control.py"])
        self.assertEqual(list((self.remote / ".cache/xh-push").iterdir()), [])

    def test_keyboard_only_rejects_incomplete_upload_before_unlock(self):
        script, _, release, _ = self.push_fixture()
        target = self.write(release / "scripts/keyboard-control.py", "old keyboard")
        self.write(target.with_name("duck-voice.py"), "old voice")
        self.env["CORRUPT_KEYBOARD_UPLOAD"] = "1"
        result = self.run_script(script, "--keyboard-only", "radxa@board", success=False)
        self.assertIn("Upload verification failed", result.stderr)
        self.assertEqual(target.read_text(), "old keyboard")
        self.assertFalse(any(call[0] in ("chattr", "systemctl") for call in self.calls()))

    def test_keyboard_only_rejects_conflicting_options_before_ssh(self):
        script, _, _, _ = self.push_fixture()
        for flag in ("--testlog", "--build", "--servo-web", "--install"):
            with self.subTest(flag=flag):
                result = self.run_script(script, flag, "--keyboard-only", "radxa@board", success=False)
                self.assertIn("--keyboard-only cannot be combined", result.stderr)
        self.assertFalse(self.calls())

    def test_diagnostic_push_preserves_the_setup_of_the_comparison_board(self):
        script, _, release, services = self.push_fixture()
        keyboard = self.write(release / "scripts/keyboard-control.py", "previous recorder")
        state = services.read_bytes()
        self.write(self.root / "build.sh", """#!/bin/sh
set -eu
test "$*" = "--offline --testlog -p robotd"
dir=target/native-testlog/aarch64-unknown-linux-gnu/release
mkdir -p "$dir"
echo diagnostic > "$dir/robotd"
""")
        self.run_script(script, "--testlog", "radxa@board")
        self.assertEqual((release / "bin/robotd").read_text().strip(), "diagnostic")
        self.assertEqual(keyboard.read_text(), "new keyboard-control.py")
        backup, = release.glob(".xh-testlog-backup.*")
        self.assertEqual((backup / "robotd").read_text(), "old robotd")
        self.assertEqual((backup / keyboard.name).read_text(), "previous recorder")
        self.assertEqual((release / "policies/walk.onnx").read_text(), "old model")
        board_config = Path(self.env["BOARD_ROOT"]) / "etc/robot/robotd.toml"
        self.assertEqual(board_config.read_text(), 'fixture = "old config"')
        self.assertEqual(json.loads(Path(self.env["FILE_ATTRS"]).read_text()), self.push_initial_attrs)
        self.assertEqual(services.read_bytes(), state)
        self.assertFalse(any(call[0] == "systemctl" for call in self.calls()))

    def test_build_defaults_to_six_daemons_and_robotctl_and_sets_sysroot(self):
        script = self.write(self.root / "build.sh", (ROOT / "build.sh").read_text())
        self.write(self.root / "scripts/cross-sysroot.sh", "#!/bin/sh\necho 'export PKG_CONFIG_SYSROOT_DIR=/fixture'\n")
        self.fake("cargo", "assert os.environ['PKG_CONFIG_SYSROOT_DIR'] == '/fixture'\n")
        self.run_script(script, "--offline")
        self.assertEqual(self.calls()[-1], ["cargo", "board", "--locked", "--bins", "-p", "robotd", "-p", "mediad", "-p", "padd", "-p", "configd", "-p", "voiced", "-p", "updater", "-p", "robotctl", "--offline"])
        self.run_script(script, "-p", "robotd", "--offline")
        self.assertEqual(self.calls()[-1], ["cargo", "board", "--locked", "--bins", "-p", "robotd", "--offline"])
        self.log.unlink()
        self.write(self.root / "scripts/cross-sysroot.sh", "#!/bin/sh\necho 'export PKG_CONFIG_SYSROOT_DIR=/fixture'\nexit 1\n")
        self.run_script(script, success=False)
        self.assertEqual(self.calls(), [])

    def provision_fixture(self):
        script = self.write(self.root / "scripts/provision-board.sh", (ROOT / "scripts/provision-board.sh").read_text())
        self.write(self.root / "scripts/cn-mirrors.sh", (ROOT / "scripts/cn-mirrors.sh").read_text())
        self.write(self.root / "speech/.venv/bin/python", '#!/bin/sh\nexit "${PIP_EXIT:-0}"\n')
        self.write(self.root / "setup-build.sh", '#!/bin/sh\necho bootstrap >> "$CALLS.steps"\n')
        self.write(self.home / ".cargo/env", ":\n")
        self.write(self.home / ".local/share/duck-build/bin/activate", 'VIRTUAL_ENV="$HOME/.local/share/duck-build"\n')
        self.write(self.home / ".duck-keys/local.dev.pub", "fixture")
        for path, step in (("speech/setup.sh", "prepare"), ("speech/sync.sh", "speech")):
            self.write(self.root / path, f'#!/bin/sh\necho "{step} $* ${{XH_BIN_DIR:-}}" >> "$CALLS.steps"\n'
                       f'[ "${{FAIL_STEP:-}}" != {step} ]\n')
        self.write(self.root / "scripts/dev-push.sh", '''#!/bin/sh
step=ota
[ "$1" != --package-only ] || step=build
echo "$step $*" >> "$CALLS.steps"
[ "${FAIL_STEP:-}" != "$step" ]
''')
        for path in ("scripts/provision.sh", "deploy/fixture", "dist/fixture", "staged/updaterd",
                     "vision_follow/serve.py", "mediad/systemd/20-camera-upside-down.conf.example"):
            self.write(self.root / path, "fixture")
        self.write(self.root / "tools/servo-web/package.py", "from pathlib import Path\n"
                   "p=Path(__file__).parent/'dist/servo-web-board.tar.gz'\np.parent.mkdir(exist_ok=True)\np.write_bytes(b'fixture')\n")
        self.fake("scp", "pass\n")
        self.fake("sleep", "import time; time.sleep(0.01)\n")
        self.fake("ssh-copy-id", "pathlib.Path(os.environ['HOME'], 'key-installed').touch()\n")
        self.fake("ssh", """
cmd = sys.argv[-1]
home = pathlib.Path(os.environ['HOME'])
if not (home / 'key-installed').exists():
    print('Permission denied', file=sys.stderr); sys.exit(255)
if cmd == 'test -L /opt/robot/daemon/current': sys.exit(int(os.environ.get('NEW_BOARD', '0')))
if cmd.startswith("python3 -c "): print('313')
if 'sudo env ' in cmd:
    with open(os.environ['CALLS'] + '.steps', 'a') as f: f.write('phase1\\n')
    (home / 'rebooting').touch(); sys.exit(255)
if cmd == 'robotctl update check daemon': sys.exit(int(os.environ.get('CHECK_EXIT', '0')))
if cmd == 'nmcli -t -f NAME connection show': print(os.environ.get('NM_PROFILES', 'robot-wifi'))
if cmd == 'true' and (home / 'rebooting').exists():
    (home / 'rebooting').unlink(); sys.exit(255)
if cmd == 'test -f /var/lib/robot/provision.env': sys.exit(1)
if 'wc -c' in cmd: print('0')
""")
        return script

    def test_provision_existing_board_runs_all_stages_and_backs_up(self):
        script = self.provision_fixture()
        self.run_script(script, "--no-ble", "--pause-btd-on-pair", "--name", "Ducky", "radxa@board")
        steps = Path(str(self.log) + ".steps").read_text().splitlines()
        self.assertEqual([line.split()[0] for line in steps][-5:], ["prepare", "build", "speech", "phase1", "ota"])
        self.assertIn("ota radxa@board", steps)
        self.assertIn("speech --install radxa@board ", steps)
        self.assertTrue(any("before-provision." in call[-1] for call in self.calls() if call[0] == "ssh"))
        self.assertTrue((self.home / ".ssh/id_ed25519.pub").is_file())
        commands = [call[-1] for call in self.calls() if call[0] == "ssh"]
        mirrors = next(i for i, cmd in enumerate(commands) if "cn-mirrors.sh' --apt" in cmd)
        stage = next(i for i, cmd in enumerate(commands) if "sudo env " in cmd)
        self.assertLess(mirrors, stage)
        self.assertIn("DUCK_SETUP_ONLY=1", commands[stage])
        self.assertIn("DUCK_PAUSE_BTD=1", commands[stage])
        self.assertTrue(commands[stage].endswith("sh /tmp/provision.sh --name 'Ducky'"))
        self.assertIn("sudo nmcli connection modify robot-wifi 802-11-wireless.band bg", commands)
        self.assertIn("robotctl version", commands)
        self.assertIn("robotctl update check daemon", commands)
        self.assertFalse(any(call[0] == "scp" and call[-1].endswith("/tmp/team.dev.pub") for call in self.calls()))

    def test_provision_without_robot_wifi_still_runs_ota_and_health(self):
        script = self.provision_fixture()
        self.env["NM_PROFILES"] = "netplan-wlan0"
        result = self.run_script(script, "--no-ble", "radxa@board")
        self.assertIn("skipping the 2.4 GHz setting", result.stderr)
        commands = [call[-1] for call in self.calls() if call[0] == "ssh"]
        self.assertFalse(any("nmcli connection modify" in cmd for cmd in commands))
        self.assertIn("ota radxa@board", Path(str(self.log) + ".steps").read_text().splitlines())
        self.assertIn("robotctl health", commands)

    def test_provision_new_board_prepares_speech_before_bootstrap(self):
        script = self.provision_fixture()
        self.env["NEW_BOARD"] = "1"
        self.run_script(script, "--no-ble", "radxa@board")
        steps = Path(str(self.log) + ".steps").read_text().splitlines()
        self.assertEqual([line.split()[0] for line in steps][-4:], ["prepare", "build", "speech", "phase1"])
        self.assertFalse(any("before-provision." in call[-1] for call in self.calls() if call[0] == "ssh"))
        self.assertTrue(any(call[0] == "scp" and call[-1].endswith("/tmp/team.dev.pub") for call in self.calls()))
        stage = next(call[-1] for call in self.calls() if call[0] == "ssh" and "sudo env " in call[-1])
        self.assertNotIn("DUCK_SETUP_ONLY", stage)

    def test_provision_failure_does_not_report_success(self):
        script = self.provision_fixture()
        for step in ("speech", "ota", "discovery"):
            with self.subTest(step=step):
                self.log.unlink(missing_ok=True)
                self.env["FAIL_STEP"] = step
                self.env["CHECK_EXIT"] = "1" if step == "discovery" else "0"
                result = self.run_script(script, "--no-ble", "radxa@board", success=False)
                self.assertNotIn("provisioning finished", result.stdout)
                if step == "speech":
                    self.assertFalse(any("sudo env " in call[-1] for call in self.calls() if call[0] == "ssh"))
                if step == "ota":
                    self.assertNotIn(["robotctl", "version"], [call[-1].split() for call in self.calls() if call[0] == "ssh"])

    def test_local_hardware_setup_preserves_published_source_and_operator_settings(self):
        source = (ROOT / "scripts/install.sh").read_text().rsplit('\nmain "$@"', 1)[0]
        source = source.replace("CONFIG_DIR=/etc/robot", 'CONFIG_DIR="$DUCK_LOCAL_DIR/config"')
        script = self.write(self.root / "scripts/install.sh", source + '\nconfigure_local_hardware\n')
        defaults = (ROOT / "deploy/robotd.toml").read_text()
        self.write(self.root / "deploy/robotd.toml", defaults)
        self.write(self.root / "config/robotd.toml", defaults)
        self.env["DUCK_LOCAL_DIR"] = str(self.root)
        published = (ROOT / "deploy/updater.toml").read_text()
        for config in (published, published.replace('auto_apply = "off"', 'auto_apply = "all"')):
            with self.subTest(auto_apply=config != published):
                updater = self.write(self.root / "config/updater.toml", config)
                self.run_script(script)
                self.assertEqual(updater.read_text(), config)
                self.assertFalse(updater.with_suffix('.toml.before-local').exists())

    def test_new_board_prepares_vision_before_install_and_stops_on_failure(self):
        source = (ROOT / "scripts/provision.sh").read_text().rsplit('\nmain "$@"', 1)[0]
        source = source.replace('tmp=/tmp/', 'tmp="$DUCK_LOCAL_DIR"/')
        script = self.write(self.root / "provision.sh", source + '''
fetch() { cp "$DUCK_LOCAL_DIR/scripts/$1" "$2"; }
nm_owns_wifi() { return 0; }
name_the_robot() { :; }
finish() { echo finish >> "$CALLS.steps"; }
SETUP_ONLY=0
GSTREAMER=0
RKAIQ=0
phase_two
''')
        for name in ("setup-board.sh", "migrate-network.sh", "install.sh"):
            self.write(self.root / "scripts" / name, f'echo {name} >> "$CALLS.steps"\n')
        self.write(self.root / "scripts/setup-vision.sh", '''echo "vision ${DUCK_NO_START:-}" >> "$CALLS.steps"
exit "${VISION_EXIT:-0}"
''')
        self.env["DUCK_LOCAL_DIR"] = str(self.root)
        steps = Path(str(self.log) + ".steps")
        self.run_script(script)
        self.assertEqual(steps.read_text().splitlines(), ["setup-board.sh", "migrate-network.sh", "vision 1", "install.sh", "finish"])
        steps.unlink()
        self.env["VISION_EXIT"] = "7"
        self.run_script(script, success=False)
        self.assertNotIn("install.sh", steps.read_text())

    def test_vision_preparation_checks_dependencies_without_starting_services(self):
        source = (ROOT / "scripts/setup-vision.sh").read_text().replace('/etc/systemd', '"$DUCK_LOCAL_DIR/systemd"')
        script = self.write(self.root / "scripts/setup-vision.sh", source)
        for path in (ROOT / "vision_follow").iterdir():
            if path.is_file():
                self.write(self.root / "vision_follow" / path.name, path.read_text())
        self.write(self.root / "mediad/systemd/20-camera-upside-down.conf.example", "[Service]\n")
        tag = f"{sys.version_info.major}{sys.version_info.minor}"
        (self.root / f"vision_follow/wheels/cp{tag}-aarch64").mkdir(parents=True)
        self.fake("id", f"print('0' if '-u' in sys.argv else {str(os.getgid())!r})\n")
        self.fake("getent", "print('fixture:x:1000:1000::' + os.environ['HOME'] + ':/bin/sh')\n")
        self.fake("apt-get", "pass\n")
        self.fake("runuser", "sys.exit(int(os.environ.get('RUNTIME_EXIT', '0')))\n")
        self.fake("systemctl", "sys.exit(3 if 'is-active' in sys.argv else 0)\n")
        self.env.update(DUCK_LOCAL_DIR=str(self.root), DUCK_NO_START="1")
        self.run_script(script, str(os.getuid()))
        calls = self.calls()
        self.assertTrue(any('check' in call and 'pip' in call for call in calls))
        self.assertTrue(any('ArucoDetector' in call[-1] for call in calls))
        self.assertEqual([call for call in calls if call[0] == 'systemctl'], [["systemctl", "is-active", "--quiet", "vision-follow.service"]])
        self.assertFalse((self.root / 'systemd/system/vision-follow.service').exists())
        self.env["RUNTIME_EXIT"] = "1"
        self.run_script(script, str(os.getuid()), success=False)

    def test_apt_mirrors_preserve_suites_keys_vendors_and_original_backup(self):
        script = self.write(self.root / "scripts/cn-mirrors.sh", (ROOT / "scripts/cn-mirrors.sh").read_text()
                            .replace("/etc/apt", '"' + str(self.root / "apt") + '"'))
        self.fake("id", "print('0')\n")
        original = ("deb [signed-by=/key.gpg] http://archive.ubuntu.com/ubuntu/ noble main universe\n"
                    "deb http://us.archive.ubuntu.com/ubuntu noble-updates main\n"
                    "deb http://security.ubuntu.com/ubuntu noble-security main\n"
                    "deb http://ports.ubuntu.com/ubuntu-ports noble main\n"
                    "deb https://ftp.cn.debian.org/debian trixie main\n"
                    "deb https://apt.armbian.com trixie main\n"
                    "deb https://vendor.example/repo stable main\n")
        sources = self.write(self.root / "apt/sources.list", original)
        deb822 = ("Types: deb\nURIs: https://deb.debian.org/debian http://deb.debian.org/debian-security\n"
                  "Suites: trixie trixie-security\nComponents: main non-free-firmware\nSigned-By: /debian.gpg\n"
                  "\nTypes: deb\nURIs: http://security.debian.org/debian-security/\nSuites: trixie-security\n")
        debian = self.write(self.root / "apt/sources.list.d/debian.sources", deb822)
        self.run_script(script, "--apt")
        changed = sources.read_text()
        for suffix in ("/ubuntu/ noble", "/ubuntu noble-updates", "/ubuntu noble-security",
                       "/ubuntu-ports noble", "/debian trixie", "/armbian trixie"):
            self.assertIn("https://mirrors.tuna.tsinghua.edu.cn" + suffix, changed)
        self.assertIn("[signed-by=/key.gpg]", changed)
        self.assertIn("deb https://vendor.example/repo stable main", changed)
        changed_debian = debian.read_text()
        self.assertEqual(changed_debian, deb822.replace("https://deb.debian.org/", "https://mirrors.tuna.tsinghua.edu.cn/")
                         .replace("http://deb.debian.org/", "https://mirrors.tuna.tsinghua.edu.cn/")
                         .replace("http://security.debian.org/debian-security/", "https://mirrors.tuna.tsinghua.edu.cn/debian-security"))
        self.run_script(script, "--apt")
        self.assertEqual(sources.read_text(), changed)
        self.assertEqual(Path(str(sources) + ".before-cn.bak").read_text(), original)
        self.assertEqual(Path(str(debian) + ".before-cn.bak").read_text(), deb822)

    def web_fixture(self):
        script = self.write(self.root / "scripts/web.sh", (ROOT / "scripts/web.sh").read_text())
        web = self.root / "tools/servo-web"
        self.write(web / "server.py", "updated server")
        self.write(web / "name-access.sh", 'test "$1" = radxa && touch "$HOME/name-access-called"\n')
        self.write(web / "deploy-board.sh", '#!/bin/sh\necho "install $*" >> "$CALLS.steps"\nexit "${INSTALL_EXIT:-0}"\n')
        self.write(web / "package.py", '''import hashlib, tarfile
from pathlib import Path
root = Path(__file__).parent
(root / "dist").mkdir(exist_ok=True)
archive = root / "dist/servo-web-board.tar.gz"
with tarfile.open(archive, "w:gz") as bundle:
    for name in ("server.py", "deploy-board.sh", "name-access.sh"):
        bundle.add(root / name, arcname=name)
archive.with_suffix(".gz.sha256").write_text(hashlib.sha256(archive.read_bytes()).hexdigest() + "  " + archive.name + "\\n")
''')
        app = self.remote / "microduck/tools/servo-web"
        self.write(app / ".venv/bin/python", "existing environment")
        for name in ("directions.json", "poses/custom.json", "calib/local.json", "data/record.wav"):
            self.write(app / name, "board data")
        self.fake("ssh", self.push_connection_stub + "env=dict(os.environ, HOME=os.environ['REMOTE'])\n"
                  "sys.exit(subprocess.run(['bash', '-c', sys.argv[-1]], env=env).returncode)\n")
        self.fake("scp", """
separator = ']:' if ']:' in sys.argv[-1] else ':'
target = pathlib.Path(os.environ['REMOTE']) / sys.argv[-1].split(separator, 1)[1]
for name in sys.argv[-3:-1]:
    shutil.copyfile(name, target / pathlib.Path(name).name)
if os.environ.get('CORRUPT_UPLOAD'):
    (target / 'servo-web-board.tar.gz').write_bytes(b'corrupt')
""")
        self.fake("systemctl", """
active = pathlib.Path(os.environ['REMOTE']) / 'active'
if sys.argv[1] == 'show': print('radxa' if 'User' in sys.argv else pathlib.Path(os.environ['REMOTE']) / 'microduck/tools/servo-web')
elif sys.argv[1] == 'is-active': sys.exit(0 if active.exists() else 3)
elif sys.argv[1] == 'stop': active.unlink()
elif sys.argv[1] == 'restart': active.touch()
else: sys.exit('unexpected systemctl call')
""")
        self.fake("sudo", "sys.exit(0 if sys.argv[1:] == ['-v'] else subprocess.run(sys.argv[1:]).returncode)\n")
        return script, app

    def test_web_update_preserves_data_and_only_restarts_active_service(self):
        script, app = self.web_fixture()
        for active in (False, True):
            with self.subTest(active=active):
                if active:
                    (self.remote / "active").touch()
                self.log.unlink(missing_ok=True)
                self.run_script(script, "radxa@2001:db8::1")
                self.assertEqual((app / "server.py").read_text(), "updated server")
                for name in ("directions.json", "poses/custom.json", "calib/local.json", "data/record.wav"):
                    self.assertEqual((app / name).read_text(), "board data")
                self.assertTrue((self.remote / "name-access-called").exists())
                self.assertEqual((self.remote / "active").exists(), active)
                changes = [call for call in self.calls() if call[:2] == ["sudo", "systemctl"]]
                self.assertEqual(changes, [["sudo", "systemctl", "stop", "servo-web.service"],
                                           ["sudo", "systemctl", "restart", "servo-web.service"]] if active else [])
                self.assertFalse(Path(str(self.log) + ".steps").exists())
                self.assertFalse(list(self.remote.glob(".servo-web-update-*")))
                self.assertTrue(next(call for call in self.calls() if call[0] == "scp")[-1].startswith("radxa@[2001:db8::1]:"))

    def test_push_servo_web_mode_uploads_only_servo_web(self):
        _, app = self.web_fixture()
        script = self.write(self.root / "xh_push.sh", (ROOT / "xh_push.sh").read_text())
        for args, host in (((), "radxa@192.168.2.248"), (("--install", "radxa@board"), "radxa@board")):
            with self.subTest(args=args):
                self.log.unlink(missing_ok=True)
                self.run_script(script, "--servo-web", *args)
                self.assertEqual((app / "server.py").read_text(), "updated server")
                scp = next(call[1:] for call in self.calls() if call[0] == "scp")
                while scp[0] == "-o":
                    scp = scp[2:]
                self.assertEqual([Path(source).name for source in scp[:-1]],
                                 ["servo-web-board.tar.gz", "servo-web-board.tar.gz.sha256"])
                self.assertTrue(scp[-1].startswith(f"{host}:"))
                self.assertTrue(all(call[-1] == "servo-web.service"
                                    for call in self.calls() if call[0] == "systemctl" and call[1] != "show"))
        self.assertIn("install /dev/ttyS4 --install-only", Path(str(self.log) + ".steps").read_text())

    def test_push_servo_web_reuses_password_for_installer_and_service(self):
        _, app = self.web_fixture()
        script = self.write(self.root / "xh_push.sh", (ROOT / "xh_push.sh").read_text())
        password = self.env["PUSH_PASSWORD"] = " test ' \\ $ password "
        (self.remote / "active").touch()
        self.write(self.root / "tools/servo-web/deploy-board.sh", """#!/bin/bash
set -eu
test "$1" = /dev/ttyS4
test "$2" = --install-only
sudo tee "$REMOTE/servo-web-test-unit" <<'EOF'
[Service]
EOF
""")
        self.fake("sudo", """
args = sys.argv[1:]
ticket = pathlib.Path(os.environ['REMOTE']) / ('sudo-' + str(os.getppid()))
if args == ['-S', '-p', '', '-v']:
    assert sys.stdin.readline() == os.environ['PUSH_PASSWORD'] + '\\n'
    ticket.touch()
else:
    assert args[0] == '-n'
    if not ticket.exists(): sys.exit(1)
    if args[1:] != ['-v']: sys.exit(subprocess.run(args[1:]).returncode)
""")
        result = self.run_script(script, "--servo-web", "--install", "radxa@board")
        self.assertEqual((app / "server.py").read_text(), "updated server")
        self.assertEqual((self.remote / "servo-web-test-unit").read_text(), "[Service]\n")
        self.assertTrue((self.remote / "active").exists())
        calls = [call for call in self.calls() if call[0] in ("ssh", "scp")]
        control = calls[0][calls[0].index("-S") + 1]
        self.assertTrue(all(f"ControlPath={control}" in call for call in calls[1:-1]))
        self.assertNotIn(password, result.stdout + result.stderr + self.log.read_text())

    def test_web_bad_checksum_does_not_stop_or_overwrite(self):
        script, app = self.web_fixture()
        self.write(app / "server.py", "old server")
        (self.remote / "active").touch()
        self.env["CORRUPT_UPLOAD"] = "1"
        self.run_script(script, "radxa@board", success=False)
        self.assertEqual((app / "server.py").read_text(), "old server")
        self.assertTrue((self.remote / "active").exists())
        self.assertFalse(any(call[0] == "sudo" for call in self.calls()))

    def test_web_missing_install_and_explicit_install(self):
        script, app = self.web_fixture()
        (app / ".venv/bin/python").unlink()
        result = self.run_script(script, "radxa@board", success=False)
        self.assertIn("--install", result.stderr)
        self.assertFalse((app / "server.py").exists())
        self.run_script(script, "--install", "radxa@board")
        self.assertIn("install /dev/ttyS4 --install-only", Path(str(self.log) + ".steps").read_text())
        self.assertFalse((self.remote / "active").exists())

    def test_web_install_failure_stops_before_restart_and_success_message(self):
        script, _ = self.web_fixture()
        (self.remote / "active").touch()
        self.env["INSTALL_EXIT"] = "7"
        result = self.run_script(script, "--install", "radxa@board", success=False)
        self.assertNotIn("update complete", result.stdout)
        self.assertFalse((self.remote / "active").exists())
        self.assertFalse(any(call[:3] == ["sudo", "systemctl", "restart"] for call in self.calls()))


if __name__ == "__main__":
    unittest.main()
