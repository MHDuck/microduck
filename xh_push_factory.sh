#!/usr/bin/env bash
# Build a Windows factory kit locally; never connect to a board or publish a release.
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

artifact=''
apk=''
output='dist/MicroDuck-Factory'
while (($#)); do
    case "$1" in
        --artifact|--apk|--output)
            (($# >= 2)) && [[ -n "$2" ]] || { echo "$1 requires a path" >&2; exit 2; }
            case "$1" in
                --artifact) artifact=$2 ;;
                --apk) apk=$2 ;;
                --output) output=$2 ;;
            esac
            shift 2 ;;
        -h|--help)
            printf '%s\n' \
                'Usage: bash xh_push_factory.sh [--artifact daemon-X.tar.zst] [--apk app.apk] [--output directory]' \
                'Default: rebuild the complete board package and Android APK in WSL, then generate' \
                'dist/MicroDuck-Factory/ and dist/MicroDuck-Factory.zip for Windows deployment.' \
                '--artifact: reuse a full factory artifact containing mediad, voiced and voiced.service.' \
                '--apk: use an explicitly selected, tested APK instead of rebuilding it.' \
                'Factory builds always compile robotd without testlog. --artifact reuses an existing build as-is.' \
                '--output: choose another factory directory (paths are relative to this repository).' \
                'The old kit and ZIP are replaced without keeping backups. Save any edits or logs first.' \
                'No signing key, Gitee token, Git tag/push or robot connection is needed.'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

for command in python3 zstd; do
    command -v "$command" >/dev/null || { echo "Missing build tool: $command" >&2; exit 1; }
done
[[ -z "$artifact" || -s "$artifact" ]] || { echo "Artifact not found or empty: $artifact" >&2; exit 1; }
[[ -z "$apk" || -s "$apk" ]] || { echo "APK not found or empty: $apk" >&2; exit 1; }
if [[ -n "$artifact" ]]; then
    python3 speech/package.py --check-artifact "$artifact"
fi
if [[ -z "$apk" ]]; then
    command -v powershell.exe >/dev/null && command -v wslpath >/dev/null || {
        echo 'Run in WSL with Windows PowerShell, or supply --apk /path/to/tested.apk.' >&2
        exit 1
    }
fi

# The shared release recipe normally recreates dist. Isolate this build so existing kits,
# explicit input artifacts and customer release files survive both success and failure.
mkdir -p target
work=$(mktemp -d "$PWD/target/factory-package.XXXXXX")
trap 'rm -rf -- "$work"' EXIT
if [[ -z "$apk" ]]; then
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w "$PWD/APP/android/build-apk.ps1")"
    apk=$(python3 -c 'import pathlib,re; s=pathlib.Path("APP/android/build-apk.ps1").read_text(encoding="utf-8-sig"); v=re.search(r"--version-name\x27,\x27([^\x27]+)\x27",s).group(1); print(f"APP/dist/MicroDuck-{v}.apk")')
fi
[[ -s "$apk" ]] || { echo "APK not found or empty: $apk" >&2; exit 1; }
if [[ -z "$artifact" ]]; then
    version=$(python3 -c 'import tomllib; print(tomllib.load(open("Cargo.toml", "rb"))["workspace"]["package"]["version"])')
    # A developer shell may still have automatic recording enabled.
    DUCK_BUILD_TESTLOG=0 \
        DUCK_RELEASE_VERSION="$version" \
        DUCK_CHANGELOG_FILE="${DUCK_CHANGELOG_FILE:-docs/releases/daemon-v${version}.md}" \
        DUCK_PACKAGE_OUT="$work/artifacts" \
        sh scripts/dev-push.sh --package-only --unsigned
    artifact="$work/artifacts/daemon-${version}.tar.zst"
fi

python3 tools/factory-update/package.py --artifact "$artifact" --apk "$apk" --output "$output" --replace
printf '%s\n' 'Factory kit ready. Give the complete folder or ZIP to the factory.' \
    'Double-click Update-MicroDuck.cmd to install and start voiced with chat initially disabled.' \
    'Quick mode does not install or upgrade voiced.' \
    'Double-click Update-MicroDuck-Quick.cmd to update robotd, mediad, configd, configd.service, robotd.toml, scripts/keyboard-control.py, policies/*.onnx and the packaged servo-web files.'
