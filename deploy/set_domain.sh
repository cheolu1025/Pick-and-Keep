#!/usr/bin/env bash
# Save the site's DuckDNS name and token on EC2, and point the name at this server.
#   bash deploy/set_domain.sh my-name     # for my-name.duckdns.org; asks for the token (not shown)
# Stored in ~/.duckdns, readable only by the ubuntu user and not in Git.
# Run again with the same name to change the token.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
NAME="${1:?usage: set_domain.sh <sub domain made on duckdns.org>}"
NAME="${NAME%.duckdns.org}"
if ! printf '%s' "$NAME" | grep -Eq '^[a-z0-9][a-z0-9-]*$'; then
    echo "the name can only have small letters, numbers and '-': $NAME"
    exit 1
fi
if [ -z "${DUCKDNS_TOKEN:-}" ]; then
    read -r -s -p "DuckDNS token: " DUCKDNS_TOKEN; echo
fi
# Keep only the token itself (8-4-4-4-12 letters and numbers). A paste can carry
# invisible characters from the terminal around it, which DuckDNS would not accept.
DUCKDNS_TOKEN="$(printf '%s' "$DUCKDNS_TOKEN" \
    | grep -Eo '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' | head -n 1 || true)"
if [ -z "$DUCKDNS_TOKEN" ]; then
    echo "that does not look like a DuckDNS token (36 characters, like 1a2b3c4d-....). Nothing saved."
    exit 1
fi

umask 077
printf 'DUCKDNS_NAME=%s\nDUCKDNS_TOKEN=%s\n' "$NAME" "$DUCKDNS_TOKEN" > "$HOME/.duckdns"

if bash "$SRC/update_domain.sh"; then
    echo "saved: $NAME.duckdns.org now points at this server"
else
    echo "DuckDNS refused. Check the name and the token on duckdns.org, then run this again."
    exit 1
fi
