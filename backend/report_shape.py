"""The shape of an agent's report (agent.py, build_payload), enforced on arrival.

An agent holds the agent key, but it is still the least trusted input the
dashboard has: an old agent, a half-written one, a sensor that reads NaN or
a compromised node. One report with a field of the wrong type used to reach
every loop that walks the nodes (alerts, hardware, the weekly report) and
stop it for all of them; a NaN, which Python's JSON reader lets through,
broke the live stream for every browser.

So each known field is checked here, once. A field of the wrong type is
dropped, as if an older agent had not sent it (the rest of the code already
copes with that). A list item missing what it cannot do without is dropped.
Strings and lists are capped. Fields this file does not know are kept (at
any depth, if they hold no NaN), so a newer agent's additions still reach
the browser.
"""
import math
import re

# Letters, digits, dots, dashes and underscores: what socket.gethostname()
# gives on Linux, Windows and macOS. Hostnames also end up in URLs and keys.
HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")

MAX_STR = 500     # characters, any one string
MAX_LIST = 500    # items, any one list


class Num:
    """A finite int or float (not a bool)."""


class Any:
    """Anything JSON can carry, unchecked."""


NUM, ANY = Num(), Any()


def required(spec):
    """Marks a field a list item is dropped without."""
    return ("required", spec)


_TS_NODE = {"name": str, "dns": str, "os": str, "ips": [str], "online": bool, "active": bool,
            "direct": bool, "relay": str, "key_expiry": NUM, "expired": bool, "last_seen": NUM}
_DOCKER_KIND = {"count": NUM, "active": NUM, "size": NUM, "reclaimable": NUM}

SHAPE = {
    "ip": str, "os_info": str, "cpu_model": str,
    "cpu_usage": NUM, "uptime": NUM, "temp": NUM, "cpu_power": NUM, "pending_updates": NUM,
    "is_vm": bool,
    "memory": {"total": NUM, "used": NUM, "free": NUM},
    "cpu_cores": {"physical": NUM, "logical": NUM},
    "disk_speeds": {"read_speed": NUM, "write_speed": NUM},
    "network": {"down_speed": NUM, "up_speed": NUM},
    "gpu": {"name": str, "utilization": NUM, "mem_utilization": NUM, "mem_total": NUM,
            "mem_used": NUM, "temp": NUM, "power": NUM, "power_limit": NUM, "fan": NUM,
            "clock_sm": NUM, "clock_sm_max": NUM, "clock_mem": NUM, "pstate": str, "enc": NUM, "dec": NUM,
            "driver": str, "cuda": str, "slowdown": [str],
            "processes": [{"pid": NUM, "name": str, "container": str, "mem": NUM}]},
    "vpns": {"tailscale": bool, "openvpn": bool},
    "disks": [{"device": str, "mount": required(str), "total": required(NUM), "used": required(NUM),
               "free": NUM, "percent": required(NUM)}],
    "drives": [{"name": required(str), "model": str, "serial": str, "wwn": str, "protocol": str,
                "capacity": NUM, "temp": NUM, "power_on_hours": NUM, "passed": bool, "checked": NUM,
                "counts": {"reallocated": NUM, "pending": NUM, "uncorrectable": NUM, "reported_uncorrectable": NUM,
                           "crc": NUM, "media_errors": NUM, "critical_warning": NUM, "spare": NUM,
                           "spare_min": NUM, "wear": NUM}}],
    "drive_check": {"at": NUM, "error": str, "asleep": [str], "off": bool},
    "docker_containers": [{"name": required(str), "state": str, "image": str, "status": str,
                           "health": str, "uptime": NUM, "cpu": NUM, "mem": NUM, "mem_limit": NUM,
                           "update": str, "update_note": str}],
    "vpn_checks": [{"container": required(str), "vpn_ip": str, "vpn_loc": str, "home_ip": str,
                    "routed": [str], "error": str, "checked": NUM}],
    "failed_units": [{"unit": required(str), "description": str}],
    "tailscale": {"state": str, "self": _TS_NODE, "peers": [_TS_NODE], "error": str, "hub": bool,
                  "pings": [{"dns": required(str), "via": str, "relay": str, "lan": bool, "ms": NUM,
                             "error": str, "at": NUM}]},
    "oom_kills": [{"name": required(str), "at": required(NUM)}],
    "docker_disk": {"images": _DOCKER_KIND, "containers": _DOCKER_KIND, "volumes": _DOCKER_KIND,
                    "build_cache": _DOCKER_KIND, "root": str, "at": NUM},
    "software_update": {"revision": str, "platform": str, "secure": bool},
    "update_check": {"done": ANY, "running": bool},
    # reboot_required: main.clean_reboot_required (it also moves `since` onto our clock).
    "reboot_required": ANY,
}

_DROP = object()


def _clean(value, spec):
    """`value` shaped to `spec`, or _DROP."""
    if spec is ANY:
        return value
    if spec is NUM:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        return value if ok else _DROP
    if spec is bool:
        return value if isinstance(value, bool) else _DROP
    if spec is str:
        return value[:MAX_STR] if isinstance(value, str) else _DROP
    if isinstance(spec, list):
        if not isinstance(value, list):
            return _DROP
        items = (_clean(item, spec[0]) for item in value[:MAX_LIST])
        return [item for item in items if item is not _DROP]
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return _DROP
        out = {}
        for key, field in spec.items():
            need = isinstance(field, tuple) and field[0] == "required"
            field = field[1] if need else field
            if key not in value or value[key] is None:
                if need:
                    return _DROP
                if key in value:
                    out[key] = None
                continue
            cleaned = _clean(value[key], field)
            if cleaned is _DROP:
                if need:
                    return _DROP
                continue
            out[key] = cleaned
        for key, extra in value.items():
            if key not in spec and _plain(extra):
                out[key] = extra
        return out
    raise TypeError(f"Unknown spec {spec!r}")


def valid_hostname(value) -> bool:
    return isinstance(value, str) and HOSTNAME.fullmatch(value) is not None


def clean(data: dict) -> dict:
    """The report with each known field checked against SHAPE; `data` is not changed.
    A null stays null (agents send null for "cannot tell")."""
    out = {}
    for key, value in data.items():
        if key in SHAPE and value is not None:
            value = _clean(value, SHAPE[key])
            if value is _DROP:
                continue
        elif key not in SHAPE and not _plain(value):
            continue
        out[key] = value
    return out


def _plain(value, depth=0) -> bool:
    """Whether an unknown field is safe to pass on: no NaN or infinity anywhere
    (the browser's JSON reader rejects them) and not nested absurdly deep."""
    if depth > 8:
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_plain(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return all(_plain(v, depth + 1) for v in value)
    return True
