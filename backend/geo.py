"""Where an IP address is, from a geolocation database on this server.

Addresses are looked up in a local MaxMind-format (.mmdb) file, so no address,
neither an attacker's nor your own, is sent to an outside service. Any of
these works, and the first one found is used:

- the path in the WYRMWATCH_GEOIP environment variable;
- a file in backend/geoip/ (scripts/update-geoip.sh downloads DB-IP's free
  "IP to City Lite" database there);
- the GeoLite2 City database CrowdSec keeps for its own geoip-enrich parser,
  /var/lib/crowdsec/data/GeoLite2-City.mmdb;
- a GeoLite2 City or Country file in /usr/share/GeoIP or /var/lib/GeoIP.

City databases give a latitude and longitude as well as the country; a
country-only database still colours the map's countries. The file is
re-opened when it changes, so a monthly update needs no restart.
"""

import functools
import glob
import ipaddress
import os
import threading
from typing import Dict, List, Optional
from envvars import env

try:
    import maxminddb
except ImportError:   # optional: without it the map just says it has no database
    maxminddb = None

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_DIR = os.path.join(HERE, "geoip")
SYSTEM_CANDIDATES = [
    "/var/lib/crowdsec/data/GeoLite2-City.mmdb",
    "/usr/share/GeoIP/GeoLite2-City.mmdb",
    "/var/lib/GeoIP/GeoLite2-City.mmdb",
    "/usr/share/GeoIP/GeoLite2-Country.mmdb",
    "/var/lib/GeoIP/GeoLite2-Country.mmdb",
]
CACHE_SIZE = 20_000


def candidates() -> List[str]:
    found = []
    chosen = env("GEOIP")
    if chosen:
        found.append(chosen)
    # Newest first: dbip-city-lite-2026-12.mmdb sorts after 2026-11.
    found.extend(sorted(glob.glob(os.path.join(LOCAL_DIR, "*.mmdb")), reverse=True))
    found.extend(SYSTEM_CANDIDATES)
    return found


def attribution(database_type: str, path: str) -> str:
    """The credit each free database's licence asks for."""
    kind = f"{database_type} {os.path.basename(path)}".lower()
    if "dbip" in kind or "db-ip" in kind:
        return "IP geolocation by DB-IP (db-ip.com), CC BY 4.0"
    if "geolite" in kind:
        return "Includes GeoLite2 data created by MaxMind (maxmind.com)"
    return ""


def _name(record: dict, field: str) -> str:
    names = (record.get(field) or {}).get("names") or {}
    return names.get("en") or ""


class Locator:
    """Looks addresses up in the first database found; thread-safe."""

    def __init__(self, paths=None):
        self._paths = paths
        self._lock = threading.Lock()
        self._reader = None
        self._path = None
        self._mtime = None

    def _open(self):
        """Open (or re-open, when the file changed) the database. Caller holds the lock."""
        if maxminddb is None:
            return None
        for path in (self._paths if self._paths is not None else candidates()):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if self._reader is not None and path == self._path and mtime == self._mtime:
                return self._reader
            try:
                reader = maxminddb.open_database(path)
            except Exception as e:   # unreadable or not an .mmdb: try the next one
                print(f"Could not open the geolocation database {path}: {e}")
                continue
            if self._reader is not None:
                self._reader.close()
            self._reader, self._path, self._mtime = reader, path, mtime
            self._lookup.cache_clear()
            return reader
        if self._reader is not None:
            self._reader.close()
        self._reader = self._path = self._mtime = None
        return None

    def refresh(self):
        with self._lock:
            self._open()

    def info(self) -> Optional[dict]:
        with self._lock:
            reader = self._open()
            if reader is None:
                return None
            meta = reader.metadata()
            return {"path": self._path, "type": meta.database_type, "built": meta.build_epoch,
                    "attribution": attribution(meta.database_type, self._path)}

    def lookup(self, ip: str) -> Optional[dict]:
        """{"country", "country_name", "city", "lat", "lon"} (any of them may be
        empty), or None for a private, invalid or unknown address."""
        try:
            address = ipaddress.ip_address((ip or "").strip())
        except ValueError:
            return None
        if not address.is_global:
            return None
        return self._lookup(str(address))

    @functools.lru_cache(maxsize=CACHE_SIZE)
    def _lookup(self, ip: str) -> Optional[dict]:
        with self._lock:
            reader = self._reader if self._reader is not None else self._open()
            if reader is None:
                return None
            try:
                record = reader.get(ip)
            except Exception:
                return None
        if not isinstance(record, dict):
            return None
        country = record.get("country") or record.get("registered_country") or {}
        location = record.get("location") or {}
        found = {
            "country": country.get("iso_code") or "",
            "country_name": (country.get("names") or {}).get("en") or "",
            "city": _name(record, "city"),
            "lat": location.get("latitude"),
            "lon": location.get("longitude"),
        }
        return found if found["country"] or found["lat"] is not None else None

    def label(self, ip: str) -> str:
        """"London, GB", "GB", or "" when unknown."""
        found = self.lookup(ip)
        if not found:
            return ""
        return ", ".join(part for part in (found["city"], found["country"]) if part)


def aggregate(locator: Locator, counts: Dict[str, int]) -> dict:
    """Group addresses (ip -> count) by country and by place, for the map.
    Places are rounded to about 10 km so one city is one dot."""
    countries: Dict[str, dict] = {}
    places: Dict[tuple, dict] = {}
    unlocated = 0
    for ip, n in counts.items():
        found = locator.lookup(ip)
        if not found:
            unlocated += n
            continue
        code = found["country"]
        if code:
            c = countries.setdefault(code, {"name": found["country_name"] or code, "count": 0, "ips": 0})
            c["count"] += n
            c["ips"] += 1
        if found["lat"] is not None and found["lon"] is not None:
            key = (round(found["lat"], 1), round(found["lon"], 1))
            p = places.setdefault(key, {"lat": key[0], "lon": key[1], "city": found["city"],
                                        "country": code, "count": 0, "top": []})
            p["count"] += n
            p["top"].append((n, ip))
    points = []
    for p in places.values():
        p["top"] = [ip for _, ip in sorted(p["top"], key=lambda t: (-t[0], t[1]))[:5]]
        points.append(p)
    points.sort(key=lambda p: -p["count"])
    return {"countries": countries, "points": points, "unlocated": unlocated,
            "total": sum(counts.values())}
