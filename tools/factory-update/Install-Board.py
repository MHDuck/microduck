import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.parse import urlsplit
import uuid


CURRENT = Path('/opt/robot/daemon/current')
CONFIG = Path('/etc/robot/robotd.toml')
UPDATER = Path('/etc/robot/updater.toml')
BACKUPS = Path('/var/backups')
UNIT_DIR = Path('/etc/systemd/system')
SYSUSERS_DIR = Path('/usr/lib/sysusers.d')
SBIN_DIR = Path('/usr/local/sbin')
COMPANION_SCRIPT = Path('/opt/duck-app/duck_app_server.py')
AUDIO_DIR = Path('/var/lib/duck-audio')
LOG_FILE = None
ROBOTD = 'robotd.service'
VOICE = 'voiced.service'
VOICE_BIN = Path('/opt/robot/voice/bin/voiced')
VOICE_CONFIG = Path('/etc/robot/voiced.json')
VOICE_SOCKET = Path('/run/voiced/voice.sock')
LEGACY_VOICE = Path('/home/radxa/xiaozhi/xiaozhi_config.json')
CLIENTS = ('mediad.service', 'padd.service', 'vision-follow.service')
POLICY_SLOTS = ('walk', 'roller', 'stand', 'sitstand', 'ground_pick', 'kick_left',
                'kick_right', 'roulade', 'handstand', 'hop_stable')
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
    except OSError:
        pass
    if LOG_FILE is not None:
        try:
            with LOG_FILE.open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')
        except OSError as error:
            # The same disk can be full during rollback. Keep systemctl usable.
            try:
                print(f'WARNING: cannot write {LOG_FILE}: {error}', file=sys.stderr)
            except OSError:
                pass


def systemctl(*args):
    if args and args[0] != 'show':
        report('systemctl ' + ' '.join(args))
    try:
        result = subprocess.run(['/usr/bin/systemctl', *args], capture_output=True, text=True, timeout=260)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f'systemctl {" ".join(args)}: {error}') from error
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


class InvalidVoiceIdentity(ValueError):
    pass


def check_voice_settings(path, cfg):
    # Match voiced's required fields and endpoint schemes before stopping any
    # service. Never print credentials or silently reset a malformed binding.
    fields = {'device_id', 'client_id', 'socket', 'ws_token', 'ws_url', 'ota_url', 'playback_device'}
    if (cfg.keys() - fields or not isinstance(cfg.get('ws_token'), str)
            or not isinstance(cfg.get('playback_device'), str) or not cfg['playback_device']):
        raise InvalidVoiceIdentity(path)
    for field, scheme in (('ws_url', 'wss'), ('ota_url', 'https')):
        value = cfg.get(field)
        if value is None and field == 'ota_url':
            continue
        if not isinstance(value, str):
            raise InvalidVoiceIdentity(path)
        try:
            url = urlsplit(value)
            _ = url.port
        except ValueError as error:
            raise InvalidVoiceIdentity(path) from error
        local = url.hostname in ('localhost', '127.0.0.1', '::1')
        if not url.hostname or (url.scheme != scheme and not (local and url.scheme == scheme[:-1])):
            raise InvalidVoiceIdentity(path)


def voice_config():
    # A broken identity must never silently turn a previously bound duck into a new one.
    for path in (VOICE_CONFIG, LEGACY_VOICE):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise RuntimeError(f'Unexpected XiaoZhi config path: {path}')
        if not path.exists():
            continue
        raw = path.read_bytes()
        try:
            old = json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise InvalidVoiceIdentity(path) from error
        if not isinstance(old, dict):
            raise InvalidVoiceIdentity(path)
        for field in ('device_id', 'client_id'):
            value = old.get(field)
            if not isinstance(value, str) or not value.strip() or value in ('unknown-device', 'unknown-client'):
                raise InvalidVoiceIdentity(path)
        if path == VOICE_CONFIG:
            report('XiaoZhi: keeping existing board identity and playback settings')
            unchanged = 'listen' not in old and 'access_key' not in old and old.get('socket') == str(VOICE_SOCKET)
            old.pop('listen', None)
            old.pop('access_key', None)
            old['socket'] = str(VOICE_SOCKET)
            check_voice_settings(path, old)
            return raw if unchanged else (json.dumps(old, indent=2) + '\n').encode()
        report('XiaoZhi: importing standalone identity from this board')
        break
    else:
        report('XiaoZhi: creating a new identity on this board')
        old = {'device_id': device_mac(), 'client_id': str(uuid.uuid4())}
    cfg = dict(socket=str(VOICE_SOCKET), device_id=old['device_id'], client_id=old['client_id'],
               ota_url=old.get('ota_url') or 'https://api.tenclass.net/xiaozhi/ota/',
               ws_url=old.get('ws_url') or 'wss://api.tenclass.net/xiaozhi/v1/',
               ws_token=old.get('ws_token', 'test-token'), playback_device='default')
    check_voice_settings(LEGACY_VOICE, cfg)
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
    command = [sys.executable, '-I', '-B', '-c', probe, str(path), str(mode)]
    method = 'subprocess'
    try:
        try:
            subprocess.run(command, check=True, user=user, group='mediad', extra_groups=groups)
        except PermissionError as error:
            # Already-installed updaterd units can lack CAP_SETUID. Only retry
            # credential setup, never a failed os.access() or a denied executable.
            if error.errno != errno.EPERM or error.filename is not None:
                raise
            method = 'systemd-run'
            report(f'XiaoZhi: cannot switch user (EPERM), checking {flag} {path} as {user} via systemd-run')
            unit = ['/usr/bin/systemd-run', '--quiet', '--wait', '--pipe', '--collect',
                    f'--uid={user}', '--gid=mediad', '--property=NoNewPrivileges=yes',
                    '--property=RuntimeMaxSec=10s']
            if groups:
                unit.append('--property=SupplementaryGroups=' + ' '.join(groups))
            subprocess.run([*unit, '--', *command], check=True, timeout=15)
    except (KeyError, OSError, subprocess.SubprocessError) as error:
        detail = f'exit {error.returncode}' if isinstance(error, subprocess.CalledProcessError) else str(error)
        raise RuntimeError(f'XiaoZhi access check failed for {user}: {flag} {path} ({method}: {detail})') from error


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


def resume_services(services, *, restoring=False):
    failures = []
    for unit in services:
        # A restored client must not pull in a robotd or mediad that was stopped before the update.
        options = ('--job-mode=ignore-requirements',)
        try:
            systemctl('start', *options, unit)
        except RuntimeError as error:
            failures.append(f'{unit} - {error}')
            if not restoring:
                break
    return failures


def validate_policy(targets, release, defaults):
    # A partial kit may refer to a model retained on the board. Check the
    # merged result before stopping services, including optional configured slots.
    config = targets[CONFIG][0] if CONFIG in targets else CONFIG
    data = config if isinstance(config, bytes) else config.read_bytes() if config.exists() else b''
    policy = tomllib.loads(data.decode('utf-8')).get('policy')
    if policy is None:
        return True
    if policy.get('enabled') is False:
        return False
    for slot in (*POLICY_SLOTS, 'stand_calibration'):
        value = policy.get(slot)
        if value is None and slot in defaults:
            value = str(CURRENT / 'policies' / defaults[slot])
        if value is None or (slot not in ('walk', 'roller') and str(value).lower() == 'none'):
            continue
        path = Path(value)
        if path.is_relative_to(CURRENT):
            path = release / path.relative_to(CURRENT)
        source = targets[path][0] if path in targets else path
        if not source.is_file() or not source.stat().st_size:
            raise RuntimeError(f'Missing or empty policy.{slot}: {value}')
    return True


class PolicyUnavailable(RuntimeError):
    pass


def fallback_policy(merge, merged, defaults, error):
    # Most ONNX errors identify a specific file. Keep other local bindings.
    # An unlabelled inference failure gets a single retry with the packaged policy.
    active = tomllib.loads(merged.decode())['policy']
    shipped = tomllib.loads(defaults.decode())['policy']
    custom = {key: active[key] for key in POLICY_SLOTS if key in active and active[key] != shipped.get(key)}
    failed = {key for key, value in custom.items() if f'{value}:' in str(error)}
    if not failed:
        return defaults
    retained = ''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n'
                       for key, value in custom.items() if key not in failed)
    return merge(('[policy]\n' + retained).encode(), defaults)


def wait_robot(robot_socket, policy_enabled):
    deadline = time.monotonic() + 30
    while True:
        try:
            health = rpc(robot_socket, 'robot.health')
            if policy_enabled:
                bindings = rpc(robot_socket, 'robot.subscribe', {'hz': 1})
                unavailable = bindings.get('unavailable')
                if unavailable:
                    if (str(unavailable).startswith('运动模式未确认')
                            and rpc(robot_socket, 'robot.mode').get('mode') == 'unknown'):
                        if health.get('degraded') is True:
                            report('WARNING: 软件已更新，尚未验收运动。请托稳鸭子并卸力，在 App 中按实际硬件选择 walk 或 roller。')
                            return
                        # A startup or loop failure still needs to clear the health gate.
                    else:
                        raise PolicyUnavailable(f'Policy unavailable: {unavailable}')
            if health.get('degraded') is True:
                report(f"WARNING: robotd degraded, motion not verified: {health.get('reason')}")
                return
            if health.get('healthy') is True:
                return
            reason = health.get('reason') or 'not ready'
        except (ConnectionError, FileNotFoundError, TimeoutError) as error:
            reason = str(error)
        if time.monotonic() >= deadline:
            raise RuntimeError(f'robotd health check failed: {reason}')
        time.sleep(0.25)


def check_space(targets):
    # Account for the old copy, newly created files and one atomic replacement
    # on each filesystem. Keep room to restore the largest old file as well.
    volumes = {}

    def volume(path):
        while not path.exists():
            path = path.parent
        return volumes.setdefault(path.stat().st_dev, [path, 0, 0])

    backups = volume(BACKUPS)
    for target, (source, _) in targets.items():
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError(f'Unexpected destination: {target}')
        old = target.stat().st_size if target.exists() else 0
        new = len(source) if isinstance(source, bytes) else source.stat().st_size
        backups[1] += old
        destination = volume(target.parent)
        destination[1] += max(0, new - old)
        destination[2] = max(destination[2], new, old)
    for path, growth, scratch in volumes.values():
        required = growth + scratch + 8 * 1024 * 1024
        if shutil.disk_usage(path).free < required:
            raise RuntimeError(f'Insufficient space on {path}: need {required} bytes. Check {BACKUPS}.')


def verify_installed(target, source):
    def digest(path):
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').digest()

    expected = hashlib.sha256(source).digest() if isinstance(source, bytes) else digest(source)
    if digest(target) != expected:
        raise RuntimeError(f'Installed file verification failed: {target}')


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
    required = {Path('bin/robotd'), Path('bin/mediad'), Path('bin/configd'), Path('scripts/robot-sync-config'),
                Path('systemd/configd.service'), Path('deploy/robotd.toml'),
                Path('scripts/keyboard-control.py')}
    models = {name for name in names if name.parent == Path('policies') and name.suffix.lower() == '.onnx'}
    web = {name for name in names if SERVO_WEB_PATH in name.parents}
    companion = names & {Path('scripts/duck_app_server.py')}
    if required - names:
        raise RuntimeError('Missing quick update files: ' + ', '.join(map(str, sorted(required - names))))
    if not models or names - (required | models | web | companion):
        raise RuntimeError('Quick update requires policies/*.onnx and allows only robotd, mediad, configd, '
                           'configd.service, robotd.toml, robot-sync-config, keyboard-control.py, those models, '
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


def app_runtime_redirects(unit_dir):
    """Retire only the exact launch overrides created by APP/board/install-runtime.sh."""
    changes = {}
    for name in ('robotd', 'mediad'):
        path = unit_dir / f'{name}.service.d' / '90-duck-app-runtime.conf'
        if not path.exists():
            continue
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            raise RuntimeError(f'Unexpected APP service override: {path}')
        old = f'/opt/duck-app/bin/{name}'
        data = path.read_text(encoding='utf-8')
        if old not in data:
            continue
        prefix = '[Service]\nExecStart=\nExecStart='
        suffix = '\nStateDirectory=duck-audio\nStateDirectoryMode=0750\n' if name == 'mediad' else '\n'
        if not re.fullmatch(re.escape(prefix + old) + r'(?: [A-Za-z0-9_./:=+,-]+)*' + re.escape(suffix), data):
            raise RuntimeError(f'Custom APP service override at {path}. Check ExecStart before updating.')
        changes[path] = (data.replace(old, f'{CURRENT}/bin/{name}', 1).encode(), stat.S_IMODE(path.stat().st_mode))
        report(f'Migrating APP override to current release: {path}')
    return changes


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
    redirects = app_runtime_redirects(UNIT_DIR)
    app_robot = (UNIT_DIR / 'robotd.service.d/90-duck-app-runtime.conf' in redirects
                 and 'path=/opt/duck-app/bin/robotd ;' in command)
    if (f'path={CURRENT}/bin/robotd ;' not in command and not app_robot) or '--params' in command:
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
    if any(release / 'bin' / name in targets for name in ('robotd', 'mediad')):
        targets.update(redirects)
    install_targets(targets, units, upload=upload, updater=updater, release=release, include_web=not quick or quick_web)


def apply_personal(upload, updater):
    """Map the flat scp upload onto the same backup, verification and rollback transaction."""
    release = CURRENT.resolve(strict=True)
    if release.parent != (CURRENT.parent / 'releases').resolve():
        raise RuntimeError(f'Unexpected release directory: {release}')
    audio = UNIT_DIR / 'mediad.service.d'
    for directory in (audio, AUDIO_DIR):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise RuntimeError(f'Refusing invalid audio-library deployment directory: {directory}')
    targets = {
        CONFIG: (upload / 'robotd.toml', 0o644),
        audio / '60-duck-audio.conf': (upload / '60-duck-audio.conf', 0o644),
        UNIT_DIR / 'configd.service': (upload / 'configd.service', 0o644),
        UNIT_DIR / VOICE: (upload / VOICE, 0o644),
        VOICE_BIN: (upload / 'voiced', 0o755),
        SBIN_DIR / 'robot-sync-config': (upload / 'robot-sync-config', 0o755),
    }
    for name in ('robotd', 'mediad', 'padd', 'configd', 'voiced', 'updaterd', 'robotctl'):
        targets[release / 'bin' / name] = (upload / name, 0o755)
    for model in sorted(upload.glob('*.onnx')):
        targets[release / 'policies' / model.name] = (model, 0o644)
    for name in ('keyboard-control.py', 'duck-voice.py', 'camera-detect-test.py',
                 'standup-test.py', 'capture-stand-calibration.py', 'robot-sync-config'):
        targets[release / 'scripts' / name] = (upload / name, 0o644 if name == 'keyboard-control.py' else 0o755)
    units = ['configd.service', ROBOTD, 'updaterd.service', *CLIENTS, SERVO_WEB]
    if COMPANION_SCRIPT.is_file():
        targets[COMPANION_SCRIPT] = (upload / COMPANION_SCRIPT.name, 0o644)
        units.append('duck-app.service')
    for target, (source, _) in targets.items():
        if target.is_relative_to(release) and not target.parent.resolve().is_relative_to(release):
            raise RuntimeError(f'Unexpected destination: {target}')
        if source.is_symlink() or not source.is_file() or not source.stat().st_size:
            raise RuntimeError(f'Invalid personal upload: {source}')
    targets.update(app_runtime_redirects(UNIT_DIR))
    install_targets(targets, units, upload=upload, updater=updater, release=release, personal=True)


def install_voice_only(binary, unit):
    # The signed OTA manages the rest of the release.
    # Do not stop other services or take updaterd's own lock from its postinstall hook.
    for path in (binary, unit):
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise RuntimeError(f'Incomplete XiaoZhi package: {path}')
    install_targets({VOICE_BIN: (binary, 0o755), UNIT_DIR / VOICE: (unit, 0o644)}, ())


def pending_install(path, release):
    # The update lock serializes direct installs. Accept only names that the
    # current installer already manages, never commands or arbitrary targets.
    if not path.exists():
        return [], []
    try:
        record = json.loads(path.read_bytes())
        names, protected = record['services'], record['protected']
        if (record['release'] != str(release) or not isinstance(names, list)
                or not isinstance(protected, list) or not all(isinstance(p, str) for p in names + protected)):
            raise ValueError('unrelated or invalid install state')
    except (ValueError, KeyError, TypeError, RecursionError):
        report(f'WARNING: saving unreadable or superseded direct-install state in {path}.previous')
        path.replace(path.with_name(path.name + '.previous'))
        return [], []
    report('Retrying an interrupted direct install. Restoring prior service and file protection settings.')
    return names, protected


def save_pending_install(path, release, services, protected):
    data = dict(release=str(release), services=services, protected=list(map(str, protected)))
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(data).encode())
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    parent = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def install_targets(targets, units, *, upload=None, updater=None, release=None, include_web=False,
                    personal=False):
    global LOG_FILE
    LOG_FILE = None
    voice = VOICE_BIN in targets
    warning = None
    if voice:
        try:
            targets[VOICE_CONFIG] = (voice_config(), 0o640)
        except InvalidVoiceIdentity as error:
            # Leave both the binding and any installed service untouched. The
            # release copy is inert until the original identity is repaired.
            warning = f'WARNING: XiaoZhi skipped. Invalid settings or identity preserved at {error}. Repair before retrying voice.'
            report(warning)
            targets.pop(VOICE_BIN)
            targets.pop(UNIT_DIR / VOICE)
            voice = False
            if not targets:
                return
    if voice:
        was_enabled = (UNIT_DIR / VOICE).exists() and systemctl(
            'show', '-p', 'UnitFileState', '--value', VOICE) == 'enabled'
        if (UNIT_DIR / VOICE).exists():
            units = (*units, VOICE)
    if include_web:
        targets.update(servo_targets(upload))
    defaults = None
    policy_defaults = {}
    helper = targets.get(SBIN_DIR / 'robot-sync-config')
    if CONFIG in targets and helper:
        shared = runpy.run_path(str(helper[0]))
        policy_defaults = shared.get('POLICY_DEFAULTS', {})
        if CONFIG.is_file() and not CONFIG.is_symlink():
            package = targets[CONFIG][0].read_bytes()
            merge = shared.get('merge_policy_bindings')
            if not merge:
                raise RuntimeError('Outdated robot-sync-config. Use the helper from the current update kit.')
            merged = merge(CONFIG.read_bytes(), package)
            if merged != package:
                defaults = package
                targets[CONFIG] = (merged, 0o644)
                report('Preserving board-local policy bindings')
    policy_enabled = validate_policy(targets, release, policy_defaults) if release else False
    check_space(targets)
    states = {unit: systemctl('show', '-p', 'ActiveState', '--value', unit) for unit in units}
    services = [unit for unit, state in states.items()
                if state in ('active', 'activating', 'reloading', 'refreshing')]
    pending = BACKUPS / '.microduck-direct-pending.json' if release else None
    restore_locks = []
    if pending:
        interrupted_services, restore_locks = pending_install(pending, release)
        services.extend(unit for unit in units if unit in interrupted_services and unit not in services)
    to_stop = [unit for unit, state in states.items() if state not in ('inactive', 'failed')]
    clients_to_stop = [unit for unit in to_stop if unit != ROBOTD]
    # A failed service may become inactive when stopped during rollback. Retry
    # its original binary too, so a second repair can distinguish it from an
    # explicitly stopped service without relying on a stale state file.
    repairing = [unit for unit in units if states[unit] == 'failed' and
                 ((release and release / 'bin' / unit.removesuffix('.service') in targets)
                  or (unit == 'duck-app.service' and COMPANION_SCRIPT in targets))]
    resume = [unit for unit in units if unit != VOICE and (
        unit in services or unit in repairing
        or (personal and unit in (ROBOTD, 'configd.service', 'updaterd.service')))]
    if personal and SERVO_WEB in resume:
        resume.remove(SERVO_WEB)  # Only robotd may own the bus after a developer push.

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
    if pending:
        # SIGKILL and lost power cannot run the exception handler. Write the
        # intent before stopping any client, then checkpoint again before -i.
        save_pending_install(pending, release, services, restore_locks)
    created_speech_link = None
    try:
        report('[2/7] Stopping robot services')
        if clients_to_stop:
            systemctl('stop', *reversed(clients_to_stop))
        if ROBOTD in to_stop:
            if states[ROBOTD] != 'deactivating':
                wait_until_safe_to_stop(updater.get('robot_socket', '/run/robotd.sock'))
            systemctl('stop', ROBOTD)
        for target in targets:
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise RuntimeError(f'Unexpected destination: {target}')
            if target.exists():
                if is_immutable(target) or str(target) in restore_locks:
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
        if pending:
            save_pending_install(pending, release, services, previously_immutable)
        report(f'[3/7] Removing existing immutable protection from {len(previously_immutable)} targets')
        for target in previously_immutable:
            report(f'chattr -i {target}')
            set_immutable(target, False)
        replacing = True
        report(f'[4/7] Installing {len(targets)} target files')
        for index, (target, (source, mode)) in enumerate(targets.items(), 1):
            label = 'board-local configuration' if isinstance(source, bytes) else (source.relative_to(upload) if upload else source.name)
            report(f'[{index}/{len(targets)}] {label} -> {target}')
            copy_atomic(target, source, mode)
            verify_installed(target, source)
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
        # Verify the controller before clients can send commands. If a preserved
        # local policy fails to load, leave its files intact and retry with bundled bindings.
        core = [unit for unit in resume if unit in (ROBOTD, 'configd.service', 'updaterd.service')]
        restart_failures = resume_services(core)
        if restart_failures:
            raise RuntimeError('\n'.join(restart_failures))
        if ROBOTD in resume:
            socket_path = updater.get('robot_socket', '/run/robotd.sock')
            for attempt in range(len(POLICY_SLOTS) + 1):
                try:
                    wait_robot(socket_path, policy_enabled)
                    break
                except PolicyUnavailable as error:
                    if defaults is None or merged == defaults or attempt == len(POLICY_SLOTS):
                        raise
                    report(f'WARNING: {error}. Retrying packaged policy. Local settings saved at {backup}')
                    merged = fallback_policy(merge, merged, defaults, error)
                wait_until_safe_to_stop(socket_path)
                systemctl('stop', ROBOTD)
                if CONFIG in previously_immutable:
                    set_immutable(CONFIG, False)
                copy_atomic(CONFIG, merged, 0o644)
                verify_installed(CONFIG, merged)
                if CONFIG in previously_immutable:
                    set_immutable(CONFIG, True)
                systemctl('start', '--job-mode=ignore-requirements', ROBOTD)
        restart_failures = resume_services([unit for unit in resume if unit not in core])
        if restart_failures:
            raise RuntimeError('\n'.join(restart_failures))
        for unit in resume:
            systemctl('is-active', unit)
    except Exception as error:
        cleanup_errors = []
        try:
            try:
                report(f'Update failed: {error}; restoring previous files, protection and service state')
                if replacing:
                    # Cleaning up a failed first start must not prevent restoration
                    # of the previous control binaries, configuration and units.
                    for action, needed in [('stop', voice_started),
                                           ('disable', voice_enabled)]:
                        if needed:
                            try:
                                systemctl(action, VOICE)
                            except RuntimeError as cleanup_error:
                                cleanup_errors.append(str(cleanup_error))
                    if resume:
                        try:
                            systemctl('stop', *reversed(resume))
                        except RuntimeError as cleanup_error:
                            cleanup_errors.append(str(cleanup_error))
                    restore_files(targets, saved)
            finally:
                # Even stopping a service or copying a backup can fail. Protect each
                # original target independently before deciding whether to restart.
                try:
                    restore_protection(previously_immutable)
                except RuntimeError as cleanup_error:
                    cleanup_errors.append(str(cleanup_error))
            if created_speech_link is not None:
                created_speech_link.unlink(missing_ok=True)
            systemctl('daemon-reload')
            cleanup_errors.extend(resume_services(services, restoring=True))
            for failure in resume_services([unit for unit in repairing if unit != VOICE], restoring=True):
                report(f'WARNING: service was already failed before update: {failure}')
        except Exception as rollback_error:
            cleanup_errors.append(str(rollback_error))
        if cleanup_errors:
            details = '\n'.join(cleanup_errors)
            raise RuntimeError(f'{error}. Restore failed: {details}. Backup: {backup}') from error
        if pending:
            pending.unlink(missing_ok=True)
        raise RuntimeError(f'{error}. Restored the previous files and service state. Backup: {backup}') from error

    if pending:
        pending.unlink(missing_ok=True)
    if warning:
        report(warning)
    report(f'[7/7] Update complete: {len(targets)} files installed; original write protection restored.')


def interrupted(signum, _frame):
    # subprocess.communicate retries InterruptedError internally.
    raise RuntimeError(f'Interrupted by signal {signum}.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('upload', type=Path, nargs='?')
    parser.add_argument('--voice-only', nargs=2, type=Path, metavar=('BINARY', 'UNIT'))
    parser.add_argument('--quick', action='store_true')
    parser.add_argument('--personal', action='store_true')
    parser.add_argument('--migrate-app-runtime', type=Path, metavar='UNIT_DIR')
    args = parser.parse_args()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    if args.migrate_app_runtime:
        if args.upload or args.quick or args.personal or args.voice_only:
            parser.error('--migrate-app-runtime cannot be combined with a board update')
        # OTA already holds update.lock and owns the service restart sequence.
        redirects = app_runtime_redirects(args.migrate_app_runtime)
        if redirects:
            install_targets(redirects, ())
        return
    if args.voice_only:
        if args.upload or args.quick or args.personal:
            parser.error('--voice-only cannot be combined with a board update')
        return install_voice_only(*args.voice_only)
    if not args.upload:
        parser.error('an upload directory is required')
    if args.quick and args.personal:
        parser.error('choose one update mode')
    updater = tomllib.loads(UPDATER.read_text())
    if Path(updater['component']['daemon']['install_dir']).resolve() != CURRENT.parent.resolve():
        raise RuntimeError('This installer needs the standard MicroDuck daemon directory.')
    with (Path(updater['state_dir']) / 'update.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another update is running.') from error
        with (CONFIG.parent / '.duck-model.lock').open('a') as model:
            try:
                fcntl.flock(model, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('A model update is running. Retry when it finishes.') from error
            if args.personal:
                apply_personal(args.upload.resolve(strict=True), updater)
            else:
                apply(args.upload, updater, quick=args.quick)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        report(f'Update failed: {error}')
        sys.exit(1)
