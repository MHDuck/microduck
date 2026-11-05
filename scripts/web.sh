#!/usr/bin/env bash
# Push only servo-web; restart it only if it was already running.
set -euo pipefail

usage() {
    echo 'Usage: bash scripts/web.sh [--install] [user@]host'
    echo '  --install  Install dependencies and the service first (also for a new board).'
    echo 'Running servo-web is restarted; stopped servo-web stays stopped. No board reboot.'
}
install=0
board=''
while [ "$#" -gt 0 ]; do
    case "$1" in
        --install) install=1 ;;
        -h|--help) usage; exit 0 ;;
        -*) usage >&2; exit 2 ;;
        *) [ -z "$board" ] || { usage >&2; exit 2; }; board=$1 ;;
    esac
    shift
done
[ -n "$board" ] || { usage >&2; exit 2; }
root=$(cd "$(dirname "$0")/.." && pwd)
ssh_options=(-o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=6 -o StrictHostKeyChecking=accept-new)
case "${board#*@}" in
    *:*) destination="${board%${board#*@}}[${board#*@}]" ;;
    *) destination=$board ;;
esac

echo '==> packaging servo-web from this checkout'
python3 "$root/tools/servo-web/package.py"
upload=".servo-web-update-$(date +%Y%m%d-%H%M%S)-$$"
ssh "${ssh_options[@]}" "$board" "mkdir -m 700 \"\$HOME/$upload\""
scp "${ssh_options[@]}" "$root/tools/servo-web/dist/servo-web-board.tar.gz" \
    "$root/tools/servo-web/dist/servo-web-board.tar.gz.sha256" "$destination:$upload/"

# Keep this body single-quote-free: it is passed as one quoted bash -c argument over SSH.
remote_body=$(cat <<'EOF'
set -euo pipefail
stage="$HOME/$upload"
cleanup() {
    rm -f "$stage/servo-web-board.tar.gz" "$stage/servo-web-board.tar.gz.sha256"
    rmdir "$stage"
}
trap cleanup EXIT
cd "$stage"
sha256sum -c servo-web-board.tar.gz.sha256
app="$HOME/microduck/tools/servo-web"
if [ "$install" = 0 ]; then
    if [ ! -x "$app/.venv/bin/python" ] ||
        [ "$(systemctl show servo-web.service -p WorkingDirectory --value)" != "$app" ]; then
        echo "servo-web is not installed here; re-run web.sh --install with the same board." >&2
        exit 1
    fi
fi
active=0
if systemctl is-active --quiet servo-web.service; then active=1; fi
if [ "$active" = 1 ] || [ "$install" = 1 ]; then sudo -v; fi
if [ "$active" = 1 ]; then sudo systemctl stop servo-web.service; fi
mkdir -p "$app"
tar -xzf servo-web-board.tar.gz -C "$app"
if [ "$install" = 1 ]; then bash "$app/deploy-board.sh" /dev/ttyS4 --install-only; fi
if [ "$active" = 1 ]; then
    sudo systemctl restart servo-web.service
    systemctl is-active --quiet servo-web.service
    echo "servo-web updated and restarted on port 8081. Refresh the browser."
else
    echo "servo-web updated; service remains stopped."
    echo "To start debugging: sudo systemctl restart servo-web"
fi
EOF
)
echo "==> uploading and updating servo-web on $board"
ssh -t "${ssh_options[@]}" "$board" "install=$install upload=$upload bash -c '$remote_body'"
echo "==> servo-web update complete: http://${destination#*@}:8081/"
