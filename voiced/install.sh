#!/bin/sh
# On the board: sudo sh install.sh /path/to/voiced [same-board-xiaozhi_config.json]
set -eu
cd_from=$(dirname "$0")
test "$(id -u)" = 0 || { echo 'Run with sudo.' >&2; exit 1; }
test "$#" -ge 1 && test "$#" -le 2 && test -f "$1" || {
    echo "usage: sudo sh $0 /path/to/voiced [same-board-xiaozhi_config.json]" >&2; exit 1;
}
getent group mediad >/dev/null
getent group audio >/dev/null
command -v aplay >/dev/null
python3 -c 'import ctypes; ctypes.CDLL("libopus.so.0")'
if ! id voiced >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --home-dir /var/lib/voiced --shell /usr/sbin/nologin voiced
fi
install -d -o root -g voiced -m 0750 /var/lib/voiced
test -d /etc/robot || install -d -m 0755 /etc/robot
install -d -m 0755 /opt/robot/voice/bin
if test -f /etc/robot/voiced.json; then
    test "$#" = 1 || { echo 'Existing voiced.json preserved. Remove the import argument to upgrade.' >&2; exit 1; }
    # Keep the board's cloud identity and settings when upgrading older versions.
    python3 - <<'PY'
import json, os, tempfile
from pathlib import Path

path = Path('/etc/robot/voiced.json')
cfg = json.loads(path.read_text())
if 'listen' in cfg or 'access_key' in cfg:
    cfg.pop('listen', None)
    cfg.pop('access_key', None)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as f:
        json.dump(cfg, f, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
PY
else
    python3 - "${2:-}" <<'PY'
from pathlib import Path
import json, os, socket, sys, uuid

old = json.loads(Path(sys.argv[1]).read_text()) if sys.argv[1] else {}
if sys.argv[1] and (old.get('device_id') in (None, '', 'unknown-device')
                    or old.get('client_id') in (None, '', 'unknown-client')):
    sys.exit('The imported file has no persistent device_id / client_id.')
device = old.get('device_id')
if not device:
    for _, nic in sorted(socket.if_nameindex()):
        net = Path('/sys/class/net') / nic
        if not (net / 'device').exists() or (net / 'type').read_text().strip() != '1':
            continue
        mac = (net / 'address').read_text().strip().lower()
        if len(mac) == 17 and mac != '00:00:00:00:00:00':
            device = mac
            break
if not device:
    sys.exit('No physical MAC. Check your network adapter or import this device’s existing config.')
cfg = dict(socket='/run/voiced/voice.sock',
    device_id=device, client_id=old.get('client_id') or str(uuid.uuid4()),
    ota_url=old.get('ota_url') or 'https://api.tenclass.net/xiaozhi/ota/',
    ws_url=old.get('ws_url') or 'wss://api.tenclass.net/xiaozhi/v1/',
    ws_token=old.get('ws_token', 'test-token'), playback_device='default')
os.umask(0o077)
with open('/etc/robot/voiced.json','x') as f:
    json.dump(cfg, f, indent=2)
    f.write('\n')
    f.flush()
    os.fsync(f.fileno())
PY
fi
chown root:voiced /etc/robot/voiced.json
chmod 0640 /etc/robot/voiced.json
install -m 0755 "$1" /opt/robot/voice/bin/voiced.new
mv -f /opt/robot/voice/bin/voiced.new /opt/robot/voice/bin/voiced
install -m 0644 "$cd_from/systemd/voiced.service" /etc/systemd/system/voiced.service
systemctl daemon-reload
systemctl enable voiced.service
systemctl restart voiced.service
systemctl is-active voiced.service
echo 'voiced installed (chat disabled). The matching mediad gateway is required. See the upgrade guide.'
