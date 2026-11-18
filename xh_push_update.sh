#!/usr/bin/env bash
# Build the editable factory kit. No board connection and no Gitee upload.
# Explicit `sh script.sh` ignores the shebang; switch before using Bash syntax.
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
artifact=''
apk=''
output=''
while (($#)); do
    case "$1" in
        --artifact|--apk|--output)
            (($# >= 2)) || { echo "$1 requires a path" >&2; exit 2; }
            case "$1" in
                --artifact) artifact=$2 ;;
                --apk) apk=$2 ;;
                --output) output=$2 ;;
            esac
            shift 2 ;;
        -h|--help)
            printf '%s\n' 'Usage: bash xh_push_update.sh [--artifact daemon-X.tar.zst] [--apk app.apk] [--output directory]' \
                'Default: build the full daemon bundle without signing, rebuild the APK in Windows/WSL,' \
                'then create ../../MicroDuck-VERSION-Direct-Update and its ZIP.' \
                'Existing output is never overwritten. ONNX/config files remain editable without checksums.'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
version=$(python3 -c 'import tomllib; print(tomllib.load(open("Cargo.toml", "rb"))["workspace"]["package"]["version"])')
if [[ -z "$artifact" ]]; then
    DUCK_RELEASE_VERSION="$version" DUCK_CHANGELOG_FILE="${DUCK_CHANGELOG_FILE:-docs/releases/daemon-v${version}.md}" \
        sh scripts/dev-push.sh --package-only --unsigned
    artifact="dist/daemon-${version}.tar.zst"
else
    version=$(tar --zstd -xOf "$artifact" version.toml | python3 -c 'import sys,tomllib; print(tomllib.loads(sys.stdin.read())["version"])')
    [[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Factory bundle must have a stable version.' >&2; exit 1; }
fi
if [[ -z "$apk" ]]; then
    command -v powershell.exe >/dev/null || { echo 'Use --apk /path/to/current.apk outside Windows/WSL.' >&2; exit 1; }
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w "$PWD/APP/android/build-apk.ps1")"
    apk=$(python3 -c 'import pathlib,re; s=pathlib.Path("APP/android/build-apk.ps1").read_text(encoding="utf-8-sig"); v=re.search(r"--version-name\x27,\x27([^\x27]+)\x27",s).group(1); print(f"APP/dist/MicroDuck-{v}.apk")')
fi
output=${output:-../../MicroDuck-${version}-Direct-Update}
python3 tools/factory-update/package.py --artifact "$artifact" --apk "$apk" --output "$output"
