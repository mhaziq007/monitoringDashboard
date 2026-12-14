"""Tdarr: its transcode and health-check queues, failed files, space saved and
what each node's workers are doing, read every 2 minutes and shown on the
Media page.

Tdarr's server API is under /api/v2, with an API key in X-Api-Key when
Tdarr's own authentication is on. Read:
- POST /api/v2/cruddb {"data": {"collection": "StatisticsJSONDB", "mode":
  "getById", "docID": "statistics"}}: the counts. table1Count is the
  transcode queue, table2Count transcoded, table3Count failed transcodes;
  table4 to 6 the same for health checks; sizeDiff the space saved in GB.
- GET /api/v2/get-nodes: {node id: {nodeName, nodePaused, workers: {id:
  {file, percentage, ETA, fps, status, workerType}}}}.
- POST /api/v2/client/status-tables with table3: the latest failed files.

Told: more files failing (a note, with how many) and files waiting with no
worker running for half an hour, when no node is paused on purpose (an alert
until work resumes or the queue empties).
"""

from typing import List, Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 120
REFUSED_AFTER = 600
IDLE_AFTER = 1800
CLEAR_AFTER = 600
FAILED_SHOWN = 5

SETTINGS_KEY = "tdarr"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "key": "", "alerts": "notify", "names": "admins"}


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_key": bool(settings["key"]),
            "alerts": settings["alerts"], "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


# --- Talking to Tdarr ------------------------------------------------------------

def _headers(key: str) -> dict:
    return {"X-Api-Key": key} if key else {}


def _count(stats: dict, n: int) -> int:
    """A table's count; newer servers add one of only what the UI can show."""
    viewable = as_int(stats.get(f"table{n}ViewableCount"))
    return viewable if viewable else as_int(stats.get(f"table{n}Count")) or 0


def _file(path) -> str:
    """A file's name without its folders."""
    return str(path or "").replace("\\", "/").rsplit("/", 1)[-1][:160]


def parse_nodes(nodes) -> List[dict]:
    found = []
    for node_id, node in (nodes or {}).items() if isinstance(nodes, dict) else []:
        if not isinstance(node, dict):
            continue
        workers = []
        for w in (node.get("workers") or {}).values() if isinstance(node.get("workers"), dict) else []:
            if not isinstance(w, dict):
                continue
            percent = w.get("percentage")
            workers.append({
                "type": str(w.get("workerType") or "")[:30], "file": _file(w.get("file")),
                "percent": round(float(percent), 1) if isinstance(percent, (int, float)) else None,
                "eta": str(w.get("ETA") or "")[:20], "fps": as_int(w.get("fps")),
                "status": str(w.get("status") or "")[:60],
            })
        found.append({"name": str(node.get("nodeName") or node_id)[:60], "paused": bool(node.get("nodePaused")),
                      "workers": workers})
    return sorted(found, key=lambda n: n["name"].lower())


def fetch(url: str, key: str) -> dict:
    stats = call("Tdarr", url, "/api/v2/cruddb", _headers(key), body={
        "data": {"collection": "StatisticsJSONDB", "mode": "getById", "docID": "statistics"}})
    if not isinstance(stats, dict) or not any(k.startswith("table") for k in stats):
        raise ApiError("Tdarr's answer was not its statistics: is this the server's address (port 8265)?",
                       refused=True)
    nodes = parse_nodes(call("Tdarr", url, "/api/v2/get-nodes", _headers(key)))
    failed_files = []
    try:
        table = call("Tdarr", url, "/api/v2/client/status-tables", _headers(key), body={
            "data": {"start": 0, "pageSize": FAILED_SHOWN, "filters": [], "sorts": [], "opts": {"table": "table3"}}})
        failed_files = [_file(f.get("file")) for f in (table or {}).get("array") or [] if isinstance(f, dict)]
    except ApiError:
        pass   # older servers: the counts are enough
    size_diff = stats.get("sizeDiff")
    return {
        "files": as_int(stats.get("totalFileCount")),
        "transcode_queue": _count(stats, 1), "transcoded": _count(stats, 2), "transcode_failed": _count(stats, 3),
        "health_queue": _count(stats, 4), "healthy": _count(stats, 5), "health_failed": _count(stats, 6),
        "saved": round(float(size_diff) * 1e9) if isinstance(size_diff, (int, float)) else None,
        "nodes": nodes, "failed_files": [f for f in failed_files if f],
    }


def queued(data: dict) -> int:
    return data["transcode_queue"] + data["health_queue"]


def failed(data: dict) -> int:
    return data["transcode_failed"] + data["health_failed"]


def working(data: dict) -> int:
    return sum(len(n["workers"]) for n in data["nodes"])


def idle(data: dict) -> bool:
    """Files waiting, nothing working on them, and no node paused on purpose."""
    return queued(data) > 0 and working(data) == 0 and not any(n["paused"] for n in data["nodes"])


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.idle_since: Optional[float] = None
        self.failed_seen: Optional[int] = None    # failed files at the last read: more is news

    def read(self, data: dict, now: float):
        self.reading.succeeded(data, now)
        if not idle(data):
            self.idle_since = None
        elif self.idle_since is None:
            self.idle_since = now

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
