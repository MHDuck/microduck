"""Compile/run the Android-independent handshake without Android, BLE, or network."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class BleHandshakeTests(unittest.TestCase):
    def test_open_factory_custom_and_error_paths(self):
        javac, java = shutil.which("javac"), shutil.which("java")
        self.assertIsNotNone(javac, "JDK javac is required")
        self.assertIsNotNone(java, "JDK java is required")
        app = Path(__file__).resolve().parents[1]
        source = app / "android/app/src/main/java/cn/microduck/controller/BleHandshake.java"
        test = app / "android/tests/BleHandshakeTest.java"
        with tempfile.TemporaryDirectory(prefix="duck-handshake-") as output:
            subprocess.run([javac, "-encoding", "UTF-8", "-d", output, str(source), str(test)], check=True, timeout=30, capture_output=True)
            result = subprocess.run([java, "-cp", output, "cn.microduck.controller.BleHandshakeTest"], check=True, timeout=15,
                                    capture_output=True, text=True)
            self.assertIn("compatibility branches passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
