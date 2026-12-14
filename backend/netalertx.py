"""NetAlertX: the devices on the network, read every 2 minutes from NetAlertX's
API server and shown on the Network page.

NetAlertX's API server listens on its own port (GRAPHQL_PORT, 20212 by
default) and takes its API_TOKEN as "Authorization: Bearer". GET /devices
lists every device NetAlertX knows: devMac, devName, devVendor, devLastIP,
devFirstConnection, devLastConnection, devPresentLastScan (seen in the last
scan), devIsNew, devFavorite, devAlertDown (the device's "Alert down"
setting), devIsArchived and, on newer versions, devIsSleeping.

Two things are told: a device the dashboard has never seen before (a note,
once; devices with a private, randomised MAC can be left out), and a device
set to "Alert down" in NetAlertX that has dropped off the network (an alert
until it is back). The first read only learns what is already there. The
token stays in the database.
"""

import time
from datetime import datetime
from typing import Dict, List, Optional, Set

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 120
REFUSED_AFTER = 600
DOWN_AFTER = 300           # offline this long (on top of NetAlertX's own scan) alerts
BACK_AFTER = 600           # and back this long before it resolves, so a flapping device is quiet
NEW_GROUPED_OVER = 3       # more new devices at once than this make one note
LISTED = 12                # newest devices shown
RECENT_DAYS = 7            # first seen this recently: "joined this week"

SETTINGS_KEY = "netalertx"
KNOWN_KEY = "netalertx_known"    # the MACs seen so far, so a restart does not announce them again
DEFAULT_SETTINGS = {"enabled": False, "url": "", "token": "", "new_devices": "notify", "skip_random": True,
                    "down": "notify", "names": "admins"}
UNNAMED = {"", "(unknown)", "(name not found)", "(name not found", "null", "none"}


def _unnamed(text: str) -> bool:
    """NetAlertX's placeholders, "(unknown)" and "(Unknown: locally administered)" among them."""
    low = text.lower()
    return low in UNNAMED or low.startswith("(unknown") or low.startswith("(name not found")


def _epoch(text: str) -> Optional[float]:
    """NetAlertX's "2026-12-14 09:30:00", in its own time zone: read as this
    machine's local time, which NetAlertX on the same LAN shares."""
    try:
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return None


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_token": bool(settings["token"]),
            "new_devices": settings["new_devices"], "skip_random": settings["skip_random"],
            "down": settings["down"], "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["token"])


def read_known(db_path: str) -> Optional[Set[str]]:
    found = load_settings(db_path, KNOWN_KEY, {}).get("macs")
    return set(found) if isinstance(found, list) else None


def write_known(db_path: str, macs: Set[str]):
    save_settings(db_path, KNOWN_KEY, {"macs": sorted(macs)})


# --- Talking to NetAlertX ----------------------------------------------------------

def random_mac(mac: str) -> bool:
    """A locally administered address: phones and laptops make one up per network."""
    try:
        return bool(int(mac.replace("-", ":").split(":")[0], 16) & 0x02)
    except (ValueError, IndexError):
        return False


def _flag(value) -> bool:
    return (as_int(value) or 0) != 0 if not isinstance(value, bool) else value


def _text(value, longest: int = 120) -> str:
    return str(value).strip()[:longest] if value is not None else ""


def parse_device(d: dict) -> Optional[dict]:
    mac = _text(d.get("devMac"), 40).lower()
    if not mac:
        return None
    name = _text(d.get("devName"))
    if _unnamed(name):
        name = ""
    vendor = _text(d.get("devVendor"))
    if _unnamed(vendor):
        vendor = ""
    return {
        "mac": mac, "name": name, "vendor": vendor, "ip": _text(d.get("devLastIP"), 45),
        "type": _text(d.get("devType"), 40),
        "first_seen": _text(d.get("devFirstConnection"), 32), "last_seen": _text(d.get("devLastConnection"), 32),
        "first_at": _epoch(_text(d.get("devFirstConnection"), 32)),
        "last_at": _epoch(_text(d.get("devLastConnection"), 32)),
        "online": _flag(d.get("devPresentLastScan")),
        "new": _flag(d.get("devIsNew")), "favorite": _flag(d.get("devFavorite")),
        "alert_down": _flag(d.get("devAlertDown")), "archived": _flag(d.get("devIsArchived")),
        "sleeping": _flag(d.get("devIsSleeping")) or d.get("devStatus") == "sleeping",
        "random": random_mac(mac),
    }


def label(device: dict) -> str:
    """What to call a device: its name, else its maker and address."""
    if device["name"]:
        return device["name"]
    if device["vendor"]:
        return f"{device['vendor']} device" + (f" at {device['ip']}" if device["ip"] else "")
    return device["ip"] or device["mac"]


def fetch_devices(url: str, token: str) -> List[dict]:
    try:
        data = call("NetAlertX", url, "/devices", {"Authorization": f"Bearer {token}"})
    except ApiError as e:
        if e.status == 404:
            raise ApiError("NetAlertX has no /devices here: use the API server's address (port 20212 by "
                           "default, GRAPHQL_PORT), on NetAlertX 25.x or later", refused=True, status=404)
        raise
    found = data.get("devices") if isinstance(data, dict) else data
    if not isinstance(found, list):
        raise ApiError("NetAlertX's answer was not its device list: is this the API server's address?",
                       refused=True)
    devices = [parse_device(d) for d in found if isinstance(d, dict)]
    return [d for d in devices if d]


def counts(devices: List[dict]) -> Dict[str, int]:
    active = [d for d in devices if not d["archived"]]
    return {
        "total": len(active), "online": sum(d["online"] for d in active),
        "offline": sum(not d["online"] for d in active), "new": sum(d["new"] for d in active),
        "recent": sum(recent(d) for d in active),
        "favorites": sum(d["favorite"] for d in active), "archived": len(devices) - len(active),
        "down": sum(down(d) for d in active),
    }


def recent(device: dict, now: Optional[float] = None) -> bool:
    """First seen in the last week. NetAlertX's own "new" lasts until someone
    confirms the device there, which on many networks is never."""
    first = device.get("first_at")
    return first is not None and (now or time.time()) - first < RECENT_DAYS * 86400


def down(device: dict) -> bool:
    """NetAlertX's own "down": set to alert, not seen, not asleep, not archived."""
    return device["alert_down"] and not device["online"] and not device["sleeping"] and not device["archived"]


def newcomers(devices: List[dict], known: Set[str], skip_random: bool) -> List[dict]:
    """Devices not seen before, worth telling about."""
    return [d for d in devices if d["mac"] not in known and not d["archived"]
            and not (skip_random and d["random"])]


def describe_new(found: List[dict]) -> tuple:
    """The note for newly seen devices: (title, message)."""
    def line(d):
        parts = [d["vendor"] or "unknown maker", d["ip"], d["mac"]]
        return f"{label(d)} ({', '.join(p for p in parts if p and p not in label(d))})"
    if len(found) == 1:
        return f"New device on the network: {label(found[0])}", line(found[0]) + ". First seen by NetAlertX " \
            f"{found[0]['first_seen'] or 'just now'}."
    shown = found[:8]
    return (f"{len(found)} new devices on the network",
            "; ".join(line(d) for d in shown) + (f"; and {len(found) - len(shown)} more" if len(found) > len(shown)
                                                  else "") + ".")


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.known: Optional[Set[str]] = None      # loaded from the database on the first read
        self.down_since: Dict[str, float] = {}

    @property
    def devices(self) -> List[dict]:
        return self.reading.data or [] if self.configured else []

    def read(self, devices: List[dict], now: float):
        self.reading.succeeded(devices, now)
        still = {}
        for d in devices:
            if down(d):
                still[d["mac"]] = self.down_since.get(d["mac"], now)
        self.down_since = still

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
