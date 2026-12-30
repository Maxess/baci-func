#!/bin/sh
# One-command bare-metal install for a clean Debian/Ubuntu server
# (tested target: Ubuntu 24.04). No Docker required.
#
#   sudo sh deploy/install.sh \
#       --portal-domain class.example.ir \
#       --meet-domain   media.example.ir
#
# What it does, in order:
#   1. apt-installs python3, ffmpeg, curl, git, ufw (skippable), etc.
#   2. installs Go 1.24 if missing/too old (to /usr/local/go)
#   3. adds a 2 GiB swap file if the server has none (build safety)
#   4. creates the `galene` system user, copies the app to /opt/school,
#      builds Galene, creates the portal DB (random admin password on
#      first run, saved to /root/school-portal-admin.txt)
#   5. installs + starts galene / school-portal / recording-worker
#   6. installs Caddy, writes a host Caddyfile for your two domains
#      (automatic HTTPS) and opens the firewall (80/443/1194;
#      Galene's own 8443 stays loopback-only behind Caddy)
#
# Options:
#   --portal-domain D     public portal domain (default: env or class.example.ir)
#   --meet-domain D       public Galene domain (default: env or media.example.ir)
#   --admin-password P    first admin password (default: generated, see above)
#   --skip-caddy          do not install/configure Caddy (bring your own proxy)
#   --skip-firewall       do not configure ufw
#   --skip-swap           do not create a swap file
#   -h, --help            show this help
#
# Re-running the script is an update: code is refreshed, the portal DB,
# groups, recordings and uploads in /opt/school are preserved.
set -eu

PORTAL_DOMAIN="${PORTAL_DOMAIN:-}"
MEET_DOMAIN="${MEET_DOMAIN:-}"
ADMIN_PASSWORD="${PORTAL_ADMIN_PASSWORD:-}"
SKIP_CADDY=0
SKIP_FIREWALL=0
SKIP_SWAP=0

usage() {
    sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
    case "$1" in
        --portal-domain)    shift; PORTAL_DOMAIN="${1:?--portal-domain needs a value}" ;;
        --portal-domain=*)  PORTAL_DOMAIN="${1#*=}" ;;
        --meet-domain)      shift; MEET_DOMAIN="${1:?--meet-domain needs a value}" ;;
        --meet-domain=*)    MEET_DOMAIN="${1#*=}" ;;
        --admin-password)   shift; ADMIN_PASSWORD="${1:?--admin-password needs a value}" ;;
        --admin-password=*) ADMIN_PASSWORD="${1#*=}" ;;
        --skip-caddy|--no-caddy)         SKIP_CADDY=1 ;;
        --skip-firewall|--no-firewall)   SKIP_FIREWALL=1 ;;
        --skip-swap)                     SKIP_SWAP=1 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

PORTAL_DOMAIN="${PORTAL_DOMAIN:-class.example.ir}"
MEET_DOMAIN="${MEET_DOMAIN:-media.example.ir}"
APP_DIR="${APP_DIR:-/opt/school}"
SERVICE_USER="${SERVICE_USER:-galene}"
GO_VERSION="${GO_VERSION:-1.24.0}"
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname "$0")" && pwd)"
SRC_DIR="$(dirname "$SCRIPT_DIR")"
# Safety guard: SRC_DIR comes from this script's own path. If a standalone
# copy is run from /tmp, dirname-of-dirname is "/" and the copy step below
# would archive the ENTIRE filesystem into APP_DIR. Refuse unless this is
# really the extracted app tree (use the top-level install.sh wrapper).
if [ ! -f "$SRC_DIR/portal/app.py" ] || [ ! -d "$SRC_DIR/galene" ]; then
    echo "!! Cannot find the app tree at $SRC_DIR (portal/app.py missing)." >&2
    echo "!! Run the top-level install.sh wrapper instead, or extract" >&2
    echo "!! school-portal.tar.gz and run deploy/install.sh from inside it." >&2
    exit 1
fi

log()  { printf '\n==> %s\n' "$*"; }
warn() { printf '!! %s\n' "$*" >&2; }

# Fresh Ubuntu servers often run unattended-upgrades in the first
# minutes, holding the dpkg lock. Wait (up to ~3 min) instead of dying.
wait_for_apt() {
    _i=0
    while [ "$_i" -lt 96 ]; do
        if ! pgrep -f "unattended-upgrade|apt-get|dpkg" >/dev/null 2>&1; then
            return 0
        fi
        if [ "$_i" -eq 0 ]; then
            log "Waiting for unattended-upgrades/apt to finish (dpkg lock, up to ~8 min)..."
        elif [ $((_i % 12)) -eq 0 ]; then
            log "... still waiting for dpkg lock ($((_i * 5))s)"
        fi
        sleep 5
        _i=$((_i + 1))
    done
    warn "apt still busy after ~8 minutes - continuing; re-running installer also works"
}

# Install only what is missing. On updates everything is normally
# already installed: skip apt entirely (no dpkg-lock wait of up to
# ~8 min, no full apt-get update) — the fast update path.
apt_install() {
    _missing=""
    for _p in "$@"; do
        dpkg -s "$_p" >/dev/null 2>&1 || _missing="$_missing $_p"
    done
    if [ -z "$_missing" ]; then
        log "All packages already installed — skipping apt (fast update path)"
        return 0
    fi
    log "Installing missing packages:$_missing"
    wait_for_apt
    apt-get update -y || warn "apt-get update failed - continuing"
    # shellcheck disable=SC2086
    if apt-get install -y $_missing; then
        return 0
    fi
    for _p in $_missing; do
        dpkg -s "$_p" >/dev/null 2>&1 || return 1
    done
    return 0
}

if [ "$(id -u)" != "0" ]; then
    echo "Please run as root:  sudo sh deploy/install.sh --portal-domain class.YOURDOMAIN --meet-domain media.YOURDOMAIN" >&2
    exit 1
fi
command -v apt-get >/dev/null 2>&1 || {
    echo "This installer targets Debian/Ubuntu (apt-get not found)." >&2
    echo "On other distros use the Docker install (docker-compose.yml)." >&2
    exit 1
}

# ---------------------------------------------------------------- packages
log "Installing base packages (python3, ffmpeg, poppler-utils, curl, git, ...)"
export DEBIAN_FRONTEND=noninteractive
PKGS="python3 ffmpeg poppler-utils ca-certificates curl git"
[ "$SKIP_FIREWALL" = "1" ] || PKGS="$PKGS ufw"
[ "$SKIP_CADDY" = "1" ] || PKGS="$PKGS gnupg debian-archive-keyring debian-keyring apt-transport-https"
# shellcheck disable=SC2086
apt_install $PKGS

# ------------------------------------------------------------------- Go
go_ok() {
    command -v go >/dev/null 2>&1 || return 1
    ver="$(go version 2>/dev/null | awk '{print $3}')"   # e.g. go1.24.0
    major="$(printf '%s' "$ver" | sed -E 's/^go([0-9]+)\..*/\1/')"
    minor="$(printf '%s' "$ver" | sed -E 's/^go[0-9]+\.([0-9]+).*/\1/')"
    [ "$major" = "1" ] && [ "$minor" -ge 24 ] 2>/dev/null
}
if go_ok; then
    log "Go already OK: $(go version)"
else
    log "Installing Go $GO_VERSION"
    case "$(uname -m)" in
        x86_64|amd64)  GOARCH=amd64 ;;
        aarch64|arm64) GOARCH=arm64 ;;
        *) echo "unsupported architecture: $(uname -m)" >&2; exit 1 ;;
    esac
    tarball="go${GO_VERSION}.linux-${GOARCH}.tar.gz"
    # Try official hosts first, then well-known mirrors (some networks
    # geo-block go.dev/dl.google.com — mirrors.aliyun.com/golang/ and
    # mirrors.ustc.edu.cn/golang/ carry the same official tarballs).
    # NOTE: -L is required, go.dev/dl redirects to the real file.
    go_downloaded=0
    for url in \
        "https://go.dev/dl/$tarball" \
        "https://dl.google.com/go/$tarball" \
        "https://golang.google.cn/dl/$tarball" \
        "https://mirrors.aliyun.com/golang/$tarball" \
        "https://mirrors.ustc.edu.cn/golang/$tarball" \
        "https://mirrors.nju.edu.cn/golang/$tarball"; do
        log "Downloading Go from $url"
        if curl -fL --connect-timeout 20 --max-time 900 -o "/tmp/$tarball" "$url" 2>/dev/null \
           && tar tzf "/tmp/$tarball" >/dev/null 2>&1; then
            go_downloaded=1
            break
        fi
        rm -f "/tmp/$tarball"
    done
    if [ "$go_downloaded" = "1" ]; then
        rm -rf /usr/local/go
        tar -C /usr/local -xzf "/tmp/$tarball"
        rm -f "/tmp/$tarball"
        ln -sf /usr/local/go/bin/go /usr/local/bin/go
        ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt
        hash -r 2>/dev/null || true
    else
        warn "all Go download mirrors failed — trying apt golang packages as fallback"
        # Ubuntu 24.04 ships Go 1.24 as the versioned golang-1.24-go
        # package (the golang-go default there is still 1.22).
        apt-get install -y golang-1.24-go 2>/dev/null || apt-get install -y golang-go || true
        for cand in /usr/lib/go-1.24/bin/go /usr/lib/go-1.25/bin/go /usr/lib/go-1.26/bin/go; do
            if [ -x "$cand" ]; then
                ln -sf "$cand" /usr/local/bin/go
                hash -r 2>/dev/null || true
                break
            fi
        done
        hash -r 2>/dev/null || true
    fi
    if ! go_ok; then
        echo "ERROR: could not install Go >= 1.24 automatically." >&2
        echo "Try manually:  sudo apt-get install -y golang-1.24-go" >&2
        echo "then:          sudo ln -sf /usr/lib/go-1.24/bin/go /usr/local/bin/go && go version" >&2
        echo "or download $tarball from any mirror above, extract to /usr/local, then re-run this installer." >&2
        exit 1
    fi
    log "Installed: $(go version)"
fi
export PATH="/usr/local/bin:$PATH"

# ------------------------------------------------------------------ swap
if [ "$SKIP_SWAP" != "1" ] && [ -z "$(swapon --show=NAME --noheadings 2>/dev/null || true)" ]; then
    log "No swap found — creating a 2 GiB swap file (helps Go builds on small VPS)"
    if [ ! -f /swapfile ]; then
        fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
    fi
    swapon /swapfile 2>/dev/null || warn "could not enable /swapfile (continuing)"
    grep -q '^/swapfile' /etc/fstab 2>/dev/null || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# ------------------------------------------------------------ DNS preflight
if [ "$PORTAL_DOMAIN" != "class.example.ir" ] && [ "$MEET_DOMAIN" != "media.example.ir" ]; then
    PUBLIC_IP="$(curl -fsS -m 5 -4 https://api.ipify.org 2>/dev/null || true)"
    for d in "$PORTAL_DOMAIN" "$MEET_DOMAIN"; do
        resolved="$(getent ahostsv4 "$d" 2>/dev/null | awk 'NR==1{print $1}')"
        if [ -z "$resolved" ]; then
            warn "domain $d does not resolve yet — HTTPS certificates will fail until its A record points to this server"
        elif [ -n "$PUBLIC_IP" ] && [ "$resolved" != "$PUBLIC_IP" ]; then
            warn "domain $d resolves to $resolved, but this server is $PUBLIC_IP — fix the A record for automatic HTTPS"
        fi
    done
fi

# ------------------------------------------------------------------- app
log "Installing app to $APP_DIR (user: $SERVICE_USER)"
id "$SERVICE_USER" >/dev/null 2>&1 || \
    useradd --system --create-home --home-dir "$APP_DIR" "$SERVICE_USER"

mkdir -p "$APP_DIR"
tar -C "$SRC_DIR" -cf - --exclude=.git --exclude='./data' \
    --exclude='./school-portal.tar.gz' \
    --exclude='__pycache__' --exclude='*.pyc' . | tar -C "$APP_DIR" -xf -

cd "$APP_DIR/galene"
# Skip the minutes-long rebuild when the Go sources are unchanged.
GFPRINT="$( { cat go.mod go.sum 2>/dev/null; find . -name '*.go' -type f | sort | xargs cat 2>/dev/null; } | sha256sum | awk '{print $1}')"
if [ -x ./galene ] && [ -f .build-fingerprint ] && [ "$(cat .build-fingerprint 2>/dev/null)" = "$GFPRINT" ]; then
    log "Galene binary is up to date — skipping rebuild (fast update path)"
else
    log "Building Galene (first build downloads Go modules, a few minutes)"
    CGO_ENABLED=0 go build -trimpath -ldflags='-s -w' -o galene .
    printf '%s' "$GFPRINT" > .build-fingerprint
fi
mkdir -p groups data recordings
# Galene server config: writable groups + allow the portal origin so
# the integrated classroom page (on the portal domain) may open the
# media WebSocket / .status endpoints cross-origin.
python3 - data/config.json "https://$PORTAL_DOMAIN" "https://$MEET_DOMAIN" <<'PYEOF'
import json, sys
path, origin, proxy = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    with open(path) as fh:
        cfg = json.load(fh)
except Exception:
    cfg = {}
cfg["writableGroups"] = True
origins = cfg.get("allowOrigin") or []
if origin not in origins:
    origins.append(origin)
cfg["allowOrigin"] = origins
# Public base URL Galene must report in .status (endpoint/location),
# instead of the loopback address Caddy forwards to.
cfg["proxyURL"] = proxy
with open(path, "w") as fh:
    json.dump(cfg, fh, indent=2)
PYEOF

mkdir -p "$APP_DIR/data/uploads" "$APP_DIR/data/recordings-out"
chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR"

# ------------------------------------------------------- first-run admin
DB_FILE="$APP_DIR/data/portal.db"
if [ ! -f "$DB_FILE" ]; then
    if [ -z "$ADMIN_PASSWORD" ]; then
        ADMIN_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
    fi
    log "Initialising portal database (admin user: admin)"
    if command -v runuser >/dev/null 2>&1; then
        runuser -u "$SERVICE_USER" -- env SCHOOL_APP_DIR="$APP_DIR" PORTAL_ADMIN_PASSWORD="$ADMIN_PASSWORD" \
            python3 -c 'import os; os.chdir(os.environ["SCHOOL_APP_DIR"]); from portal.db import DB; DB("data/portal.db").close()'
    else
        su -s /bin/sh "$SERVICE_USER" -c "cd '$APP_DIR' && PORTAL_ADMIN_PASSWORD='$ADMIN_PASSWORD' python3 -c 'from portal.db import DB; DB(\"data/portal.db\").close()'"
    fi
    umask 077
    {
        printf 'School portal admin login\n'
        printf 'URL:      https://%s\n' "$PORTAL_DOMAIN"
        printf 'Username: admin\n'
        printf 'Password: %s\n' "$ADMIN_PASSWORD"
        printf '\nChange this password immediately after first login.\n'
    } > /root/school-portal-admin.txt
    umask 022
    chown -R "$SERVICE_USER:$SERVICE_USER" "$APP_DIR/data"
else
    log "Existing portal database found — keeping users/settings as-is"
fi

# ------------------------------------------------------------- systemd
log "Installing systemd services"
for unit in galene school-portal recording-worker; do
    cp "$APP_DIR/deploy/systemd/$unit.service" "/etc/systemd/system/$unit.service"
done
# Point the portal service at the real public domains.
sed -i -E "s#Environment=PORTAL_PUBLIC_URL=https://[^[:space:]\"']+#Environment=PORTAL_PUBLIC_URL=https://$PORTAL_DOMAIN#g" /etc/systemd/system/school-portal.service
sed -i -E "s#Environment=GALENE_BASE_URL=https://[^[:space:]\"']+#Environment=GALENE_BASE_URL=https://$MEET_DOMAIN#g" /etc/systemd/system/school-portal.service
systemctl daemon-reload
systemctl enable galene school-portal recording-worker >/dev/null 2>&1 || true
systemctl restart galene school-portal recording-worker

i=0
while [ $i -lt 30 ]; do
    curl -fsS -m 2 http://127.0.0.1:8000/healthz >/dev/null 2>&1 && break
    i=$((i + 1)); sleep 1
done
curl -fsS -m 2 http://127.0.0.1:8000/healthz >/dev/null 2>&1 \
    || warn "portal health check failed — inspect: journalctl -u school-portal -f"

# ----------------------------------------------------------------- Caddy
if [ "$SKIP_CADDY" != "1" ]; then
    log "Installing and configuring Caddy for $PORTAL_DOMAIN / $MEET_DOMAIN"
    if ! command -v caddy >/dev/null 2>&1; then
        curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
            | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
        curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
            | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
        apt-get update -y || warn "apt-get update failed - continuing"
        if ! apt_install caddy; then
            warn "apt install caddy failed (dpkg lock?) - falling back to official GitHub binary"
            case "$(uname -m)" in
                x86_64|amd64)  CADDY_ARCH=amd64 ;;
                aarch64|arm64) CADDY_ARCH=arm64 ;;
                *) echo "unsupported arch for binary Caddy fallback: $(uname -m)" >&2; exit 1 ;;
            esac
            CADDY_VERSION="v2.11.9"
            curl -fL -o /tmp/caddy.tar.gz "https://github.com/caddyserver/caddy/releases/download/${CADDY_VERSION}/caddy_${CADDY_VERSION#v}_linux_${CADDY_ARCH}.tar.gz" \
                || curl -fL -o /tmp/caddy.tar.gz "https://caddyserver.com/api/download?os=linux&arch=${CADDY_ARCH}"
            tar xzf /tmp/caddy.tar.gz -C /tmp caddy
            install -m 0755 /tmp/caddy /usr/local/bin/caddy
            id caddy >/dev/null 2>&1 || useradd --system --home /var/lib/caddy --shell /usr/sbin/nologin caddy
            mkdir -p /var/lib/caddy/.local/share/caddy /var/lib/caddy/.config/caddy /var/log/caddy
            chown -R caddy:caddy /var/lib/caddy /var/log/caddy
            cat > /etc/systemd/system/caddy.service <<'UNIT'
[Unit]
Description=Caddy web server (school portal, binary install)
After=network.target network-online.target
Requires=network-online.target

[Service]
User=caddy
Group=caddy
WorkingDirectory=/var/lib/caddy
ExecStart=/usr/local/bin/caddy run --environ --config /etc/caddy/Caddyfile
ExecReload=/usr/local/bin/caddy reload --config /etc/caddy/Caddyfile --force
TimeoutStopSec=5s
LimitNOFILE=1048576
PrivateTmp=true
ProtectSystem=full
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ProtectHome=true
ReadWritePaths=/var/lib/caddy /var/log/caddy
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
            systemctl daemon-reload
        fi
    fi
    mkdir -p /etc/caddy
    if [ -f /etc/caddy/Caddyfile ]; then
        cp /etc/caddy/Caddyfile "/etc/caddy/Caddyfile.bak.$(date +%Y%m%d%H%M%S)"
    fi
    cat > /etc/caddy/Caddyfile <<EOF
# School portal (bare-metal install, generated by deploy/install.sh)
{
    servers {
        protocols h1 h2
    }
}

$PORTAL_DOMAIN {
    reverse_proxy 127.0.0.1:8000
}

$MEET_DOMAIN {
    header Access-Control-Allow-Origin https://$PORTAL_DOMAIN
    header Vary Origin
    reverse_proxy https://127.0.0.1:8443 {
        header_up Host {host}
        transport http {
            tls_insecure_skip_verify
        }
    }
}
EOF
    if command -v caddy >/dev/null 2>&1; then
        caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null 2>&1 \
            || warn "Caddyfile validation reported problems — run: caddy validate --config /etc/caddy/Caddyfile"
    fi
    systemctl enable --now caddy 2>/dev/null || true
    systemctl reload caddy 2>/dev/null || systemctl restart caddy
fi

# -------------------------------------------------------------- firewall
if [ "$SKIP_FIREWALL" != "1" ] && command -v ufw >/dev/null 2>&1; then
    log "Configuring firewall (ufw)"
    SSH_PORT="$(printf '%s' "${SSH_CONNECTION:-}" | awk '{print $4}')"
    if [ -z "$SSH_PORT" ]; then
        SSH_PORT="$(awk '$1=="Port"{print $2; exit}' /etc/ssh/sshd_config 2>/dev/null || true)"
    fi
    [ -n "$SSH_PORT" ] || SSH_PORT=22
    ufw allow "$SSH_PORT/tcp" >/dev/null
    ufw allow OpenSSH >/dev/null 2>&1 || true
    ufw allow 80/tcp >/dev/null
    ufw allow 443/tcp >/dev/null
    # Galene's own TLS port (8443, self-signed) must never be public:
    # users only see the media domain on 443 through Caddy. Remove any
    # old public 8443 rule from previous installs, keep loopback only.
    ufw delete allow 8443/tcp >/dev/null 2>&1 || true
    ufw delete allow from 127.0.0.1 to any port 8443 proto tcp >/dev/null 2>&1 || true
    ufw allow from 127.0.0.1 to any port 8443 proto tcp >/dev/null
    ufw allow 1194/tcp >/dev/null
    ufw allow 1194/udp >/dev/null
    ufw --force enable >/dev/null
    log "Firewall on (SSH port $SSH_PORT, 80, 443, 1194/tcp+udp; 8443 loopback-only)"
fi

# --------------------------------------------------------------- summary
cat <<EOF

====================================================================
  Installation finished
====================================================================
  Portal : https://$PORTAL_DOMAIN
  Classroom media: https://$MEET_DOMAIN  (reached from inside the portal;
                     raw Galene port 8443 is loopback-only, never public)
  Login  : admin  (password in /root/school-portal-admin.txt)

  Next steps:
  1. Open the portal, log in, change the admin password.
  2. Admin panel -> Settings: check school branding + the two URLs,
     and the recording delay. Then create a class (its Galene room
     is created automatically) and press "Sync with Galene".
  3. Import students from Excel: Admin -> "Import from Excel".

  Useful commands:
    systemctl status galene school-portal recording-worker caddy
    journalctl -u school-portal -f
    journalctl -u galene -f

  Update later:  git pull  &&  sudo sh deploy/install.sh \\
      --portal-domain $PORTAL_DOMAIN --meet-domain $MEET_DOMAIN
====================================================================
EOF
if [ "$SKIP_CADDY" = "1" ]; then
    warn "Caddy skipped: put your own HTTPS proxy in front of 127.0.0.1:8000 (portal) and 127.0.0.1:8443 (Galene)"
fi
