#!/usr/bin/env bash
# Install the nginx site on EC2. Called by setup_web.sh and setup_https.sh.
#   bash deploy/install_nginx_site.sh          # HTTPS if this server has a certificate, else HTTP
#   bash deploy/install_nginx_site.sh --http   # plain HTTP even with a certificate (turn HTTPS off)
# The old site is put back if nginx does not accept the new one.
# After --http also remove COOKIE_SECURE from .env and restart the app,
# or nobody can stay logged in (see setup_https.sh).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"       # folder with the config files
SITE=/etc/nginx/sites-available/pickandkeep
PART=/etc/nginx/snippets/pickandkeep_app.conf

MODE=http
DOMAIN=""
if [ "${1:-}" != "--http" ] && [ -f "$HOME/.duckdns" ]; then
    DOMAIN="$(sed -n 's/^DUCKDNS_NAME=//p' "$HOME/.duckdns").duckdns.org"
    if sudo test -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem"; then
        MODE=https
    fi
fi

# keep the current files so a bad config can be undone
OLD="$(mktemp -d)"
sudo test -f "$SITE" && sudo cp "$SITE" "$OLD/site"
sudo test -f "$PART" && sudo cp "$PART" "$OLD/part"

sudo mkdir -p /var/www/letsencrypt /etc/nginx/snippets
sudo cp "$SRC/nginx_pickandkeep_app.inc" "$PART"
if [ "$MODE" = https ]; then
    sed "s/__DOMAIN__/$DOMAIN/g" "$SRC/nginx_pickandkeep_https.conf" | sudo tee "$SITE" >/dev/null
else
    sudo cp "$SRC/nginx_pickandkeep.conf" "$SITE"
fi
sudo ln -sf "$SITE" /etc/nginx/sites-enabled/pickandkeep
sudo rm -f /etc/nginx/sites-enabled/default

if ! sudo nginx -t; then
    echo "nginx did not accept the new site -> putting the old one back"
    [ -f "$OLD/site" ] && sudo cp "$OLD/site" "$SITE"
    [ -f "$OLD/part" ] && sudo cp "$OLD/part" "$PART"
    sudo rm -rf "$OLD"
    exit 1
fi
sudo rm -rf "$OLD"
sudo systemctl reload nginx
if [ "$MODE" = https ]; then
    echo "nginx site: HTTPS (https://$DOMAIN)"
else
    echo "nginx site: HTTP only"
fi
