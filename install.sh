#!/bin/sh
# School Portal — package installer (no git clone / no GitHub login needed
# on the server).
#
# Two ways to use this file:
#   1. Inside an extracted package (this repo / school-portal.tar.gz):
#        sudo sh install.sh --portal-domain class.example.ir \
#                           --meet-domain   media.example.ir
#      It simply delegates to deploy/install.sh.
#
#   2. Standalone, next to school-portal.tar.gz (download both files
#      from the repo root in your browser, upload both to the server):
#        scp install.sh school-portal.tar.gz root@YOURSERVER:/root/
#        # on the server:
#        sudo sh install.sh --portal-domain class.example.ir \
#                           --meet-domain   media.example.ir
#      It extracts the tarball to a temp dir and runs the installer.
#
# All arguments are passed through to deploy/install.sh
# (see: sh deploy/install.sh --help).
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname "$0")" && pwd)"

if [ -f "$SCRIPT_DIR/deploy/install.sh" ]; then
    exec sh "$SCRIPT_DIR/deploy/install.sh" "$@"
fi

TARBALL="$SCRIPT_DIR/school-portal.tar.gz"
if [ ! -f "$TARBALL" ]; then
    echo "school-portal.tar.gz not found next to install.sh ($SCRIPT_DIR)." >&2
    echo "Download both files from the repo root, keep them together, then re-run." >&2
    exit 1
fi

DEST="$(mktemp -d /tmp/school-portal.XXXXXX)"
echo "Extracting $TARBALL -> $DEST"
tar xzf "$TARBALL" -C "$DEST"
exec sh "$DEST/school-portal/deploy/install.sh" "$@"
