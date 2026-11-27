#!/bin/sh
set -eu

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
    printf 'Usage: sh %s [user@host]\n' "$0"
    exit 0
fi
if [ "$#" -gt 1 ]; then
    printf 'Usage: sh %s [user@host]\n' "$0" >&2
    exit 2
fi
board="${1:-radxa@radxa.local}"
if ! command -v scp >/dev/null 2>&1; then
    printf 'OpenSSH client (scp) is required.\n' >&2
    exit 1
fi

script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
output="$script_dir/logs"
umask 077
mkdir -p -- "$output"
staging=$(mktemp -d "$output/.download.XXXXXX")
trap 'rm -rf -- "$staging"' EXIT

if scp -o ConnectTimeout=8 -- "$board:log/walk-testlog-*.jsonl" "$staging/"; then
    mv -f -- "$staging"/walk-testlog-*.jsonl "$output/"
    printf 'Logs saved in %s\n' "$output"
else
    printf 'Download failed. Check the board address and that recording has been saved.\n' >&2
    exit 1
fi
