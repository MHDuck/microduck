#!/bin/sh
set -eu
cd "$(dirname "$0")"

board=radxa@192.168.2.248
build=no
testlog=no
scope=full
servo_web=no
install=no
bin_dir=${XH_BIN_DIR:-target/native/aarch64-unknown-linux-gnu/release}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --build) build=yes ;;
        --testlog) testlog=yes ;;
        --keyboard-only) scope=keyboard ;;
        --servo-web) servo_web=yes ;;
        --install) install=yes ;;
        -h|--help)
            printf '%s\n' \
                'Usage: sh xh_push.sh [--build] [--testlog] [user@host]' \
                '       sh xh_push.sh --keyboard-only [user@host]' \
                '       sh xh_push.sh --servo-web [--install] [[user@]host]' \
                'Default: upload robotd, mediad, padd, configd, voiced, policies/*.onnx, config and control/test scripts.' \
                '--build: rebuild all five daemons offline and deploy without policy recording.' \
                '--build --testlog: full build and deployment, with automatic APP and keyboard logs in ~/log.' \
                '--testlog alone: back up and replace only robotd and keyboard-control.py. Takes effect on the next robotd restart.' \
                '--keyboard-only: back up and replace only keyboard-control.py. Exit and relaunch keyboard control.' \
                '--servo-web: upload only servo-web. Default board: radxa@192.168.2.248.' \
                '--install: with --servo-web, install or refresh its dependencies and service.' \
                'Reuses the board login password for sudo when SSH asks for it.' \
                'Restarts configd, robotd and previously running mediad/padd; stopped clients stay stopped.' \
                'Temporarily unlocks immutable upload targets and restores their +i protection on exit.' \
                'Installs configd.service and the mediad audio-library StateDirectory drop-in; reloads systemd.' \
                'XH_BIN_DIR overrides target/native/aarch64-unknown-linux-gnu/release.'
            exit 0
            ;;
        -*) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
        *) board=$1 ;;
    esac
    shift
done

# Keep the password in a pipe until sudo needs it.
open_connection() {
    connection=$(mktemp -d /tmp/xh-push.XXXXXXXX)
    trap close_connection EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    mkfifo "$connection/password"
    cat > "$connection/askpass" <<'EOF'
#!/bin/bash
set +x
set -eu
printf '%s ' "$1" >/dev/tty
if [[ ${SSH_ASKPASS_PROMPT:-} == confirm ]]; then
    IFS= read -r answer </dev/tty
else
    IFS= read -rs answer </dev/tty
    printf '\n' >/dev/tty
    if [[ $1 == *[Pp]assword:* ]]; then
        printf '%s\n' "$answer" > "${0%/*}/password"
        : > "${0%/*}/used"
    fi
fi
printf '%s\n' "$answer"
EOF
    chmod 700 "$connection/askpass"
    exec 3<>"$connection/password"
    SSH_ASKPASS="$connection/askpass" SSH_ASKPASS_REQUIRE=force \
        command ssh -fNM -S "$connection/ssh" -o ControlPersist=5m -o NumberOfPasswordPrompts=1 \
        -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=6 "$board" 3>&-
}

close_connection() {
    if [ -S "$connection/ssh" ]; then
        command ssh -S "$connection/ssh" -O exit "$board" >/dev/null 2>&1 || :
    fi
    rm -f -- "$connection/ssh" "$connection/askpass" "$connection/password" "$connection/used"
    rmdir -- "$connection"
}

send_login_password() (
    set +x
    IFS= read -r login_password <&3
    printf '%s\n' "$login_password"
)

if [ "$scope" = keyboard ] && {
    [ "$build" = yes ] || [ "$testlog" = yes ] || [ "$servo_web" = yes ] || [ "$install" = yes ]
}; then
    echo '--keyboard-only cannot be combined with other deployment options.' >&2
    exit 2
fi
if [ "$servo_web" = yes ]; then
    if [ "$build" = yes ] || [ "$testlog" = yes ]; then
        echo '--servo-web cannot be combined with --build or --testlog.' >&2
        exit 2
    fi
    set -- "$board"
    if [ "$install" = yes ]; then set -- --install "$@"; fi
    open_connection
    export XH_PUSH_CONTROL_PATH="$connection/ssh"
    if [ -f "$connection/used" ]; then
        send_login_password | XH_PUSH_USE_LOGIN_PASSWORD=yes bash scripts/web.sh "$@" 3>&-
    else
        XH_PUSH_USE_LOGIN_PASSWORD=no bash scripts/web.sh "$@" 3>&-
    fi
    exit
fi
if [ "$install" = yes ]; then
    echo '--install requires --servo-web.' >&2
    exit 2
fi

daemons="robotd mediad padd configd voiced"
if [ "$scope" = keyboard ]; then
    daemons=""
elif [ "$testlog" = yes ]; then
    # systemd runs robotd as root. Save recordings for the account used by scp.
    case "$board" in
        *@*) export DUCK_TESTLOG_USER="${board%@*}" ;;
    esac
    bin_dir=target/native-testlog/aarch64-unknown-linux-gnu/release
    if [ "$build" = yes ]; then
        bash build.sh --offline --testlog
    else
        scope=testlog
        bash build.sh --offline --testlog -p robotd
        daemons=robotd
    fi
elif [ "$build" = yes ]; then
    bash build.sh --offline
    bin_dir=target/native/aarch64-unknown-linux-gnu/release
fi

for daemon in $daemons; do
    [ -f "$bin_dir/$daemon" ] || {
        printf 'Missing %s/%s; run sh xh_push.sh --build first.\n' "$bin_dir" "$daemon" >&2
        exit 1
    }
done
if [ "$scope" = keyboard ]; then
    set -- scripts/keyboard-control.py
elif [ "$scope" = testlog ]; then
    set -- "$bin_dir/robotd" scripts/keyboard-control.py
else
    for file in voiced/systemd/voiced.service tools/factory-update/Install-Board.py; do
        [ -s "$file" ] || { echo "Missing $file" >&2; exit 1; }
    done
    [ -f deploy/robotd.toml ] || { echo 'Missing deploy/robotd.toml' >&2; exit 1; }
    [ -f configd/systemd/configd.service ] || { echo 'Missing configd/systemd/configd.service' >&2; exit 1; }
    [ -f mediad/systemd/60-duck-audio.conf ] || { echo 'Missing mediad/systemd/60-duck-audio.conf' >&2; exit 1; }
    for script in keyboard-control.py duck-voice.py camera-detect-test.py standup-test.py capture-stand-calibration.py; do
        [ -f "scripts/$script" ] || { echo "Missing scripts/$script" >&2; exit 1; }
    done
    set -- policies/*.onnx
    [ -f "$1" ] || { echo 'No policies/*.onnx files' >&2; exit 1; }

    config_sha=$(sha256sum deploy/robotd.toml)
    config_sha=${config_sha%% *}
    configd_unit_sha=$(sha256sum configd/systemd/configd.service)
    configd_unit_sha=${configd_unit_sha%% *}
    set -- "$bin_dir/voiced" voiced/systemd/voiced.service tools/factory-update/Install-Board.py "$@"
    set -- "$bin_dir/robotd" "$bin_dir/mediad" "$bin_dir/padd" "$bin_dir/configd" deploy/robotd.toml \
        configd/systemd/configd.service mediad/systemd/60-duck-audio.conf \
        scripts/keyboard-control.py scripts/duck-voice.py scripts/camera-detect-test.py \
        scripts/standup-test.py scripts/capture-stand-calibration.py APP/board/duck_app_server.py \
        "$@"
fi
if [ -n "$daemons" ]; then binary_hashes=$(cd "$bin_dir" && sha256sum $daemons); fi
keyboard_sha=$(sha256sum scripts/keyboard-control.py)
keyboard_sha=${keyboard_sha%% *}
if [ "$scope" = full ]; then printf '==> source config: %s/deploy/robotd.toml\n' "$PWD"; fi
open_connection
ssh() {
    command ssh -o "ControlPath=$connection/ssh" -o ControlMaster=no -o BatchMode=yes "$@" 3>&-
}
echo "==> uploading to $board"
case "${board#*@}" in
    *:*) destination="${board%${board#*@}}[${board#*@}]" ;;
    *) destination=$board ;;
esac
incoming=".cache/xh-push/upload-$(date +%Y%m%d-%H%M%S)-$$"
ssh "$board" "mkdir -p .cache/xh-push && mkdir '$incoming'"
scp -o "ControlPath=$connection/ssh" -o ControlMaster=no -o BatchMode=yes \
    "$@" "$destination:$incoming/" 3>&-

if [ "$scope" = full ]; then
    # Verify the helper, unit and binary before running any voice installation steps.
    voice_hashes=$(sha256sum "$bin_dir/voiced" voiced/systemd/voiced.service tools/factory-update/Install-Board.py | sed 's|  .*/|  |')
    printf '%s\n' "$voice_hashes" | ssh "$board" "cd '$incoming' && sha256sum -c -"
fi

echo "==> installing on $board"
install_remote() {
    ssh "$1" "$board" "incoming='$incoming' use_login_password=$2 scope=$scope keyboard_sha=$keyboard_sha
"'
set -eu
incoming="$HOME/$incoming"
release=$(readlink -e /opt/robot/daemon/current)

if [ "$use_login_password" = yes ]; then
    set +x
    IFS= read -r login_password
    sudo() { printf "%s\n" "$login_password" | command sudo -S -p "" "$@"; }
fi
echo "==> authenticating sudo for installation"
sudo -v
if [ "$scope" = keyboard ]; then
    set -- "$release/scripts/keyboard-control.py"
    [ -f "$release/scripts/duck-voice.py" ] || {
        echo "Missing required $release/scripts/duck-voice.py" >&2
        exit 1
    }
    uploaded=$(sha256sum "$incoming/keyboard-control.py")
    [ "${uploaded%% *}" = "$keyboard_sha" ] || {
        echo "Upload verification failed for keyboard-control.py" >&2
        exit 1
    }
elif [ "$scope" = testlog ]; then
    set -- "$release/bin/robotd" "$release/scripts/keyboard-control.py"
else
    audio_dropin_dir=/etc/systemd/system/mediad.service.d
    audio_dropin="$audio_dropin_dir/60-duck-audio.conf"
    configd_unit=/etc/systemd/system/configd.service
    for directory in "$audio_dropin_dir" /var/lib/duck-audio; do
        if [ -L "$directory" ] || { [ -e "$directory" ] && [ ! -d "$directory" ]; }; then
            echo "Refusing invalid audio-library deployment directory: $directory" >&2
            exit 1
        fi
    done
    # Direct Update protects individual files in the resolved release, not the boot config.
    set -- /etc/robot/robotd.toml "$audio_dropin" "$configd_unit"
    companion=/opt/duck-app/duck_app_server.py
    if [ -f "$companion" ]; then set -- "$@" "$companion"; fi
    for daemon in robotd mediad padd configd voiced; do
        set -- "$@" "$release/bin/$daemon"
    done
    for model in "$incoming"/*.onnx; do
        set -- "$@" "$release/policies/${model##*/}"
    done
    for script in keyboard-control.py duck-voice.py camera-detect-test.py standup-test.py capture-stand-calibration.py; do
        set -- "$@" "$release/scripts/$script"
    done
fi
protected_targets=""
newline="
"
for target do
    case "$target" in *"$newline"*) echo "Unsupported newline in upload target" >&2; exit 1 ;; esac
    if [ -L "$target" ] || { [ -e "$target" ] && [ ! -f "$target" ]; }; then
        echo "Refusing non-regular upload target: $target" >&2
        exit 1
    fi
    if [ -f "$target" ]; then
        attrs=$(sudo lsattr -d "$target")
        case "${attrs%% *}" in
            *i*) protected_targets="${protected_targets}${target}${newline}" ;;
        esac
    fi
done
if [ "$scope" = full ]; then
    # Same identity, audio dependencies, backup and startup checks as factory and OTA.
    sudo python3 -I "$incoming/Install-Board.py" --voice-only "$incoming/voiced" "$incoming/voiced.service"
    sudo cmp "$incoming/voiced" /opt/robot/voice/bin/voiced
    sudo cmp "$incoming/voiced.service" /etc/systemd/system/voiced.service
fi
restore_file_locks() {
    status=$?
    trap - 0 HUP INT TERM
    while IFS= read -r target; do
        [ -n "$target" ] || continue
        echo "==> restoring immutable protection: $target"
        if ! sudo chattr +i "$target"; then
            echo "Failed to restore +i on $target; restore it manually before leaving the board" >&2
            status=1
        fi
    done <<EOF
$protected_targets
EOF
    exit "$status"
}
# Register before unlocking so errors and catchable interruptions restore protection too.
trap restore_file_locks 0
trap "exit 129" HUP
trap "exit 130" INT
trap "exit 143" TERM
while IFS= read -r target; do
    [ -n "$target" ] || continue
    echo "==> temporarily unlocking: $target"
    sudo chattr -i "$target"
done <<EOF
$protected_targets
EOF
if [ "$scope" != full ]; then
    backup=$(sudo mktemp -d "$release/.xh-$scope-backup.XXXXXXXX")
    sudo cp -p "$release/scripts/keyboard-control.py" "$backup/keyboard-control.py"
    if [ "$scope" = testlog ]; then
        sudo cp -p "$release/bin/robotd" "$backup/robotd"
        sudo install -m 755 "$incoming/robotd" "$backup/robotd.new"
    else
        previous=$(sudo sha256sum "$backup/keyboard-control.py")
        printf "==> 更新前板端脚本 SHA256=%.12s\n" "$previous"
        if command -v pgrep >/dev/null && pids=$(pgrep -f "^([^ ]*/)?python[0-9.]*[[:space:]]+.*keyboard-control[.]py([[:space:]]|$)"); then
            echo "==> 检测到键盘控制进程 PID=$pids，替换文件不会让这些进程加载新代码。"
        fi
    fi
    sudo install -m 644 "$incoming/keyboard-control.py" "$backup/keyboard.new"
    sudo mv -f "$backup/keyboard.new" "$release/scripts/keyboard-control.py"
    if [ "$scope" = testlog ] && ! sudo mv -f "$backup/robotd.new" "$release/bin/robotd"; then
        sudo cp -p "$backup/keyboard-control.py" "$release/scripts/keyboard-control.py"
        exit 1
    fi
    echo "==> installed $release/scripts/keyboard-control.py"
    echo "==> originals in $backup"
    exit 0
fi
for daemon in robotd mediad padd configd voiced; do
    sudo install -m 755 "$incoming/$daemon" "$release/bin/$daemon.xh-new"
done
for model in "$incoming"/*.onnx; do
    name=${model##*/}
    sudo install -m 644 "$model" "$release/policies/$name.xh-new"
done
sudo install -m 644 "$incoming/robotd.toml" /etc/robot/robotd.toml.xh-new
sudo install -D -m 644 "$incoming/configd.service" "$configd_unit.xh-new"
if [ -f "$companion" ]; then
    sudo cp -p "$companion" "$companion.xh-backup"
    sudo install -m 644 "$incoming/duck_app_server.py" "$companion.xh-new"
    sudo mv -f "$companion.xh-new" "$companion"
    sudo cmp "$incoming/duck_app_server.py" "$companion"
fi
echo "==> installing mediad audio-library write permissions"
sudo install -D -m 644 "$incoming/60-duck-audio.conf" "$audio_dropin.xh-new"
sudo install -D -m 644 "$incoming/keyboard-control.py" "$release/scripts/keyboard-control.py.xh-new"
sudo install -D -m 755 "$incoming/duck-voice.py" "$release/scripts/duck-voice.py.xh-new"
sudo install -D -m 755 "$incoming/camera-detect-test.py" "$release/scripts/camera-detect-test.py.xh-new"
sudo install -D -m 755 "$incoming/standup-test.py" "$release/scripts/standup-test.py.xh-new"
sudo install -D -m 755 "$incoming/capture-stand-calibration.py" "$release/scripts/capture-stand-calibration.py.xh-new"
if [ -f /etc/robot/robotd.toml ]; then
    sudo cp -p /etc/robot/robotd.toml /etc/robot/robotd.toml.xh-backup
fi
if [ -f "$configd_unit" ]; then
    sudo cp -p "$configd_unit" "$configd_unit.xh-backup"
fi

# Stop intent clients before replacing robotd; preserve deliberate keyboard-only operation.
restart_clients=""
for daemon in mediad padd; do
    if systemctl is-active --quiet "$daemon"; then
        restart_clients="$restart_clients $daemon"
    else
        echo "==> $daemon was not running; its binary will be updated and it will stay stopped"
    fi
done
sudo systemctl stop padd mediad robotd
for daemon in robotd mediad padd configd voiced; do
    sudo mv -f "$release/bin/$daemon.xh-new" "$release/bin/$daemon"
done
for model in "$incoming"/*.onnx; do
    name=${model##*/}
    sudo mv -f "$release/policies/$name.xh-new" "$release/policies/$name"
done
sudo mv -f /etc/robot/robotd.toml.xh-new /etc/robot/robotd.toml
sudo mv -f "$configd_unit.xh-new" "$configd_unit"
sudo mv -f "$audio_dropin.xh-new" "$audio_dropin"
sudo mv -f "$release/scripts/keyboard-control.py.xh-new" "$release/scripts/keyboard-control.py"
sudo mv -f "$release/scripts/duck-voice.py.xh-new" "$release/scripts/duck-voice.py"
sudo mv -f "$release/scripts/camera-detect-test.py.xh-new" "$release/scripts/camera-detect-test.py"
sudo mv -f "$release/scripts/standup-test.py.xh-new" "$release/scripts/standup-test.py"
sudo mv -f "$release/scripts/capture-stand-calibration.py.xh-new" "$release/scripts/capture-stand-calibration.py"
if systemctl is-active --quiet servo-web.service; then
    echo "==> stopping servo-web so robotd can own the servo bus"
    sudo systemctl stop servo-web.service
fi
sudo systemctl daemon-reload
echo "==> audio-library configuration loaded; mediad will manage /var/lib/duck-audio on startup"
# Load the restart RPC and its mediad authorization before restoring control clients.
sudo systemctl restart configd
systemctl is-active --quiet configd
sudo systemctl start robotd
systemctl is-active --quiet robotd
if [ -f "$companion" ] && systemctl is-active --quiet duck-app.service; then
    sudo systemctl restart duck-app.service
    systemctl is-active --quiet duck-app.service
fi
for daemon in $restart_clients; do
    sudo systemctl start "$daemon"
    systemctl is-active --quiet "$daemon"
done
'
}
if [ -f "$connection/used" ]; then
    send_login_password | install_remote -T yes
else
    install_remote -tt no
fi
exec 3>&-
if [ -n "$daemons" ]; then
    remote_binary_hashes=$(ssh "$board" "cd /opt/robot/daemon/current/bin && sha256sum $daemons")
    [ "$remote_binary_hashes" = "$binary_hashes" ] || {
        echo 'Binary verification failed: installed binaries differ from the local build' >&2
        printf 'Expected:\n%s\nInstalled:\n%s\n' "$binary_hashes" "$remote_binary_hashes" >&2
        exit 1
    }
fi
if [ "$scope" = full ]; then
    remote_config_sha=$(ssh "$board" 'sha256sum /etc/robot/robotd.toml')
    [ "${remote_config_sha%% *}" = "$config_sha" ] || {
        echo 'Config verification failed: /etc/robot/robotd.toml differs from local deploy/robotd.toml' >&2
        exit 1
    }
    remote_configd_unit_sha=$(ssh "$board" 'sha256sum /etc/systemd/system/configd.service')
    [ "${remote_configd_unit_sha%% *}" = "$configd_unit_sha" ] || {
        echo 'Service verification failed: installed configd.service differs from the local file' >&2
        exit 1
    }
fi
remote_keyboard_sha=$(ssh "$board" 'sha256sum /opt/robot/daemon/current/scripts/keyboard-control.py')
[ "${remote_keyboard_sha%% *}" = "$keyboard_sha" ] || {
    echo 'Keyboard script verification failed: installed keyboard-control.py differs from the local file' >&2
    exit 1
}
recording_status=0
if [ "$testlog" = yes ] && [ "$scope" = full ]; then
    # A healthy control loop can continue even if the recorder cannot open its file.
    # Check the current process as the downloading user before announcing success.
    ssh "$board" "python3 -I - '$incoming'" <<'PY' || recording_status=$?
import json, subprocess, sys, time
from pathlib import Path

since = Path(sys.argv[1]).stat().st_mtime_ns
directory = Path.home() / "log"
for attempt in range(20):
    pid = int(subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", "robotd"]))
    for path in sorted(directory.glob("walk-testlog-*.jsonl"), reverse=True):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_mtime_ns < since:
                continue
            with path.open("rb") as log:
                session = json.loads(log.readline(8192))
                header = json.loads(log.readline(8192))
        except (OSError, ValueError):
            continue
        if (isinstance(session, dict) and session.get("recorder") == "robotd"
                and isinstance(header, dict) and header.get("type") == "robotd"
                and pid > 0 and header.get("pid") == pid and header.get("schema") == 1
                and header.get("observation_len") == 61 and header.get("action_len") == 14):
            print(f"==> verified automatic testlog for robotd {pid}: {path}")
            sys.exit(0)
    time.sleep(0.25)
sys.exit("Automatic testlog verification failed. Check ~/log, free space and journalctl -u robotd.")
PY
fi
ssh "$board" "rm -f -- '$incoming/'* && rmdir -- '$incoming'"
[ "$recording_status" = 0 ] || exit "$recording_status"
if [ "$scope" = keyboard ]; then
    printf '==> verified keyboard-control.py SHA256=%.12s. Services unchanged.\n' "$keyboard_sha"
    echo '==> 托稳 Duck 后退出旧键盘控制并重新启动，核对启动时或按 L 显示的 SHA256。'
    echo '==> sudo python3 /opt/robot/daemon/current/scripts/keyboard-control.py'
    exit 0
fi
if [ "$scope" = testlog ]; then
    echo '==> verified diagnostic robotd and keyboard script SHA-256. Services unchanged.'
    echo '==> APP and keyboard logging starts on the next robotd restart (Enter in keyboard-control.py).'
    exit 0
fi
echo '==> verified: board config, robotd, mediad, padd, configd, voiced, configd.service and keyboard script SHA-256 match local files'
echo "==> uploaded robotd/mediad/padd/configd/voiced on $board; restarted configd, robotd and previously running clients"
if [ "$testlog" = yes ]; then
    echo '==> robotd records APP and keyboard telemetry automatically. No keyboard --testlog needed.'
    echo "==> download: sh Get-Walk-TestLog.sh $board"
elif [ "$build" = yes ]; then
    echo '==> policy recording disabled. Existing test logs are preserved.'
fi
echo '==> Optional keyboard control: sudo python3 /opt/robot/daemon/current/scripts/keyboard-control.py'
