"""Board-side file and configuration operations for the Windows console."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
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


CONFIG = Path("/etc/robot/robotd.toml")
CURRENT = Path("/opt/robot/daemon/current")
POLICIES = CURRENT / "policies"
UPDATER_CONFIG = Path("/etc/robot/updater.toml")
CONFIG_STATE = Path("/var/lib/robot/robotd-config")
DAEMON_BACKUPS = Path("/var/backups")
MASTER_DEVICE = Path("/dev/ttyS4")
KEYBOARD_SCRIPT = "keyboard-control.py"
DAEMON_SERVICES = ("robotd", "mediad", "padd", "vision-follow")
RUNNING_STATES = ("active", "activating", "reloading", "refreshing")
DEFAULT_MODELS = {
    "walk": ("alpha_walking.onnx",),
    "roller": ("roller.onnx",),
    "stand": ("alpha_stand.onnx",),
    "sitstand": ("alpha_sitstand.onnx",),
    "ground_pick": ("alpha_ground_pick.onnx", "roller_crouch.onnx"),
    "kick_left": ("ball_kick_left.onnx",),
    "kick_right": ("ball_kick_right.onnx",),
    "roulade": ("roulade.onnx",),
}


@contextmanager
def update_lock(*, required=False):
    # Match updaterd and the factory installer while writing the active release.
    path = Path("/run/lock/microduck-board-console.lock")
    updater = {}
    if required or UPDATER_CONFIG.exists():
        updater = tomllib.loads(UPDATER_CONFIG.read_text(encoding="utf-8"))
        state_dir = Path(updater["state_dir"])
        if not state_dir.is_absolute():
            raise ValueError("updater.state_dir 必须是绝对路径")
        state_dir.mkdir(parents=True, exist_ok=True)
        path = state_dir / "update.lock"
    with path.open("a") as lock:
        acquire(lock)
        yield updater


def acquire(lock):
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise ValueError("板端正在执行其他更新，请稍后重试") from exc


@contextmanager
def board_lock():
    CONFIG_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with update_lock(), (CONFIG_STATE / "lock").open("a") as config:
        acquire(config)
        yield


def regular_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"需要普通文件：{path}")
    return info


def restore_immutable(path):
    if path.exists():
        subprocess.run(["chattr", "+i", "--", str(path)], check=True)


def is_immutable(path):
    if path.is_symlink() or not path.exists():
        return False
    result = subprocess.run(["lsattr", "-d", "--", str(path)], check=True,
                            capture_output=True, text=True)
    return "i" in result.stdout.split()[0]


@contextmanager
def writable(paths, *, restore=()):
    with ExitStack() as stack:
        for path in dict.fromkeys(paths):
            immutable = is_immutable(path)
            if immutable or path in restore:
                stack.callback(restore_immutable, path)
            if immutable:
                subprocess.run(["chattr", "-i", "--", str(path)], check=True)
        yield


def atomic_write(path, data, info, *, mode=None):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temporary = Path(staged.name)
        try:
            if info is not None:
                os.fchown(staged.fileno(), info.st_uid, info.st_gid)
            if mode is None:
                mode = stat.S_IMODE(info.st_mode) if info else 0o644
            os.fchmod(staged.fileno(), mode)
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
            staged.close()
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def set_policy(config, slot, path):
    expected = tomllib.loads(config)
    policy = expected.setdefault("policy", {})
    if not isinstance(policy, dict):
        raise ValueError("robotd.toml 的 [policy] 格式错误")
    if policy.get(slot) == str(path):
        return config
    exists = slot in policy
    policy[slot] = str(path)
    literal = json.dumps(str(path), ensure_ascii=False)
    header = re.search(r'''(?m)^[ \t]*\[[ \t]*(?:policy|'policy'|"policy")[ \t]*\][ \t]*(?:#[^\r\n]*)?(?=\r?$)''', config)
    if header is None:
        candidate = config.rstrip("\r\n") + f"\n\n[policy]\n{slot} = {literal}\n"
    else:
        start = header.end()
        next_table = re.search(r"(?m)^[ \t]*\[.*\][ \t]*(?:#.*)?\r?$", config[start:])
        end = start + next_table.start() if next_table else len(config)
        section = config[start:end]
        if exists:
            prefix = rf'''(?m)^([ \t]*(?:{slot}|'{slot}'|"{slot}")[ \t]*=[ \t]*)'''
            string = r'''(?:"(?:\\[^\r\n]|[^"\\\r\n])*"|'[^'\r\n]*')'''
            section = re.sub(prefix + string + r"(?=[ \t]*(?:#.*)?\r?$)",
                             lambda match: match[1] + literal, section, count=1)
        else:
            newline = "\r\n" if section.startswith("\r\n") else "\n"
            section = newline + f"{slot} = {literal}" + (section or newline)
        candidate = config[:start] + section + config[end:]
    # Preserve comments and unrelated keys, even if the source uses unusual TOML syntax.
    if tomllib.loads(candidate) != expected:
        raise ValueError(f"无法在保留原配置的情况下修改 [policy].{slot}")
    return candidate


def policy_path(root, relative):
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts) or any(ord(c) < 32 for c in relative):
        raise ValueError("策略目录中的相对路径无效")
    path = root.joinpath(*parts)
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("请从实际目录操作策略文件")
    return path


def configured_paths(config, root):
    policy = config.get("policy", {})
    for slot, defaults in DEFAULT_MODELS.items():
        if slot not in policy:
            yield from (root / name for name in defaults)
    values = [policy.get(slot) for slot in (*DEFAULT_MODELS, "stand_calibration")]
    values.extend(config.get(section, {}).get(key)
                  for section, key in (("audio", "pet_model"), ("detect", "model")))
    for value in values:
        if isinstance(value, str) and value.lower() != "none":
            path = Path(value)
            yield Path("/") / path
            if not path.is_absolute():
                yield root / path


def delete_paths(path):
    if path.is_dir() and not path.is_symlink():
        if path.is_mount():
            raise ValueError(f"无法删除挂载目录：{path}")
        for child in path.iterdir():
            yield from delete_paths(child)
    if not path.is_symlink() and (path.is_dir() or path.is_file()):
        yield path


def delete_model(root, relative, config):
    target = policy_path(root, relative)
    for reference in configured_paths(config, root):
        normalized = Path(os.path.normpath(reference))
        for path in (normalized, normalized.resolve()):
            if path.is_relative_to(target) or path.is_relative_to(POLICIES / relative):
                raise ValueError(f"仍被 robotd 使用，无法删除：{reference}")
    if not target.exists() and not target.is_symlink():
        raise FileNotFoundError(str(target))
    with writable([target.parent, *delete_paths(target)]):
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    print(f"已删除 {POLICIES / relative}")


def read_verified(path, digest, uploaded=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"需要普通文件：{path}")
        if uploaded and info.st_uid != int(os.environ["SUDO_UID"]):
            raise ValueError("上传文件必须属于当前 SSH 用户")
        data = file.read()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 校验失败，文件可能已改变：{path}")
    return data


def install(edits):
    if not edits:
        return
    backup_dir = Path(tempfile.mkdtemp(prefix="board-console-", dir=CONFIG_STATE))
    for path, _, info in edits:
        if info is not None:
            shutil.copy2(path, backup_dir / path.name)
    print(f"板端备份目录：{backup_dir}", flush=True)
    with writable([p for path, _, _ in edits for p in (path.parent, path)]):
        attempted = []
        try:
            for path, data, info in edits:
                attempted.append((path, info))
                atomic_write(path, data, info)
        except BaseException as exc:
            errors = []
            for path, info in reversed(attempted):
                try:
                    if info is None:
                        path.unlink(missing_ok=True)
                    else:
                        atomic_write(path, (backup_dir / path.name).read_bytes(), info)
                except OSError as error:
                    errors.append(str(error))
            if errors:
                raise OSError(f"{exc}，回滚失败：{'；'.join(errors)}，备份：{backup_dir}") from exc
            raise


def apply(args, root, original, config, config_info):
    if "/" in args.name or Path(args.name).suffix.lower() != ".onnx":
        raise ValueError("请选择 policies 目录中的 .onnx 文件")
    target = policy_path(root, args.name)
    target_info = regular_stat(target)
    source = Path(args.staged) if args.command == "activate" else target
    data = read_verified(source, args.sha256, uploaded=args.command == "activate")
    updated = set_policy(original, args.slot, POLICIES / args.name)
    policy = config.get("policy", {})
    calibration = policy.get("stand_calibration", "none")
    if not isinstance(calibration, str):
        raise ValueError("[policy].stand_calibration 必须是文件路径")
    stand = Path(policy.get("stand", str(POLICIES / DEFAULT_MODELS["stand"][0])))
    if calibration.lower() != "none" and (args.slot == "stand" or stand.resolve() == target):
        expected = json.loads(Path(calibration).read_text(encoding="utf-8"))["model_sha256"]
        if expected != args.sha256:
            raise ValueError(f"所选模型与站姿标定文件不匹配：{calibration}")
    if POLICIES.resolve(strict=True) != root:
        raise ValueError("板端版本已变化，请刷新后重新操作")
    edits = []
    if args.command == "activate" and (target_info is None or target.read_bytes() != data):
        edits.append((target, data, target_info))
    if original != updated:
        edits.append((CONFIG, updated.encode("utf-8"), config_info))
    install(edits)
    print(f"{CONFIG} 已选择 [policy].{args.slot} = {POLICIES / args.name}")


def systemctl(*args):
    result = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=40)
    if result.returncode:
        raise OSError(result.stderr.strip() or result.stdout.strip() or f"systemctl {' '.join(args)} 失败")
    return result.stdout.strip()


def wait_safe_to_restart(socket_path):
    deadline = time.monotonic() + 5
    reason = "robotd 未确认可以安全停止"
    while time.monotonic() < deadline:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(1)
                client.connect(socket_path)
                client.sendall(b'{"jsonrpc":"2.0","id":1,"method":"robot.safeToRestart","params":{}}\n')
                with client.makefile("rb") as stream:
                    reply = json.loads(stream.readline(65536))["result"]
            if not isinstance(reply, dict):
                raise ValueError("robot.safeToRestart 返回格式无效")
            if reply.get("safe") is True:
                return
            reason = reply.get("reason") or reason
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(0.25)
    raise ValueError(f"无法安全停止 robotd：{reason}")


def wait_active(unit, target=None):
    deadline = time.monotonic() + 12
    stable_pid, stable_since = None, 0
    while time.monotonic() < deadline:
        state = systemctl("show", unit + ".service", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID")
        values = dict(line.split("=", 1) for line in state.splitlines())
        pid = values.get("MainPID", "0")
        running = (values.get("ActiveState") == "active" and values.get("SubState") == "running"
                   and pid.isdigit() and pid != "0")
        if running and target is not None:
            try:
                running = target.samefile(Path("/proc") / pid / "exe")
            except FileNotFoundError:
                running = False
        now = time.monotonic()
        if not running or pid != stable_pid:
            stable_pid, stable_since = (pid if running else None), now
        elif now - stable_since >= (3 if target is not None else 1):
            return
        time.sleep(0.25)
    raise OSError(f"{unit}.service 未持续运行或进程未加载指定文件")


def start_daemon_service(unit, target):
    systemctl("start", "--job-mode=ignore-requirements", unit + ".service")
    wait_active(unit, target)


def validate_daemon(data, name):
    # Linux AArch64 Rust output may be an ordinary executable or a position-independent one.
    if (len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01"
            or int.from_bytes(data[16:18], "little") not in (2, 3)
            or int.from_bytes(data[18:20], "little") != 183):
        raise ValueError(f"{name} 须是 Linux AArch64 ELF 可执行文件")


def daemon_target(name):
    command = systemctl("show", name + ".service", "-p", "ExecStart", "--value")
    starts = re.findall(r"\bpath=(.*?) ;", command)
    if starts != [str(CURRENT / "bin" / name)]:
        raise ValueError(f"{name}.service 使用了自定义的启动路径")
    release = CURRENT.resolve(strict=True)
    binary_dir = release / "bin"
    if release.parent != (CURRENT.parent / "releases").resolve() or binary_dir.is_symlink() or not binary_dir.is_dir():
        raise ValueError(f"无法确定标准 MicroDuck 发行目录：{release}")
    return binary_dir / name


def services_to_restart(requested, robot_socket):
    running = {unit for unit in DAEMON_SERVICES
               if systemctl("show", unit + ".service", "-p", "ActiveState", "--value") in RUNNING_STATES}
    candidates = set(requested)
    if "robotd" in candidates and "robotd" in running:
        candidates.update(DAEMON_SERVICES)
    elif "mediad" in candidates and "mediad" in running:
        candidates.add("vision-follow")
    services = [unit for unit in DAEMON_SERVICES if unit in candidates and unit in running]
    if "robotd" in services and systemctl("show", "servo-web.service", "-p", "ActiveState", "--value") in RUNNING_STATES:
        raise ValueError("servo-web 正在运行，请停止后再更新 robotd")
    if "robotd" in running and ("robotd" in services or "mediad" in services):
        wait_safe_to_restart(robot_socket)
    return services


def require_master_board():
    if not MASTER_DEVICE.is_char_device():
        raise ValueError("未检测到 Master 舵机串口 /dev/ttyS4，请检查主板初始化")
    config = tomllib.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.is_file() else {}
    if config.get("imu", {}).get("driver") in ("hd1910", "dxl"):
        raise ValueError("板端配置使用 V2 的 BOT IMU，请使用 V2 控制台")


def install_daemons(staged, fields, updater, *, diagnostic=False):
    requested = dict(zip(fields[::2], fields[1::2]))
    if diagnostic:
        if requested.keys() != {"robotd", KEYBOARD_SCRIPT} or len(fields) != 4:
            raise ValueError("诊断更新需要 robotd 和 keyboard-control.py")
    elif len(fields) not in (2, 4) or len(requested) * 2 != len(fields) or requested.keys() - {"robotd", "mediad"}:
        raise ValueError("请选择 robotd、mediad，或同时更新两者")
    require_master_board()
    if Path(updater["component"]["daemon"]["install_dir"]).resolve() != CURRENT.parent.resolve():
        raise ValueError("板端更新器使用了自定义的 daemon 安装路径")

    daemons = {name: daemon_target(name) for name in requested if name != KEYBOARD_SCRIPT}
    targets = dict(daemons)
    if diagnostic:
        directory = daemons["robotd"].parent.parent / "scripts"
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError(f"键盘控制脚本目录无效：{directory}")
        targets[KEYBOARD_SCRIPT] = directory / KEYBOARD_SCRIPT

    edits = []
    for name, digest in requested.items():
        target = targets[name]
        info = regular_stat(target)
        if info is None:
            raise FileNotFoundError(str(target))
        data = read_verified(staged / name, digest, uploaded=True)
        if name == KEYBOARD_SCRIPT:
            if b"--testlog" not in data:
                raise ValueError("keyboard-control.py 不支持 --testlog")
            compile(data, str(target), "exec")
        else:
            validate_daemon(data, name)
            if diagnostic and b"roller_feedback" not in data:
                raise ValueError("robotd 缺少 Master 轮滑诊断，请先使用 --testlog 编译")
        edits.append((target, data, info))

    robot_socket = updater.get("robot_socket", "/run/robotd.sock")
    services = [] if diagnostic else services_to_restart(requested, robot_socket)
    paths = [path for target in targets.values() for path in (target.parent, target)]
    protected = {path for path in paths if is_immutable(path)}
    backup = Path(tempfile.mkdtemp(prefix="microduck-daemons-", dir=DAEMON_BACKUPS))
    for target, _, _ in edits:
        shutil.copy2(target, backup / target.name)
    (backup / "restore-info.json").write_text(json.dumps({
        "targets": {name: str(target) for name, target in targets.items()}, "services": services,
        "previously_immutable": sorted(map(str, protected)),
    }, indent=2) + "\n", encoding="utf-8")
    print(f"板端备份目录：{backup}", flush=True)

    stopped, touched = [], []
    starting = False
    try:
        clients = [unit for unit in services if unit != "robotd"]
        if clients:
            stopped.extend(clients)
            systemctl("stop", *(unit + ".service" for unit in reversed(clients)))
        if "robotd" in services:
            if clients:
                wait_safe_to_restart(robot_socket)
            stopped.insert(0, "robotd")
            systemctl("stop", "robotd.service")
        if any(daemon_target(name) != target for name, target in daemons.items()):
            raise ValueError("板端服务路径已变化，请重新选择文件")
        with writable(paths, restore=protected):
            for target, data, info in edits:
                touched.append((target, info))
                atomic_write(target, data, info, mode=0o755 if target.name != KEYBOARD_SCRIPT else None)
        for name, digest in requested.items():
            read_verified(targets[name], digest)
        starting = True
        for unit in services:
            start_daemon_service(unit, targets.get(unit))
    except BaseException as error:
        errors = []
        if starting and stopped:
            try:
                systemctl("stop", *(unit + ".service" for unit in reversed(stopped)))
            except Exception as exc:
                errors.append(str(exc))
        if touched:
            try:
                with writable(paths, restore=protected):
                    for target, info in reversed(touched):
                        try:
                            atomic_write(target, (backup / target.name).read_bytes(), info)
                        except Exception as exc:
                            errors.append(f"{target}: {exc}")
            except Exception as exc:
                errors.append(str(exc))
        for path in protected:
            try:
                if not is_immutable(path):
                    restore_immutable(path)
            except Exception as exc:
                errors.append(f"{path}: {exc}")
        for unit in stopped:
            try:
                start_daemon_service(unit, targets.get(unit))
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise OSError(f"{error}；回滚不完整：{'；'.join(errors)}；备份：{backup}") from error
        raise OSError(f"{error}；已恢复原文件及服务状态。备份：{backup}") from error

    if diagnostic:
        print("诊断版 robotd 和键盘脚本已安装，SHA-256 校验通过。请启动键盘诊断并按 Enter 重启 robotd。",
              flush=True)
        return
    for name, target in targets.items():
        state = "服务已恢复运行" if name in services else "原服务未运行，仍保持停止"
        print(f"已更新 {target}，SHA-256 校验通过。{state}。", flush=True)


def interrupted(number, _frame):
    raise SystemExit(128 + number)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("staged")
    select = commands.add_parser("select")
    for command in (activate, select):
        command.add_argument("name")
        command.add_argument("slot", choices=DEFAULT_MODELS)
        command.add_argument("sha256")
    commands.add_parser("delete").add_argument("paths", nargs="+")
    daemons = commands.add_parser("daemons")
    daemons.add_argument("staged", type=Path)
    daemons.add_argument("payload", nargs="+")
    diagnostic = commands.add_parser("diagnostic")
    diagnostic.add_argument("staged", type=Path)
    diagnostic.add_argument("robotd_sha256")
    diagnostic.add_argument("keyboard_sha256")
    args = parser.parse_args()
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, interrupted)
    if args.command in ("daemons", "diagnostic"):
        with update_lock(required=True) as updater:
            if args.command == "diagnostic":
                payload = ["robotd", args.robotd_sha256, KEYBOARD_SCRIPT, args.keyboard_sha256]
                install_daemons(args.staged, payload, updater, diagnostic=True)
            else:
                install_daemons(args.staged, args.payload, updater)
        return
    with board_lock():
        if POLICIES.is_symlink():
            raise ValueError(f"策略目录不能是符号链接：{POLICIES}")
        root = POLICIES.resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        config_info = regular_stat(CONFIG)
        original = CONFIG.read_bytes().decode("utf-8") if config_info else ""
        config = tomllib.loads(original)
        if args.command == "delete":
            failed = 0
            for relative in args.paths:
                try:
                    delete_model(root, relative, config)
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    print(f"未能删除 {relative!r} · {error}", file=sys.stderr, flush=True)
                    failed += 1
            print(f"已删除 {len(args.paths) - failed}/{len(args.paths)} 项。", flush=True)
            if failed:
                raise SystemExit(1)
        else:
            apply(args, root, original, config, config_info)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, SyntaxError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"操作失败：{error}", file=sys.stderr)
        raise SystemExit(1)
