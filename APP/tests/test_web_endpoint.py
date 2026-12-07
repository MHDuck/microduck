"""Compile/run native web discovery with fake HTTP and no Android or hardware."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class WebEndpointTests(unittest.TestCase):
    def test_existing_web_entry_and_failure_limits(self):
        javac, java = shutil.which("javac"), shutil.which("java")
        self.assertIsNotNone(javac, "JDK javac is required")
        self.assertIsNotNone(java, "JDK java is required")
        app = Path(__file__).resolve().parents[1]
        source = app / "android/app/src/main/java/cn/microduck/controller/WebEndpoint.java"
        test = app / "android/tests/WebEndpointTest.java"
        with tempfile.TemporaryDirectory(prefix="duck-web-endpoint-") as output:
            subprocess.run([javac, "-encoding", "UTF-8", "-d", output, str(source), str(test)],
                           check=True, timeout=30, capture_output=True)
            result = subprocess.run([java, "-cp", output, "cn.microduck.controller.WebEndpointTest"],
                                    check=True, timeout=15, capture_output=True, text=True)
            self.assertIn("fake-HTTP branches passed; no sockets opened", result.stdout)


if __name__ == "__main__":
    unittest.main()
