#!/bin/bash
# ─────────────────────────────────────────────────────────
# VideoGet — one-command Ubuntu 22.04 VPS setup
# Usage: bash deploy.sh
# ─────────────────────────────────────────────────────────
set -e

echo ""
echo "=== VideoGet Deployment ==="
echo ""

# ── 1. Collect config ──
read -rp "Auth username  [admin]:   " AUTH_USER;  AUTH_USER=${AUTH_USER:-admin}
read -rsp "Auth password  [required]: " AUTH_PASS; echo ""
if [[ -z "$AUTH_PASS" ]]; then echo "Password cannot be empty."; exit 1; fi
read -rp "Domain or IP   [leave blank to use IP]: " DOMAIN

# ── 2. Install Docker ──
if ! command -v docker &>/dev/null; then
    echo "→ Installing Docker..."
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl gnupg
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
        https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi

# ── 3. Install nginx ──
if ! command -v nginx &>/dev/null; then
    echo "→ Installing nginx..."
    apt-get install -y -qq nginx
fi

# ── 4. Write docker-compose with real credentials ──
mkdir -p /opt/videoget/downloads
cd /opt/videoget

cat > docker-compose.yml <<EOF
version: "3.9"
services:
  videoget:
    image: videoget
    restart: unless-stopped
    ports:
      - "7891:7891"
    volumes:
      - ./downloads:/app/downloads
    environment:
      - SERVER_MODE=1
      - AUTH_USER=${AUTH_USER}
      - AUTH_PASS=${AUTH_PASS}
      - DOWNLOAD_DIR=/app/downloads
EOF

# ── 5. Copy source & build image ──
echo "→ Copying source files..."
cp -r "$(dirname "$0")"/* /opt/videoget/

echo "→ Building Docker image..."
docker build -t videoget /opt/videoget

echo "→ Starting container..."
docker compose up -d

# ── 6. Configure nginx ──
SERVER_NAME=${DOMAIN:-_}
cat > /etc/nginx/sites-available/videoget <<NGINX
server {
    listen 80;
    server_name ${SERVER_NAME};

    proxy_read_timeout    600s;
    proxy_connect_timeout 10s;
    proxy_send_timeout    600s;
    send_timeout          600s;
    client_max_body_size  10M;

    location / {
        proxy_pass         http://127.0.0.1:7891;
        proxy_http_version 1.1;
        proxy_set_header   Host            \$host;
        proxy_set_header   X-Real-IP       \$remote_addr;
        proxy_buffering    off;
        proxy_cache        off;
        proxy_set_header   Connection      '';
        chunked_transfer_encoding on;
    }
}
NGINX

ln -sf /etc/nginx/sites-available/videoget /etc/nginx/sites-enabled/videoget
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx

# ── 7. (Optional) SSL with Let's Encrypt ──
if [[ -n "$DOMAIN" && "$DOMAIN" != "_" ]]; then
    read -rp "Set up HTTPS with Let's Encrypt? [y/N]: " SSL
    if [[ "$SSL" =~ ^[Yy]$ ]]; then
        apt-get install -y -qq certbot python3-certbot-nginx
        certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos -m "admin@${DOMAIN}" || true
    fi
fi

echo ""
echo "✓ VideoGet is running!"
if [[ -n "$DOMAIN" && "$DOMAIN" != "_" ]]; then
    echo "  → https://${DOMAIN}"
else
    echo "  → http://$(curl -s ifconfig.me)"
fi
echo "  Login: ${AUTH_USER} / (your password)"
echo "  Downloads folder: /opt/videoget/downloads"
echo ""
