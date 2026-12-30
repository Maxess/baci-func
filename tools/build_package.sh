#!/bin/sh
# Build school-portal.tar.gz deterministically (same bytes on any machine
# with the same tree) — used locally, by CI (drift check + artifact), and
# for release uploads. Run from anywhere; it operates on the repo root.
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
rm -rf /tmp/pkgbuild-school-portal
mkdir -p /tmp/pkgbuild-school-portal/school-portal
tar -C . -cf - --exclude=.git --exclude='./data' --exclude='./school-portal.tar.gz' \\
    --exclude='./portal/_vendor' --exclude='__pycache__' --exclude='*.pyc' \\
    --exclude='./galene/groups/*.json' \
    --exclude='./galene/static/school-branding.css' . \
    | tar -C /tmp/pkgbuild-school-portal/school-portal -xf -
tar --sort=name --mtime='2026-12-28 00:00:00 UTC' --owner=0 --group=0 --numeric-owner \
    -cf - -C /tmp/pkgbuild-school-portal school-portal | gzip -n -9 > school-portal.tar.gz
echo "built school-portal.tar.gz ($(wc -c < school-portal.tar.gz) bytes)"
