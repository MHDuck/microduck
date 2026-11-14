import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib


CURRENT = Path('/opt/robot/daemon/current')
CONFIG = Path('/etc/robot/robotd.toml')
UPDATER = Path('/etc/robot/updater.toml')
BACKUPS = Path('/var/backups')
ROBOTD = 'robotd.service'
CLIENTS = ('mediad.service', 'padd.service', 'vision-follow.service')
SERVO_WEB = 'servo-web.service'
PAYLOAD_DIRS = ('bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow',
                'tools', 'scripts', 'systemd', 'docs')
BINARIES = ('robotd', 'mediad', 'padd', 'updaterd', 'btd', 'configd', 'robotctl',
            'tofd', 'sounds', 'pet-detect', 'pet-features')


def report(message):
    try:
        print(message, flush=True)
    except BrokenPipeError:
        pass


def systemctl(*args):
    result = subprocess.run(['/usr/bin/systemctl', *args], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'systemctl ' + ' '.join(args))
    return result.stdout.strip()


def rpc(path, method):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(2)
        client.connect(str(path))
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': {}}
        client.sendall((json.dumps(request) + '\n').encode())
        with client.makefile('rb') as stream:
            reply = stream.readline(65536)
    if not reply:
        raise ConnectionError('robotd closed the socket')
    return json.loads(reply)['result']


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


def restore_files(targets, saved, previously_immutable, replacing):
    failures = []
    for target in reversed(targets):
        try:
            if replacing:
                if target.exists() and is_immutable(target):
                    set_immutable(target, False)
                if target in saved:
                    copy = saved[target]
                    copy_atomic(target, copy, stat.S_IMODE(copy.stat().st_mode))
                else:
                    target.unlink(missing_ok=True)
            if target in previously_immutable and not is_immutable(target):
                set_immutable(target, True)
        except Exception as error:
            failures.append(f'{target}: {error}')
    if failures:
        raise RuntimeError('\n'.join(failures))


def payload_files(upload):
    for name in [*(f'bin/{name}' for name in BINARIES), 'deploy/robotd.toml',
                 'tools/servo-web/server.py', 'scripts/servo-web-launcher.py']:
        if not (upload / name).is_file():
            raise RuntimeError(f'Missing full-update file: {name}')
    tomllib.loads((upload / 'deploy/robotd.toml').read_text(encoding='utf-8'))
    files = []
    for folder in PAYLOAD_DIRS:
        for path in sorted((upload / folder).rglob('*')):
            if any(part in ('.venv', '__pycache__') for part in path.relative_to(upload).parts):
                continue
            if path.is_symlink():
                raise RuntimeError(f'Payload symlinks are not supported: {path}')
            if path.is_file():
                files.append(path)
    return files


def editable_model_or_config(path):
    return path.suffix.lower() == '.onnx' or path.name == 'robotd.toml'


def servo_targets(upload):
    spec = importlib.util.spec_from_file_location('servo_ota', upload / 'scripts/setup-servo-web-ota.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    directory = module.check_install(upload)
    if directory is None:
        return {}
    entry = directory / 'server.py'
    targets = {}
    if module.MARKER not in entry.read_bytes()[:160]:
        targets[directory / '.server-before-ota.py'] = (entry, stat.S_IMODE(entry.stat().st_mode))
    targets[entry] = (upload / 'scripts/servo-web-launcher.py', stat.S_IMODE(entry.stat().st_mode))
    return targets


def apply(upload, updater):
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
            targets[Path('/etc/systemd/system') / source.name] = (source, 0o644)
    for source in (upload / 'systemd/sysusers.d').glob('*.conf'):
        targets[Path('/usr/lib/sysusers.d') / source.name] = (source, 0o644)
    for name in ('robot-sync-config', 'robot-vision', 'robot-rescue', 'robot-boot-check'):
        if (upload / 'scripts' / name).is_file():
            targets[Path('/usr/local/sbin') / name] = (upload / 'scripts' / name, 0o755)

    if CONFIG.is_symlink():
        raise RuntimeError(f'Unexpected configuration symlink: {CONFIG}')
    targets[CONFIG] = targets[release / 'deploy/robotd.toml']
    units = list(dict.fromkeys((ROBOTD, 'updaterd.service', 'configd.service', 'btd.service',
                               'tofd.service', *CLIENTS, SERVO_WEB)))
    states = {unit: systemctl('show', '-p', 'ActiveState', '--value', unit) for unit in units}
    services = [unit for unit, state in states.items()
                if state in ('active', 'activating', 'reloading', 'refreshing')]
    to_stop = [unit for unit, state in states.items() if state not in ('inactive', 'failed')]
    clients_to_stop = [unit for unit in to_stop if unit != ROBOTD]

    backup = Path(tempfile.mkdtemp(prefix='microduck-direct-', dir=BACKUPS))
    saved = {}
    previously_immutable = []

    replacing = False
    created_speech_link = None
    try:
        if clients_to_stop:
            systemctl('stop', *reversed(clients_to_stop))
        if ROBOTD in to_stop:
            if states[ROBOTD] != 'deactivating':
                wait_until_safe_to_stop(updater['robot_socket'])
            systemctl('stop', ROBOTD)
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
            'release': str(release), 'services': services,
            'targets': [str(path) for path in targets],
            'previously_immutable': [str(path) for path in previously_immutable],
            'created_files': [str(path) for path in targets if path not in saved],
        }, indent=2) + '\n')
        report(f'Backup: {backup}')
        for target in previously_immutable:
            set_immutable(target, False)
        replacing = True
        for target, (source, mode) in targets.items():
            copy_atomic(target, source, mode)
        speech_runtime = Path('/home/radxa/microduck-speech/current/.venv').resolve()
        if not (release / 'speech/.venv').exists() and speech_runtime.is_dir():
            (release / 'speech/.venv').symlink_to(speech_runtime, target_is_directory=True)
            created_speech_link = release / 'speech/.venv'
        subprocess.run(['systemd-sysusers'], check=True)
        systemctl('daemon-reload')
        for target in previously_immutable:
            if not editable_model_or_config(target):
                set_immutable(target, True)
        restart_failures = resume_services(services)
    except Exception as error:
        try:
            if replacing and services:
                systemctl('stop', *reversed(services))
            restore_files(targets, saved, previously_immutable, replacing)
            if created_speech_link is not None:
                created_speech_link.unlink(missing_ok=True)
            systemctl('daemon-reload')
            failures = resume_services(services)
            if failures:
                raise RuntimeError('\n'.join(failures))
        except Exception as rollback_error:
            raise RuntimeError(f'{error}. Restore failed: {rollback_error}. Backup: {backup}') from rollback_error
        raise RuntimeError(f'{error}. Restored the previous files and service state. Backup: {backup}') from error

    report(f'Replaced {len(targets)} files. ONNX and robotd.toml remain writable; other existing +i locks restored.')
    report('Direct Update preserves the OTA version identity; use the Gitee OTA release for a version switch.')
    if restart_failures:
        raise RuntimeError('Files installed, but services could not restart. Backup: '
                           + str(backup) + '\n' + '\n'.join(restart_failures))


def interrupted(signum, _frame):
    raise InterruptedError(f'Interrupted by signal {signum}.')


def main():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    updater = tomllib.loads(UPDATER.read_text())
    if Path(updater['component']['daemon']['install_dir']).resolve() != CURRENT.parent.resolve():
        raise RuntimeError('This installer needs the standard MicroDuck daemon directory.')
    with (Path(updater['state_dir']) / 'update.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError('Another update is running.') from error
        apply(Path(sys.argv[1]), updater)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        report(f'Update failed: {error}')
        sys.exit(1)
