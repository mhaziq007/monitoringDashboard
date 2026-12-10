"""CrowdSec: the bans its local API (LAPI) holds, read with a bouncer key.

A bouncer key can only read decisions, which is all this needs: no root, no
cscli, and nothing that could ban or unban anyone. Only CrowdSec's own
decisions are fetched (origins crowdsec and cscli), not the community
blocklist, which runs to tens of thousands of entries.

Each poll keeps the active bans in memory for the page, and records every ban
the first time it is seen in crowdsec_bans, so the page can chart new bans
over time after the ban itself has expired. The server alerts when the LAPI
stops answering (CrowdSec down means nothing is being blocked) and when bans
arrive faster than the spike threshold.
"""

import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional

ORIGINS = "crowdsec,cscli"
POLL_EVERY = 60            # seconds
TIMEOUT = 5
HISTORY_DAYS = 30
MAX_ACTIVE = 5000          # bans kept in memory for the page
SPIKE_WINDOW = 600         # seconds over which new bans are counted for a spike
DOWN_AFTER = 180           # seconds of failed polls before "CrowdSec is not answering" fires

DEFAULT_SETTINGS = {"enabled": False, "url": "http://127.0.0.1:8080", "key": "", "spike": 20}
SPIKE_RANGE = (5, 1000)

_GO_DURATION = re.compile(r"(-?\d+(?:\.\d+)?)(h|ms|us|µs|ns|m|s)")
_UNIT = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}


def parse_duration(text) -> Optional[float]:
    """Seconds in a Go duration such as "3h59m48.52s" (negative once expired)."""
    if not isinstance(text, str) or not text:
        return None
    negative = text.startswith("-")
    parts = _GO_DURATION.findall(text.lstrip("-"))
    if not parts:
        return None
    seconds = sum(float(n) * _UNIT[u] for n, u in parts)
    return -seconds if negative else seconds


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'crowdsec'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('crowdsec', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    """The bouncer key never leaves the server."""
    return {"enabled": settings["enabled"], "url": settings["url"], "spike": settings["spike"],
            "has_key": bool(settings["key"])}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["key"])


# --- Talking to the LAPI ----------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


# The LAPI is on this machine or the LAN: never through a proxy, and a
# redirect is not followed (it would take the key somewhere else).
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class LapiError(Exception):
    pass


def fetch_decisions(url: str, key: str) -> List[dict]:
    """Active decisions from CrowdSec itself, as the LAPI returns them."""
    endpoint = url.rstrip("/") + "/v1/decisions?" + urllib.parse.urlencode({"origins": ORIGINS})
    request = urllib.request.Request(endpoint, headers={
        "X-Api-Key": key, "User-Agent": "homelab-dashboard", "Accept": "application/json"})
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            body = response.read(32 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise LapiError("the bouncer key was refused (check it with: sudo cscli bouncers list)")
        if 300 <= e.code < 400:
            raise LapiError(f"the LAPI answered with a redirect ({e.code}); check the URL")
        raise LapiError(f"the LAPI answered {e.code}")
    except urllib.error.URLError as e:
        raise LapiError(f"could not reach the LAPI: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise LapiError(f"could not reach the LAPI: {e}")
    try:
        data = json.loads(body or b"null")
    except ValueError:
        raise LapiError("the LAPI's answer was not JSON; is this the right URL?")
    if data is None:   # the LAPI answers null when there are no decisions
        return []
    if not isinstance(data, list):
        raise LapiError("the LAPI's answer was not a list of decisions; is this the right URL?")
    return [d for d in data if isinstance(d, dict)]


def normalise(decisions: List[dict], now: float) -> List[dict]:
    """What the page needs from each decision, soonest-expiring last."""
    out = []
    for d in decisions:
        if d.get("simulated"):
            continue
        left = parse_duration(d.get("duration"))
        if left is not None and left <= 0:
            continue
        out.append({
            "id": d.get("id"),
            "value": str(d.get("value") or "")[:100],
            "scope": str(d.get("scope") or "")[:20],
            "type": str(d.get("type") or "")[:20],
            "origin": str(d.get("origin") or "")[:20],
            "scenario": str(d.get("scenario") or "")[:120],
            "until": now + left if left is not None else None,
        })
    out.sort(key=lambda d: -(d["until"] or 0))
    return out[:MAX_ACTIVE]


# --- History --------------------------------------------------------------------

def create_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS crowdsec_bans (
            decision_id INTEGER PRIMARY KEY,
            first_seen REAL NOT NULL,
            value TEXT,
            scope TEXT,
            scenario TEXT,
            origin TEXT
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_crowdsec_bans_seen ON crowdsec_bans(first_seen)")


def record(db_path: str, bans: List[dict], now: float) -> int:
    """Note bans not seen before; returns how many were new. Old history is pruned."""
    rows = [(b["id"], now, b["value"], b["scope"], b["scenario"], b["origin"])
            for b in bans if isinstance(b.get("id"), int)]
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            before = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO crowdsec_bans "
                             "(decision_id, first_seen, value, scope, scenario, origin) VALUES (?, ?, ?, ?, ?, ?)",
                             rows)
            new = conn.total_changes - before
            conn.execute("DELETE FROM crowdsec_bans WHERE first_seen < ?", (now - HISTORY_DAYS * 86400,))
        return new
    finally:
        conn.close()


def history(db_path: str, now: float) -> dict:
    """New bans per hour over the last 24 hours (oldest first), and per day for
    the last HISTORY_DAYS, plus the busiest scenarios of the last 24 hours."""
    day = now - 86400
    hour_start = now - now % 3600
    conn = sqlite3.connect(db_path)
    try:
        hours = [0] * 24
        for (seen,) in conn.execute("SELECT first_seen FROM crowdsec_bans WHERE first_seen > ?",
                                    (hour_start - 23 * 3600,)):
            slot = int((seen - (hour_start - 23 * 3600)) // 3600)
            if 0 <= slot < 24:
                hours[slot] += 1
        scenarios = conn.execute(
            "SELECT scenario, COUNT(*) AS n FROM crowdsec_bans WHERE first_seen > ? "
            "GROUP BY scenario ORDER BY n DESC LIMIT 6", (day,)).fetchall()
        recent = conn.execute("SELECT COUNT(*) FROM crowdsec_bans WHERE first_seen > ?",
                              (now - SPIKE_WINDOW,)).fetchone()[0]
        total_day = conn.execute("SELECT COUNT(*) FROM crowdsec_bans WHERE first_seen > ?", (day,)).fetchone()[0]
        week = conn.execute("SELECT COUNT(*) FROM crowdsec_bans WHERE first_seen > ?",
                            (now - 7 * 86400,)).fetchone()[0]
    finally:
        conn.close()
    return {
        "hours": hours, "hour_start": hour_start - 23 * 3600,
        "new_24h": total_day, "new_7d": week, "new_recent": recent,
        "scenarios": [{"scenario": s, "count": n} for s, n in scenarios],
    }


def counts_by_ip(db_path: str, since: float) -> Dict[str, int]:
    """address -> bans first seen since `since` (an address banned twice counts twice)."""
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute("SELECT value, COUNT(*) FROM crowdsec_bans WHERE first_seen > ? "
                                 "AND lower(scope) = 'ip' GROUP BY value", (since,)).fetchall())
    finally:
        conn.close()


class Status:
    """The latest poll: what the page shows and what the alert rules read."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.ok: Optional[bool] = None
        self.error = ""
        self.checked: Optional[float] = None
        self.failing_since: Optional[float] = None
        self.bans: List[dict] = []
        self.new_recent = 0

    def succeeded(self, bans: List[dict], now: float):
        self.ok, self.error, self.checked, self.failing_since = True, "", now, None
        self.bans = bans

    def failed(self, error: str, now: float):
        self.ok, self.error, self.checked = False, error, now
        if self.failing_since is None:
            self.failing_since = now

    def public(self) -> Dict:
        return {"configured": self.configured, "ok": self.ok, "error": self.error, "checked": self.checked,
                "failing_since": self.failing_since}
