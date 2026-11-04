"""OTA Python modules: preflight failure and rollback paths, without robot hardware."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class FeatureRuntimeTests(unittest.TestCase):
    def test_preflight_only_links_runtime_after_both_checks_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "speech").mkdir()
            runtimes = [root / "speech-env", root / "vision-env"]
            for runtime in runtimes:
                (runtime / "bin").mkdir(parents=True)
                python = runtime / "bin/python"
                python.write_text("#!/bin/sh\nexit 0\n")
                python.chmod(0o755)
            command = ["sh", str(ROOT / "scripts/check-feature-runtime.sh"), *map(str, runtimes)]
            # A missing or broken vision dependency must leave speech/.venv untouched.
            vision_python = runtimes[1] / "bin/python"
            vision_python.write_text("#!/bin/sh\nexit 42\n")
            self.assertEqual(subprocess.run(command, cwd=root, capture_output=True).returncode, 42)
            self.assertFalse((root / "speech/.venv").is_symlink())
            vision_python.write_text("#!/bin/sh\nexit 0\n")
            self.assertEqual(subprocess.run(command, cwd=root, capture_output=True).returncode, 0)
            self.assertEqual((root / "speech/.venv").resolve(), runtimes[0])
            vision_python.unlink()
            result = subprocess.run(command, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("provision speech/vision first", result.stderr)

    def test_vision_launches_release_and_falls_back_after_rollback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            release = root / "current/vision_follow/serve.py"
            legacy = root / "legacy/serve.py"
            for source in [release, legacy]:
                source.parent.mkdir(parents=True)
                source.write_text("stub")
            python = root / "python"
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            python.chmod(0o755)
            launcher = (ROOT / "scripts/robot-vision").read_text()
            launcher = launcher.replace("/opt/robot/daemon/current/vision_follow/serve.py", str(release))
            launcher = launcher.replace("/home/radxa/microduck-vision/serve.py", str(legacy))
            launcher = launcher.replace("/home/radxa/microduck-vision/.venv/bin/python", str(python))
            script = root / "launch"
            script.write_text(launcher)
            for expected in [release, legacy]:
                result = subprocess.run(["sh", str(script), "--marker-mm", "50"], capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.splitlines(), [str(expected), "--marker-mm", "50"])
                if release.exists():
                    release.unlink()


if __name__ == "__main__":
    unittest.main()
