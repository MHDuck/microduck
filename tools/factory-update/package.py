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


def package(artifact, apk, output):
    artifact, apk, output = artifact.resolve(), apk.resolve(), output.resolve()
    archive_path = output.with_name(output.name + '.zip')
    if output.exists() or archive_path.exists():
        raise FileExistsError(f'Refusing to overwrite an existing factory kit: {output}')
    if not artifact.is_file() or not apk.is_file():
        raise FileNotFoundError('Both the full daemon tar.zst and APK must exist')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.factory-package-', dir=output.parent) as temporary:
        stage = Path(temporary) / output.name
        stage.mkdir()
        unpack(artifact, stage)
        version = tomllib.loads((stage / 'version.toml').read_text(encoding='utf-8'))['version']
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise ValueError(f'Expected a stable release version, got {version}')
        for name in ('Install-Board.py', 'Update-MicroDuck.ps1', 'Update-MicroDuck.cmd',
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
        stage.rename(output)
        temporary_zip.rename(archive_path)
    print(f'Factory directory: {output}\nFactory ZIP: {archive_path}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact', required=True, type=Path)
    parser.add_argument('--apk', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    package(args.artifact, args.apk, args.output)


if __name__ == '__main__':
    main()
