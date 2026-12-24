#!/usr/bin/python3
"""Connect an already installed, stopped servo-web to signed OTA code. Never start hardware."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

MARKER = b'# microduck-ota-servo-web-launcher\n'


def property_value(name):
    result = subprocess.run(['systemctl', 'show', 'servo-web.service', '-p', name, '--value'],
                            capture_output=True, text=True, check=True)
    return result.stdout.strip()


def check_install(release):
    if property_value('LoadState') == 'not-found':
        print('servo-web OTA: not installed; install once with scripts/web.sh --install')
        return None
    if property_value('ActiveState') not in ('inactive', 'failed'):
        raise RuntimeError('servo-web is running; stop servo-web before applying a mainboard update')
    directory = Path(property_value('WorkingDirectory'))
    if not directory.is_absolute() or not (directory / 'server.py').is_file():
        raise RuntimeError('servo-web WorkingDirectory must contain the existing server.py')
    if str(directory / 'server.py') not in property_value('ExecStart'):
        raise RuntimeError('servo-web has a custom ExecStart; expected WorkingDirectory/server.py')
    python = directory / '.venv/bin/python'
    if not python.is_file():
        raise RuntimeError(f'missing servo-web Python runtime: {python}')
    env = dict(os.environ, SERVO_WEB_DATA_DIR=str(directory), PYTHONDONTWRITEBYTECODE='1')
    subprocess.run([str(python), '-c',
                    'import sys; sys.path.insert(0, sys.argv[1]); '
                    'import server, board_media, board_sensors, smbus2; from vl53l5cx.vl53l5cx import VL53L5CX',
                    str(release / 'tools/servo-web')], env=env, check=True, timeout=30)
    entry = directory / 'server.py'
    if MARKER in entry.read_bytes()[:160] and not (directory / '.server-before-ota.py').is_file():
        raise RuntimeError('servo-web legacy backup is missing; cannot guarantee rollback')
    return directory


def replace_file(path, data, metadata):
    fd, temporary = tempfile.mkstemp(prefix='.ota-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as file:
            os.fchmod(file.fileno(), metadata.st_mode & 0o777)
            os.fchown(file.fileno(), metadata.st_uid, metadata.st_gid)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install(release, check_only=False):
    directory = check_install(release)
    if directory is None:
        return
    access = release / 'tools/servo-web/name-access.sh'
    subprocess.run(['bash', str(access), property_value('User'), *(['--print'] if check_only else [])],
                   check=True, stdout=subprocess.DEVNULL, timeout=10)
    if check_only:
        return
    entry = directory / 'server.py'
    original = entry.read_bytes()
    metadata = entry.stat()
    if MARKER not in original[:160]:
        replace_file(directory / '.server-before-ota.py', original, metadata)
    replace_file(entry, (release / 'scripts/servo-web-launcher.py').read_bytes(), metadata)
    print(f'servo-web OTA: {directory} will use the active release on its next manual start')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    install(Path.cwd(), check_only=args.check)
