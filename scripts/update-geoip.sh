#!/usr/bin/env bash
#
# Downloads DB-IP's free "IP to City Lite" database into backend/geoip/, for
# the Security page's map and the locations beside addresses (backend/geo.py).
# Lookups then happen on this server: no address is sent anywhere.
#
#   ./scripts/update-geoip.sh
#
# DB-IP publishes a new file at the start of each month; run this monthly,
# e.g. from cron on the 3rd:
#
#   17 4 3 * * /path/to/homelab-dashboard/scripts/update-geoip.sh --quiet
#
# The dashboard notices the new file by itself; no restart is needed. The
# database is CC BY 4.0 (IP geolocation by DB-IP, https://db-ip.com), which the
# page credits. Not needed if CrowdSec's GeoLite2 City database is installed
# (/var/lib/crowdsec/data/GeoLite2-City.mmdb): the dashboard uses that too.
#
# Options:
#   --country   the much smaller country-only file (no dots on the map, just countries)
#   --quiet     print nothing unless something fails
#
set -euo pipefail

KIND="city"
QUIET=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --country) KIND="country"; shift ;;
        --quiet) QUIET=1; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

say() { [[ $QUIET -eq 1 ]] || echo "$@"; }

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../backend" && pwd)/geoip"
mkdir -p "$DIR"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# This month's file, or last month's if this one is not out yet.
for month in "$(date -u +%Y-%m)" "$(date -u -d "$(date -u +%Y-%m-15) -1 month" +%Y-%m)"; do
    name="dbip-${KIND}-lite-${month}.mmdb"
    if [[ -s "$DIR/$name" ]]; then
        say "Already have $name."
        exit 0
    fi
    url="https://download.db-ip.com/free/${name}.gz"
    say "Downloading $url"
    if curl -fsSL --retry 3 -m 600 -o "$TMP/$name.gz" "$url"; then
        gunzip -t "$TMP/$name.gz"
        gunzip "$TMP/$name.gz"
        # Moved into place whole, so the dashboard never opens a half-written file.
        mv "$TMP/$name" "$DIR/$name.part"
        mv "$DIR/$name.part" "$DIR/$name"
        # Keep only the newest of this kind.
        find "$DIR" -maxdepth 1 -name "dbip-${KIND}-lite-*.mmdb" ! -name "$name" -delete
        # The dashboard's service user must be able to read it.
        chmod 644 "$DIR/$name"
        say "Saved $DIR/$name ($(du -h "$DIR/$name" | cut -f1))."
        exit 0
    fi
done

echo "Could not download the DB-IP database. Check this server can reach download.db-ip.com." >&2
exit 1
