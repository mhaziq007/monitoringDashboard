"""Backrest: each backup plan's last run, its last good backup and the 30
days behind it, read from Backrest's summary dashboard every 5 minutes and
shown on the Health page.

Backrest speaks Connect (JSON over POST): POST /v1.Backrest/GetSummaryDashboard
with "{}". Its 64-bit numbers come quoted, its statuses as names
("STATUS_SUCCESS"). With Backrest's login turned on, the dashboard signs in
with HTTP basic auth on each request (Backrest accepts it); the user name and
password stay in the database.

Alerts: a plan whose latest backup failed (until one succeeds), a scheduled
plan with no good backup for `stale_hours`, and Backrest refusing the login.
Backrest down is its service probe's job.
"""

import base64
import json
import sqlite3
from typing import List, Optional

from apiclient import ApiError, Reading, as_int, call  # noqa: F401 (main and the endpoints use these)

POLL_EVERY = 300
REFUSED_AFTER = 600
DEFAULT_SETTINGS = {"enabled": False, "url": "", "username": "", "password": "", "stale_hours": 36}

GOOD = ("STATUS_SUCCESS", "STATUS_WARNING")
FINISHED = GOOD + ("STATUS_ERROR", "STATUS_SYSTEM_CANCELLED", "STATUS_USER_CANCELLED")
SHORT = {"STATUS_SUCCESS": "ok", "STATUS_WARNING": "warning", "STATUS_ERROR": "failed",
         "STATUS_INPROGRESS": "running", "STATUS_PENDING": "pending",
         "STATUS_SYSTEM_CANCELLED": "cancelled", "STATUS_USER_CANCELLED": "cancelled"}


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'backrest'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('backrest', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "username": settings["username"],
            "has_password": bool(settings["password"]), "stale_hours": settings["stale_hours"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


# --- Talking to Backrest ---------------------------------------------------------------

def _status(value) -> str:
    """A status as its name; Connect may also send the enum's number."""
    numbers = {0: "STATUS_UNKNOWN", 1: "STATUS_PENDING", 2: "STATUS_INPROGRESS", 3: "STATUS_SUCCESS",
               4: "STATUS_ERROR", 5: "STATUS_SYSTEM_CANCELLED", 6: "STATUS_USER_CANCELLED", 7: "STATUS_WARNING"}
    if isinstance(value, int) and not isinstance(value, bool):
        return numbers.get(value, "STATUS_UNKNOWN")
    return value if isinstance(value, str) else "STATUS_UNKNOWN"


def _ms(value) -> Optional[float]:
    n = as_int(value)
    return n / 1000 if n else None


def parse_plan(summary: dict) -> dict:
    chart = summary.get("recentBackups") if isinstance(summary.get("recentBackups"), dict) else {}
    columns = [chart.get(k) if isinstance(chart.get(k), list) else []
               for k in ("timestampMs", "durationMs", "status", "bytesAdded")]
    runs = sorted(({"time": _ms(t), "duration": (as_int(d) or 0) / 1000, "status": _status(s),
                    "bytes_added": as_int(b) or 0}
                   for t, d, s, b in zip(*columns) if _ms(t)), key=lambda r: r["time"], reverse=True)
    last = runs[0] if runs else None
    finished = next((r for r in runs if r["status"] in FINISHED), None)
    good = next((r for r in runs if r["status"] in GOOD), None)
    history = []
    for day in summary.get("historyLast30days") or []:
        if not isinstance(day, dict):
            continue
        found = {_status(c.get("status")) for c in day.get("statusCounts") or []
                 if isinstance(c, dict) and (as_int(c.get("count")) or 0) > 0}
        state = "failed" if "STATUS_ERROR" in found else "warning" if "STATUS_WARNING" in found \
            else "ok" if "STATUS_SUCCESS" in found else "none"
        history.append({"day": _ms(day.get("timestampMs")), "state": state, "overdue": bool(day.get("overdue"))})
    count = lambda k: as_int(summary.get(k)) or 0  # noqa: E731
    return {
        "id": str(summary.get("id") or "")[:80],
        "last": {**last, "status": SHORT.get(last["status"], "unknown")} if last else None,
        "last_finished": {**finished, "status": SHORT.get(finished["status"], "unknown")} if finished else None,
        "last_good": good["time"] if good else None,
        "next": _ms(summary.get("nextBackupTimeMs")),
        "ok_30d": count("backupsSuccessLast30days"), "warning_30d": count("backupsWarningLast30days"),
        "failed_30d": count("backupsFailed30days"), "snapshots": count("totalSnapshots"),
        "bytes_added_avg": count("bytesAddedAvg"), "protected": count("protectedBytes") or None,
        "history": history[-30:],
    }


def fetch_plans(url: str, username: str = "", password: str = "") -> List[dict]:
    headers = {"Connect-Protocol-Version": "1"}
    if username:
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    data = call("Backrest", url, "/v1.Backrest/GetSummaryDashboard", headers, body={})
    if not isinstance(data, dict):
        raise ApiError("Backrest's answer was not its summary: is this the right URL?", refused=True)
    plans = [parse_plan(s) for s in data.get("planSummaries") or [] if isinstance(s, dict) and s.get("id")]
    return sorted(plans, key=lambda p: p["id"].lower())


def stale(plan: dict, now: float, hours: float) -> bool:
    """A scheduled plan whose last good backup is older than `hours`."""
    return bool(plan["next"] and plan["last_good"] and now - plan["last_good"] >= hours * 3600)


def failed(plan: dict) -> bool:
    return bool(plan["last_finished"] and plan["last_finished"]["status"] == "failed")


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()

    @property
    def plans(self) -> List[dict]:
        return self.reading.data or [] if self.configured else []

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
