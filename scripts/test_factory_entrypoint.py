"""Exercise the real WSL factory entrypoint using tiny local artifacts and a fake builder."""
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == 'linux' and shutil.which('zstd'), 'Requires Linux/WSL and zstd')
class FactoryEntrypointTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / '机器鸭 工厂 fixture'
        self.repo.mkdir()
        shutil.copyfile(ROOT / 'xh_push_factory.sh', self.repo / 'xh_push_factory.sh')
        (self.repo / 'speech').mkdir()
        for name in ('package.py', 'prepare.py'):
            shutil.copyfile(ROOT / 'speech' / name, self.repo / 'speech' / name)
        template = self.repo / 'tools/factory-update'
        template.mkdir(parents=True)
        for name in ('package.py', 'Install-Board.py', 'Update-MicroDuck.ps1',
                     'Update-MicroDuck.cmd', 'Update-MicroDuck-Quick.cmd',
                     'MicroDuck.SshSession.exe', 'README.txt', 'speech-prepare.py'):
            shutil.copyfile(ROOT / 'tools/factory-update' / name, template / name)
        self.write('Cargo.toml', '[workspace.package]\nversion = "9.8.7"\n')
        self.write('docs/releases/daemon-v9.8.7.md', 'fixture release notes\n')
        self.apk = self.write('dist/已测试 APP.apk', b'fixture APK')
        self.artifact = self.repo / 'dist/完整程序.tar.zst'
        self.payload = {
            'version.toml': b'version = "9.8.7"\n',
            'bin/robotd': b'fixture robotd',
            'bin/updaterd': b'fixture updaterd',
            'bin/robotctl': b'fixture robotctl',
            'scripts/robot-sync-config': b'fixture sync',
            'scripts/duck_app_server.py': b'fixture companion',
            'bin/mediad': b'fixture mediad',
            'bin/voiced': b'fixture voiced',
            'systemd/voiced.service': b'[Service]\nExecStart=/opt/robot/voice/bin/voiced\n',
            'bin/configd': b'fixture configd',
            'policies/rollerswalk_v1.0.onnx': b'fixture ONNX',
            'deploy/robotd.toml': b'[policy]\nmode = "walk"\n',
            'systemd/robotd.service': b'[Service]\nExecStart=/opt/robot/daemon/current/bin/robotd\n',
            'systemd/configd.service': b'[Service]\nExecStart=/opt/robot/daemon/current/bin/configd\n',
            'scripts/keyboard-control.py': b'# fixture keyboard\n',
            'speech/prepare.py': b'# replaced by the factory helper\n',
            'speech/catalog.json': b'{"default":"factory-test"}',
            'speech/keywords_raw.txt': b'word @word\r\n',
            'speech/models/factory-test/keywords_raw.txt': b'word @word\r\n',
        }
        self.write_artifact()
        self.customer = self.write('dist/manifest.json', b'keep customer manifest unchanged')
        self.output = self.repo / 'dist/MicroDuck-Factory'
        self.archive = self.output.with_suffix('.zip')
        self.backups = self.output.with_name(self.output.name + '-backups')
        self.builder_log = self.repo / 'builder-call.json'
        self.write('scripts/dev-push.sh', '#!/bin/sh\nexec python3 scripts/fake-builder.py "$@"\n')
        self.write('scripts/fake-builder.py', '''import json, os, pathlib, shutil, sys
repo = pathlib.Path.cwd().resolve()
output = pathlib.Path(os.environ.get('DUCK_PACKAGE_OUT', 'dist')).resolve()
assert output != repo and output.is_relative_to(repo), 'Fixture builder must stay inside its repository'
(repo / 'builder-call.json').write_text(json.dumps({
    'args': sys.argv[1:], 'output': str(output),
    'version': os.environ.get('DUCK_RELEASE_VERSION'),
    'testlog': os.environ.get('DUCK_BUILD_TESTLOG'),
    'notes': os.environ.get('DUCK_CHANGELOG_FILE')}))
if output.exists():
    shutil.rmtree(output)
output.mkdir(parents=True)
if os.environ.get('FACTORY_TEST_BUILD_FAIL') == '1':
    (output / 'partial-build').write_text('failed build')
    sys.exit(42)
shutil.copyfile(os.environ['FACTORY_TEST_ARTIFACT'], output / 'daemon-9.8.7.tar.zst')
''')
        fake_bin = self.repo / 'fake-bin'
        for command in ('ssh', 'scp', 'git', 'curl', 'minisign', 'powershell.exe'):
            blocked = self.write(f'fake-bin/{command}', '#!/bin/sh\necho "Unexpected external command: $0" >&2\nexit 99\n')
            blocked.chmod(0o755)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('DUCK_', 'GITEE_', 'FACTORY_TEST_'))}
        self.env.update(PATH=str(fake_bin) + os.pathsep + self.env['PATH'],
                        FACTORY_TEST_ARTIFACT=str(self.artifact))
        self.input_bytes = {path: path.read_bytes() for path in (self.apk, self.artifact, self.customer)}

    def write(self, name, content):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode('utf-8'))
        return path

    def write_artifact(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w') as archive:
            for name, data in self.payload.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        self.artifact.write_bytes(subprocess.check_output(['zstd', '-q', '-c'], input=buffer.getvalue()))

    def run_entrypoint(self, *args, fail_build=False, shell='bash'):
        return subprocess.run([shell, str(self.repo / 'xh_push_factory.sh'), *map(str, args)],
                              cwd=self.repo.parent, env=dict(self.env, FACTORY_TEST_BUILD_FAIL=str(int(fail_build))),
                              capture_output=True, text=True, timeout=30)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_inputs_preserved(self):
        for path, data in self.input_bytes.items():
            self.assertEqual(path.read_bytes(), data, str(path))

    def snapshot_kit(self):
        return ({path.relative_to(self.output): path.read_bytes()
                 for path in self.output.rglob('*') if path.is_file()}, self.archive.read_bytes())

    def test_default_build_is_unsigned_isolated_and_delivers_all_file_types(self):
        result = self.run_entrypoint('--apk', self.apk.relative_to(self.repo))
        self.assert_ok(result)
        call = json.loads(self.builder_log.read_text())
        self.assertEqual(call['args'], ['--package-only', '--unsigned'])
        self.assertEqual(call['version'], '9.8.7')
        self.assertEqual(call['testlog'], '0')
        self.assertEqual(call['notes'], 'docs/releases/daemon-v9.8.7.md')
        self.assertTrue(Path(call['output']).is_relative_to(self.repo / 'target'))
        self.assertFalse(Path(call['output']).exists(), 'Temporary build must be cleaned up')
        self.assert_inputs_preserved()
        for name, data in self.payload.items():
            if name != 'speech/prepare.py':
                self.assertEqual((self.output / name).read_bytes(), data)
        self.assertEqual((self.output / 'APK' / self.apk.name).read_bytes(), b'fixture APK')
        self.assertTrue((self.output / 'Update-MicroDuck.cmd').is_file())
        quick_launcher = 'Update-MicroDuck-Quick.cmd'
        launcher_bytes = (ROOT / 'tools/factory-update' / quick_launcher).read_bytes()
        self.assertEqual((self.output / quick_launcher).read_bytes(), launcher_bytes)
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(archive.read('MicroDuck-Factory/policies/rollerswalk_v1.0.onnx'), b'fixture ONNX')
            self.assertEqual(archive.read(f'MicroDuck-Factory/{quick_launcher}'), launcher_bytes)

    def test_factory_build_ignores_testlog_from_developer_shell(self):
        self.env['DUCK_BUILD_TESTLOG'] = '1'
        self.assert_ok(self.run_entrypoint('--apk', self.apk))
        self.assertEqual(json.loads(self.builder_log.read_text())['testlog'], '0')

    def test_explicit_artifact_bypasses_builder_and_sh_reexecutes_bash(self):
        result = self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk,
                                     fail_build=True, shell='sh')
        self.assert_ok(result)
        self.assertFalse(self.builder_log.exists())
        self.assert_inputs_preserved()
        self.assertTrue(self.archive.is_file())

    def test_ota_voice_unit_layout_and_required_recovery_files(self):
        self.payload['systemd/auxiliary/voiced.service'] = self.payload.pop('systemd/voiced.service')
        self.write_artifact()
        self.assert_ok(self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk))
        self.assertTrue((self.output / 'systemd/voiced.service').is_file())
        for name in ('scripts/robot-sync-config', 'scripts/duck_app_server.py', 'bin/updaterd'):
            with self.subTest(name=name), patch.dict(self.payload, {name: b''}):
                self.write_artifact()
                result = self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)

    def test_missing_model_service_unit_blocks_factory_package(self):
        del self.payload['systemd/configd.service']
        self.write_artifact()
        result = self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('systemd/configd.service', result.stderr)
        self.assertFalse(self.output.exists())

    def test_incomplete_voice_or_bundled_identity_blocks_publication(self):
        for name, content in [('bin/voiced', b''), ('systemd/voiced.service', b''),
                              ('deploy/voiced.json', b'{}'), ('bin/xiaozhi_config.json', b'{}')]:
            with self.subTest(name=name), patch.dict(self.payload, {name: content}):
                self.write_artifact()
                result = self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())

    def test_old_artifact_with_mixed_keyword_files_is_rejected_before_factory_build(self):
        self.payload['speech/keywords_raw.txt'] = b'word @word\n'
        self.write_artifact()
        result = self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('packaged speech keywords differ', result.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.builder_log.exists())

    def test_refresh_discards_old_kit_after_reading_inputs_inside_it(self):
        self.assert_ok(self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk))
        self.write('dist/MicroDuck-Factory/工厂手动修改.txt', b'stale factory edits')
        old_artifact = self.output / 'input archive.tar.zst'
        shutil.copyfile(self.artifact, old_artifact)
        old_apk = self.output / 'APK' / self.apk.name
        result = self.run_entrypoint('--artifact', old_artifact, '--apk', old_apk)
        self.assert_ok(result)
        self.assertFalse(self.backups.exists())
        self.assertFalse(list(self.output.parent.glob('.factory-*')))
        with zipfile.ZipFile(self.archive) as archive:
            self.assertEqual(archive.read('MicroDuck-Factory/bin/robotd'), b'fixture robotd')
        self.assertFalse((self.output / '工厂手动修改.txt').exists())
        self.assertFalse(old_artifact.exists())
        self.assertEqual(old_apk.read_bytes(), b'fixture APK')
        self.assert_inputs_preserved()
        self.assertFalse(self.builder_log.exists())

    def test_failed_build_keeps_factory_kit_zip_and_customer_dist_files(self):
        self.assert_ok(self.run_entrypoint('--artifact', self.artifact, '--apk', self.apk))
        self.write('dist/MicroDuck-Factory/manually-edited.txt', b'keep this too')
        before = self.snapshot_kit()
        result = self.run_entrypoint('--apk', self.apk, fail_build=True)
        self.assertEqual(result.returncode, 42, result.stdout + result.stderr)
        self.assertEqual(self.snapshot_kit(), before)
        self.assert_inputs_preserved()
        self.assertFalse(self.backups.exists(), 'Failed build must not start replacement')
        call = json.loads(self.builder_log.read_text())
        self.assertFalse(Path(call['output']).exists())

    def test_missing_or_empty_inputs_are_rejected_before_builder(self):
        empty = self.write('dist/empty-input', b'')
        missing = self.repo / 'dist/missing input'
        for args in (('--apk', missing), ('--apk', empty),
                     ('--artifact', missing, '--apk', self.apk),
                     ('--artifact', empty, '--apk', self.apk)):
            with self.subTest(args=args):
                result = self.run_entrypoint(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('not found or empty', result.stderr)
                self.assertFalse(self.builder_log.exists())
                self.assertFalse((self.repo / 'target').exists())
                self.assert_inputs_preserved()


if __name__ == '__main__':
    unittest.main()
