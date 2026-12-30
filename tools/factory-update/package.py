"""Unpack the full release as an editable Windows factory kit, with no signed manifest."""
import argparse
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
import zipfile

TEMPLATE = Path(__file__).resolve().parent


def unpack(artifact, output):
    with subprocess.Popen(['zstd', '-dc', str(artifact)], stdout=subprocess.PIPE) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                for entry in archive:
                    name = PurePosixPath(entry.name)
                    if name.is_absolute() or '..' in name.parts or '\\' in entry.name:
                        raise ValueError(f'Unsafe archive path: {entry.name}')
                    if entry.isdir():
                        continue
                    if not entry.isfile():
                        raise ValueError(f'Unsupported archive link: {entry.name}')
                    if entry.name.endswith(('.sha256', '.minisig')):
                        continue
                    if name.name == 'manifest.json' and (name.parts[0] == 'speech' or len(name.parts) == 1):
                        continue
                    destination = output.joinpath(*name.parts)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(entry) as source, destination.open('wb') as target:
                        shutil.copyfileobj(source, target)
                    destination.chmod(entry.mode & 0o777)
        except BaseException:
            process.kill()
            raise
        finally:
            process.stdout.close()
        if process.wait():
            raise RuntimeError('Could not decompress the release artifact')


def checked_target(path):
    path = path.absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
            raise ValueError(f'Refusing a symlink or junction in factory output: {part}')
    return path.resolve()


def check_output(output, archive_path, replace):
    for path in (output, archive_path):
        checked_target(path)
    if not replace and (output.exists() or archive_path.exists()):
        raise FileExistsError(f'Refusing to overwrite an existing factory kit: {output}')
    if output.exists() and not output.is_dir():
        raise ValueError(f'Factory output is not a directory: {output}')
    if archive_path.exists() and not archive_path.is_file():
        raise ValueError(f'Factory ZIP is not a regular file: {archive_path}')
    # A typo in --output must not move a source tree or an unrelated directory.
    if output.exists() and not all((output / name).is_file() for name in (
            'version.toml', 'Update-MicroDuck.cmd')):
        raise ValueError(f'Refusing to replace a directory without factory-kit markers: {output}')


def publish(stage, temporary_zip, output, archive_path, replace):
    check_output(output, archive_path, replace)
    # A replacement discards the old ZIP. Never discard an unrelated archive.
    if archive_path.exists():
        try:
            with zipfile.ZipFile(archive_path) as archive:
                for name in ('version.toml', 'Update-MicroDuck.cmd'):
                    archive.getinfo(f'{output.name}/{name}')
        except (KeyError, zipfile.BadZipFile) as exc:
            raise ValueError(f'Refusing to replace a ZIP without factory-kit markers: {archive_path}') from exc
    moved, installed = [], []
    # Keep the rollback area outside staging so a failed restore preserves the originals.
    previous = Path(tempfile.mkdtemp(prefix='.factory-previous-', dir=output.parent))
    try:
        for target in (output, archive_path):
            if target.exists():
                saved = previous / target.name
                target.rename(saved)
                moved.append((target, saved))
        for source, target in ((stage, output), (temporary_zip, archive_path)):
            source.rename(target)
            installed.append((source, target))
    except BaseException as error:
        rollback_errors = []
        # Move our new files back into staging; never recursively delete an output path.
        for source, target in reversed(installed):
            try:
                target.rename(source)
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        for target, saved in reversed(moved):
            try:
                saved.rename(target)
            except OSError as rollback_error:
                rollback_errors.append(str(rollback_error))
        if rollback_errors:
            raise RuntimeError(f'Factory replacement failed; check originals in {previous}; '
                               f'restore errors: {rollback_errors}') from error
        previous.rmdir()
        raise
    shutil.rmtree(previous)


def package(artifact, apk, output, *, replace=False):
    output = checked_target(output)
    if output == output.parent or any(path.resolve().is_relative_to(output)
                                     for path in (Path.cwd(), Path.home(), TEMPLATE)):
        raise ValueError(f'Refusing a root, home or source directory as factory output: {output}')
    artifact, apk = artifact.resolve(), apk.resolve()
    archive_path = output.with_name(output.name + '.zip')
    check_output(output, archive_path, replace)
    if not artifact.is_file() or not apk.is_file():
        raise FileNotFoundError('Both the full daemon tar.zst and APK must exist')
    if artifact == archive_path or apk == archive_path:
        raise ValueError('A source file cannot also be the output factory ZIP')
    # Inputs inside a previous kit are safe: both are fully consumed before it is moved.
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.factory-package-', dir=output.parent) as temporary:
        stage = Path(temporary) / output.name
        stage.mkdir()
        unpack(artifact, stage)
        # OTA keeps this optional unit out of legacy updaterd's generic restart list.
        voice_unit = stage / 'systemd/auxiliary/voiced.service'
        if voice_unit.is_file():
            voice_unit.replace(stage / 'systemd/voiced.service')
        version = tomllib.loads((stage / 'version.toml').read_text(encoding='utf-8'))['version']
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise ValueError(f'Expected a stable release version, got {version}')
        for name in ('bin/robotd', 'bin/mediad', 'bin/configd', 'systemd/configd.service',
                     'bin/updaterd', 'bin/robotctl', 'scripts/robot-sync-config', 'scripts/duck_app_server.py',
                     'bin/voiced', 'systemd/voiced.service'):
            source = stage / name
            if not source.is_file() or not source.stat().st_size:
                raise ValueError(f'Missing factory board file: {name}')
        if any(p.name.lower() in ('voiced.json', 'xiaozhi_config.json') for p in stage.rglob('*')):
            raise ValueError('Remove per-device XiaoZhi configuration from the factory artifact')
        for name in ('Install-Board.py', 'Update-MicroDuck.ps1', 'Update-MicroDuck.cmd', 'Update-MicroDuck-Quick.cmd',
                     'MicroDuck.SshSession.exe', 'README.txt'):
            shutil.copyfile(TEMPLATE / name, stage / name)
        # The factory's replaceable speech ONNX files must also work after installation.
        shutil.copyfile(TEMPLATE / 'speech-prepare.py', stage / 'speech/prepare.py')
        (stage / 'APK').mkdir()
        shutil.copyfile(apk, stage / 'APK' / apk.name)
        temporary_zip = Path(temporary) / archive_path.name
        with zipfile.ZipFile(temporary_zip, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            for path in sorted(stage.rglob('*')):
                if path.is_file():
                    archive.write(path, path.relative_to(stage.parent).as_posix())
        publish(stage, temporary_zip, output, archive_path, replace)
    print(f'Factory directory: {output}\nFactory ZIP: {archive_path}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact', required=True, type=Path)
    parser.add_argument('--apk', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--replace', action='store_true',
                        help='Replace the old factory directory and ZIP after staging without keeping backups')
    args = parser.parse_args()
    package(args.artifact, args.apk, args.output, replace=args.replace)


if __name__ == '__main__':
    main()
