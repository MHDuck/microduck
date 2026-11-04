"""Exercise OTA config transitions and interrupted writes in a temporary filesystem."""
from contextlib import chdir
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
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
