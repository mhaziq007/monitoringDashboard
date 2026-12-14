"""Speedtest Tracker: the internet connection's download, upload and ping,
as Speedtest Tracker measures them on its own schedule, read every 10
minutes and shown on the Network page.

Speedtest Tracker's API takes a token made under its API Tokens page, with
the "results:read" ability, in Authorization: Bearer (routes/api/v1). Read:
GET /api/v1/results?sort=-created_at&page[size]=N&page[number]=P&filter[start_at]=>=<date>:
{"data": [{id, status, ping (ms), download and upload (bytes per second),
healthy, created_at, data: {Ookla's result}}]}. created_at is in Speedtest
Tracker's own time zone (APP_TIMEZONE, else TZ, else UTC), so the exact
time comes from Ookla's data.timestamp (UTC) where there is one. Of Ookla's
data only the server's name and location and the ISP are kept: never the
external address it reports.

Told: the latest test failed, or came in under `slow_pct` of the last 30
days' median download (an alert until a test is back over it), and Speedtest
Tracker refusing the token.

The largest page Speedtest Tracker allows is its API_MAX_RESULTS (500 in
current versions, less in older ones or where it was set lower); a bigger
page[size] is answered 422. So pages of PAGE_SIZES are tried in turn, the
size that worked is remembered per URL, and pages are read until 30 days
are covered.
"""

import statistics
from datetime import datetime, timezone
from typing import List, Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 600
REFUSED_AFTER = 600
DAYS = 30
PAGE_SIZES = (500, 100, 25)
MAX_PAGES = 60             # 30 days of hourly tests at 25 a page is 29
_page_size = {}            # URL -> the page size it accepted
SETTINGS_KEY = "speedtest"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "token": "", "slow_pct": 50, "alerts": "notify"}
SLOW_CHOICES = (25, 40, 50, 60, 75)


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_token": bool(settings["token"]),
            "slow_pct": settings["slow_pct"], "alerts": settings["alerts"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["token"])


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def _when(result: dict) -> Optional[float]:
    ookla = result.get("data") if isinstance(result.get("data"), dict) else {}
    stamp = ookla.get("timestamp")
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    created = result.get("created_at")
    if isinstance(created, str):
        try:     # Speedtest Tracker's time zone; this server's is the best guess
            return datetime.strptime(created, "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            return None
    return None


def parse_result(r: dict) -> Optional[dict]:
    at = _when(r)
    status = str(r.get("status") or "")
    if at is None or status not in ("completed", "failed"):
        return None          # still running, waiting or skipped
    ookla = r.get("data") if isinstance(r.get("data"), dict) else {}
    server = ookla.get("server") if isinstance(ookla.get("server"), dict) else {}
    down, up = _num(r.get("download")), _num(r.get("upload"))
    return {
        "id": as_int(r.get("id")), "at": at, "ok": status == "completed",
        "down": down * 8 if down is not None else None,       # bits per second
        "up": up * 8 if up is not None else None,
        "ping": _num(r.get("ping")),
        "healthy": r.get("healthy") if isinstance(r.get("healthy"), bool) else None,
        "server": ", ".join(str(p) for p in (server.get("name"), server.get("location")) if p)[:80],
        "isp": str(ookla.get("isp") or "")[:60],
        "error": str((ookla.get("message") or ookla.get("error") or "") if status == "failed" else "")[:200],
    }


def _read_pages(url: str, token: str, since: str, size: int) -> List[dict]:
    items: List[dict] = []
    for number in range(1, MAX_PAGES + 1):
        data = call("Speedtest Tracker", url,
                    f"/api/v1/results?sort=-created_at&page%5Bsize%5D={size}&page%5Bnumber%5D={number}"
                    f"&filter%5Bstart_at%5D=%3E%3D{since}",
                    {"Authorization": f"Bearer {token}"})
        if not isinstance(data, dict) or not isinstance(data.get("data"), list):
            raise ApiError("Speedtest Tracker's answer was not its results: is this the right URL?", refused=True)
        items += [x for x in data["data"] if isinstance(x, dict)]
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        last = meta.get("last_page")
        if len(data["data"]) < size or (isinstance(last, int) and number >= last):
            break
    return items


def fetch(url: str, token: str, now: float) -> dict:
    since = datetime.fromtimestamp(now - DAYS * 86400, timezone.utc).strftime("%Y-%m-%d")
    sizes = [s for s in PAGE_SIZES if s <= _page_size.get(url, PAGE_SIZES[0])]
    for size in sizes:
        try:
            items = _read_pages(url, token, since, size)
        except ApiError as e:
            if e.status == 422 and size != sizes[-1]:
                continue      # a page bigger than its API_MAX_RESULTS: try a smaller one
            raise
        _page_size[url] = size
        break
    seen, results = set(), []
    for r in (parse_result(x) for x in items):
        if r and r["id"] not in seen:     # a test finishing between pages can repeat one
            seen.add(r["id"])
            results.append(r)
    return {"results": sorted(results, key=lambda r: r["at"])}


def summary(results: List[dict]) -> dict:
    """The last 30 days' medians, from the tests that completed."""
    done = [r for r in results if r["ok"] and r["down"] is not None]
    med = (lambda key: statistics.median([r[key] for r in done if r[key] is not None]) if done else None)
    return {"tests": len(results), "failed": sum(not r["ok"] for r in results),
            "down": med("down"), "up": med("up"), "ping": med("ping")}


def problem(results: List[dict], slow_pct: float) -> Optional[str]:
    """Why the latest test is worth an alert, or None."""
    if not results:
        return None
    last = results[-1]
    if not last["ok"]:
        return "failed"
    typical = summary(results[:-1])["down"]
    if typical and last["down"] is not None and last["down"] < typical * slow_pct / 100:
        return "slow"
    return None


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
