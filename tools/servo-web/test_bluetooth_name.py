"""Board name API, without starting a hardware service or running sudo."""
import json
import subprocess
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

import server


class BluetoothNameTests(unittest.TestCase):
    url = "/api/board/bluetooth-name"
    command = ["sudo", "-n", "-u", "btd", "-g", "robot",
               "/opt/robot/daemon/current/bin/robotctl", "system"]

    def setUp(self):
        self.client = TestClient(server.app)
        self.enterContext(patch.object(server, "BOARD_MEDIA", object()))
        self.run = self.enterContext(patch.object(server.subprocess, "run"))

    def test_read_and_save_return_only_the_actual_name(self):
        self.run.return_value.stdout = json.dumps({"name": "鸭子", "serial": "private"}).encode()
        response = self.client.get(self.url)
        self.assertEqual(response.json(), {"name": "鸭子"})
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.run.call_args.args[0], self.command + ["info", "--json"])
        name = "-小鸭 '一号'; $x"
        response = self.client.post(self.url, json={"name": " " + name + " "})
        self.assertEqual(response.json(), {"name": "鸭子"})
        self.run.assert_called_with(self.command + ["set-name", "--json", "--", name],
                                    capture_output=True, timeout=5, check=True)

    def test_validation_before_robotctl(self):
        for name in (" ", 3, None, "a\nb", "a\0b", "鸭" * 25):
            with self.subTest(name=name):
                self.assertEqual(self.client.post(self.url, json={"name": name}).status_code, 400)
        self.assertEqual(self.client.post(self.url, content="{}").status_code, 415)
        self.assertEqual(self.client.post(self.url, json={"name": "x"},
                                          headers={"origin": "http://other"}).status_code, 403)
        with patch.object(server, "BOARD_MEDIA", None):
            self.assertEqual(self.client.get(self.url).status_code, 503)
            self.assertEqual(self.client.post(self.url, json={"name": "x"}).status_code, 503)
        self.run.assert_not_called()

    def test_timeout_failed_command_and_malformed_output_are_not_success(self):
        self.run.return_value.stdout = b'{}'
        self.assertEqual(self.client.get(self.url).status_code, 503)
        self.run.side_effect = subprocess.CalledProcessError(1, "sudo", stderr=b"internal details")
        response = self.client.post(self.url, json={"name": "Duck"})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("internal details", response.text)
        self.run.side_effect = subprocess.TimeoutExpired("robotctl", 5)
        self.assertEqual(self.client.post(self.url, json={"name": "Duck"}).status_code, 504)
