"""Drive health from Scrutiny, which already collects SMART data on each node.

Rather than run smartctl again, the dashboard reads Scrutiny's summary
(GET /api/summary: no key needed by default) every POLL_EVERY seconds. Each
drive carries Scrutiny's verdict as a bit field: 0 passed, 1 failed SMART
(the drive's own assessment), 2 failed Scrutiny's checks (attribute values
past failure rates seen in Backblaze's fleet), 8 passed by a user override.

A drive is matched to a dashboard node by the host ID its collector was given
(`scrutiny-collector-metrics run --host-id <hostname>`), so it shows on that
node and that node's mutes apply. A failing drive alerts; Scrutiny itself
keeps the attribute history and the detail.
"""

import json
import sqlite3
import urllib.error
import urllib.request
from typing import Dict, List, Optional

POLL_EVERY = 600
TIMEOUT = 10
DOWN_AFTER = 1800          # seconds of failed reads before "Scrutiny is not answering"
STALE_AFTER = 3 * 86400    # a drive with no SMART data for this long is flagged on the page

DEFAULT_SETTINGS = {"enabled": False, "url": ""}

FAILED_SMART, FAILED_SCRUTINY, PASSED_OVERRIDE = 1, 2, 8


def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'scrutiny'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('scrutiny', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class ScrutinyError(Exception):
    pass


def fetch_summary(url: str) -> dict:
    endpoint = url.rstrip("/") + "/api/summary"
    request = urllib.request.Request(endpoint, headers={"User-Agent": "homelab-dashboard",
                                                        "Accept": "application/json"})
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            body = response.read(16 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise ScrutinyError(f"Scrutiny answered with a redirect ({e.code}); check the URL "
                                "(behind a reverse proxy, include its base path)")
        if e.code in (401, 403):
            raise ScrutinyError(f"Scrutiny refused the request ({e.code}); is it behind a login?")
        raise ScrutinyError(f"Scrutiny answered {e.code}")
    except urllib.error.URLError as e:
        raise ScrutinyError(f"could not reach Scrutiny: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise ScrutinyError(f"could not reach Scrutiny: {e}")
    try:
        data = json.loads(body)
    except ValueError:
        raise ScrutinyError("Scrutiny's answer was not JSON; is this the right URL?")
    summary = (data.get("data") or {}).get("summary") if isinstance(data, dict) else None
    if not isinstance(summary, dict) or not data.get("success", True):
        raise ScrutinyError("that does not look like Scrutiny's API (no summary in the answer)")
    return summary


def _status(code: int) -> str:
    if code & PASSED_OVERRIDE:
        return "passed"   # the user told Scrutiny to ignore its failure
    if code & FAILED_SMART and code & FAILED_SCRUTINY:
        return "failed"
    if code & FAILED_SMART:
        return "failed_smart"
    if code & FAILED_SCRUTINY:
        return "failed_scrutiny"
    return "passed"


STATUS_TEXT = {
    "passed": "Passed",
    "failed": "Failed SMART and Scrutiny's checks",
    "failed_smart": "Failed SMART (the drive's own assessment)",
    "failed_scrutiny": "Failed Scrutiny's checks (attributes past observed failure rates)",
}


def parse(summary: dict) -> List[dict]:
    """The drives, not archived ones, failing first, then by host and name."""
    drives = []
    for key, entry in summary.items():
        if not isinstance(entry, dict):
            continue
        device = entry.get("device") or {}
        if device.get("archived") or not (device.get("device_name") or device.get("wwn")):
            continue
        smart = entry.get("smart") or {}
        code = device.get("device_status")
        code = code if isinstance(code, int) else 0
        status = _status(code)
        drives.append({
            "id": str(key)[:64],
            "name": str(device.get("device_name") or "")[:64],
            "label": str(device.get("label") or device.get("friendly_name") or "")[:80],
            "model": str(device.get("model_name") or "")[:80],
            "serial": str(device.get("serial_number") or "")[:64],
            "wwn": str(device.get("wwn") or "")[:64],
            "host": str(device.get("host_id") or "")[:64],
            "protocol": str(device.get("device_protocol") or "")[:16],
            "capacity": device.get("capacity") if isinstance(device.get("capacity"), int) else None,
            "status": status,
            "status_text": STATUS_TEXT[status],
            "failing": status != "passed",
            "temp": smart.get("temp") if isinstance(smart.get("temp"), (int, float)) else None,
            "power_on_hours": smart.get("power_on_hours") if isinstance(smart.get("power_on_hours"), int) else None,
            "collected": str(smart.get("collector_date") or "")[:40],
        })
    drives.sort(key=lambda d: (not d["failing"], d["host"].lower(), d["name"]))
    return drives


def match_host(drive_host: str, hostnames) -> Optional[str]:
    """The dashboard node a drive's host ID names: exactly, ignoring case, or
    by its short name ("apu2" for "apu2.lan")."""
    if not drive_host:
        return None
    want = drive_host.lower()
    for name in hostnames:
        if name.lower() == want:
            return name
    for name in hostnames:
        if name.lower().split(".")[0] == want.split(".")[0]:
            return name
    return None


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.ok: Optional[bool] = None
        self.error = ""
        self.checked: Optional[float] = None
        self.failing_since: Optional[float] = None
        self.drives: List[dict] = []

    def succeeded(self, drives: List[dict], now: float):
        self.ok, self.error, self.checked, self.failing_since = True, "", now, None
        self.drives = drives

    def failed(self, error: str, now: float):
        self.ok, self.error, self.checked = False, error, now
        if self.failing_since is None:
            self.failing_since = now

    def public(self) -> Dict:
        return {"configured": self.configured, "ok": self.ok, "error": self.error, "checked": self.checked}
