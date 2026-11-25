"""Exercise the customer packaging wrapper with no signing, network or board access."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.10.6"


@unittest.skipUnless(sys.platform == "linux", "Release scripts run on Linux/WSL")
class GiteeFactoryPreservationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="gitee factory 中文 ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.dist = self.root / "dist"
        self.write("xh_push_gitee.sh", (ROOT / "xh_push_gitee.sh").read_text())
        self.write("Cargo.toml", f'[workspace.package]\nversion = "{VERSION}"\n')
        self.write(f"docs/releases/daemon-v{VERSION}.md", "Test release notes\n")
        self.write("scripts/dev-push.sh", """#!/bin/sh
set -eu
[ "$#" -eq 1 ] && [ "$1" = --package-only ]
[ "$DUCK_RELEASE_VERSION" = 0.10.6 ]
[ -s "$DUCK_CHANGELOG_FILE" ]
printf '%s' "$DUCK_PACKAGE_OUT" > "$BUILD_PATH_LOG"
mkdir -p "$DUCK_PACKAGE_OUT"
printf 'fresh artifact' > "$DUCK_PACKAGE_OUT/daemon-0.10.6.tar.zst"
if [ "$FAIL_BUILD" = 1 ]; then echo 'fixture build failed' >&2; exit 42; fi
for name in manifest.json 0.10.6.manifest.json; do
    printf 'fresh manifest' > "$DUCK_PACKAGE_OUT/$name"
done
for name in manifest.json 0.10.6.manifest.json daemon-0.10.6.tar.zst; do
    printf 'fixture signature' > "$DUCK_PACKAGE_OUT/$name.minisig"
done
""")
        minisign = self.write("fake-bin/minisign", """#!/bin/sh
set -eu
[ "$#" -eq 4 ] && [ "$1" = -Vm ] && [ "$3" = -p ]
[ -s "$2" ] && [ -s "$2.minisig" ]
printf '%s\n' "$2" >> "$VERIFY_LOG"
""")
        minisign.chmod(0o755)
        for name, content in {
            "MicroDuck-Factory/bin/robotd": "tested factory binary",
            "MicroDuck-Factory/logs/production.log": "keep factory log",
            "MicroDuck-Factory/APP/MicroDuck.apk": "tested factory APK",
            "MicroDuck-Factory.zip": "tested factory ZIP",
            "MicroDuck-Factory-backups/previous/README.txt": "keep factory backup",
            "manifest.json": "previous customer manifest",
            f"{VERSION}.manifest.json": "previous version manifest",
            f"daemon-{VERSION}.tar.zst": "previous customer artifact",
            "MicroDuck-old.apk": "previous APK",
            "MicroDuck-selected.apk": "selected tested APK",
            "release-notes.txt": "keep customer notes",
        }.items():
            self.write(f"dist/{name}", content)
        self.original = self.snapshot()
        (self.root / "home").mkdir()
        self.env = {
            "HOME": str(self.root / "home"),
            "PATH": f"{self.root / 'fake-bin'}:/usr/bin:/bin",
            "BUILD_PATH_LOG": str(self.root / "build-path"),
            "VERIFY_LOG": str(self.root / "verify-log"),
            "DUCK_DEV_SECRET_KEY": str(self.root / "unused-test.key"),
            "DUCK_RELEASE_PUBLIC_KEY": str(self.root / "unused-test.pub"),
            "FAIL_BUILD": "0",
        }

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def snapshot(self):
        return {path.relative_to(self.dist).as_posix(): path.read_bytes()
                for path in self.dist.rglob("*") if path.is_file()}

    def run_wrapper(self):
        result = subprocess.run(
            ["bash", str(self.root / "xh_push_gitee.sh"), "--package-only",
             "--apk", "dist/MicroDuck-selected.apk"], cwd=self.root / "home",
            env=self.env, text=True, capture_output=True, timeout=10)
        output = Path((self.root / "build-path").read_text())
        self.assertFalse(output.is_relative_to(self.dist), "Build must be isolated from dist")
        self.assertFalse(output.parent.exists(), "Temporary artifacts must be cleaned up")
        return result

    def test_build_failure_preserves_all_existing_delivery_files(self):
        self.env["FAIL_BUILD"] = "1"
        result = self.run_wrapper()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("fixture build failed", result.stderr)
        self.assertEqual(self.snapshot(), self.original)
        self.assertFalse((self.root / "verify-log").exists())

    def test_publish_only_rejects_old_keyword_pair_before_contacting_gitee(self):
        (self.root / "speech").mkdir()
        for name in ("package.py", "prepare.py"):
            shutil.copyfile(ROOT / "speech" / name, self.root / "speech" / name)
        self.write("fixture/speech/catalog.json", '{"default":"old-model"}')
        self.write("fixture/speech/keywords_raw.txt", "word @word\n")
        self.write("fixture/speech/models/old-model/keywords_raw.txt", "word @word\r\n")
        artifact = self.dist / f"daemon-{VERSION}.tar.zst"
        subprocess.run(["tar", "--zstd", "-cf", artifact, "-C", self.root / "fixture", "speech"], check=True)
        before = self.snapshot()
        result = subprocess.run(["bash", self.root / "xh_push_gitee.sh", "--publish-only"],
                                cwd=self.root / "home", env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("packaged speech keywords differ", result.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_success_replaces_customer_artifacts_and_keeps_factory_and_selected_apk(self):
        result = self.run_wrapper()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        delivered = self.snapshot()
        for name, content in self.original.items():
            if name.startswith("MicroDuck-Factory") or name == "release-notes.txt":
                self.assertEqual(delivered[name], content, name)
        self.assertEqual(delivered[f"daemon-{VERSION}.tar.zst"], b"fresh artifact")
        for name in ("manifest.json", f"{VERSION}.manifest.json"):
            self.assertEqual(delivered[name], b"fresh manifest")
        for name in ("manifest.json", f"{VERSION}.manifest.json", f"daemon-{VERSION}.tar.zst"):
            self.assertEqual(delivered[f"{name}.minisig"], b"fixture signature")
        self.assertEqual(sorted(path.name for path in self.dist.glob("*.apk")),
                         ["MicroDuck-selected.apk"])
        self.assertEqual(delivered["MicroDuck-selected.apk"], b"selected tested APK")
        self.assertEqual((self.root / "verify-log").read_text().splitlines(),
                         ["dist/manifest.json", f"dist/{VERSION}.manifest.json",
                          f"dist/daemon-{VERSION}.tar.zst"])


if __name__ == "__main__":
    unittest.main()
