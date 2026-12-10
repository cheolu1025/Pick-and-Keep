#!/usr/bin/env bash
# Turn on HTTPS on EC2: a free certificate from Let's Encrypt for the site's DuckDNS name.
# Before this:
#   1. deploy/set_domain.sh <name> has been run (name and token saved, name points here)
#   2. port 443 is open in the security group (laptop: python3 deploy/check_access.py --open-https)
# Run on EC2:  bash deploy/setup_https.sh
# Safe to run again (it keeps an existing certificate).
#
# Turn HTTPS off again:
#   bash deploy/install_nginx_site.sh --http
#   remove the COOKIE_SECURE line from .env, then: sudo systemctl restart pickandkeep
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/home/ubuntu/Pick-and-Keep
WEBROOT=/var/www/letsencrypt

[ -f "$HOME/.duckdns" ] || { echo "run deploy/set_domain.sh <name> first"; exit 1; }
DOMAIN="$(sed -n 's/^DUCKDNS_NAME=//p' "$HOME/.duckdns").duckdns.org"

# Write NAME=VALUE into .env without printing what is in the file
set_env() {
    [ -n "$(tail -c1 "$APP/.env")" ] && echo >> "$APP/.env"
    sed -i "/^$1=/d" "$APP/.env"
    echo "$1=$2" >> "$APP/.env"
}

echo "== 1. $DOMAIN points at this server"
bash "$SRC/update_domain.sh"
MY_IP="$(curl -fsS -m 10 https://checkip.amazonaws.com)"
for _ in $(seq 1 18); do                      # the name can take a minute or two to follow
    DNS_IP="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1 {print $1}' || true)"
    [ "$DNS_IP" = "$MY_IP" ] && break
    sleep 10
done
if [ "$DNS_IP" != "$MY_IP" ]; then
    echo "   $DOMAIN is at ${DNS_IP:-nowhere}, this server is $MY_IP. Try again in a few minutes."
    exit 1
fi
echo "   ok ($MY_IP)"

echo "== 2. certbot (the program that asks Let's Encrypt for the certificate)"
command -v certbot >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq certbot; }

echo "== 3. nginx answers Let's Encrypt's check on port 80"
bash "$SRC/install_nginx_site.sh"

echo "== 4. certificate"
if sudo test -f "/etc/letsencrypt/live/$DOMAIN/fullchain.pem"; then
    echo "   already there"
else
    # Let's Encrypt puts a file request to http://<name>/.well-known/acme-challenge/...;
    # certbot writes that file into $WEBROOT and nginx serves it. No e-mail address is sent.
    sudo certbot certonly --webroot -w "$WEBROOT" -d "$DOMAIN" \
        --non-interactive --agree-tos --register-unsafely-without-email
fi
# certbot renews by itself (systemd timer); nginx has to read the new file afterwards
printf '#!/bin/sh\nsystemctl reload nginx\n' \
    | sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

echo "== 5. nginx site with HTTPS"
bash "$SRC/install_nginx_site.sh"

echo "== 6. .env: login cookie only over HTTPS, e-mail links use the name"
set_env COOKIE_SECURE true
set_env SITE_URL "https://$DOMAIN"
sudo systemctl restart pickandkeep
systemctl list-unit-files pickandkeep-worker.service >/dev/null 2>&1 \
    && sudo systemctl restart pickandkeep-worker || true

echo "== done: https://$DOMAIN"
