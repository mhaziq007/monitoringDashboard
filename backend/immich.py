"""Immich: the photo library's size, its storage, what its job queues are
doing, and a rotating photo for the Media page.

Read with an API key the admin makes in Immich (Account settings, API keys).
The key stays on this server: the browser gets the figures, and photos come
through this server too (GET /api/immich/photos/<id>), so no page ever learns
Immich's address or key. Only photos this server has just picked at random
can be fetched that way, so the endpoint cannot be used to browse the library.

Random photos are asked for with Immich 3's search filter, on the timeline
only: archived, hidden and locked photos never come up. "On this day" comes
from Immich's own memories (GET /memories?for=<today>), hourly, and needs
the key's memory.read permission; without it the rest still works. The job queues need
an admin's key (GET /queues, or /jobs on older servers); with a key that
cannot read them the page shows the rest and says so.

Immich being down is the service probe's job (services.json). Here the server
alerts when Immich answers but refuses the key, and when a queue has had jobs
waiting with none running for half an hour.
"""

import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Dict, List, Optional

POLL_EVERY = 120
TIMEOUT = 10
REFUSED_AFTER = 600        # seconds of refused requests before an alert
STUCK_AFTER = 1800         # seconds a queue may hold waiting jobs with none running
POOL_SIZE = 30             # random photos fetched at once
POOL_FRESH = 1800          # a pool older than this is refilled
SERVED_KEEP = 200          # photo ids handed out recently, the only ones the image endpoint serves
IMAGE_MAX = 12 * 1024 * 1024
IMAGE_CACHE = 16           # previews kept in memory, so several tabs do not ask Immich again
MEMORIES_EVERY = 3600      # "On this day" is read hourly (and when the date changes)
MEMORY_PHOTOS = 8          # photos shown from each memory
MEMORIES_SHOWN = 6         # memories (years) shown

VISIBILITY = ("admins", "everyone", "off")   # who sees the photo frame
DEFAULT_SETTINGS = {"enabled": False, "url": "", "key": "", "photos": "admins"}

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

QUEUE_NAMES = {
    "thumbnailGeneration": "Thumbnails",
    "metadataExtraction": "Metadata",
    "videoConversion": "Video conversion",
    "faceDetection": "Face detection",
    "facialRecognition": "Face recognition",
    "smartSearch": "Smart search",
    "duplicateDetection": "Duplicate detection",
    "backgroundTask": "Background tasks",
    "storageTemplateMigration": "Storage template",
    "migration": "Migration",
    "search": "Search",
    "sidecar": "Sidecar files",
    "library": "External libraries",
    "notifications": "Notifications",
    "backupDatabase": "Database backup",
    "ocr": "Text recognition",
    "workflow": "Workflows",
    "integrityCheck": "Integrity check",
    "editor": "Editor",
}


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'immich'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('immich', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    """The API key never leaves the server."""
    return {"enabled": settings["enabled"], "url": settings["url"], "photos": settings["photos"],
            "has_key": bool(settings["key"])}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["key"])


# --- Talking to Immich ------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class ImmichError(Exception):
    def __init__(self, message: str, refused: bool = False, status: Optional[int] = None):
        super().__init__(message)
        self.refused = refused     # Immich answered and said no: the key, not the network
        self.status = status


def _call(url: str, key: str, path: str, body: Optional[dict] = None, binary: bool = False,
          limit: int = 4 * 1024 * 1024):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"x-api-key": key, "User-Agent": "homelab-dashboard",
               "Accept": "*/*" if binary else "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url.rstrip("/") + "/api" + path, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            payload = response.read(limit + 1)
            kind = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise ImmichError(f"Immich answered with a redirect ({e.code}); check the URL "
                              "(behind a reverse proxy, use the address Immich itself listens on)",
                              refused=True, status=e.code)
        if e.code == 401:
            raise ImmichError("Immich refused the API key (401); was it deleted?", refused=True, status=401)
        if e.code == 403:
            raise ImmichError(f"the API key may not do this ({path}: 403)", refused=True, status=403)
        raise ImmichError(f"Immich answered {e.code} to {path}", refused=e.code != 404 and e.code < 500,
                          status=e.code)
    except urllib.error.URLError as e:
        raise ImmichError(f"could not reach Immich: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise ImmichError(f"could not reach Immich: {e}")
    if len(payload) > limit:
        raise ImmichError(f"Immich's answer to {path} was too large")
    if binary:
        return payload, kind
    try:
        return json.loads(payload)
    except ValueError:
        raise ImmichError("Immich's answer was not JSON; is this the right URL?", refused=True)


def _int(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_queues(data) -> List[dict]:
    """GET /queues (a list) or the older GET /jobs (an object by name), as
    [{"name", "label", "active", "waiting", "delayed", "failed", "paused"}]."""
    if isinstance(data, list):
        items = [(q.get("name"), q.get("statistics") or {}, q.get("isPaused"))
                 for q in data if isinstance(q, dict)]
    elif isinstance(data, dict):
        items = [(name, (q or {}).get("jobCounts") or {}, ((q or {}).get("queueStatus") or {}).get("isPaused"))
                 for name, q in data.items() if isinstance(q, dict)]
    else:
        return []
    out = []
    for name, stats, paused in items:
        if not isinstance(name, str) or name not in QUEUE_NAMES:
            continue
        counts = {k: _int(stats.get(k)) or 0 for k in ("active", "waiting", "delayed", "failed")}
        out.append({"name": name, "label": QUEUE_NAMES[name], **counts, "paused": bool(paused)})
    order = list(QUEUE_NAMES)
    return sorted(out, key=lambda q: order.index(q["name"]))


def fetch_overview(url: str, key: str) -> dict:
    """Everything the page shows but the photos. Storage needs the
    server.storage permission, counts and queues an admin's key; each is left
    out (with a note) when the key cannot read it. A refused key fails the lot."""
    version = _call(url, key, "/server/version")
    notes = []
    try:
        storage = _call(url, key, "/server/storage")
    except ImmichError as e:
        if e.status != 403:
            raise
        storage = {}
        notes.append("storage needs the server.storage permission")
    try:
        stats = _call(url, key, "/server/statistics")
        library = {"photos": _int(stats.get("photos")), "videos": _int(stats.get("videos")),
                   "size": _int(stats.get("usage")), "users": len(stats.get("usageByUser") or []),
                   "everyone": True}
    except ImmichError as e:
        if not e.refused:
            raise
        try:   # the key's own user only
            stats = _call(url, key, "/assets/statistics")
            library = {"photos": _int(stats.get("images")), "videos": _int(stats.get("videos")),
                       "size": None, "users": 1, "everyone": False}
        except ImmichError as e2:
            if not e2.refused:
                raise
            library = None
        notes.append("library totals for every user need an admin's key")
    try:
        try:
            queues = parse_queues(_call(url, key, "/queues"))
        except ImmichError as e:
            if e.status != 404:
                raise
            queues = parse_queues(_call(url, key, "/jobs"))   # older servers
    except ImmichError as e:
        if not e.refused:
            raise
        queues = None
        notes.append("the job queues need an admin's key")
    return {
        "version": "{major}.{minor}.{patch}".format(**{k: _int(version.get(k)) or 0
                                                         for k in ("major", "minor", "patch")}),
        "storage": {"size": _int(storage.get("diskSizeRaw")), "used": _int(storage.get("diskUseRaw")),
                    "free": _int(storage.get("diskAvailableRaw")),
                    "percent": storage.get("diskUsagePercentage")
                    if isinstance(storage.get("diskUsagePercentage"), (int, float)) else None},
        "library": library,
        "queues": queues,
        "notes": notes,
    }


def random_photos(url: str, key: str, count: int = POOL_SIZE) -> List[dict]:
    """Photos on the timeline, at random, with the date and place they were taken."""
    body = {"size": count, "withExif": True,
            "filter": {"type": {"eq": "IMAGE"}, "visibility": {"eq": "timeline"}}}
    assets = _call(url, key, "/search/random", body)
    photos = []
    for a in assets if isinstance(assets, list) else []:
        if not isinstance(a, dict) or not UUID.match(str(a.get("id") or "")) or a.get("type") != "IMAGE":
            continue
        if a.get("isTrashed") or a.get("visibility") not in (None, "timeline"):
            continue
        exif = a.get("exifInfo") or {}
        place = ", ".join(str(p) for p in (exif.get("city"), exif.get("country")) if isinstance(p, str) and p)
        taken = exif.get("dateTimeOriginal") or a.get("localDateTime") or a.get("fileCreatedAt")
        photos.append({"id": a["id"], "taken": taken if isinstance(taken, str) else None,
                       "place": place[:120], "width": _int(a.get("width")), "height": _int(a.get("height"))})
    return photos


def fetch_memories(url: str, key: str, day: str) -> List[dict]:
    """Immich's "On this day" for `day` (YYYY-MM-DD): GET /memories?for=<day>
    &type=on_this_day, each with data.year and its assets. Needs the key's
    memory.read permission; the memories are the key owner's."""
    found = _call(url, key, f"/memories?for={day}&type=on_this_day")
    out = []
    for m in found if isinstance(found, list) else []:
        if not isinstance(m, dict) or m.get("type") != "on_this_day" or m.get("deletedAt"):
            continue
        year = _int((m.get("data") or {}).get("year")) if isinstance(m.get("data"), dict) else None
        photos = []
        for a in m.get("assets") or []:
            if not isinstance(a, dict) or not UUID.match(str(a.get("id") or "")) or a.get("isTrashed"):
                continue
            if a.get("visibility") not in (None, "timeline") or a.get("type") not in ("IMAGE", "VIDEO"):
                continue
            exif = a.get("exifInfo") or {}
            taken = exif.get("dateTimeOriginal") or a.get("localDateTime") or a.get("fileCreatedAt")
            photos.append({"id": a["id"], "taken": taken if isinstance(taken, str) else None,
                           "place": ", ".join(str(p) for p in (exif.get("city"), exif.get("country"))
                                              if isinstance(p, str) and p)[:120],
                           "video": a.get("type") == "VIDEO",
                           "width": _int(a.get("width")), "height": _int(a.get("height"))})
        if year and photos:
            out.append({"year": year, "count": len(photos), "photos": photos[:MEMORY_PHOTOS]})
    return sorted(out, key=lambda m: -m["year"])[:MEMORIES_SHOWN]


def fetch_preview(url: str, key: str, asset_id: str, size: str = "preview"):
    """(bytes, content type) of Immich's preview of a photo, a JPEG or WebP
    sized for a screen (or its small thumbnail)."""
    size = size if size in ("preview", "thumbnail") else "preview"
    data, kind = _call(url, key, f"/assets/{asset_id}/thumbnail?size={size}", binary=True, limit=IMAGE_MAX)
    kind = kind.split(";")[0].strip().lower()
    if kind not in ("image/jpeg", "image/webp", "image/png", "image/avif"):
        raise ImmichError(f"Immich sent {kind or 'something'} instead of an image")
    return data, kind


# --- What the server holds between polls -------------------------------------------

class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.ok: Optional[bool] = None
        self.error = ""
        self.refused = False
        self.checked: Optional[float] = None
        self.failing_since: Optional[float] = None
        self.overview: Optional[dict] = None
        self.stuck_since: Dict[str, float] = {}
        self.pool: List[dict] = []
        self.pool_at = 0.0
        self.served: "OrderedDict[str, dict]" = OrderedDict()
        self.images: "OrderedDict[str, tuple]" = OrderedDict()
        self.memories: Optional[List[dict]] = None
        self.memories_day = ""
        self.memories_at = 0.0
        self.memories_error = ""

    def succeeded(self, overview: dict, now: float):
        self.ok, self.error, self.refused, self.checked, self.failing_since = True, "", False, now, None
        self.overview = overview
        for q in overview.get("queues") or []:
            stuck = q["waiting"] > 0 and q["active"] == 0 and not q["paused"]
            if stuck:
                self.stuck_since.setdefault(q["name"], now)
            else:
                self.stuck_since.pop(q["name"], None)

    def failed(self, error: ImmichError, now: float):
        self.ok, self.error, self.refused, self.checked = False, str(error), error.refused, now
        if self.failing_since is None:
            self.failing_since = now

    def public(self) -> dict:
        return {"configured": self.configured, "ok": self.ok, "error": self.error, "checked": self.checked}

    # Photos -------------------------------------------------------------------

    def next_photos(self, count: int, now: float, refill) -> List[dict]:
        """`count` photos from the pool, refilled (with `refill()`) when it runs
        low or goes stale. Each one handed out may then be fetched."""
        if len(self.pool) < count or now - self.pool_at > POOL_FRESH:
            self.pool = refill()
            self.pool_at = now
        picked, self.pool = self.pool[:count], self.pool[count:]
        for photo in picked:
            self.served[photo["id"]] = photo
            self.served.move_to_end(photo["id"])
        while len(self.served) > SERVED_KEEP:
            self.served.popitem(last=False)
        return picked

    def memories_due(self, day: str, now: float) -> bool:
        return day != self.memories_day or now - self.memories_at >= MEMORIES_EVERY

    def may_serve(self, asset_id: str) -> bool:
        """Only photos just picked for the frame, or in today's memories."""
        return asset_id in self.served or any(
            p["id"] == asset_id for m in self.memories or [] for p in m["photos"])

    def cached_image(self, asset_id: str):
        image = self.images.get(asset_id)
        if image:
            self.images.move_to_end(asset_id)
        return image

    def keep_image(self, asset_id: str, image: tuple):
        self.images[asset_id] = image
        while len(self.images) > IMAGE_CACHE:
            self.images.popitem(last=False)


def stuck_queues(status: Status, now: float, held: float) -> List[dict]:
    queues = {q["name"]: q for q in (status.overview or {}).get("queues") or []}
    return [queues[name] for name, since in status.stuck_since.items()
            if name in queues and now - since >= held]
