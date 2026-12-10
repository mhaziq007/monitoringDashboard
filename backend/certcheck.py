"""Certificate expiry: days left on every HTTPS certificate the lab serves.

The hosts are every https:// service URL (services.json or
services.local.json) plus any extra names in the settings, such as a
public reverse proxy. Each is checked every POLL_EVERY seconds with the
system's trusted CAs, as a browser would. Hosts that share a certificate
(a wildcard, say) are shown and alerted as one.

A certificate nearing its end raises an alert WARN_DAYS ahead (crit in the
last CRIT_DAYS); one that has expired or does not match its name alerts
straight away. Self-signed and private-CA certificates cannot be judged
this way: they are listed as "not publicly trusted" and never alert.
"""

import json
import socket
import sqlite3
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

POLL_EVERY = 6 * 3600
TIMEOUT = 8.0
CRIT_DAYS = 3
WARN_DAYS_RANGE = (1, 60)
MAX_EXTRA_HOSTS = 40

DEFAULT_SETTINGS = {"enabled": True, "hosts": [], "warn_days": 14}

# OpenSSL verify codes (X509_V_ERR_*)
EXPIRED, HOSTNAME_MISMATCH = 10, 62


def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'certs'").fetchone()
    finally:
        conn.close()
    return {**DEFAULT_SETTINGS, **(json.loads(row[0]) if row else {})}


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('certs', ?)",
                         (json.dumps(settings),))
    finally:
        conn.close()


def _split_host(text: str) -> Tuple[str, int]:
    """"host", "host:8443" or a URL -> (host, port). Raises ValueError."""
    text = text.strip()
    parts = urlsplit(text if "://" in text else "https://" + text)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError(f"{text} is not a host name")
    try:
        port = parts.port or 443
    except ValueError:
        raise ValueError(f"{text} has an invalid port")
    return parts.hostname.lower(), port


def parse_hosts(text: str) -> List[str]:
    """Extra hosts, one per line or comma-separated, as "host" or "host:port"."""
    hosts = []
    for item in text.replace(",", "\n").splitlines():
        if not item.strip() or item.strip().startswith("#"):
            continue
        host, port = _split_host(item)
        entry = host if port == 443 else f"{host}:{port}"
        if entry not in hosts:
            hosts.append(entry)
    if len(hosts) > MAX_EXTRA_HOSTS:
        raise ValueError(f"At most {MAX_EXTRA_HOSTS} extra hosts")
    return hosts


def targets(services: List[dict], extra: List[str]) -> List[Tuple[str, int]]:
    """Every distinct (host, port) to check: https service URLs, then the extras."""
    out = []
    for url in [s.get("url") or "" for s in services] + list(extra):
        if url.startswith("http://"):
            continue
        try:
            target = _split_host(url)
        except ValueError:
            continue
        if target not in out:
            out.append(target)
    return out


def _name(entries, field: str) -> str:
    """A field ("commonName", "organizationName") from getpeercert()'s subject or issuer."""
    for rdn in entries or ():
        for key, value in rdn:
            if key == field:
                return value
    return ""


def check(host: str, port: int = 443, timeout: float = TIMEOUT) -> dict:
    """One host's certificate; never raises. state is ok, expired, mismatch,
    untrusted (self-signed or private CA) or unreachable."""
    result = {"host": host, "port": port, "state": "unreachable", "error": "", "subject": "",
              "issuer": "", "serial": "", "not_after": None}
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert()
    except ssl.SSLCertVerificationError as e:
        code = getattr(e, "verify_code", None)
        result["state"] = {EXPIRED: "expired", HOSTNAME_MISMATCH: "mismatch"}.get(code, "untrusted")
        result["error"] = getattr(e, "verify_message", "") or str(e)
        return result
    except (ssl.SSLError, OSError) as e:
        result["error"] = str(e) or e.__class__.__name__
        return result
    sans = [value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"]
    result.update(
        state="ok",
        subject=_name(cert.get("subject"), "commonName") or (sans[0] if sans else host),
        issuer=_name(cert.get("issuer"), "organizationName") or _name(cert.get("issuer"), "commonName"),
        serial=str(cert.get("serialNumber") or ""),
        not_after=ssl.cert_time_to_seconds(cert["notAfter"]) if cert.get("notAfter") else None,
    )
    return result


def check_all(hosts: List[Tuple[str, int]]) -> List[dict]:
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
        return list(pool.map(lambda t: check(*t), hosts))


def summarise(results: List[dict], now: float) -> dict:
    """{"certs": one entry per certificate, soonest to expire first, with the
    hosts serving it; "problems": hosts whose certificate could not be checked
    or failed}."""
    groups: Dict[Tuple[str, str], dict] = {}
    problems = []
    for r in results:
        label = r["host"] if r["port"] == 443 else f"{r['host']}:{r['port']}"
        if r["state"] != "ok" or r["not_after"] is None:
            problems.append({"host": label, "state": r["state"], "error": r["error"]})
            continue
        group = groups.setdefault((r["issuer"], r["serial"] or label), {
            "subject": r["subject"], "issuer": r["issuer"], "not_after": r["not_after"],
            "days_left": round((r["not_after"] - now) / 86400, 1), "hosts": []})
        group["hosts"].append(label)
    certs = sorted(groups.values(), key=lambda g: g["not_after"])
    order = {"expired": 0, "mismatch": 1, "untrusted": 2, "unreachable": 3}
    problems.sort(key=lambda p: (order.get(p["state"], 9), p["host"]))
    return {"certs": certs, "problems": problems}


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.checked: Optional[float] = None
        self.certs: List[dict] = []
        self.problems: List[dict] = []

    def update(self, summary: dict, now: float):
        self.certs, self.problems, self.checked = summary["certs"], summary["problems"], now

    def public(self, now: float) -> dict:
        certs = [{**c, "days_left": round((c["not_after"] - now) / 86400, 1)} for c in self.certs]
        return {"configured": self.configured, "checked": self.checked,
                "certs": certs, "problems": self.problems}
