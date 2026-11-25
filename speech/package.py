"""Check the speech assets on the build host before distributing a daemon release."""
import argparse
import json
from pathlib import Path
import subprocess

from prepare import ROOT, catalog, verify


def model_includes():
    model_id, spec = catalog()
    model = ROOT / "models" / model_id
    verify(model, model_id, spec)
    raw = "keywords_raw.txt"
    source = (ROOT / raw).read_bytes()
    prepared = (model / raw).read_bytes()
    if source.replace(b"\r\n", b"\n") != prepared.replace(b"\r\n", b"\n"):
        raise ValueError("Speech keywords changed; run speech/.venv/bin/python speech/prepare.py before packaging")

    # Both archive entries need the exact bytes hashed when the keywords were compiled.
    directory = f"speech/models/{model_id}"
    yield f"{directory}/{raw}=speech/{raw}"
    names = [spec[key] for key in ("encoder", "decoder", "joiner", "tokens", "lexicon")]
    for name in [*names, raw, "keywords.txt", "manifest.json"]:
        path = f"{directory}/{name}"
        yield f"{path}={path}"


def check_artifact(artifact):
    # A reused archive can come from an older build. Inspect its own catalog and
    # files without extracting or running any code from the archive.
    def member(name):
        return subprocess.check_output(["tar", "--zstd", "-xOf", artifact, f"speech/{name}"])

    model_id = json.loads(member("catalog.json"))["default"]
    if member("keywords_raw.txt") != member(f"models/{model_id}/keywords_raw.txt"):
        raise ValueError(f"{artifact}: packaged speech keywords differ; rebuild the daemon archive before distribution")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ota-includes", action="store_true", help="Verify model hashes and print the release file list")
    mode.add_argument("--check-artifact", type=Path, help="Check the keyword pair in an existing daemon tar.zst")
    args = parser.parse_args()
    try:
        if args.check_artifact:
            check_artifact(args.check_artifact)
        else:
            print(*model_includes(), sep="\n")
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Speech package check failed: {error}\n")
