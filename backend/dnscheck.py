"""DNS health: do the LAN's DNS servers answer, and with the right address?

Every POLL_EVERY seconds each configured server is asked for one name (say
a reverse-proxy name that a DNS rewrite points at the proxy), and the answer
is compared with the address you expect. That catches a server that is down,
a rewrite that was lost, and a secondary that stopped syncing.

Servers that are AdGuard Home can also be read through its API, with a
login: queries and the share blocked over AdGuard's stats period, the top
clients and blocked domains, and whether protection is switched on.

The query is a plain DNS packet over UDP, so no DNS library is needed.
"""

import base64
import ipaddress
import json
import os
import socket
import sqlite3
import struct
import time
import urllib.error
import urllib.request
from typing import Dict, List, Optional

POLL_EVERY = 300
TIMEOUT = 3.0
FAILS_BEFORE_ALERT = 2       # consecutive bad checks (POLL_EVERY apart) before a server alerts
PROTECTION_OFF_HELD = 900    # seconds AdGuard protection must stay off before it alerts
TOP = 5                      # clients and blocked domains kept from AdGuard's stats
DNS_PORT = 53

DEFAULT_SETTINGS = {"enabled": False, "name": "", "expect": [], "servers": [],
                    "username": "", "password": ""}


def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'dns'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('dns', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def public_settings(settings: dict) -> dict:
    """The settings without the AdGuard password."""
    out = {k: v for k, v in settings.items() if k != "password"}
    out["has_password"] = bool(settings.get("password"))
    return out


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["name"] and settings["servers"])


def parse_servers(text: str) -> List[dict]:
    """One server per line: "<label> <address> [AdGuard URL]", e.g.
    "griffin 192.168.0.105 http://192.168.0.105". Raises ValueError."""
    servers, seen = [], set()
    for number, line in enumerate(text.splitlines(), 1):
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        if len(parts) not in (2, 3):
            raise ValueError(f"Line {number}: write a label, an address and optionally AdGuard's URL")
        label, address = parts[0][:40], parts[1]
        try:
            address = str(ipaddress.ip_address(address))
        except ValueError:
            raise ValueError(f"Line {number}: {address} is not an IP address")
        url = parts[2].rstrip("/") if len(parts) == 3 else ""
        if url and not url.startswith(("http://", "https://")):
            raise ValueError(f"Line {number}: AdGuard's URL must start with http:// or https://")
        if address in seen:
            raise ValueError(f"Line {number}: {address} is listed twice")
        seen.add(address)
        servers.append({"label": label, "address": address, "admin_url": url})
    if len(servers) > 10:
        raise ValueError("At most 10 servers")
    return servers


def format_servers(servers: List[dict]) -> str:
    return "\n".join(" ".join(filter(None, (s["label"], s["address"], s["admin_url"]))) for s in servers)


def parse_expect(text: str) -> List[str]:
    """Comma- or space-separated addresses; empty means any answer will do."""
    out = []
    for part in text.replace(",", " ").split():
        try:
            out.append(str(ipaddress.ip_address(part)))
        except ValueError:
            raise ValueError(f"{part} is not an IP address")
    return out


# --- The DNS query --------------------------------------------------------------------

class DnsError(Exception):
    pass


RCODES = {1: "format error", 2: "server failure", 3: "no such name (NXDOMAIN)", 4: "not implemented",
          5: "refused"}


def build_query(name: str, query_id: int) -> bytes:
    labels = name.strip(".").split(".")
    if not name.strip(".") or any(not 0 < len(l) < 64 for l in labels):
        raise DnsError(f"{name!r} is not a valid name")
    qname = b"".join(bytes([len(l)]) + l.encode("idna") for l in labels) + b"\x00"
    # ID, flags (recursion desired), 1 question, no answer/authority/additional records
    return struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">HH", 1, 1)


def _skip_name(packet: bytes, offset: int) -> int:
    while True:
        if offset >= len(packet):
            raise DnsError("truncated answer")
        length = packet[offset]
        if length & 0xC0 == 0xC0:   # compression pointer: two bytes, and the name ends
            return offset + 2
        offset += 1
        if length == 0:
            return offset
        offset += length


def parse_answer(packet: bytes, query_id: int) -> List[str]:
    """The IPv4 addresses (A records) in a response. Raises DnsError."""
    if len(packet) < 12:
        raise DnsError("truncated answer")
    rid, flags, qdcount, ancount = struct.unpack(">HHHH", packet[:8])
    if rid != query_id:
        raise DnsError("answer to a different query")
    rcode = flags & 0x000F
    if rcode:
        raise DnsError(RCODES.get(rcode, f"error code {rcode}"))
    offset = 12
    for _ in range(qdcount):
        offset = _skip_name(packet, offset) + 4
    addresses = []
    for _ in range(ancount):
        offset = _skip_name(packet, offset)
        if offset + 10 > len(packet):
            raise DnsError("truncated answer")
        rtype, rclass, _ttl, rdlength = struct.unpack(">HHIH", packet[offset:offset + 10])
        offset += 10
        rdata = packet[offset:offset + rdlength]
        offset += rdlength
        if rtype == 1 and rclass == 1 and rdlength == 4:
            addresses.append(socket.inet_ntoa(rdata))
    return addresses


def query(server: str, name: str, timeout: float = TIMEOUT) -> (List[str], float):
    """Ask `server` for the A records of `name`: (addresses, milliseconds).
    One retry, as UDP packets can be lost. Raises DnsError."""
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    last = "no answer"
    for _ in range(2):
        query_id = struct.unpack(">H", os.urandom(2))[0]
        packet = build_query(name, query_id)
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            start = time.monotonic()
            try:
                sock.sendto(packet, (server, DNS_PORT))
                while True:
                    data, source = sock.recvfrom(4096)
                    if source[0] == server and data[:2] == packet[:2]:
                        break   # ignore stray packets
            except socket.timeout:
                last = f"no answer within {timeout:g} s"
                continue
            except OSError as e:
                last = f"could not ask it: {e}"
                continue
            return parse_answer(data, query_id), (time.monotonic() - start) * 1000.0
    raise DnsError(last)


# --- AdGuard Home's API ---------------------------------------------------------------

class AdGuardError(Exception):
    pass


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _adguard_get(url: str, path: str, username: str, password: str):
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    request = urllib.request.Request(url + path, headers={
        "Authorization": f"Basic {token}", "Accept": "application/json", "User-Agent": "homelab-dashboard"})
    try:
        with _opener.open(request, timeout=8) as response:
            return json.loads(response.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise AdGuardError("AdGuard refused the login")
        raise AdGuardError(f"AdGuard answered {e.code}")
    except urllib.error.URLError as e:
        raise AdGuardError(f"could not reach AdGuard: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise AdGuardError(f"could not reach AdGuard: {e}")
    except ValueError:
        raise AdGuardError("AdGuard's answer was not JSON; is this its web address?")


def _top(entries) -> List[dict]:
    """AdGuard lists tops as [{"name": count}, ...]."""
    out = []
    for entry in entries or []:
        if isinstance(entry, dict):
            for name, count in entry.items():
                if isinstance(count, (int, float)):
                    out.append({"name": str(name)[:120], "count": int(count)})
    return out[:TOP]


def adguard_stats(url: str, username: str, password: str) -> dict:
    status = _adguard_get(url, "/control/status", username, password)
    stats = _adguard_get(url, "/control/stats", username, password)
    if not isinstance(status, dict) or not isinstance(stats, dict) or "num_dns_queries" not in stats:
        raise AdGuardError("that does not look like AdGuard Home's API")
    queries = int(stats.get("num_dns_queries") or 0)
    blocked = int(stats.get("num_blocked_filtering") or 0)
    hours = len(stats.get("dns_queries") or []) * (24 if stats.get("time_units") == "days" else 1)
    return {
        "protection": bool(status.get("protection_enabled")),
        "version": str(status.get("version") or "")[:20],
        "queries": queries,
        "blocked": blocked,
        "blocked_percent": round(blocked / queries * 100, 1) if queries else 0.0,
        "avg_ms": round(float(stats.get("avg_processing_time") or 0) * 1000, 1),
        "period_hours": hours or None,
        "top_clients": _top(stats.get("top_clients")),
        "top_blocked": _top(stats.get("top_blocked_domains")),
    }


# --- One round of checks --------------------------------------------------------------

def check_server(server: dict, name: str, expect: List[str], username: str, password: str) -> dict:
    """The result for one server; never raises."""
    result = {"label": server["label"], "address": server["address"], "ok": False, "answers": [],
              "latency": None, "error": "", "stats": None, "stats_error": ""}
    try:
        answers, latency = query(server["address"], name)
        result["answers"], result["latency"] = answers, round(latency, 1)
        if not answers:
            result["error"] = f"no address for {name}"
        elif expect and not set(answers) & set(expect):
            result["error"] = f"answers {', '.join(answers)}, expected {', '.join(expect)}"
        else:
            result["ok"] = True
    except DnsError as e:
        result["error"] = str(e)
    if server.get("admin_url") and username and password:
        try:
            result["stats"] = adguard_stats(server["admin_url"], username, password)
        except AdGuardError as e:
            result["stats_error"] = str(e)
        except Exception as e:
            result["stats_error"] = f"unexpected error: {e}"
    return result


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.name = ""
        self.checked: Optional[float] = None
        self.servers: List[dict] = []
        self.fails: Dict[str, int] = {}   # address -> consecutive bad checks

    def update(self, results: List[dict], now: float):
        addresses = {r["address"] for r in results}
        self.fails = {a: n for a, n in self.fails.items() if a in addresses}
        for r in results:
            self.fails[r["address"]] = 0 if r["ok"] else self.fails.get(r["address"], 0) + 1
            r["fails"] = self.fails[r["address"]]
        self.servers, self.checked = results, now

    def public(self) -> dict:
        return {"configured": self.configured, "name": self.name, "checked": self.checked,
                "servers": self.servers}
