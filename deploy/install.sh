#!/bin/sh
# Bare-metal install (Debian/Ubuntu): builds Galene, installs the portal
# and the recording worker as systemd services.
# Run as root from the repository root:  sudo sh deploy/install.sh
set -eu

APP_DIR="${APP_DIR:-/opt/school}"
SERVICE_USER="${SERVICE_USER:-galene}"

echo "==> Installing to $APP_DIR (user: $SERVICE_USER)"
id "$SERVICE_USER" >/dev/null 2>&1 || useradd --system --create-home --home-dir "$APP_DIR" "$SERVICE_USER"

# Dependencies: Go (build only), Python 3, ffmpeg (for transcode mode).
if ! command -v go >/dev/null 2>&1; then
  echo "!! Go toolchain not found — install golang >= 1.24 first (see galene/galene-install.md), then re-run."
  exit 1
fi
apt-get update -y
apt-get install -y python3 ffmpeg ca-certificates || true

mkdir -p "$APP_DIR"
tar -C . -cf - --exclude=.git --exclude=data . | tar -C "$APP_DIR" -xf -

cd "$APP_DIR/galene"
CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o galene .
mkdir -p groups data recordings
[ -f data/config.json ] || cat > data/config.json <<'JSON'
{"writableGroups": true}
JSON

mkdir -p "$APP_DIR/data/uploads" "$APP_DIR/data/recordings-out"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

for unit in galene school-portal recording-worker; do
  cp "$APP_DIR/deploy/systemd/$unit.service" "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable --now galene school-portal recording-worker

echo
echo "Installed. Next steps:"
echo "  1. Put Caddy/Nginx (deploy/Caddyfile or deploy/nginx.conf.example) in front,"
echo "     with portal.<your-domain> -> 127.0.0.1:8000 and meet.<your-domain> -> 127.0.0.1:8443."
echo "  2. Open the portal, log in as admin (env PORTAL_ADMIN_PASSWORD or admin123 on first run),"
echo "     then set Branding + Galene/portal public URLs in Admin Settings."
echo "  3. Firewall: 8443/tcp and 1194/tcp+udp for Galene/TURN."
