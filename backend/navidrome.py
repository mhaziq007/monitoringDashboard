"""Navidrome: what is playing, the library's size and its scans, and the
albums added, played lately and played most, read every 30 seconds (the
lists every 10 minutes) and shown on the Music page.

Navidrome speaks the Subsonic API under /rest, answering JSON with f=json:
{"subsonic-response": {"status": "ok" | "failed", "error": {code, message},
...}}. Signed in either with an API key (apiKey=, Navidrome's OpenSubsonic
extension) or a user name with the salted token of its password (u=, t=
md5(password + s), s=), as server/subsonic/middlewares.go checks. Read:
ping, getNowPlaying (entries with username, playerName, minutesAgo, title,
artist, album, coverArt, duration, positionMs, state), getScanStatus
(scanning, count, folderCount, lastScan) and getAlbumList2 with type newest,
recent and frequent (albums with name, artist, coverArt, songCount, year,
playCount, created, played). Cover art (getCoverArt) comes through this
server, and only for covers it has just listed.

Told: Navidrome refusing the login, and a scan that ended with an error.
Down is its service probe's job.
"""

import hashlib
import secrets
import urllib.parse
from datetime import datetime
from typing import List, Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 30
LISTS_EVERY = 600
REFUSED_AFTER = 600
ALBUMS = 12
COVER_MAX = 4 * 1024 * 1024
CLIENT = "homelab-dashboard"
SETTINGS_KEY = "navidrome"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "username": "", "password": "", "api_key": "",
                    "alerts": "notify", "names": "admins"}
LISTS = ("newest", "recent", "frequent")


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "username": settings["username"],
            "has_password": bool(settings["password"]), "has_api_key": bool(settings["api_key"]),
            "alerts": settings["alerts"], "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"]
                and (settings["api_key"] or (settings["username"] and settings["password"])))


def _auth(settings: dict) -> dict:
    """The sign-in parameters, a fresh salt each call."""
    base = {"v": "1.16.1", "c": CLIENT, "f": "json"}
    if settings.get("api_key"):
        return {**base, "apiKey": settings["api_key"]}
    salt = secrets.token_hex(8)
    token = hashlib.md5((settings["password"] + salt).encode()).hexdigest()
    return {**base, "u": settings["username"], "t": token, "s": salt}


def _get(settings: dict, method: str, **params) -> dict:
    query = urllib.parse.urlencode({**_auth(settings), **params})
    data = call("Navidrome", settings["url"], f"/rest/{method}?{query}")
    body = data.get("subsonic-response") if isinstance(data, dict) else None
    if not isinstance(body, dict):
        raise ApiError("Navidrome's answer was not a Subsonic response: is this the right URL?", refused=True)
    if body.get("status") != "ok":
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        code = as_int(error.get("code"))
        # 40: wrong user name or password, 44: API key not valid, 50: not allowed.
        raise ApiError(f"Navidrome said: {str(error.get('message') or 'failed')[:200]}",
                       refused=code in (40, 41, 42, 43, 44, 50), status=code)
    return body


def _when(value) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_playing(e: dict) -> dict:
    return {
        "user": str(e.get("username") or "")[:60], "player": str(e.get("playerName") or "")[:60],
        "title": str(e.get("title") or "")[:200], "artist": str(e.get("artist") or "")[:200],
        "album": str(e.get("album") or "")[:200], "cover": str(e.get("coverArt") or "")[:120],
        "duration": as_int(e.get("duration")), "position": (as_int(e.get("positionMs")) or 0) / 1000,
        "state": str(e.get("state") or "playing")[:20], "minutes_ago": as_int(e.get("minutesAgo")) or 0,
        "year": as_int(e.get("year")), "suffix": str(e.get("suffix") or "")[:10],
        "bitrate": as_int(e.get("bitRate")),
    }


def parse_album(a: dict) -> dict:
    return {
        "id": str(a.get("id") or "")[:120], "name": str(a.get("name") or "")[:200],
        "artist": str(a.get("artist") or "")[:200], "cover": str(a.get("coverArt") or "")[:120],
        "songs": as_int(a.get("songCount")) or 0, "year": as_int(a.get("year")),
        "plays": as_int(a.get("playCount")) or 0, "added": _when(a.get("created")), "played": _when(a.get("played")),
    }


def fetch_now(settings: dict) -> dict:
    """What is playing and the scan, every 30 seconds."""
    _get(settings, "ping")
    playing = _get(settings, "getNowPlaying").get("nowPlaying") or {}
    scan = _get(settings, "getScanStatus").get("scanStatus") or {}
    entries = playing.get("entry") if isinstance(playing, dict) else []
    return {
        "playing": [parse_playing(e) for e in entries or [] if isinstance(e, dict)][:20],
        "scan": {"scanning": bool(scan.get("scanning")), "songs": as_int(scan.get("count")),
                 "folders": as_int(scan.get("folderCount")), "last": _when(scan.get("lastScan")),
                 "error": str(scan.get("error") or "")[:200]},
    }


def fetch_lists(settings: dict) -> dict:
    """Albums added lately, played lately and played most, every 10 minutes."""
    out = {}
    for kind in LISTS:
        body = _get(settings, "getAlbumList2", type=kind, size=ALBUMS)
        albums = (body.get("albumList2") or {}).get("album") if isinstance(body.get("albumList2"), dict) else []
        out[kind] = [parse_album(a) for a in albums or [] if isinstance(a, dict)]
    return out


def fetch_cover(settings: dict, cover_id: str):
    query = urllib.parse.urlencode({**_auth(settings), "id": cover_id, "size": 300})
    data, kind = call("Navidrome", settings["url"], f"/rest/getCoverArt?{query}", binary=True, limit=COVER_MAX)
    kind = kind.split(";")[0].strip().lower()
    if not kind.startswith("image/"):
        raise ApiError("Navidrome sent something other than a picture")
    return data, kind


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.lists: Optional[dict] = None
        self.lists_at = 0.0
        self.covers = {}                 # cover id -> (bytes, type), the last few fetched

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def shown_covers(self) -> set:
        """Covers this server may hand out: those it is showing."""
        data, lists = self.data or {}, self.lists or {}
        found = {p["cover"] for p in data.get("playing", [])}
        found |= {a["cover"] for albums in lists.values() for a in albums}
        return {c for c in found if c}

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
