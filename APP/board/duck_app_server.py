#!/usr/bin/env python3
"""Authenticated LAN companion for the Android client. Python 3.11+, no pip packages.

All APP motion (including speech) passes through one arbiter. --simulate never
opens Unix sockets, starts services, captures audio, or accesses hardware.
"""
from __future__ import annotations

import argparse
from array import array
import base64
from contextlib import contextmanager, nullcontext
import hashlib
import hmac
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

SLOTS = ("walk", "stand", "sitstand", "ground_pick", "kick_left", "kick_right", "roulade")
MODEL_SLOTS = (*SLOTS, "roller")
WEB_MODELS = Path("/var/lib/robot/config/web-models")
COMPANION_DATA = Path("/var/lib/duck-app")
BOARD_CONFIG = Path("/etc/robot/robotd.toml")
SKILLS = ("ground_pick", "kick_left", "kick_right", "sit_toggle", "roulade")
TAGS = ("alarm", "greet", "inquire", "peck", "chirp", "coo", "laugh", "wheee")
HEAD = ("neck_pitch", "head_pitch", "head_yaw", "head_roll")
MODEL_LIMIT = 32 * 1024 * 1024
AUDIO_LIMIT = 16 * 1024 * 1024
BODY_LIMIT = (MODEL_LIMIT * 4 // 3) + 65536
MOUTH_FRAME_SECONDS = .08
DEFAULT_MODELS = dict(zip(SLOTS, ("walk_v2.14.onnx", "standup_v4.4.onnx", "sitstand_v3.1.onnx",
                                 "ground_pick_v3.2.onnx", "kick_left_v2.9.onnx", "kick_right_v2.9.onnx", "roulade_v3.22.onnx")))
DEFAULT_MODELS["roller"] = "rollerswalk_v2.8.onnx"


class ApiError(Exception):
    def __init__(self, message, status=400, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def require(condition, message, status=400):
    if not condition:
        raise ApiError(message, status)


def boolean(value, name):
    require(isinstance(value, bool), f"{name} 必须为布尔值")
    return value


def number(value, minimum, maximum, name):
    require(isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and minimum <= value <= maximum,
            f"{name} 必须在 {minimum} 到 {maximum} 之间")
    return float(value)


def sync_directory(directory):
    if sys.platform.startswith("linux"):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def atomic_write(path, data, new_mode=0o600):
    path = Path(path)
    previous = path.stat() if path.exists() else None
    fd, staged = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            os.chmod(staged, stat.S_IMODE(previous.st_mode) if previous else new_mode)
            if previous and hasattr(os, "fchown") and (previous.st_uid, previous.st_gid) != (os.geteuid(), os.getegid()):
                os.fchown(output.fileno(), previous.st_uid, previous.st_gid)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(staged, path)
        sync_directory(path.parent)
    finally:
        Path(staged).unlink(missing_ok=True)


@contextmanager
def model_lock(path, *, readonly=False):
    # The board runs Linux; Windows runs only the in-process simulated companion tests.
    if not sys.platform.startswith("linux"):
        yield
        return
    import fcntl
    require(not path.is_symlink(), "锁文件不能是符号链接", 503)
    with path.open("rb" if readonly else "a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ApiError("另一项模型或配置操作正在进行", 409) from error
        yield


@contextmanager
def config_lock(config):
    # Same order as both installers. configd's systemd sandbox deliberately
    # cannot write updater state. Linux flock works on a read-only descriptor.
    settings = config.with_name("updater.toml")
    update = nullcontext()
    if sys.platform.startswith("linux") and settings.exists():
        state_dir = Path(tomllib.loads(settings.read_text(encoding="utf-8"))["state_dir"])
        require(state_dir.is_absolute(), "更新服务状态目录必须是绝对路径", 503)
        lock = state_dir / "update.lock"
        if lock.exists():
            update = model_lock(lock, readonly=True)
    with update, model_lock(config.parent / ".duck-model.lock"):
        yield


def immutable(path):
    if not path.exists() or not sys.platform.startswith("linux"):
        return False
    result = subprocess.run(["lsattr", "-d", "--", str(path)], check=True, capture_output=True, text=True)
    flags = result.stdout.split(maxsplit=1)
    require(flags, "无法确认配置文件的写保护状态", 503)
    return "i" in flags[0]


def write_config(path, data, protected):
    if protected and immutable(path):
        subprocess.run(["chattr", "-i", "--", str(path)], check=True, capture_output=True)
    try:
        atomic_write(path, data, new_mode=0o644)
    finally:
        if protected:
            subprocess.run(["chattr", "+i", "--", str(path)], check=True, capture_output=True)


def json_write(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, allow_nan=False).encode())


def edit_toml(data, section, values):
    """Change allowlisted scalar fields, preserving every other section/comment."""
    text = data.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    pattern = re.compile(r"^\s*\[" + re.escape(section) + r"\]\s*(?:#.*)?$")
    start = next((i for i, line in enumerate(lines) if pattern.match(line.rstrip())), None)
    replacements = {key: "" if value is None else f"{key} = {json.dumps(value, ensure_ascii=False)}{newline}"
                    for key, value in values.items()}
    if start is None:
        text = text.rstrip() + f"{newline}{newline}[{section}]{newline}" + "".join(replacements.values())
    else:
        end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
        content = []
        for line in lines[start + 1:end]:
            match = re.match(r"\s*([A-Za-z_][A-Za-z_0-9]*)\s*=", line)
            key = match.group(1) if match else None
            replacement = replacements.pop(key) if key in replacements else line
            if replacement:
                content.append(replacement)
        if content and not content[-1].endswith("\n"):
            content[-1] += newline
        lines[start + 1:end] = content + list(replacements.values())
        text = "".join(lines)
    result = text.encode()
    tomllib.loads(text)
    return result


def protobuf_fields(data):
    """Read the small protobuf envelope needed for ONNX IO validation, not inference."""
    position = 0

    def varint():
        nonlocal position
        value = 0
        for shift in range(0, 70, 7):
            require(position < len(data), "ONNX protobuf 截断")
            byte = data[position]
            position += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ApiError("ONNX protobuf varint 过长")

    while position < len(data):
        tag = varint()
        require(tag >> 3 > 0, "ONNX protobuf 字段无效")
        wire = tag & 7
        if wire == 0:
            value = varint()
        elif wire in (1, 2, 5):
            length = varint() if wire == 2 else (8 if wire == 1 else 4)
            require(length <= len(data) - position, "ONNX protobuf 字段截断")
            value = data[position:position + length]
            position += length
        else:
            raise ApiError("不支持的 ONNX protobuf 编码")
        yield tag >> 3, wire, value


def field_bytes(data, field):
    return [value for key, wire, value in protobuf_fields(data) if key == field and wire == 2]


def check_onnx(data):
    graphs = field_bytes(data, 7)
    require(len(graphs) == 1, "模型必须包含一个 ONNX graph")
    graph = graphs[0]
    inputs, outputs = field_bytes(graph, 11), field_bytes(graph, 12)
    require(len(inputs) == 1 and len(outputs) == 1, "只接受单输入单输出运动模型")
    for value_info, width, name in ((inputs[0], 61, b"obs"), (outputs[0], 14, None)):
        names = field_bytes(value_info, 1)
        require(names and (name is None or names[0] == name), "模型输入必须名为 obs")
        types = field_bytes(value_info, 2)
        tensors = field_bytes(types[0], 1) if types else []
        require(len(tensors) == 1, "模型输入输出必须为 float32 tensor")
        fields = list(protobuf_fields(tensors[0]))
        require(any(key == 1 and wire == 0 and val == 1 for key, wire, val in fields), "只接受 float32 模型")
        shapes = field_bytes(tensors[0], 2)
        dims = field_bytes(shapes[0], 1) if shapes else []
        require(len(dims) == 2, "模型维度必须为 [batch,61] → [batch,14]")
        trailing = [val for key, wire, val in protobuf_fields(dims[1]) if key == 1 and wire == 0]
        require(trailing == [width], f"模型维度不匹配，要求 {width}")
        batch = [val for key, wire, val in protobuf_fields(dims[0]) if key == 1 and wire == 0]
        require(not batch or batch == [1], "只接受 batch=1 或动态batch")
    # ONNX TensorProto external_data=13/data_location=14 also occur in Constant
    # attributes, sparse tensors and local functions, not just initializers.
    def inspect_tensor(tensor):
        require(not any(key == 13 or (key == 14 and wire == 0 and val == 1)
                        for key, wire, val in protobuf_fields(tensor)), "不接受外部权重文件的 ONNX")

    def inspect_sparse(tensor):
        for value in field_bytes(tensor, 1) + field_bytes(tensor, 2):
            inspect_tensor(value)

    def inspect_attribute(attribute, depth):
        for tensor in field_bytes(attribute, 5) + field_bytes(attribute, 10):
            inspect_tensor(tensor)
        for sparse in field_bytes(attribute, 22) + field_bytes(attribute, 23):
            inspect_sparse(sparse)
        for nested in field_bytes(attribute, 6) + field_bytes(attribute, 11):
            inspect_graph(nested, depth + 1)

    def inspect_nodes(nodes, depth):
        for node in nodes:
            for attribute in field_bytes(node, 5):
                inspect_attribute(attribute, depth)

    def inspect_graph(payload, depth=0):
        require(depth < 32, "ONNX graph 嵌套过深")
        for tensor in field_bytes(payload, 5):
            inspect_tensor(tensor)
        for sparse in field_bytes(payload, 15):
            inspect_sparse(sparse)
        inspect_nodes(field_bytes(payload, 1), depth)
    inspect_graph(graph)
    for function in field_bytes(data, 25):
        inspect_nodes(field_bytes(function, 7), 0)
        for attribute in field_bytes(function, 11):
            inspect_attribute(attribute, 0)
    for training in field_bytes(data, 20):
        for training_graph in field_bytes(training, 1) + field_bytes(training, 2):
            inspect_graph(training_graph)


def wav_info(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            require(source.getcomptype() == "NONE", "只支持无压缩 PCM WAV")
            require(source.getnchannels() in (1, 2) and source.getsampwidth() in (1, 2, 3, 4), "WAV声道或采样格式不支持")
            require(8000 <= source.getframerate() <= 96000, "WAV采样率须为8–96kHz")
            duration = source.getnframes() / source.getframerate()
            require(0 < duration <= 120, "音频时长须为0–120秒")
            frames = source.readframes(source.getnframes())
            require(len(frames) == source.getnframes() * source.getnchannels() * source.getsampwidth(), "WAV数据截断")
            return {"duration_s": round(duration, 3), "rate": source.getframerate(), "channels": source.getnchannels()}
    except (wave.Error, EOFError) as error:
        raise ApiError("无效 PCM WAV 文件") from error


def wav_mouth_envelope(data):
    """RMS of the PCM being played; opposite stereo phases must not cancel the beak."""
    wav_info(data)
    envelope = []
    with wave.open(io.BytesIO(data), "rb") as source:
        width = source.getsampwidth()
        frames = max(1, round(source.getframerate() * MOUTH_FRAME_SECONDS))
        full_scale = 2 ** (width * 8 - 1)
        while raw := source.readframes(frames):
            if width in (2, 4):
                samples = array("h" if width == 2 else "i")
                samples.frombytes(raw)
                if sys.byteorder != "little":
                    samples.byteswap()
            elif width == 1:
                samples = [value - 128 for value in raw]
            else:
                samples = [int.from_bytes(raw[offset:offset + width], "little", signed=True)
                           for offset in range(0, len(raw), width)]
            rms = math.sqrt(sum(value * value for value in samples) / len(samples)) / full_scale
            # The noise floor closes silent sections; keep the semantic opening below full scale.
            envelope.append(round(min(.85, max(0., (rms - .01) * 4)), 4))
    return envelope


def valid_model_name(name):
    return (isinstance(name, str) and 1 <= len(name) <= 128 and name.lower().endswith(".onnx")
            and name.isprintable() and not any(c in name for c in "\\/:") and len(name.encode("utf-8")) <= 255)


def decode_upload(body, limit, suffix):
    name = body.get("name")
    require(isinstance(name, str) and 1 <= len(name) <= 128 and Path(name).name == name
            and not any(c in name for c in "\\/:\x00") and name.lower().endswith(suffix), "文件名无效")
    encoded = body.get("data_base64")
    require(isinstance(encoded, str) and len(encoded) <= ((limit + 2) // 3) * 4, "上传文件过大", 413)
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as error:
        raise ApiError("文件base64编码无效") from error
    require(0 < len(data) <= limit, "上传文件为空或过大", 413)
    return name, data


class Backend:
    simulated = False

    def rpc(self, method, params=None, service="robotd"):
        address = f"/run/{service}.sock"
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(2)
                connection.connect(address)
                connection.sendall(json.dumps(request, allow_nan=False).encode() + b"\n")
                with connection.makefile("rb") as reader:
                    line = reader.readline(1024 * 1024)
                reply = json.loads(line)
        except (OSError, ValueError) as error:
            raise ApiError(f"{service} 暂不可用", 503) from error
        if "error" in reply:
            raise ApiError(str(reply["error"].get("message", "板端拒绝请求")), 409, reply["error"].get("code"))
        result = reply.get("result", {})
        if isinstance(result, dict) and result.get("accepted") is False:
            raise ApiError(str(result.get("reason", "板端拒绝请求")), 409)
        return result

    def read_state(self):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(1)
                connection.connect("/run/robotd.sock")
                connection.sendall(b'{"jsonrpc":"2.0","id":1,"method":"robot.subscribe","params":{"hz":10}}\n')
                with connection.makefile("rb") as reader:
                    for _ in range(4):
                        value = json.loads(reader.readline(1024 * 1024))
                        if value.get("method") == "robot.state":
                            return value["params"]
        except (OSError, ValueError) as error:
            raise ApiError("robot.state 暂不可用", 503) from error
        raise ApiError("未收到 robot.state", 503)

    def robot_stopped(self):
        try:
            result = subprocess.run(["systemctl", "show", "robotd.service",
                                     "--property=LoadState,ActiveState,SubState,MainPID,Job"],
                                    capture_output=True, text=True, timeout=3, check=True)
        except (OSError, subprocess.SubprocessError):
            return False
        fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        return (fields.get("LoadState") == "loaded" and fields.get("ActiveState") == "inactive"
                and fields.get("SubState") == "dead" and fields.get("MainPID") == "0"
                and fields.get("Job", "") in ("", "0"))

    def power_idle(self):
        try:
            def read(*args):
                return subprocess.run(args, text=True, capture_output=True, check=True, timeout=2).stdout.strip()
            login = ("busctl", "get-property", "org.freedesktop.login1", "/org/freedesktop/login1",
                     "org.freedesktop.login1.Manager")
            return (read("systemctl", "is-system-running") == "running"
                    and read(*login, "PreparingForShutdown") == "b false"
                    and read(*login, "ScheduledShutdown") == '(st) "" 0')
        except (OSError, subprocess.SubprocessError):
            return False

    def unit(self, verb, unit):
        require(verb in ("stop", "start", "restart") and unit in ("robotd", "mediad"), "服务操作无效")
        try:
            subprocess.run(["systemctl", verb, unit], check=True, timeout=35, capture_output=True)
        except (OSError, subprocess.SubprocessError) as error:
            raise ApiError(f"{unit} {verb} 失败", 503) from error


class SimBackend(Backend):
    simulated = True

    def robot_stopped(self):
        return False

    def power_idle(self):
        return True

    def __init__(self):
        self.calls = []
        self.torque_off = True
        self.policy = "held"
        self.mode = "walk"
        self.velocity = [0., 0., 0.]
        self.fail_health = False
        self.native_speech_enabled = False

    def rpc(self, method, params=None, service="robotd"):
        params = params or {}
        self.calls.append((method, params))
        if method == "system.pairingPin":
            return {"pin": "000000", "is_default": True}
        if method == "system.info":
            return {"name": "DUCK 演示", "serial": "simulated-duck", "uptime_seconds": int(time.monotonic()),
                    "reboot_pending": False}
        if method == "net.status":
            return {"state": "connected", "ssid": "演示 Wi-Fi", "signal": 86, "ip4": "127.0.0.1", "ip6": None, "mac": None, "iface": "sim"}
        if method == "robot.health":
            return {"healthy": not self.fail_health, "torque_off": self.torque_off,
                    "battery": {"volts": 7.6, "percent": 72, "source": "power_board"}, "cpu_temp_c": 42.5,
                    "power_board": {"connected": True, "volts": 7.6, "percent": 72,
                                    "shutdown_requested": False, "shutdown_pending": False, "shutdown_acknowledged": False},
                    "motors": {"max_c": 34., "joint": "left_hip_pitch"}}
        if method == "robot.mode":
            return {"mode": self.mode}
        if method == "robot.safeToRestart":
            return {"safe": not any(self.velocity)}
        if method == "robot.setMode":
            self.mode = params["mode"]
            return {"accepted": True}
        if method == "robot.speech":
            if "enabled" in params:
                self.native_speech_enabled = params["enabled"]
            return {"accepted": True, "available": True, "enabled": self.native_speech_enabled,
                    "state": "on" if self.native_speech_enabled else "off"}
        if method == "robot.relax":
            self.torque_off, self.policy, self.velocity = True, "held", [0., 0., 0.]
        elif method in ("robot.enable", "robot.init"):
            self.torque_off, self.policy = False, "stand"
        elif method == "robot.move":
            self.velocity = [params.get(key, 0.) for key in ("vx", "vy", "vyaw")]
        elif method == "robot.stop":
            self.velocity = [0., 0., 0.]
        elif method == "robot.mouth":
            self.torque_off = False
        return {"accepted": True}

    def read_state(self):
        return {"t": time.monotonic(), "policy": self.policy,
                "move": {"requested": self.velocity, "applied": self.velocity, "limited_by": []},
                "safety": {"fallen": False, "limp": False, "gravity": [0., 0., -1.], "fall": {"recovery_active": False}}}

    def unit(self, verb, unit):
        self.calls.append(("unit", {"verb": verb, "unit": unit}))
        if unit == "robotd" and verb == "start":
            self.torque_off, self.policy = True, "held"


class Application:
    def __init__(self, directory, config, speech_dir, backend=None, *, models_only=False):
        self.directory, self.config, self.speech_dir = Path(directory), Path(config), Path(speech_dir)
        self.models_only = models_only
        self.backend = backend or Backend()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in (("models",) if models_only else ("models", "audio")):
            (self.directory / name).mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.file_lock = threading.Lock()
        self.shutdown = threading.Event()
        self.sessions, self.failures, self.command_seq = {}, {}, {}
        self.manual_at, self.manual_velocity, self.last_velocity = 0., [0., 0., 0.], [0., 0., 0.]
        self.stop_latched = False
        self.power_pending = None
        self.power_check_after = None
        self.maintenance = (self.directory / "transaction.json").exists()
        self.health, self.state, self.info, self.network = {}, {}, {}, {}
        self.mode = {}
        self.mode_generation = 0
        self.state_at = self.health_at = 0.
        self.error = None
        self.voice_enabled, self.speech, self.voice_error = False, None, None
        self.voice_velocity = [0., 0., 0.]
        self.player, self.playing, self.play_until, self.play_mouth = None, None, 0., False
        self.player_error = None
        self.player_stderr = None
        self.audio_resume_at = 0.
        self.play_started, self.play_envelope = 0., []
        self.index_notice = None
        self.index = self._load_index()
        self._recover_model_deletions()

    def _model_libraries(self):
        yield self.directory
        if self.directory in (WEB_MODELS, COMPANION_DATA):
            yield COMPANION_DATA if self.directory == WEB_MODELS else WEB_MODELS

    def _bindings_match(self, policy):
        # No movement, service restart or torque request during reconciliation.
        health = self.backend.rpc("robot.health")
        if (health.get("healthy") is not True or health.get("torque_off") is not True
                or health.get("degraded") is True):
            return False
        mode = self.backend.rpc("robot.mode")
        if mode.get("switching") or mode.get("mode") not in ("walk", "roller", "rollers"):
            return False
        report = self.backend.rpc("robot.subscribe", {"hz": 1})
        if self.backend.simulated:
            return True
        if report.get("unavailable") or policy.get("enabled", True) is False:
            return False
        active = ("roller",) if mode["mode"] != "walk" else SLOTS
        for slot in active:
            path = policy.get(slot)
            expected = DEFAULT_MODELS[slot] if path is None else (
                None if str(path).lower() == "none" else Path(path).name)
            if report.get("walk" if slot == "roller" else slot) != expected:
                return False
            if path and expected and Path(path).is_absolute() and not Path(path).is_file():
                return False
        return True

    def _archive_interruption(self, journal):
        # Keep one diagnostic copy, including corrupt bytes. Never replay a
        # historical TOML over config installed by a newer factory/OTA update.
        before = self.directory / "model-before-apply.toml"
        if before.is_file() and not before.is_symlink():
            atomic_write(self.directory / "model-interrupted.toml", before.read_bytes())
        journal.replace(self.directory / "transaction.interrupted.json")
        sync_directory(self.directory)

    def _reconcile_model(self, *, writable=False):
        """Caller holds .duck-model.lock. A journal records progress, not ownership."""
        journal = self.directory / "transaction.json"
        if not journal.exists():
            return True
        try:
            current = self.config_bytes()
            policy = tomllib.loads(current.decode()).get("policy", {})
            try:
                record = json.loads(journal.read_bytes())
            except (ValueError, RecursionError):
                record = None
            if not isinstance(record, dict):
                record = {}
            digest = hashlib.sha256(current).hexdigest()
            # A power cut can occur between chattr -i and +i. Restore protection
            # only for this transaction's old/new config, never a later upgrade.
            if record.get("immutable") is True and self.config.is_file() and not immutable(self.config):
                owned = digest in (record.get("before_sha256"), record.get("after_sha256"))
                before = self.directory / "model-before-apply.toml"
                slot = record.get("slot")
                if not owned and slot in MODEL_SLOTS and before.is_file() and not before.is_symlink():
                    old = before.read_bytes()
                    owned = current in (old, edit_toml(old, "policy", {slot: policy.get(slot)}))
                if owned:
                    if not writable:
                        return False
                    subprocess.run(["chattr", "+i", "--", str(self.config)], check=True,
                                   capture_output=True, timeout=5)
            if not self._bindings_match(policy) or self.config_bytes() != current:
                return False
            # Finish a commit interrupted after loading but before recording rollback.
            if digest == record.get("after_sha256") and self._valid_rollback(record.get("rollback")):
                rollback = record["rollback"]
                if policy.get(rollback["slot"]) == rollback["applied"]:
                    json_write(self.directory / "model-rollback.json", rollback)
            self._archive_interruption(journal)
            self.maintenance = False
            return True
        except (OSError, subprocess.SubprocessError) as error:
            if writable:
                raise ApiError("无法保存模型恢复记录或还原写保护，请检查主板存储后重试", 503) from error
            return False
        except (ApiError, ValueError, TypeError) as error:
            print(f"Model recovery deferred: {error}", file=sys.stderr)
            return False

    def _retry_model_recovery(self):
        # The standalone companion is long-lived. Retry after startup instead
        # of caching a failed first probe for the process lifetime.
        if not self.maintenance or not self.file_lock.acquire(blocking=False):
            return
        try:
            with config_lock(self.config):
                if self._reconcile_model(writable=True):
                    with self.lock:
                        self.maintenance = False
        except (ApiError, OSError):
            pass  # A live operation owns the lock, retry on the next health tick.
        finally:
            self.file_lock.release()

    def _model_paths(self, item):
        root = self.directory / "models"
        item_id = item["id"]
        require(isinstance(item_id, str) and re.fullmatch(r"[0-9a-f]{24}", item_id), "模型文件索引无效", 503)
        legacy = root / (item_id + ".onnx")
        require(item.get("slot") in MODEL_SLOTS, "模型槽位索引无效", 503)
        if not valid_model_name(item.get("name")):
            return (legacy,)
        prior = (root / item_id / item["name"], legacy)
        return (root / item["slot"] / item["name"], *prior) if item.get("layout") == "slot" else prior

    def _model_source(self, item):
        paths = self._model_paths(item)
        self._check_model_paths(paths)
        source = next((p for p in paths if p.is_file()), None)
        require(source is not None, "模型文件不存在", 409)
        return source

    def _recover_model_deletions(self):
        root = self.directory / "models"
        require(not root.is_symlink(), "模型目录不能是符号链接", 503)
        by_id = {item["id"]: item for item in self.index["models"]}
        def recover(retired, original):
            require(not retired.is_symlink(), "模型临时文件不能是符号链接", 503)
            if self.index_notice and not original:
                retired.rename(retired.with_name(retired.name + ".recovered-" + secrets.token_hex(4)))
            elif original:
                retired.replace(original)
            else:
                retired.unlink()
            sync_directory(retired.parent)

        for entry in root.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir() and entry.name in MODEL_SLOTS:
                for retired in entry.glob("*.deleting"):
                    if re.fullmatch(r"[0-9a-f]{24}", retired.stem):
                        item = by_id.get(retired.stem)
                        original = self._model_paths(item)[0] if item else None
                        require(original is None or original.parent == entry, "模型删除记录与索引不符", 503)
                        recover(retired, original)
                continue
            if entry.is_dir() and re.fullmatch(r"[0-9a-f]{24}", entry.name):
                retired = entry / ".deleting"
                if not retired.is_file():
                    continue
                item = by_id.get(entry.name)
                original = entry / item["name"] if item and valid_model_name(item["name"]) else None
            elif re.fullmatch(r"[0-9a-f]{24}\.deleting", entry.name):
                retired = entry
                original = entry.with_suffix(".onnx") if entry.stem in by_id else None
            else:
                continue
            recover(retired, original)
            if not self.index_notice and not original and retired.parent != root:
                retired.parent.rmdir()

    @staticmethod
    def _check_model_paths(paths):
        for path in paths:
            require(not path.parent.is_symlink() and not path.is_symlink(), "模型文件不能是符号链接", 503)
            require(not path.exists() or path.is_file(), "模型路径不是普通文件", 503)

    @staticmethod
    def _write_named_model(path, data):
        if path.exists():
            require(path.is_file() and path.read_bytes() == data, "该槽位已有同名版本，请更换模型文件名", 409)
            return
        path.parent.mkdir(mode=0o700, exist_ok=True)
        sync_directory(path.parent.parent)
        atomic_write(path, data)

    @staticmethod
    def _read_index(path):
        value = json.loads(path.read_bytes())
        if (not isinstance(value, dict) or not isinstance(value.get("models"), list)
                or not isinstance(value.get("audio"), list)):
            raise ValueError("invalid library index")
        seen = set()
        for item in value["models"]:
            if (not isinstance(item, dict) or not re.fullmatch(r"[0-9a-f]{24}", str(item.get("id")))
                    or not isinstance(item.get("id"), str) or item["id"] in seen
                    or item.get("slot") not in MODEL_SLOTS or not isinstance(item.get("name"), str)
                    or not isinstance(item.get("bytes"), int) or not 0 < item["bytes"] <= MODEL_LIMIT
                    or not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"])
                    or not isinstance(item.get("contract"), dict)
                    or not isinstance(item["contract"].get("training"), str)):
                raise ValueError("invalid model entry")
            seen.add(item["id"])
        return value

    def _load_index(self):
        path = self.directory / "index.json"
        mirror = self.directory / "index.mirror.json"
        if not path.exists() and not mirror.exists():
            return {"models": [], "audio": []}
        try:
            return self._read_index(path)
        except (ValueError, RecursionError, FileNotFoundError):
            pass
        # No inferred training credentials. When both copies are lost, keep
        # every original file and require a matching, validated re-import.
        try:
            result = self._read_index(mirror)
            self.index_notice = "模型索引已从副本恢复"
        except (ValueError, RecursionError, FileNotFoundError):
            result = {"models": [], "audio": []}
            self.index_notice = "索引损坏，原文件已保留。请重新导入所需模型"
        if path.is_file() and not path.is_symlink():
            atomic_write(self.directory / "index.damaged.json", path.read_bytes())
        json_write(path, result)
        return result

    def _store_index(self, value):
        json_write(self.directory / "index.json", value)
        # The primary rename is the commit point. A failed mirror write must
        # never roll back files already referenced by the committed index.
        try:
            json_write(self.directory / "index.mirror.json", value)
        except OSError as error:
            print(f"Cannot update library index mirror: {error}", file=sys.stderr)

    def config_bytes(self):
        return self.config.read_bytes() if self.config.exists() else b""

    def config_data(self):
        return tomllib.loads(self.config_bytes().decode())

    def training(self, *, legacy=False):
        config = self.config_data()
        policy = config.get("policy", {})
        detail = {"variant": config.get("platform", {}).get("variant", "open_microduck"), "obs": 61, "actions": 14,
                  "input": "obs", "mouth_in_policy": False,
                  "policy": {key: value for key, value in policy.items() if key not in (SLOTS if legacy else MODEL_SLOTS)}}
        digest = hashlib.sha256(json.dumps(detail, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return digest, detail

    def model_status(self, *, with_loaded=False):
        config = self.config_data().get("policy", {})
        slots = {}
        paths = {item["id"]: tuple(map(str, self._model_paths(item))) for item in self.index["models"]}
        owners = {path: item_id for item_id, aliases in paths.items() for path in aliases}
        # Keep the configured shoe models visible for the next change of hardware.
        for slot in MODEL_SLOTS:
            default = DEFAULT_MODELS[slot]
            path = config.get(slot, "/opt/robot/daemon/current/policies/" + default if default else None)
            path = None if path is None or str(path).lower() == "none" else str(path)
            slots[slot] = {"id": owners.get(path), "path": path}
        bound = {value["id"] for value in slots.values() if value["id"]}
        # A rollback target is also in use: deleting it would destroy the recovery path.
        rollback = self._rollback(self.directory)
        protected_paths = set()
        for library in self._model_libraries():
            record = rollback if library == self.directory else self._rollback(library)
            if record and not (record.get("rolled_back") and (library == WEB_MODELS or (library == self.directory and self.models_only))):
                protected_paths.add(record["previous"])
            # Preserve possible rollback bindings even for interrupted or
            # unreadable metadata. Never take paths from a corrupt journal.
            if not record:
                protected_paths.update(self._saved_models(library / "model-rollback.toml").values())
            if (library / "transaction.json").exists() or (not record and (library / "model-rollback.json").exists()):
                protected_paths.update(self._saved_models(library / "model-before-apply.toml").values())
        items = []
        for item in self.index["models"]:
            aliases = paths[item["id"]]
            configured = config.get(item["slot"])
            items.append(dict(item, in_use=item["id"] in bound,
                              needs_named_path=item.get("layout") != "variant" and valid_model_name(item["name"]) and configured in aliases and
                                  configured != str(self.directory / "models" / item["slot"] / item["name"]),
                              rollback_protected=bool(protected_paths.intersection(aliases))))
        digest, detail = self.training()
        listing = {"items": items, "slots": slots, "training": digest, "training_details": detail,
                   "models_manage": True, "rollback_available": bool(rollback and config.get(rollback["slot"]) == rollback["applied"]
                       and not (self.models_only and rollback.get("rolled_back")))}
        if self.index_notice:
            listing["index_notice"] = self.index_notice
        if self.maintenance:
            listing["recovery"] = "上次模型切换中断，已保留原配置记录。请停稳卸力后刷新，或重新应用正确模型"
        if with_loaded:
            listing.update(self._runtime_models())
        self._resolve_legacy_names(slots.values(), listing.get("loaded") or {})
        return listing

    def _runtime_models(self):
        try:
            mode = self.backend.rpc("robot.mode")
            if not mode.get("switching") and mode.get("mode") in ("walk", "roller", "rollers"):
                if self.backend.rpc("robot.health").get("healthy") is not True:
                    return {"loaded": None}
                report = self.backend.rpc("robot.subscribe", {"hz": 1})
                rolling = mode["mode"] in ("roller", "rollers")
                active = ("roller",) if rolling else SLOTS
                loaded = {slot: report.get("walk" if rolling else slot) for slot in active
                          if not report.get("unavailable")}
                return {"loaded_mode": "roller" if rolling else "walk", "loaded": loaded}
        except ApiError:
            pass
        return {"loaded": None}

    def _resolve_legacy_names(self, bindings, loaded):
        files = [binding["path"] for binding in bindings] + list(loaded.values())
        legacy = {Path(path).stem for path in files if isinstance(path, str)
                  and re.fullmatch(r"[0-9a-f]{24}\.onnx", Path(path).name)}
        if legacy:
            # Both model services share robotd.toml and keep their own upload indexes.
            names = {entry["id"]: entry["name"] for entry in self.index["models"]}
            if legacy - names.keys() and self.directory in (WEB_MODELS, COMPANION_DATA):
                other = COMPANION_DATA if self.directory == WEB_MODELS else WEB_MODELS
                try:
                    entries = json.loads((other / "index.json").read_bytes())["models"]
                    for entry in entries:
                        if entry["id"] in legacy and valid_model_name(entry.get("name")):
                            names.setdefault(entry["id"], entry["name"])
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            originals = {key + ".onnx": names[key] for key in legacy & names.keys()}
            for binding in bindings:
                name = Path(binding["path"] or "").name
                if name in originals:
                    binding["filename"] = originals[name]
            for slot, path in loaded.items():
                if isinstance(path, str):
                    loaded[slot] = originals.get(Path(path).name, path)

    @staticmethod
    def _saved_models(path):
        try:
            if path.is_file() and not path.is_symlink():
                policy = tomllib.loads(path.read_text(encoding="utf-8")).get("policy")
                if isinstance(policy, dict):
                    return {k: v for k, v in policy.items() if k in MODEL_SLOTS and isinstance(v, str)}
        except (ValueError, RecursionError):
            pass
        return {}

    @staticmethod
    def _valid_rollback(value):
        return (isinstance(value, dict) and value.get("slot") in MODEL_SLOTS
                and all(key in value and (value[key] is None or isinstance(value[key], str))
                        for key in ("previous", "applied")))

    def _rollback(self, library):
        record = library / "model-rollback.json"
        if record.is_file():
            try:
                value = json.loads(record.read_bytes())
            except (ValueError, RecursionError):
                return None
            return value if self._valid_rollback(value) else None
        # Older companions kept an entire TOML. Recover only a single model binding, and
        # only when the current value is a verified item from this same companion library.
        old = library / "model-rollback.toml"
        if library == self.directory and old.is_file():
            current = self.config_data().get("policy", {})
            previous = self._saved_models(old)
            if not previous:
                return None
            changes = [key for key in MODEL_SLOTS if previous.get(key) != current.get(key)]
            if len(changes) == 1:
                slot = changes[0]
                if any(item["slot"] == slot and current.get(slot) in map(str, self._model_paths(item))
                       for item in self.index["models"]):
                    return {"slot": slot, "previous": previous.get(slot), "applied": current[slot]}
        return None

    def detection_status(self):
        config = self.config_data().get("detect", {})
        return {"enabled": config.get("enabled", False), "hz": config.get("hz", 2.), "model": config.get("model")}

    def voice_status(self):
        paused = bool(self.playing) or time.monotonic() < self.audio_resume_at
        return {"enabled": self.voice_enabled, "running": self.speech is not None or (self.backend.simulated and self.voice_enabled and not paused),
                "paused_for_audio": paused,
                "status": self.voice_error or (self.speech.status if self.speech else "演示识别" if self.voice_enabled else "已关闭"),
                "reason": self.speech.reason if self.speech else ""}

    def control_status(self):
        return {"manual_active": time.monotonic() - self.manual_at < .5,
                "stop_latched": self.stop_latched, "velocity": self.last_velocity, "maintenance": self.maintenance,
                "power_pending": self.power_pending, "power_check_available": self.power_check_after is not None}

    def audio_status(self):
        return {"items": list(self.index["audio"]), "tags": list(TAGS), "playing": self.playing,
                "mouth": self.play_mouth, "error": self.player_error,
                "overrides": dict(self.index.get("audio_overrides", {})), "uploads": True, "builtin_overrides": True}

    def status(self):
        with self.lock:
            return {"name": self.info.get("name", "DUCK"), "serial": self.info.get("serial"),
                    "health": self.health, "state": self.state, "network": self.network, "mode": self.mode,
                    "voice": self.voice_status(), "control": self.control_status(), "audio": self.audio_status(),
                    "detection": self.detection_status(), "models": self.model_status(), "simulated": self.backend.simulated,
                    "error": self.error, "telemetry_stale": time.monotonic() - self.state_at > .5}

    def authenticate(self, body, peer):
        now = time.monotonic()
        with self.lock:
            attempts = [stamp for stamp in self.failures.get(peer, []) if now - stamp < 60]
            require(len(attempts) < 5, "PIN错误次数过多，请一分钟后重试", 429)
            pin = body.get("pin")
            require(isinstance(pin, str) and re.fullmatch(r"[0-9]{6}", pin), "请输入六位PIN")
            expected = self.backend.rpc("system.pairingPin", service="configd").get("pin")
            require(isinstance(expected, str) and re.fullmatch(r"[0-9]{6}", expected), "无法读取板端PIN", 503)
            if not hmac.compare_digest(pin, expected):
                self.failures[peer] = attempts + [now]
                raise ApiError("PIN错误", 401)
            self.failures.pop(peer, None)
            self.sessions = {token: expires for token, expires in self.sessions.items() if expires > now}
            self.command_seq = {token: seq for token, seq in self.command_seq.items() if token in self.sessions}
            require(len(self.sessions) < 64, "会话过多", 429)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = now + 43200
            return {"token": token, "expires_in": 43200}

    def authorized(self, header):
        with self.lock:
            token = header[7:] if header and header.startswith("Bearer ") else ""
            require(self.sessions.get(token, 0) > time.monotonic(), "请先验证鸭子的PIN", 401)
            return token

    def _close_speech(self):
        if self.speech:
            self.speech.close()
            self.speech = None
        self.voice_velocity = [0., 0., 0.]

    def _disable_native_speech(self):
        try:
            speech = self.backend.rpc("robot.speech", {"enabled": False})
            require(speech.get("enabled") is False, "板载语音未确认关闭，请稍后重试", 409)
        except ApiError as error:
            if error.code != -32601:
                raise

    def set_voice(self, enabled):
        boolean(enabled, "enabled")
        with self.lock:
            require(not self.power_pending or not enabled, "设备正在重启或关机", 409)
            require(not self.maintenance or not enabled, "模型维护期间无法开启语音", 409)
            self.voice_enabled, self.voice_error = enabled, None
            if not enabled:
                was_walking = any(self.voice_velocity)
                self._close_speech()
                if was_walking:
                    self.backend.rpc("robot.stop")
            elif not self.backend.simulated and not self.playing:
                self._start_speech()
            return {"voice": self.voice_status()}

    def _start_speech(self):
        if self.speech or not self.voice_enabled or self.playing or time.monotonic() < self.audio_resume_at:
            return
        module_path = self.speech_dir / "keyboard_input.py"
        require(module_path.is_file(), "板端语音未安装：缺少keyboard_input.py", 503)
        spec = importlib.util.spec_from_file_location("duck_app_speech", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        speech = module.SpeechInput("on", self.speech_dir)
        try:
            speech.start()
        except (OSError, RuntimeError) as error:
            speech.close()
            raise ApiError("语音识别器启动失败，请检查语音环境", 503) from error
        self.speech = speech

    def control(self, body, session=None):
        kind = body.get("kind")
        with self.lock:
            require(not self.power_pending or kind in ("relax", "stop"), "设备正在重启或关机", 409)
            require(not self.maintenance, "模型正在维护，请等待完成", 409)
            if "seq" in body:
                seq = body["seq"]
                require(isinstance(seq, int) and not isinstance(seq, bool) and 0 <= seq <= 2**53,
                        "控制序号无效")
                require(session is not None, "缺少控制会话", 401)
                require(seq > self.command_seq.get(session, -1), "旧的控制包已丢弃", 409)
                self.command_seq[session] = seq
            if kind == "manual":
                velocity = [number(body.get(key, 0), -limit, limit, key) for key, limit in (("vx", .3), ("vy", .3), ("vyaw", 1.5))]
                if "head" in body:
                    self._head(body["head"])
                if not any(velocity):
                    self._release()
                else:
                    self.manual_at, self.manual_velocity = time.monotonic(), velocity
                    if self.speech:
                        self.speech.cancel()
                    self.voice_velocity = [0., 0., 0.]
            elif kind == "head":
                self._head(body.get("head"))
            elif kind == "mouth":
                opening = number(body.get("open"), 0, 1, "open")
                if self.play_mouth:
                    self._stop_audio()
                self.backend.rpc("robot.mouth", {"open": opening})
            elif kind == "release":
                self._release()
            elif kind == "stop":
                self.stop_latched = True
                self.voice_velocity = [0., 0., 0.]
                if self.speech:
                    self.speech.cancel()
                self.backend.rpc("robot.stop")
                self.last_velocity = [0., 0., 0.]
            elif kind == "mode":
                require(body.get("mode") in ("walk", "roller"), "运动模式无效")
                require(not self.voice_enabled, "切换运动模式前请先关闭板载语音控制", 409)
                self._release()
                result = self.backend.rpc("robot.setMode", {"mode": body["mode"]})
                require(result.get("accepted") is True, result.get("reason") or "板端未确认接受模式切换", 409)
                # An accepted retry must not consume the previous poll's completed/error state.
                self.mode_generation += 1
                self.mode = {**self.mode, "switching": True}
                return {"mode_switch": {"accepted": True, "target": body["mode"]}, "control": self.control_status()}
            elif kind == "enable":
                self._release()
                # robotd selects the fixed roller ramp or the shoe stand-up policy.
                self.backend.rpc("robot.enable", {"on": True, "toggle": False, "stand_up": True, "ignore_protection": False})
            elif kind == "init":
                self._release()
                self.backend.rpc("robot.init")
            elif kind == "relax":
                self._release()
                self.backend.rpc("robot.relax")
            elif kind == "action":
                require(body.get("action") in SKILLS, "未知动作")
                self._release()
                self.backend.rpc("robot.do", {"skill": body["action"]})
            else:
                raise ApiError("未知控制操作")
            return {"control": self.control_status()}

    def _head(self, head):
        require(isinstance(head, dict) and set(head) <= set(HEAD), "头部命令无效")
        values = {key: number(head.get(key, 0), -.6, .6, key) for key in HEAD}
        self.backend.rpc("robot.head", values)

    def _release(self):
        self.manual_at, self.manual_velocity, self.voice_velocity = 0., [0., 0., 0.], [0., 0., 0.]
        self.stop_latched = False
        if self.speech:
            self.speech.cancel()
        self.backend.rpc("robot.stop")
        self.last_velocity = [0., 0., 0.]

    def speech_tick(self, now, packets):
        if not self.speech:
            return
        manual = now - self.manual_at < .5
        if manual:
            self.speech.cancel()
            packets = [packet for packet in packets if packet.get("kind") == "audio_heartbeat" or packet.get("intent") == "stop"]
        # Health is a prerequisite; a missing field on an old robot must not arm voice.
        armed = self.health.get("torque_off") is False and now - self.health_at < 3 and self.state.get("policy") != "held"
        intent = self.speech.decide(packets, now, enabled=armed, mode="drive", state=self.state,
                                    state_at=self.state_at, velocity=self.last_velocity)
        if intent in ("stop", "stop_for_sit"):
            self.voice_velocity = [0., 0., 0.]
            if "停止" in self.speech.recognized:
                self.stop_latched = True
            self.backend.rpc("robot.stop")
            self.last_velocity = [0., 0., 0.]
        elif intent in ("walk", "backward") and not manual:
            self.stop_latched = False
            self.voice_velocity = list(self.speech.velocity_for(intent))
        elif intent in ("sit", "rise") and not manual:
            self.stop_latched = False
            self.voice_velocity = [0., 0., 0.]
            self.backend.rpc("robot.stop")
            self.backend.rpc("robot.do", {"skill": "sit_toggle"})

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            if self.power_pending:
                return
            self._audio_tick(now)
            if self.maintenance:
                return
            if self.voice_enabled and not self.backend.simulated:
                try:
                    self._start_speech()
                    if self.speech:
                        packets = self.speech.poll()
                        if self.speech.failed:
                            raise ApiError(self.speech.status, 503)
                        self.speech_tick(now, packets)
                except (ApiError, OSError, RuntimeError, ValueError) as error:
                    self.voice_error = str(error)
                    self.voice_enabled = False
                    self._close_speech()
            manual = now - self.manual_at < .5
            velocity = self.manual_velocity if manual else self.voice_velocity
            if self.stop_latched:
                velocity = [0., 0., 0.]
            if any(velocity):
                self.backend.rpc("robot.move", dict(zip(("vx", "vy", "vyaw"), velocity)))
            elif any(self.last_velocity):
                self.backend.rpc("robot.stop")
            self.last_velocity = list(velocity)

    def telemetry_loop(self):
        next_health, next_info = 0., 0.
        while not self.shutdown.is_set():
            try:
                now = time.monotonic()
                state = self.backend.read_state()
                with self.lock:
                    self.state, self.state_at = state, time.monotonic()
                if now >= next_health:
                    with self.lock:
                        mode_generation = self.mode_generation
                    mode = self.backend.rpc("robot.mode")
                    health = self.backend.rpc("robot.health")
                    with self.lock:
                        if mode_generation == self.mode_generation:
                            self.health, self.health_at = health, time.monotonic()
                            self.mode = mode
                    if self.maintenance and health.get("healthy") and health.get("torque_off"):
                        self._retry_model_recovery()
                    next_health = now + 1
                if now >= next_info:
                    info = self.backend.rpc("system.info", service="configd")
                    network = self.backend.rpc("net.status", service="configd")
                    with self.lock:
                        self.info, self.network = info, network
                    next_info = now + 5
                self.error = None
            except ApiError as error:
                self.error = str(error)
            self.shutdown.wait(.08)

    def tick_loop(self):
        while not self.shutdown.is_set():
            try:
                self.tick()
            except (ApiError, OSError) as error:
                self.error = str(error)
            self.shutdown.wait(.08)

    def start(self):
        for target in (self.telemetry_loop, self.tick_loop):
            threading.Thread(target=target, daemon=True).start()

    def close(self):
        self.shutdown.set()
        with self.lock:
            self._stop_audio()
            self._close_speech()
            if any(self.last_velocity):
                try:
                    self.backend.rpc("robot.stop")
                except ApiError:
                    pass

    def upload_model(self, body):
        require(body.get("slot") in MODEL_SLOTS, "只能选择已有模型槽位")
        name, data = decode_upload(body, MODEL_LIMIT, ".onnx")
        require(valid_model_name(name), "ONNX 文件名须为可显示的文件名，且 UTF-8 长度不能超过 255 字节")
        digest, _ = self.training()
        contract = body.get("contract")
        require(contract in ({"obs": 61, "actions": 14, "training": digest},
                             {"obs": 61, "actions": 14, "training": self.training(legacy=True)[0]}),
                "需声明模型与当前训练/关节/增益约定完全一致")
        check_onnx(data)
        item = {"id": secrets.token_hex(12), "layout": "slot", "name": name, "slot": body["slot"], "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(), "contract": {**contract, "training": digest}}
        with self.file_lock:
            for prior in self.index["models"]:
                if all(prior.get(key) == item[key] for key in ("name", "slot", "sha256", "contract")):
                    paths = self._model_paths(prior)
                    self._check_model_paths(paths)
                    present = [path for path in paths if path.is_file()]
                    for path in present:
                        require(hashlib.sha256(path.read_bytes()).hexdigest() == item["sha256"], "已存模型文件校验失败", 409)
                    # Repair the original binding, including an older id.onnx alias.
                    bound = set(self.config_data().get("policy", {}).get(key) for key in MODEL_SLOTS)
                    for library in self._model_libraries():
                        record = self._rollback(library)
                        if record:
                            bound.add(record["previous"])
                    missing = [path for path in paths if str(path) in bound and path not in present]
                    if not present and not missing:
                        missing.append(paths[0])
                    if missing:
                        require(shutil.disk_usage(self.directory).free > len(data) * len(missing) + 64 * 1024 * 1024,
                                "板端可用存储不足", 409)
                        for path in missing:
                            self._write_named_model(path, data)
                    return {"item": prior, "models": self.model_status()}
            if any(entry.get("slot") == item["slot"] and entry.get("name") == name for entry in self.index["models"]):
                # Customer retraining often produces the same filename. Keep the
                # prior file live, including rollback, until an explicit apply.
                item["layout"] = "variant"
            if self.models_only:
                # A retried upload reuses the exact path even if power was lost between
                # writing the file and committing the library index.
                key = [name, item["slot"], item["sha256"], digest]
                item["id"] = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:24]
                require(len(self.index["models"]) < 128 and sum(entry["bytes"] for entry in self.index["models"]) + len(data)
                        <= 512 * 1024 * 1024, "模型库已满，请先删除未使用的模型", 409)
            require(shutil.disk_usage(self.directory).free > len(data) * 2 + 64 * 1024 * 1024, "板端可用存储不足", 409)
            require(all(entry["id"] != item["id"] for entry in self.index["models"]), "模型标识冲突", 409)
            destination = self._model_paths(item)[0]
            self._check_model_paths((destination,))
            existed = destination.exists()
            self._write_named_model(destination, data)
            replacement = {**self.index, "models": [*self.index["models"], item]}
            try:
                self._store_index(replacement)
            except Exception:
                if not existed:
                    destination.unlink()
                raise
            self.index = replacement
        return {"item": item, "models": self.model_status()}

    def _prepare_model_restart(self):
        deadline = time.monotonic() + 5
        while True:
            try:
                self.backend.rpc("robot.relax")
                try:
                    gate = self.backend.rpc("robot.safeToRestart")
                except ApiError as error:
                    if error.code == -32601 and not self.models_only:
                        return  # Older companion installations only support the graceful stop.
                    raise
                require(gate.get("safe") is True, gate.get("reason") or "运动服务仍忙", 409)
                return
            except ApiError as error:
                if time.monotonic() >= deadline:
                    raise ApiError(f"无法停止当前控制：{error}", error.status) from error
            time.sleep(.5)

    def _start_model_service(self, slot, policy, desired):
        self.backend.unit("start", "robotd")
        deadline = time.monotonic() + 15
        relaxed = False
        while True:
            try:
                if not relaxed:
                    self.backend.rpc("robot.relax")
                    relaxed = True
                return self._verify_model(slot, policy, desired)
            except ApiError as error:
                if error.status != 503 or time.monotonic() >= deadline:
                    raise
            time.sleep(.5)

    def _stopped_transaction(self, journal, current):
        """Only an explicit apply may finish our own interrupted safe stop."""
        before = self.directory / "model-before-apply.toml"
        if not before.is_file() or before.is_symlink() or journal.is_symlink():
            return None
        try:
            record = json.loads(journal.read_bytes())
            original = before.read_bytes()
            prior = tomllib.loads(original.decode()).get("policy", {})
            if (not isinstance(record, dict) or record.get("phase") != "applying"
                    or record.get("slot") not in MODEL_SLOTS
                    or record.get("previously_present") is not True
                    or record.get("before_sha256") != hashlib.sha256(original).hexdigest()
                    or not isinstance(prior, dict)):
                return None
            undo = record.get("rollback")
            slot = record["slot"]
            if undo is not None:
                if (not self._valid_rollback(undo) or undo["slot"] != slot
                        or prior.get(slot) != undo["previous"] or undo.get("training") != self.training()[0]):
                    return None
                applied = undo["applied"]
            else:
                applied = prior.get(slot)
            proposed = edit_toml(original, "policy", {slot: applied})
            if (current not in (original, proposed)
                    or record.get("after_sha256") != hashlib.sha256(proposed).hexdigest()):
                return None
        except (OSError, ValueError, TypeError, RecursionError):
            return None
        # A failed RPC alone never authorizes skipping safeToRestart.
        return record if self.backend.robot_stopped() else None

    def apply_model(self, body):
        with config_lock(self.config):
            return self._apply_model(body)

    def _apply_model(self, body):
        require(self.file_lock.acquire(blocking=False), "文件维护正在进行", 409)
        try:
            journal = self.directory / "transaction.json"
            # Both libraries use the same nonblocking config lock. The other
            # service owns its files (its directory may be read-only here).
            pending = not self._reconcile_model(writable=True)
            rollback = body.get("rollback") is True
            old = self.config_bytes()
            policy = tomllib.loads(old.decode()).get("policy", {})
            if rollback:
                record = self._rollback(self.directory)
                require(record, "没有可回退的模型配置", 409)
                slot, desired = record["slot"], record["previous"]
                require(policy.get(slot) == record["applied"], "槽位已被其他更新修改，请重新读取配置", 409)
                require(record.get("training", self.training()[0]) == self.training()[0],
                        "训练配置已改变，请重新核对模型", 409)
                if self.models_only and record.get("rolled_back"):
                    return {"models": self.model_status(), "message": "上次配置已回滚"}
                destination = Path(desired) if desired and desired.lower() != "none" else None
                item = None
                if destination and destination.is_relative_to(self.directory / "models"):
                    item = next((entry for entry in self.index["models"] if destination in self._model_paths(entry)), None)
                    require(item and item["slot"] == slot, "模型索引与配置不符", 409)
                source = destination
            else:
                slot = body.get("slot")
                require(slot in MODEL_SLOTS, "模型用途无效")
                item = next((value for value in self.index["models"] if value["id"] == body.get("id")), None)
                require(item is not None and item["slot"] == slot, "模型不存在或用途不匹配", 404)
                require(valid_model_name(item.get("name")), "旧模型文件名无效，请以版本文件名重新导入", 409)
                source = self._model_source(item)
            if item:
                if valid_model_name(item["name"]):
                    destination = (self._model_paths(item)[0] if item.get("layout") == "variant"
                                   else self.directory / "models" / slot / item["name"])
                    desired = str(destination)
                require(item["contract"]["training"] in (self.training()[0], self.training(legacy=True)[0]),
                        "训练配置已变化，请重新核对模型", 409)
                self._check_model_paths((destination, source))
                require(source.is_file(), "模型文件不存在", 409)
                data = source.read_bytes()
                require(hashlib.sha256(data).hexdigest() == item["sha256"], "模型文件校验失败", 409)
                check_onnx(data)
                if source != destination:
                    # Legacy paths may still be used by the current configuration or rollback.
                    require(not any(str(destination) in map(str, self._model_paths(other)) for other in self.index["models"]
                                    if other["id"] != item["id"]), "该槽位已有同名版本，请更换模型文件名", 409)
                    require(shutil.disk_usage(self.directory).free > len(data) + 64 * 1024 * 1024, "板端可用存储不足", 409)
                    self._write_named_model(destination, data)
                    if item.get("layout") not in ("slot", "variant"):
                        replacement_index = {**self.index, "models": [
                            {**entry, "layout": "slot"} if entry["id"] == item["id"] else entry for entry in self.index["models"]]}
                        self._store_index(replacement_index)
                        self.index = replacement_index
            calibration = policy.get("stand_calibration")
            if slot == "stand" and calibration and str(calibration).lower() != "none":
                target = destination or Path("/opt/robot/daemon/current/policies") / DEFAULT_MODELS["stand"]
                expected = json.loads(Path(calibration).read_bytes())["model_sha256"]
                require(target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == expected,
                        "起身模型与现有站姿标定文件不匹配", 409)
            if policy.get(slot) == desired and not pending:
                if rollback:
                    json_write(self.directory / "model-rollback.json",
                               {**record, "applied": desired, "previous": policy.get(slot), "rolled_back": True})
                return {"models": self.model_status(), "slot": slot, "message": "该槽位已经指向所选模型"}
            replacement = edit_toml(old, "policy", {slot: desired})
            protected = immutable(self.config) if not self.backend.simulated else False
            stopped = self._stopped_transaction(journal, old) if pending else None
            with self.lock:
                require(not self.power_pending, "设备正在重启或关机", 409)
                if not stopped:
                    self._disable_native_speech()
                self.voice_enabled = False
                self._close_speech()
                if stopped:
                    self.play_mouth = False
                    self.manual_at, self.manual_velocity, self.last_velocity = 0., [0., 0., 0.], [0., 0., 0.]
                self._stop_audio()
                if not stopped:
                    self._release()
                self.maintenance = True
            try:
                if not stopped:
                    self._prepare_model_restart()
                require(self.config_bytes() == old, "配置在准备期间已改变，请重新读取", 409)
                if stopped:
                    require(self.backend.robot_stopped(), "运动服务状态已改变，请重新读取", 409)
                    # Return to the durable pre-stop snapshot while the original journal
                    # still covers both possible on-disk states, even on a second outage.
                    original = (self.directory / "model-before-apply.toml").read_bytes()
                    require(hashlib.sha256(original).hexdigest() == stopped["before_sha256"], "原配置备份已改变", 409)
                    if old != original:
                        write_config(self.config, original, protected)
                        old = original
                        policy = tomllib.loads(old.decode()).get("policy", {})
                        replacement = edit_toml(old, "policy", {slot: desired})
                if pending:
                    if stopped:
                        atomic_write(self.directory / "transaction.interrupted.json", journal.read_bytes())
                    else:
                        self._archive_interruption(journal)
                atomic_write(self.directory / "model-before-apply.toml", old)
                had_config = self.config.exists()
                # Reloading the same binding must not replace a useful rollback
                # with a record pointing from the model back to itself.
                undo = None if policy.get(slot) == desired else {
                    "slot": slot, "previous": policy.get(slot), "applied": desired,
                    "rolled_back": rollback, "training": self.training()[0]}
                json_write(journal, {"phase": "applying", "immutable": protected,
                                     "previously_present": had_config, "slot": slot,
                                     "before_sha256": hashlib.sha256(old).hexdigest(),
                                     "after_sha256": hashlib.sha256(replacement).hexdigest(),
                                     "rollback": undo})
                if stopped:
                    require(self.backend.robot_stopped(), "运动服务状态已改变，请重新读取", 409)
                try:
                    # Once systemd has stopped the old controller, it can no longer use this binding.
                    if not stopped:
                        self.backend.unit("stop", "robotd")
                    require(self.config_bytes() == old, "配置在停止服务期间已改变", 409)
                    write_config(self.config, replacement, protected)
                    loaded = self._start_model_service(slot, policy, desired)
                    require(self.config_bytes() == replacement, "应用期间配置已变化", 409)
                    if undo is not None:
                        json_write(self.directory / "model-rollback.json", undo)
                except Exception as error:
                    current = self.config_bytes()
                    require(current in (replacement, old), "配置已被其他程序修改，保留事务备份供恢复", 503)
                    if current != old:
                        self.backend.unit("stop", "robotd")
                        if had_config:
                            write_config(self.config, old, protected)
                        else:
                            self.config.unlink()
                    elif protected and not immutable(self.config):
                        subprocess.run(["chattr", "+i", "--", str(self.config)], check=True, capture_output=True)
                    self._start_model_service(slot, policy, policy.get(slot))
                    journal.unlink()
                    sync_directory(self.directory)
                    raise ApiError(f"模型应用失败，已恢复旧配置：{error}", 409) from error
                journal.unlink()
                sync_directory(self.directory)
            finally:
                with self.lock:
                    self.maintenance = journal.exists()
            message = "模型配置已保存。" + ("当前模式已加载所选文件。" if loaded else "当前模式尚未加载该槽位。")
            return {"models": self.model_status(), "slot": slot, "voice": self.voice_status(), "message": message}
        finally:
            self.file_lock.release()

    def _verify_model(self, slot, policy, desired):
        status = self.backend.rpc("robot.mode")
        mode = status.get("mode")
        require(not status.get("switching") and mode in ("walk", "roller", "rollers"), "正在等待运动服务报告当前模式", 503)
        rolling = mode in ("roller", "rollers")
        if policy.get("enabled", True) is False or (slot == "roller") != rolling:
            return False
        default = DEFAULT_MODELS[slot]
        expected = default if desired is None else (None if desired.lower() == "none" else Path(desired).name)
        health = self.backend.rpc("robot.health")
        if not self.backend.simulated:
            report = self.backend.rpc("robot.subscribe", {"hz": 1})
            require(not report.get("unavailable"), report.get("unavailable"), 409)
            require(report.get("walk" if slot == "roller" else slot) == expected, "robotd 返回的已加载模型与所选槽位不一致", 409)
        if health.get("degraded") is True:
            return False
        require(health.get("healthy") is True, health.get("reason") or "等待运动服务完成模型加载", 503)
        return expected is not None

    def delete_file(self, category, item_id):
        require(category in ("models", "audio") and isinstance(item_id, str) and re.fullmatch(r"[0-9a-f]{24}", item_id), "文件标识无效")
        with (config_lock(self.config) if category == "models" else nullcontext()), self.file_lock, self.lock:
            if category == "models":
                require(self._reconcile_model(writable=True),
                        "请先让鸭子停稳并卸力，刷新模型状态后重试删除。仍不一致时请重新应用正确模型", 409)
            require(not self.maintenance, "正在维护模型", 409)
            item = next((item for item in self.index[category] if item["id"] == item_id), None)
            if self.models_only and category == "models" and item is None:
                return {"models": self.model_status()}
            require(item is not None, "文件不存在", 404)
            if category == "models":
                status = next(item for item in self.model_status()["items"] if item["id"] == item_id)
                require(not status["in_use"] and not status["rollback_protected"], "在用或回退模型不可删除", 409)
            else:
                require(not self.playing or self.playing.get("id") != item_id, "播放中的文件不可删除", 409)
            replacement = {**self.index, category: [entry for entry in self.index[category] if entry["id"] != item_id]}
            if category == "models":
                paths = self._model_paths(item)
                self._check_model_paths(paths)
                staged = {}
                try:
                    for path in paths:
                        if path.is_file():
                            retired = path.parent / (".deleting" if path.parent.name == item_id else item_id + ".deleting")
                            path.replace(retired)
                            staged[path] = retired
                            sync_directory(path.parent)
                    # A lost file still consumes index quota. In-use and rollback
                    # bindings were checked above, even if all aliases disappeared.
                    self._store_index(replacement)
                except Exception:
                    for path, retired in staged.items():
                        retired.replace(path)
                        sync_directory(path.parent)
                    raise
                self.index = replacement
                for retired in staged.values():
                    retired.unlink()
                    if retired.parent.name == item_id:
                        retired.parent.rmdir()
            else:
                path = self._audio_path(item)
                self._store_index(replacement)
                self.index = replacement
                self._remove_audio_revision(path)
        return {category: self.model_status() if category == "models" else self.audio_status()}

    def _audio_path(self, item):
        item_id = item.get("id", "")
        filename = item.get("file", item_id + ".wav")
        require(isinstance(item_id, str) and re.fullmatch(r"[0-9a-f]{24}", item_id)
                and isinstance(filename, str) and re.fullmatch(item_id + r"(?:-[0-9a-f]{24})?\.wav", filename), "音频文件索引无效", 503)
        path = self.directory / "audio" / filename
        require(not path.is_symlink(), "音频文件不能是符号链接", 503)
        return path

    @staticmethod
    def _remove_audio_revision(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # The committed index is authoritative; an old unused file may be cleaned later.
            print("unused file cleanup failed", file=sys.stderr)

    def upload_audio(self, body):
        name, data = decode_upload(body, AUDIO_LIMIT, ".wav")
        info = wav_info(data)
        replace_id, tag = body.get("replace_id"), body.get("tag")
        require("replace_id" not in body or isinstance(replace_id, str) and re.fullmatch(r"[0-9a-f]{24}", replace_id), "音频替换标识无效")
        require("tag" not in body or isinstance(tag, str) and tag in TAGS, "未知内置叫声")
        require(not ("replace_id" in body and "tag" in body), "只能选择一个替换目标")
        with self.file_lock, self.lock:
            old = self.index.get("audio_overrides", {}).get(tag) if tag else next((item for item in self.index["audio"] if item["id"] == replace_id), None)
            require(not replace_id or old is not None, "要替换的音频已不存在", 404)
            require(shutil.disk_usage(self.directory).free > len(data) * 2 + 64 * 1024 * 1024, "板端可用存储不足", 409)
            item_id = old["id"] if old else secrets.token_hex(12)
            item = {"id": item_id, "name": name, "bytes": len(data), **info,
                    "file": item_id + "-" + secrets.token_hex(12) + ".wav"}
            replacement = dict(self.index)
            if tag:
                replacement["audio_overrides"] = {**self.index.get("audio_overrides", {}), tag: item}
            else:
                replacement["audio"] = [item if entry["id"] == replace_id else entry for entry in self.index["audio"]]
                if not replace_id:
                    replacement["audio"].append(item)
            path = self._audio_path(item)
            old_path = self._audio_path(old) if old else None
            atomic_write(path, data)
            try:
                self._store_index(replacement)
            except Exception:
                self._remove_audio_revision(path)
                raise
            self.index = replacement
            if old_path:
                self._remove_audio_revision(old_path)
        return {"item": item, "audio": self.audio_status()}

    def restore_audio(self, tag):
        require(tag in TAGS, "未知内置叫声")
        with self.file_lock, self.lock:
            overrides = dict(self.index.get("audio_overrides", {}))
            old = overrides.pop(tag, None)
            old_path = self._audio_path(old) if old else None
            replacement = {**self.index, "audio_overrides": overrides}
            self._store_index(replacement)
            self.index = replacement
            if old_path:
                self._remove_audio_revision(old_path)
        return {"audio": self.audio_status()}

    def play_audio(self, body):
        with self.file_lock:
            return self._play_audio(body)

    def _play_audio(self, body):
        mouth = boolean(body.get("mouth", False), "mouth")
        require(("tag" in body) != ("id" in body), "请选择一个播放目标")
        if "tag" in body:
            require(body["tag"] in TAGS, "未知内置叫声")
            override = self.index.get("audio_overrides", {}).get(body["tag"])
            if override:
                path = self._audio_path(override)
                item = {"tag": body["tag"], "name": override["name"]}
            else:
                bank = Path(self.config_data().get("audio", {}).get("bank", "/var/lib/robot/sounds")).resolve()
                files = sorted(path for path in (bank / body["tag"]).glob("*.wav") if path.resolve().is_relative_to(bank))
                require(files or self.backend.simulated, "叫声音库未生成，请运行配套安装脚本", 503)
                path = secrets.choice(files) if files else None
                item = {"tag": body["tag"], "name": body["tag"]}
        else:
            stored = next((item for item in self.index["audio"] if item["id"] == body.get("id")), None)
            require(stored is not None, "音频不存在", 404)
            path = self._audio_path(stored)
            item = {"id": stored["id"], "name": stored["name"]}
        data = path.read_bytes() if path else None
        duration = wav_info(data)["duration_s"] if data else 1.
        envelope = wav_mouth_envelope(data) if mouth and data else []
        with self.lock:
            require(not self.power_pending, "设备正在重启或关机", 409)
            require(not self.maintenance, "正在维护模型", 409)
            self._stop_audio()
            self._close_speech()
            # Cancel only voice-owned motion; joystick motion retains ownership.
            if time.monotonic() - self.manual_at >= .5 and any(self.last_velocity):
                self.backend.rpc("robot.stop")
                self.last_velocity = [0., 0., 0.]
            started = time.monotonic()
            if not self.backend.simulated:
                device = self.config_data().get("audio", {}).get("device", "plughw:CARD=microducki2s3,DEV=0")
                try:
                    # Open before returning: replacement cannot change a playing revision.
                    with path.open("rb") as audio_file:
                        self.player = subprocess.Popen(["aplay", "-q", "-D", device], stdin=audio_file,
                                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    time.sleep(.05)
                    if self.player.poll() is not None and self.player.returncode:
                        self.player.communicate(timeout=1)
                        self.player = None
                        raise ApiError("扬声器播放失败，设备可能被其他程序占用", 409)
                except OSError as error:
                    raise ApiError("无法启动aplay，请安装alsa-utils", 503) from error
            self.playing, self.play_mouth, self.play_until = item, mouth, started + duration
            self.play_started, self.play_envelope = started, envelope
            self.player_error = None
            return {"audio": self.audio_status(), "voice": self.voice_status()}

    def _stop_audio(self):
        had_mouth = self.playing and self.play_mouth
        if self.player:
            if self.player.poll() is None:
                self.player.terminate()
                try:
                    self.player.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.player.kill()
                    self.player.wait(timeout=2)
            self.player.communicate(timeout=1)
            self.player = None
        self.playing, self.play_mouth = None, False
        self.play_envelope = []
        self.audio_resume_at = time.monotonic() + .7
        if had_mouth:
            self.backend.rpc("robot.mouth", {"open": 0.})

    def _audio_tick(self, now):
        if not self.playing:
            return
        done = self.player.poll() is not None if self.player else now >= self.play_until
        if done or now > self.play_until + 2:
            if self.player and self.player.poll() not in (0, None):
                self.player_error = "扬声器播放失败，设备可能被其他程序占用"
            self._stop_audio()
        elif self.play_mouth:
            position = int(max(0., now - self.play_started) / MOUTH_FRAME_SECONDS)
            opening = self.play_envelope[position] if position < len(self.play_envelope) else 0.
            self.backend.rpc("robot.mouth", {"open": opening})

    def system_power(self, body):
        action = body.get("action")
        require(action in ("reboot", "shutdown", "confirm_idle"), "电源操作无效")
        with self.file_lock, self.lock:
            require(not self.maintenance, "模型正在维护，请等待完成", 409)
            if action == "confirm_idle":
                require(self.power_pending and self.power_check_after is not None
                        and time.monotonic() >= self.power_check_after, "请等待电源操作完成后再检查", 409)
                health = self.backend.rpc("robot.health")
                board = health.get("power_board")
                require(health.get("healthy") is True and health.get("torque_off") is True,
                        "请先确认设备正常并卸力", 409)
                if board is not None:
                    require(board.get("connected") is True and all(board.get(key) is False for key in
                            ("shutdown_requested", "shutdown_pending", "shutdown_acknowledged")), "电源板状态未确认", 409)
                require(self.backend.rpc("robot.safeToRestart").get("safe") is True
                        and self.backend.rpc("system.info", service="configd").get("reboot_pending") is False
                        and self.backend.power_idle(), "尚不能确认电源操作已结束，请保持卸力", 409)
                self.power_pending = self.power_check_after = None
                return {"accepted": True, "action": action, "control": self.control_status()}
            require(not self.power_pending, "设备正在重启或关机，请勿重复操作", 409)
            self.power_pending = action
            self.power_check_after = None
            self.voice_enabled = False
            self.manual_at, self.manual_velocity, self.voice_velocity = 0., [0., 0., 0.], [0., 0., 0.]
            self.last_velocity, self.stop_latched = [0., 0., 0.], True
            submitted = False
            try:
                try:
                    self._close_speech()
                    self._stop_audio()
                    self._disable_native_speech()
                finally:
                    self.backend.rpc("robot.stop")
                submitted = True
                if action == "reboot":
                    self.backend.rpc("system.reboot", service="configd")
                else:
                    self.backend.rpc("robot.shutdown")
            except Exception as error:
                # A missing response may follow an accepted request; never resume into a pending reboot.
                if not submitted or isinstance(error, ApiError) and error.status == 409:
                    self.power_pending = None
                else:
                    self.power_check_after = time.monotonic() + 15
                raise
            if action == "reboot":
                # configd acknowledges before logind can refuse a delayed reboot.
                self.power_check_after = time.monotonic() + 15
            return {"accepted": True, "action": action, "control": self.control_status(), "voice": self.voice_status()}

    def set_detection(self, enabled):
        boolean(enabled, "enabled")
        with config_lock(self.config), self.file_lock:
            require(not self.power_pending, "设备正在重启或关机", 409)
            require(not self.maintenance, "模型正在维护", 409)
            old = self.config_bytes()
            replacement = edit_toml(old, "detect", {"enabled": enabled})
            atomic_write(self.config, replacement, new_mode=0o644)
            try:
                self.backend.unit("restart", "mediad")
            except ApiError:
                atomic_write(self.config, old, new_mode=0o644)
                self.backend.unit("restart", "mediad")
                raise
        return {"detection": self.detection_status()}


class Handler(BaseHTTPRequestHandler):
    server_version = "DuckCompanion/1"

    def log_message(self, format, *args):
        # Requests contain neither bodies nor credentials in logs.
        return

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_DELETE(self):
        self.dispatch()

    def dispatch(self):
        self.connection.settimeout(30)
        app = self.server.app
        path = urlsplit(self.path).path
        try:
            session_request = path == "/api/session" and self.command == "POST"
            # Reject unauthenticated uploads before allocating/decoding their bodies.
            session = None if session_request else app.authorized(self.headers.get("Authorization"))
            body = {}
            require(not self.headers.get("Transfer-Encoding"), "不支持分块请求")
            if self.command == "POST":
                require(self.headers.get_content_type() == "application/json", "请使用application/json", 415)
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                except ValueError as error:
                    raise ApiError("Content-Length无效") from error
                require(0 <= size <= (1024 if session_request else BODY_LIMIT), "请求体过大", 413)
                try:
                    body = json.loads(self.rfile.read(size), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                except (ValueError, UnicodeDecodeError) as error:
                    raise ApiError("无效JSON请求") from error
                require(isinstance(body, dict), "请求必须是JSON对象")
            if session_request:
                result = app.authenticate(body, self.client_address[0])
            else:
                result = self.route(app, path, body, session)
            self.reply(200, {"ok": True, **result})
        except ApiError as error:
            self.reply(error.status, {"ok": False, "error": str(error)})
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"request failed: {type(error).__name__}", file=sys.stderr)
            self.reply(503, {"ok": False, "error": "板端操作失败，请检查服务日志"})

    def route(self, app, path, body, session):
        method = self.command
        if method == "GET":
            if path == "/api/status":
                return app.status()
            if path == "/api/models":
                return app.model_status(with_loaded=True)
            if path == "/api/audio":
                return app.audio_status()
            if path == "/api/detection":
                return app.detection_status()
        if method == "POST":
            if path == "/api/system/power":
                return app.system_power(body)
            if path == "/api/control":
                return app.control(body, session)
            if path == "/api/voice":
                return app.set_voice(body.get("enabled"))
            if path == "/api/models":
                return app.upload_model(body)
            if path == "/api/models/apply":
                return app.apply_model(body)
            if path == "/api/audio":
                return app.upload_audio(body)
            if path == "/api/audio/play":
                return app.play_audio(body)
            if path == "/api/audio/stop":
                with app.lock:
                    app._stop_audio()
                return {"audio": app.audio_status()}
            if path == "/api/detection":
                return app.set_detection(body.get("enabled"))
        if method == "DELETE":
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[:3] == ["api", "audio", "overrides"]:
                return app.restore_audio(parts[3])
            if len(parts) == 3 and parts[0] == "api" and parts[1] in ("models", "audio"):
                return app.delete_file(parts[1], parts[2])
        raise ApiError("接口不存在", 404)

    def reply(self, status, result):
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler):
        self.request_slots = threading.BoundedSemaphore(8)
        super().__init__(address, handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(30)
        return connection, address

    def process_request(self, request, address):
        if not self.request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.request_slots.release()


def control_rpc(app, line):
    """The only operation exposed to mediad; tokens/sequence match the HTTP path."""
    request_id = None
    try:
        try:
            request = json.loads(line, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, UnicodeDecodeError):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "无效JSON请求"}}
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "无效JSON-RPC请求"}}
        candidate_id = request.get("id")
        if not isinstance(candidate_id, (str, int)) or isinstance(candidate_id, bool):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "控制请求必须有字符串或整数id"}}
        request_id = candidate_id
        if request.get("method") != "app.control":
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "只允许app.control"}}
        params = request.get("params")
        require(isinstance(params, dict) and set(params) == {"token", "command"}, "app.control参数必须为token和command")
        token = params["token"]
        require(isinstance(token, str) and len(token) <= 256, "会话令牌无效", 401)
        session = app.authorized("Bearer " + token)
        command = params["command"]
        require(isinstance(command, dict) and "seq" in command, "控制命令必须包含seq")
        return {"jsonrpc": "2.0", "id": request_id, "result": {"ok": True, **app.control(command, session)}}
    except ApiError as error:
        code = {400: -32602, 401: -32001, 409: -32009, 503: -32003}.get(error.status, -32000)
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": str(error)}}
    except (OSError, ValueError, KeyError, TypeError):
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "板端控制操作失败"}}


class UnixControlHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(2)
        try:
            while True:
                line = self.rfile.readline(65537)
                if not line:
                    return
                if len(line) > 65536 or not line.endswith(b"\n"):
                    response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "控制消息须为64KiB以内的NDJSON行"}}
                    self.wfile.write(json.dumps(response).encode() + b"\n")
                    return
                result = control_rpc(self.server.app, line)
                self.wfile.write(json.dumps(result, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                self.wfile.flush()
        except (OSError, TimeoutError):
            return


class UnixControlServer(socketserver.ThreadingMixIn, getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, path, app, group="robot"):
        require(os.name == "posix" and hasattr(socket, "AF_UNIX"), "控制socket需要Linux/Unix", 503)
        self.path, self.app = Path(path), app
        self.request_slots = threading.BoundedSemaphore(8)
        self.path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        if group is not None:
            import grp
            group_id = grp.getgrnam(group).gr_gid
            os.chown(self.path.parent, 0, group_id)
            self.path.parent.chmod(0o750)
        if self.path.exists() or self.path.is_symlink():
            require(stat.S_ISSOCK(self.path.lstat().st_mode), "拒绝替换非socket控制路径", 503)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(.2)
                try:
                    probe.connect(str(self.path))
                except (ConnectionRefusedError, FileNotFoundError):
                    self.path.unlink(missing_ok=True)
                else:
                    raise ApiError("控制socket已有服务监听", 503)
        super().__init__(str(self.path), UnixControlHandler)
        self.path.chmod(0o660)
        if group is not None:
            os.chown(self.path, 0, group_id)
        self.socket_inode = self.path.stat().st_ino

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(2)
        return connection, address

    def process_request(self, request, address):
        if not self.request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            self.request_slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.request_slots.release()

    def server_close(self):
        super().server_close()
        if self.path.exists() and self.path.stat().st_ino == getattr(self, "socket_inode", None):
            self.path.unlink()


def model_request(operation, body, directory=WEB_MODELS, config=BOARD_CONFIG, backend=None):
    require(isinstance(body, dict), "请求需要 JSON 对象")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Every HTTP request gets a fresh process. Lock before loading its index to
    # avoid replacing another process's just-committed upload or deletion.
    with model_lock(directory / ".library.lock"):
        app = Application(directory, config, Path("/"), backend, models_only=True)
        if operation in ("list", "upload"):
            with config_lock(config):
                if operation == "list":
                    app._reconcile_model()
                    return app.model_status(with_loaded=True)
                # Upload only stages a validated file. It never starts robotd or
                # changes the binding, even when a prior load is unresolved.
                app._reconcile_model(writable=True)
                return app.upload_model(body)
        if operation == "apply":
            return app.apply_model(body)
        if operation == "delete":
            return app.delete_file("models", body.get("id"))
        raise ApiError("未知模型操作")


def run_model_request(operation, directory, config, backend):
    try:
        raw = sys.stdin.buffer.read(BODY_LIMIT + 1)
        require(len(raw) <= BODY_LIMIT, "请求过大", 413)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise ApiError("请求需要有效的 JSON 对象") from error
        result = model_request(operation, body, directory, config, backend)
        response = {"status": 200, "body": {"ok": True, **result}}
    except ApiError as error:
        response = {"status": error.status, "body": {"ok": False, "error": str(error)}}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"model request failed: {error}", file=sys.stderr)
        response = {"status": 503, "body": {"ok": False, "error": "板端模型操作失败，请检查 configd 日志"}}
    print(json.dumps(response, allow_nan=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--model-request", choices=("list", "upload", "apply", "delete"))
    parser.add_argument("--data", type=Path)
    parser.add_argument("--config", type=Path, default=BOARD_CONFIG)
    parser.add_argument("--speech-dir", type=Path, default=Path("/home/radxa/microduck-speech/current"))
    parser.add_argument("--control-socket", type=Path, default=Path("/run/duck-app/control.sock"))
    parser.add_argument("--simulate", action="store_true", help="显式演示模式；不连接硬件")
    args = parser.parse_args()
    args.data = args.data or (WEB_MODELS if args.model_request else COMPANION_DATA)
    if args.simulate:
        require(args.data.resolve() not in (WEB_MODELS, COMPANION_DATA) and args.config.resolve() != BOARD_CONFIG,
                "演示须指定独立--data和--config")
    if args.model_request:
        run_model_request(args.model_request, args.data.resolve(), args.config.resolve(), SimBackend() if args.simulate else None)
        return
    app = Application(args.data.resolve(), args.config.resolve(), args.speech_dir, SimBackend() if args.simulate else None)
    server = Server((args.host, args.port), Handler)
    server.app = app
    control_server = None if args.simulate else UnixControlServer(args.control_socket, app)
    if control_server:
        threading.Thread(target=control_server.serve_forever, kwargs={"poll_interval": .2}, daemon=True).start()
    app.start()
    print(f"duck-app {'SIMULATION' if args.simulate else 'REAL'} listening on {args.host}:{args.port}", flush=True)
    def terminate(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, terminate)
    try:
        server.serve_forever(poll_interval=.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if control_server:
            control_server.shutdown()
            control_server.server_close()
        app.close()


if __name__ == "__main__":
    main()
