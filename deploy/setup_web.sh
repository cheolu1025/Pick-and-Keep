#!/usr/bin/env bash
# Web deploy on EC2: nginx (port 80, login attempt limit) -> gunicorn (systemd) -> app.py
# HTTPS (port 443) is added afterwards by deploy/setup_https.sh.
# Run on EC2:  cd ~/Pick-and-Keep && bash deploy/setup_web.sh
# Safe to run again (e.g. after changing the config files in deploy/).
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"       # folder with the config files
APP=/home/ubuntu/Pick-and-Keep

echo "== 1. nginx"
command -v nginx >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq nginx; }

echo "== 2. FLASK_SECRET_KEY in .env (value is generated here and never printed)"
if ! grep -q '^FLASK_SECRET_KEY=.' "$APP/.env"; then
    [ -n "$(tail -c1 "$APP/.env")" ] && echo >> "$APP/.env"
    sed -i '/^FLASK_SECRET_KEY=/d' "$APP/.env"
    echo "FLASK_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> "$APP/.env"
    echo "   added"
else
    echo "   already set"
fi

echo "== 3. gunicorn service (systemd)"
sudo cp "$SRC/pickandkeep.service" /etc/systemd/system/pickandkeep.service
sudo systemctl daemon-reload
sudo systemctl enable --now pickandkeep
sudo systemctl restart pickandkeep

echo "== 4. nginx site (HTTPS version if deploy/setup_https.sh has been run on this server)"
bash "$SRC/install_nginx_site.sh"

echo "== 5. server log (journald, holds the app's request log): delete after 14 days"
# nginx already deletes its access log after 14 days (logrotate). journald only has a
# size limit by default, so give it the same 14 days. A new log file every day, so a
# file never holds much more than the day it was written.
sudo mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nMaxRetentionSec=14day\nMaxFileSec=1day\n' \
    | sudo tee /etc/systemd/journald.conf.d/pickandkeep.conf >/dev/null
sudo systemctl restart systemd-journald

echo "== done: $(systemctl is-active pickandkeep) / nginx $(systemctl is-active nginx)"
