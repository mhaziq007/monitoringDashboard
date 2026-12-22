"""Drive health: what each drive's own SMART counters say, read with smartctl.

Every WYRMWATCH_SMART_HOURS (6 by default), and once at startup, in the
background. The agent only reports the counters; the dashboard decides what
they mean (backend/drives.py). Reading them does not touch the data on a
drive, and one that is spun down is left asleep: its last result is sent
again. Linux and Windows. Needs smartmontools, and root or an administrator.

WYRMWATCH_SMART=off turns it off.
"""

import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time

from envvars import env

SCAN_TIMEOUT = 30
READ_TIMEOUT = 60      # one drive; a dying one can take very long to answer
ASLEEP = 3             # the exit status smartctl is told to use for a sleeping drive
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
MAX_RAW = 10 ** 9      # some makers pack several numbers into one raw value

# SMART attribute id -> the name it is reported under.
ATTRIBUTES = {5: "reallocated", 187: "reported_uncorrectable", 197: "pending", 198: "uncorrectable", 199: "crc"}
# Attributes whose normalised value is the share of an SSD's life left. Ids
# are not enough: 231 is a temperature on some drives.
LIFE_LEFT = ("SSD_Life_Left", "Media_Wearout_Indicator", "Percent_Lifetime_Remain")


def _enabled():
    return (env("SMART", "auto") or "auto").strip().lower() not in ("off", "no", "0", "false")


def _hours():
    try:
        return min(168.0, max(1.0, float(env("SMART_HOURS", "6"))))
    except (TypeError, ValueError):
        return 6.0


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _get(data, *path):
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _wwn(data):
    wwn = data.get("wwn")
    if not isinstance(wwn, dict) or not all(isinstance(wwn.get(k), int) for k in ("naa", "oui", "id")):
        return ""
    return f"0x{wwn['naa']:x}{wwn['oui']:06x}{wwn['id']:09x}"


def _wear(data, attributes):
    """Percent of an SSD's rated life used, or None."""
    for used in (_get(data, "nvme_smart_health_information_log", "percentage_used"),
                 _get(data, "endurance_used", "current_percent"), data.get("scsi_percentage_used_endurance_indicator")):
        if _num(used) is not None:
            return used
    for a in attributes:
        left = _num(a.get("value"))
        if a.get("name") in LIFE_LEFT and left is not None and 1 <= left <= 100:
            return 100 - left
    return None


def parse(data, name, now):
    """One drive from smartctl's JSON, or None if it has no SMART data (a
    USB stick, a virtual disk)."""
    nvme = data.get("nvme_smart_health_information_log")
    attributes = [a for a in _get(data, "ata_smart_attributes", "table") or [] if isinstance(a, dict)]
    passed = _get(data, "smart_status", "passed")
    if not isinstance(nvme, dict) and not attributes and not isinstance(passed, bool):
        return None

    counts = {}
    for a in attributes:
        raw = _num(_get(a, "raw", "value"))
        if a.get("id") in ATTRIBUTES and raw is not None and 0 <= raw < MAX_RAW:
            counts[ATTRIBUTES[a["id"]]] = raw
    if isinstance(nvme, dict):
        for key, field in (("media_errors", "media_errors"), ("critical_warning", "critical_warning"),
                           ("spare", "available_spare"), ("spare_min", "available_spare_threshold")):
            if _num(nvme.get(field)) is not None:
                counts[key] = nvme[field]
    if _num(data.get("scsi_grown_defect_list")) is not None:
        counts["reallocated"] = data["scsi_grown_defect_list"]
    errors = [_num(_get(data, "scsi_error_counter_log", op, "total_uncorrected_errors")) for op in ("read", "write")]
    if any(e is not None for e in errors):
        counts["reported_uncorrectable"] = sum(e or 0 for e in errors)
    wear = _wear(data, attributes)
    if wear is not None:
        counts["wear"] = wear

    return {
        "name": name,
        "model": str(data.get("model_name") or data.get("scsi_model_name") or ""),
        "serial": str(data.get("serial_number") or ""),
        "wwn": _wwn(data),
        "protocol": str(_get(data, "device", "protocol") or ""),
        "capacity": _num(_get(data, "user_capacity", "bytes")) or _num(data.get("nvme_total_capacity")),
        "temp": _num(_get(data, "temperature", "current")),
        "power_on_hours": _num(_get(data, "power_on_time", "hours")),
        "passed": passed if isinstance(passed, bool) else None,
        "counts": counts,
        "checked": now,
    }


def _messages(data):
    return "; ".join(str(m.get("string") or "") for m in _get(data, "smartctl", "messages") or [] if isinstance(m, dict))


def _run(command, timeout):
    """(exit status, parsed JSON). The status is a set of bits, most of which
    describe the drive and not a failure, so it is never an error by itself."""
    res = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                         creationflags=NO_WINDOW)
    try:
        data = json.loads(res.stdout.decode("utf-8", "replace"))
    except ValueError:
        data = {}
    return res.returncode, data if isinstance(data, dict) else {}


def _windows():
    return platform.system() == "Windows"


def _find_smartctl():
    if _windows():
        # Only where its installer puts it. The agent runs as SYSTEM, and a
        # search by name on Windows starts in the current folder.
        for variable in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(variable)
            path = os.path.join(base, "smartmontools", "bin", "smartctl.exe") if base else ""
            if path and os.path.isfile(path):
                return path
        return None
    return shutil.which("smartctl") or shutil.which("smartctl", path="/usr/sbin:/usr/local/sbin:/sbin")


def _privileged():
    try:
        if _windows():
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except (AttributeError, OSError):
        return True      # cannot tell: show smartctl's own message


def _drive_name(path):
    """What the drive is called here: sda, or on Windows Disk 0, its number in
    Disk Management (smartctl's /dev/sda is PhysicalDrive0 there, sdaa is 26)."""
    name = path[len("/dev/"):]
    if _windows():
        letters = re.fullmatch(r"sd([a-z]{1,2})", name)
        if letters:
            number = 0
            for c in letters[1]:
                number = number * 26 + ord(c) - ord("a") + 1
            return f"Disk {number - 1}"
        if re.fullmatch(r"pd\d+", name):
            return f"Disk {int(name[2:])}"
    return name


def _type_hint(device, sys_block="/sys/block"):
    """smartctl's type for a SATA drive. Without one smartctl works it out by
    asking the drive, which can wake it before the check that it is asleep."""
    try:
        with open(os.path.join(sys_block, os.path.basename(device), "device", "vendor")) as f:
            return "sat" if f.read().strip() == "ATA" else None
    except OSError:
        return None


class DriveHealth:
    def __init__(self, enabled=None, hours=None):
        self.enabled = _enabled() if enabled is None else enabled
        self.every = (_hours() if hours is None else hours) * 3600
        self.last = None        # when the last check started
        self.running = False
        self.drives = None      # None until the first check has finished
        self.check = None

    def report(self):
        """The two fields of the agent's report."""
        if not self.enabled:
            return {"drives": None, "drive_check": {"off": True}}
        return {"drives": self.drives, "drive_check": self.check}

    def maybe_start(self, now, is_vm=False):
        if not self.enabled or self.running or platform.system() not in ("Linux", "Windows"):
            return
        if self.last is not None and now - self.last < self.every:
            return
        self.running, self.last = True, now
        threading.Thread(target=self._work, args=(is_vm,), daemon=True).start()

    def _work(self, is_vm):
        try:
            self.collect(is_vm)
        except Exception as e:
            print(f"Drive check failed: {e}")
            self.check = {"at": time.time(), "error": f"the check failed: {e}", "asleep": []}
        finally:
            self.running = False

    def collect(self, is_vm=False):
        smartctl = _find_smartctl()
        if not smartctl:
            # A virtual machine rarely has a drive of its own to read.
            self.check = None if is_vm else {"at": time.time(), "asleep": [],
                                             "error": "smartctl is not installed (package smartmontools)"}
            return
        _, scan = _run([smartctl, "--json", "--scan"], SCAN_TIMEOUT)
        known = {d["name"]: d for d in self.drives or []}
        found, asleep, errors = [], [], []
        for device in scan.get("devices") or []:
            path = device.get("name") if isinstance(device, dict) else None
            if not isinstance(path, str) or not re.fullmatch(r"/dev/[\w/.,:-]+", path):
                continue
            kind = str(device.get("type") or "")
            raid = "," in kind    # "megaraid,3": one path, several drives behind it
            name = _drive_name(path) + (f" [{kind}]" if raid else "")
            # Linux's scan calls every other drive "scsi"; Windows's tells them apart.
            if not raid and kind not in ("nvme", "ata"):
                kind = (kind if kind != "scsi" else None) if _windows() else _type_hint(path)
            command = [smartctl, "--json", "-a"] + (["-d", kind] if kind else [])
            if kind != "nvme":
                command += ["-n", f"standby,{ASLEEP}"]
            try:
                status, data = _run(command + [path], READ_TIMEOUT)
            except subprocess.TimeoutExpired:
                errors.append(f"{name} did not answer within {READ_TIMEOUT} seconds")
                continue
            if status == ASLEEP and kind != "nvme":
                asleep.append(name)
                if name in known:
                    found.append(known[name])
                continue
            drive = parse(data, name, time.time())
            if drive:
                found.append(drive)
            elif status & 2:      # could not be opened, or did not identify itself
                errors.append(f"{name} could not be read" + (f": {_messages(data)[:150]}" if _messages(data) else ""))
        if errors and not _privileged():
            errors = [f"smartctl needs the agent to run as {'an administrator' if _windows() else 'root'}"]
        self.drives = found
        self.check = {"at": time.time(), "error": "; ".join(errors)[:400], "asleep": asleep}
