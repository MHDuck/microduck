import argparse
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid


CURRENT = Path('/opt/robot/daemon/current')
CONFIG = Path('/etc/robot/robotd.toml')
UPDATER = Path('/etc/robot/updater.toml')
BACKUPS = Path('/var/backups')
UNIT_DIR = Path('/etc/systemd/system')
SYSUSERS_DIR = Path('/usr/lib/sysusers.d')
SBIN_DIR = Path('/usr/local/sbin')
COMPANION_SCRIPT = Path('/opt/duck-app/duck_app_server.py')
LOG_FILE = None
ROBOTD = 'robotd.service'
VOICE = 'voiced.service'
VOICE_BIN = Path('/opt/robot/voice/bin/voiced')
VOICE_CONFIG = Path('/etc/robot/voiced.json')
VOICE_SOCKET = Path('/run/voiced/voice.sock')
LEGACY_VOICE = Path('/home/radxa/xiaozhi/xiaozhi_config.json')
CLIENTS = ('mediad.service', 'padd.service', 'vision-follow.service')
SERVO_WEB = 'servo-web.service'
SERVO_WEB_PATH = Path('tools/servo-web')
SERVO_NAME_RULE = Path('/etc/sudoers.d/servo-web-name')
SERVO_WEB_LOCAL_DATA = {'directions.json', 'poses', 'calib', 'logs', 'data'}
PAYLOAD_DIRS = ('bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow',
                'tools', 'scripts', 'systemd', 'docs')
BINARIES = ('robotd', 'mediad', 'voiced', 'padd', 'updaterd', 'btd', 'configd', 'robotctl',
            'tofd', 'sounds', 'pet-detect', 'pet-features')


def report(message):
    line = f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {message}'
    try:
        print(line, flush=True)
    except BrokenPipeError:
        pass
    if LOG_FILE is not None:
        with LOG_FILE.open('a', encoding='utf-8') as stream:
            stream.write(line + '\n')


def systemctl(*args):
    if args and args[0] != 'show':
        report('systemctl ' + ' '.join(args))
    result = subprocess.run(['/usr/bin/systemctl', *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'systemctl ' + ' '.join(args))
    return result.stdout.strip()


def rpc(path, method, params=None):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(str(path))
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
        client.sendall((json.dumps(request) + '\n').encode())
        with client.makefile('rb') as stream:
            reply = stream.readline(65536)
    if not reply:
        raise ConnectionError(f'{method} socket closed')
    return json.loads(reply)['result']


def device_mac():
    for _, interface in sorted(socket.if_nameindex()):
        net = Path('/sys/class/net') / interface
        if (net / 'device').exists() and (net / 'type').read_text().strip() == '1':
            mac = (net / 'address').read_text().strip().lower()
            if re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac) and mac != '00:00:00:00:00:00':
                return mac
    raise RuntimeError('No physical MAC for XiaoZhi. Check the board network adapter.')


def voice_config():
    # A broken identity must never silently turn a previously bound duck into a new one.
    for path in (VOICE_CONFIG, LEGACY_VOICE):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f'Unexpected XiaoZhi config path: {path}')
        if not path.exists():
            continue
        raw = path.read_bytes()
        old = json.loads(raw)
        if not isinstance(old, dict):
            raise RuntimeError(f'Invalid XiaoZhi configuration: {path}')
        for field in ('device_id', 'client_id'):
            value = old.get(field)
            if not isinstance(value, str) or not value.strip() or value in ('unknown-device', 'unknown-client'):
                raise RuntimeError(f'Invalid {field} in {path}. Repair the existing device identity first.')
        if path == VOICE_CONFIG:
            report('XiaoZhi: keeping existing board identity and playback settings')
            if 'listen' not in old and 'access_key' not in old and old.get('socket') == str(VOICE_SOCKET):
                return raw
            old.pop('listen', None)
            old.pop('access_key', None)
            old['socket'] = str(VOICE_SOCKET)
            return (json.dumps(old, indent=2) + '\n').encode()
        report('XiaoZhi: importing standalone identity from this board')
        break
    else:
        report('XiaoZhi: creating a new identity on this board')
        old = {'device_id': device_mac(), 'client_id': str(uuid.uuid4())}
    cfg = dict(socket=str(VOICE_SOCKET), device_id=old['device_id'], client_id=old['client_id'],
               ota_url=old.get('ota_url') or 'https://api.tenclass.net/xiaozhi/ota/',
               ws_url=old.get('ws_url') or 'wss://api.tenclass.net/xiaozhi/v1/',
               ws_token=old.get('ws_token', 'test-token'), playback_device='default')
    return (json.dumps(cfg, indent=2) + '\n').encode()


def missing_voice_packages():
    missing = [] if shutil.which('aplay') else ['alsa-utils']
    try:
        ctypes.CDLL('libopus.so.0')
    except OSError:
        missing.append('libopus0')
    return missing


def prepare_voice_runtime():
    missing = missing_voice_packages()
    if missing:
        report('XiaoZhi: installing missing audio dependencies: ' + ' '.join(missing))
        env = dict(os.environ, DEBIAN_FRONTEND='noninteractive')
        apt = ['apt-get', '-o', 'Acquire::Retries=1', '-o', 'Acquire::http::Timeout=20']
        install = apt + ['-y', '--no-install-recommends', '--no-remove', 'install', *missing]
        if subprocess.run(install, env=env).returncode:
            subprocess.run(apt + ['update'], env=env, check=True)
            subprocess.run(install, env=env, check=True)
        if missing_voice_packages():
            raise RuntimeError('Missing aplay or libopus.so.0 after installing dependencies.')
    subprocess.run(['systemd-sysusers', '-'], input='u voiced - "MicroDuck voice" /var/lib/voiced -\n',
                   text=True, check=True)
    subprocess.run(['install', '-d', '-o', 'root', '-g', 'voiced', '-m', '0750', '/var/lib/voiced'], check=True)
    # The factory uploader uses umask 077. copy_atomic's implicit mkdir would
    # leave both parents root-only, including after a failed first install.
    # Restrict traversal to the service group, without changing /opt/robot.
    dirs = (VOICE_BIN.parent.parent, VOICE_BIN.parent)
    for directory in dirs:
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise RuntimeError(f'Unexpected XiaoZhi directory: {directory}')
    for directory in dirs:
        directory.mkdir(parents=True, exist_ok=True)
        shutil.chown(directory, user='root', group='voiced')
        directory.chmod(0o750)
    report(f'XiaoZhi: prepared {dirs[0]} and {dirs[1]} (root:voiced 0750)')


def check_voice_access(user, flag, path):
    # Match voiced.service's credentials. An access check as root misses blocked parents.
    groups = ['voiced', 'audio'] if user == 'voiced' else []
    probe = ('import os, sys; '
             'sys.exit(0 if os.access(sys.argv[1], int(sys.argv[2])) else 1)')
    mode = {'-x': os.X_OK, '-r': os.R_OK, '-w': os.W_OK}[flag]
    try:
        subprocess.run([sys.executable, '-I', '-B', '-c', probe, str(path), str(mode)], check=True,
                       user=user, group='mediad', extra_groups=groups)
    except (KeyError, OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError(f'XiaoZhi access check failed for {user}: {flag} {path}. '
                           'Check service accounts and directory permissions.') from error


def wait_voice():
    deadline = time.monotonic() + 10
    while True:
        try:
            status = rpc(VOICE_SOCKET, 'voice.chat', {'op': 'status'})
        except (ConnectionError, FileNotFoundError, TimeoutError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError('voiced did not answer voice.chat status') from error
            time.sleep(0.2)
            continue
        if status.get('state') != 'disabled' or status.get('enabled') is not False:
            raise RuntimeError('Unexpected voiced startup state')
        check_voice_access('mediad', '-w', VOICE_SOCKET)
        systemctl('is-active', VOICE)
        systemctl('is-enabled', VOICE)
        report('XiaoZhi ready: voiced active, enabled at boot, voice.chat status=disabled')
        return


def wait_until_safe_to_stop(robot_socket):
    deadline = time.monotonic() + 5
    while True:
        try:
            verdict = rpc(robot_socket, 'robot.safeToRestart')
        except (ConnectionError, FileNotFoundError, TimeoutError):
            return
        if verdict.get('safe') is True:
            return
        if verdict.get('safe') is not False or time.monotonic() >= deadline:
            raise RuntimeError(verdict.get('reason') or 'robotd is busy.')
        time.sleep(0.25)


def resume_services(services):
    failures = []
    for unit in services:
        # A restored client must not pull in a robotd or mediad that was stopped before the update.
        options = ('--job-mode=ignore-requirements',)
        try:
            systemctl('start', *options, unit)
        except RuntimeError as error:
            failures.append(f'{unit} - {error}')
    return failures


def copy_atomic(path, source, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.microduck-', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            if isinstance(source, bytes):
                stream.write(source)
            else:
                with source.open('rb') as incoming:
                    shutil.copyfileobj(incoming, stream)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            if path.exists():
                old = path.stat()
                os.fchown(stream.fileno(), old.st_uid, old.st_gid)
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def is_immutable(path):
    attributes = subprocess.check_output(['lsattr', '-d', str(path)], text=True)
    return 'i' in attributes.split(maxsplit=1)[0]


def set_immutable(path, enabled):
    subprocess.run(['chattr', '+i' if enabled else '-i', str(path)], check=True)


def restore_files(targets, saved):
    failures = []
    for target in reversed(targets):
        try:
            if target.exists() and is_immutable(target):
                set_immutable(target, False)
            if target in saved:
                copy = saved[target]
                copy_atomic(target, copy, stat.S_IMODE(copy.stat().st_mode))
            else:
                target.unlink(missing_ok=True)
        except Exception as error:
            failures.append(f'{target}: {error}')
    if failures:
        raise RuntimeError('\n'.join(failures))


def restore_protection(paths):
    failures = []
    for path in paths:
        try:
            set_immutable(path, True)
        except Exception as error:
            failures.append(f'Could not restore +i on {path}: {error}')
    if failures:
        raise RuntimeError('\n'.join(failures))


def payload_files(upload):
    config = upload / 'deploy/robotd.toml'
    if config.is_file():
        tomllib.loads(config.read_text(encoding='utf-8'))
    files = []
    for folder in PAYLOAD_DIRS:
        if (upload / folder).is_symlink():
            raise RuntimeError(f'Payload symlinks are not supported: {upload / folder}')
        for path in sorted((upload / folder).rglob('*')):
            if any(part in ('.venv', '__pycache__') for part in path.relative_to(upload).parts):
                continue
            if path.is_symlink():
                raise RuntimeError(f'Payload symlinks are not supported: {path}')
            if path.is_file():
                files.append(path)
    if not files:
        raise RuntimeError('No update files remain in the package.')
    return files


def validate_quick_payload(upload, files):
    names = {source.relative_to(upload) for source in files}
    required = {Path('bin/robotd'), Path('bin/mediad'), Path('bin/configd'),
                Path('systemd/configd.service'), Path('deploy/robotd.toml'),
                Path('scripts/keyboard-control.py')}
    models = {name for name in names if name.parent == Path('policies') and name.suffix.lower() == '.onnx'}
    web = {name for name in names if SERVO_WEB_PATH in name.parents}
    companion = names & {Path('scripts/duck_app_server.py')}
    if required - names:
        raise RuntimeError('Missing quick update files: ' + ', '.join(map(str, sorted(required - names))))
    if not models or names - (required | models | web | companion):
        raise RuntimeError('Quick update requires policies/*.onnx and allows only robotd, mediad, configd, '
                           'configd.service, robotd.toml, keyboard-control.py, those models, '
                           'duck_app_server.py and tools/servo-web runtime files.')
    if any(name.relative_to(SERVO_WEB_PATH).parts[0].lower() in SERVO_WEB_LOCAL_DATA
           or name.name.lower() == 'offset.json' for name in web):
        raise RuntimeError('Quick update preserves board-local servo-web data. Remove it from the package.')
    for name in sorted(required | models | companion):
        if not (upload / name).stat().st_size:
            raise RuntimeError(f'Empty quick update file: {name}')
    return bool(web)


def servo_targets(upload):
    source_dir = upload / SERVO_WEB_PATH
    if not source_dir.is_dir() or systemctl('show', SERVO_WEB, '-p', 'LoadState', '--value') == 'not-found':
        return {}
    directory = Path(systemctl('show', SERVO_WEB, '-p', 'WorkingDirectory', '--value'))
    if not directory.is_absolute() or not (directory / 'server.py').is_file():
        raise RuntimeError('servo-web WorkingDirectory must contain its installed server.py')
    if str(directory / 'server.py') not in systemctl('show', SERVO_WEB, '-p', 'ExecStart', '--value'):
        raise RuntimeError('servo-web has a custom ExecStart; cannot determine its file destinations')
    directory = directory.resolve()
    targets = {}
    access = source_dir / 'name-access.sh'
    if access.is_file():
        user = systemctl('show', SERVO_WEB, '-p', 'User', '--value')
        rule = subprocess.run(['bash', str(access), user, '--print'], check=True, stdout=subprocess.PIPE,
                              timeout=10).stdout
        if not rule.strip():
            raise RuntimeError('Missing servo-web Bluetooth name permission rule')
        # Keep the generated rule outside the payload and include it in backup and rollback.
        with tempfile.NamedTemporaryFile(dir=upload, delete=False) as staged:
            staged.write(rule)
        targets[SERVO_NAME_RULE] = (Path(staged.name), 0o440)
    for source in source_dir.rglob('*'):
        if not source.is_file() or any(part in ('.venv', '__pycache__') for part in source.relative_to(source_dir).parts):
            continue
        target = directory / source.relative_to(source_dir)
        if not target.parent.resolve().is_relative_to(directory) or target.is_symlink():
            raise RuntimeError(f'Unexpected servo-web destination: {target}')
        # An installed OTA launcher already reads current/tools/servo-web.
        if target.name == 'server.py' and target.is_file() and b'# microduck-ota-servo-web-launcher' in target.read_bytes()[:160]:
            continue
        targets[target] = (source, stat.S_IMODE(target.stat().st_mode) if target.exists() else 0o644)
    return targets


def apply(upload, updater, *, quick=False):
    global LOG_FILE
    LOG_FILE = None
    if not shutil.which('chattr') or not shutil.which('lsattr'):
        raise RuntimeError('Install e2fsprogs on the board to use chattr and lsattr.')
    release = CURRENT.resolve(strict=True)
    version = tomllib.loads((release / 'version.toml').read_text())['version']
    if release.parent != (CURRENT.parent / 'releases').resolve() or not version.startswith('0.10.'):
        raise RuntimeError(f'Unsupported installed release: {version} ({release}).')
    command = systemctl('show', '-p', 'ExecStart', '--value', ROBOTD)
    if f'path={CURRENT}/bin/robotd ;' not in command or '--params' in command:
        raise RuntimeError('robotd.service uses a custom program or configuration path.')
    upload = upload.resolve(strict=True)
    files = payload_files(upload)
    quick_web = validate_quick_payload(upload, files) if quick else False
    if any(p.name.lower() in ('voiced.json', 'xiaozhi_config.json') for p in files):
        raise RuntimeError('Do not distribute a per-board XiaoZhi identity.')
    voice = not quick and any(p in files for p in (upload / 'bin/voiced', upload / 'systemd' / VOICE))
    if voice:
        for name in ('bin/voiced', 'bin/mediad', 'systemd/voiced.service'):
            if upload / name not in files or not (upload / name).stat().st_size:
                raise RuntimeError(f'Incomplete XiaoZhi package: {name}')
    targets = {}
    for source in files:
        name = source.relative_to(upload)
        if not source.is_file() or not source.resolve().is_relative_to(upload):
            raise RuntimeError(f'Unexpected upload path: {source}')
        target = release / name
        if not target.parent.resolve().is_relative_to(release) or target.is_symlink():
            raise RuntimeError(f'Unexpected destination: {target}')
        targets[target] = (source, 0o755 if name.parts[0] in ('bin', 'scripts') else 0o644)

    for source in (upload / 'systemd').glob('*'):
        if source.suffix in ('.service', '.timer'):
            targets[UNIT_DIR / source.name] = (source, 0o644)
    for source in (upload / 'systemd/sysusers.d').glob('*.conf'):
        targets[SYSUSERS_DIR / source.name] = (source, 0o644)
    for name in ('robot-sync-config', 'robot-vision', 'robot-rescue', 'robot-boot-check'):
        if (upload / 'scripts' / name).is_file():
            targets[SBIN_DIR / name] = (upload / 'scripts' / name, 0o755)

    if (upload / 'deploy/robotd.toml').is_file():
        if CONFIG.is_symlink():
            raise RuntimeError(f'Unexpected configuration symlink: {CONFIG}')
        targets[CONFIG] = targets[release / 'deploy/robotd.toml']
    units = (ROBOTD, 'configd.service', *CLIENTS) if quick else (ROBOTD, 'updaterd.service', 'configd.service', 'btd.service',
                                            'tofd.service', *CLIENTS, SERVO_WEB)
    if COMPANION_SCRIPT.is_file() and (upload / 'scripts/duck_app_server.py').is_file():
        targets[COMPANION_SCRIPT] = (upload / 'scripts/duck_app_server.py', 0o644)
        units += ('duck-app.service',)
    if quick_web and systemctl('show', SERVO_WEB, '-p', 'LoadState', '--value') != 'not-found':
        units += (SERVO_WEB,)
    if voice:
        targets[VOICE_BIN] = (upload / 'bin/voiced', 0o755)
    install_targets(targets, units, upload=upload, updater=updater, release=release, include_web=not quick or quick_web)


def install_voice_only(binary, unit):
    # The developer push and signed OTA manage the rest of the release.
    # Do not stop other services or take updaterd's own lock from its postinstall hook.
    for path in (binary, unit):
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f'Incomplete XiaoZhi package: {path}')
    install_targets({VOICE_BIN: (binary, 0o755), UNIT_DIR / VOICE: (unit, 0o644)}, ())


def install_targets(targets, units, *, upload=None, updater=None, release=None, include_web=False):
    global LOG_FILE
    LOG_FILE = None
    voice = VOICE_BIN in targets
    if voice:
        targets[VOICE_CONFIG] = (voice_config(), 0o640)
        was_enabled = (UNIT_DIR / VOICE).exists() and systemctl(
            'show', '-p', 'UnitFileState', '--value', VOICE) == 'enabled'
        if (UNIT_DIR / VOICE).exists():
            units += (VOICE,)
    states = {unit: systemctl('show', '-p', 'ActiveState', '--value', unit) for unit in units}
    services = [unit for unit, state in states.items()
                if state in ('active', 'activating', 'reloading', 'refreshing')]
    to_stop = [unit for unit, state in states.items() if state not in ('inactive', 'failed')]
    clients_to_stop = [unit for unit in to_stop if unit != ROBOTD]

    backup = Path(tempfile.mkdtemp(prefix='microduck-direct-', dir=BACKUPS))
    LOG_FILE = backup / 'update.log'
    report(f'Backup: {backup}; log: {LOG_FILE}')
    report(f'Installing {len(targets)} targets. Installed files absent from the package are preserved.')
    saved = {}
    previously_immutable = []

    replacing = False
    voice_enabled = voice_started = False
    if voice:
        prepare_voice_runtime()
    created_speech_link = None
    try:
        report('[2/7] Stopping robot services')
        if clients_to_stop:
            systemctl('stop', *reversed(clients_to_stop))
        if ROBOTD in to_stop:
            if states[ROBOTD] != 'deactivating':
                wait_until_safe_to_stop(updater.get('robot_socket', '/run/robotd.sock'))
            systemctl('stop', ROBOTD)
        if include_web:
            targets.update(servo_targets(upload))
        for target in targets:
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise RuntimeError(f'Unexpected destination: {target}')
            if target.exists():
                if is_immutable(target):
                    previously_immutable.append(target)
                copy = backup / target.relative_to('/')
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, copy)
                saved[target] = copy
        (backup / 'restore-info.json').write_text(json.dumps({
            'release': str(release or CURRENT.resolve()), 'services': services,
            'voiced_was_enabled': was_enabled if voice else None,
            'targets': [str(path) for path in targets],
            'previously_immutable': [str(path) for path in previously_immutable],
            'created_files': [str(path) for path in targets if path not in saved],
        }, indent=2) + '\n')
        report(f'[3/7] Removing existing immutable protection from {len(previously_immutable)} targets')
        for target in previously_immutable:
            report(f'chattr -i {target}')
            set_immutable(target, False)
        replacing = True
        report(f'[4/7] Installing {len(targets)} target files')
        for index, (target, (source, mode)) in enumerate(targets.items(), 1):
            label = 'board-local identity' if target == VOICE_CONFIG else (source.relative_to(upload) if upload else source.name)
            report(f'[{index}/{len(targets)}] {label} -> {target}')
            copy_atomic(target, source, mode)
            if target == VOICE_CONFIG:
                shutil.chown(target, user='root', group='voiced')
        speech_runtime = Path('/home/radxa/microduck-speech/current/.venv').resolve()
        if upload and (upload / 'speech').is_dir() and not (release / 'speech/.venv').exists() and speech_runtime.is_dir():
            (release / 'speech/.venv').symlink_to(speech_runtime, target_is_directory=True)
            created_speech_link = release / 'speech/.venv'
        if upload and any((upload / 'systemd/sysusers.d').glob('*.conf')):
            subprocess.run(['systemd-sysusers'], check=True)
        systemctl('daemon-reload')
        report(f'[5/7] Restoring immutable protection on {len(previously_immutable)} targets')
        for target in previously_immutable:
            report(f'chattr +i {target}')
            set_immutable(target, True)
        report('[6/7] Starting packaged voice service and restoring previously running services')
        if voice:
            check_voice_access('voiced', '-x', VOICE_BIN)
            check_voice_access('voiced', '-r', VOICE_CONFIG)
            if not was_enabled:
                systemctl('enable', VOICE)
                voice_enabled = True
            voice_started = True
            systemctl('start', VOICE)
            wait_voice()
        restart_failures = resume_services([unit for unit in services if unit != VOICE])
        if voice and restart_failures:
            raise RuntimeError('\n'.join(restart_failures))
    except Exception as error:
        cleanup_errors = []
        try:
            try:
                try:
                    report(f'Update failed: {error}; restoring previous files, protection and service state')
                except OSError:
                    pass  # A full log filesystem must still allow recovery.
                if replacing:
                    # Cleaning up a failed first start must not prevent restoration
                    # of the previous control binaries, configuration and units.
                    for action, needed in [('stop', voice_started and VOICE not in services),
                                           ('disable', voice_enabled)]:
                        if needed:
                            try:
                                systemctl(action, VOICE)
                            except RuntimeError as cleanup_error:
                                cleanup_errors.append(str(cleanup_error))
                    if services:
                        systemctl('stop', *reversed(services))
                    restore_files(targets, saved)
            finally:
                # Even stopping a service or copying a backup can fail. Protect each
                # original target independently before deciding whether to restart.
                restore_protection(previously_immutable)
            if created_speech_link is not None:
                created_speech_link.unlink(missing_ok=True)
            systemctl('daemon-reload')
            failures = cleanup_errors + resume_services(services)
            if failures:
                raise RuntimeError('\n'.join(failures))
        except Exception as rollback_error:
            raise RuntimeError(f'{error}. Restore failed: {rollback_error}. Backup: {backup}') from rollback_error
        raise RuntimeError(f'{error}. Restored the previous files and service state. Backup: {backup}') from error

    if restart_failures:
        raise RuntimeError('Files installed, but services could not restart. Backup: '
                           + str(backup) + '\n' + '\n'.join(restart_failures))
    report(f'[7/7] Update complete: {len(targets)} files installed; original write protection restored.')


def interrupted(signum, _frame):
    raise InterruptedError(f'Interrupted by signal {signum}.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('upload', type=Path, nargs='?')
    parser.add_argument('--voice-only', nargs=2, type=Path, metavar=('BINARY', 'UNIT'))
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    if args.voice_only:
        if args.upload or args.quick:
            parser.error('--voice-only cannot be combined with a board update')
        return install_voice_only(*args.voice_only)
    if not args.upload:
        parser.error('an upload directory is required')
    updater = tomllib.loads(UPDATER.read_text())
    if Path(updater['component']['daemon']['install_dir']).resolve() != CURRENT.parent.resolve():
        raise RuntimeError('This installer needs the standard MicroDuck daemon directory.')
    with (Path(updater['state_dir']) / 'update.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another update is running.') from error
        apply(args.upload, updater, quick=args.quick)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        report(f'Update failed: {error}')
        sys.exit(1)
