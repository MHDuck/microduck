#!/bin/sh
# From the repository root after bash build.sh -p voiced -p mediad
set -eu
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
bin=${1:-target/native/aarch64-unknown-linux-gnu/release}
dest=${2:-target/microduck-xiaozhi-arm64.tar.gz}
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
dir="$stage/microduck-xiaozhi"
mkdir -p "$dir/bin" "$dir/voiced/systemd" "$dir/docs/robot" "$dir/docs/design" "$(dirname "$dest")"
for exe in voiced mediad; do
    LC_ALL=C readelf -h "$bin/$exe" | grep -q 'Machine:.*AArch64' || exit 1
    install -m 0755 "$bin/$exe" "$dir/bin/$exe"
done
install -m 0755 voiced/install.sh voiced/voice_cli.py "$dir/voiced/"
install -m 0644 voiced/systemd/voiced.service "$dir/voiced/systemd/"
install -m 0644 docs/robot/app-xiaozhi-websocket.md docs/robot/xiaozhi-binding.md "$dir/docs/robot/"
install -m 0644 docs/design/xiaozhi-integration.md "$dir/docs/design/"
install -m 0644 LICENSE "$dir/"
git rev-parse HEAD > "$dir/REVISION"
(cd "$dir" && sha256sum REVISION LICENSE bin/* voiced/*.sh voiced/*.py voiced/systemd/* docs/*/*.md > SHA256SUMS)
tar -C "$stage" -czf "$stage/archive.tmp" microduck-xiaozhi
mv "$stage/archive.tmp" "$dest"
echo "$dest"
