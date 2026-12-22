#!/usr/bin/env bash
#
# Installs the Wyrmwatch agent as a systemd service on a monitored
# node. Run this on every machine you want on the dashboard, including the
# server box itself (otherwise it never reports its own metrics):
#
#   sudo ./scripts/install-agent.sh --server http://192.168.1.50:8000 --key <agent-key>
#
# Options:
#   --server <url>    dashboard base URL, or the full /api/report URL
#   --key <key>       agent key from the server (printed by install-server.sh)
#   --interval <sec>  reporting interval (default: 5)
#   --user <name>     user to run the agent as (default: root)
#   --vm <auto|yes|no>  whether this node is a virtual machine; VMs are left
#                     out of the power and cost totals (default: auto-detect)
#   --backup-dir <dir>  keep nightly copies of the dashboard's database here
#                     ("none" turns it off again); needs --backup-key
#   --backup-key <key>  the backup key from the dashboard's Alerts page
#   --no-smart        do not check drive health, nor install smartmontools
#                     for it (--smart turns it on again)
#
# Config is written to /etc/wyrmwatch-agent.env, so agent.py itself is never
# edited and stays in sync with git.
#
set -euo pipefail

SERVICE_NAME="wyrmwatch-agent"
ENV_FILE="/etc/wyrmwatch-agent.env"
# What installs made before the project was renamed used. Running this script
# on such a node moves it to the names above, keeping its settings.
LEGACY_SERVICE="homelab-agent"
LEGACY_ENV_FILE="/etc/homelab-agent.env"
SERVER=""
KEY=""
INTERVAL=""
RUN_USER="root"
IS_VM=""
BACKUP_DIR=""
BACKUP_KEY=""
SMART=""
LEGACY_UNIT="/etc/systemd/system/$LEGACY_SERVICE.service"
if [[ -f "$LEGACY_UNIT" ]]; then
    LEGACY_USER="$(sed -nE 's/^User=(.+)/\1/p' "$LEGACY_UNIT" | head -n1)"
    RUN_USER="${LEGACY_USER:-$RUN_USER}"
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --server)   SERVER="$2";   shift 2 ;;
        --key)      KEY="$2";      shift 2 ;;
        --interval) INTERVAL="$2"; shift 2 ;;
        --user)     RUN_USER="$2"; shift 2 ;;
        --vm)       IS_VM="$2";    shift 2 ;;
        --backup-dir) BACKUP_DIR="$2"; shift 2 ;;
        --backup-key) BACKUP_KEY="$2"; shift 2 ;;
        --no-smart) SMART="off";  shift ;;
        --smart)    SMART="auto"; shift ;;
        *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
done

if [[ $EUID -ne 0 ]]; then
    echo "This script needs root to install the systemd unit. Re-run with sudo." >&2
    exit 1
fi

# Fall back to whatever a previous install used, so re-running to pick up a
# new agent.py does not require passing the arguments again.
PREVIOUS_ENV=""
EXTRA_SETTINGS=""
if [[ -f "$ENV_FILE" ]]; then
    PREVIOUS_ENV="$ENV_FILE"
elif [[ -f "$LEGACY_ENV_FILE" ]]; then
    PREVIOUS_ENV="$LEGACY_ENV_FILE"
fi
if [[ -n "$PREVIOUS_ENV" ]]; then
    # shellcheck disable=SC1090
    source "$PREVIOUS_ENV"
    [[ -z "$SERVER" ]] && SERVER="${WYRMWATCH_SERVER_URL:-${HOMELAB_SERVER_URL:-}}"
    [[ -z "$KEY" ]] && KEY="${WYRMWATCH_AGENT_KEY:-${HOMELAB_AGENT_KEY:-}}"
    [[ -z "$INTERVAL" ]] && INTERVAL="${WYRMWATCH_INTERVAL:-${HOMELAB_INTERVAL:-}}"
    [[ -z "$IS_VM" ]] && IS_VM="${WYRMWATCH_IS_VM:-${HOMELAB_IS_VM:-}}"
    [[ -z "$BACKUP_DIR" ]] && BACKUP_DIR="${WYRMWATCH_BACKUP_DIR:-${HOMELAB_BACKUP_DIR:-}}"
    [[ -z "$BACKUP_KEY" ]] && BACKUP_KEY="${WYRMWATCH_BACKUP_KEY:-${HOMELAB_BACKUP_KEY:-}}"
    [[ -z "$SMART" ]] && SMART="${WYRMWATCH_SMART:-}"
    # Settings added by hand that this script has no option for.
    EXTRA_SETTINGS="$(sed -nE 's/^(WYRMWATCH|HOMELAB)_/WYRMWATCH_/p' "$PREVIOUS_ENV" \
        | sed -E '/^WYRMWATCH_(SERVER_URL|AGENT_KEY|INTERVAL|IS_VM|BACKUP_DIR|BACKUP_KEY|SMART)=/d')"
fi
INTERVAL="${INTERVAL:-5}"
IS_VM="${IS_VM:-auto}"
SMART="${SMART:-auto}"
if [[ "$BACKUP_DIR" == "none" ]]; then
    BACKUP_DIR=""
    BACKUP_KEY=""
fi
if [[ -n "$BACKUP_DIR" && -z "$BACKUP_KEY" ]]; then
    echo "--backup-dir needs --backup-key (copy it from the dashboard's Alerts page)." >&2
    exit 1
fi
if [[ -n "$BACKUP_DIR" && "$BACKUP_DIR" != /* ]]; then
    echo "--backup-dir must be an absolute path (got '$BACKUP_DIR')." >&2
    exit 1
fi

case "$IS_VM" in
    auto|yes|no) ;;
    *) echo "--vm takes auto, yes or no (got '$IS_VM')." >&2; exit 1 ;;
esac

if [[ -z "$SERVER" || -z "$KEY" ]]; then
    echo "Both --server and --key are required on first install." >&2
    echo "The key is printed by install-server.sh, or shown in the dashboard UI." >&2
    exit 1
fi

# Accept either a base URL or the full endpoint.
case "$SERVER" in
    */api/report) REPORT_URL="$SERVER" ;;
    */)           REPORT_URL="${SERVER}api/report" ;;
    *)            REPORT_URL="$SERVER/api/report" ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
AGENT_DIR="$REPO_ROOT/agent"
VENV_DIR="$AGENT_DIR/.venv"

if [[ ! -f "$AGENT_DIR/agent.py" ]]; then
    echo "Could not find agent/agent.py under $REPO_ROOT." >&2
    exit 1
fi

if ! id -u "$RUN_USER" >/dev/null 2>&1; then
    echo "User '$RUN_USER' does not exist." >&2
    exit 1
fi

echo "==> Installing agent from $AGENT_DIR (reporting to $REPORT_URL)"

if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 not found. Install Python 3.10+ and re-run." >&2
    exit 1
fi

# Rebuild the venv when it cannot run, or was built for a different Python
# than the system has now. After a distro upgrade (say 3.11 -> 3.12),
# bin/python follows the symlink to the new interpreter while psutil is still
# in lib/python3.11/site-packages, so a working agent suddenly dies with
# "No module named 'psutil'". A venv copied from another OS fails the same way.
SYS_PY_VER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if [[ -d "$VENV_DIR" ]]; then
    BUILT_VER="$(sed -nE 's/^version(_info)? *= *([0-9]+\.[0-9]+).*/\2/p' "$VENV_DIR/pyvenv.cfg" 2>/dev/null | head -n1)"
    if ! "$VENV_DIR/bin/python" -c '' 2>/dev/null || [[ "$BUILT_VER" != "$SYS_PY_VER" ]]; then
        echo "==> Rebuilding virtualenv (built for Python ${BUILT_VER:-unknown}, system has $SYS_PY_VER)"
        rm -rf "$VENV_DIR"
    fi
fi

echo "==> Creating virtualenv at $VENV_DIR"
if ! python3 -m venv "$VENV_DIR"; then
    echo "Could not create a virtualenv. On Debian/Ubuntu, install the venv module:" >&2
    echo "  sudo apt install python3-venv" >&2
    exit 1
fi
"$VENV_DIR/bin/python" -m pip install --quiet --upgrade pip
"$VENV_DIR/bin/python" -m pip install --quiet -r "$AGENT_DIR/requirements.txt"

if ! "$VENV_DIR/bin/python" -c 'import psutil' 2>/dev/null; then
    echo "psutil is not importable from $VENV_DIR; the agent cannot run." >&2
    exit 1
fi

# Drive health needs smartctl. Virtual machines and containers have no drives
# of their own to read (--vm no says this one does). Nothing else depends on
# it, so a failure here does not stop the install.
if [[ "$SMART" != "off" ]] && ! command -v smartctl >/dev/null 2>&1 \
        && { [[ "$IS_VM" == "no" ]] || { [[ "$IS_VM" == "auto" ]] && ! systemd-detect-virt --quiet; }; }; then
    if command -v apt-get >/dev/null 2>&1; then
        echo "==> Installing smartmontools (drive health; --no-smart leaves it out)"
        apt_smart() { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends smartmontools >/dev/null; }
        apt_smart || { apt-get update -qq && apt_smart; } \
            || echo "    Could not install it; drive health stays off until it is there." >&2
    else
        echo "    For drive health, install the smartmontools package and restart $SERVICE_NAME."
    fi
fi

if systemctl cat "$LEGACY_SERVICE.service" >/dev/null 2>&1; then
    echo "==> Replacing $LEGACY_SERVICE with $SERVICE_NAME"
    systemctl disable --now --quiet "$LEGACY_SERVICE.service" || true
    rm -f "$LEGACY_UNIT"
    if grep -rqs "$LEGACY_SERVICE" /etc/sudoers.d; then
        echo "    A sudoers rule in /etc/sudoers.d still names $LEGACY_SERVICE.service." >&2
        echo "    Change it to $SERVICE_NAME.service, or dashboard updates cannot restart the agent." >&2
    fi
fi

echo "==> Writing $ENV_FILE"
cat > "$ENV_FILE" <<ENV
WYRMWATCH_SERVER_URL=$REPORT_URL
WYRMWATCH_AGENT_KEY=$KEY
WYRMWATCH_INTERVAL=$INTERVAL
WYRMWATCH_IS_VM=$IS_VM
WYRMWATCH_SMART=$SMART
ENV
if [[ -n "$EXTRA_SETTINGS" ]]; then
    printf '%s\n' "$EXTRA_SETTINGS" >> "$ENV_FILE"
fi
if [[ -n "$BACKUP_DIR" ]]; then
    printf 'WYRMWATCH_BACKUP_DIR=%s\nWYRMWATCH_BACKUP_KEY=%s\n' "$BACKUP_DIR" "$BACKUP_KEY" >> "$ENV_FILE"
    # Owner-only: the copies hold the dashboard's settings, tokens included.
    install -d -m 700 -o "$RUN_USER" "$BACKUP_DIR"
    echo "==> Dashboard backups will be kept in $BACKUP_DIR"
fi
# Contains the shared agent key.
chmod 600 "$ENV_FILE"
chown "$RUN_USER" "$ENV_FILE"
rm -f "$LEGACY_ENV_FILE"

echo "==> Writing /etc/systemd/system/$SERVICE_NAME.service"
cat > "/etc/systemd/system/$SERVICE_NAME.service" <<UNIT
[Unit]
Description=Wyrmwatch Agent
After=network.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$AGENT_DIR
EnvironmentFile=$ENV_FILE
# -u: without a TTY Python buffers stdout, so log lines reached the
# journal minutes late in 8 KB bursts.
ExecStart=$VENV_DIR/bin/python -u agent.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
# restart, not enable --now: --now leaves a service that is already running
# on its old code and settings.
systemctl enable --quiet "$SERVICE_NAME.service"
systemctl restart "$SERVICE_NAME.service"

sleep 3
if systemctl is-active --quiet "$SERVICE_NAME.service"; then
    echo
    echo "Agent running. This node should appear on the dashboard within a few seconds."
    echo "Follow its log with: journalctl -u $SERVICE_NAME -f"
else
    echo
    echo "Agent failed to start. Recent log:" >&2
    journalctl -u "$SERVICE_NAME" -n 20 --no-pager >&2
    exit 1
fi
