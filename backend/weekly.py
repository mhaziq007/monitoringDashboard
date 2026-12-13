"""The weekly report: one message about the past seven days.

Machines that went offline or restarted, services that missed checks, the
alerts raised, disks filling up, what the lab drew and cost, and the upkeep
waiting (updates, restarts). Everything is read from what the server already
keeps (alert_log, service_log, power_log, disk forecasts, the latest reports).
"""

import sqlite3
import time
from collections import Counter
from typing import Dict, Iterable, List, Optional, Tuple

from alerting import OFFLINE_AFTER, duration, size

WEEK = 7 * 86400
PROBE_EVERY = 30   # seconds between service probes (main.py's service loop)
POWER_EVERY = 60   # seconds between power_log samples
SERVICES_LISTED = 8
DOCKER_SPARE_REPORTED = 5 * 1024 ** 3
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# The same tariff as TARIFF in frontend/js/config.js (a test checks they match):
# per-kWh prices before GST, peak from 3pm to 9pm in the peak months.
TARIFF = {
    "peak": 0.4979,
    "off_peak": 0.1988,
    "peak_hours": (15, 21),
    "peak_months": (11, 12, 1, 2, 3, 6, 7, 8),
    "gst": 0.10,
}


def rate_at(t: float) -> float:
    """$/kWh, GST included, at local time t."""
    lt = time.localtime(t)
    start, end = TARIFF["peak_hours"]
    peak = lt.tm_mon in TARIFF["peak_months"] and start <= lt.tm_hour < end
    return (TARIFF["peak"] if peak else TARIFF["off_peak"]) * (1 + TARIFF["gst"])


def times(n: int) -> str:
    return {1: "once", 2: "twice"}.get(n, f"{n} times")


def _overlap(start: float, end: float, lo: float, hi: float) -> float:
    return max(0.0, min(end, hi) - max(start, lo))


def machines(conn, start: float, now: float, hosts: Iterable[str]) -> List[str]:
    """Time offline (from offline alerts, plus the quiet spell before one fires) and restarts."""
    down: Dict[str, List[float]] = {}
    for host, started, resolved in conn.execute(
            "SELECT host, started, resolved FROM alert_log WHERE kind = 'offline' "
            "AND started < ? AND (resolved IS NULL OR resolved > ?)", (now, start - OFFLINE_AFTER)):
        spell = _overlap(started - OFFLINE_AFTER, resolved or now, start, now)
        if spell > 0:
            down.setdefault(host, []).append(spell)
    restarts = Counter(host for (host,) in conn.execute(
        "SELECT host FROM alert_log WHERE kind = 'reboot' AND started >= ? AND started < ?", (start, now)))
    hosts = sorted(set(hosts))
    lines = []
    for host in hosts:
        parts = []
        if host in down:
            parts.append(f"offline {duration(sum(down[host]))} ({times(len(down[host]))})")
        if restarts[host]:
            parts.append(f"restarted {times(restarts[host])}")
        if parts:
            lines.append(f"{host}: {', '.join(parts)}")
    if not lines and hosts:
        lines.append(f"All {len(hosts)} stayed online, with no restarts.")
    return lines


def services(conn, start: float, now: float, names: Iterable[str]) -> List[str]:
    names = set(names)
    rows = conn.execute("SELECT name, COUNT(*), SUM(online) FROM service_log "
                        "WHERE timestamp >= ? AND timestamp < ? GROUP BY name", (start, now)).fetchall()
    rows = [(n, total, up or 0) for n, total, up in rows if n in names and total]
    if not rows:
        return []
    missed = sorted(((total - up) / total, n, total - up) for n, total, up in rows if up < total)
    if not missed:
        return [f"All {len(rows)} answered every check."]
    lines = [f"{n}: {100 * (1 - share):.1f}% up (down about {duration(failed * PROBE_EVERY)})"
             for share, n, failed in reversed(missed)]
    if len(lines) > SERVICES_LISTED:
        lines = lines[:SERVICES_LISTED - 1] + [f"and {len(lines) - SERVICES_LISTED + 1} more below 100%"]
    return lines


def alerts(conn, start: float, now: float, open_now: int) -> List[str]:
    rows = conn.execute("SELECT title, severity FROM alert_log WHERE started >= ? AND started < ? "
                        "AND severity IN ('crit', 'warn')", (start, now)).fetchall()
    if not rows:
        lines = ["None raised."]
    else:
        crit = sum(1 for _, s in rows if s == "crit")
        lines = [f"{len(rows)} raised" + (f", {crit} critical" if crit else "") + "."]
        common = [(t, n) for t, n in Counter(t for t, _ in rows).most_common(3) if n > 1]
        if common:
            lines.append("Most often: " + "; ".join(f"{t} ({times(n)})" for t, n in common) + ".")
    if open_now:
        lines.append(f"{open_now} still open.")
    return lines


def disks(forecasts: Dict[str, Dict[str, dict]]) -> List[str]:
    filling = sorted((f["days_left"], host, mount, f["rate_per_day"])
                     for host, mounts in forecasts.items() for mount, f in mounts.items()
                     if f.get("status") == "filling")
    return [f"{host} {mount}: full in about {max(1, round(days))} days (+{size(rate)}/day)"
            for days, host, mount, rate in filling[:4]]


def power(conn, start: float, now: float) -> List[str]:
    """Mean draw, and the week's energy and cost at that mean: minutes the server
    missed are filled in at the average, not counted as nothing."""
    rows = conn.execute("SELECT timestamp, power FROM power_log WHERE timestamp >= ? AND timestamp < ? "
                        "AND power > 0", (start, now)).fetchall()
    if not rows:
        return []
    mean = sum(p for _, p in rows) / len(rows)
    hours = (now - start) / 3600
    kwh = mean * hours / 1000
    cost = sum(p * rate_at(t) for t, p in rows) / len(rows) * hours / 1000
    line = f"Averaged {mean:.0f} W: about {kwh:.1f} kWh, ${cost:.2f}."
    covered = len(rows) * POWER_EVERY / (now - start)
    if covered < 0.9:
        line += f" (Readings for {covered:.0%} of the week.)"
    return [line]


def docker_reclaimable(disk) -> float:
    """Space `docker image prune -a` and `docker builder prune` would free. Unused
    volumes are left out: they can hold data someone still wants."""
    if not isinstance(disk, dict):
        return 0
    return sum((disk.get(kind) or {}).get("reclaimable") or 0 for kind in ("images", "build_cache")
               if isinstance(disk.get(kind), dict))


def upkeep(devices: Dict[str, dict], now: float) -> List[str]:
    lines = []
    for host, device in sorted(devices.items()):
        parts = []
        packages = device.get("pending_updates") or 0
        if packages:
            parts.append(f"{packages} OS package{'s' if packages != 1 else ''}")
        images = sum(1 for c in device.get("docker_containers") or [] if c.get("update") == "available")
        if images:
            parts.append(f"{images} image{'s' if images != 1 else ''}")
        spare = docker_reclaimable(device.get("docker_disk"))
        if spare >= DOCKER_SPARE_REPORTED:
            parts.append(f"{size(spare)} of unused Docker images and build cache")
        reboot = device.get("reboot_required")
        if isinstance(reboot, dict):
            since = reboot.get("since")
            parts.append("needs a restart" + (f" (for {duration(now - since)})"
                                              if isinstance(since, (int, float)) and since < now else ""))
        if parts:
            lines.append(f"{host}: {', '.join(parts)}")
    return lines


def build(db_path: str, now: float, devices: Dict[str, dict], open_now: int,
          forecasts: Dict[str, Dict[str, dict]], service_names: Iterable[str]) -> Tuple[str, str]:
    """(title, message) for the week up to now."""
    start = now - WEEK
    conn = sqlite3.connect(db_path)
    try:
        sections = [
            ("Machines", machines(conn, start, now, devices)),
            ("Services", services(conn, start, now, service_names)),
            ("Alerts", alerts(conn, start, now, open_now)),
            ("Disks filling up", disks(forecasts)),
            ("Power", power(conn, start, now)),
            ("Waiting", upkeep(devices, now)),
        ]
    finally:
        conn.close()
    first, last = time.localtime(start), time.localtime(now)
    title = f"Weekly report: {time.strftime('%d %b', first).lstrip('0')} to {time.strftime('%d %b', last).lstrip('0')}"
    body = "\n\n".join(f"{name}\n" + "\n".join(f"• {line}" for line in lines)
                       for name, lines in sections if lines)
    return title, body


def due(settings: dict, now: float) -> Optional[str]:
    """Today's date when the report should go out now, else None."""
    day, hour = settings.get("weekly_day"), settings.get("weekly_hour")
    if day is None or hour is None:
        return None
    lt = time.localtime(now)
    today = time.strftime("%Y-%m-%d", lt)
    if lt.tm_wday != day or lt.tm_hour < hour or settings.get("last_weekly") == today:
        return None
    return today
