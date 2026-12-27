#!/bin/sh
# Zero-to-running bootstrap for a clean Debian/Ubuntu server.
# Downloads this repo and hands off to deploy/install.sh, which installs
# every prerequisite (Go, Python, ffmpeg, Caddy, firewall, ...) itself.
#
#   curl -fsSL https://raw.githubusercontent.com/Maxess/baci-func/refs/heads/arena/17da2057-baci-func/deploy/bootstrap.sh \
#       | sudo bash -s -- --portal-domain class.example.ir --meet-domain media.example.ir
#
# All arguments are passed through to deploy/install.sh.
set -eu

BRANCH="${BRANCH:-arena/17da2057-baci-func}"
REPO_URL="${REPO_URL:-https://github.com/Maxess/baci-func.git}"
SRC_DIR="${SRC_DIR:-/opt/baci-func-src}"

if [ "$(id -u)" != "0" ]; then
    echo "Please run as root:  curl ... | sudo bash -s -- --portal-domain class.YOURDOMAIN --meet-domain media.YOURDOMAIN" >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
if command -v apt-get >/dev/null 2>&1; then
    apt-get update -y
    apt-get install -y git ca-certificates curl
else
    echo "apt-get not found — this bootstrap targets Debian/Ubuntu." >&2
    exit 1
fi

if [ -d "$SRC_DIR/.git" ]; then
    echo "Updating existing checkout in $SRC_DIR"
    git -C "$SRC_DIR" fetch origin "$BRANCH"
    git -C "$SRC_DIR" checkout "$BRANCH"
    git -C "$SRC_DIR" pull --ff-only origin "$BRANCH"
else
    echo "Cloning $REPO_URL (branch $BRANCH) into $SRC_DIR"
    git clone -b "$BRANCH" "$REPO_URL" "$SRC_DIR"
fi

cd "$SRC_DIR"
exec sh deploy/install.sh "$@"
