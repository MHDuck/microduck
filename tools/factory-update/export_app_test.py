"""Refresh the app-test files from a tested, unmodified factory ZIP, never from a live kit."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import tomllib
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[2]
FOLDERS = {'bin', 'deploy', 'models', 'policies', 'speech', 'vision_follow', 'tools', 'scripts', 'systemd', 'docs'}
FILES = {'Install-Board.py', 'MicroDuck.SshSession.exe', 'version.toml'}
REQUIRED = FILES | {'bin/mediad', 'bin/voiced', 'bin/robotd', 'bin/configd', 'systemd/voiced.service',
                    'deploy/robotd.toml', 'docs/robot/app-xiaozhi-protocol.md'}


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def export(archive, output):
    output.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=output) as work:
        work = Path(work)
        board = work / 'board.zip'
        apk = None
        with ZipFile(archive) as src, ZipFile(board, 'w', ZIP_DEFLATED, compresslevel=9) as dst:
            for info in src.infolist():
                path = PurePosixPath(info.filename).relative_to('MicroDuck-Factory')
                if not path.parts or '..' in path.parts or '\\' in info.filename or ':' in info.filename:
                    raise ValueError(f'Unsafe archive path: {path}')
                if info.is_dir():
                    continue
                if path.parts[0] == 'APK':
                    if apk or not re.fullmatch(r'APK/MicroDuck-\d+\.\d+\.\d+\.apk', str(path)):
                        raise ValueError('Expected one versioned MicroDuck test APK')
                    apk = work / path.name
                    with src.open(info) as source, apk.open('xb') as target:
                        shutil.copyfileobj(source, target)
                elif path.parts[0] in FOLDERS or str(path) in FILES:
                    if (path.name.lower() in ('voiced.json', 'xiaozhi_config.json')
                            or path.suffix.lower() in {'.key', '.jks', '.log', '.pem', '.p12'}
                            or 'voice-factory-test' in str(path).lower()):
                        raise ValueError(f'Unexpected board-local file: {path}')
                    # Fixed ZIP timestamps avoid rewriting identical payloads on every build.
                    dst.writestr(ZipInfo(str(path)), src.read(info), compress_type=ZIP_DEFLATED, compresslevel=9)
        with ZipFile(board) as z:
            if len(z.namelist()) != len(set(z.namelist())) or REQUIRED - set(z.namelist()):
                raise ValueError('Missing or duplicate factory payload')
            version = tomllib.loads(z.read('version.toml').decode())
        if not apk or not apk.stat().st_size:
            raise ValueError('Missing test APK')
        manifest = work / 'manifest.json'
        manifest.write_text(json.dumps(dict(version=version['version'], revision=version['revision'],
                                            board_sha256=sha(board), apk=apk.name, apk_sha256=sha(apk)),
                                       indent=2) + '\n', encoding='utf-8')
        for path in (board, apk, manifest):
            path.replace(output / path.name)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, nargs='?', default=ROOT / 'dist/MicroDuck-Factory.zip')
    export(parser.parse_args().archive, ROOT / 'app-test')
