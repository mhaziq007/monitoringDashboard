"""Drive health from the agents, which read each drive's SMART counters
(agent/smart.py). What the counters mean is decided here.

A drive's own pass/fail is not enough: one with sectors it can no longer read
often still passes it. So a drive is

  failing  when it fails its own test, has pending or uncorrectable sectors,
           or (NVMe) raises a critical warning or runs out of spare blocks;
  warning  when it has moved bad sectors aside, reported errors it could not
           correct, used 90% of its rated life, or its cable errors rose.

"Accept" takes the counters as they are now: the drive then only alerts again
when one goes past what was accepted.

A drive that stops being reported (dead, unplugged, or too slow to answer)
keeps its last verdict, and its alert stays open.

Scrutiny (scrutiny.py) can supply the verdicts instead: it does whenever it is
connected, until the agents are chosen under Settings.
"""

import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

import scrutiny

SOURCES = ("scrutiny", "agents")
MAX_DRIVES = 64            # per node
KEEP_LOG = 365 * 86400
TREND_WINDOW = 30 * 86400
WEAR_WARN, WEAR_OUT = 90, 100

# Counter -> what one of them is called. More than none (or than accepted) is a problem.
FAILING = {"pending": "pending sector", "uncorrectable": "uncorrectable sector"}
WARNING = {"reallocated": "reallocated sector", "reported_uncorrectable": "reported uncorrectable error",
           "media_errors": "media error"}
TRENDS = (*FAILING, *WARNING, "crc")


def create_tables(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS drives (
        hostname TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL, accepted TEXT, crc_base REAL,
        present INTEGER NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
        PRIMARY KEY (hostname, id))""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS drive_log (
        hostname TEXT NOT NULL, id TEXT NOT NULL, timestamp REAL NOT NULL, counts TEXT NOT NULL)""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_drive_log ON drive_log(hostname, id, timestamp)")


# --- Which source is used ---------------------------------------------------------

def _setting(conn, key: str) -> dict:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def read_source(db_path: str) -> dict:
    """{"source": the one in use, "scrutiny": whether Scrutiny is connected}."""
    conn = sqlite3.connect(db_path)
    try:
        chosen = _setting(conn, "drives").get("source")
        connected = scrutiny.ready({**scrutiny.DEFAULT_SETTINGS, **_setting(conn, "scrutiny")})
    finally:
        conn.close()
    return {"source": "scrutiny" if connected and chosen != "agents" else "agents", "scrutiny": connected}


def write_source(db_path: str, source: str):
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('drives', ?)",
                         (json.dumps({"source": source}),))
    finally:
        conn.close()


# --- The verdict --------------------------------------------------------------------

def _plural(n, what: str) -> str:
    return f"{n:g} {what}{'' if n == 1 else 's'}"


def judge(data: dict, accepted: Optional[dict] = None, crc_base: Optional[float] = None) -> dict:
    """{"status": "passed" | "warning" | "failed", "reasons": [...]}."""
    counts, ok = data.get("counts") or {}, accepted or {}

    def over(names: dict) -> List[str]:
        out = []
        for key, what in names.items():
            n, had = counts.get(key) or 0, ok.get(key) or 0
            if n > had:
                out.append(_plural(n, what) + (f", up from the accepted {had:g}" if had else ""))
        return out

    failing, warning = [], []
    if data.get("passed") is False and ok.get("passed") is not False:
        failing.append("fails its own SMART test")
    failing += over(FAILING)
    if int(counts.get("critical_warning") or 0) & ~int(ok.get("critical_warning") or 0):
        failing.append("raises an NVMe critical warning")
    spare, least = counts.get("spare"), counts.get("spare_min")
    if spare is not None and least is not None and spare < least and spare < ok.get("spare", least):
        failing.append(f"{spare:g}% spare blocks left (its limit is {least:g}%)")

    warning += over(WARNING)
    wear, had = counts.get("wear"), ok.get("wear") or 0
    if wear is not None and (wear >= WEAR_WARN > had or wear >= WEAR_OUT > had):
        warning.append(f"{wear:g}% of its rated life used")
    if crc_base is not None and (counts.get("crc") or 0) > crc_base:
        warning.append(f"{_plural(counts['crc'] - crc_base, 'new cable error')} (check its data cable)")
    return {"status": "failed" if failing else "warning" if warning else "passed", "reasons": failing + warning}


def drive_id(data: dict) -> str:
    """The drive itself, whichever /dev name it has today."""
    name = data.get("wwn") or data.get("serial") or f"{data.get('model') or 'drive'}-{data.get('name')}"
    return re.sub(r"[^\w.-]+", "_", name)[:64]


class DriveHealth:
    def __init__(self):
        self.reset()

    def reset(self):
        self.records: Dict[str, Dict[str, dict]] = {}   # host -> drive id -> record
        self.checks: Dict[str, dict] = {}               # host -> the agent's last drive_check
        self.changed = False
        self._log: List[tuple] = []                     # readings not written yet

    # --- Storage ---------------------------------------------------------------

    def load(self, db_path: str):
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT hostname, id, data, accepted, crc_base, present, first_seen, last_seen "
                                "FROM drives").fetchall()
        finally:
            conn.close()
        self.reset()
        for host, key, data, accepted, crc_base, present, first, last in rows:
            self.records.setdefault(host, {})[key] = {
                "data": json.loads(data), "accepted": json.loads(accepted) if accepted else None,
                "crc_base": crc_base, "present": bool(present), "first": first, "last": last}

    def pending_save(self) -> tuple:
        """What to write, taken on the event loop before a thread writes it."""
        rows = [(host, key, json.dumps(r["data"]), json.dumps(r["accepted"]) if r["accepted"] else None,
                 r["crc_base"], int(r["present"]), r["first"], r["last"])
                for host, drives in self.records.items() for key, r in drives.items()]
        log, self._log, self.changed = self._log, [], False
        return rows, log

    @staticmethod
    def save(db_path: str, rows: list, log: list, now: float):
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                conn.execute("DELETE FROM drives")
                conn.executemany("INSERT INTO drives (hostname, id, data, accepted, crc_base, present, first_seen, "
                                 "last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
                conn.executemany("INSERT INTO drive_log (hostname, id, timestamp, counts) VALUES (?, ?, ?, ?)", log)
                conn.execute("DELETE FROM drive_log WHERE timestamp < ?", (now - KEEP_LOG,))
        finally:
            conn.close()

    # --- Reports -----------------------------------------------------------------

    def observe(self, host: str, drives: Optional[list], check: Optional[dict], now: float):
        """One report. An agent repeats its last result until the next check,
        so nearly all of them change nothing. `drives` is None until an agent's
        first check is done, and always from agents older than this."""
        if not check:
            return
        if check.get("off"):       # switched off on that node: nothing to watch
            self.checks[host] = {"off": True}
            if self.records.pop(host, None):
                self.changed = True
            return
        if self.checks.get(host) == check:
            return
        self.checks[host] = check
        if drives is None:
            return
        known, seen = self.records.setdefault(host, {}), set()
        for data in drives[:MAX_DRIVES]:
            key = drive_id(data)
            if key in seen:        # cheap drives sold with the same serial
                key = re.sub(r"[^\w.-]+", "_", f"{key[:40]}-{data['name']}")[:64]
            seen.add(key)
            crc = (data.get("counts") or {}).get("crc")
            record = known.get(key)
            if record is None:
                record = known[key] = {"data": None, "accepted": None, "crc_base": crc, "present": True,
                                       "first": now, "last": now}
            elif record["crc_base"] is None:
                record["crc_base"] = crc
            if record["data"] is None or record["data"].get("checked") != data.get("checked"):
                self._log.append((host, key, now, json.dumps(data.get("counts") or {})))
            record.update(data=data, present=True, last=now)
        asleep = set(check.get("asleep") or [])
        for key, record in known.items():
            if key not in seen:
                record["present"] = record["data"].get("name") in asleep
        self.changed = True

    def forget(self, host: str):
        self.checks.pop(host, None)
        if self.records.pop(host, None):
            self.changed = True

    # --- Changes from the dashboard --------------------------------------------

    def accept(self, host: str, key: str, accepted: bool = True) -> bool:
        """Take the drive's counters as they are now, or go back to judging it
        from zero. False if there is no such drive."""
        record = (self.records.get(host) or {}).get(key)
        if record is None:
            return False
        counts = record["data"].get("counts") or {}
        record["accepted"] = {**counts, "passed": record["data"].get("passed")} if accepted else None
        if accepted:
            record["crc_base"] = counts.get("crc")
        self.changed = True
        return True

    def remove(self, host: str, key: str) -> bool:
        """Stop watching a drive that is gone. One still reported stays."""
        record = (self.records.get(host) or {}).get(key)
        if record is None or record["present"]:
            return False
        del self.records[host][key]
        self.changed = True
        return True

    # --- What is shown ------------------------------------------------------------

    def any(self) -> bool:
        return any(self.records.values()) or any(c.get("error") for c in self.checks.values())

    def view(self, trends: Optional[dict] = None) -> List[dict]:
        """Every drive, problems first: the fields scrutiny.parse gives, and more."""
        out = []
        for host, drives in self.records.items():
            for key, r in drives.items():
                data, verdict = r["data"], judge(r["data"], r["accepted"], r["crc_base"])
                text = "; ".join(verdict["reasons"])
                checked = data.get("checked")
                out.append({
                    "id": key, "name": data.get("name") or "", "label": "", "model": data.get("model") or "",
                    "serial": data.get("serial") or "", "wwn": data.get("wwn") or "", "host": host, "node": host,
                    "protocol": data.get("protocol") or "", "capacity": data.get("capacity"),
                    "status": verdict["status"], "status_text": text[:1].upper() + text[1:] if text else "Passed",
                    "failing": verdict["status"] == "failed", "temp": data.get("temp"),
                    "power_on_hours": data.get("power_on_hours"), "collected": _iso(checked),
                    "counts": data.get("counts") or {}, "missing": not r["present"], "last_seen": r["last"],
                    "accepted": bool(r["accepted"]) and judge(data, None)["status"] != "passed",
                    "rose": (trends or {}).get((host, key)) or {},
                })
        order = {"failed": 0, "warning": 1, "passed": 2}
        out.sort(key=lambda d: (order[d["status"]], d["host"].lower(), d["name"]))
        return out

    def problems(self) -> List[dict]:
        """Nodes whose agent could not check some or all of its drives."""
        return [{"node": host, "error": c["error"]} for host, c in sorted(self.checks.items()) if c.get("error")]

    def status(self) -> dict:
        """The shape of scrutiny.Status.public()."""
        at = [c["at"] for c in self.checks.values() if c.get("at")]
        return {"configured": True, "ok": True, "error": "", "checked": max(at) if at else None}

    def compare(self, other: List[dict]) -> List[dict]:
        """Where Scrutiny (`other`: its drives, each with the node it matched)
        and the agents disagree. Accepted problems still count as problems."""
        theirs = {(d["node"], d["name"]): d for d in other if d.get("node")}
        out = []
        for host, drives in self.records.items():
            for r in drives.values():
                name = r["data"].get("name") or ""
                mine = judge(r["data"], None, r["crc_base"])
                them = theirs.pop((host, name), None)
                if them is None or them["failing"] != (mine["status"] == "failed") or mine["status"] == "warning":
                    out.append({"node": host, "name": name,
                                "scrutiny": them["status_text"] if them else "Not listed",
                                "agent": "; ".join(mine["reasons"]) or "Passed"})
        out += [{"node": node, "name": name, "scrutiny": d["status_text"], "agent": "Not checked"}
                for (node, name), d in theirs.items()]
        return sorted(out, key=lambda d: (d["node"].lower(), d["name"]))


def _iso(when) -> str:
    try:
        return datetime.fromtimestamp(when, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if when else ""
    except (OverflowError, OSError, ValueError):
        return ""


def read_trends(db_path: str, now: Optional[float] = None) -> Dict[tuple, dict]:
    """{(host, id): {counter: how much it rose in the last 30 days}}, from the
    first and the last reading in that time."""
    since = (time.time() if now is None else now) - TREND_WINDOW
    ends = {}
    conn = sqlite3.connect(db_path)
    try:
        for pick in ("MIN", "MAX"):   # SQLite takes `counts` from the row that has the minimum or maximum
            for host, key, counts, _ in conn.execute(
                    f"SELECT hostname, id, counts, {pick}(timestamp) FROM drive_log WHERE timestamp >= ? "
                    "GROUP BY hostname, id", (since,)):
                ends.setdefault((host, key), []).append(json.loads(counts))
    finally:
        conn.close()
    out = {}
    for drive, readings in ends.items():
        first, last = readings[0], readings[-1]
        rose = {k: last[k] - first[k] for k in TRENDS if k in first and k in last and last[k] > first[k]}
        if rose:
            out[drive] = rose
    return out
