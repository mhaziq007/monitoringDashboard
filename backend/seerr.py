"""Seerr (and Jellyseerr or Overseerr before it): media requests, read every
5 minutes and shown on the Media page.

Seerr's API is under /api/v1 with its API key in X-Api-Key (Settings,
General). Read: /status (the version), /request/count (totals by state), and
/request?filter=pending|processing|failed&sort=added for the requests
themselves. A request carries no title, only media.tmdbId, so titles come
from /movie/{id} or /tv/{id} (Seerr asks TMDB), kept here once known.

A request's status is 1 pending approval, 2 approved, 3 declined, 4 failed,
5 completed; its media's status 1 unknown, 2 pending, 3 processing, 4
partially available, 5 available (status4k for a 4K request).

Told: requests waiting for approval over an hour, approved requests whose
media has not arrived after `stuck_days` (partly available counts as
arrived: a show still airing), and failed requests.
"""

from datetime import datetime
from typing import Dict, List, Optional, Tuple

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 300
REFUSED_AFTER = 600
PENDING_AFTER = 3600
CLEAR_AFTER = 1800
LISTED = 20
TITLE_LOOKUPS = 30         # new titles asked of Seerr in one read, at most
TITLES_KEPT = 1000

SETTINGS_KEY = "seerr"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "key": "", "stuck_days": 3, "alerts": "notify", "names": "admins"}
REQUEST_STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}
MEDIA_STATUS = {1: "unknown", 2: "pending", 3: "processing", 4: "partial", 5: "available", 6: "blocklisted",
                7: "deleted"}
ARRIVED = ("partial", "available")


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_key": bool(settings["key"]),
            "stuck_days": settings["stuck_days"], "alerts": settings["alerts"], "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["key"])


# --- Talking to Seerr -------------------------------------------------------------

def _when(value) -> Optional[float]:
    """"2026-12-13T10:00:00.000Z" as seconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_request(r: dict) -> Optional[dict]:
    media = r.get("media") if isinstance(r.get("media"), dict) else {}
    kind = str(r.get("type") or media.get("mediaType") or "")
    tmdb = as_int(media.get("tmdbId"))
    if kind not in ("movie", "tv") or not tmdb:
        return None
    is4k = bool(r.get("is4k"))
    who = r.get("requestedBy") if isinstance(r.get("requestedBy"), dict) else {}
    seasons = [as_int(s.get("seasonNumber")) for s in r.get("seasons") or [] if isinstance(s, dict)]
    return {
        "id": as_int(r.get("id")), "type": kind, "tmdb": tmdb, "is4k": is4k, "title": "",
        "status": REQUEST_STATUS.get(as_int(r.get("status")), "unknown"),
        "media_status": MEDIA_STATUS.get(as_int(media.get("status4k" if is4k else "status")), "unknown"),
        "requested_by": str(who.get("displayName") or who.get("username") or who.get("plexUsername")
                            or who.get("jellyfinUsername") or "")[:60],
        "created": _when(r.get("createdAt")), "updated": _when(r.get("updatedAt")),
        "seasons": sorted(s for s in seasons if s is not None)[:40],
    }


def _requests(url: str, key: str, filter_: str, take: int, direction: str = "desc") -> Tuple[List[dict], int]:
    data = call("Seerr", url, f"/api/v1/request?filter={filter_}&take={take}&skip=0&sort=added"
                              f"&sortDirection={direction}", {"X-Api-Key": key})
    if not isinstance(data, dict):
        raise ApiError("Seerr's answer was not its request list: is this the right URL?", refused=True)
    found = [parse_request(r) for r in data.get("results") or [] if isinstance(r, dict)]
    total = as_int((data.get("pageInfo") or {}).get("results")) if isinstance(data.get("pageInfo"), dict) else None
    found = [r for r in found if r]
    return found, total if total is not None else len(found)


def title_of(url: str, key: str, kind: str, tmdb: int) -> str:
    data = call("Seerr", url, f"/api/v1/{kind}/{tmdb}", {"X-Api-Key": key})
    if not isinstance(data, dict):
        return ""
    name = data.get("title") if kind == "movie" else data.get("name")
    year = str(data.get("releaseDate") or data.get("firstAirDate") or "")[:4]
    return f"{str(name or '')[:120]}" + (f" ({year})" if year.isdigit() else "")


def fetch(url: str, key: str, titles: Dict[str, str]) -> dict:
    """Everything shown, with titles filled in from `titles` (which it adds to)."""
    status = call("Seerr", url, "/api/v1/status", {"X-Api-Key": key})
    if not isinstance(status, dict) or "version" not in status:
        raise ApiError("Seerr's answer was not its status: is this the right URL?", refused=True)
    counts = call("Seerr", url, "/api/v1/request/count", {"X-Api-Key": key})
    counts = {k: as_int(v) or 0 for k, v in counts.items()} if isinstance(counts, dict) else {}
    pending, _ = _requests(url, key, "pending", LISTED)
    waiting, waiting_total = _requests(url, key, "processing", 100, "asc")   # oldest first
    failed, failed_total = _requests(url, key, "failed", LISTED)
    asked = 0
    for r in pending + waiting + failed:
        k = f"{r['type']}:{r['tmdb']}"
        if k not in titles and asked < TITLE_LOOKUPS:
            asked += 1
            try:
                titles[k] = title_of(url, key, r["type"], r["tmdb"])
            except ApiError:
                titles[k] = ""
        r["title"] = titles.get(k) or f"{'Movie' if r['type'] == 'movie' else 'Show'} {r['tmdb']}"
    while len(titles) > TITLES_KEPT:
        titles.pop(next(iter(titles)))
    return {
        "version": str(status.get("version") or "")[:20], "counts": counts,
        "pending": pending, "waiting": [r for r in waiting if r["media_status"] not in ARRIVED],
        "waiting_total": waiting_total, "failed": failed, "failed_total": failed_total,
    }


def stuck(data: dict, now: float, days: float) -> List[dict]:
    """Approved requests whose media has not arrived `days` after approval."""
    return [r for r in data.get("waiting", [])
            if now - (r["updated"] or r["created"] or now) >= days * 86400]


def waiting_approval(data: dict, now: float) -> List[dict]:
    return [r for r in data.get("pending", []) if now - (r["created"] or now) >= PENDING_AFTER]


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.titles: Dict[str, str] = {}

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
