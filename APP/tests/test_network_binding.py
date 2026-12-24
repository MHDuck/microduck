"""Compile Android integration, run only pure Java policy tests with fake networks."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest


class NetworkBindingTests(unittest.TestCase):
    def test_route_selection_and_generation_owned_cleanup(self):
        javac, java = shutil.which("javac"), shutil.which("java")
        self.assertIsNotNone(javac, "JDK javac is required")
        self.assertIsNotNone(java, "JDK java is required")
        app = Path(__file__).resolve().parents[1]
        sdk = Path(os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME") or "D:/Android/SDK")
        android = sdk / "platforms/android-36/android.jar"
        self.assertTrue(android.is_file(), "Android API 36 SDK is required for the native compile check")
        sources = list((app / "android/app/src/main/java").rglob("*.java"))
        dependencies = [app / "android/third_party" / name / "classes.jar"
                        for name in ("vosk-android-0.3.75", "jna-5.18.1")]
        classpath = os.pathsep.join(map(str, [android, *dependencies]))
        tests = [app / "android/tests" / name for name in ("NetworkBindingTest.java", "WifiProfilesTest.java")]
        with tempfile.TemporaryDirectory(prefix="duck-network-binding-") as output:
            subprocess.run([javac, "-encoding", "UTF-8", "--release", "17", "-classpath", classpath,
                            "-d", output, *map(str, sources), *map(str, tests)], check=True, timeout=30, capture_output=True)
            result = subprocess.run([java, "-cp", output, "cn.microduck.controller.NetworkBindingTest"],
                                    check=True, timeout=15, capture_output=True, text=True)
            self.assertIn("fake networks only", result.stdout)
            subprocess.run([java, "-cp", output, "cn.microduck.controller.WifiProfilesTest"],
                           check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
