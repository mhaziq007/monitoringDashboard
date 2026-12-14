"""Authelia: how many sign-ins succeed and fail in front of your apps, read
every minute from Authelia's Prometheus metrics and shown on the Security
page.

Authelia serves its metrics when telemetry.metrics.enabled is true, on
telemetry.metrics.address (tcp://:9959 by default, path /metrics), with no
login: keep that port on the tailnet. The counters (internal/metrics/
prometheus.go), all since Authelia last started:
- authelia_authn{success, banned}: first factor (user name and password);
- authelia_authn_second_factor{success, banned, type}: TOTP, WebAuthn, Duo;
- authelia_authn_passkey{success}: passkey sign-ins.
The server keeps each minute's increase in the authelia_log table (30 days),
so a restart of Authelia (its counters back at zero) loses nothing. No user
names or addresses are in the metrics; none are kept.

Told: `burst` or more failed first-factor sign-ins within 15 minutes (until
there have been fewer for 30), and the metrics not readable for 10 minutes
once they were.
"""

import re
import sqlite3
import time
from typing import Dict, List, Optional, Tuple

from apiclient import ApiError, Reading, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 60
KEEP = 30 * 86400
BURST_WINDOW = 900
CLEAR_AFTER = 1800
SETTINGS_KEY = "authelia"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "burst": 10, "alerts": "notify"}
BURST_CHOICES = (5, 10, 20, 50)
# The columns kept each minute: first factor, second factor and passkeys.
COLUMNS = ("ok", "failed", "banned", "ok_2fa", "failed_2fa", "ok_passkey", "failed_passkey")

_LINE = re.compile(r'^(authelia_authn(?:_second_factor|_passkey)?)(?:_total)?\{([^}]*)\}\s+([0-9.eE+-]+)')
_LABEL = re.compile(r'(\w+)="([^"]*)"')


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "burst": settings["burst"],
            "alerts": settings["alerts"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


def create_tables(cursor):
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS authelia_log (
        timestamp REAL, {', '.join(f'{c} INTEGER' for c in COLUMNS)})""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_authelia_log_time ON authelia_log(timestamp)")


def parse_metrics(text: str) -> Dict[str, float]:
    """Prometheus text -> the totals of COLUMNS. A banned attempt counts as
    banned, not as failed."""
    totals = dict.fromkeys(COLUMNS, 0.0)
    seen = False
    for line in text.splitlines():
        m = _LINE.match(line.strip())
        if not m:
            continue
        seen = True
        name, labels, value = m.group(1), dict(_LABEL.findall(m.group(2))), float(m.group(3))
        ok = labels.get("success") == "true"
        banned = labels.get("banned") == "true"
        if name == "authelia_authn":
            totals["banned" if banned else "ok" if ok else "failed"] += value
        elif name == "authelia_authn_second_factor":
            totals["banned" if banned else "ok_2fa" if ok else "failed_2fa"] += value
        else:
            totals["ok_passkey" if ok else "failed_passkey"] += value
    if not seen and "authelia_" not in text:
        raise ApiError("that address does not serve Authelia's metrics: is telemetry.metrics enabled, "
                       "and is it the metrics port (9959 by default)?", refused=True)
    return totals


def fetch(url: str) -> Dict[str, float]:
    path = "" if url.rstrip("/").endswith("/metrics") else "/metrics"
    data, kind = call("Authelia", url, path, binary=True, limit=2 * 1024 * 1024)
    return parse_metrics(data.decode("utf-8", "replace"))


def increase(before: Optional[Dict[str, float]], now: Dict[str, float]) -> Dict[str, int]:
    """Each counter's rise since the last read; after a restart (any counter
    lower than before: they all start again from zero) the counts are all new."""
    if before is None:
        return dict.fromkeys(COLUMNS, 0)
    if any(now[c] < before[c] for c in COLUMNS):      # Authelia restarted: all of it is new
        return {c: int(now[c]) for c in COLUMNS}
    return {c: int(now[c] - before[c]) for c in COLUMNS}


def record(db_path: str, at: float, rise: Dict[str, int]):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(f"INSERT INTO authelia_log (timestamp, {', '.join(COLUMNS)}) VALUES "
                         f"(?, {', '.join('?' * len(COLUMNS))})", (at, *(rise[c] for c in COLUMNS)))
            conn.execute("DELETE FROM authelia_log WHERE timestamp < ?", (at - KEEP,))
    finally:
        conn.close()


def history(db_path: str, since: float, bucket: int) -> List[dict]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(f"""
            SELECT CAST(timestamp / ? AS INTEGER) * ? AS grp, {', '.join(f'SUM({c})' for c in COLUMNS)}
            FROM authelia_log WHERE timestamp >= ? GROUP BY grp ORDER BY grp""", (bucket, bucket, since)).fetchall()
    finally:
        conn.close()
    return [{"time": r[0], **{c: int(v or 0) for c, v in zip(COLUMNS, r[1:])}} for r in rows]


def failed_since(db_path: str, since: float) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT SUM(failed) FROM authelia_log WHERE timestamp >= ?", (since,)).fetchone()
    finally:
        conn.close()
    return int(row[0] or 0)


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.totals: Optional[Dict[str, float]] = None
        self.burst: Tuple[int, float] = (0, 0.0)      # failed sign-ins in the window, and when counted

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
