"""Downloads: the Arr apps' own health checks and their queues, and what
qBittorrent is doing. Shown on the Media page; read every minute.

The Arr apps (Sonarr, Radarr, Lidarr, Readarr, Whisparr, Prowlarr, Bazarr)
each keep a list of health warnings ("indexers unavailable", "root folder
missing", "download client unavailable") that nobody sees unless they open
the app. They are read with each app's API key and alerted on once one has
held for 15 minutes. Queue items the app cannot finish on its own (import
blocked, the download failed or stalled) alert after an hour.

qBittorrent: speeds, the connection, and its downloads; an alert when a
download has stalled for hours (`stalled_hours`), when one has errored, and
when qBittorrent has no connection at all (often the VPN under it).

Addresses, keys and passwords are kept in the database and never sent to a
browser. Download titles are shown to admins only unless `titles` says
everyone. An app being down is its service probe's job (services.json).
"""

import json
import re
import sqlite3
from typing import Dict, List, Optional, Tuple

from apiclient import ApiError, Reading, as_int, call  # noqa: F401 (main and the endpoints use these)

POLL_EVERY = 60
REFUSED_AFTER = 600        # an app refusing its key this long alerts
HEALTH_AFTER = 900         # a health warning this old alerts (indexers flap)
PROBLEM_AFTER = 3600       # a queue item needing attention this long alerts
ERRORED_AFTER = 600
OFFLINE_AFTER = 600        # qBittorrent with no connection this long alerts
CLEAR_AFTER = 1800         # a download alert ends once its cause has been gone this long
SHOWN = 50                 # torrents listed on the page
TORRENTS_LIMIT = 32 * 1024 * 1024

VISIBILITY = ("admins", "everyone")
# The stalled-download alert, and the Arr apps' health and queue alerts: sent
# to the notification channels, kept to the Alerts page, or not raised at all.
ALERT_MODES = ("notify", "quiet", "off")
# kind: (label, API path prefix or None for Bazarr's own, has a download queue)
KINDS = {
    "sonarr":   ("Sonarr", "/api/v3", True),
    "radarr":   ("Radarr", "/api/v3", True),
    "lidarr":   ("Lidarr", "/api/v1", True),
    "readarr":  ("Readarr", "/api/v1", True),
    "whisparr": ("Whisparr", "/api/v3", True),
    "prowlarr": ("Prowlarr", "/api/v1", False),
    "bazarr":   ("Bazarr", None, False),
}
QUIET_SOURCES = {"UpdateCheck"}   # "an update is available": shown, never alerted
MAX_APPS = 20

DEFAULT_QBIT = {"enabled": False, "url": "", "username": "", "password": "", "key": ""}
DEFAULT_SETTINGS = {"apps": [], "qbit": DEFAULT_QBIT, "titles": "admins", "stalled_hours": 6,
                    "stalled_alert": "notify", "arr_alert": "notify"}

# qBittorrent's torrent states, grouped as the page shows them.
GROUPS = {
    "downloading": "downloading", "forcedDL": "downloading",
    "metaDL": "metadata", "forcedMetaDL": "metadata",
    "stalledDL": "stalled",
    "queuedDL": "queued",
    "pausedDL": "paused", "stoppedDL": "paused",
    "uploading": "seeding", "forcedUP": "seeding", "stalledUP": "seeding", "queuedUP": "seeding",
    "pausedUP": "done", "stoppedUP": "done",
    "checkingDL": "checking", "checkingUP": "checking", "queuedForChecking": "checking",
    "checkingResumeData": "checking", "moving": "checking",
    "error": "errored", "missingFiles": "errored", "unknown": "errored",
}
LISTED = ("errored", "stalled", "metadata", "downloading", "checking", "queued", "paused")
WATCHED = ("stalled", "metadata", "downloading")   # groups whose progress is followed


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'downloads'").fetchone()
    finally:
        conn.close()
    saved = json.loads(row[0]) if row else {}
    return {**DEFAULT_SETTINGS, **saved, "qbit": {**DEFAULT_QBIT, **(saved.get("qbit") or {})}}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('downloads', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    """Keys and passwords never leave the server; only whether one is saved."""
    q = settings["qbit"]
    return {
        "apps": [{"id": a["id"], "kind": a["kind"], "name": a["name"], "url": a["url"],
                  "enabled": a["enabled"], "has_key": bool(a["key"])} for a in settings["apps"]],
        "qbit": {"enabled": q["enabled"], "url": q["url"], "username": q["username"],
                 "has_password": bool(q["password"]), "has_key": bool(q["key"])},
        "titles": settings["titles"], "stalled_hours": settings["stalled_hours"],
        "stalled_alert": settings["stalled_alert"], "arr_alert": settings["arr_alert"],
    }


def app_ready(app: dict) -> bool:
    return bool(app["enabled"] and app["url"] and app["key"])


def qbit_ready(settings: dict) -> bool:
    q = settings["qbit"]
    return bool(q["enabled"] and q["url"])


def make_id(name: str, taken) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32] or "app"
    found, n = base, 2
    while found in taken:
        found, n = f"{base}-{n}", n + 1
    return found


# --- The Arr apps -------------------------------------------------------------------

def _messages(record: dict) -> str:
    if isinstance(record.get("errorMessage"), str) and record["errorMessage"].strip():
        return record["errorMessage"].strip()
    for status in record.get("statusMessages") or []:
        if not isinstance(status, dict):
            continue
        for text in status.get("messages") or []:
            if isinstance(text, str) and text.strip():
                return text.strip()
        if isinstance(status.get("title"), str) and status["title"].strip():
            return status["title"].strip()
    return ""


def parse_queue(data) -> dict:
    """GET /queue's page: {"total", "problems": [{"id", "title", "state", "message"}]}.
    A problem is an item the app has flagged (warning or error) or cannot
    finish by itself: import blocked, or failed waiting to be handled."""
    records = data.get("records") if isinstance(data, dict) else data
    records = [r for r in records or [] if isinstance(r, dict)]
    total = as_int(data.get("totalRecords")) if isinstance(data, dict) else None
    problems = []
    for r in records:
        flagged = str(r.get("trackedDownloadStatus") or "").lower() in ("warning", "error")
        state = str(r.get("trackedDownloadState") or "")
        if not flagged and state not in ("importBlocked", "failedPending"):
            continue
        problems.append({
            "id": str(r.get("id") if r.get("id") is not None else r.get("downloadId") or ""),
            "title": str(r.get("title") or "")[:200],
            "state": state or str(r.get("status") or ""),
            "message": _messages(r)[:300],
        })
    return {"total": total if total is not None else len(records), "problems": problems}


def parse_health(data, bazarr: bool = False) -> List[dict]:
    """[{"source", "type": "notice"|"warning"|"error", "message", "wiki"}], worst first."""
    if bazarr:
        items = (data or {}).get("data") if isinstance(data, dict) else None
        found = [{"source": str(i.get("object") or "Bazarr")[:80], "type": "warning",
                  "message": str(i.get("issue") or "")[:300], "wiki": ""}
                 for i in items or [] if isinstance(i, dict)]
    else:
        found = []
        for i in data if isinstance(data, list) else []:
            if not isinstance(i, dict):
                continue
            kind = str(i.get("type") or "").lower()
            if kind not in ("notice", "warning", "error"):
                continue
            wiki = i.get("wikiUrl")
            wiki = wiki.get("fullUri") if isinstance(wiki, dict) else wiki
            found.append({"source": str(i.get("source") or "")[:80], "type": kind,
                          "message": str(i.get("message") or "")[:300],
                          "wiki": wiki if isinstance(wiki, str) and wiki.startswith("https://") else ""})
    order = {"error": 0, "warning": 1, "notice": 2}
    return sorted(found, key=lambda h: order[h["type"]])


def fetch_app(app: dict) -> dict:
    """{"version", "health": [...], "queue": {...} or None} from one Arr app."""
    label, prefix, has_queue = KINDS[app["kind"]]
    name = app["name"] or label
    headers = {"X-Api-Key": app["key"]}
    if prefix is None:   # Bazarr
        status = call(name, app["url"], "/api/system/status", headers)
        version = ((status or {}).get("data") or {}).get("bazarr_version") if isinstance(status, dict) else None
        health = parse_health(call(name, app["url"], "/api/system/health", headers), bazarr=True)
        queue = None
    else:
        status = call(name, app["url"], f"{prefix}/system/status", headers)
        version = status.get("version") if isinstance(status, dict) else None
        health = parse_health(call(name, app["url"], f"{prefix}/health", headers))
        queue = parse_queue(call(name, app["url"], f"{prefix}/queue?page=1&pageSize=200", headers)) \
            if has_queue else None
    return {"version": str(version)[:40] if version else None, "health": health, "queue": queue}


# --- qBittorrent -------------------------------------------------------------------

class QbitSession:
    """qBittorrent's login cookie, kept between polls. With an API key
    (qBittorrent 5.2 and later) there is no login at all."""

    def __init__(self):
        self.cookie = ""

    def headers(self, q: dict) -> dict:
        # qBittorrent compares Referer with the address it is reached at (CSRF).
        headers = {"Referer": q["url"].rstrip("/") + "/"}
        if q["key"]:
            headers["Authorization"] = f"Bearer {q['key']}"
        elif self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def login(self, q: dict):
        payload, got = call("qBittorrent", q["url"], "/api/v2/auth/login", {"Referer": q["url"].rstrip("/") + "/"},
                            form={"username": q["username"], "password": q["password"]}, binary=True,
                            want_headers=True)
        text = payload[0].decode("utf-8", "replace").strip()
        cookies = [c.split(";", 1)[0] for c in got.get_all("Set-Cookie") or [] if "=" in c]
        if text.lower().startswith("fails") or (not cookies and text != "Ok."):
            raise ApiError("qBittorrent refused the user name or password", refused=True, status=401)
        if cookies:
            self.cookie = "; ".join(cookies)

    def get(self, q: dict, path: str, binary: bool = False, limit: int = 4 * 1024 * 1024):
        """GET with the session, logging in first or again when qBittorrent asks."""
        if not q["key"] and q["username"] and not self.cookie:
            self.login(q)
        try:
            return call("qBittorrent", q["url"], path, self.headers(q), binary=binary, limit=limit)
        except ApiError as e:
            if e.status != 403 or q["key"] or not q["username"]:
                raise
            self.cookie = ""
            self.login(q)
            return call("qBittorrent", q["url"], path, self.headers(q), binary=binary, limit=limit)


def stall_start(t: dict, group: str) -> float:
    """When qBittorrent says a download stopped moving: its last activity (for
    a stalled one) or when it was added (still fetching metadata); 0 unknown."""
    start = as_int(t.get("added_on")) or 0
    if group == "stalled":
        start = max(start, as_int(t.get("last_activity")) or 0)
    return start if start > 0 else 0


def fetch_qbit(q: dict, session: QbitSession, now: float,
               stalled_since: Dict[str, Tuple[float, float]]) -> dict:
    """{"version", "connection", "dl_speed", "up_speed", "counts", "torrents"}."""
    version = session.get(q, "/api/v2/app/version", binary=True)[0].decode("utf-8", "replace").strip()[:20]
    info = session.get(q, "/api/v2/transfer/info") or {}
    torrents = session.get(q, "/api/v2/torrents/info", limit=TORRENTS_LIMIT) or []
    counts = {g: 0 for g in ("downloading", "metadata", "stalled", "queued", "paused", "seeding", "done",
                             "checking", "errored")}
    listed, still = [], {}
    for t in torrents if isinstance(torrents, list) else []:
        if not isinstance(t, dict):
            continue
        group = GROUPS.get(str(t.get("state")), "errored" if t.get("state") else "checking")
        counts[group] += 1
        if group not in LISTED:
            continue
        key = str(t.get("hash") or t.get("name") or "")
        progress = t.get("progress")
        stuck = None
        if group in WATCHED:
            # The clock runs while progress stays the same, so a torrent that
            # flips to "downloading" for a moment, or uploads a piece (which
            # moves qBittorrent's last activity), keeps its time and does not
            # end the alert only to start it again.
            done = round(float(progress), 4) if isinstance(progress, (int, float)) else 0
            since, before = stalled_since.get(key, (now, done))
            since = since if done == before else now
            if group in ("stalled", "metadata"):
                since = min(since, stall_start(t, group) or now)
                stuck = now - since
            still[key] = (since, done)
        listed.append({
            "hash": key[:64], "name": str(t.get("name") or "")[:200], "state": str(t.get("state") or ""),
            "group": group, "category": str(t.get("category") or "")[:60],
            "progress": round(float(progress), 4) if isinstance(progress, (int, float)) else 0,
            "size": as_int(t.get("size")) or 0, "dlspeed": as_int(t.get("dlspeed")) or 0,
            "eta": as_int(t.get("eta")),
            "stalled_for": stuck,
        })
    stalled_since.clear()
    stalled_since.update(still)
    order = {g: i for i, g in enumerate(LISTED)}
    listed.sort(key=lambda t: (order[t["group"]], -(t["stalled_for"] or 0), -t["progress"]))
    return {
        "version": version or None,
        "connection": str(info.get("connection_status") or "") if isinstance(info, dict) else "",
        "dl_speed": as_int(info.get("dl_info_speed")) or 0 if isinstance(info, dict) else 0,
        "up_speed": as_int(info.get("up_info_speed")) or 0 if isinstance(info, dict) else 0,
        "counts": counts,
        "torrents": listed[:SHOWN],
        "listed_total": len(listed),
    }


# --- What the server holds between polls -------------------------------------------

class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.apps: Dict[str, Reading] = {}
        self.qbit = Reading()
        self.qbit_on = False
        self.session = QbitSession()
        self.stalled_since: Dict[str, Tuple[float, float]] = {}   # hash -> (progress unchanged since, progress)
        self.health_since: Dict[str, float] = {}     # "app:source" -> first seen
        self.problem_since: Dict[str, float] = {}    # "app:item" -> first seen
        self.errored_since: Optional[float] = None
        self.offline_since: Optional[float] = None

    def keep_apps(self, ids):
        for gone in [i for i in self.apps if i not in ids]:
            del self.apps[gone]

    def app_read(self, app_id: str, data: Optional[dict], error: Optional[Exception], now: float):
        reading = self.apps.setdefault(app_id, Reading())
        if error is not None:
            reading.failed(error, now)
            return
        reading.succeeded(data, now)
        seen = {f"{app_id}:{h['source']}" for h in data["health"] if h["type"] != "notice"}
        problems = {f"{app_id}:{p['id']}" for p in (data["queue"] or {}).get("problems", [])}
        for store, now_seen in ((self.health_since, seen), (self.problem_since, problems)):
            for k in [k for k in store if k.split(":", 1)[0] == app_id and k not in now_seen]:
                del store[k]
            for k in now_seen:
                store.setdefault(k, now)

    def qbit_read(self, data: Optional[dict], error: Optional[Exception], now: float):
        if error is not None:
            self.qbit.failed(error, now)
            return
        self.qbit.succeeded(data, now)
        errored = data["counts"]["errored"] > 0
        self.errored_since = (self.errored_since or now) if errored else None
        offline = data["connection"] == "disconnected"
        self.offline_since = (self.offline_since or now) if offline else None

    def stalled(self, hours: float) -> List[dict]:
        data = self.qbit.data if self.qbit_on else None
        return [t for t in (data or {}).get("torrents", [])
                if t["stalled_for"] is not None and t["stalled_for"] >= hours * 3600]
