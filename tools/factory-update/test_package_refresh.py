import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SPEC = importlib.util.spec_from_file_location('factory_refresh_packager', Path(__file__).with_name('package.py'))
packager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(packager)


class PackageRefreshTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.template = self.root / 'template'
        self.template.mkdir()
        for name in ('Install-Board.py', 'Update-MicroDuck.ps1', 'Update-MicroDuck.cmd',
                     'Update-MicroDuck-Quick.cmd', 'MicroDuck.SshSession.exe', 'README.txt', 'speech-prepare.py'):
            (self.template / name).write_text(name, encoding='utf-8')
        self.artifact = self.root / 'daemon.tar.zst'
        self.artifact.write_text('0.10.6', encoding='utf-8')
        self.apk = self.root / 'MicroDuck.apk'
        self.apk.write_bytes(b'new APK')
        self.output = self.root / 'dist' / 'MicroDuck-Factory'
        self.archive = self.output.with_suffix('.zip')
        self.backups = self.output.with_name(self.output.name + '-backups')
        self.enterContext(patch.object(packager, 'TEMPLATE', self.template))
        self.enterContext(patch.object(packager, 'unpack', side_effect=self.unpack))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    @staticmethod
    def unpack(artifact, output):
        version = artifact.read_text(encoding='utf-8')
        (output / 'version.toml').write_text(f'version = "{version}"\n', encoding='utf-8')
        (output / 'speech').mkdir()
        for name in ('bin/robotd', 'bin/mediad', 'bin/configd', 'systemd/configd.service',
                     'bin/updaterd', 'bin/robotctl', 'scripts/robot-sync-config', 'scripts/duck_app_server.py',
                     'bin/voiced', 'systemd/voiced.service'):
            path = output / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(version, encoding='utf-8')

    def package(self, **kwargs):
        packager.package(self.artifact, self.apk, self.output, **kwargs)

    def previous_kit(self):
        self.package()
        (self.output / 'manually-edited.txt').write_text('preserve me', encoding='utf-8')
        self.previous_zip = self.archive.read_bytes()
        self.artifact.write_text('0.10.7', encoding='utf-8')

    def assert_previous_intact(self):
        self.assertEqual((self.output / 'bin' / 'robotd').read_text(), '0.10.6')
        self.assertEqual((self.output / 'manually-edited.txt').read_text(), 'preserve me')
        self.assertEqual(self.archive.read_bytes(), self.previous_zip)

    def test_default_refuses_existing_directory_or_zip(self):
        self.previous_kit()
        with self.assertRaises(FileExistsError):
            self.package()
        self.assert_previous_intact()
        other = self.root / 'ZIP-only'
        other.with_suffix('.zip').write_bytes(b'keep ZIP')
        with self.assertRaises(FileExistsError):
            packager.package(self.artifact, self.apk, other)
        self.assertEqual(other.with_suffix('.zip').read_bytes(), b'keep ZIP')

    def test_refresh_removes_stale_files_and_keeps_no_old_kit_or_zip(self):
        self.previous_kit()
        self.package(replace=True)
        self.assertEqual((self.output / 'bin' / 'robotd').read_text(), '0.10.7')
        self.assertFalse((self.output / 'manually-edited.txt').exists())
        self.assertCountEqual(self.output.parent.iterdir(), [self.output, self.archive])
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(archive.read('MicroDuck-Factory/bin/robotd'), b'0.10.7')
            self.assertNotIn('MicroDuck-Factory/manually-edited.txt', archive.namelist())
        self.package(replace=True)
        self.assertCountEqual(self.output.parent.iterdir(), [self.output, self.archive])

    def test_failed_unpack_or_validation_leaves_old_kit_untouched(self):
        self.previous_kit()
        with patch.object(packager, 'unpack', side_effect=OSError('unpack failed')):
            with self.assertRaisesRegex(OSError, 'unpack failed'):
                self.package(replace=True)
        self.assert_previous_intact()
        self.artifact.write_text('not-a-version', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'stable release version'):
            self.package(replace=True)
        self.assert_previous_intact()
        self.assertFalse(self.backups.exists())

    def test_failed_zip_build_leaves_old_kit_untouched(self):
        self.previous_kit()
        with patch.object(packager.zipfile, 'ZipFile', side_effect=OSError('ZIP disk full')):
            with self.assertRaisesRegex(OSError, 'ZIP disk full'):
                self.package(replace=True)
        self.assert_previous_intact()
        self.assertFalse(self.backups.exists())

    def test_failed_zip_publish_restores_both_old_targets(self):
        self.previous_kit()
        rename = Path.rename

        def fail_new_zip(source, target):
            if source.name == self.archive.name and source.parent.name.startswith('.factory-package-'):
                raise OSError('ZIP rename failed')
            return rename(source, target)

        with patch.object(Path, 'rename', fail_new_zip):
            with self.assertRaisesRegex(OSError, 'ZIP rename failed'):
                self.package(replace=True)
        self.assert_previous_intact()
        self.assertCountEqual(self.output.parent.iterdir(), [self.output, self.archive])

    def test_failed_restore_leaves_originals_for_manual_recovery(self):
        self.previous_kit()
        rename = Path.rename

        def fail_install_and_restore(source, target):
            if target == self.archive:
                raise OSError('ZIP destination locked')
            return rename(source, target)

        with patch.object(Path, 'rename', fail_install_and_restore):
            with self.assertRaisesRegex(RuntimeError, 'restore errors') as raised:
                self.package(replace=True)
        saved, = self.output.parent.glob('.factory-previous-*')
        self.assertIn(str(saved), str(raised.exception))
        self.assertEqual((saved / self.archive.name).read_bytes(), self.previous_zip)
        self.assertEqual((self.output / 'manually-edited.txt').read_text(), 'preserve me')

    def test_unrelated_zip_cannot_be_discarded(self):
        self.output.parent.mkdir()
        with zipfile.ZipFile(self.archive, 'w') as archive:
            archive.writestr('important.txt', b'keep')
        original = self.archive.read_bytes()
        with self.assertRaisesRegex(ValueError, 'factory-kit markers'):
            self.package(replace=True)
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertFalse(self.output.exists())

    def test_sources_inside_previous_kit_are_staged_before_replacement(self):
        self.previous_kit()
        self.artifact = self.output / 'daemon.tar.zst'
        self.artifact.write_text('0.10.7', encoding='utf-8')
        self.apk = self.output / 'APK' / self.apk.name
        self.package(replace=True)
        self.assertEqual((self.output / 'bin' / 'robotd').read_text(), '0.10.7')
        self.assertEqual(self.apk.read_bytes(), b'new APK')
        self.assertFalse(self.artifact.exists())
        self.assertCountEqual(self.output.parent.iterdir(), [self.output, self.archive])

    def test_dangerous_roots_source_overlap_and_unrelated_directory_are_rejected(self):
        for output in (Path.cwd(), Path.home(), self.root, self.template):
            with self.subTest(output=output), self.assertRaises(ValueError):
                packager.package(self.artifact, self.apk, output, replace=True)
        self.output.mkdir(parents=True)
        (self.output / 'source.py').write_text('user source', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'factory-kit markers'):
            self.package(replace=True)
        self.assertEqual((self.output / 'source.py').read_text(), 'user source')

    def test_output_zip_cannot_also_be_an_input(self):
        self.output.parent.mkdir()
        self.archive.write_bytes(b'input APK')
        with self.assertRaisesRegex(ValueError, 'source file'):
            packager.package(self.artifact, self.archive, self.output, replace=True)
        self.assertEqual(self.archive.read_bytes(), b'input APK')

    def test_symlink_targets_and_ancestors_are_rejected(self):
        target = self.root / 'elsewhere'
        target.mkdir()
        alias = self.root / 'alias'
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest('Symlink creation is unavailable')
        for output in (alias, alias / 'kit'):
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, 'symlink'):
                packager.package(self.artifact, self.apk, output, replace=True)
        self.output.parent.mkdir()
        self.archive.symlink_to(self.apk)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.package(replace=True)
        self.assertEqual(self.apk.read_bytes(), b'new APK')

    def test_refresh_ignores_legacy_backup_symlink(self):
        self.previous_kit()
        elsewhere = self.root / 'elsewhere'
        elsewhere.mkdir()
        try:
            self.backups.symlink_to(elsewhere, target_is_directory=True)
        except OSError:
            self.skipTest('Symlink creation is unavailable')
        self.package(replace=True)
        self.assertTrue(self.backups.is_symlink())
        self.assertEqual(list(elsewhere.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
