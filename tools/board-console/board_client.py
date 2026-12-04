import base64
import codecs
from contextlib import contextmanager, suppress
import hashlib
from io import BytesIO
import json
import posixpath
import re
import runpy
import shlex
import stat
import sys
import tempfile
import time
import uuid
from pathlib import Path
from queue import Empty

import paramiko


HERE = Path(__file__).resolve().parent
SERVO_SOURCE = (HERE if getattr(sys, "frozen", False) else HERE.parent) / "servo-web"
KEYBOARD_SOURCE = (HERE if getattr(sys, "frozen", False) else HERE.parents[1]) / "scripts/keyboard-control.py"
POLICIES = "/opt/robot/daemon/current/policies"
KEYBOARD = "/opt/robot/daemon/current/scripts/keyboard-control.py"
DAEMONS = ("robotd", "mediad")
PASSWORD = " " * 3
ALSA_DEVICE = "hw:CARD=microducki2s3,DEV=0"
KEYBOARD_READY = "指令 VX="
KEYBOARD_MENU_END = "主界面实时显示三轴指令速度和状态"
SUDO_PROMPT = "[microduck-sudo]"
AUDIO_LIMIT = 10
AUDIO_RECORD = (
    f'arecord -D {ALSA_DEVICE} -c 2 -r 48000 -f S32_LE -d 5 -V stereo "$HOME/mic.wav"'
    f' && aplay -D {ALSA_DEVICE} "$HOME/mic.wav"'
)
DIAGNOSTICS = (
    ("板载 IMU", ("i2cdetect -y 3 0x6a 0x6b", "i2ctransfer -y 3 w1@0x6a 0x0f r1")),
    ("BNO085 IMU", ("i2cdetect -y 3 0x4a 0x4b",)),
    ("ToF", ("i2cdetect -y 4 0x29 0x29",)),
)
DEFAULT_MODEL_SLOTS = {
    "walk": "alpha_walking.onnx",
    "roller": "roller.onnx",
    "stand": "alpha_stand.onnx",
    "sitstand": "alpha_sitstand.onnx",
    "ground_pick": "alpha_ground_pick.onnx",
    "kick_left": "ball_kick_left.onnx",
    "kick_right": "ball_kick_right.onnx",
    "roulade": "roulade.onnx",
}
MODEL_SNAPSHOT = """
import json
from pathlib import Path
import socket
import sys
import tomllib

def call(peer, stream, ident, method, params):
    peer.sendall((json.dumps(dict(jsonrpc="2.0", id=ident, method=method, params=params)) + "\\n").encode())
    for _ in range(16):
        line = stream.readline(65536)
        if not line.endswith(b"\\n"):
            raise OSError("robotd 未返回完整的模型状态响应")
        response = json.loads(line)
        if response.get("id") == ident:
            if "error" in response:
                raise ValueError(response["error"]["message"])
            return response["result"]
    raise OSError("等待 robotd 模型状态响应超时")

try:
    policy = tomllib.loads(Path("/etc/robot/robotd.toml").read_text(encoding="utf-8")).get("policy", {})
except FileNotFoundError:
    policy = {}
snapshot = {"policy": {key: policy[key] for key in sys.argv[1:] if key in policy}}
try:
    with socket.socket(socket.AF_UNIX) as peer:
        peer.settimeout(2)
        peer.connect("/run/robotd.sock")
        with peer.makefile("rb") as stream:
            snapshot["before"] = call(peer, stream, 1, "robot.mode", {})
            snapshot["models"] = call(peer, stream, 2, "robot.subscribe", {"hz": 1})
            snapshot["after"] = call(peer, stream, 3, "robot.mode", {})
except (OSError, ValueError, TypeError, KeyError) as error:
    snapshot["live_error"] = str(error)
print(json.dumps(snapshot))
"""


def summarize_model_slots(snapshot):
    policy = snapshot["policy"]
    configured_mode = policy.get("mode", "walk")
    before, after = snapshot.get("before", {}), snapshot.get("after", {})
    mode = after.get("mode")
    switching = bool(before.get("switching") or after.get("switching") or
                     (mode is not None and before.get("mode") != mode))
    models = snapshot.get("models", {})
    live_error = snapshot.get("live_error")
    settled = mode in ("walk", "roller") and not switching and not live_error and models.get("accepted") is True
    unavailable = models.get("unavailable") if settled else None

    defaults = DEFAULT_MODEL_SLOTS if configured_mode != "roller" else {
        **DEFAULT_MODEL_SLOTS, "stand": None, "ground_pick": "roller_crouch.onnx",
    }
    slots = {}
    for slot, fallback in defaults.items():
        value = policy.get(slot, fallback)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"[policy].{slot} 必须是模型路径或 none")
        source = "config" if slot in policy else "default"
        if value is not None and value.casefold() == "none":
            value = None
            source = "disabled"
        loaded = None
        if not settled:
            state = "unknown"
        elif slot in ("walk", "roller") and slot != mode:
            state = "inactive"
        else:
            loaded = None if unavailable else models.get("walk" if slot == "roller" else slot)
            state = "loaded" if loaded else "not_loaded"
        slots[slot] = {"configured": posixpath.basename(value) if value else None,
                       "loaded": loaded, "state": state, "source": source}
    return {"mode": mode, "configured_mode": configured_mode, "switching": switching,
            "live_error": live_error or unavailable, "slots": slots}


def board_address(value):
    value = value.strip()
    if "@" in value:
        user, value = value.split("@", 1)
        if user != "radxa":
            raise ValueError("SSH 用户为 radxa，请输入主板 IP 或 radxa.local。")
    if len(value) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", value):
        raise ValueError("请输入主板 IP 或 radxa.local。")
    return value.lower()


class Board:
    def __init__(self, host, known_hosts, approve):
        self.host = host
        self.ssh = paramiko.SSHClient()
        openssh_hosts = Path.home() / ".ssh" / "known_hosts"
        if openssh_hosts.is_file():
            self.ssh.load_system_host_keys(str(openssh_hosts))
        if known_hosts.is_file():
            self.ssh.load_host_keys(str(known_hosts))
        self.home = None

        class HostKeyPolicy(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, key):
                fingerprint = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")
                if not approve(hostname, f"{key.get_name()} SHA256:{fingerprint}"):
                    raise RuntimeError("已取消信任此主板。")
                client.get_host_keys().add(hostname, key.get_name(), key)
                client.save_host_keys(str(known_hosts))

        self.ssh.set_missing_host_key_policy(HostKeyPolicy())

    def connect(self):
        try:
            self.ssh.connect(self.host, username="radxa", password=PASSWORD, look_for_keys=False,
                             allow_agent=False, timeout=8, banner_timeout=8, auth_timeout=8)
            self.ssh.get_transport().set_keepalive(15)
            with self.sftp() as sftp:
                self.home = sftp.normalize(".")
        except Exception:
            self.close()
            raise

    @property
    def connected(self):
        transport = self.ssh.get_transport()
        return bool(transport and transport.is_active() and transport.is_authenticated())

    def close(self):
        self.ssh.close()

    def sftp(self):
        client = self.ssh.open_sftp()
        client.get_channel().settimeout(30)
        return client

    def model_slots(self):
        args = ["python3", "-I", "-B", "-c", MODEL_SNAPSHOT, "mode", *DEFAULT_MODEL_SLOTS]
        return summarize_model_slots(json.loads(self.run(shlex.join(args), timeout=9)))

    def download_testlog(self, directory):
        remote_directory = posixpath.join(self.home, "log")
        with self.sftp() as sftp:
            try:
                entries = sftp.listdir_attr(remote_directory)
            except FileNotFoundError as error:
                raise FileNotFoundError("板端还没有 ~/log 目录，请先完成一次键盘采集。") from error
            latest = max((entry for entry in entries if stat.S_ISREG(entry.st_mode or 0)
                          and re.fullmatch(r"walk-testlog-[0-9]{8}-[0-9]{6}-[0-9]{6}\.jsonl", entry.filename)),
                         key=lambda entry: entry.filename, default=None)
            if latest is None:
                raise FileNotFoundError("板端 ~/log 没有诊断 JSONL，请先完成一次键盘采集。")
            destination = directory / latest.filename
            remote = posixpath.join(remote_directory, latest.filename)
            with tempfile.TemporaryDirectory(prefix=".walk-testlog-", dir=directory) as staging:
                pending = Path(staging) / latest.filename
                sftp.get(remote, str(pending), max_concurrent_prefetch_requests=16)
                if pending.stat().st_size != latest.st_size:
                    raise OSError("日志长度在下载期间发生变化，请退出采集后重试。")
                pending.replace(destination)
        return destination

    def test_audio(self, log, stop):
        source = (HERE / "remote_audio.py").read_text(encoding="utf-8")
        self.run(shlex.join(["python3", "-u", "-c", source, ALSA_DEVICE, str(AUDIO_LIMIT)]),
                 log=log, timeout=AUDIO_LIMIT + 6, stop=stop)

    def start_keyboard(self, log, keys, stop, ready, *, testlog=False):
        state = self.run("systemctl is-active servo-web.service || true", timeout=8).strip()
        if state in ("active", "activating", "reloading", "deactivating"):
            log("正在停止 servo-web，切换到键盘控制。\n")
            self.run("systemctl stop servo-web.service", sudo=True, log=log)
        if not stop.is_set():
            args = ["python3", "-u", KEYBOARD]
            if testlog:
                args.append("--testlog")
            self.run(shlex.join(args), sudo=True, log=log, timeout=25,
                     keys=keys, stop=stop, ready=ready)

    def run(self, command, *, sudo=False, log=None, timeout=60, keys=None, stop=None, ready=None):
        keyboard = keys is not None
        if sudo:
            prompt = SUDO_PROMPT if keyboard else ""
            prefix = f"sudo -S -p {shlex.quote(prompt)} -- "
            command = ("stty -echo && exec " if keyboard else "exec ") + prefix + command
        with self.ssh.get_transport().open_session(timeout=10) as channel:
            channel.set_combine_stderr(True)
            channel.settimeout(5)
            if keyboard:
                channel.get_pty("vt100", width=120, height=35)
            channel.exec_command(command)
            if not keyboard:
                if sudo:
                    channel.sendall((PASSWORD + "\n").encode("ascii"))
                if stop is None:
                    channel.shutdown_write()
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            output = []
            deadline = time.monotonic() + timeout if timeout is not None else None
            authorized = not sudo
            prompt_tail = ""
            input_ready = False
            ready_at = None
            stopping = False
            while True:
                if channel.recv_ready():
                    text = decoder.decode(channel.recv(32768))
                    if keyboard and not input_ready:
                        prompt_tail += text
                        if SUDO_PROMPT in prompt_tail:
                            if authorized:
                                raise RuntimeError("sudo 未接受自动密码。")
                            channel.sendall((PASSWORD + "\n").encode("ascii"))
                            authorized = True
                            prompt_tail = prompt_tail.replace(SUDO_PROMPT, "")
                        if "VX=" in prompt_tail:
                            ready_at = time.monotonic()
                        elif ready_at is None and KEYBOARD_MENU_END in prompt_tail:
                            # The installed script prints the menu just before setting cbreak.
                            ready_at = time.monotonic() + 0.3
                        text, prompt_tail = prompt_tail[:-48], prompt_tail[-48:]
                    if log:
                        log(text)
                    else:
                        output.append(text)
                if channel.exit_status_ready() and not channel.recv_ready():
                    status = channel.recv_exit_status()
                    tail = prompt_tail + decoder.decode(b"", final=True)
                    if log:
                        log(tail.replace(SUDO_PROMPT, ""))
                    else:
                        output.append(tail)
                    if status != 0 and not (keyboard and stopping and status in (130, -1) and self.connected):
                        detail = "".join(output).replace(SUDO_PROMPT, "").strip()
                        raise RuntimeError(detail or f"远程命令退出码 {status}，请查看输出。")
                    return "".join(output).replace(SUDO_PROMPT, "")
                if stop is not None and stop.is_set() and not stopping:
                    stopping = True
                    if keyboard:
                        deadline = time.monotonic() + 65
                        channel.sendall(b"\x1b" if input_ready else b"\x03")
                    else:
                        deadline = time.monotonic() + 5
                        channel.shutdown_write()
                if not stopping and not input_ready and ready_at is not None and time.monotonic() >= ready_at:
                    input_ready = True
                    deadline = None
                    if log:
                        log(prompt_tail)
                    else:
                        output.append(prompt_tail)
                    prompt_tail = ""
                    ready()
                if input_ready and not stopping:
                    try:
                        channel.sendall(keys.get_nowait())
                    except Empty:
                        pass
                if deadline is not None and time.monotonic() > deadline:
                    if stopping and not keyboard:
                        raise TimeoutError("板端未确认播放已停止。")
                    raise TimeoutError("等待板端响应超时，请检查板端运行状态。")
                if not channel.recv_ready():
                    time.sleep(0.025)

    def helper(self, name, *args, log, timeout=120):
        source = (HERE / name).read_text(encoding="utf-8")
        self.run(shlex.join(["python3", "-I", "-u", "-c", source, *args]),
                 sudo=True, log=log, timeout=timeout)

    def replace_daemons(self, files, log, *, keyboard=None):
        if not files or not files.keys() <= set(DAEMONS):
            raise ValueError("请选择 robotd 或 mediad 程序。")
        if keyboard is not None and files.keys() != {"robotd"}:
            raise ValueError("诊断版需要同时安装 robotd 和 keyboard-control.py。")
        binaries = {}
        for name, path in files.items():
            data = path.read_bytes()
            if (len(data) < 64 or not data.startswith(b"\x7fELF\x02\x01\x01")
                    or data[7] not in (0, 3) or data[18:20] != b"\xb7\x00"
                    or int.from_bytes(data[16:18], "little") not in (2, 3)):
                raise ValueError(f"{path.name} 必须为 Linux ARM64 ELF 可执行文件。")
            binaries[name] = data
        testlog = b"roller_feedback" in binaries.get("robotd", b"")
        if keyboard is None:
            if testlog:
                raise ValueError("请使用「安装 --testlog 诊断版」同时安装配套键盘脚本。")
            operation = "daemons"
            args = [part for name, data in binaries.items() for part in (name, hashlib.sha256(data).hexdigest())]
        else:
            if not testlog:
                raise ValueError("请选择使用 --testlog 编译且支持 Roller 日志的 Master robotd。")
            source = keyboard.read_bytes()
            if b"robot.testlog.subscribe" not in source or b"--testlog" not in source:
                raise ValueError("keyboard-control.py 不支持 --testlog。")
            binaries["keyboard-control.py"] = source
            operation = "diagnostic"
            args = [hashlib.sha256(data).hexdigest() for data in binaries.values()]
        with self.sftp() as sftp, self.stage_files(sftp, binaries) as (directory, paths):
            for name, data in binaries.items():
                log(f"正在上传 {name}（{len(data):,} 字节）。\n")
                sftp.putfo(BytesIO(data), paths[name], file_size=len(data))
            self.helper("remote_policy.py", operation, directory, *args, log=log, timeout=300)

    @contextmanager
    def stage_files(self, sftp, names):
        directory = posixpath.join(self.home, ".microduck-console-" + uuid.uuid4().hex)
        paths = {name: posixpath.join(directory, name) for name in names}
        sftp.mkdir(directory, mode=0o700)
        try:
            yield directory, paths
        finally:
            for path in paths.values():
                with suppress(OSError, EOFError, paramiko.SSHException):
                    sftp.remove(path)
            with suppress(OSError, EOFError, paramiko.SSHException):
                sftp.rmdir(directory)

    @contextmanager
    def stage(self, sftp, name):
        with self.stage_files(sftp, (name,)) as (_, paths):
            yield paths[name]

    def list_files(self, root, relative):
        with self.sftp() as sftp:
            base = sftp.normalize(root)
            path = sftp.normalize(posixpath.join(base, relative))
            if posixpath.commonpath((base, path)) != base:
                raise RuntimeError("所选目录已移出允许浏览的范围。")
            files = sftp.listdir_attr(path)
        return sorted(files, key=lambda item: (not stat.S_ISDIR(item.st_mode), item.filename.casefold()))

    def delete_home(self, relative, directory, log):
        parent, name = posixpath.split(relative)
        if name in ("", ".", "..") or ".." in parent.split("/") or relative.startswith("/"):
            raise ValueError("只能删除家目录下选中的项目。")
        with self.sftp() as sftp:
            parent = sftp.normalize(posixpath.join(self.home, parent))
            if posixpath.commonpath((self.home, parent)) != self.home:
                raise RuntimeError("所选目录指向家目录外。")
            path = posixpath.join(parent, name)
            if directory != stat.S_ISDIR(sftp.lstat(path).st_mode):
                raise RuntimeError("项目类型已变化，请刷新后重试。")
        self.run(shlex.join(["rm", "-r" if directory else "-f", "--", path]), sudo=True, log=log)


def validate_onnx(data):
    import numpy as np
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    session = ort.InferenceSession(data, sess_options=options, providers=["CPUExecutionProvider"])
    inputs, outputs = session.get_inputs(), session.get_outputs()
    if (len(inputs) != 1 or inputs[0].name != "obs" or not inputs[0].shape or inputs[0].shape[-1] != 61
            or not outputs or not outputs[0].shape or outputs[0].shape[-1] != 14):
        raise ValueError("ONNX 必须使用 obs 作为输入，观测宽度为 61，第一个输出宽度为 14。")
    actions, = session.run([outputs[0].name], {"obs": np.zeros((1, 61), dtype=np.float32)})
    if actions.dtype != np.float32 or actions.size != 14 or not np.isfinite(actions).all():
        raise ValueError("ONNX 试推理必须返回 14 个有限的 float32 动作。")
    return hashlib.sha256(data).hexdigest()


def servo_archive(source, archive):
    if not (source / "server.py").is_file():
        raise ValueError("请选择完整仓库中的 tools/servo-web 目录。")
    package = SERVO_SOURCE / "package.py"
    return runpy.run_path(str(package))["build_archive"](archive, source)
