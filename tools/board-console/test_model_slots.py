from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import shlex
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from board_client import Board, DEFAULT_MODEL_SLOTS, MODEL_SNAPSHOT, summarize_model_slots


class ModelSlotsTests(unittest.TestCase):
    def test_roller_live_walk_field_belongs_to_roller_slot(self):
        mode = {"mode": "roller", "switching": False}
        rows = summarize_model_slots({
            "policy": {"walk": "/opt/robot/policies/new walk.onnx", "roller": "new rollerswalk_v2.8.onnx", "kick_left": "NONE"},
            "before": mode, "after": mode,
            "models": {"accepted": True, "walk": "loaded rollerswalk_v2.8.onnx", "roulade": "running roulade_v3.22.onnx"},
        })
        self.assertEqual(rows["mode"], "roller")
        self.assertEqual(rows["configured_mode"], "walk")
        self.assertEqual(list(rows["slots"]), list(DEFAULT_MODEL_SLOTS))
        self.assertEqual(rows["slots"]["walk"], {
            "configured": "new walk.onnx", "loaded": None, "state": "inactive", "source": "config",
        })
        self.assertEqual(rows["slots"]["roller"], {
            "configured": "new rollerswalk_v2.8.onnx", "loaded": "loaded rollerswalk_v2.8.onnx", "state": "loaded", "source": "config",
        })
        self.assertEqual(rows["slots"]["kick_left"], {
            "configured": None, "loaded": None, "state": "not_loaded", "source": "disabled",
        })
        self.assertEqual(rows["slots"]["roulade"]["loaded"], "running roulade_v3.22.onnx")

    def test_offline_snapshot_uses_startup_mode_defaults(self):
        rows = summarize_model_slots({"policy": {"mode": "roller"}, "live_error": "socket unavailable"})
        self.assertEqual(rows["configured_mode"], "roller")
        self.assertIsNone(rows["mode"])
        self.assertEqual(rows["live_error"], "socket unavailable")
        self.assertEqual(rows["slots"]["ground_pick"]["configured"], "ground_pick_v3.2.onnx")
        self.assertEqual(rows["slots"]["stand"]["configured"], "standup_v4.4.onnx")
        self.assertEqual(rows["slots"]["walk"]["configured"], "walk_v2.14.onnx")
        self.assertTrue(all(slot["state"] == "unknown" for slot in rows["slots"].values()))

    def test_switch_and_failed_load_do_not_claim_current_models(self):
        walk = {"mode": "walk", "switching": False}
        roller = {"mode": "roller", "switching": False}
        models = {"accepted": True, "walk": "candidate.onnx", "stand": "standing.onnx"}
        switching = summarize_model_slots({"policy": {}, "before": walk, "after": roller, "models": models})
        self.assertTrue(switching["switching"])
        self.assertTrue(all(slot["state"] == "unknown" for slot in switching["slots"].values()))
        models["unavailable"] = "policy would not load: candidate.onnx"
        failed = summarize_model_slots({"policy": {}, "before": walk, "after": walk, "models": models})
        self.assertEqual(failed["live_error"], models["unavailable"])
        self.assertIsNone(failed["slots"]["walk"]["loaded"])
        self.assertEqual(failed["slots"]["stand"]["state"], "not_loaded")

    def test_board_runs_read_only_rpc_with_one_connection(self):
        board = Board.__new__(Board)
        mode = {"mode": "walk", "switching": False}
        responses = ({"id": 1, "result": mode},
                     {"method": "robot.state", "params": {}},
                     {"id": 2, "result": {"accepted": True, "walk": "walk_v2.14.onnx"}},
                     {"id": 3, "result": mode})
        received = BytesIO("".join(json.dumps(response) + "\n" for response in responses).encode())
        peer = MagicMock()
        peer.__enter__.return_value = peer
        peer.makefile.return_value = received
        with TemporaryDirectory() as directory:
            config = Path(directory) / "robotd.toml"
            config.write_text('[policy]\nwalk = "walk_v2.14.onnx"\nroller = "/board/rollerswalk_v1.4.onnx"\n',
                              encoding="utf-8")

            def run(command, *, timeout):
                command = shlex.split(command)
                self.assertEqual(command[:4], ["python3", "-I", "-B", "-c"])
                script, *args = command[4:]
                self.assertEqual(script, MODEL_SNAPSHOT)
                self.assertLessEqual(timeout, 10)
                capture = StringIO()
                script = script.replace('"/etc/robot/robotd.toml"', repr(str(config)))
                with (patch.object(sys, "argv", ["-c", *args]), patch.object(socket, "AF_UNIX", 1, create=True),
                      patch.object(socket, "socket", return_value=peer),
                      redirect_stdout(capture)):
                    exec(script, {})
                return capture.getvalue()

            board.run = run
            rows = board.model_slots()
        self.assertEqual(rows["slots"]["walk"]["loaded"], "walk_v2.14.onnx")
        self.assertEqual(rows["slots"]["roller"]["configured"], "rollerswalk_v1.4.onnx")
        requests = [json.loads(item.args[0]) for item in peer.sendall.call_args_list]
        self.assertEqual([item["method"] for item in requests], ["robot.mode", "robot.subscribe", "robot.mode"])
        peer.connect.assert_called_once_with("/run/robotd.sock")


if __name__ == "__main__":
    unittest.main()
