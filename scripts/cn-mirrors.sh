#!/bin/sh
# Source for download defaults; run with --apt as root before the first apt operation.
export PIP_INDEX_URL="${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"
export UV_DEFAULT_INDEX="${UV_DEFAULT_INDEX:-$PIP_INDEX_URL}"
export UV_INDEX_URL="${UV_INDEX_URL:-$UV_DEFAULT_INDEX}"
export UV_PYTHON_INSTALL_MIRROR="${UV_PYTHON_INSTALL_MIRROR:-https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone}"
export RUSTUP_DIST_SERVER="${RUSTUP_DIST_SERVER:-https://rsproxy.cn}"
export RUSTUP_UPDATE_ROOT="${RUSTUP_UPDATE_ROOT:-https://rsproxy.cn/rustup}"
export DUCK_DEBIAN_MIRROR="${DUCK_DEBIAN_MIRROR:-https://mirrors.tuna.tsinghua.edu.cn/debian}"
export PIP_TIMEOUT="${PIP_TIMEOUT:-90}" PIP_RETRIES="${PIP_RETRIES:-8}" PIP_RESUME_RETRIES="${PIP_RESUME_RETRIES:-8}"

configure_apt_mirrors() {
    for source in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
        [ -f "$source" ] || continue
        # Keep suites, components, signing keys and unrelated vendor repositories intact.
        mirror_tmp=$(mktemp) || return 1
        if ! sed -E \
            -e 's@https?://(deb|ftp([.][A-Za-z0-9-]+)?)\.debian\.org(/|[[:space:]]|$)@https://mirrors.tuna.tsinghua.edu.cn\3@g' \
            -e 's@https?://security\.debian\.org(/debian-security|/debian)?/?([[:space:]]|$)@https://mirrors.tuna.tsinghua.edu.cn/debian-security\2@g' \
            -e 's@https?://(([A-Za-z0-9-]+\.)?archive|security)\.ubuntu\.com/ubuntu([/[:space:]]|$)@https://mirrors.tuna.tsinghua.edu.cn/ubuntu\3@g' \
            -e 's@https?://ports\.ubuntu\.com/ubuntu-ports([/[:space:]]|$)@https://mirrors.tuna.tsinghua.edu.cn/ubuntu-ports\1@g' \
            -e 's@https?://apt\.armbian\.com([/[:space:]]|$)@https://mirrors.tuna.tsinghua.edu.cn/armbian\1@g' \
            "$source" > "$mirror_tmp"; then
            rm -f "$mirror_tmp"
            return 1
        fi
        if ! cmp -s "$source" "$mirror_tmp"; then
            if ! { [ -f "${source}.before-cn.bak" ] || cp -p "$source" "${source}.before-cn.bak"; } ||
                ! cat "$mirror_tmp" > "$source"; then
                rm -f "$mirror_tmp"
                return 1
            fi
            printf '==> using APT mirrors in China: %s\n' "$source"
        fi
        rm -f "$mirror_tmp"
    done
}

if [ "${1:-}" = --apt ]; then
    [ "$(id -u)" = 0 ] || { echo 'APT mirror setup requires root' >&2; exit 1; }
    configure_apt_mirrors || exit 1
fi
