#!/usr/bin/env bash
# Point the site's DuckDNS name at this server's current public IP.
# The IP changes every time the Learner Lab restarts, so cron runs this at boot and
# every 5 minutes (deploy/crontab.txt). DuckDNS takes the IP from where the request
# comes from, so the script does not need to know it.
# Does nothing until deploy/set_domain.sh has saved the name and token in ~/.duckdns.
set -euo pipefail
CONF="$HOME/.duckdns"
[ -f "$CONF" ] || exit 0
NAME="$(sed -n 's/^DUCKDNS_NAME=//p' "$CONF")"
TOKEN="$(sed -n 's/^DUCKDNS_TOKEN=//p' "$CONF")"

# The address is given to curl on standard input, so the token does not show up
# in the list of running commands. -s: curl's own error text is not shown either,
# because it repeats the address (and so the token). -g: no special meaning for [ ] { }.
CODE=0
ANSWER="$(curl -gfs -m 20 -K - <<EOF
url = "https://www.duckdns.org/update?domains=${NAME}&token=${TOKEN}&ip="
EOF
)" || CODE=$?
[ "$CODE" = 0 ] || ANSWER="no answer (curl error $CODE)"
echo "$(date '+%F %T') ${NAME}.duckdns.org -> ${ANSWER}"
[ "$ANSWER" = "OK" ]
