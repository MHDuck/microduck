import argparse
import fcntl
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
UNIT_DIR = Path('/etc/systemd/system')
SYSUSERS_DIR = Path('/usr/lib/sysusers.d')
SBIN_DIR = Path('/usr/local/sbin')
COMPANION_SCRIPT = Path('/opt/duck-app/duck_app_server.py')
LOG_FILE = None
ROBOTD = 'robotd.service'
CLIENTS = ('mediad.service', 'padd.service', 'vision-follow.service')
SERVO_WEB = 'servo-web.service'
SERVO_WEB_PATH = Path('tools/servo-web')
SERVO_NAME_RULE = Path('/etc/sudoers.d/servo-web-name')
SERVO_WEB_LOCAL_DATA = {'directions.json', 'poses', 'calib', 'logs', 'data'}
PAYLOAD_DIRS = ('bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow',
                'tools', 'scripts', 'systemd', 'docs')
BINARIES = ('robotd', 'mediad', 'padd', 'updaterd', 'btd', 'configd', 'robotctl',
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
    states = {unit: systemctl('show', '-p', 'ActiveState', '--value', unit) for unit in units}
    services = [unit for unit, state in states.items()
                if state in ('active', 'activating', 'reloading', 'refreshing')]
    to_stop = [unit for unit, state in states.items() if state not in ('inactive', 'failed')]
    clients_to_stop = [unit for unit in to_stop if unit != ROBOTD]

    backup = Path(tempfile.mkdtemp(prefix='microduck-direct-', dir=BACKUPS))
    LOG_FILE = backup / 'update.log'
    report(f'Backup: {backup}; log: {LOG_FILE}')
    report(f'Package contains {len(files)} update files. Installed files absent from the package are preserved.')
    saved = {}
    previously_immutable = []

    replacing = False
    created_speech_link = None
    try:
        report('[2/7] Stopping robot services')
        if clients_to_stop:
            systemctl('stop', *reversed(clients_to_stop))
        if ROBOTD in to_stop:
            if states[ROBOTD] != 'deactivating':
                wait_until_safe_to_stop(updater.get('robot_socket', '/run/robotd.sock'))
            systemctl('stop', ROBOTD)
        if not quick or quick_web:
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
        report(f'[3/7] Removing existing immutable protection from {len(previously_immutable)} targets')
        for target in previously_immutable:
            report(f'chattr -i {target}')
            set_immutable(target, False)
        replacing = True
        report(f'[4/7] Installing {len(targets)} target files')
        for index, (target, (source, mode)) in enumerate(targets.items(), 1):
            report(f'[{index}/{len(targets)}] {source.relative_to(upload)} -> {target}')
            copy_atomic(target, source, mode)
        speech_runtime = Path('/home/radxa/microduck-speech/current/.venv').resolve()
        if (upload / 'speech').is_dir() and not (release / 'speech/.venv').exists() and speech_runtime.is_dir():
            (release / 'speech/.venv').symlink_to(speech_runtime, target_is_directory=True)
            created_speech_link = release / 'speech/.venv'
        if any((upload / 'systemd/sysusers.d').glob('*.conf')):
            subprocess.run(['systemd-sysusers'], check=True)
        systemctl('daemon-reload')
        report(f'[5/7] Restoring immutable protection on {len(previously_immutable)} targets')
        for target in previously_immutable:
            report(f'chattr +i {target}')
            set_immutable(target, True)
        report('[6/7] Restarting services that were running before the update')
        restart_failures = resume_services(services)
    except Exception as error:
        try:
            try:
                try:
                    report(f'Update failed: {error}; restoring previous files, protection and service state')
                except OSError:
                    pass  # A full log filesystem must still allow recovery.
                if replacing:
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
            failures = resume_services(services)
            if failures:
                raise RuntimeError('\n'.join(failures))
        except Exception as rollback_error:
            raise RuntimeError(f'{error}. Restore failed: {rollback_error}. Backup: {backup}') from rollback_error
        raise RuntimeError(f'{error}. Restored the previous files and service state. Backup: {backup}') from error

    if restart_failures:
        raise RuntimeError('Files installed, but services could not restart. Backup: '
                           + str(backup) + '\n' + '\n'.join(restart_failures))
    report(f'[7/7] Update complete: {len(targets)} files installed; original write protection and service state restored.')


def interrupted(signum, _frame):
    raise InterruptedError(f'Interrupted by signal {signum}.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('upload', type=Path)
    parser.add_argument('--quick', action='store_true')
    args = parser.parse_args()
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
        apply(args.upload, updater, quick=args.quick)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        report(f'Update failed: {error}')
        sys.exit(1)
