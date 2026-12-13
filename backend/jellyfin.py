"""Jellyfin: who is watching what right now, whether it plays directly or is
transcoded (and why, and on what hardware), and what was added recently.
Shown on the Media page.

Read with an API key the admin makes in Jellyfin (Dashboard, API Keys). The
key and address stay on this server; posters come through it too, and only
those of items it has just listed (GET /api/jellyfin/posters/<id>).

What is playing and what was added name titles and people, so they are shown
to admins only unless the setting says everyone. Libraries can be left out of
"Recently added" (a library you would rather not see on a dashboard).
Jellyfin being down is its service probe's job; here the server alerts only
when Jellyfin refuses the key.
"""

import json
import re
import sqlite3
from collections import OrderedDict
from typing import Dict, List, Optional

from apiclient import ApiError, Reading, as_int, call  # noqa: F401 (the endpoints use these)

POLL_EVERY = 30            # what is playing
LIBRARY_EVERY = 600        # counts, libraries and recently added
REFUSED_AFTER = 600
RECENT_SHOWN = 12
SERVED_KEEP = 300
IMAGE_MAX = 4 * 1024 * 1024
IMAGE_CACHE = 48
TICKS = 10_000_000         # Jellyfin counts time in 100 ns ticks

VISIBILITY = ("admins", "everyone", "off")
DEFAULT_SETTINGS = {"enabled": False, "url": "", "key": "", "show": "admins", "hidden_libraries": []}
ITEM_ID = re.compile(r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
METHODS = {"DirectPlay": "Direct play", "DirectStream": "Direct stream", "Transcode": "Transcode"}
RECENT_KINDS = ("movies", "tvshows", "music", "musicvideos", "homevideos", "mixed", "boxsets", "books", None, "")


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'jellyfin'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('jellyfin', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "show": settings["show"],
            "hidden_libraries": settings["hidden_libraries"], "has_key": bool(settings["key"])}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["key"])


# --- Talking to Jellyfin ---------------------------------------------------------------

def _get(url: str, key: str, path: str, **kwargs):
    headers = {"Authorization": f'MediaBrowser Client="Wyrmwatch", Device="dashboard", '
                                f'DeviceId="wyrmwatch-dashboard", Version="1", Token="{key}"'}
    return call("Jellyfin", url, path, headers, **kwargs)


def _id(value) -> Optional[str]:
    return value if isinstance(value, str) and ITEM_ID.match(value) else None


def _text(value, longest: int = 200) -> str:
    return str(value)[:longest] if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def describe(item: dict) -> dict:
    """An item as the page shows it: a title, a line under it, and whose poster."""
    kind = item.get("Type")
    title, subtitle, poster = _text(item.get("Name")), "", _id(item.get("Id"))
    if kind == "Episode":
        series = _text(item.get("SeriesName"))
        season, episode = as_int(item.get("ParentIndexNumber")), as_int(item.get("IndexNumber"))
        code = f"S{season:02d}E{episode:02d}" if season is not None and episode is not None else ""
        title, subtitle = series or title, " · ".join(p for p in (code, _text(item.get("Name"))) if p)
        poster = _id(item.get("SeriesId")) or poster
    elif kind == "Audio":
        artists = item.get("Artists") if isinstance(item.get("Artists"), list) else []
        subtitle = " · ".join(p for p in (", ".join(_text(a, 60) for a in artists[:3]), _text(item.get("Album"))) if p)
        poster = _id(item.get("AlbumId")) or poster
    elif as_int(item.get("ProductionYear")):
        subtitle = str(as_int(item["ProductionYear"]))
    return {"id": _id(item.get("Id")), "type": _text(kind, 40), "title": title, "subtitle": subtitle,
            "poster": poster, "runtime": (as_int(item.get("RunTimeTicks")) or 0) / TICKS or None}


def _reasons(value) -> List[str]:
    if isinstance(value, list):
        found = [v for v in value if isinstance(v, str)]
    elif isinstance(value, str):
        found = [v.strip() for v in value.split(",") if v.strip()]
    else:
        found = []
    # "VideoCodecNotSupported" -> "video codec not supported"
    return [re.sub(r"(?<!^)(?=[A-Z])", " ", r).lower()[:60] for r in found[:6]]


def parse_sessions(data) -> List[dict]:
    """GET /Sessions: what each session is playing, most recent first."""
    playing = []
    for s in data if isinstance(data, list) else []:
        if not isinstance(s, dict) or not isinstance(s.get("NowPlayingItem"), dict):
            continue
        state = s.get("PlayState") if isinstance(s.get("PlayState"), dict) else {}
        method = METHODS.get(state.get("PlayMethod"), "")
        tc = s.get("TranscodingInfo") if isinstance(s.get("TranscodingInfo"), dict) else None
        transcode = None
        if tc and method == "Transcode":
            hw = tc.get("HardwareAccelerationType")
            transcode = {
                "video_direct": bool(tc.get("IsVideoDirect")), "audio_direct": bool(tc.get("IsAudioDirect")),
                "video_codec": _text(tc.get("VideoCodec"), 20), "audio_codec": _text(tc.get("AudioCodec"), 20),
                "height": as_int(tc.get("Height")), "bitrate": as_int(tc.get("Bitrate")),
                "hardware": _text(hw, 20) if hw and str(hw).lower() != "none" else "",
                "reasons": _reasons(tc.get("TranscodeReasons")),
                "progress": tc.get("CompletionPercentage") if isinstance(tc.get("CompletionPercentage"), (int, float)) else None,
            }
        playing.append({
            "session": _text(s.get("Id"), 64), "user": _text(s.get("UserName"), 60),
            "client": _text(s.get("Client"), 60), "device": _text(s.get("DeviceName"), 60),
            "item": describe(s["NowPlayingItem"]),
            # None when the player has not reported where it is (some apps never do).
            "position": ticks / TICKS if (ticks := as_int(state.get("PositionTicks"))) is not None else None,
            "paused": bool(state.get("IsPaused")), "method": method, "transcode": transcode,
            "active": _text(s.get("LastActivityDate"), 40),
        })
    playing.sort(key=lambda p: p["active"], reverse=True)
    return playing


def fetch_sessions(url: str, key: str) -> List[dict]:
    return parse_sessions(_get(url, key, "/Sessions?activeWithinSeconds=960"))


def group_recent(items: List[dict], shown: int = RECENT_SHOWN) -> List[dict]:
    """Newest first; a show's new episodes are one entry ("3 new episodes")."""
    items = sorted((i for i in items if isinstance(i, dict)), key=lambda i: _text(i.get("DateCreated"), 40),
                   reverse=True)
    out, by_series = [], {}
    for item in items:
        entry = describe(item)
        if not entry["id"]:
            continue
        series = _id(item.get("SeriesId")) if item.get("Type") == "Episode" else None
        if series and series in by_series:
            by_series[series]["count"] += 1
            continue
        entry.update(added=_text(item.get("DateCreated"), 40), count=1)
        if series:
            by_series[series] = entry
        out.append(entry)
    for entry in by_series.values():
        if entry["count"] > 1:
            entry["subtitle"] = f"{entry['count']} new episodes"
    return out[:shown]


def fetch_library(url: str, key: str, hidden: List[str]) -> dict:
    """{"version", "server", "counts", "libraries", "recent"}."""
    info = _get(url, key, "/System/Info") or {}
    counts = _get(url, key, "/Items/Counts") or {}
    folders = _get(url, key, "/Library/VirtualFolders") or []
    libraries = [{"id": _id(f.get("ItemId")), "name": _text(f.get("Name"), 80),
                  "type": _text(f.get("CollectionType"), 40)}
                 for f in folders if isinstance(f, dict) and _id(f.get("ItemId"))]
    items = []
    for lib in libraries:
        if lib["id"] in hidden or lib["type"] not in RECENT_KINDS:
            continue
        page = _get(url, key, f"/Items?ParentId={lib['id']}&Recursive=true&SortBy=DateCreated&SortOrder=Descending"
                              "&IncludeItemTypes=Movie,Episode,MusicAlbum,MusicVideo,Video,Book&Limit=30"
                              "&Fields=DateCreated&EnableTotalRecordCount=false&EnableImages=false") or {}
        if isinstance(page, dict) and isinstance(page.get("Items"), list):
            items += page["Items"]
    pick = lambda k: as_int(counts.get(k)) if isinstance(counts, dict) else None  # noqa: E731
    return {
        "version": _text(info.get("Version"), 40) if isinstance(info, dict) else "",
        "server": _text(info.get("ServerName"), 80) if isinstance(info, dict) else "",
        "counts": {"movies": pick("MovieCount"), "series": pick("SeriesCount"), "episodes": pick("EpisodeCount"),
                   "albums": pick("AlbumCount"), "songs": pick("SongCount"), "books": pick("BookCount")},
        "libraries": libraries,
        "recent": group_recent(items),
    }


def fetch_poster(url: str, key: str, item_id: str):
    data, kind = _get(url, key, f"/Items/{item_id}/Images/Primary?fillHeight=360&quality=85", binary=True,
                      limit=IMAGE_MAX)
    kind = kind.split(";")[0].strip().lower()
    if kind not in ("image/jpeg", "image/webp", "image/png"):
        raise ApiError(f"Jellyfin sent {kind or 'something'} instead of an image")
    return data, kind


# --- What the server holds between polls -------------------------------------------

class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.sessions = Reading()
        self.library = Reading()
        self.served: "OrderedDict[str, bool]" = OrderedDict()
        self.images: "OrderedDict[str, tuple]" = OrderedDict()

    @property
    def refusing(self) -> Reading:
        """The reading that says whether Jellyfin takes the key: the newer one."""
        a, b = self.sessions, self.library
        return a if (a.checked or 0) >= (b.checked or 0) else b

    def library_due(self, now: float) -> bool:
        return self.library.checked is None or now - self.library.checked >= LIBRARY_EVERY \
            or self.library.ok is False

    def hand_out(self, ids):
        """Posters of these items may now be fetched."""
        for item_id in ids:
            if item_id:
                self.served[item_id] = True
                self.served.move_to_end(item_id)
        while len(self.served) > SERVED_KEEP:
            self.served.popitem(last=False)

    def may_serve(self, item_id: str) -> bool:
        return item_id in self.served

    def cached_image(self, item_id: str):
        image = self.images.get(item_id)
        if image:
            self.images.move_to_end(item_id)
        return image

    def keep_image(self, item_id: str, image: tuple):
        self.images[item_id] = image
        while len(self.images) > IMAGE_CACHE:
            self.images.popitem(last=False)

    def public(self) -> dict:
        r = self.refusing
        return {"configured": self.configured, "ok": r.ok, "error": r.error, "checked": r.checked}
