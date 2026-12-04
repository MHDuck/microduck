"""Apply a locally packaged servo-web update on the board."""

import fcntl
import hashlib
import io
import os
import pwd
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from pathlib import Path, PurePosixPath


CURRENT = Path("/opt/robot/daemon/current")
UPDATER = Path("/etc/robot/updater.toml")
ROBOT_CONFIG = Path("/etc/robot/robotd.toml")
BACKUPS = Path("/var/backups")
MASTER_DEVICE = Path("/dev/ttyS4")
UNIT = "servo-web.service"
LAUNCHER = b"# microduck-ota-servo-web-launcher"
RUNTIME_DIRS = {"model", "defaults", "assets", "vendor", "licenses"}


def systemctl(*args):
    result = subprocess.run(["systemctl", *args, UNIT], check=True, text=True,
                            capture_output=True, timeout=110)
    return result.stdout.strip()


def property_value(name):
    return systemctl("show", "-p", name, "--value")


def read_bundle(archive, expected):
    contents = archive.read_bytes()
    if hashlib.sha256(contents).hexdigest() != expected:
        raise ValueError("servo-web 上传包的 SHA-256 校验失败。")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(contents), mode="r:gz") as bundle:
        for member in bundle:
            name = PurePosixPath(member.name)
            if (not member.isfile() or name.is_absolute() or not name.parts
                    or ".." in name.parts or name.name == "offset.json" or name in files
                    or (len(name.parts) > 1 and name.parts[0] not in RUNTIME_DIRS)
                    or (len(name.parts) == 1 and (name.name.startswith(".")
                                                 or name.name == "directions.json"))):
                raise ValueError(f"servo-web 包包含不支持的路径：{member.name!r}")
            with bundle.extractfile(member) as stream:
                files[name] = stream.read()
    if not files.get(PurePosixPath("server.py")):
        raise ValueError("servo-web 包缺少 server.py。")
    return files


def immutable(path):
    attributes = subprocess.check_output(["lsattr", "-d", "--", path], text=True)
    return "i" in attributes.split(maxsplit=1)[0]


def set_immutable(path, protect):
    if immutable(path) != protect:
        subprocess.run(["chattr", "+i" if protect else "-i", "--", path], check=True)


def write_atomic(path, data, owner, mode):
    fd, temporary = tempfile.mkstemp(prefix=".servo-web-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), *owner)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def verify_python(python, directory, source, user):
    command = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import server, board_media, board_sensors, smbus2; "
        "from vl53l5cx.vl53l5cx import VL53L5CX"
    )
    subprocess.run(["runuser", "-u", user, "--", python, "-I", "-B", "-c", command, source],
                   env={**os.environ, "SERVO_WEB_DATA_DIR": str(directory)},
                   cwd=directory, check=True, timeout=30)


def update(archive, digest):
    if not MASTER_DEVICE.is_char_device():
        raise RuntimeError("未检测到 Master 舵机串口 /dev/ttyS4，请检查主板初始化")
    config = tomllib.loads(ROBOT_CONFIG.read_text(encoding="utf-8")) if ROBOT_CONFIG.is_file() else {}
    if config.get("imu", {}).get("driver") in ("hd1910", "dxl"):
        raise RuntimeError("板端配置使用 V2 的 BOT IMU，请使用 V2 控制台")
    files = read_bundle(archive, digest)
    if property_value("LoadState") != "loaded":
        raise RuntimeError("板端缺少已安装的 servo-web 服务，请先完成板端初始化。")
    directory = Path(property_value("WorkingDirectory"))
    entry = directory / "server.py"
    if (not directory.is_absolute() or entry.is_symlink() or not entry.is_file()
            or str(entry) not in property_value("ExecStart")):
        raise RuntimeError("无法识别 servo-web.service 的安装目录或入口。")
    user = property_value("User")
    account = pwd.getpwnam(user) if user else None
    if account is None or account.pw_uid == 0:
        raise RuntimeError("servo-web.service 须配置普通用户。")
    directory = directory.resolve(strict=True)
    python = directory / ".venv/bin/python"
    if not os.access(python, os.X_OK):
        raise RuntimeError(f"缺少 servo-web Python 环境：{python}")
    ota = LAUNCHER in entry.read_bytes()[:160]
    source = CURRENT.resolve(strict=True) / "tools/servo-web" if ota else directory
    state = property_value("ActiveState")
    if state not in ("active", "inactive", "failed"):
        raise RuntimeError(f"servo-web 正在切换状态（{state}），请稍后重试。")
    print(f"servo-web 程序目录：{source}")

    targets = {source / name: data for name, data in files.items()}
    directories = set()
    for target in targets:
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError(f"目标须为普通文件：{target}")
        parent = target.parent
        while parent.is_relative_to(source) or not parent.exists():
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise RuntimeError(f"目标父目录无效：{parent}")
            directories.add(parent)
            parent = parent.parent
        if parent.is_symlink() or not parent.is_dir():
            raise RuntimeError(f"目标父目录无效：{parent}")
    directories = sorted(directories, key=lambda path: (len(path.parts), path))
    protection = [path for path in (*directories, *targets) if path.exists() and immutable(path)]
    existing = {path: path.stat() for path in targets if path.exists()}
    default_owner = (0, 0) if ota else (account.pw_uid, account.pw_gid)
    backup = Path(tempfile.mkdtemp(prefix="microduck-servo-web-", dir=BACKUPS))
    for path in existing:
        saved = backup / path.relative_to("/")
        saved.parent.mkdir(parents=True, exist_ok=True)
        metadata = existing[path]
        write_atomic(saved, path.read_bytes(), (metadata.st_uid, metadata.st_gid),
                     stat.S_IMODE(metadata.st_mode))
    print(f"板端备份：{backup}")

    changed = []
    created = []
    stopping = False
    starting = False
    try:
        if state == "active":
            stopping = True
            systemctl("stop")
        for path in protection:
            set_immutable(path, False)
        for path in directories:
            if not path.exists():
                path.mkdir(mode=0o755)
                created.append(path)
                if not ota:
                    os.chown(path, account.pw_uid, account.pw_gid)
        for path, data in targets.items():
            metadata = existing.get(path)
            owner = (metadata.st_uid, metadata.st_gid) if metadata is not None else default_owner
            mode = stat.S_IMODE(metadata.st_mode) if metadata is not None else 0o644
            changed.append(path)
            write_atomic(path, data, owner, mode)
            if path.read_bytes() != data:
                raise RuntimeError(f"安装内容校验失败：{path}")
        verify_python(python, directory, source, user)
        for path in reversed(protection):
            set_immutable(path, True)
        if stopping:
            starting = True
            systemctl("start")
            time.sleep(2)
            systemctl("is-active", "--quiet")
    except Exception:
        rollback_errors = []

        def restore(action, *args):
            try:
                action(*args)
            except Exception as error:
                rollback_errors.append(str(error))

        def restore_file(path):
            metadata = existing.get(path)
            if metadata is None:
                path.unlink(missing_ok=True)
                return
            saved = backup / path.relative_to("/")
            write_atomic(path, saved.read_bytes(), (metadata.st_uid, metadata.st_gid),
                         stat.S_IMODE(metadata.st_mode))

        if starting:
            restore(systemctl, "stop")
        if changed or created:
            for path in protection:
                restore(set_immutable, path, False)
        for path in reversed(changed):
            restore(restore_file, path)
        for path in reversed(created):
            restore(path.rmdir)
        for path in reversed(protection):
            restore(set_immutable, path, True)
        if stopping:
            restore(systemctl, "start")
            restore(systemctl, "is-active", "--quiet")
        if rollback_errors:
            print("servo-web 回滚未完成：" + "；".join(rollback_errors), file=sys.stderr)
        else:
            print("已还原上一次的 servo-web 文件和服务状态。")
        raise
    state_text = "服务已重新启动" if stopping else "服务保持停止"
    print(f"servo-web 已更新 {len(targets)} 个文件，{state_text}。")


def interrupted(signum, _frame):
    raise InterruptedError(f"更新被信号 {signum} 中断。")


def main():
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    if UPDATER.is_file():
        state_dir = Path(tomllib.loads(UPDATER.read_text(encoding="utf-8"))["state_dir"])
        lock_path = state_dir / "update.lock"
    else:
        lock_path = Path("/run/lock/microduck-board-console.lock")
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("板端已有更新正在运行。") from error
        update(Path(sys.argv[1]), sys.argv[2])


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, tarfile.TarError,
            subprocess.SubprocessError) as error:
        diagnostic = getattr(error, "stderr", None)
        print(f"servo-web 更新失败：{diagnostic.strip() if diagnostic else error}", file=sys.stderr)
        sys.exit(1)
