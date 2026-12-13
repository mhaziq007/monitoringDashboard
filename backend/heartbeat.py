"""A heartbeat to an outside service (healthchecks.io, an Uptime Kuma push
monitor, ...): one request a minute, sent only after the alert checks have
run. If the dashboard's machine dies, or its alerting stops or hangs, the
pings stop and that service tells you, from outside your network.

The URL lets anyone send pings, which could hide an outage, so the browser
is only ever shown its host.
"""

import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

EVERY = 55      # seconds between pings at least; the alert loop runs every 30
TIMEOUT = 10

DEFAULT_SETTINGS = {"enabled": False, "url": ""}


class HeartbeatError(Exception):
    pass


def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'heartbeat'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('heartbeat', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def valid_url(url) -> bool:
    if not isinstance(url, str) or len(url) > 500:
        return False
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).hostname or "" if url else ""


def ping(url: str):
    """One GET; any 2xx answer is a successful ping."""
    req = urllib.request.Request(url, headers={"User-Agent": "Wyrmwatch-heartbeat"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            resp.read(512)
            if not 200 <= resp.status < 300:
                raise HeartbeatError(f"it answered {resp.status}")
    except urllib.error.HTTPError as e:
        raise HeartbeatError(f"it answered {e.code}" + (": the check does not exist" if e.code == 404 else ""))
    except urllib.error.URLError as e:
        raise HeartbeatError(f"could not reach it ({e.reason})")
    except TimeoutError:
        raise HeartbeatError("it did not answer in time")


class Status:
    def __init__(self):
        self.at: Optional[float] = None      # last attempt
        self.ok: Optional[bool] = None
        self.error = ""
        self.last_ok: Optional[float] = None

    def record(self, ok: bool, error: str = "", now: Optional[float] = None):
        now = time.time() if now is None else now
        self.at, self.ok, self.error = now, ok, error
        if ok:
            self.last_ok = now

    def due(self, now: float) -> bool:
        return self.at is None or now - self.at >= EVERY

    def public(self) -> dict:
        return {"at": self.at, "ok": self.ok, "error": self.error, "last_ok": self.last_ok}


def public_settings(settings: dict, status: Status) -> dict:
    return {"enabled": settings["enabled"], "has_url": bool(settings["url"]),
            "host": host_of(settings["url"]), "status": status.public()}
