"""The OpenWrt router: its internet (WAN) link, public address, uptime, load
and memory, read every minute over ubus and shown on the Network page.

OpenWrt answers JSON-RPC on /ubus (uhttpd-mod-ubus, there with LuCI). A login
from /etc/config/rpcd gets a session: ["000...0", "session", "login",
{username, password}] gives ubus_rpc_session, used as the first parameter of
each call. A result is [code] or [code, data], code 0 meaning done and 6
permission denied; an expired session is the JSON-RPC error -32002, after
which the dashboard signs in again.

Calls made, all read-only: system board, system info, network.interface dump
and network.device status. A login whose ACL allows exactly these is enough;
see docs/DEPLOYMENT_GUIDE.md.

Told: the WAN down for 2 minutes (an alert until it is back), and as notes
the public address changing and the router restarting. The password stays
in the database. The router not answering at all is its service probe's job.
"""

import ipaddress
from typing import Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 60
REFUSED_AFTER = 600
WAN_DOWN_AFTER = 120

SETTINGS_KEY = "router"
LAST_KEY = "router_last"           # the last WAN address and uptime, so a restart of the dashboard is not news
DEFAULT_SETTINGS = {"enabled": False, "url": "", "username": "", "password": "", "wan": "wan",
                    "notes": "notify"}
NO_SESSION = "0" * 32
DENIED = -32002                    # JSON-RPC: the session is unknown or expired
UBUS = {0: "done", 1: "invalid command", 2: "invalid argument", 3: "no such method", 4: "not found",
        5: "no data", 6: "permission denied", 7: "timed out", 8: "not supported"}


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "username": settings["username"],
            "has_password": bool(settings["password"]), "wan": settings["wan"], "notes": settings["notes"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["username"])


def read_last(db_path: str) -> dict:
    return load_settings(db_path, LAST_KEY, {})


def write_last(db_path: str, last: dict):
    save_settings(db_path, LAST_KEY, last)


# --- Talking to the router ------------------------------------------------------------

class Session:
    """A ubus session: signed in on first use and again when it expires."""

    def __init__(self):
        self.sid = ""

    def _rpc(self, url: str, params: list):
        answer = call("The router", url, "/ubus", body={"jsonrpc": "2.0", "id": 1, "method": "call",
                                                         "params": params})
        if not isinstance(answer, dict):
            raise ApiError("the router's answer was not ubus JSON-RPC: is this the router's address?", refused=True)
        return answer

    def login(self, s: dict):
        answer = self._rpc(s["url"], [NO_SESSION, "session", "login",
                                      {"username": s["username"], "password": s["password"]}])
        result = answer.get("result")
        if not isinstance(result, list) or not result or result[0] != 0 or len(result) < 2:
            raise ApiError("the router refused the user name or password", refused=True, status=401)
        self.sid = str((result[1] or {}).get("ubus_rpc_session") or "")
        if not self.sid:
            raise ApiError("the router signed in without a session: is rpcd set up?", refused=True)

    def ask(self, s: dict, obj: str, method: str, args: Optional[dict] = None, again: bool = True):
        if not self.sid:
            self.login(s)
        answer = self._rpc(s["url"], [self.sid, obj, method, args or {}])
        error = answer.get("error")
        if isinstance(error, dict):
            if error.get("code") == DENIED and again:
                self.sid = ""
                return self.ask(s, obj, method, args, again=False)
            raise ApiError(f"the router refused {obj} {method}: {error.get('message') or error.get('code')}",
                           refused=True)
        result = answer.get("result")
        if not isinstance(result, list) or not result:
            raise ApiError(f"the router's answer to {obj} {method} was empty", refused=True)
        if result[0] != 0:
            reason = UBUS.get(result[0], f"code {result[0]}")
            hint = ": add it to the dashboard login's ACL" if result[0] == 6 else ""
            raise ApiError(f"the router said {reason} to {obj} {method}{hint}", refused=result[0] == 6)
        return result[1] if len(result) > 1 and isinstance(result[1], dict) else {}


def private_ip(address: str) -> bool:
    """Not reachable from the internet: a private, carrier-grade NAT or link-local address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10") or ip.is_link_local


def _addresses(value) -> list:
    return [str(a.get("address")) for a in value or [] if isinstance(a, dict) and a.get("address")]


def parse_wan(dump: dict, name: str) -> Optional[dict]:
    found = next((i for i in dump.get("interface") or [] if isinstance(i, dict) and i.get("interface") == name), None)
    if not found:
        return None
    ipv4 = _addresses(found.get("ipv4-address"))
    ipv6 = [a for a in _addresses(found.get("ipv6-address")) if not a.lower().startswith("fe80")]
    return {
        "name": name, "up": bool(found.get("up")), "uptime": as_int(found.get("uptime")),
        "proto": str(found.get("proto") or "")[:20],
        "device": str(found.get("l3_device") or found.get("device") or "")[:40],
        "ipv4": ipv4[:4], "ipv6": ipv6[:4],
        "public": ipv4[0] if ipv4 else None,
        "behind_nat": bool(ipv4) and private_ip(ipv4[0]),
    }


def fetch_router(s: dict, session: Session) -> dict:
    board = session.ask(s, "system", "board")
    info = session.ask(s, "system", "info")
    dump = session.ask(s, "network.interface", "dump")
    wan = parse_wan(dump, s["wan"] or "wan")
    if wan is None:
        names = [str(i.get("interface")) for i in dump.get("interface") or [] if isinstance(i, dict)]
        raise ApiError(f"the router has no interface called {s['wan'] or 'wan'} (it has: {', '.join(names[:12])}); "
                       "set the WAN interface under Settings, Router", refused=True)
    traffic = None
    if wan["device"]:
        try:
            stats = session.ask(s, "network.device", "status", {"name": wan["device"]}).get("statistics") or {}
            traffic = {"rx": as_int(stats.get("rx_bytes")), "tx": as_int(stats.get("tx_bytes"))}
        except ApiError:
            traffic = None   # optional: an ACL without network.device still shows the rest
    release = board.get("release") if isinstance(board.get("release"), dict) else {}
    load = info.get("load") if isinstance(info.get("load"), list) else []
    memory = info.get("memory") if isinstance(info.get("memory"), dict) else {}
    total = as_int(memory.get("total"))
    available = as_int(memory.get("available"))
    if available is None and total is not None:
        available = sum(as_int(memory.get(k)) or 0 for k in ("free", "buffered", "cached"))
    return {
        "model": str(board.get("model") or "")[:80], "hostname": str(board.get("hostname") or "")[:63],
        "release": str(release.get("description") or release.get("version") or "")[:80],
        "uptime": as_int(info.get("uptime")),
        "load": [round((as_int(v) or 0) / 65536, 2) for v in load[:3]],
        "memory": {"total": total, "available": available},
        "wan": wan, "traffic": traffic,
    }


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.session = Session()
        self.wan_down_since: Optional[float] = None
        self.rates = None            # bytes a second, from the last two reads
        self._last_traffic = None    # (time, rx, tx)

    def read(self, data: dict, now: float):
        self.reading.succeeded(data, now)
        wan = data["wan"]
        if wan["up"]:
            self.wan_down_since = None
        elif self.wan_down_since is None:
            self.wan_down_since = now
        traffic = data.get("traffic")
        if traffic and traffic["rx"] is not None and traffic["tx"] is not None:
            last = self._last_traffic
            if last and now > last[0] and traffic["rx"] >= last[1] and traffic["tx"] >= last[2]:
                span = now - last[0]
                self.rates = {"rx": (traffic["rx"] - last[1]) / span, "tx": (traffic["tx"] - last[2]) / span}
            else:
                self.rates = None
            self._last_traffic = (now, traffic["rx"], traffic["tx"])

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
