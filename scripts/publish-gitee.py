#!/usr/bin/env python3
"""Publish only verified release files; a failed prerelease can be resumed safely."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import requests

ROOT = Path(__file__).resolve().parents[1]
REPO = "offerexe/microduck_rust"
BASE = f"https://gitee.com/api/v5/repos/{REPO}"


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def token():
    value = os.environ.get("GITEE_TOKEN", "").strip()
    if value:
        return value
    configured = os.environ.get("GITEE_TOKEN_FILE")
    candidates = [Path(configured)] if configured else [
        Path.home() / ".gitee-ota-token", Path("/mnt/c/Users/Administrator/.gitee-ota-token")]
    for path in candidates:
        if path.is_file():
            value = path.read_text(encoding="utf-8-sig").strip()
            if value:
                return value
    raise RuntimeError("Set GITEE_TOKEN or GITEE_TOKEN_FILE (token is never stored in the package).")


def checked(response, secret=""):
    if not response.ok:
        # Do not echo request bodies, headers, or URLs containing authentication.
        message = response.text[:400]
        if secret:
            message = message.replace(secret, "[redacted]")
        raise RuntimeError(f"Gitee HTTP {response.status_code}: {message}")
    return response.json()


def validate_package(directory, version, revision, notes):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    expected = f"https://gitee.com/{REPO}/releases/download/daemon-v{version}/daemon-{version}.tar.zst"
    if manifest.get("version") != version or manifest.get("source_revision") != revision:
        raise RuntimeError("Package version/revision differs from Cargo.toml/HEAD; rebuild after committing.")
    if manifest.get("url") != expected:
        raise RuntimeError("Package does not point to the expected Gitee release.")
    if manifest.get("changelog", "").strip() != notes.strip():
        raise RuntimeError("Release notes differ from the signed manifest; rebuild the package.")
    artifact = directory / f"daemon-{version}.tar.zst"
    if artifact.stat().st_size != manifest.get("size") or digest(artifact) != manifest.get("sha256"):
        raise RuntimeError("Daemon artifact differs from its signed manifest.")
    apks = list(directory.glob("*.apk"))
    if len(apks) != 1:
        raise RuntimeError("dist must contain exactly one explicitly selected APK.")
    files = [artifact, Path(str(artifact) + ".minisig"), apks[0],
             directory / f"{version}.manifest.json", directory / f"{version}.manifest.json.minisig",
             directory / "manifest.json.minisig", directory / "manifest.json"]
    for path in files:
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f"Missing/empty release file: {path.name}")
    return files


def verify_downloads(attachments, files):
    for path in files:
        matches = [item for item in attachments if item["name"] == path.name]
        if len(matches) != 1:
            raise RuntimeError(f"Missing/duplicate attachment: {path.name}")
        url = matches[0]["browser_download_url"]
        if not url.startswith("https://"):
            raise RuntimeError(f"Non-HTTPS attachment: {path.name}")
        downloaded = hashlib.sha256()
        with requests.get(url, timeout=(30, 300), stream=True) as response:
            if not response.ok:
                raise RuntimeError(f"Anonymous download failed: {path.name}, HTTP {response.status_code}")
            for chunk in response.iter_content(1024 * 1024):
                downloaded.update(chunk)
        if downloaded.hexdigest() != digest(path):
            raise RuntimeError(f"Remote attachment differs; refusing overwrite: {path.name}")
        print(f"Anonymous download verified: {path.name}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--notes", type=Path, required=True)
    parser.add_argument("--public-key", type=Path)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", args.version):
        raise RuntimeError("Use a stable major.minor.patch version.")
    if git("remote", "get-url", "origin").removesuffix(".git") != f"https://gitee.com/{REPO}":
        raise RuntimeError("origin differs from the configured OTA repository; it was not changed.")
    if git("status", "--porcelain"):
        raise RuntimeError("Commit source, scripts and release notes before publishing; no files are auto-committed.")
    revision = git("rev-parse", "HEAD")
    tag = "daemon-v" + args.version
    notes = args.notes.read_text(encoding="utf-8")
    if not notes.strip() or len(notes.encode("utf-8")) > 4096:
        raise RuntimeError("Release notes must be nonempty UTF-8 and at most 4096 bytes.")
    secret = token()
    api = requests.Session()
    api.headers["Authorization"] = "Bearer " + secret
    response = api.get(BASE + "/releases/tags/" + tag, timeout=30)
    release = None if response.status_code == 404 else checked(response, secret)
    if release:
        if not release.get("prerelease"):
            raise RuntimeError(f"{tag} is already public; bump Cargo.toml instead of replacing it.")
        if release.get("target_commitish") != revision:
            raise RuntimeError("Existing prerelease points to another revision; refusing to replace it.")
    remote_tags = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
    if remote_tags:
        entries = dict(line.split()[::-1] for line in remote_tags.splitlines())
        target = entries.get(f"refs/tags/{tag}^{{}}", entries.get(f"refs/tags/{tag}"))
        if target != revision:
            raise RuntimeError("Remote tag points to another commit; refusing to replace it.")
    if args.preflight:
        print(f"Publication preflight OK: {tag}")
        return
    files = validate_package(args.dist, args.version, revision, notes)
    if not args.public_key:
        raise RuntimeError("--public-key is required to verify package signatures.")
    for name in ("manifest.json", f"{args.version}.manifest.json", f"daemon-{args.version}.tar.zst"):
        subprocess.run(["minisign", "-Vm", str(args.dist / name), "-p", str(args.public_key)], check=True)
    if not remote_tags:
        subprocess.run(["git", "push", "origin", f"{revision}:refs/tags/{tag}"], cwd=ROOT, check=True)
    details = {"access_token": secret, "tag_name": tag, "name": f"MicroDuck {args.version}",
               "body": notes, "target_commitish": revision, "prerelease": "true"}
    if not release:
        release = checked(api.post(BASE + "/releases", data=details, timeout=30), secret)
    release_url = f"{BASE}/releases/{release['id']}"
    attachments = checked(api.get(release_url + "/attach_files", params={"per_page": 100}, timeout=30), secret)
    expected_names = {path.name for path in files}
    if any(item["name"] not in expected_names for item in attachments):
        raise RuntimeError("Prerelease has unexpected attachments; refusing to publish mixed content.")
    for path in files:
        if any(item["name"] == path.name for item in attachments):
            print(f"Resume: will verify existing {path.name}", flush=True)
            continue
        print(f"Uploading {path.name} ({path.stat().st_size} bytes)", flush=True)
        with path.open("rb") as stream:
            # urllib3 also uses the connect timeout while sending the large request body.
            checked(api.post(release_url + "/attach_files", data={"access_token": secret},
                             files={"file": (path.name, stream, "application/octet-stream")}, timeout=(600, 600)), secret)
    # Use the same anonymous endpoints as customer boards before making the release visible to OTA.
    attachments = checked(requests.get(release_url + "/attach_files", params={"per_page": 100}, timeout=30))
    verify_downloads(attachments, files)
    details["prerelease"] = "false"
    published = checked(api.patch(release_url, data=details, timeout=30), secret)
    if published.get("prerelease") is not False:
        raise RuntimeError("Gitee did not confirm publication.")
    public = checked(requests.get(BASE + "/releases/tags/" + tag, timeout=30))
    if public.get("prerelease") is not False or public.get("target_commitish") != revision:
        raise RuntimeError("Anonymous release query did not confirm the expected public revision.")
    print(f"Published: https://gitee.com/{REPO}/releases/tag/{tag}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, requests.RequestException, subprocess.CalledProcessError) as exc:
        print(f"Publication stopped: {exc}", file=sys.stderr)
        sys.exit(1)
