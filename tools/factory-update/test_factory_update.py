import importlib.util
import base64
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load('factory_installer', ROOT / 'Install-Board.py')
packager = load('factory_packager', ROOT / 'package.py')


class FactoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.upload = self.root / 'upload'
        self.release = self.root / 'daemon/releases/0.10.4'
        self.release.mkdir(parents=True)
        self.current = self.root / 'daemon/current'
        self.current.symlink_to(self.release)
        self.config = self.root / 'etc/robotd.toml'
        self.backups = self.root / 'backups'
        self.backups.mkdir()
        self.write(self.release / 'version.toml', 'version = "0.10.4"\n')
        self.write(self.config, 'value = "old"\n')
        for name in installer.BINARIES:
            self.write(self.upload / 'bin' / name, 'new ' + name)
        self.write(self.upload / 'deploy/robotd.toml', 'value = "manually edited"\n')
        self.write(self.upload / 'policies/custom.onnx', 'manually changed ONNX')
        self.write(self.upload / 'tools/servo-web/server.py', '# current servo web')
        self.write(self.upload / 'scripts/servo-web-launcher.py', '# launcher')
        self.write(self.release / 'bin/robotd', 'old robotd')
        self.write(self.release / 'policies/custom.onnx', 'old ONNX')
        self.locks = {self.config, self.release / 'bin/robotd', self.release / 'policies/custom.onnx'}
        for name, value in [('CURRENT', self.current), ('CONFIG', self.config), ('BACKUPS', self.backups)]:
            self.start_patch(patch.object(installer, name, value))
        self.start_patch(patch.object(installer, 'is_immutable', side_effect=lambda p: p in self.locks))
        self.start_patch(patch.object(installer, 'set_immutable', side_effect=self.set_lock))
        self.start_patch(patch.object(installer, 'servo_targets', return_value={}))
        self.services = self.start_patch(patch.object(installer, 'systemctl', side_effect=self.systemctl))
        self.start_patch(patch.object(installer.subprocess, 'run'))

    def start_patch(self, context):
        mock = context.start()
        self.addCleanup(context.stop)
        return mock

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def set_lock(self, path, enabled):
        (self.locks.add if enabled else self.locks.discard)(path)

    def systemctl(self, *args):
        if 'ExecStart' in args:
            return f'path={self.current}/bin/robotd ;'
        if 'ActiveState' in args:
            return 'inactive'
        return ''

    def test_success_accepts_edits_and_unlocks_only_models_and_config(self):
        installer.apply(self.upload, {})
        self.assertIn('manually edited', self.config.read_text())
        self.assertEqual((self.release / 'policies/custom.onnx').read_text(), 'manually changed ONNX')
        self.assertEqual(self.locks, {self.release / 'bin/robotd'})
        self.assertEqual((self.release / 'bin/mediad').read_text(), 'new mediad')
        self.assertIn('0.10.4', (self.release / 'version.toml').read_text())
        self.assertFalse(any(call.args[0] == 'start' for call in self.services.call_args_list))

    def test_copy_failure_restores_content_and_original_locks(self):
        original = installer.copy_atomic
        failed = False

        def fail_once(path, source, mode):
            nonlocal failed
            if path.name == 'robotd' and not failed:
                failed = True
                raise OSError('simulated disk error')
            return original(path, source, mode)

        with patch.object(installer, 'copy_atomic', side_effect=fail_once):
            with self.assertRaisesRegex(RuntimeError, 'Restored the previous files'):
                installer.apply(self.upload, {})
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'old robotd')
        self.assertEqual((self.release / 'policies/custom.onnx').read_text(), 'old ONNX')
        self.assertEqual(self.config.read_text(), 'value = "old"\n')
        self.assertEqual(self.locks, {self.config, self.release / 'bin/robotd', self.release / 'policies/custom.onnx'})
        self.assertFalse((self.release / 'bin/mediad').exists())

    def test_payload_requires_complete_binaries_and_rejects_links(self):
        (self.upload / 'bin/mediad').unlink()
        with self.assertRaisesRegex(RuntimeError, 'bin/mediad'):
            installer.payload_files(self.upload)
        self.write(self.upload / 'bin/mediad', 'current')
        (self.upload / 'policies/escape.onnx').symlink_to(self.config)
        with self.assertRaisesRegex(RuntimeError, 'symlink'):
            installer.payload_files(self.upload)


class PackageTests(unittest.TestCase):
    def test_remote_receiver_uploads_and_runs_installer_as_a_file(self):
        launcher = (ROOT / 'Update-MicroDuck.ps1').read_text(encoding='utf-8-sig')
        remote = re.search(r"\$remote = @'\n(.*?)\n'@", launcher, re.S).group(1)
        files = {
            'Install-Board.py': (
                "from pathlib import Path\nimport sys\n"
                "root = Path(sys.argv[1])\n"
                "assert Path(__file__) == root / 'Install-Board.py'\n"
                "assert (root / 'bin/robotd').read_bytes() == b'\\x00\\xfffixture\\n'\n"
                "assert (root / 'deploy/robotd.toml').read_text() == 'value = 42\\n'\n"
                "print('fixture installer completed')\n"
            ).encode(),
            'bin/robotd': b'\x00\xfffixture\n',
            'deploy/robotd.toml': b'value = 42\n',
        }
        receive = '\n'.join(f'receive {base64.b64encode(name.encode()).decode()} {len(data)}'
                            for name, data in files.items())
        remote = remote.replace('__RECEIVE__', receive)
        # Exercise the real receiver with a harmless installer, without privilege elevation.
        remote = remote.replace("sudo -S -p '' /usr/bin/python3", '/usr/bin/python3')
        self.assertNotIn('sudo ', remote)
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(['sh', '-c', remote],
                                    input=b'\nfixture-password\n' + b''.join(files.values()),
                                    env=dict(os.environ, HOME=directory), capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertIn(b'fixture installer completed', result.stdout)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_tar_traversal_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive_path = root / 'bad.tar.zst'
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                entry = tarfile.TarInfo('../escape')
                entry.size = 3
                archive.addfile(entry, io.BytesIO(b'bad'))
            archive_path.write_bytes(subprocess.check_output(['zstd', '-c'], input=stream.getvalue()))
            with self.assertRaisesRegex(ValueError, 'Unsafe archive path'):
                packager.unpack(archive_path, root / 'output')
            self.assertFalse((root / 'escape').exists())

    def test_factory_speech_accepts_changed_model_without_manifest(self):
        speech = load('factory_speech', ROOT / 'speech-prepare.py')
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory)
            spec = {name: name + '.onnx' for name in ('encoder', 'decoder', 'joiner', 'tokens', 'lexicon')}
            for name in [*spec.values(), 'keywords.txt', 'keywords_raw.txt']:
                (model / name).write_bytes(b'changed by factory')
            self.assertEqual(speech.verify(model, 'custom', spec), {'model_id': 'custom'})


if __name__ == '__main__':
    unittest.main()
