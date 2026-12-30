#!/usr/bin/env bash
set -eo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

[ ! -f "$HOME/.cargo/env" ] || source "$HOME/.cargo/env"
if [ -f "$HOME/.local/share/duck-build/bin/activate" ]; then
  source "$HOME/.local/share/duck-build/bin/activate"
  export CARGO_ZIGBUILD_PYTHON_PATH="$VIRTUAL_ENV/bin/python"
fi

packages=(-p robotd -p mediad -p padd -p configd -p voiced -p updater -p robotctl)
args=()
target_dir=target/native
for arg in "$@"; do
  case "$arg" in
    --testlog)
      target_dir=target/native-testlog
      args+=(--features robotd/testlog)
      DUCK_REVISION=$(git rev-parse HEAD)
      if [ -n "$(git status --porcelain)" ]; then DUCK_REVISION+=-dirty; fi
      DUCK_BUILD_TIME=$(date -u +%FT%TZ)
      export DUCK_REVISION DUCK_BUILD_TIME
      continue
      ;;
    -p|--package|--package=*|-p?*|--workspace) packages=() ;;
  esac
  args+=("$arg")
done

# mediad and padd must link against the board's GStreamer/udev, not host libraries.
sysroot_env="$(sh scripts/cross-sysroot.sh | grep '^export')"
eval "$sysroot_env"

export CARGO_TARGET_DIR="$PWD/$target_dir"
export CARGO_PROFILE_RELEASE_INCREMENTAL=true
export CARGO_PROFILE_RELEASE_LTO=off
export CARGO_PROFILE_RELEASE_CODEGEN_UNITS=256

exec cargo board --locked --bins "${packages[@]}" "${args[@]}"
