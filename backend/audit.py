"""The security audit log: who signed in, from where, and what they changed.

Every sign-in (and failed attempt), every re-check of the password before a
sensitive step, and every change to accounts, keys and notification settings
is kept here with the caller's address and browser. A successful sign-in from
an address that account has not used before, or a lockout after repeated
failures, also sends a notification (main.py does the sending).

Rows are kept for RETENTION_DAYS and at most MAX_ROWS, so a flood of failed
attempts cannot fill the disk.
"""

import sqlite3
from typing import Dict, List, Optional, Tuple

RETENTION_DAYS = 90
MAX_ROWS = 50_000
USERNAME_MAX = 64      # attempted usernames are whatever a stranger typed
AGENT_MAX = 256
DETAIL_MAX = 300
PAGE_MAX = 200

# event -> (label, severity). "warn" rows are failures or lockouts worth a look.
EVENTS: Dict[str, Tuple[str, str]] = {
    "login_ok": ("Signed in", "info"),
    "login_failed": ("Failed sign-in", "warn"),
    "login_locked": ("Locked out after failed sign-ins", "warn"),
    "register": ("Created the first admin account", "info"),
    "logout": ("Signed out", "info"),
    "session_revoked": ("Signed out a session", "info"),
    "sessions_revoked": ("Signed out sessions", "info"),
    "password_check_failed": ("Wrong password before a sensitive step", "warn"),
    "account_changed": ("Changed own account", "info"),
    "user_added": ("Added a user", "info"),
    "user_password_reset": ("Reset a user's password", "info"),
    "user_removed": ("Removed a user", "info"),
    "agent_key_rotated": ("Rotated the agent key", "info"),
    "backup_key_rotated": ("Rotated the backup key", "info"),
    "backup_downloaded": ("Downloaded the database", "info"),
    "notifications_changed": ("Changed notification settings", "info"),
    "crowdsec_changed": ("Changed CrowdSec settings", "info"),
    "immich_changed": ("Changed Immich settings", "info"),
    "downloads_changed": ("Changed download settings", "info"),
    "jellyfin_changed": ("Changed Jellyfin settings", "info"),
    "backrest_changed": ("Changed Backrest settings", "info"),
    "netalertx_changed": ("Changed NetAlertX settings", "info"),
    "router_changed": ("Changed router settings", "info"),
    "seerr_changed": ("Changed Seerr settings", "info"),
    "omniroute_changed": ("Changed OmniRoute settings", "info"),
    "openwebui_changed": ("Changed Open WebUI settings", "info"),
    "ollama_changed": ("Changed Ollama settings", "info"),
    "speedtest_changed": ("Changed Speedtest Tracker settings", "info"),
    "navidrome_changed": ("Changed Navidrome settings", "info"),
    "explo_changed": ("Changed Explo settings", "info"),
    "authelia_changed": ("Changed Authelia settings", "info"),
    "statuspage_changed": ("Changed the public status page", "warn"),
    "tdarr_changed": ("Changed Tdarr settings", "info"),
    "scrutiny_changed": ("Changed Scrutiny settings", "info"),   # removed since: names old entries
    "drives_changed": ("Changed how a drive is watched", "info"),
    "hardware_changed": ("Changed what a machine is watched for", "info"),
    "units_changed": ("Changed which failed services alert", "info"),
    "heartbeat_changed": ("Changed the heartbeat", "info"),
    "dozzle_changed": ("Changed where Dozzle is", "info"),
    "dns_check_changed": ("Changed DNS check settings", "info"),
    "cert_check_changed": ("Changed certificate check settings", "info"),
}


def create_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            event TEXT NOT NULL,
            username TEXT,
            actor TEXT,
            ip TEXT,
            user_agent TEXT,
            detail TEXT
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(timestamp)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_user_event ON audit_log(username, event, ip)")


def _clip(value, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text[:limit]


def record(db_path: str, event: str, now: float, *, ip: str = "", user_agent: str = "",
           username: Optional[str] = None, actor: Optional[str] = None, detail: str = "") -> bool:
    """Add one row. For a successful sign-in, returns True when this account has
    not signed in from this address within the retention window (a new
    address); False otherwise."""
    if event not in EVENTS:
        raise ValueError(f"unknown audit event {event!r}")
    username = _clip(username, USERNAME_MAX)
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            new_address = False
            if event == "login_ok":
                seen = conn.execute(
                    "SELECT 1 FROM audit_log WHERE username = ? AND event = 'login_ok' AND ip = ? "
                    "AND timestamp > ? LIMIT 1",
                    (username, ip or "", now - RETENTION_DAYS * 86400)).fetchone()
                new_address = seen is None
            conn.execute(
                "INSERT INTO audit_log (timestamp, event, username, actor, ip, user_agent, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now, event, username, _clip(actor, USERNAME_MAX), ip or "",
                 _clip(user_agent, AGENT_MAX) or "", _clip(detail, DETAIL_MAX) or ""))
        return new_address
    finally:
        conn.close()


def rename_user(db_path: str, old: str, new: str):
    """An account was renamed: its history (and known addresses) follow it."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("UPDATE audit_log SET username = ? WHERE username = ?", (new, old))
            conn.execute("UPDATE audit_log SET actor = ? WHERE actor = ?", (new, old))
    finally:
        conn.close()


def prune(db_path: str, now: float) -> int:
    """Drop rows past the retention window, then the oldest beyond MAX_ROWS."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            removed = conn.execute("DELETE FROM audit_log WHERE timestamp < ?",
                                   (now - RETENTION_DAYS * 86400,)).rowcount
            removed += conn.execute(
                "DELETE FROM audit_log WHERE id <= (SELECT id FROM audit_log ORDER BY id DESC "
                "LIMIT 1 OFFSET ?)", (MAX_ROWS,)).rowcount
        return removed
    finally:
        conn.close()


def _row(r) -> dict:
    row_id, ts, event, username, actor, ip, agent, detail = r
    label, severity = EVENTS.get(event, (event, "info"))
    return {"id": row_id, "timestamp": ts, "event": event, "label": label, "severity": severity,
            "username": username, "actor": actor, "ip": ip, "user_agent": agent, "detail": detail}


def entries(db_path: str, *, limit: int = 100, before: Optional[int] = None,
            failures_only: bool = False, username: Optional[str] = None) -> List[dict]:
    """Newest first. `before` is the id of the last row of the previous page."""
    where, args = [], []
    if before is not None:
        where.append("id < ?")
        args.append(before)
    if failures_only:
        warn = [e for e, (_, sev) in EVENTS.items() if sev == "warn"]
        where.append(f"event IN ({','.join('?' * len(warn))})")
        args.extend(warn)
    if username:
        where.append("(username = ? OR actor = ?)")
        args.extend([username, username])
    sql = "SELECT id, timestamp, event, username, actor, ip, user_agent, detail FROM audit_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit), PAGE_MAX)))
    conn = sqlite3.connect(db_path)
    try:
        return [_row(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def summary(db_path: str, now: float) -> dict:
    """Figures for the last 24 hours, for the stat tiles."""
    day = now - 86400
    conn = sqlite3.connect(db_path)
    try:
        def count(sql, args=()):
            return conn.execute(sql, args).fetchone()[0]
        return {
            "logins": count("SELECT COUNT(*) FROM audit_log WHERE event = 'login_ok' AND timestamp > ?", (day,)),
            "failures": count("SELECT COUNT(*) FROM audit_log WHERE event IN "
                              "('login_failed', 'password_check_failed') AND timestamp > ?", (day,)),
            "lockouts": count("SELECT COUNT(*) FROM audit_log WHERE event = 'login_locked' AND timestamp > ?",
                              (day,)),
            "failing_ips": count("SELECT COUNT(DISTINCT ip) FROM audit_log WHERE event IN "
                                 "('login_failed', 'login_locked') AND timestamp > ?", (day,)),
            "top_failing": [{"ip": ip, "count": n} for ip, n in conn.execute(
                "SELECT ip, COUNT(*) AS n FROM audit_log WHERE event IN ('login_failed', 'login_locked') "
                "AND timestamp > ? GROUP BY ip ORDER BY n DESC LIMIT 5", (day,)).fetchall()],
        }
    finally:
        conn.close()


def failing_ips(db_path: str, since: float) -> set:
    """Addresses with a failed sign-in, lockout or wrong password since `since`."""
    conn = sqlite3.connect(db_path)
    try:
        return {ip for (ip,) in conn.execute(
            "SELECT DISTINCT ip FROM audit_log WHERE event IN ('login_failed', 'login_locked', "
            "'password_check_failed') AND timestamp > ? AND ip != ''", (since,))}
    finally:
        conn.close()


def counts_by_ip(db_path: str, events, since: float) -> dict:
    """ip -> how many rows of these events since `since`."""
    events = list(events)
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute(
            f"SELECT ip, COUNT(*) FROM audit_log WHERE event IN ({','.join('?' * len(events))}) "
            "AND timestamp > ? AND ip != '' GROUP BY ip", (*events, since)).fetchall())
    finally:
        conn.close()


class Cooldown:
    """At most one notification per key per `seconds`, so a lockout repeated
    on every refused attempt notifies (and logs) once, not hundreds of times."""

    MAX_KEYS = 10_000

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._until: Dict[str, float] = {}

    def ready(self, key: str, now: float) -> bool:
        if self._until.get(key, 0) > now:
            return False
        if len(self._until) >= self.MAX_KEYS:
            self._until = {k: t for k, t in self._until.items() if t > now}
            while len(self._until) >= self.MAX_KEYS:
                del self._until[next(iter(self._until))]
        self._until[key] = now + self.seconds
        return True

    def clear(self):
        self._until.clear()
