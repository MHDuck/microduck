import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location("publish_gitee", Path(__file__).with_name("publish-gitee.py"))
publish = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publish)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.version = "0.10.6"
        self.revision = "a" * 40
        self.notes = "用户全量更新\n"
        self.artifact = self.directory / "daemon-0.10.6.tar.zst"
        self.artifact.write_bytes(b"signed archive fixture")
        self.manifest = {"version": self.version, "source_revision": self.revision,
                         "url": "https://gitee.com/offerexe/microduck_rust/releases/download/daemon-v0.10.6/daemon-0.10.6.tar.zst",
                         "size": self.artifact.stat().st_size, "sha256": publish.digest(self.artifact),
                         "changelog": self.notes}
        self.write_manifest()
        for name in ("daemon-0.10.6.tar.zst.minisig", "manifest.json.minisig", "0.10.6.manifest.json",
                     "0.10.6.manifest.json.minisig", "MicroDuck-0.1.12.apk"):
            (self.directory / name).write_bytes(b"fixture")

    def write_manifest(self):
        (self.directory / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def validate(self):
        return publish.validate_package(self.directory, self.version, self.revision, self.notes)

    def test_upload_allowlist_excludes_extra_files(self):
        (self.directory / "private.key").write_text("never upload")
        files = self.validate()
        self.assertEqual(len(files), 7)
        self.assertNotIn("private.key", [path.name for path in files])
        self.assertEqual(files[-1].name, "manifest.json")

    def test_modified_archive_is_rejected(self):
        self.artifact.write_bytes(b"tampered")
        with self.assertRaisesRegex(RuntimeError, "artifact differs"):
            self.validate()

    def test_old_revision_is_rejected(self):
        self.manifest["source_revision"] = "b" * 40
        self.write_manifest()
        with self.assertRaisesRegex(RuntimeError, "revision differs"):
            self.validate()

    def test_changed_release_notes_are_rejected(self):
        self.manifest["changelog"] = "different notes"
        self.write_manifest()
        with self.assertRaisesRegex(RuntimeError, "Release notes differ"):
            self.validate()

    def test_wrong_release_url_is_rejected(self):
        self.manifest["url"] = "daemon-0.10.6.tar.zst"
        self.write_manifest()
        with self.assertRaisesRegex(RuntimeError, "expected Gitee"):
            self.validate()

    def test_ambiguous_apk_is_rejected(self):
        (self.directory / "MicroDuck-0.1.9.apk").write_bytes(b"old")
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            self.validate()

    def test_missing_signature_is_rejected(self):
        (self.directory / "manifest.json.minisig").unlink()
        with self.assertRaisesRegex(RuntimeError, "Missing/empty"):
            self.validate()

    def test_duplicate_remote_attachment_is_rejected(self):
        item = {"name": self.artifact.name, "browser_download_url": "https://gitee.com/fixture"}
        with patch.object(publish.requests, "get") as get:
            with self.assertRaisesRegex(RuntimeError, "Missing/duplicate"):
                publish.verify_downloads([item, item], [self.artifact])
            get.assert_not_called()

    def test_remote_tampering_is_rejected_without_overwrite(self):
        item = {"name": self.artifact.name, "browser_download_url": "https://gitee.com/fixture"}
        with patch.object(publish.requests, "get") as get:
            response = get.return_value.__enter__.return_value
            response.ok = True
            response.iter_content.return_value = [b"old remote attachment"]
            with self.assertRaisesRegex(RuntimeError, "refusing overwrite"):
                publish.verify_downloads([item], [self.artifact])

    def test_api_errors_redact_token(self):
        class Response:
            ok = False
            status_code = 403
            text = "bad token top-secret"
        with self.assertRaisesRegex(RuntimeError, r"bad token \[redacted\]"):
            publish.checked(Response(), "top-secret")

    def test_public_release_cannot_be_overwritten(self):
        notes = self.directory / "notes.md"
        notes.write_text(self.notes, encoding="utf-8")
        def git(*args):
            return {("remote", "get-url", "origin"): "https://gitee.com/offerexe/microduck_rust",
                    ("status", "--porcelain"): "", ("rev-parse", "HEAD"): self.revision}[args]
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"prerelease": False, "target_commitish": self.revision}
        with patch.object(publish, "git", side_effect=git), patch.object(publish, "token", return_value="fixture"), \
             patch.object(publish.requests, "Session") as session, patch.object(publish.subprocess, "run") as run, \
             patch("sys.argv", ["publish-gitee.py", "--version", self.version, "--dist", str(self.directory), "--notes", str(notes)]):
            session.return_value.get.return_value = response
            with self.assertRaisesRegex(RuntimeError, "already public"):
                publish.main()
            session.return_value.post.assert_not_called()
            session.return_value.patch.assert_not_called()
            run.assert_not_called()

    def test_new_release_stays_prerelease_until_downloads_pass(self):
        notes = self.directory / "notes.md"
        notes.write_text(self.notes, encoding="utf-8")
        def git(*args):
            if args[0] == "ls-remote":
                return ""
            return {("remote", "get-url", "origin"): "https://gitee.com/offerexe/microduck_rust",
                    ("status", "--porcelain"): "", ("rev-parse", "HEAD"): self.revision}[args]
        def response(value=None, status=200):
            result = Mock(ok=status == 200, status_code=status)
            result.json.return_value = value
            return result
        with patch.object(publish, "git", side_effect=git), patch.object(publish, "token", return_value="fixture"), \
             patch.object(publish.requests, "Session") as session, patch.object(publish.requests, "get", return_value=response([])), \
             patch.object(publish.subprocess, "run"), \
             patch.object(publish, "verify_downloads", side_effect=RuntimeError("download mismatch")), \
             patch("sys.argv", ["publish-gitee.py", "--version", self.version, "--dist", str(self.directory),
                                "--notes", str(notes), "--public-key", "fixture.pub"]):
            api = session.return_value
            api.get.side_effect = [response(status=404), response([])]
            api.post.side_effect = [response({"id": 1}), *[response({}) for _ in range(7)]]
            with self.assertRaisesRegex(RuntimeError, "download mismatch"):
                publish.main()
            self.assertEqual(api.post.call_count, 8)
            self.assertEqual(api.post.call_args_list[0].kwargs["data"]["prerelease"], "true")
            api.patch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
