#!/usr/bin/env bash
# Take a bare Ubuntu 24.04 VM to a running service. Run ON THE VM, from the
# pushed directory. Two modes:
#
#   Stage 1 -- prove the app works on the VM, no DNS or certificates needed:
#       cd ~/tesla-voice && sudo deploy/bootstrap.sh --no-tls
#
#   Stage 2 -- put it on the public internet, once DNS points here:
#       cd ~/tesla-voice && sudo deploy/bootstrap.sh <your-domain> <your-email>
#
# Safe to run repeatedly: every step is idempotent, so this doubles as the
# update path after a later deploy/push.sh.

set -euo pipefail

APP_DIR=/opt/tesla-voice
APP_USER=tesla
SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"

WITH_TLS=true
DOMAIN=""
EMAIL=""

if [[ "${1:-}" == "--no-tls" ]]; then
    WITH_TLS=false
else
    DOMAIN="${1:-}"
    EMAIL="${2:-}"
    if [[ -z "$DOMAIN" || -z "$EMAIL" ]]; then
        echo "usage: sudo deploy/bootstrap.sh <domain> <email>   (or --no-tls)" >&2
        exit 1
    fi
fi

if [[ $EUID -ne 0 ]]; then
    echo "run with sudo" >&2
    exit 1
fi

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

# --- 1. DNS, checked before anything that depends on it -------------------
# certbot cannot issue a certificate for a name that does not point here, and
# failing now with a clear message beats failing halfway through setup.
if $WITH_TLS; then
    say "Checking that $DOMAIN points at this VM"
    PUBLIC_IP="$(curl -s -H 'Metadata-Flavor: Google' \
        http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip || true)"
    RESOLVED="$(getent hosts "$DOMAIN" | awk '{print $1}' | head -1 || true)"
    echo "    this VM resolves to : ${PUBLIC_IP:-unknown}"
    echo "    $DOMAIN resolves to : ${RESOLVED:-NOTHING}"
    if [[ -z "$RESOLVED" ]]; then
        # No apostrophes inside ${VAR:-default}: bash reads one as an opening
        # quote and swallows the rest of the script.
        echo "    No A record yet. Point one at ${PUBLIC_IP:-the static IP of this VM}, then re-run." >&2
        echo "    To test without DNS in the meantime: sudo deploy/bootstrap.sh --no-tls" >&2
        exit 1
    fi
    if [[ -n "$PUBLIC_IP" && "$RESOLVED" != "$PUBLIC_IP" ]]; then
        echo "    WARNING: $DOMAIN does not point at this VM. certbot will fail." >&2
    fi
fi

# --- 2. System packages ---------------------------------------------------
say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
PACKAGES="python3-venv python3-pip curl"
$WITH_TLS && PACKAGES="$PACKAGES nginx certbot"
apt-get install -y -qq $PACKAGES

# Docker is installed separately and conditionally. If it came from Docker's
# own repository, containerd.io is present and directly conflicts with the
# containerd that Ubuntu's docker.io depends on -- so installing docker.io on
# a box that already has docker-ce fails the whole apt transaction.
if command -v docker &>/dev/null; then
    echo "    docker already installed ($(docker --version)), leaving it alone"
else
    apt-get install -y -qq docker.io
fi
systemctl enable --now docker

# --- 3. Application user and directory ------------------------------------
say "Installing the app to $APP_DIR"
id -u "$APP_USER" &>/dev/null || useradd --system --create-home --shell /usr/sbin/nologin "$APP_USER"
usermod -aG docker "$APP_USER" || true

mkdir -p "$APP_DIR"
# Copy rather than move: the pushed tree stays put so a re-push is cheap.
#
# Everything except token.json. The service rotates that file on every token
# refresh, and Tesla revokes the old refresh token as it does, so after the
# first install the pushed copy is dead. Copying it over the live one would
# force a browser re-authorisation. Seed it on first install, never overwrite.
tar -C "$SRC_DIR" --exclude=./token.json -cf - . | tar -C "$APP_DIR" -xf -
if [[ -e "$APP_DIR/token.json" ]]; then
    echo "    keeping the live token.json; the pushed copy is not used"
else
    cp "$SRC_DIR/token.json" "$APP_DIR/token.json"
fi
rm -rf "$APP_DIR/.git" "$APP_DIR/.venv"

chown -R "$APP_USER:$APP_USER" "$APP_DIR"
# 755 so nginx (www-data) can reach the .well-known key; the credentials below
# are clamped individually rather than relying on the directory to hide them.
chmod 755 "$APP_DIR"
chmod 600 "$APP_DIR/.env" "$APP_DIR/token.json"
chmod 644 "$APP_DIR/.well-known/appspecific/com.tesla.3p.public-key.pem"
# Proxy config permissions are set in section 4, once the image has been
# pulled and can be asked which uid it runs as.

say "Building the virtualenv"
sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# --- 4. The command-signing proxy ----------------------------------------
say "Starting the Tesla signing proxy"
docker pull -q tesla/vehicle-command:latest

# The image is distroless and runs as a non-root uid, so its private keys have
# to be owned by THAT uid. Left owned by the app user at mode 600 the container
# cannot open them and crash-loops with "permission denied" on fleet-key.pem.
# Ask the image rather than hardcoding, in case Tesla changes it.
PROXY_UID="$(docker inspect --format '{{.Config.User}}' tesla/vehicle-command:latest 2>/dev/null || true)"
[[ "$PROXY_UID" =~ ^[0-9]+$ ]] || PROXY_UID=65532
echo "    proxy image runs as uid $PROXY_UID"

# 755 so both the container and the app user can traverse; the private keys
# stay 600 and are unreadable by anyone but the proxy.
chmod 755 "$APP_DIR/tesla-proxy/config"
chown "$PROXY_UID:$PROXY_UID" "$APP_DIR/tesla-proxy/config/fleet-key.pem" \
                              "$APP_DIR/tesla-proxy/config/tls-key.pem"
chmod 600 "$APP_DIR/tesla-proxy/config/fleet-key.pem" \
          "$APP_DIR/tesla-proxy/config/tls-key.pem"
# The certificate is public, and the app pins it, so it must stay readable by
# the app user too.
chmod 644 "$APP_DIR/tesla-proxy/config/tls-cert.pem"

docker rm -f tesla-proxy &>/dev/null || true
docker run -d --name tesla-proxy \
    --restart unless-stopped \
    --security-opt=no-new-privileges:true \
    -v "$APP_DIR/tesla-proxy/config:/config:ro" \
    -p 127.0.0.1:4443:4443 \
    tesla/vehicle-command:latest \
    -tls-key /config/tls-key.pem \
    -cert /config/tls-cert.pem \
    -key-file /config/fleet-key.pem \
    -host 0.0.0.0 -port 4443

# --- 5. TLS, in two phases ------------------------------------------------
# The real nginx config names certificate files, so nginx will not start until
# they exist -- but webroot issuance needs nginx already serving port 80. Start
# HTTP-only, issue, then swap in the full config. Doing it this way rather than
# with certbot standalone means renewals never need nginx stopped.
if $WITH_TLS; then
    say "Obtaining the TLS certificate"
    mkdir -p /var/www/certbot
    sed "s/__DOMAIN__/$DOMAIN/g" "$APP_DIR/nginx/tesla-voice-acme.conf" \
        > /etc/nginx/sites-available/tesla-voice.conf
    ln -sf /etc/nginx/sites-available/tesla-voice.conf /etc/nginx/sites-enabled/tesla-voice.conf
    rm -f /etc/nginx/sites-enabled/default
    nginx -t && systemctl restart nginx

    if [[ ! -d "/etc/letsencrypt/live/$DOMAIN" ]]; then
        certbot certonly --webroot -w /var/www/certbot -d "$DOMAIN" \
            --email "$EMAIL" --agree-tos --non-interactive
    else
        echo "    certificate already present, leaving it alone"
    fi

    # certbot's timer renews the certificate on disk, but nginx keeps serving
    # the copy it loaded until it is told to reload -- so without this hook a
    # renewed certificate sits unused while the old one expires in public. A
    # global deploy hook also covers certificates issued before this existed.
    say "Installing the certbot hook that reloads nginx after renewal"
    install -d /etc/letsencrypt/renewal-hooks/deploy
    cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh <<'HOOK'
#!/bin/sh
# Installed by tesla-voice deploy/bootstrap.sh. certbot runs this after each
# successful renewal so nginx picks up the new certificate.
nginx -t && systemctl reload nginx
HOOK
    chmod 755 /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

    say "Installing the full nginx config"
    sed "s/__DOMAIN__/$DOMAIN/g" "$APP_DIR/nginx/tesla-voice.conf" \
        > /etc/nginx/sites-available/tesla-voice.conf
    nginx -t && systemctl reload nginx
fi

# --- 6. The service itself ------------------------------------------------
say "Installing the systemd unit"
cp "$APP_DIR/systemd/tesla-voice.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable tesla-voice
systemctl restart tesla-voice

sleep 3
say "Status"
systemctl --no-pager --lines=15 status tesla-voice || true

echo
if $WITH_TLS; then
    curl -s "https://$DOMAIN/health" | python3 -m json.tool || echo "  /health did not answer yet"
else
    curl -s http://127.0.0.1:8000/health | python3 -m json.tool || echo "  /health did not answer yet"
fi

cat <<EOF

==> Done.

    Logs:   journalctl -u tesla-voice -f
EOF

if $WITH_TLS; then
    cat <<EOF
    Health: curl -s https://$DOMAIN/health | python3 -m json.tool
    Fire:   curl -sX POST https://$DOMAIN/command \\
                -H "Authorization: Bearer \$(grep ^ENDPOINT_BEARER_TOKEN $APP_DIR/.env | cut -d= -f2)" \\
                -H 'Content-Type: application/json' \\
                -d '{"command":"flash_lights"}' --max-time 60
EOF
else
    cat <<EOF
    Health: curl -s http://127.0.0.1:8000/health | python3 -m json.tool
    Fire:   curl -sX POST http://127.0.0.1:8000/command \\
                -H "Authorization: Bearer \$(sudo grep ^ENDPOINT_BEARER_TOKEN $APP_DIR/.env | cut -d= -f2)" \\
                -H 'Content-Type: application/json' \\
                -d '{"command":"flash_lights"}' --max-time 60

    Stage 2, once DNS points here:
        sudo deploy/bootstrap.sh <domain> <email>
EOF
fi

cat <<EOF

    IMPORTANT -- token.json is now live on this VM, and the service refreshed it
    on startup. Tesla invalidates the old refresh token the instant it issues a
    new one, so the copy on your laptop is now DEAD. Do not run the app or
    refresh_token.py locally again, or the two will keep killing each other and
    you will be back to a browser re-authorisation. Re-running this script keeps
    the VM's token.json; the pushed copy only seeds the first install.
EOF
