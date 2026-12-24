#!/usr/bin/env bash
# Limit the web service to the two identity commands. The literal -- keeps a
# leading dash in the positional name from becoming a robotctl option.
set -euo pipefail
user=${1:?Missing servo-web service user}
uid=$(id -u -- "$user")
[[ "$uid" =~ ^[0-9]+$ ]] || exit 1
ctl=/opt/robot/daemon/current/bin/robotctl
rule="#$uid ALL=(btd:robot) NOPASSWD: $ctl system info --json, $ctl system set-name --json -- *"
printf '%s\n' "$rule" | /usr/sbin/visudo -cf - >&2
if [[ ${2:-} == --print ]]; then
    printf '%s\n' "$rule"
    exit 0
fi
target=/etc/sudoers.d/servo-web-name
temp=$(mktemp)
trap 'rm -f "$temp"' EXIT
printf '%s\n' "$rule" > "$temp"
elevate=()
if (( EUID != 0 )); then elevate=(sudo); fi
if [[ -f "$target" ]]; then
    if "${elevate[@]}" cmp -s "$temp" "$target"; then exit 0; fi
    attributes=$("${elevate[@]}" lsattr -d "$target")
    if [[ ${attributes%% *} == *i* ]]; then
        trap 'rm -f "$temp"; "${elevate[@]}" chattr +i "$target"' EXIT
        "${elevate[@]}" chattr -i "$target"
    fi
fi
"${elevate[@]}" install -o root -g root -m 0440 "$temp" "$target"
