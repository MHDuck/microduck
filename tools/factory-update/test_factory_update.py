import importlib.util
import base64
import errno
import fcntl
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


class HealthTests(unittest.TestCase):
    def test_unknown_hardware_mode_is_not_an_invalid_model(self):
        reason = '运动模式未确认，请托稳鸭子并卸力，按实际硬件重新选择 walk 或 roller'
        replies = [{'healthy': False, 'reason': 'starting'}, {'unavailable': reason}, {'mode': 'unknown'},
                   {'healthy': False, 'degraded': True, 'reason': reason}, {'unavailable': reason}, {'mode': 'unknown'}]
        with patch.object(installer, 'rpc', side_effect=replies) as rpc, patch.object(installer, 'report') as logs:
            installer.wait_robot('socket', True)
            self.assertEqual(rpc.call_count, 6)
            self.assertIn('尚未验收运动', logs.call_args.args[0])

    def test_read_only_policy_probe_rejects_unavailable_and_allows_hardware_diagnostics(self):
        with patch.object(installer, 'rpc', side_effect=[{'healthy': False}, {'unavailable': 'bad model'}]):
            with self.assertRaisesRegex(installer.PolicyUnavailable, 'bad model'):
                installer.wait_robot('socket', True)
        with patch.object(installer, 'rpc', side_effect=[{'healthy': False, 'degraded': True}, {}]) as rpc, \
                patch.object(installer, 'report') as logs:
            installer.wait_robot('socket', True)
            self.assertEqual([c.args[1] for c in rpc.call_args_list], ['robot.health', 'robot.subscribe'])
            self.assertIn('degraded', logs.call_args.args[0])


class FactoryTests(unittest.TestCase):
    QUICK_FILES = ('bin/robotd', 'bin/mediad', 'bin/configd', 'systemd/configd.service',
                   'deploy/robotd.toml', 'scripts/keyboard-control.py', 'scripts/robot-sync-config', 'policies/custom.onnx')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.upload = self.root / 'upload'
        self.release = self.root / 'daemon/releases/0.10.4'
        self.release.mkdir(parents=True)
        self.current = self.root / 'daemon/current'
        self.current.symlink_to(self.release)
        self.installed_web = self.root / 'home/radxa/microduck/tools/servo-web'
        self.companion = self.root / 'opt/duck-app/duck_app_server.py'
        self.config = self.root / 'etc/robotd.toml'
        self.unit_dir = self.root / 'etc/systemd/system'
        self.sysusers_dir = self.root / 'usr/lib/sysusers.d'
        self.sbin_dir = self.root / 'usr/local/sbin'
        self.backups = self.root / 'backups'
        self.backups.mkdir()
        self.write(self.release / 'version.toml', 'version = "0.10.4"\n')
        self.write(self.config, 'value = "old"\n')
        for name in ('robotd', 'mediad', 'configd'):
            self.write(self.upload / 'bin' / name, 'new ' + name)
        self.write(self.upload / 'systemd/configd.service', 'new configd unit')
        self.write(self.upload / 'deploy/robotd.toml', 'value = "manually edited"\n')
        self.write(self.upload / 'policies/custom.onnx', 'manually changed ONNX')
        self.write(self.upload / 'tools/servo-web/server.py', '# current servo web')
        self.write(self.upload / 'scripts/servo-web-launcher.py', '# launcher')
        self.write(self.upload / 'scripts/keyboard-control.py', '# keyboard')
        self.write(self.upload / 'scripts/robot-sync-config', (ROOT.parents[1] / 'scripts/robot-sync-config').read_text())
        self.write(self.release / 'bin/robotd', 'old robotd')
        self.write(self.release / 'policies/custom.onnx', 'old ONNX')
        self.locks = {self.config, self.release / 'bin/robotd', self.release / 'policies/custom.onnx'}
        self.events = []
        self.states = {}
        for name, value in [('CURRENT', self.current), ('CONFIG', self.config), ('BACKUPS', self.backups),
                            ('UNIT_DIR', self.unit_dir), ('SYSUSERS_DIR', self.sysusers_dir),
                            ('SBIN_DIR', self.sbin_dir), ('COMPANION_SCRIPT', self.companion)]:
            self.start_patch(patch.object(installer, name, value))
        self.start_patch(patch.object(installer, 'is_immutable', side_effect=lambda p: p in self.locks))
        self.start_patch(patch.object(installer, 'set_immutable', side_effect=self.set_lock))
        self.services = self.start_patch(patch.object(installer, 'systemctl', side_effect=self.systemctl))
        self.wait_robot = self.start_patch(patch.object(installer, 'wait_robot'))
        self.start_patch(patch.object(installer.subprocess, 'run'))
        original_copy = installer.copy_atomic

        def copy_inside_fixture(path, source, mode):
            self.assertTrue(path.resolve().is_relative_to(self.root), f'Unexpected write outside fixture: {path}')
            self.events.append(('copy', path))
            return original_copy(path, source, mode)

        self.start_patch(patch.object(installer, 'copy_atomic', side_effect=copy_inside_fixture))

    def start_patch(self, context):
        mock = context.start()
        self.addCleanup(context.stop)
        return mock

    @staticmethod
    def write(path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def set_lock(self, path, enabled):
        self.events.append(('lock' if enabled else 'unlock', path))
        (self.locks.add if enabled else self.locks.discard)(path)

    def systemctl(self, *args):
        self.events.append(('systemctl', *args))
        if 'LoadState' in args:
            return 'loaded' if self.installed_web.is_dir() else 'not-found'
        if 'WorkingDirectory' in args:
            return str(self.installed_web)
        if 'User' in args:
            return 'radxa'
        if 'ExecStart' in args:
            if args[1] == installer.SERVO_WEB:
                return f'path=/usr/bin/python3 ; argv[]=/usr/bin/python3 {self.installed_web}/server.py ;'
            return f'path={self.current}/bin/robotd ;'
        if 'ActiveState' in args:
            return self.states.get(args[-1], 'inactive')
        return ''

    def quick_upload(self):
        quick = self.root / 'quick'
        for name in self.QUICK_FILES:
            self.write(quick / name, (self.upload / name).read_text())
        return quick

    def install_default_models(self):
        import runpy
        shared = runpy.run_path(str(self.upload / 'scripts/robot-sync-config'))
        for filename in shared['POLICY_DEFAULTS'].values():
            self.write(self.release / 'policies' / filename, 'retained board model')

    def voice_upload(self):
        self.write(self.upload / 'bin/voiced', 'new voiced')
        self.write(self.upload / 'systemd/voiced.service', 'new voice unit')
        for name, path in [('VOICE_BIN', 'opt/robot/voice/bin/voiced'),
                           ('VOICE_CONFIG', 'etc/voiced.json'), ('LEGACY_VOICE', 'home/legacy.json'),
                           ('VOICE_SOCKET', 'run/voice.sock')]:
            self.start_patch(patch.object(installer, name, self.root / path))
        self.start_patch(patch.object(installer, 'missing_voice_packages', return_value=[]))
        self.start_patch(patch.object(installer, 'device_mac', return_value='02:00:00:00:00:01'))
        self.start_patch(patch.object(installer.shutil, 'chown'))
        self.start_patch(patch.object(installer, 'rpc', return_value={'enabled': False, 'state': 'disabled'}))

    def test_restrictive_umask_and_leftover_root_only_voice_directories(self):
        self.voice_upload()
        root = installer.VOICE_BIN.parent.parent
        root.parent.mkdir(parents=True, exist_ok=True)
        parent_mode = root.parent.stat().st_mode
        mask = os.umask(0o077)
        try:
            installer.apply(self.upload, {})
            for path in (root, root / 'bin'):
                self.assertEqual(path.stat().st_mode & 0o777, 0o750)
                installer.shutil.chown.assert_any_call(path, user='root', group='voiced')
                path.chmod(0o700)
            installer.VOICE_BIN.unlink()
            installer.install_voice_only(self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
            for path in (root, root / 'bin'):
                self.assertEqual(path.stat().st_mode & 0o777, 0o750)
            self.assertEqual(root.parent.stat().st_mode, parent_mode)
            self.assertEqual(installer.VOICE_CONFIG.stat().st_mode & 0o777, 0o640)
        finally:
            os.umask(mask)
        checks = [(call.args[0][-2:], call.kwargs) for call in installer.subprocess.run.call_args_list
                  if 'user' in call.kwargs]
        voice = dict(check=True, user='voiced', group='mediad', extra_groups=['voiced', 'audio'])
        media = dict(check=True, user='mediad', group='mediad', extra_groups=[])
        self.assertEqual(checks, [
            ([str(installer.VOICE_BIN), str(os.X_OK)], voice),
            ([str(installer.VOICE_CONFIG), str(os.R_OK)], voice),
            ([str(installer.VOICE_SOCKET), str(os.W_OK)], media),
        ] * 2)

    def test_reject_voice_directory_symlink_before_service_stop(self):
        self.voice_upload()
        root = installer.VOICE_BIN.parent.parent
        root.mkdir(parents=True)
        other = self.root / 'other'
        other.mkdir(mode=0o700)
        (root / 'bin').symlink_to(other, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, 'Unexpected XiaoZhi directory'):
            installer.apply(self.upload, {})
        self.assertFalse(any(e[:2] == ('systemctl', 'stop') for e in self.events))
        self.assertEqual(other.stat().st_mode & 0o777, 0o700)
        self.assertFalse((other / 'voiced').exists())

    def test_voice_exec_access_failure_rolls_back_without_starting_voice(self):
        self.voice_upload()
        def deny_exec(args, **kwargs):
            if args[-2:] == [str(installer.VOICE_BIN), str(os.X_OK)]:
                raise subprocess.CalledProcessError(1, args)
        installer.subprocess.run.side_effect = deny_exec
        with self.assertRaisesRegex(RuntimeError, 'access check failed for voiced.*Restored'):
            installer.apply(self.upload, {})
        self.assertNotIn(('systemctl', 'start', installer.VOICE), self.events)
        self.assertFalse(installer.VOICE_BIN.exists())
        self.assertEqual(self.config.read_text(), 'value = "old"\n')
        self.assertFalse(any(c.args[0][0] == '/usr/bin/systemd-run'
                             for c in installer.subprocess.run.call_args_list))

    def test_ota_without_setuid_checks_each_path_as_the_service_account(self):
        self.voice_upload()
        probes = []

        def restricted_runner(args, **kwargs):
            if 'user' in kwargs:
                probes.append(args)
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            if args[0] == '/usr/bin/systemd-run':
                self.assertTrue(kwargs['check'])
                self.assertGreater(kwargs['timeout'], 0)
                self.assertIn('--wait', args)
                self.assertIn('--gid=mediad', args)
                self.assertIn('--property=NoNewPrivileges=yes', args)
                self.assertEqual(args[args.index('--') + 1:], probes[-1])
                if args[-2] == str(installer.VOICE_SOCKET):
                    self.assertIn('--uid=mediad', args)
                    self.assertNotIn('--property=SupplementaryGroups=voiced audio', args)
                else:
                    self.assertIn('--uid=voiced', args)
                    self.assertIn('--property=SupplementaryGroups=voiced audio', args)
                self.events.append(('probe', args[-2], args[-1]))

        installer.subprocess.run.side_effect = restricted_runner
        installer.install_voice_only(self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
        self.assertEqual([e for e in self.events if e[0] == 'probe'], [
            ('probe', str(installer.VOICE_BIN), str(os.X_OK)),
            ('probe', str(installer.VOICE_CONFIG), str(os.R_OK)),
            ('probe', str(installer.VOICE_SOCKET), str(os.W_OK)),
        ])
        self.assertIn(('systemctl', 'start', installer.VOICE), self.events)

    def test_ota_failed_systemd_probe_restores_voice_and_protection(self):
        self.voice_upload()
        self.write(self.unit_dir / installer.VOICE, 'old unit')
        self.write(installer.VOICE_BIN, 'old voiced')
        self.locks.add(installer.VOICE_BIN)
        self.states[installer.VOICE] = 'active'

        def deny_access(args, **kwargs):
            if 'user' in kwargs:
                raise PermissionError(errno.EPERM, 'Operation not permitted')
            if args[0] == '/usr/bin/systemd-run':
                raise subprocess.CalledProcessError(1, args)

        installer.subprocess.run.side_effect = deny_access
        with self.assertRaisesRegex(RuntimeError, 'access check failed for voiced.*systemd-run.*Restored'):
            installer.install_voice_only(self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
        self.assertEqual(installer.VOICE_BIN.read_text(), 'old voiced')
        self.assertEqual((self.unit_dir / installer.VOICE).read_text(), 'old unit')
        self.assertIn(installer.VOICE_BIN, self.locks)
        self.assertNotIn(('systemctl', 'start', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'start', '--job-mode=ignore-requirements', installer.VOICE), self.events)

    def test_personal_and_ota_voice_install_only_touch_voice_and_restore_locks(self):
        self.voice_upload()
        unit = self.unit_dir / installer.VOICE
        self.write(unit, 'old unit')
        self.write(installer.VOICE_BIN, 'old binary')
        self.states[installer.VOICE] = 'active'
        self.states[installer.ROBOTD] = 'active'
        self.locks.update((unit, installer.VOICE_BIN))
        before = self.locks.copy()
        args = (self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
        installer.install_voice_only(*args)
        self.assertEqual(installer.VOICE_BIN.read_text(), 'new voiced')
        self.assertEqual(unit.read_text(), 'new voice unit')
        self.assertEqual(self.locks, before)
        self.assertIn(('systemctl', 'stop', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'start', installer.VOICE), self.events)
        self.assertFalse(any(installer.ROBOTD in event for event in self.events))
        self.assertEqual({e[1] for e in self.events if e[0] == 'copy'}, {unit, installer.VOICE_BIN, installer.VOICE_CONFIG})
        self.write(args[0], 'bad binary')
        installer.rpc.return_value = {'enabled': True, 'state': 'error'}
        with self.assertRaisesRegex(RuntimeError, 'Restored the previous files'):
            installer.install_voice_only(*args)
        self.assertEqual(installer.VOICE_BIN.read_text(), 'new voiced')
        self.assertEqual(self.locks, before)

    def test_fresh_voice_install_and_second_update_preserve_local_identity(self):
        self.voice_upload()
        installer.apply(self.upload, {})
        first = installer.VOICE_CONFIG.read_bytes()
        cfg = json.loads(first)
        self.assertEqual(cfg['device_id'], '02:00:00:00:00:01')
        self.assertEqual(installer.uuid.UUID(cfg['client_id']).version, 4)
        self.assertNotIn(cfg['client_id'], installer.LOG_FILE.read_text())
        self.assertEqual(installer.VOICE_CONFIG.stat().st_mode & 0o777, 0o640)
        self.assertEqual(installer.VOICE_BIN.read_text(), 'new voiced')
        self.assertEqual(installer.VOICE_BIN.stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.unit_dir / installer.VOICE).read_text(), 'new voice unit')
        self.assertIn(('systemctl', 'enable', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'start', installer.VOICE), self.events)
        installer.rpc.assert_called_once_with(installer.VOICE_SOCKET, 'voice.chat', {'op': 'status'})
        self.states[installer.VOICE] = 'active'
        self.events.clear()
        installer.apply(self.upload, {})
        self.assertEqual(first, installer.VOICE_CONFIG.read_bytes())
        self.assertEqual(self.events.count(('systemctl', 'start', installer.VOICE)), 1)
        self.assertIn(('systemctl', 'stop', installer.VOICE), self.events)
        installer.device_mac.assert_called_once()

    def test_standalone_import_and_older_gateway_config_migration(self):
        self.voice_upload()
        old = dict(device_id='previous', client_id='client', ws_token='private-test', microphone=True)
        self.write(installer.LEGACY_VOICE, json.dumps(old))
        installer.apply(self.upload, {})
        result = json.loads(installer.VOICE_CONFIG.read_bytes())
        self.assertEqual(result['client_id'], old['client_id'])
        self.assertEqual(result['device_id'], old['device_id'])
        self.assertEqual(result['ws_token'], old['ws_token'])
        self.assertNotIn('microphone', result)
        self.assertNotIn('private-test', installer.LOG_FILE.read_text())
        result.update(playback_device='hw:0,0', client_id='current')
        self.write(installer.VOICE_CONFIG, json.dumps(dict(result, listen='old', access_key='old')))
        installer.apply(self.upload, {})
        self.assertEqual(json.loads(installer.VOICE_CONFIG.read_bytes()), result)
        installer.device_mac.assert_not_called()

    def test_incomplete_voice_package_is_rejected_but_bad_identity_is_isolated(self):
        self.voice_upload()
        self.states['mediad.service'] = 'active'
        self.write(self.upload / 'bin/voiced', '')
        with self.assertRaisesRegex(RuntimeError, 'Incomplete XiaoZhi package'):
            installer.apply(self.upload, {})
        self.write(self.upload / 'bin/voiced', 'ok')
        self.write(installer.LEGACY_VOICE, '{"device_id":"unknown-device"}')
        installer.apply(self.upload, {})
        self.assertIn('XiaoZhi skipped', installer.LOG_FILE.read_text())
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'new robotd')
        self.assertFalse(any(installer.VOICE in e for e in self.events))
        self.assertFalse(installer.VOICE_CONFIG.exists())
        self.write(installer.VOICE_CONFIG, '{')
        installer.install_voice_only(self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
        self.assertEqual(installer.VOICE_CONFIG.read_text(), '{')
        self.assertFalse(installer.VOICE_BIN.exists())
        installer.device_mac.assert_not_called()
        for fields in ({}, {'ws_url': 'bad', 'ws_token': 'private', 'playback_device': 'default'},
                       {'ws_url': 'wss://example.org/', 'ws_token': 'private', 'playback_device': 'default', 'extra': 1}):
            binding = json.dumps(dict(fields, device_id='known', client_id='known-client'))
            self.write(installer.VOICE_CONFIG, binding)
            installer.install_voice_only(self.upload / 'bin/voiced', self.upload / 'systemd/voiced.service')
            self.assertEqual(installer.VOICE_CONFIG.read_text(), binding)
            self.assertFalse(installer.VOICE_BIN.exists())

    def test_voice_check_failure_undoes_fresh_install_and_enable(self):
        self.voice_upload()
        self.states['mediad.service'] = 'active'
        installer.rpc.return_value = {'enabled': True, 'state': 'error'}
        with self.assertRaisesRegex(RuntimeError, 'Restored the previous files'):
            installer.apply(self.upload, {})
        self.assertIn(('systemctl', 'stop', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'disable', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'start', '--job-mode=ignore-requirements', 'mediad.service'), self.events)
        for p in (installer.VOICE_CONFIG, installer.VOICE_BIN, self.unit_dir / installer.VOICE,
                  self.release / 'bin/voiced'):
            self.assertFalse(p.exists())
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'old robotd')

    def test_voice_upgrade_failure_restores_enabled_unit_and_config(self):
        self.voice_upload()
        self.write(self.unit_dir / installer.VOICE, 'old service')
        self.write(installer.VOICE_BIN, 'old binary')
        original = json.dumps(dict(device_id='existing', client_id='old', access_key='obsolete',
                                   ws_url='wss://example.org/', ws_token='private', playback_device='default'))
        self.write(installer.VOICE_CONFIG, original)
        self.states[installer.VOICE] = 'active'
        self.services.side_effect = lambda *a: 'enabled' if 'UnitFileState' in a else self.systemctl(*a)
        installer.rpc.side_effect = RuntimeError('socket failure')
        with self.assertRaisesRegex(RuntimeError, 'Restored the previous files'):
            installer.apply(self.upload, {})
        self.assertEqual(installer.VOICE_CONFIG.read_text(), original)
        self.assertEqual(installer.VOICE_BIN.read_text(), 'old binary')
        self.assertEqual((self.unit_dir / installer.VOICE).read_text(), 'old service')
        self.assertNotIn(('systemctl', 'disable', installer.VOICE), self.events)
        self.assertIn(('systemctl', 'start', '--job-mode=ignore-requirements', installer.VOICE), self.events)

    def test_voice_dependency_failure_does_not_stop_robot_services(self):
        self.voice_upload()
        self.states['mediad.service'] = 'active'
        installer.missing_voice_packages.return_value = ['libopus0']
        with self.assertRaisesRegex(RuntimeError, 'Missing aplay'):
            installer.apply(self.upload, {})
        self.assertFalse(any(e[:2] == ('systemctl', 'stop') for e in self.events))
        self.assertFalse(installer.VOICE_CONFIG.exists())

    def test_success_accepts_edits_and_restores_all_original_locks(self):
        original_locks = set(self.locks)
        installer.apply(self.upload, {})
        self.assertIn('manually edited', self.config.read_text())
        self.assertEqual((self.release / 'policies/custom.onnx').read_text(), 'manually changed ONNX')
        self.assertEqual(self.locks, original_locks)
        self.assertEqual((self.release / 'bin/mediad').read_text(), 'new mediad')
        self.assertIn('0.10.4', (self.release / 'version.toml').read_text())
        self.assertFalse(any(call.args[0] == 'start' for call in self.services.call_args_list))
        log = installer.LOG_FILE.read_text()
        self.assertIn('[2/7] Stopping robot services', log)
        self.assertIn('policies/custom.onnx -> ', log)
        self.assertIn('[7/7] Update complete', log)

    def test_quick_retries_failed_controller_but_preserves_stopped_clients(self):
        self.states.update({'robotd.service': 'failed', 'mediad.service': 'inactive', 'configd.service': 'failed'})
        installer.apply(self.quick_upload(), {}, quick=True)
        starts = [c.args[-1] for c in self.services.call_args_list if c.args[0] == 'start']
        self.assertEqual(starts, ['robotd.service', 'configd.service'])
        self.wait_robot.assert_called_once()

    def test_force_kill_after_unlock_then_retry_restores_services_and_protection(self):
        self.states.update({'robotd.service': 'active', 'mediad.service': 'active', 'padd.service': 'inactive'})
        initial_locks = self.locks.copy()
        with patch.object(installer, 'copy_atomic', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            installer.apply(self.quick_upload(), {}, quick=True)
        self.assertFalse(self.locks)
        self.states.update({'robotd.service': 'inactive', 'mediad.service': 'inactive'})
        self.services.reset_mock()
        installer.apply(self.quick_upload(), {}, quick=True)
        starts = [c.args[-1] for c in self.services.call_args_list if c.args[0] == 'start']
        self.assertEqual(starts, ['robotd.service', 'mediad.service'])
        self.assertEqual(self.locks, initial_locks)
        self.wait_robot.assert_called_once()
        self.assertFalse((self.backups / '.microduck-direct-pending.json').exists())

    def test_corrupt_install_record_does_not_prevent_repair(self):
        pending = self.backups / '.microduck-direct-pending.json'
        pending.write_bytes(b'{')
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual(pending.with_name(pending.name + '.previous').read_bytes(), b'{')
        self.assertFalse(pending.exists())

    def test_quick_restart_failure_rolls_back_and_allows_retry(self):
        self.states['robotd.service'] = 'active'
        self.wait_robot.side_effect = [installer.PolicyUnavailable('unloadable model'), None]
        with self.assertRaisesRegex(RuntimeError, 'unloadable model.*Restored'):
            installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'old robotd')
        self.assertIn(self.config, self.locks)
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'new robotd')

    def test_local_policy_retained_or_falls_back_only_after_load_failure(self):
        self.install_default_models()
        self.states['robotd.service'] = 'active'
        custom = self.root / 'local' / '自训 模型.onnx'
        self.write(custom, 'customer model')
        original = f'[policy]\nwalk = "{custom}"\n'
        package = f'[policy]\nwalk = "{self.current}/policies/custom.onnx"\n'
        self.write(self.config, original)
        self.write(self.upload / 'deploy/robotd.toml', package)
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual(self.config.read_text(), original)
        self.wait_robot.side_effect = [installer.PolicyUnavailable('bad ONNX'), None]
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual(self.config.read_text(), package)
        self.assertIn('Retrying packaged policy', installer.LOG_FILE.read_text())
        self.assertEqual((installer.LOG_FILE.parent / self.config.relative_to('/')).read_text(), original)
        self.assertEqual(custom.read_text(), 'customer model')
        self.assertIn(self.config, self.locks)

    def test_missing_configured_policy_stops_before_service_changes(self):
        self.write(self.upload / 'deploy/robotd.toml', f'[policy]\nwalk = "{self.current}/policies/missing.onnx"\n')
        with self.assertRaisesRegex(RuntimeError, 'policy.walk'):
            installer.apply(self.quick_upload(), {}, quick=True)
        self.assertFalse(any(e[:2] == ('systemctl', 'stop') for e in self.events))

    def test_named_policy_failure_preserves_unrelated_customer_bindings(self):
        self.install_default_models()
        custom = self.root / 'customer' / 'walk.onnx'
        stand = custom.with_name('customer stand.onnx')
        self.write(custom, 'bad walk')
        self.write(stand, 'good stand')
        self.write(self.config, f'[policy]\nwalk = "{custom}"\nstand = "{stand}"\n')
        default = self.current / 'policies/custom.onnx'
        self.write(self.upload / 'deploy/robotd.toml', f'[policy]\nwalk = "{default}"\nstand = "none"\n')
        self.states['robotd.service'] = 'active'
        self.wait_robot.side_effect = [installer.PolicyUnavailable(f'loading {custom}: failed'), None]
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual(self.config.read_text(), f'[policy]\nwalk = "{default}"\nstand = "{stand}"\n')
        self.assertEqual(self.wait_robot.call_count, 2)

    def test_omitted_policy_binding_checks_the_shipped_default(self):
        self.write(self.upload / 'deploy/robotd.toml', '[policy]\nenabled = true\n')
        with self.assertRaisesRegex(RuntimeError, 'policy.walk'):
            installer.apply(self.quick_upload(), {}, quick=True)
        self.install_default_models()
        installer.apply(self.quick_upload(), {}, quick=True)

    def test_known_app_runtime_overrides_are_migrated_with_args_and_immutable_protection(self):
        robot = self.unit_dir / 'robotd.service.d/90-duck-app-runtime.conf'
        media = self.unit_dir / 'mediad.service.d/90-duck-app-runtime.conf'
        old = '[Service]\nExecStart=\nExecStart=/opt/duck-app/bin/robotd --socket /run/robotd.sock\n'
        self.write(robot, old)
        self.write(media, '[Service]\nExecStart=\nExecStart=/opt/duck-app/bin/mediad\n'
                   'StateDirectory=duck-audio\nStateDirectoryMode=0750\n')
        self.locks.add(robot)
        self.services.side_effect = lambda *args: ('path=/opt/duck-app/bin/robotd ;'
                                                   if 'ExecStart' in args else self.systemctl(*args))
        installer.apply(self.quick_upload(), {}, quick=True)
        self.assertEqual(robot.read_text(), old.replace('/opt/duck-app', str(self.current)))
        self.assertIn('StateDirectoryMode=0750', media.read_text())
        self.assertIn(robot, self.locks)
        self.assertEqual((installer.LOG_FILE.parent / robot.relative_to('/')).read_text(), old)
        self.write(robot, old + 'Environment=CUSTOM=1\n')
        with self.assertRaisesRegex(RuntimeError, 'Custom APP service override'):
            installer.apply(self.quick_upload(), {}, quick=True)
        self.assertTrue(robot.read_text().endswith('Environment=CUSTOM=1\n'))

    def test_ota_can_migrate_app_runtime_without_reacquiring_update_lock(self):
        robot = self.unit_dir / 'robotd.service.d/90-duck-app-runtime.conf'
        self.write(robot, '[Service]\nExecStart=\nExecStart=/opt/duck-app/bin/robotd\n')
        args = ['installer', '--migrate-app-runtime', str(self.unit_dir)]
        with patch.object(installer.sys, 'argv', args), patch.object(installer.signal, 'signal'):
            installer.main()
        self.assertIn(f'ExecStart={self.current}/bin/robotd', robot.read_text())
        self.assertFalse(any(c.args[0] in ('start', 'stop') for c in self.services.call_args_list))

    def test_no_space_preflight_and_full_log_do_not_strand_services(self):
        self.states['configd.service'] = 'active'
        with patch.object(installer.shutil, 'disk_usage') as disk:
            disk.return_value.free = 0
            with self.assertRaisesRegex(RuntimeError, 'Insufficient space'):
                installer.apply(self.upload, {})
        self.assertFalse(any(e[:2] == ('systemctl', 'stop') for e in self.events))
        original = Path.open
        def full_log(path, *args, **kwargs):
            if path.name == 'update.log':
                raise OSError(errno.ENOSPC, 'simulated log full')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'open', full_log), patch.object(installer, 'verify_installed',
                side_effect=OSError(errno.ENOSPC, 'simulated disk full')):
            with self.assertRaisesRegex(RuntimeError, 'simulated disk full.*Restored'):
                installer.apply(self.upload, {})
        self.assertIn(('systemctl', 'start', '--job-mode=ignore-requirements', 'configd.service'), self.events)
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'old robotd')

    def test_personal_and_factory_use_ota_and_model_locks(self):
        updater = self.root / 'etc/updater.toml'
        self.write(updater, f'state_dir = "{self.root}"\n[component.daemon]\ninstall_dir = "{self.current.parent}"\n')
        for personal in (True, False):
            for path, expected in [(self.root / 'update.lock', 'Another update'),
                                   (self.config.parent / '.duck-model.lock', 'model update')]:
                with self.subTest(personal=personal, path=path), path.open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    args = ['installer', str(self.upload)] + (['--personal'] if personal else [])
                    with patch.object(installer, 'UPDATER', updater), patch.object(installer.sys, 'argv', args), \
                            patch.object(installer.signal, 'signal'), self.assertRaisesRegex(RuntimeError, expected):
                        installer.main()
        self.assertFalse(self.services.called)

    def test_copy_failure_restores_content_and_original_locks(self):
        original = installer.copy_atomic
        failed = False
        self.states['configd.service'] = 'active'

        def fail_once(path, source, mode):
            nonlocal failed
            if path == self.config and not failed:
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
        self.assertIn('simulated disk error', installer.LOG_FILE.read_text())
        starts = [call.args[-1] for call in self.services.call_args_list if call.args[0] == 'start']
        self.assertEqual(starts, ['configd.service'])

    def test_quick_and_full_relock_targets_even_when_restoring_a_backup_fails(self):
        unit = self.unit_dir / 'configd.service'
        for path in (unit, self.release / 'bin/configd', self.release / 'bin/mediad'):
            self.write(path, 'previous')
            self.locks.add(path)
        initial_locks = self.locks.copy()
        original_copy = installer.copy_atomic

        def persistent_disk_error(path, source, mode):
            if path == unit:
                raise OSError('persistent unit write failure')
            original_copy(path, source, mode)

        with patch.object(installer, 'copy_atomic', side_effect=persistent_disk_error):
            for quick in (False, True):
                with self.subTest(quick=quick):
                    payload = self.quick_upload() if quick else self.upload
                    with self.assertRaisesRegex(RuntimeError, 'Restore failed: .*persistent unit write failure'):
                        installer.apply(payload, {}, quick=quick)
                    self.assertEqual(self.locks, initial_locks)

    def test_rollback_service_stop_failure_still_restores_protection(self):
        self.states['configd.service'] = 'active'
        initial_locks = self.locks.copy()
        stop_count = 0

        def systemctl(*args):
            nonlocal stop_count
            if args == ('stop', 'configd.service'):
                stop_count += 1
                if stop_count == 2:
                    raise RuntimeError('cannot stop for rollback')
            return self.systemctl(*args)

        with patch.object(installer, 'systemctl', side_effect=systemctl), \
                patch.object(installer, 'copy_atomic', side_effect=OSError('write failed')):
            with self.assertRaisesRegex(RuntimeError, 'Restore failed: cannot stop for rollback'):
                installer.apply(self.upload, {})
        self.assertEqual(self.locks, initial_locks)

    def test_configd_only_package_preserves_files_omitted_by_user(self):
        partial = self.root / 'partial'
        self.write(partial / 'bin/configd', 'new configd only')
        old_configd = self.release / 'bin/configd'
        self.write(old_configd, 'old configd')
        self.locks.add(old_configd)
        before_locks = set(self.locks)
        self.states['configd.service'] = 'active'
        installer.apply(partial, {})
        self.assertEqual(old_configd.read_text(), 'new configd only')
        self.assertEqual((self.release / 'bin/robotd').read_text(), 'old robotd')
        self.assertEqual((self.release / 'policies/custom.onnx').read_text(), 'old ONNX')
        self.assertEqual(self.config.read_text(), 'value = "old"\n')
        self.assertFalse((self.release / 'bin/mediad').exists())
        self.assertEqual(self.locks, before_locks)
        self.assertEqual(installer.payload_files(partial), [partial / 'bin/configd'])
        starts = [call.args[-1] for call in self.services.call_args_list if call.args[0] == 'start']
        self.assertEqual(starts, ['configd.service'])

    def test_quick_update_restores_write_protection_and_restarts_only_related_services(self):
        self.states.update(dict.fromkeys(('robotd.service', 'mediad.service', 'padd.service',
                                         'configd.service', 'updaterd.service', 'servo-web.service'), 'active'))
        quick = self.quick_upload()
        self.write(quick / 'policies/extra.ONNX', 'another model')
        self.write(self.release / 'bin/configd', 'old configd')
        before_locks = set(self.locks)

        with patch.object(installer, 'wait_until_safe_to_stop') as safe_to_stop:
            installer.apply(quick, {}, quick=True)

        safe_to_stop.assert_called_once_with('/run/robotd.sock')
        for name in (*self.QUICK_FILES, 'policies/extra.ONNX'):
            self.assertEqual((self.release / name).read_bytes(), (quick / name).read_bytes())
        self.assertEqual(self.config.read_bytes(), (quick / 'deploy/robotd.toml').read_bytes())
        self.assertEqual((self.unit_dir / 'configd.service').read_text(), 'new configd unit')
        self.assertEqual(self.locks, before_locks)
        calls = [call.args for call in self.services.call_args_list if call.args[0] not in ('show', 'is-active')]
        self.assertEqual(calls, [
            ('stop', 'padd.service', 'mediad.service', 'configd.service'), ('stop', 'robotd.service'),
            ('daemon-reload',),
            ('start', '--job-mode=ignore-requirements', 'robotd.service'),
            ('start', '--job-mode=ignore-requirements', 'configd.service'),
            ('start', '--job-mode=ignore-requirements', 'mediad.service'),
            ('start', '--job-mode=ignore-requirements', 'padd.service'),
        ])

    def test_quick_web_updates_installed_and_release_files_and_restores_active_web(self):
        quick = self.quick_upload()
        self.states.update({installer.SERVO_WEB: 'active', 'updaterd.service': 'active'})
        web = Path('tools/servo-web')
        self.write(self.installed_web / 'server.py', 'old server')
        self.write(self.release / web / 'server.py', 'old release server')
        self.locks.update((self.installed_web / 'server.py', self.release / web / 'server.py'))
        before_locks = set(self.locks)
        self.write(self.installed_web / 'directions.json', 'custom directions')
        self.write(self.installed_web / 'data/snapshot.jpg', 'snapshot')
        self.write(quick / web / 'server.py', 'new server')
        self.write(quick / web / 'assets/empty', '')
        self.write(quick / web / 'defaults/directions.json', 'new defaults')

        installer.apply(quick, {}, quick=True)

        for area in (self.release / web, self.installed_web):
            self.assertEqual((area / 'server.py').read_text(), 'new server')
            self.assertEqual((area / 'assets/empty').read_bytes(), b'')
            self.assertEqual((area / 'defaults/directions.json').read_text(), 'new defaults')
        self.assertEqual((self.installed_web / 'directions.json').read_text(), 'custom directions')
        self.assertEqual((self.installed_web / 'data/snapshot.jpg').read_text(), 'snapshot')
        self.assertEqual(self.locks, before_locks)
        calls = [call.args for call in self.services.call_args_list if call.args[0] != 'show']
        self.assertEqual(calls, [('stop', installer.SERVO_WEB), ('daemon-reload',),
                             ('start', '--job-mode=ignore-requirements', installer.SERVO_WEB),
                             ('is-active', installer.SERVO_WEB)])
        self.assertLess(self.events.index(('systemctl', 'stop', installer.SERVO_WEB)),
                        self.events.index(('copy', self.installed_web / 'server.py')))

    def test_name_permission_is_installed_with_web_and_protection_restored(self):
        target = self.root / 'etc/sudoers.d/servo-web-name'
        self.start_patch(patch.object(installer, 'SERVO_NAME_RULE', target))
        self.write(self.installed_web / 'server.py', 'old server')
        self.write(target, 'previous rule')
        self.locks.add(target)
        for quick in (True, False):
            upload = self.quick_upload() if quick else self.upload
            helper = upload / 'tools/servo-web/name-access.sh'
            self.write(helper, 'fixture')
            rule = f'#1000 ALL=(btd:robot) NOPASSWD: /fixture-{quick}\n'.encode()
            installer.subprocess.run.return_value.stdout = rule
            installer.apply(upload, {}, quick=quick)
            self.assertEqual(target.read_bytes(), rule)
            self.assertEqual(target.stat().st_mode & 0o777, 0o440)
            self.assertIn(target, self.locks)
            self.assertIn(['bash', str(helper), 'radxa', '--print'],
                          [call.args[0] for call in installer.subprocess.run.call_args_list])

    def test_quick_web_without_service_only_updates_release_copy(self):
        quick = self.quick_upload()
        name = 'tools/servo-web/server.py'
        self.write(quick / name, 'new server')
        installer.apply(quick, {}, quick=True)
        self.assertEqual((self.release / name).read_text(), 'new server')
        self.assertFalse(self.installed_web.exists())
        self.assertEqual([call.args for call in self.services.call_args_list if call.args[0] != 'show'],
                         [('daemon-reload',)])

    def test_companion_update_preserves_its_service_state_and_write_protection(self):
        quick = self.quick_upload()
        source = quick / 'scripts/duck_app_server.py'
        self.write(source, 'new 8081 worker')
        self.write(self.companion, 'old 8081 worker')
        self.locks.add(self.companion)
        self.states['duck-app.service'] = 'active'
        installer.apply(quick, {}, quick=True)
        self.assertEqual(self.companion.read_bytes(), source.read_bytes())
        self.assertIn(self.companion, self.locks)
        self.assertIn(('systemctl', 'stop', 'duck-app.service'), self.events)
        self.assertIn(('systemctl', 'start', '--job-mode=ignore-requirements', 'duck-app.service'), self.events)

    def test_quick_web_rejects_board_local_data_before_stopping_services(self):
        quick = self.quick_upload()
        for name in ('directions.json', 'logs/new.log', 'calib/offset.json', 'data/test.jpg',
                     'poses/example.json', 'offset.json'):
            source = quick / 'tools/servo-web' / name
            self.write(source, 'wrongly included board data')
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, 'board-local servo-web data'):
                installer.apply(quick, {}, quick=True)
            source.unlink()
        self.assertTrue(all(call.args[0] == 'show' for call in self.services.call_args_list))
        self.assertFalse(list(self.backups.iterdir()))

    def test_quick_update_rejects_missing_keyboard_before_stopping_services(self):
        quick = self.quick_upload()
        (quick / 'scripts/keyboard-control.py').unlink()
        with self.assertRaisesRegex(RuntimeError, 'Missing quick update files: scripts/keyboard-control.py'):
            installer.apply(quick, {}, quick=True)
        self.assertFalse(any(call.args[0] == 'stop' for call in self.services.call_args_list))

    def test_quick_update_rejects_extra_files_before_stopping_services(self):
        with self.assertRaisesRegex(RuntimeError, 'allows only'):
            installer.apply(self.upload, {}, quick=True)
        self.assertTrue(all(call.args[0] == 'show' for call in self.services.call_args_list))
        self.assertFalse(list(self.backups.iterdir()))

    def test_optional_config_unit_sysusers_and_scripts_install_before_service_restart(self):
        self.states.update({'configd.service': 'active', 'mediad.service': 'active'})
        unit = self.unit_dir / 'configd.service'
        self.write(unit, 'old configd unit')
        self.locks.add(unit)
        unit_text = '[Service]\nExecStart=/opt/robot/daemon/current/bin/configd --allow-user btd,mediad\n'
        self.write(self.upload / 'systemd/configd.service', unit_text)
        self.write(self.upload / 'systemd/sysusers.d/robot.conf', 'g robot -\n')
        self.write(self.upload / 'scripts/robot-sync-config', 'def merge_policy_bindings(before, after): return after\n')
        before_locks = set(self.locks)
        installer.apply(self.upload, {})
        self.assertEqual(unit.read_text(), unit_text)
        self.assertEqual((self.release / 'systemd/configd.service').read_text(), unit_text)
        self.assertEqual((self.sysusers_dir / 'robot.conf').read_text(), 'g robot -\n')
        self.assertEqual((self.sbin_dir / 'robot-sync-config').read_bytes(), (self.upload / 'scripts/robot-sync-config').read_bytes())
        self.assertEqual(self.config.read_text(), 'value = "manually edited"\n')
        self.assertEqual(self.locks, before_locks)
        events = self.events
        stop_at = next(i for i, event in enumerate(events) if event[:2] == ('systemctl', 'stop'))
        copies = [i for i, event in enumerate(events) if event[0] == 'copy']
        reload_at = events.index(('systemctl', 'daemon-reload'))
        start_at = next(i for i, event in enumerate(events) if event[:2] == ('systemctl', 'start'))
        self.assertLess(stop_at, min(copies))
        self.assertLess(max(copies), reload_at)
        self.assertLess(reload_at, start_at)
        self.assertTrue(all(i < start_at for i, event in enumerate(events) if event[0] == 'lock'))
        starts = [event[-1] for event in events if event[:2] == ('systemctl', 'start')]
        self.assertEqual(set(starts), {'configd.service', 'mediad.service'})

    def test_payload_rejects_empty_package_and_links(self):
        empty = self.root / 'empty'
        empty.mkdir()
        with self.assertRaises(RuntimeError):
            installer.payload_files(empty)
        (self.upload / 'policies/escape.onnx').symlink_to(self.config)
        with self.assertRaisesRegex(RuntimeError, 'symlink'):
            installer.payload_files(self.upload)

    def test_destination_symlink_is_rejected_without_modifying_its_target(self):
        external = self.root / 'keep-existing-data'
        self.write(external, 'must not be overwritten')
        (self.release / 'bin/configd').symlink_to(external)
        with self.assertRaisesRegex(RuntimeError, 'destination'):
            installer.apply(self.upload, {})
        self.assertEqual(external.read_text(), 'must not be overwritten')
        self.assertFalse(any(event[0] == 'copy' for event in self.events))


class ServoTargetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.upload = self.root / 'upload'
        self.source = self.upload / 'tools/servo-web'
        self.installed = self.root / 'home/radxa/microduck/tools/servo-web'
        self.source.mkdir(parents=True)
        self.installed.mkdir(parents=True)
        (self.source / 'server.py').write_text('# new server')
        (self.source / 'index.html').write_text('new page')
        (self.installed / 'server.py').write_text('# old server')
        (self.installed / 'server.py').chmod(0o750)
        (self.installed / 'calibration.json').write_text('{"keep":true}')
        properties = {
            'LoadState': 'loaded',
            'WorkingDirectory': str(self.installed),
            'ExecStart': f'path=/usr/bin/python3 ; argv[]=/usr/bin/python3 {self.installed}/server.py ;',
        }
        context = patch.object(installer, 'systemctl', side_effect=lambda *args: properties[args[-2]])
        context.start()
        self.addCleanup(context.stop)

    def test_servo_files_map_without_setup_helper_and_preserve_omitted_files(self):
        self.assertFalse((self.upload / 'scripts').exists())
        targets = installer.servo_targets(self.upload)
        self.assertEqual(targets, {
            self.installed / 'server.py': (self.source / 'server.py', 0o750),
            self.installed / 'index.html': (self.source / 'index.html', 0o644),
        })
        self.assertEqual((self.installed / 'calibration.json').read_text(), '{"keep":true}')

    def test_installed_ota_launcher_is_preserved(self):
        launcher = '#!/usr/bin/python3\n# microduck-ota-servo-web-launcher\n'
        (self.installed / 'server.py').write_text(launcher)
        targets = installer.servo_targets(self.upload)
        self.assertEqual(targets, {self.installed / 'index.html': (self.source / 'index.html', 0o644)})
        self.assertEqual((self.installed / 'server.py').read_text(), launcher)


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
        remote = remote.replace('__RECEIVE__', receive).replace('__INSTALL_ARGS__', '')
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
            result = subprocess.run(['sh', '-c', remote], input=b'\nfixture-password\nshort',
                                    env=dict(os.environ, HOME=directory), capture_output=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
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
