#!/usr/bin/env bash
#
# Puts a backup of the dashboard's database back, or (with --check) only
# proves that a backup could be: the restore drill. Run it on the dashboard
# server, from its checkout:
#
#   ./scripts/restore.sh --check /path/to/wyrmwatch-2026-12-13.db.gz
#   sudo ./scripts/restore.sh /path/to/wyrmwatch-2026-12-13.db.gz
#
# The backups are the nightly copies an agent keeps (see "Dashboard backup"
# on the Alerts page, and docs/DEPLOYMENT_GUIDE.md 5.1); copy one over first,
# e.g. with scp. A plain .db (from sqlite3 .backup) works too.
#
# Options:
#   --check            check the backup and stop there; nothing is changed
#                      and root is not needed
#   --sha256 <hex>     also compare the file against this checksum
#   --yes              do not ask before replacing the live database
#
# Either way the backup is unpacked, checked with SQLite's integrity check,
# and opened by this checkout's own code (which also upgrades it to the
# current schema) on a scratch copy, so a backup this version cannot read is
# found before anything is touched. A restore then stops the dashboard,
# keeps the current database as history.db.before-restore-<time>, moves the
# backup into place and starts the dashboard again. If it does not come
# back, the kept database is put back and started instead.
#
# What a restore loses: everything since the backup was made (history,
# alerts, accounts and settings changed since). Every browser is signed out
# unless its session is older than the backup; agents keep working unless
# the agent key was rotated since.
#
set -euo pipefail

CHECK_ONLY=0
SHA256=""
ASSUME_YES=0
BACKUP=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --check) CHECK_ONLY=1; shift ;;
        --sha256) SHA256="${2:-}"; shift 2 ;;
        --yes|-y) ASSUME_YES=1; shift ;;
        -h|--help) sed -n '2,32p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        -*) echo "Unknown option: $1" >&2; exit 1 ;;
        *)
            if [[ -n "$BACKUP" ]]; then echo "Give one backup file." >&2; exit 1; fi
            BACKUP="$1"; shift ;;
    esac
done

if [[ -z "$BACKUP" ]]; then
    echo "Usage: $0 [--check] [--sha256 <hex>] [--yes] <backup.db.gz | backup.db>" >&2
    exit 1
fi
if [[ ! -f "$BACKUP" ]]; then
    echo "No such file: $BACKUP" >&2
    exit 1
fi
if [[ $CHECK_ONLY -eq 0 && $EUID -ne 0 ]]; then
    echo "Restoring stops and starts the dashboard service, which needs root. Re-run with sudo," >&2
    echo "or add --check to only check the backup." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND="$(cd "$SCRIPT_DIR/../backend" && pwd)"
LIVE="$BACKEND/history.db"
SERVICE="wyrmwatch"
# An install made before the project was renamed, not yet reinstalled.
if ! systemctl cat "$SERVICE.service" >/dev/null 2>&1 && systemctl cat homelab-dashboard.service >/dev/null 2>&1; then
    SERVICE="homelab-dashboard"
fi
PY="$BACKEND/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"

# Scratch space, removed however the script ends. For a restore it is beside
# the live database, so the final move is a rename on one filesystem.
if [[ $CHECK_ONLY -eq 1 ]]; then
    WORK="$(mktemp -d)"
else
    WORK="$(mktemp -d "$BACKEND/.restore-XXXXXX")"
fi
trap 'rm -rf "$WORK"' EXIT

echo "==> Checking $BACKUP"
if [[ -n "$SHA256" ]]; then
    actual="$(sha256sum "$BACKUP" | cut -d' ' -f1)"
    if [[ "${actual,,}" != "${SHA256,,}" ]]; then
        echo "    Checksum mismatch: the file is $actual, expected $SHA256." >&2
        exit 1
    fi
    echo "    Checksum matches."
fi

# Unpacked with Python rather than gunzip, which is not on every system.
"$PY" - "$BACKUP" "$WORK/restored.db" <<'PY'
import gzip, shutil, sys
src, dst = sys.argv[1], sys.argv[2]
with open(src, "rb") as f:
    packed = f.read(2) == b"\x1f\x8b"
try:
    with (gzip.open if packed else open)(src, "rb") as f, open(dst, "wb") as out:
        shutil.copyfileobj(f, out, 1 << 20)
except (OSError, EOFError) as e:
    sys.exit(f"    Could not unpack it: {e}")
with open(dst, "rb") as f:
    if f.read(16) != b"SQLite format 3\x00":
        sys.exit("    It is not an SQLite database.")
PY

# SQLite's full integrity check, then this checkout's code opening a scratch
# copy the way the server does at startup.
cp "$WORK/restored.db" "$WORK/opened.db"
(cd "$BACKEND" && WYRMWATCH_DB_PATH="$WORK/opened.db" "$PY" - "$WORK/restored.db" <<'PY'
import datetime, json, sqlite3, sys

try:
    conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
    result = "; ".join(row[0] for row in conn.execute("PRAGMA integrity_check").fetchall())
    conn.close()
except sqlite3.DatabaseError as e:
    result = str(e)
if result != "ok":
    sys.exit(f"    SQLite's integrity check failed: {result}")
print("    Integrity check passed.")

import main   # reads WYRMWATCH_DB_PATH: the scratch copy, not the live database
main.init_db()
main.load_devices_from_db()
conn = sqlite3.connect(main.DB_PATH)
try:
    users = [f"{name} ({role})" for name, role in conn.execute("SELECT username, role FROM users ORDER BY username")]
    settings = conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
    newest = max((d.get("last_seen") or 0 for d in main.devices.values()), default=0)
except sqlite3.Error as e:
    sys.exit(f"    This version of the dashboard cannot read it: {e}")
finally:
    conn.close()
if not users:
    sys.exit("    It has no accounts: restoring it would leave nobody able to sign in.")
print("    This version of the dashboard opens it.")
print(f"    Accounts: {', '.join(users)}")
print(f"    Nodes: {len(main.devices)}" + (f" (newest report {datetime.datetime.fromtimestamp(newest):%Y-%m-%d %H:%M})" if newest else ""))
print(f"    Settings: {settings}")
PY
)

if [[ $CHECK_ONLY -eq 1 ]]; then
    echo "==> The backup is good. Nothing was changed (--check)."
    exit 0
fi

if [[ $ASSUME_YES -eq 0 ]]; then
    echo
    echo "This replaces the live database ($LIVE) with the backup."
    echo "Everything recorded since the backup was made is lost; the current database is kept beside it."
    read -r -p "Restore it? [y/N] " answer
    [[ "${answer,,}" == "y" || "${answer,,}" == "yes" ]] || { echo "Nothing changed."; exit 1; }
fi

HAS_SERVICE=0
if systemctl cat "$SERVICE.service" >/dev/null 2>&1; then
    HAS_SERVICE=1
    echo "==> Stopping $SERVICE"
    systemctl stop "$SERVICE.service"
else
    echo "    No $SERVICE service here; make sure the dashboard is not running." >&2
fi

KEPT="$LIVE.before-restore-$(date +%Y%m%d-%H%M%S)"
OWNER="$(stat -c %U "$BACKEND")"
[[ -f "$LIVE" ]] && OWNER="$(stat -c %U "$LIVE")"

# The database's journal files belong to it: they go with it, never next to the backup.
move_set() {
    local from="$1" to="$2" suffix
    for suffix in "" -journal -wal -shm; do
        [[ -e "$from$suffix" ]] && mv "$from$suffix" "$to$suffix"
    done
    return 0
}

echo "==> Restoring"
if [[ -e "$LIVE" ]]; then
    move_set "$LIVE" "$KEPT"
    echo "    The database it replaced is kept as $KEPT"
fi
chown "$OWNER" "$WORK/restored.db"
chmod 600 "$WORK/restored.db"
mv "$WORK/restored.db" "$LIVE"

if [[ $HAS_SERVICE -eq 0 ]]; then
    echo "==> Restored. Start the dashboard to use it."
    exit 0
fi

echo "==> Starting $SERVICE"
systemctl start "$SERVICE.service"
sleep 4
if systemctl is-active --quiet "$SERVICE.service"; then
    echo "    Running on the restored database. Sign in again if the dashboard asks."
    exit 0
fi

echo "    $SERVICE did not start on the restored database. Recent log:" >&2
journalctl -u "$SERVICE" -n 20 --no-pager >&2 || true
if [[ -e "$KEPT" ]]; then
    echo "==> Putting the previous database back" >&2
    systemctl stop "$SERVICE.service" || true
    move_set "$LIVE" "$WORK/failed.db"
    move_set "$KEPT" "$LIVE"
    systemctl start "$SERVICE.service" || true
    sleep 4
    if systemctl is-active --quiet "$SERVICE.service"; then
        echo "    Back on the previous database; nothing was lost." >&2
    else
        echo "    It does not start on the previous database either; see: journalctl -u $SERVICE" >&2
    fi
fi
exit 1
