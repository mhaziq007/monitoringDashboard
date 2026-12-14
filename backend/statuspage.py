"""A status page for family and friends: whether the services you pick are up,
and how they did over the last 7 days, without signing in.

Off until an admin turns it on under Settings. It is reached with a secret
link, status.html#<token>: the token sits after the #, which browsers never
send to a server (nor to a proxy's logs), and the page sends it in the
X-Status-Token header to GET /api/public/status. A wrong or missing token
gets the same 404 as the page being off. Making a new link ends the old one.

It shows only the names of the services picked, up or down, and the share
of checks they answered: no addresses, URLs, hosts, latencies or alerts.
Each answer is kept 15 seconds, so a busy page costs the server nothing.
"""

import hmac
import secrets
import sqlite3
from typing import List, Optional

from apiclient import load_settings, save_settings

SETTINGS_KEY = "statuspage"
DEFAULT_SETTINGS = {"enabled": False, "token": "", "title": "Our services", "services": []}
DAYS = 7
CACHE_FOR = 15
TITLE_MAX = 60


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def new_token() -> str:
    return secrets.token_urlsafe(24)


def admin_view(settings: dict) -> dict:
    """For Settings (admins only): the link's token, so it can be copied."""
    return {"enabled": settings["enabled"], "token": settings["token"], "title": settings["title"],
            "services": list(settings["services"])}


public_settings = admin_view          # what Settings shows; the page itself gets public()


def token_ok(settings: dict, given: Optional[str]) -> bool:
    return bool(settings["enabled"] and settings["token"] and given
                and hmac.compare_digest(settings["token"].encode(), given.encode()))


def uptime(db_path: str, names: List[str], now: float) -> dict:
    """name -> {"pct": share answered over DAYS days, "days": [share per day, oldest first]}."""
    if not names:
        return {}
    start = now - DAYS * 86400
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(f"""
            SELECT name, MIN(CAST((timestamp - ?) / 86400 AS INTEGER), ?) AS d, SUM(online), COUNT(*)
            FROM service_log WHERE timestamp >= ? AND name IN ({', '.join('?' * len(names))})
            GROUP BY name, d""", (start, DAYS - 1, start, *names)).fetchall()
    finally:
        conn.close()
    out = {n: {"up": 0, "total": 0, "days": [None] * DAYS} for n in names}
    for name, d, up, total in rows:
        out[name]["days"][d] = round(up / total, 4) if total else None
        out[name]["up"] += up
        out[name]["total"] += total
    return {n: {"pct": round(100 * v["up"] / v["total"], 2) if v["total"] else None, "days": v["days"]}
            for n, v in out.items()}


def public(settings: dict, services: List[dict], db_path: str, now: float) -> dict:
    by_name = {s.get("name"): s for s in services}
    names = [n for n in settings["services"] if n in by_name]
    up = uptime(db_path, names, now)
    items = []
    for n in names:
        s = by_name[n]
        checked = "online" in s
        items.append({"name": n, "up": bool(s.get("online")) if checked else None,
                      "pct": up[n]["pct"], "days": up[n]["days"]})
    return {"title": settings["title"], "checked": now, "services": items,
            "all_up": all(i["up"] for i in items) if items else None}


class Cache:
    def __init__(self):
        self.at = 0.0
        self.body: Optional[dict] = None

    def get(self, now: float, build):
        if self.body is None or now - self.at >= CACHE_FOR:
            self.body, self.at = build(), now
        return self.body

    def clear(self):
        self.body = None
