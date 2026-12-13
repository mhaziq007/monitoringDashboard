"""What each machine has had: its memory, CPU threads, GPU and mounts,
learned from its reports, so that one going missing is noticed.

A machine that quietly runs on one memory stick, a media disk that did not
mount (Docker then fills the root disk), a GPU gone after a driver update:
none of these trips a threshold, but each machine reported more before.

Learning, with nothing to set up:
  memory   the most it has reported; less than 95% of that is a problem.
           Virtual machines are left out (a balloon driver changes their
           size), unless an expected size is set for them.
  threads  the most logical CPUs it has reported.
  GPU      watched once it has been reported for an hour.
  mounts   each watched once it has been reported for a day, so a USB stick
           plugged in for an afternoon is not.

"Accept" takes the machine as it is now (a stick removed on purpose, a disk
retired). An expected memory size can be set for a machine that was already
short when the dashboard first saw it.
"""

import sqlite3
from typing import Dict, List, Optional

MEM_DROP = 0.05          # less than this share below the reference is a problem
GPU_WATCH_AFTER = 3600   # seconds a GPU must have been reported before it is watched
MOUNT_WATCH_AFTER = 86400
SAVE_EVERY = 600         # seconds between writes of the "last seen" times

GB = 1024 ** 3


def create_tables(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS inventory (
        hostname TEXT NOT NULL, item TEXT NOT NULL, value REAL, label TEXT NOT NULL DEFAULT '',
        expected REAL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
        PRIMARY KEY (hostname, item))""")


def _size(n: float) -> str:
    return f"{n / GB:.1f} GB"


def _mem_total(device: dict) -> Optional[float]:
    total = (device.get("memory") or {}).get("total")
    return float(total) if isinstance(total, (int, float)) and not isinstance(total, bool) and total > 0 else None


def _threads(device: dict) -> Optional[int]:
    n = (device.get("cpu_cores") or {}).get("logical")
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


def _gpu_name(device: dict) -> Optional[str]:
    gpu = device.get("gpu")
    if not isinstance(gpu, dict):
        return None
    return str(gpu.get("name") or "GPU")[:80]


def _mounts(device: dict) -> Dict[str, dict]:
    out = {}
    for disk in device.get("disks") or []:
        mount = disk.get("mount") if isinstance(disk, dict) else None
        if isinstance(mount, str) and mount:
            out[mount[:200]] = disk
    return out


class Inventory:
    def __init__(self):
        self.items: Dict[str, Dict[str, dict]] = {}   # host -> item -> record
        self.changed = False

    # --- Storage ---------------------------------------------------------------

    def load(self, db_path: str):
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute("SELECT hostname, item, value, label, expected, first_seen, last_seen "
                                "FROM inventory").fetchall()
        finally:
            conn.close()
        self.items = {}
        for host, item, value, label, expected, first, last in rows:
            self.items.setdefault(host, {})[item] = {
                "value": value, "label": label, "expected": expected, "first": first, "last": last}
        self.changed = False

    def save(self, db_path: str):
        """Everything, as it is now (a few rows per machine)."""
        conn = sqlite3.connect(db_path)
        try:
            with conn:
                conn.execute("DELETE FROM inventory")
                conn.executemany(
                    "INSERT INTO inventory (hostname, item, value, label, expected, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(host, item, r["value"], r["label"], r["expected"], r["first"], r["last"])
                     for host, items in self.items.items() for item, r in items.items()])
        finally:
            conn.close()
        self.changed = False

    # --- Learning ----------------------------------------------------------------

    def _seen(self, host: str, item: str, now: float, value=None, label: str = "", keep_max: bool = False):
        items = self.items.setdefault(host, {})
        record = items.get(item)
        if record is None:
            items[item] = {"value": value, "label": label, "expected": None, "first": now, "last": now}
            self.changed = True
            return
        record["last"] = now
        if label and record["label"] != label:
            record["label"] = label
            self.changed = True
        if value is not None and (record["value"] is None or (value > record["value"] if keep_max else value != record["value"])):
            record["value"] = value
            self.changed = True

    def observe(self, host: str, device: dict, now: float):
        """Learn from one report."""
        total = _mem_total(device)
        if total:
            self._seen(host, "mem", now, total, keep_max=True)
        threads = _threads(device)
        if threads:
            self._seen(host, "cores", now, float(threads), keep_max=True)
        gpu = _gpu_name(device)
        if gpu:
            self._seen(host, "gpu", now, None, gpu)
        for mount, disk in _mounts(device).items():
            total = disk.get("total")
            self._seen(host, f"mount:{mount}", now,
                       float(total) if isinstance(total, (int, float)) else None, str(disk.get("device") or "")[:120])

    # --- Problems ----------------------------------------------------------------

    def _mem_reference(self, record: dict, device: dict) -> Optional[float]:
        if record.get("expected"):
            return record["expected"]
        return None if device.get("is_vm") else record.get("value")

    def problems(self, host: str, device: dict) -> List[dict]:
        """What this report lacks: [{"item", "title", "message"}]."""
        items = self.items.get(host) or {}
        out = []

        mem = items.get("mem")
        total = _mem_total(device)
        if mem and total:
            ref = self._mem_reference(mem, device)
            if ref and total < ref * (1 - MEM_DROP):
                why = "the size set for it" if mem.get("expected") else "the most it has had"
                out.append({"item": "mem", "what": "memory",
                            "title": f"{host} has {_size(total)} of memory, not {_size(ref)}",
                            "message": f"{_size(ref - total)} less than {why}. A memory stick may have "
                                       f"stopped working, or come loose."})

        cores = items.get("cores")
        threads = _threads(device)
        if cores and threads and cores["value"] and threads < cores["value"]:
            out.append({"item": "cores", "what": "CPU threads",
                        "title": f"{host} has {threads} CPU threads, not {int(cores['value'])}",
                        "message": "Fewer than before. A BIOS reset can switch off SMT/Hyper-Threading."})

        gpu = items.get("gpu")
        if gpu and gpu["last"] - gpu["first"] >= GPU_WATCH_AFTER and not _gpu_name(device):
            out.append({"item": "gpu", "what": gpu["label"] or "GPU",
                        "title": f"{host} lost its GPU ({gpu['label']})",
                        "message": "The agent can no longer read it (nvidia-smi). After a driver "
                                   "update this usually needs a reboot."})

        mounts = _mounts(device)
        if mounts:   # none at all: the agent could not read them this time
            for item, record in items.items():
                if not item.startswith("mount:") or record["last"] - record["first"] < MOUNT_WATCH_AFTER:
                    continue
                mount = item[len("mount:"):]
                if mount not in mounts:
                    size = f" ({_size(record['value'])})" if record.get("value") else ""
                    out.append({"item": item, "what": mount,
                                "title": f"{host} {mount} is not mounted",
                                "message": f"{record['label'] or 'The disk'}{size} is missing. Anything "
                                           f"writing there now fills the disk underneath instead."})
        return out

    # --- Changes from the dashboard ----------------------------------------------

    def accept(self, host: str, item: str, device: Optional[dict], now: float) -> bool:
        """Take the machine as it is now for this item. False if there is no such item."""
        items = self.items.get(host) or {}
        record = items.get(item)
        if record is None:
            return False
        if item == "mem":
            total = _mem_total(device or {})
            if not total:
                return False
            record.update(value=total, expected=None, last=now)
        elif item == "cores":
            threads = _threads(device or {})
            if not threads:
                return False
            record.update(value=float(threads), last=now)
        else:   # a GPU or mount no longer there: stop watching it; seen again, it is learned again
            del items[item]
        self.changed = True
        return True

    def set_expected_memory(self, host: str, gb: Optional[float], now: float):
        record = self.items.setdefault(host, {}).setdefault(
            "mem", {"value": None, "label": "", "expected": None, "first": now, "last": now})
        record["expected"] = gb * GB if gb else None
        self.changed = True

    def forget(self, host: str):
        if self.items.pop(host, None) is not None:
            self.changed = True

    def view(self, host: str, device: Optional[dict]) -> dict:
        """For the node's details: what is watched, and what is wrong."""
        device = device or {}
        items = self.items.get(host) or {}
        mem = items.get("mem") or {}
        cores = items.get("cores") or {}
        gpu = items.get("gpu")
        present = _mounts(device)
        mounts = []
        for item, record in sorted(items.items()):
            if item.startswith("mount:"):
                mount = item[len("mount:"):]
                mounts.append({"mount": mount, "device": record["label"], "size": record["value"],
                               "watched": record["last"] - record["first"] >= MOUNT_WATCH_AFTER,
                               "present": mount in present})
        return {
            "memory": {"current": _mem_total(device), "learned": mem.get("value"),
                       "expected": mem.get("expected"), "reference": self._mem_reference(mem, device) if mem else None,
                       "vm": bool(device.get("is_vm"))},
            "threads": {"current": _threads(device), "learned": int(cores["value"]) if cores.get("value") else None},
            "gpu": None if not gpu else {"name": gpu["label"], "present": bool(_gpu_name(device)),
                                         "watched": gpu["last"] - gpu["first"] >= GPU_WATCH_AFTER},
            "mounts": mounts,
            "problems": [p["item"] for p in self.problems(host, device)],
        }
