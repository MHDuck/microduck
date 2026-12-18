#!/usr/bin/env bash
# Explicit `sh script.sh` ignores the shebang; switch before using Bash syntax.
if [ -z "${BASH_VERSION:-}" ]; then
    exec bash "$0" "$@"
fi
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

usage() {
    cat <<'EOF'
Usage: bash xh_push_gitee.sh [--package-only | --publish-only] [--apk FILE] [--notes FILE]
Rebuild the complete daemon and Android APK, then publish a new Gitee release.
--package-only: build/sign into dist without contacting a board or publishing.
--publish-only: publish the existing dist package without rebuilding it.
--apk FILE: use this already-tested APK instead of rebuilding with Windows PowerShell.
--notes FILE: release notes; default docs/releases/daemon-v<VERSION>.md.
Version comes from Cargo.toml. Bump it and commit changes before a real publication.
Environment: DUCK_DEV_SECRET_KEY, DUCK_RELEASE_PUBLIC_KEY, GITEE_TOKEN / GITEE_TOKEN_FILE.
DUCK_BUILD_TESTLOG=1 enables automatic robotd APP and keyboard recording when rebuilding (default off).
Requires Linux/WSL build tools, python3 with requests, and minisign.
EOF
}

mode=all
apk=
notes=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --package-only|--publish-only)
            [ "$mode" = all ] || { echo 'Choose only one packaging mode.' >&2; exit 2; }
            mode=${1#--}
            ;;
        --apk|--notes)
            [ "$#" -ge 2 ] || { echo "$1 needs a path." >&2; exit 2; }
            if [ "$1" = --apk ]; then apk=$2; else notes=$2; fi
            shift
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

[ ! -f "$HOME/.cargo/env" ] || . "$HOME/.cargo/env"
version=$(python3 -c 'import tomllib; print(tomllib.load(open("Cargo.toml", "rb"))["workspace"]["package"]["version"])')
notes=${notes:-docs/releases/daemon-v${version}.md}
[ -s "$notes" ] || { echo "Write release notes first: $notes" >&2; exit 1; }
export DUCK_DEV_SECRET_KEY=${DUCK_DEV_SECRET_KEY:-$HOME/.duck-keys/local.dev.key}
public_key=${DUCK_RELEASE_PUBLIC_KEY:-${DUCK_DEV_SECRET_KEY%.key}.pub}
command -v minisign >/dev/null || { echo 'Install minisign first (sudo apt install minisign).' >&2; exit 1; }

if [ "$mode" = publish-only ]; then
    python3 speech/package.py --check-artifact "dist/daemon-${version}.tar.zst"
fi
if [ "$mode" != package-only ]; then
    python3 scripts/publish-gitee.py --preflight --version "$version" --dist dist --notes "$notes"
fi
if [ "$mode" != publish-only ]; then
    if [ -z "$apk" ]; then
        command -v powershell.exe >/dev/null || { echo 'Use --apk FILE on Linux, or run from WSL with Windows PowerShell.' >&2; exit 1; }
        apk_version=$(python3 -c 'import re; from pathlib import Path; print(re.search(r"--version-name\x27,\x27([^\x27]+)", Path("APP/android/build-apk.ps1").read_text()).group(1))')
        powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w "$PWD/APP/android/build-apk.ps1")"
        apk="APP/dist/MicroDuck-${apk_version}.apk"
    fi
    [ -f "$apk" ] || { echo "APK not found: $apk" >&2; exit 1; }
    # Build apart from dist so the factory kit and a failed previous release stay intact.
    apk_copy=$(mktemp -d)
    trap 'rm -rf -- "$apk_copy"' EXIT
    cp -- "$apk" "$apk_copy/$(basename -- "$apk")"
    DUCK_RELEASE_VERSION="$version" DUCK_CHANGELOG_FILE="$notes" \
        DUCK_PACKAGE_OUT="$apk_copy/artifacts" sh scripts/dev-push.sh --package-only
    mkdir -p dist
    cp -- "$apk_copy/artifacts/"* dist/
    # The customer release has exactly one selected APK; factory APKs live in their own folder.
    for previous_apk in dist/*.apk; do
        [ ! -f "$previous_apk" ] || rm -- "$previous_apk"
    done
    cp -- "$apk_copy/$(basename -- "$apk")" dist/
elif [ -n "$apk" ]; then
    [ -f "$apk" ] || { echo "APK not found: $apk" >&2; exit 1; }
    if [ "$(realpath "$apk")" != "$(realpath -m "dist/$(basename -- "$apk")")" ]; then cp -- "$apk" dist/; fi
fi

for file in manifest.json "$version.manifest.json" "daemon-$version.tar.zst"; do
    minisign -Vm "dist/$file" -p "$public_key"
done
if [ "$mode" = package-only ]; then
    echo "Signed user package and APK: $PWD/dist"
else
    python3 scripts/publish-gitee.py --version "$version" --dist dist --notes "$notes" --public-key "$public_key"
fi
