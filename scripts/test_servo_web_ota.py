"""No hardware: retained service arguments, version rollback and persistent servo-web data."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('servo_web_ota', ROOT / 'scripts/setup-servo-web-ota.py')
ota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ota)


class LauncherTests(unittest.TestCase):
    def test_release_selection_legacy_rollback_and_persistent_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app, release = root / 'existing app', root / 'release'
            app.mkdir(); release.mkdir()
            payload = ('import os,sys,json\nfrom pathlib import Path\n'
                       'print(json.dumps([__file__,sys.argv[1:],'
                       'Path(os.environ["SERVO_WEB_DATA_DIR"]).joinpath("directions.json").read_text()]))\n')
            (app / 'directions.json').write_text('machine calibration')
            (app / '.server-before-ota.py').write_text(payload)
            (release / 'server.py').write_text(payload)
            launcher = (ROOT / 'scripts/servo-web-launcher.py').read_text()
            launcher = launcher.replace('/opt/robot/daemon/current/tools/servo-web/server.py', (release / 'server.py').as_posix())
            (app / 'server.py').write_text(launcher)
            for source in [release / 'server.py', app / '.server-before-ota.py']:
                result = subprocess.run([sys.executable, str(app / 'server.py'), '--port', '/dev/ttyUSB0'],
                                        text=True, capture_output=True, check=True)
                loaded, args, calibration = json.loads(result.stdout)
                self.assertEqual(Path(loaded), source)
                self.assertEqual(args, ['--port', '/dev/ttyUSB0'])
                self.assertEqual(calibration, 'machine calibration')
                (release / 'server.py').unlink(missing_ok=True)


@unittest.skipUnless(sys.platform == 'linux', 'OTA installation runs on Linux')
class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = self.root / 'existing app'
        self.app.mkdir()
        (self.app / '.venv/bin').mkdir(parents=True)
        (self.app / '.venv/bin/python').symlink_to(sys.executable)
        self.entry = self.app / 'server.py'
        self.entry.write_bytes(b'old standalone server\n')
        self.props = {'LoadState': 'loaded', 'ActiveState': 'inactive', 'User': 'radxa', 'WorkingDirectory': str(self.app),
                      'ExecStart': f'{{ argv[]={self.app}/.venv/bin/python {self.entry} --port /dev/ttyUSB0 ; }}'}
        patcher = patch.object(ota, 'property_value', side_effect=lambda key: self.props[key])
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(ota.subprocess, 'run')
        self.probe = patcher.start(); self.addCleanup(patcher.stop)

    def test_check_only_does_not_write_and_install_keeps_data_and_service(self):
        for name in ['directions.json', 'poses/local.json', 'calib/zero.json', 'data/mic.wav', 'logs/old.log']:
            path = self.app / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b'personal data')
        ota.install(ROOT, check_only=True)
        self.assertEqual(self.entry.read_bytes(), b'old standalone server\n')
        self.assertFalse((self.app / '.server-before-ota.py').exists())
        for _ in range(2):
            ota.install(ROOT)
            self.assertEqual(self.entry.read_bytes(), (ROOT / 'scripts/servo-web-launcher.py').read_bytes())
            self.assertEqual((self.app / '.server-before-ota.py').read_bytes(), b'old standalone server\n')
        for path in self.app.rglob('*'):
            if path.is_file() and path.name not in ['server.py', '.server-before-ota.py', 'python']:
                self.assertEqual(path.read_bytes(), b'personal data')
        commands = [call.args[0] for call in self.probe.call_args_list]
        self.assertEqual([cmd[0] for cmd in commands[::2]], [str(self.app / '.venv/bin/python')] * 3)
        access = ['bash', str(ROOT / 'tools/servo-web/name-access.sh'), 'radxa']
        self.assertEqual(commands[1::2], [[*access, '--print'], access, access])

    def test_active_tool_or_missing_dependencies_prevents_migration(self):
        for state in ['active', 'activating', 'deactivating']:
            self.props['ActiveState'] = state
            with self.assertRaisesRegex(RuntimeError, 'stop servo-web'):
                ota.install(ROOT)
        self.props['ActiveState'] = 'inactive'
        self.probe.side_effect = subprocess.CalledProcessError(1, 'import probe')
        with self.assertRaises(subprocess.CalledProcessError):
            ota.install(ROOT)
        self.assertEqual(self.entry.read_bytes(), b'old standalone server\n')

    def test_missing_service_is_skipped_and_custom_entrypoint_is_rejected(self):
        self.props['LoadState'] = 'not-found'
        ota.install(ROOT)
        self.probe.assert_not_called()
        self.props['LoadState'] = 'loaded'
        self.props['ExecStart'] = '/some/custom/command'
        with self.assertRaisesRegex(RuntimeError, 'custom ExecStart'):
            ota.install(ROOT)

    def test_failed_entrypoint_write_leaves_original_runnable(self):
        real = ota.replace_file
        def fail(path, data, metadata):
            if path == self.entry:
                raise OSError('disk full')
            real(path, data, metadata)
        with patch.object(ota, 'replace_file', side_effect=fail):
            with self.assertRaises(OSError):
                ota.install(ROOT)
        self.assertEqual(self.entry.read_bytes(), b'old standalone server\n')
        self.assertEqual((self.app / '.server-before-ota.py').read_bytes(), b'old standalone server\n')


if __name__ == '__main__':
    unittest.main()
