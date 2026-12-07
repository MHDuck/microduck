"""Verify distributed model, libraries, assets and Android-compatible ZIP names."""
from pathlib import Path
import hashlib
import json
import re
import struct
import sys
from zipfile import ZipFile

app = Path(__file__).resolve().parents[1]
version = re.search(r"^\s*versionName\s+'([^']+)'", (app / "android/app/build.gradle").read_text(), re.MULTILINE)
apk = Path(sys.argv[1]) if len(sys.argv) > 1 else app / f"dist/MicroDuck-{version[1]}.apk"
assets = app / "android/app/src/main/assets"
digest = lambda data: hashlib.sha256(data).hexdigest()
with ZipFile(apk) as bundle, apk.open("rb") as raw:
    names = bundle.namelist()
    assert len(names) == len(set(names)), "Duplicate APK entries"
    for entry in bundle.infolist():
        assert "\\" not in entry.orig_filename, entry.orig_filename
        raw.seek(entry.header_offset)
        header = raw.read(30)
        assert header[:4] == b"PK\x03\x04"
        size = struct.unpack_from("<H", header, 26)[0]
        local_name = raw.read(size)
        assert b"\\" not in local_name, local_name
        assert local_name.decode("utf-8") == entry.filename
    checked = []
    for source in assets.rglob("*"):
        if source.is_file():
            name = "assets/" + source.relative_to(assets).as_posix()
            assert digest(bundle.read(name)) == digest(source.read_bytes()), name
            checked.append(name)
    for archive, folder in (("vosk-model-small-cn-0.22.zip", "speech-model-cn"), ("vosk-model-small-en-us-0.15.zip", "speech-model-en")):
        with ZipFile(app / "android/third_party" / archive) as model:
            for entry in model.infolist():
                if entry.is_dir():
                    continue
                name = f"assets/{folder}/" + entry.filename.split("/", 1)[1]
                assert digest(model.read(entry)) == digest(bundle.read(name)), name
    libraries = []
    for dependency in ("vosk-android-0.3.75", "jna-5.18.1"):
        with ZipFile(app / "android/third_party" / (dependency + ".aar")) as aar:
            for abi in ("arm64-v8a", "armeabi-v7a", "x86", "x86_64"):
                library = "libvosk.so" if dependency.startswith("vosk") else "libjnidispatch.so"
                name = f"lib/{abi}/{library}"
                assert digest(bundle.read(name)) == digest(aar.read(f"jni/{abi}/{library}")), name
                libraries.append(name)
    print(json.dumps({"apk": str(apk), "bytes": apk.stat().st_size,
                      "sha256": digest(apk.read_bytes()), "assets_checked": len(checked),
                      "libraries": libraries, "local_zip_paths": "PASS", "bundled_model": "PASS"}, indent=2))
