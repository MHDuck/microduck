"""Exercise OTA config transitions and interrupted writes in a temporary filesystem."""
from contextlib import chdir
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if sys.platform == 'linux':
    loader = importlib.machinery.SourceFileLoader('robot_sync_config', str(ROOT / 'scripts/robot-sync-config'))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    sync = importlib.util.module_from_spec(spec)
    loader.exec_module(sync)


@unittest.skipUnless(sys.platform == 'linux', 'OTA hooks run on Linux/WSL')
class ConfigUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / 'etc/robotd.toml'
        self.config.parent.mkdir()
        self.config.write_bytes(b'[bus]\nport = "original"\n')
        self.config.chmod(0o640)
        self.state = self.root / 'state/state.json'
        self.old = self.release('old', None)
        self.new = self.release('new', b'[bus]\r\nport = "updated"\r\n')
        self.current = self.root / 'current'
        self.switch(self.old)

    def release(self, name, config):
        directory = self.root / name
        directory.mkdir()
        if config is not None:
            (directory / 'deploy').mkdir()
            (directory / 'deploy/robotd.toml').write_bytes(config)
        return directory

    def switch(self, release):
        self.current.unlink(missing_ok=True)
        self.current.symlink_to(release, target_is_directory=True)

    def apply(self, prepare=False):
        with chdir(self.new):
            sync.synchronize(self.config, self.current, self.state, prepare=prepare)

    def protected_config(self, enabled=True):
        self.protection = enabled
        self.attr_calls = []
        self.fail_attr = None
        real_replace = sync.os.replace

        def attr_command(command, **kwargs):
            self.assertEqual(command[-1], str(self.config))
            if command[0] == 'lsattr':
                return subprocess.CompletedProcess(command, 0,
                    stdout=('----i--------' if self.protection else '-------------') + ' ' + str(self.config))
            self.assertEqual(command[0], 'chattr')
            self.attr_calls.append(command[1])
            if command[1] == self.fail_attr:
                raise subprocess.CalledProcessError(1, command)
            self.protection = command[1] == '+i'

        def guarded_replace(source, destination):
            if destination == self.config and self.protection:
                raise PermissionError('immutable configuration')
            return real_replace(source, destination)

        for mock in [patch.object(sync.subprocess, 'run', side_effect=attr_command),
                     patch.object(sync.os, 'replace', side_effect=guarded_replace)]:
            mock.start()
            self.addCleanup(mock.stop)

    def test_shipped_policy_defaults_match_installed_files_and_model_worker(self):
        policy = tomllib.loads((ROOT / 'deploy/robotd.toml').read_text(encoding='utf-8'))['policy']
        worker = importlib.util.spec_from_file_location('model_worker', ROOT / 'APP/board/duck_app_server.py')
        module = importlib.util.module_from_spec(worker)
        worker.loader.exec_module(module)
        self.assertEqual(module.DEFAULT_MODELS, sync.POLICY_DEFAULTS)
        for slot, name in sync.POLICY_DEFAULTS.items():
            self.assertEqual(Path(policy[slot]).name, name)
            self.assertTrue((ROOT / 'policies' / name).is_file())

    def test_missing_or_malformed_primary_does_not_block_restart_upgrade_or_rollback(self):
        original = self.config.read_bytes()
        for raw in (None, b'{', b'{}', b'\xff', b'{"active":"","pending":null,"configs":{"":{}}}'):
            with self.subTest(raw=raw):
                self.state.parent.mkdir(exist_ok=True)
                self.state.unlink(missing_ok=True)
                self.state.with_suffix('.backup.json').unlink(missing_ok=True)
                if raw:
                    self.state.write_bytes(raw)
                self.apply()
                self.assertEqual(self.config.read_bytes(), original)
                self.state.write_bytes(b'{')
                self.apply(prepare=True)
                self.assertTrue(self.state.with_suffix('.json.damaged').exists())
                self.switch(self.new)
                self.apply()
                self.state.unlink()
                self.switch(self.old)
                self.apply()
                self.assertEqual(self.config.read_bytes(), original)

    def test_mirror_keeps_pending_relock_and_old_config(self):
        self.protected_config()
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        self.fail_attr = '+i'
        with self.assertRaises(subprocess.CalledProcessError):
            self.apply()
        self.state.write_bytes(b'{')
        self.fail_attr = None
        self.switch(self.old)
        self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.config.read_bytes(), original)

    def test_custom_policy_paths_survive_update_and_rollback(self):
        custom = self.root / '我的步态 test.onnx'
        custom.write_bytes(b'customer')
        original = (f'[policy]\nwalk = "{custom}"\nroller = "/absent/old.onnx"\n'
                    'stand = "none"\n[bus]\nport = "old"\n').encode()
        self.config.write_bytes(original)
        shipped = (ROOT / 'deploy/robotd.toml').read_bytes()
        (self.new / 'deploy/robotd.toml').write_bytes(shipped)
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        expected = tomllib.loads(shipped.decode())
        expected['policy'].update(walk=str(custom), stand='none')
        self.assertEqual(tomllib.loads(self.config.read_text()), expected)
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)

    def test_ota_with_interrupted_model_library_keeps_new_configuration(self):
        library = self.root / 'web-models'
        library.mkdir()
        previous = b'[policy]\nwalk = "/previous/walk.onnx"\n'
        self.config.write_bytes(previous)
        (library / 'model-before-apply.toml').write_bytes(previous)
        marker = library / 'transaction.json'
        marker.write_bytes(b'\xff' * 91)
        tested = (ROOT / 'deploy/robotd.toml').read_bytes()
        (self.new / 'deploy/robotd.toml').write_bytes(tested)
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.assertTrue(marker.exists())
        self.assertEqual(self.config.read_bytes(), tested)
        worker = (ROOT / 'APP/board/duck_app_server.py').read_text(encoding='utf-8')
        run = subprocess.run([sys.executable, '-I', '-B', '-c', worker, '--simulate',
                              '--data', str(library), '--config', str(self.config),
                              '--model-request', 'list'], input=b'{}', capture_output=True, check=True, timeout=10)
        reply = json.loads(run.stdout)
        self.assertEqual(reply['status'], 200, reply)
        self.assertNotIn('recovery', reply['body'])
        self.assertFalse(marker.exists())
        self.assertEqual((library / 'transaction.interrupted.json').read_bytes(), b'\xff' * 91)
        self.assertEqual(self.config.read_bytes(), tested)
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), previous)

    def test_immutable_config_can_upgrade_and_rollback_with_protection_restored(self):
        self.protected_config()
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.config.read_bytes(), (self.new / 'deploy/robotd.toml').read_bytes())
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(self.protection)
        self.assertEqual(self.attr_calls, ['-i', '+i', '-i', '+i'])

    def test_mutable_config_is_not_made_immutable(self):
        self.protected_config(enabled=False)
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.assertFalse(self.protection)
        self.assertEqual(self.attr_calls, [])

    def test_failed_unlock_preserves_original_config(self):
        self.protected_config()
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        self.fail_attr = '-i'
        with self.assertRaises(subprocess.CalledProcessError):
            self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.config.read_bytes(), original)

    def test_failed_write_relocks_config_and_can_retry(self):
        self.protected_config()
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        real_write = sync.atomic_write

        def fail(path, data, mode):
            if path == self.config:
                raise OSError('disk full')
            return real_write(path, data, mode)

        with patch.object(sync, 'atomic_write', side_effect=fail):
            with self.assertRaises(OSError):
                self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.config.read_bytes(), original)
        self.apply()
        self.assertTrue(self.protection)

    def test_failed_relock_is_reported_and_prepare_keeps_recovery_intent(self):
        self.protected_config()
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        self.fail_attr = '+i'
        with self.assertRaises(subprocess.CalledProcessError):
            self.apply()
        state = json.loads(self.state.read_text())
        self.assertTrue(state['immutable'])
        self.assertEqual(state['pending'], str(self.new))
        self.assertFalse(self.protection)
        self.apply(prepare=True)
        self.fail_attr = None
        self.switch(self.old)
        self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.config.read_bytes(), original)

    def test_power_loss_after_unlock_recovers_protection(self):
        self.protected_config()
        self.apply(prepare=True)
        self.switch(self.new)
        state = json.loads(self.state.read_text())
        state['pending'] = str(self.new)
        self.state.write_text(json.dumps(state))
        self.protection = False  # Previous process died after chattr -i.
        self.apply(prepare=True)
        self.apply()
        self.assertTrue(self.protection)
        self.assertEqual(self.attr_calls, ['+i'])

    def test_symlink_config_rejected_before_backup(self):
        self.config.unlink()
        other = self.root / 'unrelated'
        other.write_text('keep')
        self.config.symlink_to(other)
        with self.assertRaises(ValueError):
            self.apply(prepare=True)
        self.assertFalse(self.state.exists())
        self.assertEqual(other.read_text(), 'keep')

    def test_update_then_legacy_rollback_preserves_original_bytes_and_permissions(self):
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.assertEqual(self.config.read_bytes(), original)
        self.switch(self.new)
        self.apply()
        self.assertEqual(self.config.read_bytes(), (self.new / 'deploy/robotd.toml').read_bytes())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o640)

    def test_manual_edits_survive_restart_and_round_trip(self):
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        edited = b'[bus]\nport = "edited-on-board"\n'
        self.config.write_bytes(edited)
        self.apply()
        self.assertEqual(self.config.read_bytes(), edited)
        self.switch(self.old)
        self.apply()
        self.switch(self.new)
        self.apply()
        self.assertEqual(self.config.read_bytes(), edited)

    def test_power_loss_after_config_replace_keeps_original_backup_for_rollback(self):
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        real_write = sync.atomic_write

        def power_loss(path, data, mode):
            real_write(path, data, mode)
            if path == self.config:
                raise OSError('simulated power loss after replace')

        with patch.object(sync, 'atomic_write', side_effect=power_loss):
            with self.assertRaises(OSError):
                self.apply()
        self.assertIsNotNone(json.loads(self.state.read_text())['pending'])
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)

    def test_failed_replace_can_retry_without_losing_backup(self):
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        real_write = sync.atomic_write

        def fail_replace(path, data, mode):
            if path == self.config:
                raise OSError('simulated full filesystem')
            return real_write(path, data, mode)

        with patch.object(sync, 'atomic_write', side_effect=fail_replace):
            with self.assertRaises(OSError):
                self.apply()
        self.assertEqual(self.config.read_bytes(), original)
        self.apply()
        self.assertEqual(self.config.read_bytes(), (self.new / 'deploy/robotd.toml').read_bytes())
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)

    def test_absent_original_config_is_absent_again_after_rollback(self):
        self.config.unlink()
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.assertTrue(self.config.exists())
        self.switch(self.old)
        self.apply()
        self.assertFalse(self.config.exists())

    def test_invalid_toml_rejected_before_backup_or_overwrite(self):
        original = self.config.read_bytes()
        (self.new / 'deploy/robotd.toml').write_text('broken = [')
        with self.assertRaises(ValueError):
            self.apply(prepare=True)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.config.read_bytes(), original)

    def test_first_install_without_current_release(self):
        self.current.unlink()
        self.config.unlink()
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.assertEqual(self.config.read_bytes(), (self.new / 'deploy/robotd.toml').read_bytes())

    def test_a_second_prepare_does_not_replace_original_backup(self):
        original = self.config.read_bytes()
        self.apply(prepare=True)
        self.switch(self.new)
        self.apply()
        self.apply(prepare=True)
        self.switch(self.old)
        self.apply()
        self.assertEqual(self.config.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
