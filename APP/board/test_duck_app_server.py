"""No robot sockets, microphone, playback process, or system service operations."""
import base64
import hashlib
import importlib.util
import io
import http.client
import json
import os
import socket
import subprocess
from pathlib import Path
import sys
import stat
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import wave

sys.path.insert(0, str(Path(__file__).parent))
import duck_app_server as appmod


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def pb(field, value):
    if isinstance(value, int):
        return varint(field * 8) + varint(value)
    return varint(field * 8 + 2) + varint(len(value)) + value


def model(obs=61, actions=14, external=False):
    def value(name, size):
        shape = pb(1, pb(1, 1)) + pb(1, pb(1, size))
        return pb(1, name) + pb(2, pb(1, pb(1, 1) + pb(2, shape)))
    graph = pb(11, value(b"obs", obs)) + pb(12, value(b"actions", actions))
    if external:
        graph += pb(5, pb(14, 1))
    return pb(1, 8) + pb(7, graph)


def wav():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\x00\x00" * 1600)
    return output.getvalue()


def volume_wav(width=2, channels=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(channels)
        stream.setsampwidth(width)
        stream.setframerate(8000)
        for level in (0., .06, .12, 0.):
            amplitude = int(level * 2 ** (width * 8 - 1))
            frame = b"".join((amplitude * (-1 if channel else 1) + (128 if width == 1 else 0))
                             .to_bytes(width, "little", signed=width != 1) for channel in range(channels))
            stream.writeframes(frame * 640)
    return output.getvalue()


class AppTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = self.root / "robotd.toml"
        self.config.write_text('# preserve\n[policy]\ngain = 5\nwalk = "/old/walk.onnx"\n[detect]\nenabled = false\nhz = 2.0\n', encoding="utf-8")
        self.backend = appmod.SimBackend()
        self.app = appmod.Application(self.root / "data", self.config, self.root / "speech", self.backend)

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def upload(self, slot="walk", data=None, name="walking.onnx"):
        return self.app.upload_model({"slot": slot, "name": name,
                                      "data_base64": base64.b64encode(data or model()).decode()})["item"]

    def stored(self, slot="walk", name="walking.onnx", directory=None):
        """Seed an existing library without restarting the controller."""
        root = directory or self.app.directory
        path = root / "models" / slot / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(model())
        item = {"slot": slot, "name": name, "id": appmod.secrets.token_hex(12), "layout": "slot",
                "bytes": len(model()), "contract": {"training": "old"}, "sha256": "0" * 64}
        if directory is None:
            self.app.index["models"].append(item)
            self.app._store_index(self.app.index)
        else:
            appmod.json_write(root / "index.json", {"models": [item], "audio": []})
        return item

    def legacy_model(self, name="旧步行 v2.14.onnx"):
        # A real pre-filename library has no layout marker in its index entry.
        data = model()
        item = {"id": "c" * 24, "name": name, "slot": "walk", "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "contract": {"obs": 61, "actions": 14, "training": "a" * 64}}
        old_path = self.app.directory / "models" / (item["id"] + ".onnx")
        old_path.write_bytes(data)
        self.app.index["models"].append(item)
        appmod.json_write(self.app.directory / "index.json", self.app.index)
        return item, old_path

    def test_auth_uses_local_pin_and_expires(self):
        with self.assertRaises(appmod.ApiError):
            self.app.authenticate({"pin": "123456"}, "peer")
        reply = self.app.authenticate({"pin": "000000"}, "peer")
        self.app.authorized("Bearer " + reply["token"])
        self.assertIn(("system.pairingPin", {}), self.backend.calls)
        self.app.sessions[reply["token"]] = 0
        with self.assertRaises(appmod.ApiError):
            self.app.authorized("Bearer " + reply["token"])

    def test_pin_guess_rate_is_limited(self):
        for _ in range(5):
            with self.assertRaises(appmod.ApiError):
                self.app.authenticate({"pin": "123456"}, "peer")
        with self.assertRaises(appmod.ApiError) as error:
            self.app.authenticate({"pin": "000000"}, "peer")
        self.assertEqual(error.exception.status, 429)

    def test_manual_expires_without_client_or_voice(self):
        self.app.control({"kind": "manual", "vx": .15})
        now = self.app.manual_at
        self.app.tick(now + .1)
        self.assertEqual(self.backend.velocity, [.15, 0., 0.])
        self.app.tick(now + .51)
        self.assertEqual(self.backend.velocity, [0., 0., 0.])

    def test_stop_latches_while_joystick_is_held_until_center(self):
        self.app.control({"kind": "manual", "vx": .15})
        self.app.control({"kind": "stop"})
        self.app.control({"kind": "manual", "vx": .15})
        self.app.tick()
        self.assertTrue(self.app.stop_latched)
        self.assertEqual(self.backend.velocity, [0., 0., 0.])
        self.app.control({"kind": "release"})
        self.assertFalse(self.app.stop_latched)
        self.app.control({"kind": "manual", "vx": -.1})
        self.app.tick()
        self.assertEqual(self.backend.velocity, [-.1, 0., 0.])

    def test_release_does_not_change_head_or_voice_enabled(self):
        self.app.set_voice(True)
        self.app.control({"kind": "head", "head": {"head_yaw": .3}})
        self.backend.calls.clear()
        self.app.control({"kind": "release"})
        self.assertTrue(self.app.voice_enabled)
        self.assertEqual(self.backend.calls, [("robot.stop", {})])

    def test_mode_switch_stops_and_clears_manual_input_before_request(self):
        self.app.control({"kind": "manual", "vx": .15})
        self.app.tick()
        self.backend.calls.clear()
        result = self.app.control({"kind": "mode", "mode": "roller"})
        self.assertEqual(self.backend.calls, [("robot.stop", {}), ("robot.setMode", {"mode": "roller"})])
        self.assertEqual(result["mode_switch"], {"accepted": True, "target": "roller"})
        self.assertEqual(self.app.status()["mode"], {"switching": True}, "accepted marks pending but must not publish unconfirmed mode")
        self.app.tick()
        self.assertEqual(self.backend.velocity, [0., 0., 0.])
        self.assertEqual(self.app.manual_velocity, [0., 0., 0.])

    def test_mode_switch_validates_target_voice_and_refusal(self):
        for target in ("rollers", "invalid", None):
            with self.assertRaises(appmod.ApiError):
                self.app.control({"kind": "mode", "mode": target})
        self.assertEqual(self.backend.calls, [])
        self.app.voice_enabled = True
        with self.assertRaisesRegex(appmod.ApiError, "关闭板载语音"):
            self.app.control({"kind": "mode", "mode": "roller"})
        self.app.voice_enabled = False
        rpc = self.backend.rpc
        with patch.object(self.backend, "rpc", side_effect=lambda method, params=None: {"accepted": False, "reason": "model missing"} if method == "robot.setMode" else rpc(method, params)):
            with self.assertRaisesRegex(appmod.ApiError, "model missing"):
                self.app.control({"kind": "mode", "mode": "roller"})
        self.assertEqual(self.app.status()["mode"], {})

    def test_an_old_poll_cannot_finish_a_new_mode_retry(self):
        rpc = self.backend.rpc

        def racing_rpc(method, params=None, service="robotd"):
            if method == "robot.mode":
                self.app.control({"kind": "mode", "mode": "roller"})
                return {"mode": "walk", "switching": False}
            if method == "net.status":
                self.app.shutdown.set()
            return rpc(method, params, service)

        with patch.object(self.backend, "rpc", side_effect=racing_rpc):
            self.app.telemetry_loop()
        self.assertEqual(self.app.status()["mode"], {"switching": True})
        self.assertEqual(self.backend.mode, "roller")

    def test_control_rejects_nan_paths_and_unknown_actions(self):
        for command in ({"kind": "manual", "vx": float("nan")}, {"kind": "manual", "vx": True},
                        {"kind": "action", "action": "../../init"}, {"kind": "reboot"},
                        {"kind": "head", "head": {"servo": 15}}):
            with self.subTest(command=command), self.assertRaises(appmod.ApiError):
                self.app.control(command)
        self.assertFalse(self.backend.calls)

    def test_enable_preserves_protection_and_init_uses_existing_init(self):
        self.app.control({"kind": "enable"})
        enable = next(params for method, params in self.backend.calls if method == "robot.enable")
        self.assertTrue(enable["stand_up"])
        self.assertFalse(enable["ignore_protection"])
        self.backend.calls.clear()
        self.app.control({"kind": "init"})
        self.assertIn(("robot.init", {}), self.backend.calls)
        self.assertFalse(any(method == "robot.enable" for method, _ in self.backend.calls))

    def test_atomic_config_replacement_preserves_read_permissions(self):
        self.config.chmod(0o644)
        expected = stat.S_IMODE(self.config.stat().st_mode)
        original_chmod = os.chmod
        with patch("duck_app_server.os.chmod", wraps=original_chmod) as chmod:
            appmod.atomic_write(self.config, b"[detect]\nenabled = true\n", new_mode=0o644)
        self.assertEqual(chmod.call_args.args[1], expected)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), expected)
        new_config = self.root / "new.toml"
        with patch("duck_app_server.os.chmod", wraps=original_chmod) as chmod:
            appmod.atomic_write(new_config, b"", new_mode=0o644)
        self.assertEqual(chmod.call_args.args[1], 0o644)

    def test_out_of_order_manual_does_not_override_release(self):
        self.app.control({"kind": "manual", "vx": .15, "seq": 1}, "session")
        self.app.control({"kind": "release", "seq": 3}, "session")
        with self.assertRaisesRegex(appmod.ApiError, "旧的控制包"):
            self.app.control({"kind": "manual", "vx": .15, "seq": 2}, "session")
        self.app.tick()
        self.assertEqual(self.backend.velocity, [0., 0., 0.])

    def test_upload_rejects_wrong_dimensions_and_bad_names_before_control(self):
        for data in (model(obs=60), model(actions=15), b"bad", model()[:-1]):
            with self.subTest(data=data), self.assertRaises(appmod.ApiError):
                self.upload(data=data)
        with self.assertRaises(appmod.ApiError):
            self.upload(name="../../bad.onnx")
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.app.index["models"])

    def test_upload_uses_actual_widths_and_ignores_cached_declarations(self):
        data = model().replace(b"obs", b"xyz").replace(b"\x08\x01\x12", b"\x08\x0a\x12")
        result = self.app.upload_model({"slot": "walk", "name": "任意模型.onnx",
            "data_base64": base64.b64encode(data).decode(),
            "contract": {"obs": 51, "actions": 15, "training": "obsolete"}})
        self.assertEqual(self.app._model_source(result["item"]).read_bytes(), data)
        self.assertTrue(result["models"]["items"][0]["in_use"])
        self.assertEqual(self.app.config_data()["policy"]["gain"], 5)
        self.assertEqual([p["verb"] for op, p in self.backend.calls if op == "unit"], ["stop", "start"])

    def test_app_can_apply_and_roll_back_with_false_or_missing_torque_telemetry(self):
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"roller": "/old/roller_v1.0.onnx"}))
        original = self.config.read_bytes()
        rpc = self.backend.rpc
        for slot, health in (("roller", {"torque_off": False}), ("walk", {})):
            with self.subTest(slot=slot):
                def no_feedback(method, params=None, service="robotd"):
                    if method == "robot.health":
                        return {"healthy": True, **health}
                    return rpc(method, params, service)

                body = {"slot": slot, "name": f"{slot}_v2.1.onnx", "data_base64": base64.b64encode(model()).decode(),
                        "contract": {"obs": 61, "actions": 14}}
                with patch.object(self.backend, "rpc", side_effect=no_feedback):
                    data = self.root / "web"
                    item = appmod.model_request("upload", body, data, self.config, self.backend)["item"]
                    result = appmod.model_request("apply", {"slot": slot, "id": item["id"]}, data, self.config, self.backend)
                    self.assertEqual(Path(result["models"]["slots"][slot]["path"]).name, body["name"])
                    self.assertEqual(tomllib.loads(self.config.read_text())["policy"][slot], str(data / "models" / slot / body["name"]))
                    self.assertEqual(self.backend.mode, "walk")
                    appmod.model_request("apply", {"rollback": True}, data, self.config, self.backend)
                    self.assertEqual(self.config.read_bytes(), original)

    def test_failed_apply_on_default_configuration_restores_absent_file(self):
        self.config.unlink()
        item = self.stored()
        with patch.object(self.app, "_verify_model", side_effect=[appmod.ApiError("unavailable", 409), True]):
            with self.assertRaisesRegex(appmod.ApiError, "已恢复旧配置"):
                self.app.apply_model({"slot": "walk", "id": item["id"]})
        self.assertFalse(self.config.exists())
        self.assertTrue(self.backend.torque_off)
        self.assertFalse(self.app.maintenance)

    def test_apply_restart_and_rollback_preserve_tuning_and_never_enable(self):
        item = self.stored()
        original = self.config.read_bytes()
        self.app.apply_model({"slot": "walk", "id": item["id"]})
        configured = tomllib.loads(self.config.read_text())
        self.assertEqual(configured["policy"]["gain"], 5)
        self.assertEqual(Path(configured["policy"]["walk"]), self.app.directory / "models/walk/walking.onnx")
        self.assertTrue(self.app.model_status()["items"][0]["in_use"])
        with self.assertRaises(appmod.ApiError):
            self.app.delete_file("models", item["id"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(self.backend.torque_off)
        self.assertFalse(self.app.voice_enabled)
        self.assertFalse(any(name in ("robot.enable", "robot.init") for name, _ in self.backend.calls))
        self.assertTrue(self.app.model_status()["items"][0]["rollback_protected"])

    def test_failed_model_start_recovers_old_config(self):
        item = self.stored()
        original = self.config.read_bytes()
        unit = self.backend.unit
        def fail_new_start(verb, name):
            unit(verb, name)
            if verb == "start" and self.config.read_bytes() != original:
                raise appmod.ApiError("robotd start 失败", 503)
        with patch.object(self.backend, "unit", side_effect=fail_new_start):
            with self.assertRaisesRegex(appmod.ApiError, "已恢复旧配置.*robotd start 失败"):
                self.app.apply_model({"slot": "walk", "id": item["id"]})
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.app.maintenance)
        starts = [params for method, params in self.backend.calls if method == "unit" and params["verb"] == "start"]
        self.assertEqual(len(starts), 2)

    def test_same_name_replaces_in_place_and_restarts_even_when_path_matches(self):
        first = self.upload()
        path = self.app._model_source(first)
        self.assertEqual(path, self.app.directory / "models/walk/walking.onnx")
        before = self.config.read_bytes()
        self.backend.calls.clear()
        data = model() + pb(2, b"new")
        second = self.upload(data=data)
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.app.index["models"], [second])
        self.assertEqual(list((self.app.directory / "models").rglob("*.onnx")), [path])
        self.assertEqual([p["verb"] for op, p in self.backend.calls if op == "unit"], ["stop", "start"])
        self.app.apply_model(second)
        self.assertEqual(sum(op == "unit" for op, _ in self.backend.calls), 2)
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.app.config_data()["policy"]["walk"], "/old/walk.onnx")

    def test_failed_same_name_restart_restores_bytes_index_and_config(self):
        item = self.upload()
        before = self.config.read_bytes()
        with patch.object(self.app, "_verify_model", side_effect=[appmod.ApiError("invalid ONNX", 409), True]):
            with self.assertRaisesRegex(appmod.ApiError, "已恢复"):
                self.upload(data=model() + pb(2, b"new"))
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.app._model_source(item).read_bytes(), model())
        self.assertEqual(self.app._load_index()["models"], [item])
        self.assertFalse(self.app.maintenance)

    def test_upload_consolidates_old_duplicates_only_in_selected_slot(self):
        first = self.stored(name="v2.onnx")
        other = self.stored("stand", "v2.onnx")
        variant = {**first, "id": "f" * 24, "layout": "variant"}
        self.app.index["models"].append(variant)
        old_path = self.app.directory / "models" / variant["id"] / variant["name"]
        old_path.parent.mkdir()
        old_path.write_bytes(model() + pb(2, b"old variant"))
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(old_path)}))
        updated = model() + pb(2, b"new upload")
        item = self.upload(name="v2.onnx", data=updated)
        self.assertEqual(item["id"], variant["id"])
        self.assertEqual(len(self.app._load_index()["models"]), 2)
        path = self.app.directory / "models/walk/v2.onnx"
        self.assertEqual(self.app.config_data()["policy"]["walk"], str(path))
        self.assertEqual(path.read_bytes(), updated)
        self.assertEqual(self.app._model_source(other).read_bytes(), model())
        self.assertTrue(self.app.model_status()["rollback_available"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(path.read_bytes(), old_path.read_bytes())

    def test_missing_bound_alias_is_replaced_with_original_name(self):
        item, path = self.legacy_model()
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(path)}))
        path.unlink()
        with self.assertRaises(appmod.ApiError):
            self.app.delete_file("models", item["id"])
        uploaded = self.upload(name=item["name"])
        self.assertEqual(uploaded["id"], item["id"])
        self.assertEqual(Path(self.app.config_data()["policy"]["walk"]), self.app.directory / "models/walk" / item["name"])
        self.assertEqual(self.app._model_source(uploaded).read_bytes(), model())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux board uses flock")
    def test_ota_lock_prevents_writes_before_service_stop(self):
        self.config.with_name("updater.toml").write_text(f'state_dir = "{self.root}"\n')
        item = self.stored()
        with appmod.model_lock(self.root / "update.lock"):
            for operation in (lambda: self.app.apply_model(item), lambda: self.app.set_detection(True),
                              lambda: self.app.delete_file("models", item["id"])):
                with self.assertRaises(appmod.ApiError) as error:
                    operation()
                self.assertEqual(error.exception.status, 409)
        self.assertFalse(self.backend.calls)
        self.app.apply_model(item)

    def test_corrupt_staged_model_never_stops_robotd(self):
        item = self.stored()
        (self.app.directory / "models" / "walk" / item["name"]).write_bytes(b"tampered")
        self.backend.calls.clear()
        with self.assertRaises(appmod.ApiError):
            self.app.apply_model({"slot": "walk", "id": item["id"]})
        self.assertFalse(self.backend.calls)

    def test_slot_and_original_filename_identify_versions_and_rollback(self):
        filename = "步行 walk_V2.14.3.ONNX"
        first_data, second_data = model(), model() + pb(2, b"producer B")
        first = self.upload(data=first_data, name=filename)
        self.assertEqual(self.upload(data=first_data, name=filename)["id"], first["id"])
        next_name = "步行 walk_V2.15.ONNX"
        second = self.upload(data=second_data, name=next_name)
        self.assertNotEqual(first["id"], second["id"])
        library = self.app.directory / "models"
        first_path, second_path = library / "walk" / filename, library / "walk" / next_name
        self.assertEqual(first_path.read_bytes(), first_data)
        self.assertEqual(second_path.read_bytes(), second_data)
        self.assertEqual([item["name"] for item in self.app.model_status()["items"]], [filename, next_name])
        self.app.apply_model({"slot": "walk", "id": first["id"]})
        self.assertEqual(self.app.model_status()["slots"]["walk"], {"id": first["id"], "path": str(first_path)})
        self.app.apply_model({"slot": "walk", "id": second["id"]})
        status = self.app.model_status()
        self.assertEqual(status["slots"]["walk"], {"id": second["id"], "path": str(second_path)})
        self.assertTrue(status["items"][0]["rollback_protected"])
        self.assertFalse(status["items"][0]["in_use"])
        with self.assertRaisesRegex(appmod.ApiError, "回退模型"):
            self.app.delete_file("models", first["id"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.app.config_data()["policy"]["walk"], str(first_path))
        self.assertEqual(self.app.model_status()["slots"]["walk"]["id"], first["id"])

    def test_active_flat_model_keeps_working_until_explicit_reapply_without_upload(self):
        item, legacy = self.legacy_model()
        named = legacy.parent / "walk" / item["name"]
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(legacy)}))
        before = self.config.read_bytes()
        def request(op, body=None):
            return appmod.model_request(op, body or {}, self.app.directory, self.config, self.backend)
        status = request("list")
        self.assertEqual(status["slots"]["walk"]["id"], item["id"])
        self.assertTrue(status["items"][0]["in_use"])
        self.assertTrue(status["items"][0]["needs_named_path"])
        self.assertFalse(named.exists())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual([op for op, _ in self.backend.calls], ["robot.mode", "robot.health", "robot.subscribe"])
        with self.assertRaisesRegex(appmod.ApiError, "在用"):
            request("delete", {"id": item["id"]})
        applied = request("apply", {"slot": "walk", "id": item["id"]})["models"]
        self.assertEqual(applied["slots"]["walk"], {"id": item["id"], "path": str(named)})
        self.assertFalse(applied["items"][0].get("needs_named_path", False))
        self.assertEqual(named.read_bytes(), model())
        self.assertEqual(legacy.read_bytes(), model())
        self.assertEqual(len(applied["items"]), 1)
        restored = request("apply", {"rollback": True})["models"]
        self.assertEqual(self.app.config_data()["policy"]["walk"], str(named))
        self.assertFalse(restored["items"][0]["needs_named_path"])
        self.assertFalse(restored["rollback_available"])
        with self.assertRaisesRegex(appmod.ApiError, "在用"):
            request("delete", {"id": item["id"]})

    def test_old_flat_rollback_target_is_protected_when_named_model_is_active(self):
        item, legacy = self.legacy_model()
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(legacy)}))
        new = self.upload(name="walk_v2.15.onnx")
        self.app.apply_model({"slot": "walk", "id": new["id"]})
        self.assertTrue(self.app.model_status()["items"][0]["rollback_protected"])
        with self.assertRaisesRegex(appmod.ApiError, "回退模型"):
            self.app.delete_file("models", item["id"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.app.config_data()["policy"]["walk"], str(legacy.parent / "walk" / item["name"]))
        self.assertEqual(self.app.model_status()["slots"]["walk"]["id"], item["id"])

    def test_old_companion_snapshot_rolls_back_an_active_flat_model(self):
        original = self.config.read_bytes()
        item, legacy = self.legacy_model(name="walking_2026.12.07.onnx")
        (self.app.directory / "model-rollback.toml").write_bytes(original)
        self.config.write_bytes(appmod.edit_toml(original, "policy", {"walk": str(legacy)}))
        self.assertTrue(self.app.model_status()["rollback_available"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(self.app.model_status()["items"][0]["rollback_protected"])
        self.assertFalse((legacy.parent / item["id"] / item["name"]).exists())

    def test_new_upload_name_obeys_filesystem_byte_limit_and_rejects_control_characters(self):
        for bad in ("步" * 84 + ".onnx", "walk\nv2.14.onnx", "walk\t2.onnx", "walk\x7f2.onnx"):
            with self.subTest(name=bad), self.assertRaises(appmod.ApiError) as rejected:
                self.upload(name=bad)
            self.assertEqual(rejected.exception.status, 400)
        self.assertEqual(self.app.model_status()["items"], [])
        self.assertEqual(list((self.app.directory / "models").iterdir()), [])
        name = "步" * 83 + "1.onnx"
        self.assertEqual(len(name.encode("utf-8")), 255)
        self.upload(name=name)
        self.assertEqual((self.app.directory / "models" / "walk" / name).read_bytes(), model())

    def test_legacy_name_too_long_for_filesystem_remains_listed_and_can_roll_back(self):
        name = "旧" * 84 + ".onnx"
        original = self.config.read_bytes()
        item, legacy = self.legacy_model(name)
        (self.app.directory / "model-rollback.toml").write_bytes(original)
        self.config.write_bytes(appmod.edit_toml(original, "policy", {"walk": str(legacy)}))
        status = self.app.model_status()
        self.assertEqual(status["items"][0]["name"], name)
        self.assertTrue(status["items"][0]["in_use"])
        self.assertFalse(status["items"][0]["needs_named_path"])
        self.assertEqual(status["slots"]["walk"]["path"], str(legacy))
        self.assertTrue(status["rollback_available"])
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(self.app.model_status()["items"][0]["rollback_protected"])
        self.assertFalse((legacy.parent / item["id"]).exists())
        self.assertEqual(legacy.read_bytes(), model())

    def test_tampered_legacy_model_cannot_be_activated_with_new_filename(self):
        item, legacy = self.legacy_model()
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(legacy)}))
        original = self.config.read_bytes()
        legacy.write_bytes(b"damaged flat model")
        with self.assertRaises(appmod.ApiError):
            self.app.apply_model({"slot": "walk", "id": item["id"]})
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(self.backend.calls)

    def test_delete_interrupted_before_or_after_index_commit_recovers_both_layouts(self):
        item, legacy = self.legacy_model()
        named = legacy.parent / item["id"] / item["name"]
        named.parent.mkdir()
        named.write_bytes(legacy.read_bytes())
        # Both names can coexist once a flat upload has explicitly been reapplied.
        index_file = self.app.directory / "index.json"
        write_index = appmod.json_write
        def interrupt_after_commit(path, value):
            write_index(path, value)
            if path == index_file:
                raise KeyboardInterrupt
        for committed in (False, True):
            with self.subTest(index_committed=committed):
                with patch.object(appmod, "json_write", side_effect=interrupt_after_commit if committed else KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        self.app.delete_file("models", item["id"])
                self.app = appmod.Application(self.app.directory, self.config, self.root / "speech", self.backend)
                ids = [record["id"] for record in self.app.model_status()["items"]]
                if committed:
                    self.assertEqual(ids, [])
                    self.assertFalse(legacy.exists())
                    self.assertFalse(named.exists())
                    self.assertEqual(list((self.app.directory / "models").rglob("*")), [])
                else:
                    self.assertEqual(ids, [item["id"]])
                    self.assertEqual(legacy.read_bytes(), model())
                    self.assertEqual(named.read_bytes(), model())

    def test_web_model_worker_persists_and_retries_without_restarting_twice(self):
        data = self.root / "web"
        def request(operation, body=None):
            return appmod.model_request(operation, body or {}, data, self.config, self.backend)
        status = request("list")
        self.assertTrue(status["models_manage"])
        self.assertIn("roller", status["slots"])
        body = {"name": "轮滑.onnx", "slot": "roller", "data_base64": base64.b64encode(model()).decode(),
                "contract": {"obs": 61, "actions": 14, "training": status["training"]}}
        first = request("upload", body)["item"]
        self.assertEqual(request("upload", body)["item"], first)
        self.assertEqual(len(request("list")["items"]), 1)
        self.assertEqual([p["verb"] for op, p in self.backend.calls if op == "unit"], ["stop", "start"] * 2)
        select = {"slot": "roller", "id": first["id"]}
        request("apply", select)
        calls = self.backend.calls.copy()
        request("apply", select)
        self.assertEqual(self.backend.calls, calls)
        with self.assertRaisesRegex(appmod.ApiError, "在用"):
            request("delete", {"id": first["id"]})
        self.config.write_bytes(self.config.read_bytes().replace(b"hz = 2.0", b"hz = 3.0"))
        request("apply", {"rollback": True})
        calls = self.backend.calls.copy()
        after = request("apply", {"rollback": True})["models"]
        self.assertEqual(self.backend.calls, calls)
        self.assertFalse(after["rollback_available"])
        self.assertFalse(after["items"][0]["rollback_protected"])
        self.assertEqual(request("delete", {"id": first["id"]})["models"]["items"], [])
        self.assertIn(b"hz = 3.0", self.config.read_bytes())
        self.assertNotIn("roller", tomllib.loads(self.config.read_text())["policy"])
        self.assertFalse((data / "audio").exists())

    def test_web_worker_does_not_rollback_another_updaters_model(self):
        data = self.root / "web"
        def request(op, body):
            return appmod.model_request(op, body, data, self.config, self.backend)
        with patch.object(appmod, "WEB_MODELS", data), patch.object(appmod, "COMPANION_DATA", self.app.directory):
            body = {"name": "走路.onnx", "slot": "walk", "data_base64": base64.b64encode(model()).decode(),
                    "contract": {"obs": 61, "actions": 14, "training": request("list", {})["training"]}}
            item = request("upload", body)["item"]
            request("apply", {"slot": "walk", "id": item["id"]})
            companion = self.upload()
            self.app.apply_model({"slot": "walk", "id": companion["id"]})
            self.backend.calls.clear()
            self.assertFalse(request("list", {})["rollback_available"])
            with self.assertRaisesRegex(appmod.ApiError, "其他更新"):
                request("apply", {"rollback": True})
            with self.assertRaisesRegex(appmod.ApiError, "回退模型"):
                request("delete", {"id": item["id"]})
        self.assertEqual([op for op, _ in self.backend.calls], ["robot.mode", "robot.health", "robot.subscribe"])

    def test_stand_upload_does_not_compare_model_against_calibration(self):
        calibration = self.root / "stand.json"
        calibration.write_text('{"model_sha256":"different"}')
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"stand_calibration": str(calibration)}))
        self.upload("stand")
        self.assertEqual(self.app.config_data()["policy"]["stand_calibration"], str(calibration))
        self.assertEqual([p["verb"] for op, p in self.backend.calls if op == "unit"], ["stop", "start"])

    def test_web_model_survives_mode_offset_and_gain_changes_and_legacy_metadata(self):
        directory = self.root / "web"
        def call(op, body=None):
            return appmod.model_request(op, body or {}, directory, self.config, self.backend)

        before = call("list")
        self.assertTrue(before["training"])  # Required by existing Android clients.
        body = {"slot": "kick_right", "name": "kick_right_v2.9.onnx",
                "data_base64": base64.b64encode(model()).decode(),
                "contract": {"obs": 61, "actions": 14, "training": "a" * 64}}
        item = self.stored("kick_right", body["name"], directory)
        # An existing installation has already saved the old config fingerprint.
        index = directory / "index.json"
        saved = json.loads(index.read_bytes())
        saved["models"][0]["contract"]["training"] = "b" * 64
        appmod.json_write(index, saved)

        tuning = {"mode": "roller", "joint_offset": [0.01] * 14, "gain": 7}
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", tuning))
        self.backend.mode = "roller"
        self.assertEqual(call("list")["training"], before["training"])
        applied = call("apply", {"slot": item["slot"], "id": item["id"]})
        self.assertIn("尚未加载", applied["message"])
        self.assertTrue(applied["models"]["items"][0]["in_use"])
        self.assertEqual(call("upload", body)["item"]["id"], item["id"])
        self.assertEqual(len(call("list")["items"]), 1)

        rollback = directory / "model-rollback.json"
        record = json.loads(rollback.read_bytes())
        self.assertNotIn("training", record)
        appmod.json_write(rollback, {**record, "training": "c" * 64})
        tuning.update(mode="walk", joint_offset=[-0.02] * 14, gain=6)
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", tuning))
        self.backend.mode = "walk"
        call("apply", {"rollback": True})
        self.assertEqual(tomllib.loads(self.config.read_text())["policy"], {**tuning, "walk": "/old/walk.onnx"})

    def test_model_update_automatically_stops_speech_and_relaxes_before_restart(self):
        self.backend.native_speech_enabled = True
        self.backend.torque_off = False
        data = self.root / "web"
        body = {"name": "walk.onnx", "slot": "walk", "data_base64": base64.b64encode(model()).decode(),
                "contract": {"obs": 61, "actions": 14}}
        item = appmod.model_request("upload", body, data, self.config, self.backend)["item"]
        appmod.model_request("apply", {"slot": "walk", "id": item["id"]}, data, self.config, self.backend)
        methods = [op for op, _ in self.backend.calls]
        self.assertLess(methods.index("robot.relax"), methods.index("unit"))
        self.assertLess(methods.index("robot.safeToRestart"), methods.index("unit"))
        self.assertLess(methods.index("unit"), methods.index("robot.health"))
        self.assertIn(("robot.speech", {"enabled": False}), self.backend.calls)
        self.assertTrue(self.backend.torque_off)

    def test_model_update_retries_a_busy_restart_without_manual_confirmation(self):
        self.app.models_only = True
        rpc = self.backend.rpc
        def delayed(method, params=None, service="robotd"):
            if method == "robot.safeToRestart" and self.backend.calls.count(("robot.relax", {})) == 1:
                return {"safe": False, "reason": "the robot is walking"}
            return rpc(method, params, service)
        with patch.object(self.backend, "rpc", side_effect=delayed), patch.object(appmod.time, "sleep") as delay:
            self.app._prepare_model_restart()
        delay.assert_called_once_with(.5)
        self.assertEqual(self.backend.calls.count(("robot.relax", {})), 2)

    def test_listing_uses_running_mode_and_loaded_filename_independently_of_config(self):
        with patch.object(self.backend, "rpc", side_effect=[{"mode":"roller"}, {"healthy": True}, {"walk":"轮滑_v2.1.onnx"}]):
            status = self.app.model_status(with_loaded=True)
        self.assertEqual(status["loaded"]["roller"], "轮滑_v2.1.onnx")
        self.assertEqual(set(status["loaded"]), {"roller"})
        self.assertEqual(status["slots"]["walk"]["path"], "/old/walk.onnx")
        with patch.object(self.backend, "rpc", side_effect=appmod.ApiError("offline", 503)):
            self.assertIsNone(self.app.model_status(with_loaded=True)["loaded"])

    def test_version_filename_survives_switching_between_model_services(self):
        item, old_path = self.legacy_model("walk_v2.14.onnx")
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(old_path)}))
        web = self.root / "web-models"
        with patch.object(appmod, "WEB_MODELS", web), patch.object(appmod, "COMPANION_DATA", self.app.directory):
            with patch.object(self.backend, "rpc", side_effect=[{"mode": "walk"}, {"healthy": True}, {"walk": old_path.name}]):
                state = appmod.model_request("list", {}, web, self.config, self.backend)
            self.assertEqual(state["items"], [])
            self.assertEqual(state["loaded"]["walk"], item["name"])
            self.assertEqual(state["slots"]["walk"]["filename"], item["name"])
            self.assertEqual(self.app.config_data()["policy"]["walk"], str(old_path))

    def test_existing_id_subdirectory_reapplies_to_named_slot_and_recovers_deletion(self):
        item, flat = self.legacy_model()
        old = flat.parent / item["id"] / item["name"]
        old.parent.mkdir()
        flat.rename(old)
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(old)}))
        self.assertTrue(self.app.model_status()["items"][0]["needs_named_path"])
        self.app.apply_model({"slot": "walk", "id": item["id"]})
        clean = flat.parent / "walk" / item["name"]
        self.assertEqual(self.app.config_data()["policy"]["walk"], str(clean))
        self.assertEqual(clean.read_bytes(), old.read_bytes())
        self.assertNotIn(item["id"], str(clean))
        self.assertTrue(self.app.model_status()["items"][0]["rollback_protected"])
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": "/default.onnx"}))
        (self.app.directory / "model-rollback.json").unlink()
        with patch.object(appmod, "json_write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.app.delete_file("models", item["id"])
        self.app = appmod.Application(self.app.directory, self.config, self.root / "speech", self.backend)
        self.assertEqual(clean.read_bytes(), old.read_bytes())
        self.app.delete_file("models", item["id"])
        self.assertFalse(clean.exists())
        self.assertFalse(old.exists())

    def test_write_config_reprotects_after_failed_replacement(self):
        with patch.object(appmod, "immutable", return_value=True), patch.object(subprocess, "run") as call, \
                patch.object(appmod, "atomic_write", side_effect=OSError):
            with self.assertRaises(OSError):
                appmod.write_config(self.config, b"unused", True)
        self.assertEqual([call.args[0][1] for call in call.call_args_list], ["-i", "+i"])

    def test_loaded_confirmation_uses_roller_walk_rpc_and_rejects_stale_reports(self):
        with patch.object(self.backend, "simulated", False), patch.object(self.backend, "rpc") as rpc:
            rpc.side_effect = [{"mode": "roller"}, {"healthy": True, "torque_off": False}, {"accepted": True, "walk": "chosen.onnx"}]
            self.assertTrue(self.app._verify_model("roller", {}, "/data/chosen.onnx"))
            self.assertEqual(rpc.call_args.args, ("robot.subscribe", {"hz": 1}))
            for slot in appmod.SLOTS:
                rpc.side_effect = [{"mode": "roller"}]
                self.assertFalse(self.app._verify_model(slot, {}, "/data/shoe.onnx"))
            rpc.side_effect = [{"mode": "walk"}]
            self.assertFalse(self.app._verify_model("roller", {}, "/data/chosen.onnx"))
            rpc.side_effect = [{"mode": "walk"}, {"healthy": True}, {"accepted": True, "walk": "previous.onnx"}]
            with self.assertRaisesRegex(appmod.ApiError, "不一致"):
                self.app._verify_model("walk", {}, "/data/chosen.onnx")
            rpc.side_effect = [{"mode": "walk"}, {"healthy": False, "degraded": True}, {"walk": "chosen.onnx"}]
            self.assertFalse(self.app._verify_model("walk", {}, "/data/chosen.onnx"))
            rpc.side_effect = [{"mode": "walk"}, {"healthy": False, "degraded": True}, {"unavailable": "invalid ONNX"}]
            with self.assertRaisesRegex(appmod.ApiError, "invalid ONNX"):
                self.app._verify_model("walk", {}, "/data/chosen.onnx")

    def test_companion_can_roll_back_to_old_library_item_after_config_change(self):
        old, _ = self.legacy_model()
        self.app.apply_model(old)
        prior = self.config.read_bytes()
        item = self.stored()
        self.app.apply_model(item)
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"gain": 7}))
        self.app.apply_model({"rollback": True})
        self.assertEqual(self.config.read_bytes(), appmod.edit_toml(prior, "policy", {"gain": 7}))

    def test_web_upload_has_no_model_count_or_library_size_gate(self):
        self.app.models_only = True
        self.app.index["models"] = [{"name": f"{i}.onnx", "id": f"{i:024x}", "bytes": 5000000,
                                     "slot": "walk", "layout": "slot"} for i in range(128)]
        self.upload(name="x" * 145 + ".onnx")
        self.assertEqual(len(self.app.index["models"]), 129)

    @unittest.skipUnless(sys.platform.startswith("linux"), "board flock")
    def test_concurrent_worker_reports_conflict_before_reading_index(self):
        data = self.root / "web"
        data.mkdir()
        with appmod.model_lock(data / ".library.lock"):
            with self.assertRaises(appmod.ApiError) as refused:
                appmod.model_request("list", {}, data, self.config, self.backend)
        self.assertEqual(refused.exception.status, 409)

    def test_corrupt_transaction_does_not_pin_factory_models_or_require_ssh(self):
        directory = self.app.directory
        marker = directory / "transaction.json"
        marker.write_bytes(b"\xff" * 91)
        previous = b'[policy]\nwalk = "/old-revision/walk.onnx"\n'
        (directory / "model-before-apply.toml").write_bytes(previous)
        original = self.config.read_bytes()
        self.backend.calls.clear()
        status = appmod.model_request("list", {}, directory, self.config, self.backend)
        self.assertNotIn("recovery", status)
        self.assertFalse(marker.exists())
        self.assertEqual((directory / "transaction.interrupted.json").read_bytes(), b"\xff" * 91)
        self.assertEqual((directory / "model-interrupted.toml").read_bytes(), previous)
        self.assertEqual(self.config.read_bytes(), original)
        self.assertTrue(all(op in {"robot.health", "robot.mode", "robot.subscribe"} for op, _ in self.backend.calls))

    def test_reapply_only_after_verified_stop_even_when_all_robot_rpcs_are_offline(self):
        for phase in ("stop", "start"):
            with self.subTest(phase=phase):
                directory = self.root / phase
                original = self.config.read_bytes()
                def call(op, body):
                    return appmod.model_request(op, body, directory, self.config, self.backend)
                item = self.stored("stand", "my own.onnx", directory)
                stopped, interrupted = False, False
                rpc = self.backend.rpc
                def robot_call(*args, **kwargs):
                    if stopped:
                        raise appmod.ApiError("offline", 503)
                    return rpc(*args, **kwargs)
                def unit(verb, name):
                    nonlocal stopped, interrupted
                    if verb == "stop":
                        stopped = True
                    if verb == phase and not interrupted:
                        interrupted = True
                        raise KeyboardInterrupt
                    if verb == "start":
                        stopped = False
                with patch.object(self.backend, "unit", side_effect=unit), patch.object(self.backend, "rpc", side_effect=robot_call):
                    with self.assertRaises(KeyboardInterrupt):
                        call("apply", item)
                    self.assertTrue(stopped)
                    journal = directory / "transaction.json"
                    record = json.loads(journal.read_bytes())
                    record["rollback"]["training"] = "d" * 64
                    appmod.json_write(journal, record)
                    self.assertIn("recovery", call("list", {}))
                    self.assertEqual(call("list", {})["items"][0]["id"], item["id"])
                    self.assertTrue(stopped)
                    with self.assertRaisesRegex(appmod.ApiError, "offline"):
                        call("apply", item)
                    with patch.object(self.backend, "robot_stopped", side_effect=lambda: stopped):
                        backup = directory / "model-before-apply.toml"
                        backup.write_bytes(b"unrelated")
                        with self.assertRaisesRegex(appmod.ApiError, "offline"):
                            call("apply", item)
                        backup.write_bytes(original)
                        call("apply", item)
                    self.assertFalse(stopped)
                    self.assertFalse((directory / "transaction.json").exists())
                    self.assertTrue(call("list", {})["rollback_available"])
                    call("apply", {"rollback": True})
                    self.assertEqual(self.config.read_bytes(), original)
                    self.assertFalse(any(op == "robot.enable" for op, _ in self.backend.calls))

    def test_process_death_at_every_commit_boundary_recovers_on_next_request(self):
        for boundary in ("stop", "start", "verified", "rollback_recorded"):
            with self.subTest(boundary=boundary):
                directory = self.root / boundary
                original = self.config.read_bytes()
                def call(op, body):
                    return appmod.model_request(op, body, directory, self.config, self.backend)
                item = self.stored("stand", "stand_v7.onnx", directory)
                unit, write = self.backend.unit, appmod.json_write
                def interrupt_unit(verb, name):
                    if verb == boundary:
                        raise KeyboardInterrupt
                    unit(verb, name)
                def interrupt_write(path, value):
                    if path.name == "model-rollback.json" and boundary == "verified":
                        raise KeyboardInterrupt
                    write(path, value)
                    if path.name == "model-rollback.json" and boundary == "rollback_recorded":
                        raise KeyboardInterrupt
                with patch.object(self.backend, "unit", side_effect=interrupt_unit), \
                        patch.object(appmod, "json_write", side_effect=interrupt_write), \
                        self.assertRaises(KeyboardInterrupt):
                    call("apply", item)
                current = self.config.read_bytes()
                self.assertTrue((directory / "transaction.json").is_file())
                self.backend.calls.clear()
                listing = call("list", {})
                self.assertFalse((directory / "transaction.json").exists())
                self.assertEqual(self.config.read_bytes(), current)
                self.assertFalse(any(op in ("unit", "robot.enable", "robot.relax") for op, _ in self.backend.calls))
                self.assertEqual(listing["rollback_available"], boundary != "stop")
                if boundary != "stop":
                    self.assertIn(b"stand_v7.onnx", current)
                    call("apply", {"rollback": True})
                self.assertEqual(self.config.read_bytes(), original)

    def test_pending_model_upload_only_replaces_after_safe_stop(self):
        directory = self.root / "web"
        directory.mkdir()
        marker = directory / "transaction.json"
        marker.write_bytes(b"{}")
        def call(op, body):
            return appmod.model_request(op, body, directory, self.config, self.backend)
        self.backend.torque_off = False
        self.assertIn("recovery", call("list", {}))
        original = self.config.read_bytes()
        item = self.stored("stand", "stand_v7.onnx", directory)
        body = {"slot": "stand", "name": item["name"], "data_base64": base64.b64encode(model()).decode()}
        with self.assertRaisesRegex(appmod.ApiError, "卸力"):
            call("delete", item)
        self.assertTrue(marker.exists())
        self.assertFalse(any(op in ("unit", "robot.relax", "robot.enable") for op, _ in self.backend.calls))
        with patch.object(appmod.Application, "_prepare_model_restart", side_effect=appmod.ApiError("busy", 409)):
            with self.assertRaisesRegex(appmod.ApiError, "busy"):
                call("upload", body)
        self.assertTrue(marker.exists())
        self.assertEqual(self.config.read_bytes(), original)
        self.assertFalse(any(op == "unit" for op, _ in self.backend.calls))
        call("upload", body)
        self.assertFalse(marker.exists())
        operations = [op for op, _ in self.backend.calls]
        self.assertLess(operations.index("robot.safeToRestart"), operations.index("unit"))
        self.assertNotIn("robot.enable", operations)
        self.assertNotIn("robot.init", operations)

    def test_recovery_defers_until_real_report_matches_active_mode_and_files(self):
        case = self.root / "web"
        case.mkdir()
        self.backend.simulated = False
        path = self.root / "skating.onnx"
        self.config.write_bytes(appmod.edit_toml(self.config.read_bytes(), "policy", {"roller": str(path)}))
        marker = case / "transaction.json"
        marker.write_bytes(b"{}")
        readings = {"robot.mode": {"mode": "roller"}, "robot.health": {"healthy": True, "torque_off": True},
                    "robot.subscribe": {"walk": "skating.onnx", "stand": "fixed_roller_home"}}
        def listed():
            return appmod.model_request("list", {}, case, self.config, self.backend)
        with patch.object(self.backend, "rpc", side_effect=lambda method, *args: readings[method]):
            self.assertIn("recovery", listed())
            path.write_bytes(model())
            for op, changes in (("robot.mode", {"switching": True}), ("robot.health", {"degraded": True}),
                                ("robot.health", {"healthy": False}), ("robot.health", {"torque_off": False}),
                                ("robot.subscribe", {"walk": "wrong.onnx"}),
                                ("robot.subscribe", {"unavailable": "failed"})):
                with patch.dict(readings[op], changes):
                    self.assertIn("recovery", listed())
                    self.assertTrue(marker.exists())
            self.assertNotIn("recovery", listed())
            self.assertFalse(marker.exists())

    def test_other_library_interruption_does_not_block_writes_or_lose_rollback_target(self):
        other = self.root / "old-companion"
        other.mkdir()
        marker = other / "transaction.json"
        marker.write_bytes(b"damaged")
        first = self.stored(name="first.onnx")
        second = self.stored(name="second.onnx")
        target = self.app._model_source(first)
        (other / "model-before-apply.toml").write_bytes(
            appmod.edit_toml(self.config.read_bytes(), "policy", {"walk": str(target)}))
        with patch.object(appmod, "WEB_MODELS", self.app.directory), patch.object(appmod, "COMPANION_DATA", other):
            with self.assertRaisesRegex(appmod.ApiError, "回退模型"):
                self.app.delete_file("models", first["id"])
            self.app.delete_file("models", second["id"])
            self.app.apply_model(first)
            self.assertEqual(self.app.config_data()["policy"]["walk"], str(target))
            self.assertEqual(marker.read_bytes(), b"damaged")

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires flock")
    def test_active_config_lock_cannot_be_reconciled_by_competing_worker(self):
        marker = self.app.directory / "transaction.json"
        marker.write_bytes(b"live")
        with appmod.model_lock(self.config.parent / ".duck-model.lock"):
            for op in ("list", "upload", "apply", "delete"):
                body = ({"slot": "walk", "name": "test.onnx", "data_base64": base64.b64encode(model()).decode()}
                        if op == "upload" else {"id": "c" * 24})
                with self.assertRaisesRegex(appmod.ApiError, "另一项"):
                    appmod.model_request(op, body, self.app.directory, self.config, self.backend)
        self.assertEqual(marker.read_bytes(), b"live")
        self.assertFalse(self.backend.calls)
        self.assertNotIn("recovery", appmod.model_request("list", {}, self.app.directory, self.config, self.backend))

    def test_legacy_companion_retries_recovery_after_startup(self):
        marker = self.app.directory / "transaction.json"
        marker.write_bytes(b"{}")
        app = appmod.Application(self.app.directory, self.config, self.root / "speech", self.backend)
        self.backend.fail_health = True
        app._retry_model_recovery()
        self.assertTrue(app.maintenance)
        self.backend.fail_health = False
        app._retry_model_recovery()
        self.assertFalse(app.maintenance)
        self.assertFalse(marker.exists())

    def test_interrupted_immutable_write_restores_only_owned_config(self):
        directory = self.app.directory
        marker = directory / "transaction.json"
        (directory / "model-before-apply.toml").write_bytes(self.config.read_bytes())
        with patch.object(appmod, "immutable", return_value=False), patch.object(subprocess, "run") as attr:
            for changed in (False, True):
                marker.write_bytes(b'{"immutable":true,"slot":"stand"}')
                if changed:
                    self.config.write_bytes(self.config.read_bytes() + b"# newer firmware\n")
                self.assertTrue(self.app._reconcile_model(writable=True))
                self.assertEqual(attr.call_count, 0 if changed else 1)
                if not changed:
                    self.assertEqual(attr.call_args.args[0], ["chattr", "+i", "--", str(self.config)])
                attr.reset_mock()

    def test_corrupt_index_recovers_mirror_and_bad_rollback_does_not_block_listing(self):
        item = self.stored()
        directory = self.app.directory
        (directory / "index.json").write_bytes(b'{"models": [null],"audio":[]}')
        (directory / "model-rollback.json").write_bytes(b"\xff")
        (directory / "model-rollback.toml").write_bytes(b"\xff")
        status = appmod.model_request("list", {}, directory, self.config, self.backend)
        self.assertEqual([i["id"] for i in status["items"]], [item["id"]])
        self.assertFalse(status["rollback_available"])
        self.assertTrue((directory / "index.damaged.json").is_file())
        appmod.model_request("apply", item, directory, self.config, self.backend)
        self.assertTrue(self.app.model_status()["items"][0]["in_use"])

    def test_reimport_after_loss_of_both_indexes_replaces_named_file(self):
        item = self.stored()
        directory = self.app.directory
        source = self.app._model_source(item)
        (directory / "index.json").write_bytes(b"\xff")
        (directory / "index.mirror.json").write_bytes(b"[]")
        body = {"slot": "walk", "name": item["name"]}
        def upload(data):
            return appmod.model_request("upload", dict(body, data_base64=base64.b64encode(data).decode()),
                                        directory, self.config, self.backend)
        with self.assertRaises(appmod.ApiError):
            upload(model(60))
        self.assertEqual(source.read_bytes(), model())
        self.assertFalse(self.backend.calls)
        changed = model() + pb(2, b"changed")
        self.assertTrue(upload(changed)["models"]["items"][0]["in_use"])
        self.assertEqual(source.read_bytes(), changed)

    def test_embedded_worker_cli_exposes_only_status_and_body(self):
        args = [sys.executable, "-I", "-B", "-c", Path(appmod.__file__).read_text(encoding="utf-8"),
                "--model-request", "list", "--simulate", "--config", str(self.config), "--data", str(self.root / "web")]
        if os.name == "nt":
            # Windows limits command lines to 32767 chars; the -c transport runs on Linux.
            args[3:5] = [appmod.__file__]
        for payload, expected in ((b"{}", 200), (b"[]", 400), (b"malformed", 400)):
            result = subprocess.run(args, input=payload, capture_output=True, check=True, timeout=10)
            response = json.loads(result.stdout)
            self.assertEqual(set(response), {"status", "body"})
            self.assertEqual(response["status"], expected)
            self.assertEqual(response["body"]["ok"], expected == 200)

    def test_audio_validation_and_default_sound_only_never_move_mouth(self):
        with self.assertRaises(appmod.ApiError):
            self.app.upload_audio({"name": "a.wav", "data_base64": base64.b64encode(b"mp3").decode()})
        item = self.app.upload_audio({"name": "test.wav", "data_base64": base64.b64encode(wav()).decode()})["item"]
        self.app.set_voice(True)
        self.app.play_audio({"id": item["id"]})
        self.assertTrue(self.app.voice_status()["paused_for_audio"])
        with self.assertRaises(appmod.ApiError):
            self.app.delete_file("audio", item["id"])
        self.app.tick(self.app.play_until + 1)
        self.app._stop_audio()
        self.assertTrue(self.app.voice_enabled)
        self.assertFalse(any(method == "robot.mouth" for method, _ in self.backend.calls))

    def test_replace_custom_audio_keeps_id_and_failure_preserves_previous(self):
        original = self.app.upload_audio({"name": "old.wav", "data_base64": base64.b64encode(wav()).decode()})["item"]
        old_path = self.app._audio_path(original)
        payload = {"name": "new.wav", "replace_id": original["id"], "data_base64": base64.b64encode(volume_wav()).decode()}
        index_before = (self.app.directory / "index.json").read_bytes()
        with patch.object(appmod, "json_write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.app.upload_audio(payload)
        self.assertEqual(self.app.audio_status()["items"], [original])
        self.assertEqual((self.app.directory / "index.json").read_bytes(), index_before)
        self.assertEqual(old_path.read_bytes(), wav())
        self.assertEqual(list(old_path.parent.glob("*.wav")), [old_path])
        replacement = self.app.upload_audio(payload)["item"]
        self.assertEqual(replacement["id"], original["id"])
        self.assertEqual(replacement["name"], "new.wav")
        self.assertEqual(len(self.app.audio_status()["items"]), 1)
        self.assertFalse(old_path.exists())
        self.app.play_audio({"id": original["id"], "mouth": True})
        self.assertTrue(self.app.play_envelope)
        reloaded = appmod.Application(self.app.directory, self.config, self.root / "speech", appmod.SimBackend())
        self.addCleanup(reloaded.close)
        self.assertEqual(reloaded.audio_status()["items"], [replacement])

    def test_builtin_override_is_persistent_can_restore_and_sound_only_never_moves_mouth(self):
        payload = {"name": "hello.wav", "tag": "greet", "data_base64": base64.b64encode(volume_wav()).decode()}
        item = self.app.upload_audio(payload)["item"]
        self.assertEqual(self.app.audio_status()["items"], [])
        self.assertEqual(self.app.audio_status()["overrides"]["greet"], item)
        reloaded = appmod.Application(self.app.directory, self.config, self.root / "speech", self.backend)
        self.addCleanup(reloaded.close)
        reloaded.play_audio({"tag": "greet", "mouth": False})
        self.assertEqual(reloaded.playing["name"], "hello.wav")
        reloaded._stop_audio()
        self.assertFalse(any(method == "robot.mouth" for method, _ in self.backend.calls))
        reloaded.restore_audio("greet")
        self.assertEqual(reloaded.audio_status()["overrides"], {})
        reloaded.play_audio({"tag": "greet"})
        self.assertEqual(reloaded.playing["name"], "greet")

    def test_invalid_audio_replacement_never_modifies_existing(self):
        item = self.app.upload_audio({"name": "original.wav", "data_base64": base64.b64encode(wav()).decode()})["item"]
        before = (self.app.directory / "index.json").read_bytes()
        base = {"name": "new.wav", "data_base64": base64.b64encode(wav()).decode()}
        for changes in ({"replace_id": "../secret"}, {"replace_id": "f" * 24}, {"tag": "unknown"},
                        {"tag": "greet", "replace_id": item["id"]}, {"replace_id": item["id"], "data_base64": "bm90LXdhdg=="},
                        {"tag": None}, {"replace_id": None}):
            with self.subTest(changes=changes), self.assertRaises(appmod.ApiError):
                self.app.upload_audio({**base, **changes})
            self.assertEqual((self.app.directory / "index.json").read_bytes(), before)
        self.assertEqual(self.app._audio_path(item).read_bytes(), wav())

    def test_replacement_during_playback_preserves_current_envelope_until_next_play(self):
        item = self.app.upload_audio({"name": "old.wav", "data_base64": base64.b64encode(volume_wav()).decode()})["item"]
        self.app.play_audio({"id": item["id"], "mouth": True})
        envelope = self.app.play_envelope[:]
        self.app.upload_audio({"name": "quiet.wav", "replace_id": item["id"], "data_base64": base64.b64encode(wav()).decode()})
        self.assertEqual(self.app.play_envelope, envelope)
        self.assertEqual(self.app.playing["name"], "old.wav")
        self.app.play_audio({"id": item["id"], "mouth": True})
        self.assertEqual(self.app.playing["name"], "quiet.wav")
        self.assertNotEqual(self.app.play_envelope, envelope)

    def test_explicit_mouth_audio_closes_and_releases(self):
        self.app.play_audio({"tag": "laugh", "mouth": True})
        self.app.tick(self.app.play_until - .5)
        self.assertTrue(any(method == "robot.mouth" for method, _ in self.backend.calls))
        self.app._stop_audio()
        self.assertEqual(self.backend.calls[-1], ("robot.mouth", {"open": 0.}))

    def test_mouth_envelope_reads_pcm_levels_and_stereo_without_phase_cancellation(self):
        for width in (1, 2, 3, 4):
            for channels in (1, 2):
                with self.subTest(width=width, channels=channels):
                    levels = appmod.wav_mouth_envelope(volume_wav(width, channels))
                    self.assertEqual(len(levels), 4)
                    self.assertEqual(levels[0], 0)
                    self.assertEqual(levels[3], 0)
                    self.assertGreater(levels[1], 0)
                    self.assertGreater(levels[2], levels[1])
                    self.assertLessEqual(levels[2], .85)

    def test_uploaded_and_builtin_audio_follow_real_volume_then_close(self):
        data = volume_wav()
        item = self.app.upload_audio({"name": "levels.wav", "data_base64": base64.b64encode(data).decode()})["item"]
        bank = self.root / "sounds"
        (bank / "laugh").mkdir(parents=True)
        (bank / "laugh" / "levels.wav").write_bytes(data)
        self.config.write_bytes(self.config.read_bytes() + f'\n[audio]\nbank = {json.dumps(str(bank))}\n'.encode())
        for selection in ({"id": item["id"]}, {"tag": "laugh"}):
            with self.subTest(selection=selection):
                self.backend.calls.clear()
                self.app.play_audio({**selection, "mouth": True})
                started = self.app.play_started
                for offset in (.001, .081, .161, .241, .321):
                    self.app.tick(started + offset)
                openings = [params["open"] for method, params in self.backend.calls if method == "robot.mouth"]
                self.assertEqual(openings[0], 0.)
                self.assertGreater(openings[2], openings[1])
                self.assertGreater(openings[1], 0.)
                self.assertEqual(openings[-2:], [0., 0.])
                self.assertFalse(self.app.playing)
                self.assertFalse(any(method in ("robot.enable", "robot.init") for method, _ in self.backend.calls))

    def test_manual_mouth_takes_ownership_from_linked_playback_but_keeps_plain_audio(self):
        self.app.play_audio({"tag": "laugh", "mouth": True})
        self.app.control({"kind": "mouth", "open": 0.})
        self.backend.calls.clear()
        self.app.tick()
        self.assertFalse(self.app.playing)
        self.assertFalse(self.backend.calls)
        self.app.play_audio({"tag": "laugh", "mouth": False})
        self.app.control({"kind": "mouth", "open": 1.})
        self.assertTrue(self.app.playing)
        self.assertEqual(self.backend.calls[-1], ("robot.mouth", {"open": 1.}))

    def test_power_uses_fixed_rpc_routes_and_blocks_followup_motion(self):
        for action, method, service in (("reboot", "system.reboot", "configd"), ("shutdown", "robot.shutdown", "robotd")):
            with self.subTest(action=action):
                self.app.power_pending = None
                self.app.control({"kind": "manual", "vx": .1})
                self.app.tick()
                self.app.set_voice(True)
                self.backend.native_speech_enabled = True
                self.app.play_audio({"tag": "laugh", "mouth": True})
                with patch.object(self.backend, "rpc", wraps=self.backend.rpc) as rpc:
                    result = self.app.system_power({"action": action})
                    if service == "configd":
                        rpc.assert_any_call(method, service=service)
                    else:
                        rpc.assert_any_call(method)
                self.assertTrue(result["accepted"])
                self.assertEqual(result["action"], action)
                self.assertFalse(self.app.voice_enabled)
                self.assertFalse(self.backend.native_speech_enabled)
                methods = [method for method, _ in self.backend.calls]
                self.assertLess(methods.index("robot.speech"), methods.index(method))
                self.assertFalse(self.app.playing)
                self.assertEqual(self.backend.velocity, [0., 0., 0.])
                self.backend.calls.clear()
                for operation in (lambda: self.app.control({"kind": "manual", "vx": .1}),
                                  lambda: self.app.control({"kind": "mouth", "open": 1.}),
                                  lambda: self.app.set_voice(True),
                                  lambda: self.app.play_audio({"tag": "laugh"}),
                                  lambda: self.app.system_power({"action": action})):
                    with self.assertRaisesRegex(appmod.ApiError, "重启或关机"):
                        operation()
                self.app.tick()
                self.assertFalse(self.backend.calls)

    def test_power_refusal_never_restores_old_motion_or_voice(self):
        self.app.control({"kind": "manual", "vx": .1})
        self.app.tick()
        self.app.set_voice(True)
        real_rpc = self.backend.rpc

        def refusing_rpc(method, params=None, service="robotd"):
            if method == "system.reboot":
                raise appmod.ApiError("reboot refused", 409)
            return real_rpc(method, params, service)

        with patch.object(self.backend, "rpc", side_effect=refusing_rpc), self.assertRaisesRegex(appmod.ApiError, "refused"):
            self.app.system_power({"action": "reboot"})
        self.assertIsNone(self.app.power_pending)
        self.assertFalse(self.app.voice_enabled)
        self.backend.calls.clear()
        self.app.tick()
        self.assertFalse(self.backend.calls)
        self.assertEqual(self.app.manual_velocity, [0., 0., 0.])

    def test_manual_power_recovery_requires_unloaded_and_confirmed_idle(self):
        self.app.power_pending = "reboot"
        action = {"action": "confirm_idle"}
        with self.assertRaises(appmod.ApiError):
            self.app.system_power(action)
        self.app.power_check_after = 0
        self.backend.torque_off = False
        with self.assertRaises(appmod.ApiError):
            self.app.system_power(action)
        self.app.control({"kind": "relax"})
        with patch.object(self.backend, "power_idle", return_value=False), self.assertRaises(appmod.ApiError):
            self.app.system_power(action)
        with patch.object(self.backend, "rpc", side_effect=[{"healthy": True, "torque_off": True},
                            {"safe": True}, {"reboot_pending": True}]), self.assertRaises(appmod.ApiError):
            self.app.system_power(action)
        self.assertEqual(self.app.power_pending, "reboot")
        self.backend.calls.clear()
        self.assertTrue(self.app.system_power(action)["accepted"])
        self.assertIsNone(self.app.power_pending)
        self.assertTrue(all(op in ("robot.health", "robot.safeToRestart", "system.info") for op, _ in self.backend.calls))

    def test_power_uncertain_response_remains_locked_and_prepare_failure_still_stops(self):
        real_rpc = self.backend.rpc

        def timeout_rpc(method, params=None, service="robotd"):
            if method == "system.reboot":
                raise appmod.ApiError("configd 暂不可用", 503)
            return real_rpc(method, params, service)

        with patch.object(self.backend, "rpc", side_effect=timeout_rpc), self.assertRaises(appmod.ApiError):
            self.app.system_power({"action": "reboot"})
        self.assertEqual(self.app.power_pending, "reboot")
        self.backend.calls.clear()
        self.app.tick()
        self.assertFalse(self.backend.calls)
        self.app.power_pending = None
        with patch.object(self.app, "_stop_audio", side_effect=appmod.ApiError("audio stop failed")), self.assertRaises(appmod.ApiError):
            self.app.system_power({"action": "shutdown"})
        self.assertIsNone(self.app.power_pending)
        self.assertEqual(self.backend.calls, [("robot.stop", {})])

    def test_power_skips_only_explicitly_missing_native_speech_api(self):
        real_rpc = self.backend.rpc
        for code in (-32601, -32603):
            with self.subTest(code=code):
                self.app.power_pending = None
                self.backend.calls.clear()

                def old_rpc(method, params=None, service="robotd"):
                    if method == "robot.speech":
                        raise appmod.ApiError("old firmware", 409, code)
                    return real_rpc(method, params, service)

                with patch.object(self.backend, "rpc", side_effect=old_rpc):
                    if code == -32601:
                        self.assertTrue(self.app.system_power({"action": "reboot"})["accepted"])
                    else:
                        with self.assertRaises(appmod.ApiError):
                            self.app.system_power({"action": "reboot"})
                        self.assertNotIn(("system.reboot", {}), self.backend.calls)

    def test_detection_only_restarts_mediad_no_robot_connection(self):
        with patch.object(self.backend, "rpc", side_effect=AssertionError("diagnostic accessed robotd")), \
             patch.object(self.backend, "read_state", side_effect=AssertionError("diagnostic accessed robotd")):
            self.app.set_detection(True)
        self.assertTrue(self.app.detection_status()["enabled"])
        self.assertEqual(self.backend.calls, [("unit", {"verb": "restart", "unit": "mediad"})])
        self.assertEqual(tomllib.loads(self.config.read_text())["policy"]["gain"], 5)

    def test_detection_restart_failure_restores_config(self):
        original = self.config.read_bytes()
        with patch.object(self.backend, "unit", side_effect=[appmod.ApiError("failed"), None]):
            with self.assertRaises(appmod.ApiError):
                self.app.set_detection(True)
        self.assertEqual(self.config.read_bytes(), original)

    def test_simulate_never_opens_socket_spawns_or_runs_hardware(self):
        with patch("duck_app_server.socket.socket", side_effect=AssertionError("socket")), \
             patch("duck_app_server.subprocess.Popen", side_effect=AssertionError("spawn")), \
             patch("duck_app_server.subprocess.run", side_effect=AssertionError("run")):
            self.backend.read_state()
            self.backend.rpc("robot.health")
            self.app.control({"kind": "enable"})
            self.app.control({"kind": "manual", "vx": .1})
            self.app.tick()
            self.app.play_audio({"tag": "laugh"})
            self.app.set_detection(True)
            self.app.system_power({"action": "reboot"})

    def test_real_speech_stop_wins_while_manual_is_held_and_old_words_do_not_resume(self):
        speech_path = Path(__file__).resolve().parents[2] / "speech" / "keyboard_input.py"
        spec = importlib.util.spec_from_file_location("test_app_speech", speech_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        speech = module.SpeechInput("on", self.root)
        self.app.speech = speech
        self.app.health = {"torque_off": False}
        now = time.monotonic()
        self.app.health_at = self.app.state_at = now
        self.backend.policy = "stand"
        self.app.state = self.backend.read_state()
        self.app.manual_at, self.app.manual_velocity = now, [.2, 0., 0.]
        heartbeat = {"kind": "audio_heartbeat", "monotonic_s": now}
        word = {"keyword": "停止", "intent": "stop", "preview_only": True, "monotonic_s": now}
        self.app.speech_tick(now, [heartbeat, word])
        self.assertTrue(self.app.stop_latched)
        self.assertEqual(self.backend.calls[-1], ("robot.stop", {}))
        self.app.tick(now + .1)
        self.assertEqual(self.backend.velocity, [0., 0., 0.])


class HttpTests(unittest.TestCase):
    def setUp(self):
        AppTests.setUp(self)
        self.server = appmod.ThreadingHTTPServer(("127.0.0.1", 0), appmod.Handler)
        self.server.app = self.app
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        AppTests.tearDown(self)

    def request(self, path, body=None, token=None, method=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        request = Request(self.url + path, data=None if body is None else json.dumps(body).encode(), headers=headers, method=method)
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read())

    def test_http_auth_control_upload_and_unknown_rpc_boundary(self):
        self.assertEqual(self.request("/api/status")[0], 401)
        status, session = self.request("/api/session", {"pin": "000000"})
        self.assertEqual(status, 200)
        token = session["token"]
        self.assertTrue(self.request("/api/status", token=token)[1]["simulated"])
        self.assertEqual(self.request("/api/control", {"kind": "manual", "vx": .1}, token)[0], 200)
        self.assertEqual(self.request("/api/rpc", {"method": "system.reboot"}, token)[0], 404)
        self.assertEqual(self.request("/api/audio", {"name": "a.wav", "data_base64": base64.b64encode(wav()).decode()}, token)[0], 200)
        self.assertFalse(any(method == "system.reboot" for method, _ in self.backend.calls))

    def test_old_client_list_upload_then_apply_only_restarts_once_per_upload(self):
        token = self.request("/api/session", {"pin": "000000"})[1]["token"]
        previous = self.request("/api/models", token=token)[1]
        slot, name = "kick_right", "右踢腿 v2.9.onnx"
        for revision in (1, 2):
            data = model() + pb(2, str(revision).encode())
            body = {"slot": slot, "name": name, "data_base64": base64.b64encode(data).decode(),
                    "contract": {"obs": 61, "actions": 14, "training": previous["training"]}}
            status, result = self.request("/api/models", body, token)
            self.assertEqual(status, 200, result)
            item = result["item"]
            self.assertEqual(item["name"], name)
            self.assertEqual(item["bytes"], len(data))
            self.assertRegex(item["id"], "^[0-9a-f]{24}$")
            self.assertEqual(result["models"]["slots"][slot]["id"], item["id"])
            path = self.app.directory / "models" / slot / name
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(self.app.config_data()["policy"][slot], str(path))
            status, applied = self.request("/api/models/apply", {"slot": slot, "id": item["id"]}, token)
            self.assertEqual(status, 200, applied)
            self.assertEqual(len(applied["models"]["items"]), 1)
            self.assertEqual([p["verb"] for op, p in self.backend.calls if op == "unit"],
                             ["stop", "start"] * revision)

    def test_unauthenticated_upload_rejected_before_body_read(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        connection.putrequest("POST", "/api/models")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(appmod.BODY_LIMIT))
        connection.endheaders()
        # Deliberately never send the promised body. Auth must answer immediately.
        response = connection.getresponse()
        self.assertEqual(response.status, 401)
        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        response.read()
        connection.close()

    def test_power_is_authenticated_and_only_accepts_fixed_actions(self):
        self.assertEqual(self.request("/api/system/power", {"action": "reboot"})[0], 401)
        token = self.request("/api/session", {"pin": "000000"})[1]["token"]
        self.backend.calls.clear()
        for action in (None, "restart", "reboot; command", [], True):
            self.assertEqual(self.request("/api/system/power", {"action": action}, token)[0], 400)
        self.assertFalse(self.backend.calls)
        status, result = self.request("/api/system/power", {"action": "shutdown"}, token)
        self.assertEqual(status, 200)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["action"], "shutdown")
        self.assertIn(("robot.shutdown", {}), self.backend.calls)
        self.assertEqual(self.request("/api/system/power", {"action": "shutdown"}, token)[0], 409)

    def test_session_body_is_small_and_control_seq_is_session_scoped(self):
        self.assertEqual(self.request("/api/session", {"pin": "000000", "padding": "x" * 1024})[0], 413)
        token = self.request("/api/session", {"pin": "000000"})[1]["token"]
        self.assertEqual(self.request("/api/control", {"kind": "release", "seq": 2}, token)[0], 200)
        self.assertEqual(self.request("/api/control", {"kind": "manual", "vx": .1, "seq": 1}, token)[0], 409)


class RpcTests(unittest.TestCase):
    def setUp(self):
        AppTests.setUp(self)
        self.token = self.app.authenticate({"pin": "000000"}, "local")["token"]
        self.backend.calls.clear()

    def tearDown(self):
        AppTests.tearDown(self)

    def rpc(self, command, *, token=None, method="app.control", request_id=7):
        return appmod.control_rpc(self.app, json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method,
                                                       "params": {"token": self.token if token is None else token, "command": command}}).encode())

    def test_rpc_refuses_unknown_methods_unauthenticated_and_missing_sequences(self):
        self.assertEqual(self.rpc({"kind": "enable", "seq": 1}, token="bad")["error"]["code"], -32001)
        self.assertEqual(self.rpc({"kind": "enable", "seq": 1}, method="robot.enable")["error"]["code"], -32601)
        self.assertEqual(self.rpc({"kind": "manual", "vx": .1})["error"]["code"], -32602)
        self.assertFalse(self.backend.calls)

    def test_rpc_and_http_commands_share_arbiter_and_sequence(self):
        reply = self.rpc({"kind": "manual", "vx": .15, "seq": 2}, request_id="web-7")
        self.assertEqual(reply["id"], "web-7")
        self.assertTrue(reply["result"]["ok"])
        self.app.tick()
        self.assertEqual(self.backend.velocity, [.15, 0., 0.])
        self.app.control({"kind": "release", "seq": 4}, self.token)
        self.assertEqual(self.rpc({"kind": "manual", "vx": .2, "seq": 3})["error"]["code"], -32009)
        self.app.tick()
        self.assertEqual(self.backend.velocity, [0., 0., 0.])

    def test_rpc_rejects_invalid_json_and_requests_without_reflecting_invalid_id(self):
        for payload, code in ((b"bad", -32700), (b"[]", -32600),
                              (b'{"jsonrpc":"2.0","id":[],"method":"app.control"}', -32600)):
            response = appmod.control_rpc(self.app, payload)
            self.assertEqual(response["error"]["code"], code)
            self.assertIsNone(response["id"])
        self.assertFalse(self.backend.calls)


@unittest.skipUnless(os.name == "posix" and hasattr(socket, "AF_UNIX"), "Unix sockets are only tested on Linux/Unix")
class UnixSocketTests(unittest.TestCase):
    def setUp(self):
        AppTests.setUp(self)
        self.token = self.app.authenticate({"pin": "000000"}, "unix-test")["token"]
        self.socket_path = self.root / "run" / "control.sock"
        self.server = appmod.UnixControlServer(self.socket_path, self.app, group=None)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.backend.calls.clear()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        AppTests.tearDown(self)

    def test_socket_stream_refusals_shared_motion_and_permissions(self):
        self.assertEqual(stat.S_IMODE(self.socket_path.stat().st_mode), 0o660)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(self.socket_path))
            with client.makefile("rb") as reader:
                def request(method, token, seq, kind="manual"):
                    data = {"jsonrpc": "2.0", "id": seq, "method": method,
                            "params": {"token": token, "command": {"kind": kind, "vx": .1, "seq": seq}}}
                    client.sendall(json.dumps(data).encode() + b"\n")
                    return json.loads(reader.readline())
                self.assertEqual(request("app.control", "wrong", 1)["error"]["code"], -32001)
                self.assertEqual(request("robot.enable", self.token, 1)["error"]["code"], -32601)
                self.assertFalse(self.backend.calls)
                self.assertTrue(request("app.control", self.token, 2)["result"]["ok"])
                self.app.tick()
                self.assertEqual(self.backend.velocity, [.1, 0., 0.])
                self.assertTrue(request("app.control", self.token, 4, "release")["result"]["ok"])
                self.assertEqual(request("app.control", self.token, 3)["error"]["code"], -32009)
                self.app.tick()
                self.assertEqual(self.backend.velocity, [0., 0., 0.])

    def test_socket_limits_overlong_lines_and_removes_only_own_socket(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(self.socket_path))
            client.sendall(b"x" * 65537)
            with client.makefile("rb") as reader:
                self.assertEqual(json.loads(reader.readline())["error"]["code"], -32600)
                self.assertEqual(reader.readline(), b"")
        occupied = self.root / "occupied.sock"
        occupied.write_text("keep me")
        with self.assertRaisesRegex(appmod.ApiError, "非socket"):
            appmod.UnixControlServer(occupied, self.app, group=None)
        self.assertEqual(occupied.read_text(), "keep me")


if __name__ == "__main__":
    unittest.main()
