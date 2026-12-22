"""Server-side alerts.

Rules run against the latest reports and probe results, fired alerts are
kept in an alert log in SQLite, and every change is sent to ntfy. The
browser still highlights cards and pops toasts on its own, instantly; these
alerts wait until a condition has held for a while, because they reach your
phone.
"""

import html
import json
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

import immich

def ram_percent(device: dict) -> Optional[float]:
    """Memory in use, as the RAM meter shows it (the agent counts reclaimable
    ZFS cache as free)."""
    mem = device.get("memory") or {}
    total, used = mem.get("total"), mem.get("used")
    if not isinstance(total, (int, float)) or not total or not isinstance(used, (int, float)):
        return None
    return used / total * 100


# Same trip and clear points as THRESHOLDS in frontend/js/config.js, which
# colours the meters. Each must hold for HELD seconds before it fires, so a
# short spike never reaches your phone.
METRIC_RULES = [
    # kind, label, unit, reading, trip, clear, held (s), severity
    ("cpu", "CPU", "%", lambda d: d.get("cpu_usage"), 85, 75, 300, "warn"),
    ("mem", "RAM", "%", ram_percent, 90, 80, 300, "warn"),
    ("temp", "CPU temperature", "°C", lambda d: d.get("temp"), 80, 72, 300, "crit"),
    ("gputemp", "GPU temperature", "°C", lambda d: (d.get("gpu") or {}).get("temp"), 80, 72, 300, "crit"),
]
DISK_DEFAULT_TRIP = 90   # THRESHOLDS.disk in frontend/js/config.js; per-disk overrides come from settings
DISK_CLEAR_GAP = 5       # a disk alert clears this many points below its threshold
OFFLINE_AFTER = 180      # seconds without a report before a node counts as offline
FRESH_WITHIN = 60        # a node's figures are only checked if it reported this recently
SERVICE_FAILURES = 2     # consecutive failed probes (30 s apart) before a service counts as down
CONTAINER_HELD = 120     # seconds a container must stay stopped, restarting or unhealthy before it alerts
CONTAINER_STABLE = 60    # seconds a restarted container must stay up before it counts as fixed
HARDWARE_HELD = 120      # seconds memory, a GPU or a mount must stay missing (inventory.py) before it alerts
CLOCK_TRIP = 30          # seconds a node's clock may be off the server's before it alerts
CLOCK_CLEAR = 10
CLOCK_HELD = 300
GPU_SLOW_HELD = 600      # seconds a GPU may slow itself from heat or a hardware brake before it alerts
UNIT_HELD = 60           # seconds a systemd unit must stay failed before it alerts
REBOOT_GAP = 120         # a boot time this much later than the last one is a reboot, not clock noise
CTR_MEM_TRIP = 0.9       # share of its memory limit a container may use, held CTR_MEM_HELD, before it alerts
CTR_MEM_CLEAR = 0.8
CTR_MEM_HELD = 600
TS_DOWN_HELD = 120       # seconds a node's Tailscale must stay disconnected before it alerts
TS_KEY_WARN_DAYS = 14    # a Tailscale key expiring sooner than this alerts
TS_PHONES = ("android", "ios")   # tailnet machines whose keys do not alert
TS_RELAY_HELD = 900      # a path from the hub that was direct, relayed this long, alerts
TS_PING_FRESH = 900      # a tailscale ping result older than this is not used
REMIND_CHOICES = (None, 1800, 3600, 7200, 14400)   # first reminder of an unacknowledged critical alert

# ntfy priorities run 1 (min) to 5 (max).
PRIORITY = {"crit": 4, "warn": 3, "resolved": 2, "digest": 2, "info": 3}
TAGS = {"crit": ["rotating_light"], "warn": ["warning"], "resolved": ["white_check_mark"], "digest": ["package"],
        "info": ["arrows_counterclockwise"]}

# Alert keys that check_nodes leaves alone: each kind is resolved or dropped
# by its own check (services, check-ins, CrowdSec, disk forecasts, drives).
OWN_CHECKS = ("service:", "checkin:", "crowdsec:", "diskfill:", "drive:", "scrutiny:",
              "dns:", "cert:", "vpn:", "tskey:", "tsexpired:", "tsrelay:")

Event = Tuple[str, dict]   # ("fired" | "resolved" | "dropped", alert)


def hardware_name(item: str) -> str:
    """What an inventory item is called in a message."""
    if item.startswith("mount:"):
        return item[len("mount:"):]
    return {"mem": "memory", "cores": "CPU threads", "gpu": "the GPU"}.get(item, item)


def duration(seconds: float) -> str:
    """"45 s", "12 min", "3 h 20 min", "2 d 4 h"."""
    s = int(max(0, seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h} h {m} min" if m else f"{h} h"
    d, h = divmod(s // 3600, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def quota_name(quota: dict, window: dict) -> str:
    """"OpenRouter 2 daily": the provider, its account number when it has
    several, and the quota window."""
    account = f" {quota['account']}" if quota.get("account") else ""
    return f"{quota['label']}{account} {window['name']}"


class AlertEngine:
    """Decides when alerts fire and resolve. Holds no I/O, so it is easy to test."""

    def __init__(self, started_at: float):
        # Reports from before a restart look old; nodes get OFFLINE_AFTER from
        # startup to report in before any of them counts as offline.
        self.started_at = started_at
        # Set by the server from the mutes in mutes.py: nothing new fires for these.
        self.muted_hosts: set = set()
        self.muted_services: set = set()
        self.active: Dict[str, dict] = {}     # key -> alert that fired and has not resolved
        self.pending: Dict[str, float] = {}   # key -> when its condition started holding
        self.failures: Dict[str, int] = {}    # service name -> consecutive failed probes
        self.ran: set = set()                 # container keys seen running since startup
        self.direct_links: set = set()        # (host, host) Tailscale links seen direct since startup
        self.quiet_keys: set = set()          # alerts kept to the Alerts page: no notification
        self.calm_since: Dict[str, float] = {}  # key -> since when its condition has been clear

    def restore(self, open_alerts: List[dict]):
        """Alerts still open in the log at startup: no second notification for them."""
        for alert in open_alerts:
            self.active[alert["key"]] = alert

    def is_quiet(self, alert: dict) -> bool:
        """Logged and shown on the Alerts page, but not sent to the channels."""
        return alert.get("key") in self.quiet_keys

    def is_muted(self, key: str) -> bool:
        """Keys are "service:<name>" or "<kind>:<host>[:...]"."""
        kind, _, rest = key.partition(":")
        if kind in ("crowdsec", "scrutiny", "dns", "cert"):
            return False   # belongs to no node
        if kind == "service":
            return rest in self.muted_services
        return rest.split(":", 1)[0] in self.muted_hosts

    def snapshot(self) -> List[dict]:
        order = {"crit": 0, "warn": 1}
        return sorted(self.active.values(), key=lambda a: (order.get(a["severity"], 2), a["started"]))

    def _hold(self, events: List[Event], now: float, key: str, tripped: bool, cleared: bool,
              held: float, fire: Callable[[], dict], resolve: Callable[[dict], Tuple[str, str]]):
        """Fire `key` once `tripped` has held for `held` seconds; resolve it when `cleared`."""
        if tripped and self.is_muted(key):
            tripped = False   # muted: nothing new fires, and its hold time starts over afterwards
        if key in self.active:
            if cleared:
                alert = self.active.pop(key)
                alert["resolved"] = now
                alert["resolved_title"], alert["resolved_message"] = resolve(alert)
                events.append(("resolved", alert))
            return
        if not tripped:
            self.pending.pop(key, None)
            return
        since = self.pending.setdefault(key, now)
        if now - since >= held:
            del self.pending[key]
            alert = fire()
            alert.update(key=key, started=now)
            self.active[key] = alert
            events.append(("fired", alert))

    def _drop(self, events: List[Event], now: float, keep: Callable[[str], bool]):
        """Close alerts whose subject went away (a node or service removed)."""
        for key in [k for k in self.active if not keep(k)]:
            alert = self.active.pop(key)
            alert["resolved"] = now
            alert["resolved_title"], alert["resolved_message"] = f"{alert['title']}: no longer monitored", ""
            events.append(("dropped", alert))
        for key in [k for k in self.pending if not keep(k)]:
            del self.pending[key]

    def check_nodes(self, now: float, devices: Dict[str, dict], disk_alerts: dict,
                    ignored_units: Optional[dict] = None) -> List[Event]:
        events: List[Event] = []
        for host, device in list(devices.items()):
            last_seen = device.get("last_seen", 0)
            silent = now - max(last_seen, self.started_at)
            offline = silent >= OFFLINE_AFTER
            # Back only on a real report: the startup grace above would
            # otherwise "resolve" an offline alert restored from before a restart.
            reporting = now - last_seen < OFFLINE_AFTER
            self._hold(
                events, now, f"offline:{host}", offline, reporting, 0,
                fire=lambda host=host, silent=silent, last_seen=last_seen: {
                    "kind": "offline", "host": host, "severity": "crit",
                    "title": f"{host} is offline",
                    "message": f"No report for {duration(silent)}.",
                    "since": last_seen,
                },
                resolve=lambda alert, host=host: (
                    f"{host} is back online",
                    f"Offline for {duration(now - alert.get('since', alert['started']))}."),
            )
            # Figures from a node that stopped reporting are stale: leave its
            # metric alerts as they are until it reports again.
            if now - last_seen > FRESH_WITHIN:
                continue

            for kind, label, unit, reading, trip, clear, held, severity in METRIC_RULES:
                value = reading(device)
                if not isinstance(value, (int, float)):
                    continue
                self._hold(
                    events, now, f"{kind}:{host}", value > trip, value < clear, held,
                    fire=lambda label=label, unit=unit, value=value, trip=trip, held=held, severity=severity: {
                        "kind": kind, "host": host, "severity": severity,
                        "title": f"{host} {label} at {value:.0f}{unit}",
                        "message": f"Above {trip}{unit} for {duration(held)}.",
                    },
                    resolve=lambda alert, label=label, unit=unit, value=value: (
                        f"{host} {label} back to {value:.0f}{unit}",
                        f"High for {duration(now - alert['started'] + held)}."),
                )

            seen = set()
            for disk in device.get("disks") or []:
                mount, percent = disk.get("mount"), disk.get("percent")
                if not mount or not isinstance(percent, (int, float)):
                    continue
                key = f"disk:{host}:{mount}"
                seen.add(key)
                setting = (disk_alerts.get(host) or {}).get(mount)
                if setting == "off":
                    tripped, cleared, trip = False, True, None
                else:
                    trip = setting if isinstance(setting, (int, float)) else DISK_DEFAULT_TRIP
                    tripped, cleared = percent > trip, percent < trip - DISK_CLEAR_GAP
                self._hold(
                    events, now, key, tripped, cleared, 0,
                    fire=lambda mount=mount, percent=percent, trip=trip, disk=disk: {
                        "kind": "disk", "host": host, "severity": "crit",
                        "title": f"{host} {mount} at {percent:.0f}%",
                        "message": f"Over its {trip}% alert threshold; {size(disk.get('free') or 0)} free.",
                    },
                    resolve=lambda alert, mount=mount, percent=percent, trip=trip: (
                        (f"{host} {mount}: alert switched off", f"At {percent:.0f}%; this disk no longer alerts.")
                        if trip is None else (f"{host} {mount} back to {percent:.0f}%", "")),
                )
            # A disk that is no longer reported takes its alert with it.
            self._drop(events, now, lambda k, host=host, seen=seen: not k.startswith(f"disk:{host}:") or k in seen)

            self._check_containers(events, now, host, device.get("docker_containers") or [])
            self._check_container_memory(events, now, host, device.get("docker_containers") or [])
            self._check_units(events, now, host, device.get("failed_units"),
                              set((ignored_units or {}).get(host) or []))

        hosts = set(devices)
        # Only node alerts go with their node here; the others have checks of their own.
        self._drop(events, now, lambda k: k.startswith(OWN_CHECKS) or k.split(":")[1] in hosts)
        return events

    def _check_container_memory(self, events: List[Event], now: float, host: str, containers: List[dict]):
        """A container near its own memory limit is about to be killed for it.
        Only containers with a limit (the agent sends `mem_limit` for those)."""
        prefix = f"ctrmem:{host}:"
        seen = set()
        for c in containers:
            mem, limit, name = c.get("mem"), c.get("mem_limit"), c.get("name")
            if not (isinstance(mem, (int, float)) and isinstance(limit, (int, float)) and limit > 0 and name):
                continue
            key = prefix + name
            seen.add(key)
            share = mem / limit
            self._hold(
                events, now, key, share >= CTR_MEM_TRIP, share < CTR_MEM_CLEAR, CTR_MEM_HELD,
                fire=lambda name=name, share=share, limit=limit: {
                    "kind": "ctrmem", "host": host, "severity": "warn",
                    "title": f"{host}: {name} at {share * 100:.0f}% of its memory limit",
                    "message": f"Its limit is {size(limit)}. At the limit the kernel kills it; "
                               "raise the limit or find what grew.",
                },
                resolve=lambda alert, name=name, share=share: (
                    f"{host}: {name} back to {share * 100:.0f}% of its memory limit", ""),
            )
        # Gone or no longer limited: its alert goes too. A node reporting no
        # stats yet (stats run once a minute) leaves its alerts as they are.
        if any("mem" in c for c in containers):
            self._drop(events, now, lambda k: not k.startswith(prefix) or k in seen)

    def _check_units(self, events: List[Event], now: float, host: str, units, ignored: set):
        """systemd units in the failed state (a crashed service, a timer's run that
        failed, a mount that did not), except the ones ignored for this node.
        Agents that cannot tell (Windows, older agents) send null: nothing changes."""
        if not isinstance(units, list):
            return
        failed = {u["unit"]: u for u in units if isinstance(u, dict) and isinstance(u.get("unit"), str)}
        prefix = f"unit:{host}:"
        keys = {prefix + name for name in failed}
        keys |= {k for k in (*self.active, *self.pending) if k.startswith(prefix)}
        for key in sorted(keys):
            name = key[len(prefix):]
            unit = failed.get(name)
            bad = unit is not None and name not in ignored
            self._hold(
                events, now, key, bad, not bad, UNIT_HELD,
                fire=lambda name=name, unit=unit: {
                    "kind": "unit", "host": host, "severity": "warn",
                    "title": f"{host}: {name} failed",
                    "message": (f"{unit.get('description')}. " if unit.get("description") else "")
                               + f"See why with: journalctl -u {name} -n 50",
                },
                resolve=lambda alert, name=name: (f"{host}: {name} is no longer failed", ""),
            )

    def _check_containers(self, events: List[Event], now: float, host: str, containers: List[dict]):
        """A container that was seen running and then stops, keeps restarting
        or fails its health check. Ones already stopped when first seen (old
        or one-off containers) are left alone, as is a container being
        recreated, which is back within CONTAINER_HELD."""
        if not containers:
            return   # usually docker did not answer this time: change nothing
        present = set()
        for c in containers:
            name = c.get("name")
            if not name:
                continue
            key = f"container:{host}:{name}"
            present.add(key)
            state, health, up = (c.get("state") or "").lower(), c.get("health"), c.get("uptime")
            running = state == "running"
            if running:
                self.ran.add(key)
            # Running again, but only briefly: still in trouble if it already was.
            settling = running and isinstance(up, (int, float)) and up < CONTAINER_STABLE
            if state in ("exited", "dead"):
                problem = "stopped"
            elif state == "restarting" or (settling and key in self.pending):
                problem = "restarting"
            elif running and health == "unhealthy":
                problem = "unhealthy"
            else:
                problem = None
            self._hold(
                events, now, key, problem is not None and (key in self.ran or key in self.active),
                running and health != "unhealthy" and not settling, CONTAINER_HELD,
                fire=lambda name=name, problem=problem, c=c: {
                    "kind": "container", "host": host, "problem": problem,
                    "severity": "warn" if problem == "unhealthy" else "crit",
                    "title": {"stopped": f"{host}: {name} stopped",
                              "restarting": f"{host}: {name} keeps restarting",
                              "unhealthy": f"{host}: {name} is unhealthy"}[problem],
                    "message": {"stopped": f"Docker says: {c.get('status') or c.get('state')}.",
                                "restarting": f"It has not stayed up for {duration(CONTAINER_HELD)}.",
                                "unhealthy": f"Running, but failing its health check for "
                                             f"{duration(CONTAINER_HELD)}."}[problem],
                },
                resolve=lambda alert, name=name: (
                    f"{host}: {name} is healthy again" if alert.get("problem") == "unhealthy"
                    else f"{host}: {name} is running again",
                    f"Down for {duration(now - alert['started'] + CONTAINER_HELD)}."),
            )
        # A removed container takes its alert with it.
        self._drop(events, now, lambda k: not k.startswith(f"container:{host}:") or k in present)

    def check_services(self, now: float, services: List[dict]) -> List[Event]:
        """Call once per probe round, after every service has been probed."""
        events: List[Event] = []
        names = set()
        for service in services:
            name = service["name"]
            names.add(name)
            online = bool(service.get("online"))
            self.failures[name] = 0 if online else self.failures.get(name, 0) + 1
            down = self.failures[name] >= SERVICE_FAILURES
            self._hold(
                events, now, f"service:{name}", down, online, 0,
                fire=lambda name=name: {
                    "kind": "service", "host": None, "severity": "crit",
                    "title": f"{name} is down",
                    "message": f"No response to {self.failures[name]} probes in a row from the dashboard server.",
                },
                resolve=lambda alert, name=name: (
                    f"{name} is back up", f"Down for {duration(now - alert['started'])}."),
            )
        self._drop(events, now, lambda k: not k.startswith("service:") or k.split(":", 1)[1] in names)
        return events


    def check_checkins(self, now: float, checks: List[dict]) -> List[Event]:
        """Check-ins (checkins.py) that are late or reported a failure. Each
        check carries its current "state"; a good ping resolves it."""
        events: List[Event] = []
        ids = set()
        for check in checks:
            key = f"checkin:{check['id']}"
            ids.add(key)
            name, state = check["name"], check["state"]
            last = check["last_ping"]
            self._hold(
                events, now, key, state in ("late", "failed"), state == "ok", 0,
                fire=lambda name=name, state=state, last=last, check=check: {
                    "kind": "checkin", "host": None, "severity": "crit",
                    "title": f"{name} failed" if state == "failed" else f"{name} is late",
                    "message": (f"It reported a failure{': ' + check['last_note'] if check['last_note'] else '.'}"
                                if state == "failed" else
                                f"No check-in for {duration(now - last)}; expected every {duration(check['every'])}."
                                if last is not None else
                                f"No check-in yet, {duration(now - check['created'])} after it was added."),
                },
                resolve=lambda alert, name=name: (f"{name} checked in", "It reported success."),
            )
        self._drop(events, now, lambda k: not k.startswith("checkin:") or k in ids)
        return events


    def check_hardware(self, now: float, devices: Dict[str, dict], problems: Dict[str, List[dict]]) -> List[Event]:
        """Memory, CPU threads, a GPU or a mount a node had and no longer reports
        (inventory.problems), once missing for HARDWARE_HELD."""
        events: List[Event] = []
        for host, device in devices.items():
            if now - device.get("last_seen", 0) > FRESH_WITHIN:
                continue   # stale figures: leave its alerts as they are
            found = {p["item"]: p for p in problems.get(host, [])}
            prefix = f"hw:{host}:"
            keys = {prefix + item for item in found}
            keys |= {k for k in (*self.active, *self.pending) if k.startswith(prefix)}
            for key in sorted(keys):
                p = found.get(key[len(prefix):])
                self._hold(
                    events, now, key, p is not None, p is None, HARDWARE_HELD,
                    fire=lambda p=p, host=host: {
                        "kind": "hardware", "host": host,
                        "severity": "crit" if p["item"].startswith("mount:") else "warn",
                        "title": p["title"], "message": p["message"],
                    },
                    resolve=lambda alert, host=host, key=key: (
                        f"{host}: {hardware_name(key[len(prefix):])} is back", ""),
                )
        self._drop(events, now, lambda k: not k.startswith("hw:") or k.split(":")[1] in devices)
        return events

    def check_clock(self, now: float, devices: Dict[str, dict]) -> List[Event]:
        """A node whose clock is more than CLOCK_TRIP seconds off the server's.
        Agents from before this send no time and are skipped."""
        events: List[Event] = []
        for host, device in devices.items():
            offset = device.get("clock_offset")
            if now - device.get("last_seen", 0) > FRESH_WITHIN or not isinstance(offset, (int, float)):
                continue
            self._hold(
                events, now, f"clock:{host}", abs(offset) > CLOCK_TRIP, abs(offset) < CLOCK_CLEAR, CLOCK_HELD,
                fire=lambda host=host, offset=offset: {
                    "kind": "clock", "host": host, "severity": "warn",
                    "title": f"{host}'s clock is {duration(abs(offset))} {'ahead' if offset > 0 else 'behind'}",
                    "message": "Time sync (NTP) has probably stopped. Two-factor codes, TLS and log times "
                               "go wrong with it. If every machine says this, the dashboard server's own "
                               "clock is the one that is off.",
                },
                resolve=lambda alert, host=host: (f"{host}'s clock is right again", ""),
            )
        self._drop(events, now, lambda k: not k.startswith("clock:") or k.split(":")[1] in devices)
        return events

    def check_gpu_slowdown(self, now: float, devices: Dict[str, dict]) -> List[Event]:
        """A node's GPU slowing itself down from heat or a hardware brake for
        GPU_SLOW_HELD seconds. Hitting its power cap under load is normal and
        only shown. Agents from before this send no slowdown and are skipped."""
        events: List[Event] = []
        for host, device in devices.items():
            gpu = device.get("gpu") or {}
            slow = gpu.get("slowdown")
            if now - device.get("last_seen", 0) > FRESH_WITHIN or not isinstance(slow, list):
                continue
            serious = [why for why in slow if why != "power cap"]
            self._hold(
                events, now, f"gpuslow:{host}", bool(serious), not serious, GPU_SLOW_HELD,
                fire=lambda host=host, serious=serious, gpu=gpu: {
                    "kind": "gputemp", "host": host, "severity": "warn",
                    "title": f"{host}'s GPU is slowing itself down",
                    "message": f"Reason: {', '.join(serious)}"
                               + (f", at {gpu['temp']:.0f}°C" if isinstance(gpu.get("temp"), (int, float)) else "")
                               + ". Check its fans, the airflow around it and its power cable.",
                },
                resolve=lambda alert, host=host: (f"{host}'s GPU runs at full speed again", ""),
            )
        self._drop(events, now, lambda k: not k.startswith("gpuslow:") or k.split(":")[1] in devices)
        return events

    def find(self, alert_id: int) -> Optional[dict]:
        return next((a for a in self.active.values() if a.get("id") == alert_id), None)

    def acknowledge(self, alert_id: int, by: Optional[str], now: float) -> Optional[dict]:
        """Someone has seen this one: no more reminders. `by` None takes that back."""
        alert = self.find(alert_id)
        if alert is not None:
            alert["acked_at"], alert["acked_by"] = (now, by) if by else (None, None)
        return alert

    def due_reminders(self, now: float, every: Optional[float]) -> List[dict]:
        """Critical alerts nobody has acknowledged, sent again after `every`
        seconds, then twice as long each time (1 h, 2 h, 4 h, ...): a night's
        sleep gets a few, not dozens. Not for a muted node or service. An alert
        never reminded about waits from the server's start, so a restart (or the
        upgrade that brought reminders) does not remind about everything at once."""
        if not every:
            return []
        due = []
        for key, alert in self.active.items():
            if alert.get("severity") != "crit" or alert.get("acked_at") or self.is_muted(key):
                continue
            count = alert.get("reminders") or 0
            if now - (alert.get("reminded_at") or max(alert["started"], self.started_at)) >= every * 2 ** count:
                alert["reminders"], alert["reminded_at"] = count + 1, now
                due.append(alert)
        return due

    def dismiss(self, now: float, key: str, why: str = "accepted as it is now") -> List[Event]:
        """Close one alert without a "resolved" notification (the change was accepted)."""
        events: List[Event] = []
        self._drop(events, now, lambda k: k != key)
        for _, alert in events:
            alert["resolved_title"] = f"{alert['title']}: {why}"
        return events

    def check_crowdsec(self, now: float, status, spike: int, down_after: float, window: float) -> List[Event]:
        """CrowdSec's LAPI not answering for `down_after` seconds (nothing is
        being blocked then), and `spike` or more new bans within `window`
        seconds. `status` is a crowdsec.Status; not configured clears both."""
        events: List[Event] = []
        on = status.configured
        failing = status.failing_since
        self._hold(
            events, now, "crowdsec:lapi",
            bool(on and failing is not None and now - failing >= down_after),
            not on or status.ok is True, 0,
            fire=lambda: {
                "kind": "crowdsec", "host": None, "severity": "crit",
                "title": "CrowdSec is not answering",
                "message": f"Its local API has not answered for {duration(now - failing)}: "
                           f"{status.error}. New attacks are not being blocked.",
            },
            resolve=lambda alert: ("CrowdSec is answering again", "Its local API is back."),
        )
        new = status.new_recent
        self._hold(
            events, now, "crowdsec:spike",
            bool(on and status.ok and new >= spike),
            not on or new < max(1, spike // 2), 0,
            fire=lambda: {
                "kind": "crowdsec", "host": None, "severity": "warn",
                "title": "Surge of CrowdSec bans",
                "message": f"{new} new bans in the last {duration(window)} "
                           f"(alerts at {spike}). See the Security page.",
            },
            resolve=lambda alert: ("CrowdSec bans back to normal", f"{new} new in the last {duration(window)}."),
        )
        return events


    def check_immich(self, now: float, status, refused_after: float, stuck_after: float) -> List[Event]:
        """Immich answering but refusing the key for `refused_after` seconds,
        and a job queue with jobs waiting and none running for `stuck_after`.
        `status` is an immich.Status; not configured clears both. Immich down
        is left to its service probe."""
        import immich
        events: List[Event] = []
        on = status.configured
        failing = status.failing_since
        self._hold(
            events, now, "immich:refused",
            bool(on and status.refused and failing is not None and now - failing >= refused_after),
            not on or status.ok is True, 0,
            fire=lambda: {
                "kind": "immich", "host": None, "severity": "warn",
                "title": "Immich refuses the dashboard's API key",
                "message": f"For {duration(now - failing)}: {status.error}. Make a new key in Immich "
                           "(Account settings, API keys) and save it under Settings, Immich.",
            },
            resolve=lambda alert: ("Immich accepts the dashboard's API key again", ""),
        )
        stuck = {q["name"]: q for q in immich.stuck_queues(status, now, stuck_after)} if on else {}
        open_now = [k.split(":", 2)[2] for k in self.active if k.startswith("immich:stuck:")]
        for name in dict.fromkeys(list(stuck) + open_now):
            q = stuck.get(name)
            self._hold(
                events, now, f"immich:stuck:{name}", q is not None, q is None and name not in status.stuck_since, 0,
                fire=lambda q=q: {
                    "kind": "immich", "host": None, "severity": "warn",
                    "title": f"Immich: {q['label']} is stuck",
                    "message": f"{q['waiting']} jobs have waited {duration(stuck_after)} with none running. "
                               "See the immich_server and immich_machine_learning container logs.",
                },
                resolve=lambda alert, name=name: (f"Immich: {immich.QUEUE_NAMES.get(name, name)} is moving again", ""),
            )
        if not on:
            self._drop(events, now, lambda k: not k.startswith("immich:"))
        return events

    def _refused(self, events: List[Event], now: float, key: str, kind: str, app: str, reading,
                 on: bool, after: float, fix: str):
        """An app answering but refusing the dashboard's key or login for `after` seconds."""
        failing = reading.failing_since
        self._hold(
            events, now, key,
            bool(on and reading.refused and failing is not None and now - failing >= after),
            not on or reading.ok is True, 0,
            fire=lambda: {
                "kind": kind, "host": None, "severity": "warn",
                "title": f"{app} refuses the dashboard",
                "message": f"For {duration(now - failing)}: {reading.error}. {fix}",
            },
            resolve=lambda alert: (f"{app} accepts the dashboard again", ""),
        )

    def check_backrest(self, now: float, status, stale_hours: float, refused_after: float) -> List[Event]:
        """A plan whose latest backup failed (until one succeeds), a scheduled
        plan with no good backup for `stale_hours`, Backrest refusing the
        login. `status` is a backrest.Status."""
        import backrest
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "backrest:refused", "backup", "Backrest", status.reading, on, refused_after,
                      "Check the user name and password under Settings, Backrest.")
        read = on and status.reading.ok is True
        plans = {p["id"]: p for p in status.plans} if read else {}
        for kind in ("failed", "stale"):
            open_now = [k.split(":", 2)[2] for k in self.active if k.startswith(f"backrest:{kind}:")]
            for plan_id in dict.fromkeys(list(plans) + open_now):
                p = plans.get(plan_id)
                tripped = bool(p) and (backrest.failed(p) if kind == "failed" else backrest.stale(p, now, stale_hours))
                cleared = not on or (read and p is not None and not tripped)   # gone: dropped below
                if kind == "failed":
                    fire = lambda p=p: {
                        "kind": "backup", "host": None, "severity": "crit",
                        "title": f"Backrest: backup {p['id']} failed",
                        "message": f"The run {duration(now - p['last_finished']['time'])} ago failed"
                                   + (f"; the last good backup was {duration(now - p['last_good'])} ago"
                                      if p["last_good"] else "; it has no good backup yet")
                                   + ". See the plan's log in Backrest.",
                    }
                    resolve = lambda alert, plan_id=plan_id: (f"Backrest: backup {plan_id} succeeded again", "")
                else:
                    fire = lambda p=p: {
                        "kind": "backup", "host": None, "severity": "warn",
                        "title": f"Backrest: no backup of {p['id']} for {duration(now - p['last_good'])}",
                        "message": f"Its last good backup was {duration(now - p['last_good'])} ago, longer than "
                                   f"{stale_hours} h. Is the plan's schedule running?",
                    }
                    resolve = lambda alert, plan_id=plan_id: (f"Backrest: {plan_id} is backed up again", "")
                self._hold(events, now, f"backrest:{kind}:{plan_id}", tripped, cleared, 0, fire=fire, resolve=resolve)
        if read:
            self._drop(events, now, lambda k: not k.startswith(("backrest:failed:", "backrest:stale:"))
                       or k.split(":", 2)[2] in plans)
        if not on:
            self._drop(events, now, lambda k: not k.startswith("backrest:"))
        return events

    def check_netalertx(self, now: float, status, mode: str = "notify") -> List[Event]:
        """A device set to "Alert down" in NetAlertX that has been off the network
        for 5 minutes (on top of NetAlertX's own scan), until it has been back 10;
        NetAlertX refusing the token. `status` is a netalertx.Status; `mode` is
        "notify", "quiet" or "off". New devices are notes (main.py)."""
        import netalertx as nx
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "netalertx:refused", "network", "NetAlertX", status.reading, on,
                      nx.REFUSED_AFTER, "Check NetAlertX's API_TOKEN (Settings, System) under Settings, NetAlertX.")
        read = on and status.reading.ok is True
        devices = {d["mac"]: d for d in status.devices} if read else {}
        open_now = [k.split(":", 2)[2] for k in self.active if k.startswith("netalertx:down:")]
        for mac in dict.fromkeys(list(status.down_since) + open_now):
            d = devices.get(mac)
            key = f"netalertx:down:{mac}"
            self._mode(key, mode)
            since = status.down_since.get(mac)
            tripped = read and mode != "off" and since is not None and now - since >= nx.DOWN_AFTER
            calm = self._calm(key, read and d is not None and not nx.down(d), now, nx.BACK_AFTER)
            self._hold(
                events, now, key, tripped, calm, 0,
                fire=lambda d=d, since=since: {
                    "kind": "network", "host": None, "severity": "warn",
                    "title": f"{nx.label(d)} is offline",
                    "message": f"Not on the network for {duration(now - since)}"
                               + (f"; NetAlertX last saw it {d['last_seen']}" if d["last_seen"] else "")
                               + (f" at {d['ip']}" if d["ip"] else "") + ". Its \"Alert down\" is on in NetAlertX.",
                },
                resolve=lambda alert, d=d: (f"{nx.label(d) if d else alert['title'][:-len(' is offline')]} "
                                            "is back online", ""),
            )
        if read:
            self._drop(events, now, lambda k: not k.startswith("netalertx:down:") or (
                mode != "off" and (d := devices.get(k.split(":", 2)[2])) is not None
                and d["alert_down"] and not d["archived"]))
        if not on:
            self._drop(events, now, lambda k: not k.startswith("netalertx:"))
        return events

    def check_router(self, now: float, status) -> List[Event]:
        """The router's WAN down for 2 minutes, until it is up; the router
        refusing the login or a call. Address changes and restarts are notes
        (main.py). `status` is a router.Status."""
        import router
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "router:refused", "router", "The router", status.reading, on,
                      router.REFUSED_AFTER, "Check the user name, password and the login's ACL under Settings, Router.")
        read = on and status.reading.ok is True
        data = status.data if read else None
        since = status.wan_down_since
        self._hold(
            events, now, "router:wan", bool(read and since is not None and now - since >= router.WAN_DOWN_AFTER),
            bool(data and data["wan"]["up"]), 0,
            fire=lambda: {
                "kind": "router", "host": None, "severity": "crit",
                "title": "Internet is down: the router's WAN is down",
                "message": f"The {data['wan']['name']} interface ({data['wan']['proto'] or 'unknown'}) has been down "
                           f"for {duration(now - since)}. The router itself still answers, so look at the modem "
                           "or the provider.",
            },
            resolve=lambda alert: ("Internet is back: the router's WAN is up", ""),
        )
        if not on:
            self._drop(events, now, lambda k: not k.startswith("router:"))
        return events

    def check_seerr(self, now: float, status, stuck_days: float, mode: str = "notify") -> List[Event]:
        """Requests waiting for approval over an hour, approved ones not arrived
        after `stuck_days`, failed ones; each one alert, ending once clear for
        half an hour. Seerr refusing the key. `status` is a seerr.Status."""
        import seerr
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "seerr:refused", "requests", "Seerr", status.reading, on, seerr.REFUSED_AFTER,
                      "Make a new API key in Seerr (Settings, General) and save it under Settings, Seerr.")
        read = on and status.reading.ok is True
        data = status.data if read else {}

        def titles(found):
            shown = [r["title"] + (f" (by {r['requested_by']})" if r["requested_by"] else "") for r in found[:4]]
            return "; ".join(shown) + (f"; and {len(found) - 4} more" if len(found) > 4 else "")

        def plural(n, word):
            return f"{n} {word}{'s' if n != 1 else ''}"
        rules = [
            ("pending", seerr.waiting_approval(data, now) if read else [], bool(data.get("pending")),
             lambda f: (f"Seerr: {plural(len(f), 'request')} waiting for approval",
                        f"{titles(f)}. Waiting over an hour; approve or decline them in Seerr.")),
            ("stuck", seerr.stuck(data, now, stuck_days) if read else [], bool(seerr.stuck(data, now, stuck_days)),
             lambda f: (f"Seerr: {plural(len(f), 'request')} approved over {stuck_days} days ago "
                        f"{'have' if len(f) != 1 else 'has'} not arrived",
                        f"{titles(f)}. Look at the Arr app's queue and indexers, or search again.")),
            ("failed", data.get("failed") or [] if read else [], bool(data.get("failed")),
             lambda f: (f"Seerr: {plural(data.get('failed_total') or len(f), 'request')} failed",
                        f"{titles(f)}. Seerr could not hand them to Sonarr or Radarr; retry them in Seerr.")),
        ]
        for name, found, present, words in rules:
            key = f"seerr:{name}"
            self._mode(key, mode)
            calm = self._calm(key, read and not present, now, seerr.CLEAR_AFTER)
            title, message = words(found) if found else ("", "")
            self._hold(
                events, now, key, bool(read and mode != "off" and found), calm, 0,
                fire=lambda title=title, message=message: {
                    "kind": "requests", "host": None, "severity": "warn", "title": title, "message": message},
                resolve=lambda alert, name=name: ({"pending": "Seerr: no requests waiting for approval",
                                                   "stuck": "Seerr: approved requests have arrived",
                                                   "failed": "Seerr: no failed requests"}[name], ""),
            )
        if mode == "off":
            self._drop(events, now, lambda k: k not in ("seerr:pending", "seerr:stuck", "seerr:failed"))
        if not on:
            self._drop(events, now, lambda k: not k.startswith("seerr:"))
        return events

    def check_tdarr(self, now: float, status, mode: str = "notify") -> List[Event]:
        """Files waiting with no worker running for half an hour (no node
        paused on purpose), until work resumes; Tdarr refusing the key. Failed
        files are notes (main.py). `status` is a tdarr.Status."""
        import tdarr
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "tdarr:refused", "transcode", "Tdarr", status.reading, on, tdarr.REFUSED_AFTER,
                      "Check the API key under Settings, Tdarr.")
        read = on and status.reading.ok is True
        data = status.data if read else None
        since = status.idle_since
        key = "tdarr:idle"
        self._mode(key, mode)
        calm = self._calm(key, bool(data) and not tdarr.idle(data), now, tdarr.CLEAR_AFTER)
        self._hold(
            events, now, key, bool(read and mode != "off" and since is not None and now - since >= tdarr.IDLE_AFTER),
            calm, 0,
            fire=lambda: {
                "kind": "transcode", "host": None, "severity": "warn",
                "title": "Tdarr: no node is connected" if not data["nodes"]
                         else f"Tdarr: {tdarr.queued(data)} files waiting, no worker running",
                "message": f"{tdarr.queued(data)} files have waited {duration(now - since)} with nothing working on "
                           "them. " + ("Start a Tdarr node." if not data["nodes"]
                                       else "Check the nodes' worker limits and that their libraries are mounted."),
            },
            resolve=lambda alert: ("Tdarr is working through its queue again", ""),
        )
        if mode == "off":
            self._drop(events, now, lambda k: k != key)
        if not on:
            self._drop(events, now, lambda k: not k.startswith("tdarr:"))
        return events

    def check_omniroute(self, now: float, status, mode: str = "notify", quota_mode: str = "quiet") -> List[Event]:
        """A provider OmniRoute routes to failing for 15 minutes (its
        connections all erroring, or its latest request failing), one alert
        each until it has worked again for 10; OmniRoute refusing the token.
        `status` is an omniroute.Status."""
        import omniroute
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "omniroute:refused", "ai", "OmniRoute", status.reading, on,
                      omniroute.REFUSED_AFTER, "Make a read-only access token in OmniRoute (Settings, Access "
                                               "Tokens) and save it under Settings, OmniRoute.")
        read = on and status.reading.ok is True
        data = status.data if read else None
        shown = {p["id"]: p for p in omniroute.providers(data, now)} if data else {}
        keys = set()
        tracked = [k for k in list(self.active) + list(self.pending) if k.startswith("omniroute:failing:")]
        for pid in set(status.failing_since) | {k.split(":", 2)[2] for k in tracked}:
            key = f"omniroute:failing:{pid}"
            keys.add(key)
            self._mode(key, mode)
            since = status.failing_since.get(pid)
            p = shown.get(pid) or {"label": omniroute.label(pid), "last_error_status": None}
            calm = self._calm(key, bool(data) and since is None, now, omniroute.CLEAR_AFTER)
            self._hold(
                events, now, key, bool(read and mode != "off" and since is not None
                                       and now - since >= omniroute.FAILING_AFTER), calm, 0,
                fire=lambda p=p, since=since: {
                    "kind": "ai", "host": None, "severity": "warn",
                    "title": f"OmniRoute: {p['label']} is failing",
                    "message": f"For {duration(now - since)}"
                               + (f", last answering {p['last_error_status']}" if p.get("last_error_status") else "")
                               + ". OmniRoute falls back to other providers while one is healthy; check this "
                                 "provider's key or quota in OmniRoute.",
                },
                resolve=lambda alert, p=p: (f"OmniRoute: {p['label']} works again", ""),
            )
        if mode == "off" or not on:
            self._drop(events, now, lambda k: not k.startswith("omniroute:failing:"))

        # A quota window nearly used up, until it is back over QUOTA_CLEAR or resets.
        quotas = (status.slow or {}).get("quotas") if read else None
        windows = omniroute.low_quotas(quotas)
        for key in set(f"omniroute:quota:{k}" for k in windows) | {k for k in self.active
                                                                  if k.startswith("omniroute:quota:")}:
            found = windows.get(key[len("omniroute:quota:"):])
            self._mode(key, quota_mode)
            left = found[1]["left"] if found else None
            self._hold(
                events, now, key,
                bool(quotas is not None and quota_mode != "off" and left is not None and left < omniroute.QUOTA_LOW),
                quotas is not None and (left is None or left >= omniroute.QUOTA_CLEAR), 0,
                fire=lambda q=found: {
                    "kind": "ai", "host": None, "severity": "warn",
                    "title": f"OmniRoute: {quota_name(q[0], q[1])} quota nearly used",
                    "message": f"{q[1]['left']:.0f}% left"
                               + (f", resets in {duration(q[1]['reset_at'] - now)}" if q[1]["reset_at"] else "")
                               + ". OmniRoute moves to other providers once it runs out.",
                },
                resolve=lambda alert: ("OmniRoute quota has room again", ""),
            )
        if quota_mode == "off":
            self._drop(events, now, lambda k: not k.startswith("omniroute:quota:"))
        if not on:
            self._drop(events, now, lambda k: not k.startswith("omniroute:"))
        return events

    def check_speedtest(self, now: float, status, slow_pct: float, mode: str = "notify") -> List[Event]:
        """The latest speed test failed, or came in under `slow_pct` of the
        month's median download, until a test is fine again; Speedtest
        Tracker refusing the token."""
        import speedtest
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "speedtest:refused", "internet", "Speedtest Tracker", status.reading, on,
                      speedtest.REFUSED_AFTER, "Make a token with results:read in Speedtest Tracker (API Tokens) and "
                                               "save it under Settings, Speedtest Tracker.")
        read = on and status.reading.ok is True
        results = (status.data or {}).get("results", []) if read else []
        why = speedtest.problem(results, slow_pct) if results else None
        key = "speedtest:latest"
        self._mode(key, mode)
        last = results[-1] if results else None
        typical = speedtest.summary(results[:-1])["down"] if results else None
        self._hold(
            events, now, key, bool(read and mode != "off" and why), bool(read and results and not why), 0,
            fire=lambda: {
                "kind": "internet", "host": None, "severity": "warn",
                "title": "Internet speed test failed" if why == "failed" else
                         f"Internet slow: {last['down'] / 1e6:.0f} Mbps down",
                "message": (f"Speedtest Tracker's latest test failed{': ' + last['error'] if last['error'] else ''}."
                            if why == "failed" else
                            f"The latest test measured {last['down'] / 1e6:.0f} Mbps down and "
                            f"{(last['up'] or 0) / 1e6:.0f} Mbps up; the month's usual is {typical / 1e6:.0f} Mbps down."),
            },
            resolve=lambda alert: ("Internet speed is back to normal", ""),
        )
        if mode == "off" or not on:
            self._drop(events, now, lambda k: k != key)
        if not on:
            self._drop(events, now, lambda k: not k.startswith("speedtest:"))
        return events

    def check_navidrome(self, now: float, status, mode: str = "notify") -> List[Event]:
        """Navidrome refusing the dashboard's login; a scan that ended with an error."""
        import navidrome
        events: List[Event] = []
        on = status.configured
        self._refused(events, now, "navidrome:refused", "music", "Navidrome", status.reading, on,
                      navidrome.REFUSED_AFTER, "Check the user name and password (or API key) under Settings, "
                                               "Navidrome.")
        scan = ((status.data or {}).get("scan") or {}) if on and status.reading.ok else {}
        key = "navidrome:scan"
        self._mode(key, mode)
        self._hold(
            events, now, key, bool(mode != "off" and scan.get("error") and not scan.get("scanning")),
            bool(scan) and not scan.get("error"), 0,
            fire=lambda: {"kind": "music", "host": None, "severity": "warn",
                          "title": "Navidrome's library scan failed",
                          "message": f"{scan['error']}. New music will not show until a scan succeeds."},
            resolve=lambda alert: ("Navidrome scans the library again", ""),
        )
        if mode == "off" or not on:
            self._drop(events, now, lambda k: k != key)
        if not on:
            self._drop(events, now, lambda k: not k.startswith("navidrome:"))
        return events

    def check_authelia(self, now: float, status, burst: int, mode: str = "notify") -> List[Event]:
        """`burst` or more failed first-factor sign-ins within 15 minutes,
        until there have been fewer for 30; the metrics not readable for 10
        minutes once they were."""
        import authelia
        events: List[Event] = []
        on = status.configured
        failed, counted = status.burst if on else (0, 0)
        key = "authelia:burst"
        self._mode(key, mode)
        calm = self._calm(key, on and failed < burst, now, authelia.CLEAR_AFTER)
        self._hold(
            events, now, key, bool(on and mode != "off" and failed >= burst), calm or not on, 0,
            fire=lambda: {"kind": "signin", "host": None, "severity": "warn",
                          "title": f"Authelia: {failed} failed sign-ins in 15 minutes",
                          "message": "Someone is trying passwords against the sign-in page. Authelia bans an "
                                     "address after its own limit; CrowdSec may too. The Security page shows them "
                                     "per hour."},
            resolve=lambda alert: ("Failed Authelia sign-ins have calmed down", ""),
        )
        failing = status.reading.failing_since
        self._hold(
            events, now, "authelia:unread",
            bool(on and status.reading.ok is False and status.totals is not None and failing
                 and now - failing >= 600), not on or status.reading.ok is True, 0,
            fire=lambda: {"kind": "signin", "host": None, "severity": "warn",
                          "title": "Authelia's metrics cannot be read",
                          "message": f"For {duration(now - failing)}: {status.reading.error}. Sign-ins are not "
                                     "being counted."},
            resolve=lambda alert: ("Authelia's metrics are read again", ""),
        )
        if mode == "off" or not on:
            self._drop(events, now, lambda k: k != key)
        if not on:
            self._drop(events, now, lambda k: not k.startswith("authelia:"))
        return events

    def check_openwebui(self, now: float, status, mode: str = "notify") -> List[Event]:
        """Open WebUI answering but refusing the dashboard's key."""
        import openwebui
        events: List[Event] = []
        on = status.configured and mode != "off"
        self._mode("openwebui:refused", mode)
        self._refused(events, now, "openwebui:refused", "ai", "Open WebUI", status.reading, on,
                      openwebui.REFUSED_AFTER, "Make a new API key in Open WebUI (Settings, Account) and save it "
                                               "under Settings, Open WebUI.")
        if not on:
            self._drop(events, now, lambda k: k != "openwebui:refused")
        return events

    def check_jellyfin(self, now: float, status, refused_after: float) -> List[Event]:
        """Jellyfin answering but refusing the key. Down is its service probe's job."""
        events: List[Event] = []
        self._refused(events, now, "jellyfin:refused", "jellyfin", "Jellyfin", status.refusing, status.configured,
                      refused_after, "Make a new key in Jellyfin (Dashboard, API Keys) and save it under "
                                     "Settings, Jellyfin.")
        return events

    def _calm(self, key: str, quiet: bool, now: float, after: float) -> bool:
        """Whether `key`'s cause has been gone for `after` seconds: alerts that
        end only then do not fire and resolve in turn when the cause flaps."""
        if not quiet:
            self.calm_since.pop(key, None)
            return False
        return now - self.calm_since.setdefault(key, now) >= after

    def _mode(self, key: str, mode: str):
        """"quiet" keeps `key` to the Alerts page; "notify" (and "off") do not."""
        if mode == "quiet":
            self.quiet_keys.add(key)
        else:
            self.quiet_keys.discard(key)

    def check_downloads(self, now: float, status, apps: List[dict], stalled_hours: float,
                        stalled_alert: str = "notify", arr_alert: str = "notify") -> List[Event]:
        """For each Arr app: its health warnings (one alert per app, once a
        warning has held 15 minutes), its queue items needing attention (held
        an hour), a key it refuses. For qBittorrent: downloads stalled
        `stalled_hours`, errored ones, no connection. Health, queue and stalled
        alerts end only once their cause has been gone half an hour.
        `stalled_alert` and `arr_alert` are "notify", "quiet" (the Alerts page
        only) or "off". `status` is a downloads.Status; `apps` the configured apps."""
        import downloads as dl
        events: List[Event] = []
        live = set()
        for app in apps:
            on = dl.app_ready(app)
            name = app["name"] or dl.KINDS[app["kind"]][0]
            reading = status.apps.get(app["id"]) or dl.Reading()
            prefix = f"arr:{app['id']}:"
            if on:
                live.add(prefix)
            self._refused(events, now, prefix + "refused", "downloads", name, reading, on, dl.REFUSED_AFTER,
                          f"Make a new API key in {name} (Settings, General) and save it under Settings, Downloads.")
            data = reading.data if on and reading.ok and arr_alert != "off" else None

            health = [h for h in (data or {}).get("health", [])
                      if h["type"] != "notice" and h["source"] not in dl.QUIET_SOURCES]
            held = [h for h in health
                    if now - status.health_since.get(f"{app['id']}:{h['source']}", now) >= dl.HEALTH_AFTER]
            key = prefix + "health"
            self._mode(key, arr_alert)
            calm = self._calm(key, reading.ok is True and not health, now, dl.CLEAR_AFTER)
            self._hold(
                events, now, key, bool(held), calm, 0,
                fire=lambda held=held: {
                    "kind": "downloads", "host": None,
                    "severity": "crit" if any(h["type"] == "error" for h in held) else "warn",
                    "title": f"{name}: {held[0]['message'][:120] or held[0]['source']}" if len(held) == 1
                             else f"{name}: {len(held)} health warnings",
                    "message": "; ".join(f"{h['message'][:160] or h['source']}" for h in held[:4])
                               + (f"; and {len(held) - 4} more" if len(held) > 4 else "")
                               + f". From {name}'s own health checks, for over {duration(dl.HEALTH_AFTER)}"
                               + (f". {held[0]['wiki']}" if len(held) == 1 and held[0]["wiki"] else "."),
                },
                resolve=lambda alert: (f"{name} is healthy again", ""),
            )

            current = ((data or {}).get("queue") or {}).get("problems", [])
            problems = [p for p in current
                        if now - status.problem_since.get(f"{app['id']}:{p['id']}", now) >= dl.PROBLEM_AFTER]
            key = prefix + "queue"
            self._mode(key, arr_alert)
            calm = self._calm(key, reading.ok is True and not current, now, dl.CLEAR_AFTER)
            self._hold(
                events, now, key, bool(problems), calm, 0,
                fire=lambda problems=problems: {
                    "kind": "downloads", "host": None, "severity": "warn",
                    "title": f"{name}: {len(problems)} download{'s' if len(problems) != 1 else ''} "
                             f"need{'s' if len(problems) == 1 else ''} attention",
                    "message": "; ".join(f"{p['title']}: {p['message'] or p['state']}" for p in problems[:3])
                               + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
                               + f". Waiting over {duration(dl.PROBLEM_AFTER)}; see {name}'s Activity, Queue.",
                },
                resolve=lambda alert: (f"{name}'s queue is clear again", ""),
            )
        # Apps removed or switched off, health and queue alerts switched off, and
        # health alerts from before they were one per app ("arr:<id>:health:<source>")
        # close without a notification.
        def keep(k: str) -> bool:
            if not k.startswith("arr:"):
                return True
            if not any(k.startswith(p) for p in live) or k.count(":") != 2:
                return False
            return not (arr_alert == "off" and k.endswith((":health", ":queue")))
        self._drop(events, now, keep)

        on = status.qbit_on
        q = status.qbit
        data = q.data if on and q.ok else None
        self._refused(events, now, "qbit:refused", "downloads", "qBittorrent", q, on, dl.REFUSED_AFTER,
                      "Check the user name and password (or API key) under Settings, Downloads.")
        stalled = status.stalled(stalled_hours) if data else []
        calm = self._calm("qbit:stalled", q.ok is True and not stalled, now, dl.CLEAR_AFTER)
        self._mode("qbit:stalled", stalled_alert)
        if stalled_alert == "off":
            stalled = []
            self._drop(events, now, lambda k: k != "qbit:stalled")
        self._hold(
            events, now, "qbit:stalled", bool(stalled), not on or (q.ok is True and not stalled and calm), 0,
            fire=lambda: {
                "kind": "downloads", "host": None, "severity": "warn",
                "title": f"qBittorrent: {len(stalled)} download{'s' if len(stalled) != 1 else ''} stalled",
                "message": "; ".join(f"{t['name']} ({round(t['progress'] * 100)}%, "
                                     f"{duration(t['stalled_for'])})" for t in stalled[:3])
                           + (f"; and {len(stalled) - 3} more" if len(stalled) > 3 else "")
                           + ". No seeds or peers: delete and search again in the Arr app.",
            },
            resolve=lambda alert: ("qBittorrent: no stalled downloads", ""),
        )
        errored = data is not None and status.errored_since is not None \
            and now - status.errored_since >= dl.ERRORED_AFTER
        self._hold(
            events, now, "qbit:errored", errored, not on or (q.ok is True and status.errored_since is None), 0,
            fire=lambda: {
                "kind": "downloads", "host": None, "severity": "warn",
                "title": f"qBittorrent: {data['counts']['errored']} torrent"
                         f"{'s' if data['counts']['errored'] != 1 else ''} in error",
                "message": "; ".join(f"{t['name']} ({t['state']})" for t in data["torrents"]
                                     if t["group"] == "errored")[:400]
                           + ". Often missing files or a full disk.",
            },
            resolve=lambda alert: ("qBittorrent: no torrents in error", ""),
        )
        offline = data is not None and status.offline_since is not None \
            and now - status.offline_since >= dl.OFFLINE_AFTER
        self._hold(
            events, now, "qbit:offline", offline, not on or (q.ok is True and status.offline_since is None), 0,
            fire=lambda: {
                "kind": "downloads", "host": None, "severity": "warn",
                "title": "qBittorrent has no connection",
                "message": f"Disconnected for {duration(now - status.offline_since)}. If it runs behind "
                           "a VPN (gluetun), check the VPN container.",
            },
            resolve=lambda alert: ("qBittorrent is connected again", ""),
        )
        if not on:
            self._drop(events, now, lambda k: not k.startswith("qbit:"))
        return events

    def check_forecasts(self, now: float, forecasts: Dict[str, Dict[str, dict]], disk_alerts: dict,
                        warn_days: float, clear_days: float) -> List[Event]:
        """A disk forecast (forecast.py) to be full within `warn_days`. Clears
        once the forecast is past `clear_days` or the disk stops filling. A
        disk whose alerts are switched off gets none."""
        events: List[Event] = []
        seen = set()
        for host, disks in forecasts.items():
            for mount, f in disks.items():
                key = f"diskfill:{host}:{mount}"
                seen.add(key)
                off = (disk_alerts.get(host) or {}).get(mount) == "off"
                days = f.get("days_left")
                filling = f.get("status") == "filling" and days is not None
                self._hold(
                    events, now, key,
                    not off and filling and days < warn_days,
                    off or f.get("status") == "stable" or (filling and days > clear_days), 0,
                    fire=lambda host=host, mount=mount, f=f, days=days: {
                        "kind": "diskfill", "host": host, "severity": "warn",
                        "title": f"{host} {mount} full in about {duration(days * 86400)}",
                        "message": f"Filling at {size(f['rate_per_day'])} a day over the last "
                                   f"{duration(f['based_on_hours'] * 3600)}.",
                    },
                    resolve=lambda alert, host=host, mount=mount, f=f: (
                        f"{host} {mount} no longer filling fast",
                        "Not filling up." if f.get("status") != "filling"
                        else f"Now full in about {duration(f['days_left'] * 86400)}."),
                )
        self._drop(events, now, lambda k: not k.startswith("diskfill:") or k in seen)
        return events

    def check_drives(self, now: float, status, hostnames, down_after: float) -> List[Event]:
        """Drives Scrutiny (scrutiny.py) says are failing, and Scrutiny not
        answering for `down_after` seconds. Not configured clears everything."""
        from scrutiny import match_host   # here, so alerting.py stays importable on its own
        events: List[Event] = []
        on = status.configured
        failing_since = status.failing_since
        self._hold(
            events, now, "scrutiny:api",
            bool(on and failing_since is not None and now - failing_since >= down_after),
            not on or status.ok is True, 0,
            fire=lambda: {"kind": "drive", "host": None, "severity": "warn",
                          "title": "Scrutiny is not answering",
                          "message": f"No drive health for {duration(now - failing_since)}: {status.error}."},
            resolve=lambda alert: ("Scrutiny is answering again", ""),
        )
        seen = set()
        if on and status.ok:
            for drive in status.drives:
                host = match_host(drive["host"], hostnames)
                # Keyed on Scrutiny's own host ID, not the matched node: just
                # after a restart no node has reported yet, and a key that
                # changed then would resolve the alert and fire it again.
                key = f"drive:{drive['host'] or 'scrutiny'}:{drive['id']}"
                seen.add(key)
                where = host or drive["host"] or "a drive"
                name = drive["label"] or (f"/dev/{drive['name']}" if drive["name"] else drive["model"])
                self._hold(
                    events, now, key, drive["failing"], not drive["failing"], 0,
                    fire=lambda drive=drive, host=host, where=where, name=name: {
                        "kind": "drive", "host": host, "severity": "crit",
                        "title": f"{where} {name} is failing",
                        "message": f"{drive['status_text']}. {drive['model']} {drive['serial']}".strip()
                                   + ". Check it in Scrutiny and back it up.",
                    },
                    resolve=lambda alert, where=where, name=name: (f"{where} {name} passes again", ""),
                )
        # While Scrutiny cannot be read, drive alerts stay as they were.
        if not on or status.ok:
            self._drop(events, now, lambda k: not k.startswith("drive:") or k in seen)
        return events

    def check_agent_drives(self, now: float, drives: List[dict]) -> List[Event]:
        """The same from the agents (drives.py, DriveHealth.view), when they
        are the source: failing drives, and warnings under a key of their own
        so that one which then fails alerts again. A drive no longer reported
        keeps its alert."""
        events: List[Event] = []
        seen = set()
        for drive in drives:
            host, name = drive["host"], f"/dev/{drive['name']}"
            key = f"drive:{host}:{drive['id']}"
            why = f"{drive['status_text']}. {drive['model']} {drive['serial']}".strip()
            texts = {key: f"{why}. Back it up and plan to replace it.",
                     f"{key}:warn": f"{why}. Accept it on the Health page to hear only if it gets worse."}
            seen.update(texts)
            failing, warned = drive["status"] == "failed", drive["status"] == "warning"
            if failing:
                events += self.dismiss(now, f"{key}:warn", "it is failing now")
            self._hold(
                events, now, key, failing, not failing and not drive["missing"], 0,
                fire=lambda host=host, name=name, text=texts[key]: {
                    "kind": "drive", "host": host, "severity": "crit", "title": f"{host} {name} is failing",
                    "message": text},
                resolve=lambda alert, host=host, name=name: (f"{host} {name} is no longer failing", ""),
            )
            self._hold(
                events, now, f"{key}:warn", warned, not warned and not drive["missing"], 0,
                fire=lambda host=host, name=name, text=texts[f"{key}:warn"]: {
                    "kind": "drive", "host": host, "severity": "warn", "title": f"{host} {name} shows wear or errors",
                    "message": text},
                resolve=lambda alert, host=host, name=name: (f"{host} {name} has no warnings now", ""),
            )
            # An open alert keeps up with the counters, and with a change of
            # source: Scrutiny's alert for the same drive has the same key.
            for k, tripped in ((key, failing), (f"{key}:warn", warned)):
                if tripped and k in self.active:
                    self.active[k]["message"] = texts[k]
        self._drop(events, now, lambda k: not k.startswith(("drive:", "scrutiny:")) or k in seen)
        return events

    def check_dns(self, now: float, status, fails_before: int, protection_held: float) -> List[Event]:
        """DNS servers (dnscheck.py) that stop answering or give the wrong
        address, and AdGuard servers with protection switched off. Not
        configured clears everything."""
        events: List[Event] = []
        seen = set()
        if status.configured:
            for server in status.servers:
                address, label = server["address"], server["label"]
                key = f"dns:{address}"
                seen.add(key)
                wrong = bool(server["answers"])   # it answered, just not as expected
                self._hold(
                    events, now, key, server["fails"] >= fails_before, server["ok"], 0,
                    fire=lambda server=server, label=label, address=address, wrong=wrong: {
                        "kind": "dns", "host": None, "severity": "crit",
                        "title": (f"DNS on {label} gives the wrong address" if wrong
                                  else f"DNS on {label} is not answering"),
                        "message": f"{address}, asked for {status.name}: {server['error']}. "
                                   f"Failed {server['fails']} checks in a row.",
                    },
                    resolve=lambda alert, label=label: (f"DNS on {label} answers correctly again", ""),
                )
                stats = server.get("stats")
                if stats is not None or f"{key}:protection" in self.active:
                    seen.add(f"{key}:protection")
                    # Unknown (stats unreadable) neither fires nor resolves.
                    off = stats is not None and not stats["protection"]
                    self._hold(
                        events, now, f"{key}:protection", off, stats is not None and stats["protection"],
                        protection_held,
                        fire=lambda label=label: {
                            "kind": "dns", "host": None, "severity": "warn",
                            "title": f"AdGuard on {label} has protection switched off",
                            "message": f"Off for over {duration(protection_held)}: ads and trackers are not "
                                       "being blocked for devices using it.",
                        },
                        resolve=lambda alert, label=label: (f"AdGuard on {label} is protecting again", ""),
                    )
        self._drop(events, now, lambda k: not k.startswith("dns:") or k in seen)
        return events

    def check_certs(self, now: float, status, warn_days: int, crit_days: int) -> List[Event]:
        """Certificates (certcheck.py) within `warn_days` of expiring, and
        hosts whose certificate has expired or does not match the name."""
        events: List[Event] = []
        seen = set()
        if status.configured and status.checked is not None:
            for cert in status.certs:
                key = f"cert:{cert['subject']}"
                seen.add(key)
                days = (cert["not_after"] - now) / 86400
                self._hold(
                    events, now, key, days < warn_days, days >= warn_days, 0,
                    fire=lambda cert=cert, days=days: {
                        "kind": "cert", "host": None, "severity": "crit" if days <= crit_days else "warn",
                        "title": (f"Certificate for {cert['subject']} expires in {days:.0f} days" if days >= 1
                                  else f"Certificate for {cert['subject']} expires within a day"),
                        "message": f"Served for {', '.join(cert['hosts'][:5])}"
                                   + (f" and {len(cert['hosts']) - 5} more" if len(cert['hosts']) > 5 else "")
                                   + f". Issued by {cert['issuer'] or 'an unknown CA'}; check its renewal.",
                    },
                    resolve=lambda alert, cert=cert: (f"Certificate for {cert['subject']} was renewed", ""),
                )
            # Per host: expired or wrong-name certificates. A host that could not
            # be reached this round keeps its alert as it was.
            states = {p["host"]: p for p in status.problems}
            states.update({h: None for c in status.certs for h in c["hosts"]})   # None: a good certificate
            for host, problem in states.items():
                key = f"cert:host:{host}"
                if problem is not None and problem["state"] == "unreachable":
                    if key in self.active:
                        seen.add(key)
                    continue
                seen.add(key)
                bad = problem is not None and problem["state"] in ("expired", "mismatch")
                expired = bad and problem["state"] == "expired"
                self._hold(
                    events, now, key, bad, not bad, 0,
                    fire=lambda host=host, problem=problem, expired=expired: {
                        "kind": "cert", "host": None, "severity": "crit" if expired else "warn",
                        "title": (f"Certificate for {host} has expired" if expired
                                  else f"Certificate for {host} does not match its name"),
                        "message": f"{problem['error']}. Browsers will refuse to open it.",
                    },
                    resolve=lambda alert, host=host: (f"Certificate for {host} is good again", ""),
                )
        if not status.configured or status.checked is not None:
            self._drop(events, now, lambda k: not k.startswith("cert:") or k in seen)
        return events

    def check_tailscale(self, now: float, devices: Dict[str, dict]) -> List[Event]:
        """Tailscale as the agents see it: a node logged out or stopped, keys
        about to expire (any machine on the tailnet, agent or not), and a path
        from the hub to a machine that was direct and now goes through a relay."""
        events: List[Event] = []
        fresh = {h: d["tailscale"] for h, d in devices.items()
                 if isinstance(d.get("tailscale"), dict) and now - d.get("last_seen", 0) <= FRESH_WITHIN}

        for host, ts in fresh.items():
            state = ts.get("state") or "NoState"
            self._hold(
                events, now, f"tailscale:{host}", state != "Running", state == "Running", TS_DOWN_HELD,
                fire=lambda host=host, state=state: {
                    "kind": "tailscale", "host": host, "severity": "warn",
                    "title": f"{host}: Tailscale is {tailscale_state(state)}",
                    "message": "Other machines cannot reach it over the tailnet. "
                               + ("Log it in again with: sudo tailscale up" if state == "NeedsLogin"
                                  else "Check it with: tailscale status"),
                },
                resolve=lambda alert, host=host: (f"{host}: Tailscale is connected again", ""),
            )

        machines = tailnet_machines(fresh)
        seen = set()
        for dns, m in machines.items():
            if str(m.get("os") or "").lower() in TS_PHONES:
                continue   # a phone asks its owner to log in again by itself
            expiry = m.get("key_expiry")
            if not isinstance(expiry, (int, float)):
                expiry = None
            days = (expiry - now) / 86400 if expiry else None
            expired = bool(m.get("expired")) or (days is not None and days <= 0)
            name = m.get("name") or dns.split(".")[0]
            for key in (f"tskey:{dns}", f"tsexpired:{dns}"):
                seen.add(key)
            self._hold(
                events, now, f"tskey:{dns}", days is not None and 0 < days < TS_KEY_WARN_DAYS,
                days is None or days >= TS_KEY_WARN_DAYS, 0,
                fire=lambda name=name, days=days: {
                    "kind": "tailscale", "host": None, "severity": "crit" if days <= 2 else "warn",
                    "title": (f"{name}'s Tailscale key expires in {days:.0f} days" if days >= 1.5
                              else f"{name}'s Tailscale key expires within a day"),
                    "message": "Then it drops off the tailnet until someone logs it in again. Turn off key "
                               "expiry for it in the Tailscale admin console (Machines, its menu, Disable key "
                               "expiry), or renew it with: sudo tailscale up --force-reauth",
                },
                resolve=lambda alert, name=name: (f"{name}'s Tailscale key was renewed", ""),
            )
            self._hold(
                events, now, f"tsexpired:{dns}", expired, not expired, 0,
                fire=lambda name=name: {
                    "kind": "tailscale", "host": None, "severity": "crit",
                    "title": f"{name}'s Tailscale key has expired",
                    "message": "It is off the tailnet until it logs in again: sudo tailscale up --force-reauth",
                },
                resolve=lambda alert, name=name: (f"{name} is back on the tailnet", ""),
            )

        # Paths from the hub (the dashboard's own machine) to each machine.
        hub = tailnet_hub(fresh)
        if hub:
            for dns, link in hub_links(fresh[hub], now).items():
                if link["phone"] or link["state"] not in ("direct", "relayed"):
                    continue   # a phone on mobile data is relayed as a matter of course
                key = f"tsrelay:{dns}"
                seen.add(key)
                if link["state"] == "direct":
                    self.direct_links.add(dns)
                relayed = link["state"] == "relayed" and dns in self.direct_links
                self._hold(
                    events, now, key, relayed, link["state"] == "direct", TS_RELAY_HELD,
                    fire=lambda hub=hub, link=link: {
                        "kind": "tailscale", "host": hub, "severity": "warn",
                        "title": f"{hub} reaches {link['name']} through a Tailscale relay",
                        "message": f"It was reached directly; for {duration(TS_RELAY_HELD)} the traffic has gone "
                                   f"through Tailscale's relay{' in ' + link['relay'] if link['relay'] else ''}, "
                                   "which is slower. Usually a firewall, router or NAT change: run "
                                   f"tailscale netcheck on {link['name']}.",
                    },
                    resolve=lambda alert, hub=hub, link=link: (f"{hub} reaches {link['name']} directly again", ""),
                )

        # A machine no longer on the tailnet, or a link no node reports, takes
        # its alert with it. Nothing is dropped while no node reports Tailscale.
        if fresh:
            self._drop(events, now, lambda k: not k.startswith(("tskey:", "tsexpired:", "tsrelay:")) or k in seen)
        return events

    def check_vpn(self, now: float, devices: Dict[str, dict], down_held: float) -> List[Event]:
        """VPN containers reported by agents (agent.py, "vpn_checks"): traffic
        leaving through the home connection, and a tunnel with no connection."""
        events: List[Event] = []
        seen = set()
        for host, device in list(devices.items()):
            fresh = now - device.get("last_seen", 0) < OFFLINE_AFTER
            checks = device.get("vpn_checks")
            if not isinstance(checks, list):
                continue
            for check in checks:
                if not isinstance(check, dict) or not check.get("container"):
                    continue
                name = str(check["container"])
                base = f"vpn:{host}:{name}"
                seen.update((f"{base}:leak", f"{base}:down"))
                if not fresh:
                    continue   # an offline node raises its own alert; leave these as they are
                vpn_ip, home_ip = check.get("vpn_ip"), check.get("home_ip")
                leaking = bool(vpn_ip and home_ip and vpn_ip == home_ip)
                routed = [str(r) for r in check.get("routed") or []]
                through = ", ".join(routed) if routed else name
                self._hold(
                    events, now, f"{base}:leak", leaking, bool(vpn_ip and home_ip and vpn_ip != home_ip), 0,
                    fire=lambda host=host, name=name, through=through, vpn_ip=vpn_ip: {
                        "kind": "vpn", "host": host, "severity": "crit",
                        "title": f"VPN leak on {host}: {through} using your home connection",
                        "message": f"{name}'s public address ({vpn_ip}) is your home address. "
                                   "Stop the downloads and check the VPN container.",
                    },
                    resolve=lambda alert, host=host, name=name: (f"{name} on {host} is behind the VPN again", ""),
                )
                self._hold(
                    events, now, f"{base}:down", not vpn_ip, bool(vpn_ip), down_held,
                    fire=lambda host=host, name=name, through=through, check=check: {
                        "kind": "vpn", "host": host, "severity": "warn",
                        "title": f"{name} on {host} has no VPN connection",
                        "message": f"{check.get('error') or 'No public address from inside it'}. "
                                   f"Traffic for {through} cannot get out until it reconnects.",
                    },
                    resolve=lambda alert, host=host, name=name: (f"{name} on {host} is connected again", ""),
                )
        self._drop(events, now, lambda k: not k.startswith("vpn:") or k in seen
                   or k.split(":", 2)[1] not in devices)
        return events


def tailscale_state(state: str) -> str:
    return {"NeedsLogin": "logged out", "Stopped": "switched off", "NeedsMachineAuth": "waiting for approval",
            "Starting": "starting", "NoState": "not running"}.get(state, state.lower() or "not running")


def match_node(peer: dict, by_name: Dict[str, str]) -> Optional[str]:
    """The dashboard node a tailnet machine is, by its hostname or MagicDNS name."""
    for name in (peer.get("name"), (peer.get("dns") or "").split(".")[0]):
        if isinstance(name, str) and name.lower() in by_name:
            return by_name[name.lower()]
    return None


def tailnet_hub(reports: Dict[str, dict]) -> Optional[str]:
    """The node the tailnet is measured from: the one whose agent pings (it runs
    on the dashboard's machine; agent.py, WYRMWATCH_TS_PING), or else the node
    named like the machine this server runs on."""
    pinging = sorted(h for h, ts in reports.items() if ts.get("hub"))
    if pinging:
        return pinging[0]
    own = socket.gethostname().split(".")[0].lower()
    return next((h for h in sorted(reports) if h.lower() == own), None)


def hub_links(ts: dict, now: float) -> Dict[str, dict]:
    """The path from the hub to each machine it sees, by MagicDNS name. A recent
    ping says direct (on the LAN or not) or relayed, and how long a round trip
    takes; without one, `tailscale status` knows a path only while traffic flows."""
    pings = {p["dns"]: p for p in ts.get("pings") or []
             if isinstance(p, dict) and now - (p.get("at") or 0) <= TS_PING_FRESH}
    links = {}
    for peer in ts.get("peers") or []:
        dns = peer.get("dns")
        if not isinstance(dns, str) or not dns:
            continue
        ping = pings.get(dns)
        link = {"name": peer.get("name") or dns.split(".")[0], "relay": "", "lan": None, "ms": None,
                "measured": bool(ping), "phone": str(peer.get("os") or "").lower() in TS_PHONES}
        if not peer.get("online"):
            link["state"] = "offline"
        elif ping and ping.get("via") == "direct":
            link.update(state="direct", lan=ping.get("lan"), ms=ping.get("ms"))
        elif ping and ping.get("via") == "relay":
            link.update(state="relayed", relay=ping.get("relay") or "", ms=ping.get("ms"))
        elif ping:
            link.update(state="unreachable", error=ping.get("error") or "no answer")
        elif peer.get("active"):
            link.update(state="direct" if peer.get("direct") else "relayed",
                        relay="" if peer.get("direct") else peer.get("relay") or "")
        else:
            link["state"] = "idle"
        links[dns] = link
    return links


def tailnet_machines(reports: Dict[str, dict]) -> Dict[str, dict]:
    """Every machine on the tailnet, by MagicDNS name, merged from what each
    node reports: a machine's own report wins over how others see it, and it
    is online if anyone sees it so."""
    machines: Dict[str, dict] = {}
    for host, ts in reports.items():
        own = ts.get("self")
        entries = [(own, True)] if isinstance(own, dict) else []
        entries += [(p, False) for p in ts.get("peers") or [] if isinstance(p, dict)]
        for entry, is_self in entries:
            dns = entry.get("dns")
            if not isinstance(dns, str) or not dns:
                continue
            m = machines.setdefault(dns, {"dns": dns, "seen_by": [], "own": False})
            if is_self or not m["own"]:
                for field in ("name", "os", "ips", "key_expiry", "expired"):
                    if field in entry:
                        m[field] = entry[field]
            m["own"] = m["own"] or is_self
            m["online"] = m.get("online", False) or (entry.get("online", False) if not is_self
                                                       else ts.get("state") == "Running")
            if is_self:
                m["node"] = host
            else:
                m["seen_by"].append(host)
    return machines


def build_digest(devices: Dict[str, dict]) -> Optional[str]:
    """One line per node with OS package or container image updates, or None."""
    lines = []
    for host, device in sorted(devices.items()):
        parts = []
        packages = device.get("pending_updates") or 0
        if packages:
            parts.append(f"{packages} OS package{'s' if packages != 1 else ''}")
        images = [c["name"] for c in device.get("docker_containers") or [] if c.get("update") == "available"]
        if images:
            parts.append(f"{len(images)} image{'s' if len(images) != 1 else ''} ({', '.join(images)})")
        if parts:
            lines.append(f"{host}: {', '.join(parts)}")
    return "\n".join(lines) or None


# --- Storage -----------------------------------------------------------------

def create_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS alert_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT,
            kind TEXT,
            host TEXT,
            severity TEXT,
            title TEXT,
            message TEXT,
            started REAL,
            resolved REAL,
            resolved_title TEXT,
            resolved_message TEXT
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_alert_log_started ON alert_log(started)")
    # Acknowledgements and reminders came later: older databases gain the columns.
    existing = {row[1] for row in cursor.execute("PRAGMA table_info(alert_log)")}
    for column, kind in LATER_COLUMNS:
        if column not in existing:
            cursor.execute(f"ALTER TABLE alert_log ADD COLUMN {column} {kind}")


LATER_COLUMNS = (("acked_at", "REAL"), ("acked_by", "TEXT"), ("reminded_at", "REAL"), ("reminders", "INTEGER"))
ALERT_FIELDS = ("id", "key", "kind", "host", "severity", "title", "message",
                "started", "resolved", "resolved_title", "resolved_message",
                *(column for column, _ in LATER_COLUMNS))


def open_alerts(db_path: str) -> List[dict]:
    conn = sqlite3.connect(db_path)
    rows = conn.execute(f"SELECT {', '.join(ALERT_FIELDS)} FROM alert_log WHERE resolved IS NULL").fetchall()
    conn.close()
    return [dict(zip(ALERT_FIELDS, row)) for row in rows]


def recent_alerts(db_path: str, limit: int = 100) -> List[dict]:
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        f"SELECT {', '.join(ALERT_FIELDS)} FROM alert_log ORDER BY started DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(zip(ALERT_FIELDS, row)) for row in rows]


def log_events(db_path: str, events: List[Event], now: float):
    """Record fired alerts and close resolved ones; prunes entries older than 90 days."""
    conn = sqlite3.connect(db_path)
    with conn:
        for kind, alert in events:
            if kind == "fired":
                cur = conn.execute(
                    "INSERT INTO alert_log (key, kind, host, severity, title, message, started) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (alert["key"], alert["kind"], alert.get("host"), alert["severity"],
                     alert["title"], alert["message"], alert["started"]))
                alert["id"] = cur.lastrowid
            elif alert.get("id") is not None:
                conn.execute(
                    "UPDATE alert_log SET resolved = ?, resolved_title = ?, resolved_message = ? WHERE id = ?",
                    (alert["resolved"], alert["resolved_title"], alert["resolved_message"], alert["id"]))
        conn.execute("DELETE FROM alert_log WHERE started < ?", (now - 90 * 86400,))
    conn.close()


def log_ack(db_path: str, alert: dict):
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("UPDATE alert_log SET acked_at = ?, acked_by = ? WHERE id = ?",
                     (alert.get("acked_at"), alert.get("acked_by"), alert["id"]))
    conn.close()


def log_reminders(db_path: str, alerts: List[dict]):
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany("UPDATE alert_log SET reminded_at = ?, reminders = ? WHERE id = ?",
                         [(a["reminded_at"], a["reminders"], a["id"]) for a in alerts if a.get("id") is not None])
    conn.close()


def reminder(alert: dict, now: float) -> Tuple[str, str, str]:
    """(title, message, tone) for a reminder of an open alert."""
    message = f"Still open after {duration(now - alert['started'])}."
    if alert.get("message"):
        message += f" {alert['message']}"
    message += "\nAcknowledge it on the Alerts page to stop these reminders."
    return f"Still: {alert['title']}", message, "crit"


def grouped_reminder(alerts: List[dict], now: float) -> Tuple[str, str, str]:
    """One message for several reminders at once (a power cut takes down a lot)."""
    lines = [f"• {a['title']} ({duration(now - a['started'])})" for a in alerts[:15]]
    if len(alerts) > 15:
        lines.append(f"and {len(alerts) - 15} more")
    lines.append("Acknowledge them on the Alerts page to stop these reminders.")
    return f"Still open: {len(alerts)} critical alerts", "\n".join(lines), "crit"


def log_note(db_path: str, kind: str, host: Optional[str], title: str, message: str, now: float):
    """A notice that does not stay open (the daily summary, a reboot): logged as
    severity "info", resolved when it was sent."""
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute(
            "INSERT INTO alert_log (key, kind, host, severity, title, message, started, resolved) "
            "VALUES (?, ?, ?, 'info', ?, ?, ?, ?)", (kind, kind, host, title, message, now, now))
    conn.close()


def log_digest(db_path: str, message: str, now: float):
    log_note(db_path, "digest", None, "Updates available", message, now)


def rebooted(previous: Optional[dict], report: dict, now: float) -> Optional[dict]:
    """{"uptime", "was_up", "silent"} when this report comes from a machine that
    started again since its last one, else None. Boot times are worked out on
    the server's clock (report time minus uptime), so clock drift cannot fake one."""
    if not previous:
        return None
    up, was_up, last = report.get("uptime"), previous.get("uptime"), previous.get("last_seen")
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (up, was_up, last)):
        return None
    if (now - up) - (last - was_up) < REBOOT_GAP:
        return None
    return {"uptime": up, "was_up": was_up, "silent": now - last}


# --- Notification settings and delivery: ntfy and Telegram --------------------

CHANNELS = ("ntfy", "telegram")
TELEGRAM_API = "https://api.telegram.org"   # tests point this at a stand-in

# A bot token goes into the Bot API's URL path, so nothing else is accepted.
TELEGRAM_TOKEN = re.compile(r"^\d+:[A-Za-z0-9_-]+$")
# A numeric chat ID (negative for groups and channels) or a public @channel.
TELEGRAM_CHAT = re.compile(r"^(-?\d+|@[A-Za-z0-9_]{5,})$")

DEFAULT_SETTINGS = {
    "ntfy": {"url": "", "token": "", "enabled": False},
    "telegram": {"token": "", "chat_id": "", "enabled": False},
    "click_url": "",       # opened when a notification is tapped, e.g. http://192.168.0.107:8000/alerts.html
    "digest_hour": 9,      # local hour for the daily update summary; None turns it off
    "last_digest": "",     # date the summary last went out, so a restart does not repeat it
    "remind_every": 3600,  # seconds before an unacknowledged critical alert is sent again; None: never
    "weekly_day": 6,       # weekday of the weekly report (0 Monday .. 6 Sunday); None turns it off
    "weekly_hour": 18,     # local hour it goes out
    "last_weekly": "",
    "status": {},          # channel -> outcome of its last delivery: {"ok", "at", "error"}
}


def read_settings(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    row = conn.execute("SELECT value FROM settings WHERE key = 'notifications'").fetchone()
    conn.close()
    stored = json.loads(row[0]) if row else {}
    settings = {**DEFAULT_SETTINGS, **stored}
    for channel in CHANNELS:
        settings[channel] = {**DEFAULT_SETTINGS[channel], **(stored.get(channel) or {})}
    status = stored.get("status")
    if isinstance(status, dict) and "ok" in status:
        status = {"ntfy": status}   # before Telegram, "status" was ntfy's alone
    settings["status"] = status or {}
    return settings


def write_settings(db_path: str, settings: dict):
    conn = sqlite3.connect(db_path)
    with conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('notifications', ?)",
                     (json.dumps(settings),))
    conn.close()


def public_settings(settings: dict) -> dict:
    """Settings as the browser may see them: tokens never leave the server."""
    ntfy, telegram = settings["ntfy"], settings["telegram"]
    return {
        "ntfy": {"url": ntfy["url"], "enabled": ntfy["enabled"], "has_token": bool(ntfy["token"])},
        "telegram": {"chat_id": telegram["chat_id"], "enabled": telegram["enabled"],
                     "has_token": bool(telegram["token"])},
        "click_url": settings["click_url"],
        "digest_hour": settings["digest_hour"],
        "remind_every": settings["remind_every"],
        "weekly_day": settings["weekly_day"],
        "weekly_hour": settings["weekly_hour"],
        "status": settings["status"],
    }


def ntfy_publish(url: str, token: str, title: str, message: str, tone: str, click: str = ""):
    """Send one notification. `url` is the topic URL, e.g. http://192.168.0.105:7070/homelab.

    Published as JSON to the server root rather than with headers, so titles
    are not limited to the characters an HTTP header can carry.
    """
    base, _, topic = url.strip().rstrip("/").rpartition("/")
    if "://" not in base or not topic:
        raise ValueError("the ntfy URL must end with the topic, e.g. http://192.168.0.105:7070/homelab")
    body = {"topic": topic, "title": title, "message": message or title,
            "priority": PRIORITY[tone], "tags": TAGS[tone]}
    if click:
        body["click"] = click
    headers = {"Content-Type": "application/json", "User-Agent": "Wyrmwatch"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(base, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except urllib.error.HTTPError as e:
        reason = {401: "ntfy needs an access token for this topic",
                  403: "ntfy refused the access token for this topic",
                  429: "ntfy is rate limiting this server"}.get(e.code, f"ntfy answered {e.code}")
        raise RuntimeError(reason) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"ntfy is unreachable ({e.reason})") from e


EMOJI = {"crit": "🚨", "warn": "⚠️", "resolved": "✅", "digest": "📦", "info": "🔄"}


def _telegram_reason(code: int, description: str) -> str:
    text = description.lower()
    if code in (401, 404):
        return "Telegram rejected the bot token"
    if "chat not found" in text:
        return "Telegram does not know that chat: send your bot a message, then use Find my chat"
    if "blocked by the user" in text:
        return "the bot is blocked in that chat; unblock it in Telegram"
    if code == 409:
        return "the bot has a webhook set, so its messages cannot be read here; enter the chat ID by hand"
    if code == 429:
        return "Telegram is rate limiting this bot"
    return f"Telegram answered {code}: {description}" if description else f"Telegram answered {code}"


def _telegram_call(token: str, method: str, payload: dict, retry: bool = True):
    """Call the Bot API and return its result. Errors never include the
    token, which is part of the URL."""
    if not TELEGRAM_TOKEN.match(token or ""):
        raise ValueError("that does not look like a bot token from @BotFather (digits, a colon, then letters)")
    req = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/{method}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Wyrmwatch"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            answer = json.loads(e.read())
        except ValueError:
            answer = {}
        wait = (answer.get("parameters") or {}).get("retry_after")
        if e.code == 429 and retry and isinstance(wait, int) and wait <= 30:
            # A burst, such as every service going down at once: wait it out once.
            time.sleep(wait)
            return _telegram_call(token, method, payload, retry=False)
        raise RuntimeError(_telegram_reason(e.code, answer.get("description", ""))) from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Telegram is unreachable ({e.reason})") from None
    if not body.get("ok"):
        raise RuntimeError(_telegram_reason(0, body.get("description", "")))
    return body["result"]


def telegram_send(token: str, chat_id: str, title: str, message: str, tone: str, click: str = ""):
    """Send one message: bold title, details, and a link to the dashboard."""
    if not TELEGRAM_CHAT.match(chat_id or ""):
        raise ValueError("the chat ID should be a number such as 123456789 (use Find my chat)")
    lines = [f"{EMOJI[tone]} <b>{html.escape(title)}</b>"]
    if message and message != title:
        lines.append(html.escape(message))
    if click:
        lines.append(f'<a href="{html.escape(click, quote=True)}">Open the dashboard</a>')
    _telegram_call(token, "sendMessage", {
        "chat_id": chat_id,
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        # Resolutions and the daily summary arrive without a sound, like
        # ntfy's low priority for them.
        "disable_notification": tone in ("resolved", "digest"),
        "link_preview_options": {"is_disabled": True},
    })


def telegram_chats(token: str) -> List[dict]:
    """Chats that have recently messaged the bot, most recent first, so the
    chat ID can be picked rather than looked up. Reading does not mark the
    messages as seen."""
    chats: Dict[int, dict] = {}
    for update in _telegram_call(token, "getUpdates", {"limit": 100, "timeout": 0}):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if not chat:
                continue
            name = (chat.get("title")
                    or " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
                    or chat.get("username") or str(chat["id"]))
            chats.pop(chat["id"], None)   # re-inserted below, so the latest sorts last
            chats[chat["id"]] = {"id": str(chat["id"]), "name": name, "type": chat.get("type", "")}
    return list(reversed(chats.values()))


def channel_ready(settings: dict, channel: str) -> bool:
    c = settings[channel]
    if not c["enabled"]:
        return False
    return bool(c["url"]) if channel == "ntfy" else bool(c["token"] and c["chat_id"])


def send(settings: dict, channel: str, title: str, message: str, tone: str):
    c = settings[channel]
    if channel == "ntfy":
        ntfy_publish(c["url"], c["token"], title, message, tone, settings["click_url"])
    else:
        telegram_send(c["token"], c["chat_id"], title, message, tone, settings["click_url"])


def notification_for(kind: str, alert: dict) -> Tuple[str, str, str]:
    """(title, message, tone) for a fired or resolved alert."""
    if kind == "fired":
        return alert["title"], alert["message"], alert["severity"]
    return alert["resolved_title"], alert["resolved_message"], "resolved"


def now_status(ok: bool, error: str = "") -> dict:
    return {"ok": ok, "at": time.time(), "error": error}
