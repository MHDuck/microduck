"""python tools/servo-web/package.py：打包板端运行文件，保留板上校准、姿态和录音。"""
import hashlib
import argparse
import tarfile
from pathlib import Path

root = Path(__file__).resolve().parent
files = ["server.py", "feetech.py", "imu_bridge.py", "imu_bus.py", "imu_attitude.js",
         "board_sensors.py", "board_media.py", "board_panel.js", "imu_calibration.py", "index.html",
         "requirements.txt", "requirements-board.txt", "deploy-board.sh", "name-access.sh", "README.md",
         "DEPLOY.md", "NOTICE-board.md"]
def runtime_files(source=root):
    names = list(files)
    for directory in ("model", "defaults", "assets", "vendor", "licenses"):
        names.extend(path.relative_to(source).as_posix() for path in (source / directory).rglob("*") if path.is_file())
    # IMU offsets belong to one robot, even if copied into an asset/default folder.
    return sorted(name for name in names if Path(name).name != "offset.json")


def build_archive(archive, source=root):
    mirrors = source / "cn-mirrors.sh"
    if not mirrors.is_file():
        mirrors = source.parent.parent / "scripts/cn-mirrors.sh"
    if not mirrors.is_file():
        mirrors = root.parents[1] / "scripts/cn-mirrors.sh"
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.add(mirrors, arcname="cn-mirrors.sh", recursive=False)
        for name in runtime_files(source):
            bundle.add(source / name, arcname=name, recursive=False)
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ota-includes', action='store_true', help='Print xtask src=dest pairs; do not create an archive')
    args = parser.parse_args()
    if args.ota_includes:
        for name in runtime_files():
            print(f'tools/servo-web/{name}=tools/servo-web/{name}')
        print('scripts/cn-mirrors.sh=tools/servo-web/cn-mirrors.sh')
        return
    output = root / "dist"
    output.mkdir(exist_ok=True)
    archive = output / "servo-web-board.tar.gz"
    digest = build_archive(archive)
    (output / "servo-web-board.tar.gz.sha256").write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    print(f"{archive}\n{archive.stat().st_size:,} bytes\nSHA256 {digest}")


if __name__ == '__main__':
    main()
