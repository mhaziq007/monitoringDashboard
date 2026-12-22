import ctypes
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
import psutil

from backup import Backup
from envvars import env
from smart import DriveHealth
import software_updates
import update_auth

# Configuration. The install script writes these into an environment file
# (/etc/wyrmwatch-agent.env on Linux) so this source file stays identical on
# every node and can be updated with a plain git pull.
SERVER_URL = env("SERVER_URL", "http://192.168.1.106:8000/api/report")
AGENT_KEY = env("AGENT_KEY", "")
INTERVAL = int(env("INTERVAL", "5"))  # Reporting interval in seconds
# yes / no / auto (default). VMs are left out of the dashboard's power and cost
# totals; auto-detection covers local hypervisors and cloud instances alike.
IS_VM_SETTING = env("IS_VM", "auto").strip().lower()
# VPN containers whose traffic must never leave through the home connection:
# "auto" (default) checks every running gluetun container, "off" none, or
# list container names, comma-separated.
VPN_CONTAINERS = env("VPN_CONTAINERS", "auto").strip()
# auto (default) / on / off: ping every machine on the tailnet from this one.
# auto does it only on the machine the dashboard runs on, so the links are all
# measured from one place.
TS_PING_SETTING = env("TS_PING", "auto").strip().lower()

# Prevent console window popping up/stealing focus when spawning subprocesses on Windows
creationflags = 0x08000000 if os.name == 'nt' else 0

class AgentState:
    def __init__(self):
        self.last_net_bytes_sent = None
        self.last_net_bytes_recv = None
        self.last_net_time = None
        self.last_disk_read = None
        self.last_disk_write = None
        self.last_disk_time = None
        self.last_rapl_energy = None
        self.last_rapl_time = None
        self.pending_updates = 0
        self.last_update_check = 0.0
        self.is_vm = False
        self.docker_updates = {}
        self.last_docker_check = 0.0
        # "Check now" from the dashboard: the latest request's id, the request
        # each kind of check last finished for, and the checks running now.
        self.update_request = None
        self.checked_for = {"os": None, "docker": None}
        self.checking = set()
        self.replied = False          # no reply from the dashboard yet
        self.startup_request = None   # the request current when this agent started
        self.energy_meter = None   # WindowsEnergyMeter, or False once PDH has failed
        self.vpn_checks = []       # results of the last VPN leak check (check_vpns)
        self.last_vpn_check = 0.0
        self.vpn_checking = False
        self.ts_pings = []         # tailscale ping to each machine on the tailnet (ping_tailnet)
        self.last_ts_ping = 0.0
        self.ts_pinging = False
        self.container_stats = {}  # container name -> {"cpu", "mem", "mem_limit"} (collect_docker_usage)
        self.oom_kills = []        # [{"name", "at"}] from the last OOM_KEEP seconds
        self.docker_disk = None    # docker system df, every DOCKER_DF_INTERVAL
        self.last_stats = 0.0
        self.last_docker_df = 0.0
        self.docker_root = None
        self.usage_running = False
        self.drive_health = DriveHealth()   # SMART data, every few hours (smart.py)

state = AgentState()

def get_ip():
    """Get the primary local IP address of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Doesn't need to be reachable
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
    except Exception:
        ip = '127.0.0.1'
    finally:
        s.close()
    return ip

def get_cpu_model():
    """Retrieve the marketing name of the CPU."""
    try:
        sys_name = platform.system()
        if sys_name == "Windows":
            import winreg
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            return name.strip()
        elif sys_name == "Linux":
            with open("/proc/cpuinfo", "r") as f:
                for line in f:
                    if "model name" in line:
                        return line.split(":")[1].strip()
        elif sys_name == "Darwin":
            return subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"]).decode().strip()
    except Exception:
        pass
    return platform.processor()

def get_os_info():
    """Retrieve detailed Operating System release and build info."""
    try:
        sys_name = platform.system()
        if sys_name == "Windows":
            release = platform.release()
            version = platform.version()
            return f"Windows {release} (Build {version.split('.')[-1]})"
        elif sys_name == "Linux":
            if os.path.exists("/etc/os-release"):
                with open("/etc/os-release") as f:
                    for line in f:
                        if line.startswith("PRETTY_NAME="):
                            return line.split("=")[1].replace('"', '').strip()
            return f"Linux {platform.release()}"
        elif sys_name == "Darwin":
            return f"macOS {platform.mac_ver()[0]}"
    except Exception:
        pass
    return f"{platform.system()} {platform.release()}"

# Strings that only virtual hardware puts in its DMI (Linux) or WMI (Windows)
# vendor and model fields. OCI tags its instances "OracleCloud.com".
VM_MARKERS = ("kvm", "qemu", "vmware", "virtualbox", "innotek", "xen", "bochs",
              "virtual machine", "amazon ec2", "google compute engine",
              "openstack", "oraclecloud")

def detect_vm():
    """Return what gave this machine away as a virtual machine, or None."""
    sys_name = platform.system()
    try:
        if sys_name == "Linux":
            try:
                # --vm leaves containers out: an agent in a container is
                # usually the only one reporting for that physical machine.
                res = subprocess.run(["systemd-detect-virt", "--vm"], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, timeout=5)
                # Prints "none" and exits non-zero on bare metal.
                return res.stdout.strip() if res.returncode == 0 else None
            except FileNotFoundError:
                pass

            # No systemd (Alpine, some NAS firmware). x86 guests carry the
            # hypervisor CPU flag; ARM ones (OCI Ampere) only show up in DMI.
            with open("/proc/cpuinfo", "r") as f:
                for line in f:
                    if line.startswith("flags") and "hypervisor" in line.split():
                        return "hypervisor"
            dmi = []
            for field in ("sys_vendor", "product_name", "chassis_asset_tag"):
                path = f"/sys/class/dmi/id/{field}"
                if os.path.exists(path):
                    with open(path, "r") as f:
                        dmi.append(f.read().strip())
            text = " ".join(dmi)
            if any(marker in text.lower() for marker in VM_MARKERS):
                return text
        elif sys_name == "Windows":
            # Not HypervisorPresent: that is also true on a physical host
            # running Hyper-V, WSL2 or VBS.
            cmd = ['powershell', '-Command', '$c = Get-CimInstance Win32_ComputerSystem; "$($c.Manufacturer) $($c.Model)"']
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, creationflags=creationflags)
            text = res.stdout.strip()
            if any(marker in text.lower() for marker in VM_MARKERS):
                return text
        elif sys_name == "Darwin":
            res = subprocess.run(["sysctl", "-n", "kern.hv_vmm_present"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True, timeout=5)
            if res.stdout.strip() == "1":
                return "hypervisor"
    except Exception:
        pass
    return None

def resolve_is_vm():
    """Return (is_vm, reason), with WYRMWATCH_IS_VM overriding detection."""
    if IS_VM_SETTING in ("yes", "true", "1", "on"):
        return True, "WYRMWATCH_IS_VM"
    if IS_VM_SETTING in ("no", "false", "0", "off"):
        return False, "WYRMWATCH_IS_VM"
    if IS_VM_SETTING not in ("", "auto"):
        print(f"Ignoring WYRMWATCH_IS_VM={IS_VM_SETTING!r}; expected yes, no or auto.")
    found = detect_vm()
    return found is not None, f"detected: {found}" if found else "detected"

def query_pending_updates():
    """Retrieve the number of pending OS updates."""
    sys_name = platform.system()
    if sys_name == "Windows":
        try:
            # Native COM call to query pending Windows updates
            cmd = ['powershell', '-Command', "(New-Object -ComObject Microsoft.Update.Session).CreateUpdateSearcher().Search(\"IsInstalled=0 and Type='Software' and IsHidden=0\").Updates.Count"]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, creationflags=creationflags)
            if res.returncode == 0 and res.stdout.strip():
                return int(res.stdout.strip().split('\n')[0])
        except Exception:
            pass
    elif sys_name == "Linux":
        try:
            # 1. On Ubuntu/Debian, try update-notifier cache first
            path = "/var/lib/update-notifier/updates-available"
            if os.path.exists(path):
                with open(path, "r") as f:
                    content = f.read()
                match = re.search(r'(\d+)\s+updates?\s+can\s+be\s+applied', content, re.IGNORECASE)
                if match:
                    return int(match.group(1))
            
            # 2. Try the faster apt-check executable on Ubuntu
            apt_check = "/usr/lib/update-notifier/apt-check"
            if os.path.exists(apt_check):
                res = subprocess.run([apt_check], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
                if res.returncode == 0 and res.stderr.strip():
                    parts = res.stderr.strip().split(';')
                    if len(parts) >= 1:
                        return int(parts[0])
        except Exception:
            pass
    return 0

def get_temperature():
    """Retrieve CPU temperature in Celsius (Linux/macOS native, Windows WMI fallback)."""
    try:
        # 1. Try psutil sensors
        if hasattr(psutil, "sensors_temperatures"):
            temps = psutil.sensors_temperatures()
            if temps:
                for key in ['coretemp', 'cpu_thermal', 'cpu-thermal', 'acpitz']:
                    if key in temps and temps[key]:
                        return temps[key][0].current
                for entries in temps.values():
                    if entries and entries[0].current:
                        return entries[0].current

        # 2. Try sysfs on Linux
        if os.path.exists("/sys/class/thermal/thermal_zone0/temp"):
            with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                return float(f.read().strip()) / 1000.0

        # 3. Try WMI LibreHardwareMonitor/OpenHardwareMonitor on Windows
        if platform.system() == "Windows":
            # Query LibreHardwareMonitor
            cmd = ['powershell', '-Command', "Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor | Where-Object { $_.SensorType -eq 'Temperature' -and ($_.Name -like '*CPU Package*' -or $_.Name -like '*CPU Core*') } | Select-Object -ExpandProperty Value"]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2, creationflags=creationflags)
            if res.returncode == 0 and res.stdout.strip():
                return float(res.stdout.strip().split('\n')[0])
            
            # Query OpenHardwareMonitor
            cmd = ['powershell', '-Command', "Get-CimInstance -Namespace root/OpenHardwareMonitor -ClassName Sensor | Where-Object { $_.SensorType -eq 'Temperature' -and ($_.Name -like '*CPU Package*' -or $_.Name -like '*CPU Core*') } | Select-Object -ExpandProperty Value"]
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=2, creationflags=creationflags)
            if res.returncode == 0 and res.stdout.strip():
                return float(res.stdout.strip().split('\n')[0])
    except Exception:
        pass
    return None

# --- NVIDIA GPU: nvidia-smi ---------------------------------------------------------
# The first GPU's figures every report. Fields an older driver does not know
# make nvidia-smi refuse the whole query, so the full list is tried once and the
# basic one used from then on if it is refused. The processes on the GPU, and
# the container each runs in, are read every 15 seconds.

GPU_BASIC = ["name", "utilization.gpu", "utilization.memory", "memory.total", "memory.used",
             "temperature.gpu", "power.draw"]
GPU_EXTRA = ["power.limit", "fan.speed", "clocks.sm", "clocks.max.sm", "clocks.mem", "pstate",
             "utilization.encoder", "utilization.decoder", "driver_version", "clocks_event_reasons.active"]
GPU_PROCESSES_EVERY = 15
# clocks_event_reasons bits worth telling (idle, application clocks, sync boost
# and display clocks are not slowdowns).
GPU_SLOWDOWNS = [(0x4, "power cap"), (0x8, "hardware slowdown"), (0x20, "thermal (driver)"),
                 (0x40, "thermal (hardware)"), (0x80, "power brake")]
_gpu = {"fields": None, "cuda": None, "cuda_at": None, "procs": [], "procs_at": 0, "ids": {}, "ids_at": 0}

def _smi(*args, timeout=3):
    return subprocess.run(["nvidia-smi", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=timeout, creationflags=creationflags)

def _gpu_number(text):
    """A number from nvidia-smi, or None for "[N/A]", "[Not Supported]" and the like."""
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if value == value else None

def parse_gpu_line(line, fields):
    """One --format=csv,noheader,nounits line for `fields`."""
    values = dict(zip(fields, [v.strip() for v in line.split(", ")]))
    if len(values) != len(fields):
        return None
    num = lambda f: _gpu_number(values.get(f))
    gpu = {"name": values["name"], "utilization": num("utilization.gpu"),
           "mem_utilization": num("utilization.memory"),
           "mem_total": num("memory.total") * 1024 * 1024 if num("memory.total") is not None else None,
           "mem_used": num("memory.used") * 1024 * 1024 if num("memory.used") is not None else None,
           "temp": num("temperature.gpu"), "power": num("power.draw")}
    if "power.limit" in values:
        pstate = values.get("pstate", "")
        gpu.update({
            "power_limit": num("power.limit"), "fan": num("fan.speed"), "clock_sm": num("clocks.sm"),
            "clock_sm_max": num("clocks.max.sm"), "clock_mem": num("clocks.mem"),
            "pstate": pstate if re.fullmatch(r"P\d{1,2}", pstate) else None,
            "enc": num("utilization.encoder"), "dec": num("utilization.decoder"),
            "driver": values["driver_version"] if re.fullmatch(r"[\d.]+", values.get("driver_version", ""))
            else None,
        })
        try:
            mask = int(values.get("clocks_event_reasons.active", ""), 16)
            gpu["slowdown"] = [why for bit, why in GPU_SLOWDOWNS if mask & bit]
        except ValueError:
            pass
    return gpu

CUDA_LINE = re.compile(r"CUDA(?: Driver)? Version\s*:\s*([\d.]+)")

def gpu_cuda_version(now):
    """The CUDA version the driver supports: from nvidia-smi's header, else
    its full report (nvidia-smi -q). Read hourly once found; every 5 minutes
    until then, so one slow start does not blank it for an hour."""
    wait = 3600 if _gpu["cuda"] else 300
    if _gpu["cuda_at"] is None or now - _gpu["cuda_at"] >= wait:
        _gpu["cuda_at"] = now
        found = None
        for args in ((), ("-q",)):
            try:
                m = CUDA_LINE.search(_smi(*args, timeout=10).stdout)
            except Exception:
                m = None
            if m:
                found = m.group(1)
                break
        _gpu["cuda"] = found or _gpu["cuda"]
    return _gpu["cuda"]

def container_of(pid):
    """The Docker container ID a process runs in, from its cgroup, or None."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            text = f.read()
    except OSError:
        return None
    m = re.search(r"(?:docker[-/]|containerd[-/]|/)([0-9a-f]{64})", text)
    return m.group(1) if m else None

def parse_gpu_processes(text):
    """--query-compute-apps=pid,process_name,used_memory lines (MiB)."""
    procs = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(", ")]
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        mem = _gpu_number(parts[2])
        procs.append({"pid": int(parts[0]), "name": os.path.basename(parts[1])[:80],
                      "mem": mem * 1024 * 1024 if mem is not None else None})
    return procs

def gpu_processes(now):
    """What runs on the GPU, each with its container when it is in one."""
    if now - _gpu["procs_at"] < GPU_PROCESSES_EVERY:
        return _gpu["procs"]
    _gpu["procs_at"] = now
    try:
        res = _smi("--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits")
        procs = parse_gpu_processes(res.stdout) if res.returncode == 0 else []
    except Exception:
        procs = []
    ids = {p["pid"]: container_of(p["pid"]) for p in procs}
    if any(cid and cid not in _gpu["ids"] for cid in ids.values()) or now - _gpu["ids_at"] > 600:
        _gpu["ids_at"] = now
        try:
            listed = _docker("ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}", timeout=5).stdout
            _gpu["ids"] = dict(line.split("\t", 1) for line in listed.splitlines() if "\t" in line)
        except Exception:
            pass
    for p in procs:
        p["container"] = _gpu["ids"].get(ids[p["pid"]]) if ids[p["pid"]] else None
    _gpu["procs"] = sorted(procs, key=lambda p: -(p["mem"] or 0))[:20]
    return _gpu["procs"]

def get_gpu_status(now=None):
    """The first NVIDIA GPU's usage, memory, temperature, power, clocks, fan,
    encoder and decoder load, slowdowns, driver and the processes on it."""
    now = time.time() if now is None else now
    try:
        for fields in ([_gpu["fields"]] if _gpu["fields"] else [GPU_BASIC + GPU_EXTRA, GPU_BASIC]):
            result = _smi(f"--query-gpu={','.join(fields)}", "--format=csv,noheader,nounits")
            if result.returncode == 0 and result.stdout.strip():
                gpu = parse_gpu_line(result.stdout.strip().splitlines()[0], fields)
                if gpu is None:
                    continue
                _gpu["fields"] = fields
                gpu["cuda"] = gpu_cuda_version(now)
                gpu["processes"] = gpu_processes(now)
                return gpu
    except Exception:
        pass
    return None

def package_watts(readings):
    """Sum the CPU package instances (e.g. rapl_package0_pkg) of the Energy
    Meter Power counter, which reads in milliwatts; None when there are none.
    The per-core instances and _total are left out."""
    pkg = [mw for name, mw in readings.items() if name.lower().endswith("_pkg")]
    return sum(pkg) / 1000.0 if pkg else None


class WindowsEnergyMeter:
    """CPU package power from Windows' Energy Meter counters (RAPL), read
    through the PDH API. The query stays open between reports, so a read
    takes milliseconds; a fresh PowerShell running Get-Counter took longer
    than its timeout allowed, so the reading was lost."""

    PATH = r"\Energy Meter(*)\Power"
    PDH_FMT_DOUBLE = 0x00000200
    PDH_MORE_DATA = 0x800007D2
    VALID = (0, 1)   # PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA

    class _Value(ctypes.Structure):
        class _Union(ctypes.Union):
            _fields_ = [("longValue", ctypes.c_long), ("doubleValue", ctypes.c_double),
                        ("largeValue", ctypes.c_longlong), ("WideStringValue", ctypes.c_wchar_p)]
        _fields_ = [("CStatus", ctypes.c_uint32), ("value", _Union)]

    class _Item(ctypes.Structure):
        pass
    _Item._fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _Value)]

    def __init__(self, pdh=None):
        self.pdh = pdh if pdh is not None else ctypes.windll.pdh
        self.query = ctypes.c_void_p()
        self.counter = ctypes.c_void_p()
        self._check(self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query)), "PdhOpenQueryW")
        # The English name works on Windows in any language.
        self._check(self.pdh.PdhAddEnglishCounterW(self.query, self.PATH, 0, ctypes.byref(self.counter)),
                    "PdhAddEnglishCounterW")
        # A first sample, so the next read has two to work from.
        self.pdh.PdhCollectQueryData(self.query)

    @staticmethod
    def _check(status, call):
        if status & 0xFFFFFFFF:
            raise OSError(f"{call} failed with 0x{status & 0xFFFFFFFF:08X}")

    def read(self):
        self._check(self.pdh.PdhCollectQueryData(self.query), "PdhCollectQueryData")
        size, count = ctypes.c_uint32(0), ctypes.c_uint32(0)
        status = self.pdh.PdhGetFormattedCounterArrayW(
            self.counter, self.PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if status & 0xFFFFFFFF != self.PDH_MORE_DATA:
            self._check(status, "PdhGetFormattedCounterArrayW")
            return None   # no instances
        buffer = (ctypes.c_byte * size.value)()
        self._check(self.pdh.PdhGetFormattedCounterArrayW(
            self.counter, self.PDH_FMT_DOUBLE, ctypes.byref(size), ctypes.byref(count), buffer),
            "PdhGetFormattedCounterArrayW")
        items = ctypes.cast(buffer, ctypes.POINTER(self._Item * count.value)).contents
        return package_watts({item.szName: item.FmtValue.value.doubleValue
                              for item in items if item.FmtValue.CStatus in self.VALID})


def windows_cpu_power():
    """Package power on Windows: through PDH, or PowerShell if PDH cannot be used."""
    if state.energy_meter is None:
        try:
            state.energy_meter = WindowsEnergyMeter()
        except Exception as e:
            print(f"Energy Meter counters unavailable through PDH ({e}); trying PowerShell instead")
            state.energy_meter = False
    if state.energy_meter:
        try:
            return state.energy_meter.read()
        except Exception:
            return None
    try:
        # -NoProfile: loading the user's profile alone could use up the timeout.
        cmd = ['powershell', '-NoProfile', '-Command',
               "(Get-Counter -Counter '\\Energy Meter(*_pkg)\\Power' -ErrorAction SilentlyContinue)"
               ".CounterSamples.CookedValue"]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5,
                             creationflags=creationflags)
        values = [float(v) for v in res.stdout.split()] if res.returncode == 0 else []
        return sum(values) / 1000.0 if values else None
    except Exception:
        return None


def get_cpu_power():
    """Retrieve the real-time CPU package power draw in Watts."""
    sys_name = platform.system()
    if sys_name == "Windows":
        return windows_cpu_power()
    elif sys_name == "Linux":
        # 1. Query Linux RAPL package 0 energy counter (Intel/AMD)
        try:
            path = "/sys/class/powercap/intel-rapl/intel-rapl:0/energy_uj"
            if os.path.exists(path):
                with open(path, "r") as f:
                    energy = float(f.read().strip())
                now = time.time()
                
                if state.last_rapl_energy is None:
                    state.last_rapl_energy = energy
                    state.last_rapl_time = now
                    return None
                    
                dt = now - state.last_rapl_time
                power = 0.0
                if dt > 0:
                    power = (energy - state.last_rapl_energy) / (dt * 1000000.0)
                    
                state.last_rapl_energy = energy
                state.last_rapl_time = now
                
                # Sanity limit check (0 to 500W)
                if 0.0 <= power <= 500.0:
                    return power
        except Exception:
            pass

        # 2. Try sysfs hwmon files (readable without root and supports drivers like fam15h_power, zenpower, coretemp)
        try:
            import glob
            for hwmon_dir in glob.glob("/sys/class/hwmon/hwmon*"):
                name_path = os.path.join(hwmon_dir, "name")
                if os.path.exists(name_path):
                    with open(name_path, "r") as nf:
                        hwmon_name = nf.read().strip().lower()
                    # Skip non-CPU monitors (GPUs, NVME drives, etc.)
                    if any(x in hwmon_name for x in ["gpu", "amdgpu", "nouveau", "nvidia", "nvme"]):
                        continue
                    
                    for power_file in glob.glob(os.path.join(hwmon_dir, "power*_input")):
                        label_path = power_file.replace("_input", "_label")
                        if os.path.exists(label_path):
                            with open(label_path, "r") as lf:
                                label = lf.read().strip().lower()
                            if any(x in label for x in ["pkg", "package", "cpu"]):
                                with open(power_file, "r") as pf:
                                    val = float(pf.read().strip())
                                    return val / 1000000.0
                                    
                        if hwmon_name in ["fam15h_power", "zenpower", "coretemp", "intel_rapl"]:
                            with open(power_file, "r") as pf:
                                val = float(pf.read().strip())
                                if val > 0:
                                    return val / 1000000.0
        except Exception:
            pass
            
    return None

def estimate_cpu_power(cpu_model, cpu_usage):
    """Estimate CPU power draw based on CPU model and usage when no hardware sensors exist."""
    if not cpu_model:
        return None
        
    model = cpu_model.lower()
    
    # AMD GX-412TC SOC (PC Engines APU2)
    # TDP is 6W. Idle draw is ~3.5W, max load is ~6W.
    if "gx-412tc" in model:
        idle_w = 3.5
        max_w = 6.0
        return idle_w + (max_w - idle_w) * (cpu_usage / 100.0)
        
    # AMD R-Series RX-421BD (Merlin Falcon NAS SoC)
    # TDP is configurable 12W - 35W (typically 15W or 35W).
    # Assuming standard 15W mode. Idle is ~6W, max is ~15W.
    if "rx-421bd" in model:
        idle_w = 6.0
        max_w = 15.0
        return idle_w + (max_w - idle_w) * (cpu_usage / 100.0)

    # Other AMD G-Series or GX Embedded CPUs
    if "gx-" in model or "g-series" in model:
        idle_w = 4.0
        max_w = 15.0
        return idle_w + (max_w - idle_w) * (cpu_usage / 100.0)
        
    return None

def get_disk_status():
    """Retrieve status for all local disk partitions."""
    disks = []
    try:
        for part in psutil.disk_partitions(all=False):
            if 'cdrom' in part.opts or part.fstype == '':
                continue
            # Skip virtual file systems and loop devices on Linux
            if os.name != 'nt':
                if part.mountpoint.startswith(('/proc', '/sys', '/dev', '/run', '/boot')):
                    continue
                if 'loop' in part.device or part.device.startswith('/dev/loop'):
                    continue
            
            try:
                usage = psutil.disk_usage(part.mountpoint)
                if usage.total == 0:
                    continue
                disks.append({
                    "device": part.device,
                    "mount": part.mountpoint,
                    "total": usage.total,
                    "used": usage.used,
                    "free": usage.free,
                    "percent": usage.percent
                })
            except PermissionError:
                continue
            except Exception:
                continue
    except Exception:
        pass
    return disks

def get_disk_speeds():
    """Calculate average disk read and write speeds in Bytes/sec."""
    try:
        # Check if disk IO counters is supported on this system
        counters = psutil.disk_io_counters()
        now = time.time()
        
        if state.last_disk_read is None:
            state.last_disk_read = counters.read_bytes
            state.last_disk_write = counters.write_bytes
            state.last_disk_time = now
            return {"read_speed": 0.0, "write_speed": 0.0}
            
        dt = now - state.last_disk_time
        if dt <= 0:
            return {"read_speed": 0.0, "write_speed": 0.0}
            
        read_speed = (counters.read_bytes - state.last_disk_read) / dt
        write_speed = (counters.write_bytes - state.last_disk_write) / dt
        
        state.last_disk_read = counters.read_bytes
        state.last_disk_write = counters.write_bytes
        state.last_disk_time = now
        
        return {
            "read_speed": read_speed,
            "write_speed": write_speed
        }
    except Exception:
        return {"read_speed": 0.0, "write_speed": 0.0}

def get_network_speeds():
    """Calculate average network download and upload speeds in Bytes/sec."""
    try:
        counters = psutil.net_io_counters()
        now = time.time()
        
        if state.last_net_bytes_sent is None:
            state.last_net_bytes_sent = counters.bytes_sent
            state.last_net_bytes_recv = counters.bytes_recv
            state.last_net_time = now
            return {"down_speed": 0.0, "up_speed": 0.0}
            
        dt = now - state.last_net_time
        if dt <= 0:
            return {"down_speed": 0.0, "up_speed": 0.0}
            
        down_speed = (counters.bytes_recv - state.last_net_bytes_recv) / dt
        up_speed = (counters.bytes_sent - state.last_net_bytes_sent) / dt
        
        state.last_net_bytes_sent = counters.bytes_sent
        state.last_net_bytes_recv = counters.bytes_recv
        state.last_net_time = now
        
        return {
            "down_speed": down_speed,
            "up_speed": up_speed
        }
    except Exception:
        return {"down_speed": 0.0, "up_speed": 0.0}

def get_vpn_status():
    """Check for active Tailscale and OpenVPN interfaces."""
    vpns = {
        "tailscale": False,
        "openvpn": False
    }
    try:
        interfaces = psutil.net_if_addrs().keys()
        for iface in interfaces:
            iface_lower = iface.lower()
            
            # Tailscale check
            if "tailscale" in iface_lower or iface_lower.startswith("utun") or iface_lower == "ts0":
                vpns["tailscale"] = True
                
            # OpenVPN check
            if "tun" in iface_lower or "tap" in iface_lower or "openvpn" in iface_lower:
                vpns["openvpn"] = True
    except Exception:
        pass
    return vpns

_HEALTH = re.compile(r"\((healthy|unhealthy|health: starting)\)")
_UP_FOR = re.compile(r"^Up (Less than a second|About a minute|About an hour|(\d+) (second|minute|hour|day|week|month|year)s?)")
_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800,
                 "month": 2592000, "year": 31536000}

def parse_docker_status(status):
    """Health and time up from docker ps's Status column, e.g.
    "Up 3 hours (unhealthy)" -> ("unhealthy", 10800). Either can be None."""
    health = _HEALTH.search(status)
    health = health.group(1).replace("health: ", "") if health else None
    up = _UP_FOR.match(status)
    if not up:
        return health, None
    if up.group(2):
        return health, int(up.group(2)) * _UNIT_SECONDS[up.group(3)]
    return health, {"Less than a second": 0, "About a minute": 60, "About an hour": 3600}[up.group(1)]

def get_docker_containers():
    """Retrieve Docker container list using CLI subprocess call."""
    containers = []
    try:
        result = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.Image}}\t{{.Status}}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3,
            creationflags=creationflags
        )
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.strip().split("\n")
            for line in lines:
                parts = line.split("\t")
                if len(parts) == 4:
                    name, status, image, detail = parts
                    health, uptime = parse_docker_status(detail)
                    container = {"name": name, "state": status.capitalize(), "image": image,
                                 "status": detail, "health": health, "uptime": uptime}
                    # Adds update, update_note and the configured image name,
                    # which docker ps swaps for an ID once the tag has moved.
                    container.update(state.docker_updates.get(name, {}))
                    container.update(state.container_stats.get(name, {}))
                    containers.append(container)
    except Exception:
        pass
    return containers

# --- Docker: each container's CPU and memory, OOM kills, disk use -----------------
# docker stats takes a second or two with many containers, so it runs in the
# background once a minute; docker system df (slower) every half hour.

STATS_INTERVAL = 60
DOCKER_DF_INTERVAL = 1800
OOM_KEEP = 900   # an OOM kill is reported for 15 minutes, so a missed report does not lose it

_SIZE = re.compile(r"^\s*([\d.]+)\s*([kKMGTP]?i?B)\s*$")
_UNITS = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "PB": 1e15,
          "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4, "PiB": 1024 ** 5}

def parse_size(text):
    """Docker's sizes, "123.4MiB" (stats, binary) or "1.2GB" (df, decimal), in bytes."""
    m = _SIZE.match(text or "")
    if not m or m.group(2) not in _UNITS:
        return None
    return round(float(m.group(1)) * _UNITS[m.group(2)])

def parse_stats(text, host_memory):
    """`docker stats --no-stream` lines (name, CPU %, "used / limit"): CPU is
    in percent of one core. A limit is only kept when one is set, i.e. below
    the machine's own memory, which docker shows otherwise."""
    stats = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, cpu, mem = parts
        used, _, limit = mem.partition("/")
        entry = {}
        try:
            entry["cpu"] = round(float(cpu.strip().rstrip("%")), 1)
        except ValueError:
            pass
        used, limit = parse_size(used), parse_size(limit)
        if used is not None:
            entry["mem"] = used
        if limit and host_memory and limit < host_memory * 0.98:
            entry["mem_limit"] = limit
        if entry:
            stats[name.strip()] = entry
    return stats

def parse_df(text):
    """`docker system df --format '{{json .}}'`: count, size and reclaimable per kind."""
    kinds = {"Images": "images", "Containers": "containers", "Local Volumes": "volumes", "Build Cache": "build_cache"}
    out = {}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        kind = kinds.get(row.get("Type"))
        if not kind:
            continue
        def count(field):
            try:
                return int(str(row.get(field, "")).strip())
            except ValueError:
                return None
        out[kind] = {"count": count("TotalCount"), "active": count("Active"),
                     "size": parse_size(row.get("Size")),
                     "reclaimable": parse_size(str(row.get("Reclaimable", "")).split("(")[0])}
    return out

def parse_oom_events(text):
    """`docker events --filter event=oom` lines: container name, then the time."""
    kills = []
    for line in text.splitlines():
        name, _, at = line.partition("\t")
        try:
            kills.append({"name": name.strip()[:200], "at": float(at)})
        except ValueError:
            continue
    return kills

def collect_docker_usage(now):
    host_memory = psutil.virtual_memory().total
    res = _docker("stats", "--no-stream", "--format", "{{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}", timeout=30)
    if res.returncode == 0:
        state.container_stats = parse_stats(res.stdout, host_memory)
    since = int(state.last_stats or now - STATS_INTERVAL)
    res = _docker("events", "--since", str(since), "--until", str(int(now)), "--filter", "event=oom",
                  "--format", "{{.Actor.Attributes.name}}\t{{.Time}}", timeout=15)
    if res.returncode == 0:
        seen = {(k["name"], k["at"]) for k in state.oom_kills}
        fresh = [k for k in parse_oom_events(res.stdout) if (k["name"], k["at"]) not in seen]
        state.oom_kills = [k for k in state.oom_kills + fresh if now - k["at"] < OOM_KEEP]
    else:
        state.oom_kills = [k for k in state.oom_kills if now - k["at"] < OOM_KEEP]
    state.last_stats = now
    if now - state.last_docker_df >= DOCKER_DF_INTERVAL:
        state.last_docker_df = now
        if state.docker_root is None:
            info = _docker("info", "--format", "{{.DockerRootDir}}", timeout=15)
            state.docker_root = info.stdout.strip()[:300] if info.returncode == 0 else ""
        res = _docker("system", "df", "--format", "{{json .}}", timeout=120)
        if res.returncode == 0:
            disk = parse_df(res.stdout)
            if disk:
                state.docker_disk = {**disk, "root": state.docker_root or None, "at": now}

def schedule_docker_usage(now, has_docker):
    if not has_docker or state.usage_running or now - state.last_stats < STATS_INTERVAL:
        return
    state.usage_running = True
    def worker():
        try:
            collect_docker_usage(now)
        except Exception as e:
            print(f"Docker usage check failed: {e}")
            state.last_stats = now
        finally:
            state.usage_running = False
    threading.Thread(target=worker, daemon=True).start()

# --- Tailscale --------------------------------------------------------------------
# `tailscale status --json` reads the local daemon: this machine's state and
# key expiry, and every other machine on the tailnet as this one sees it.

TAILSCALE_INTERVAL = 60
TAILSCALE_PATHS = (r"C:\Program Files\Tailscale\tailscale.exe",
                   "/Applications/Tailscale.app/Contents/MacOS/Tailscale")
_tailscale_cache = {"at": 0.0, "value": None}

def tailscale_binary():
    return shutil.which("tailscale") or next((p for p in TAILSCALE_PATHS if os.path.exists(p)), None)

def parse_ts_time(text):
    """RFC 3339 from Go ("2027-05-01T10:00:00Z", maybe with nanoseconds or an
    offset) to epoch seconds; Go's zero time is None."""
    if not isinstance(text, str) or text.startswith("0001-01-01"):
        return None
    m = re.match(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)$", text)
    if not m:
        return None
    import calendar
    y, mo, d, h, mi, s = (int(g) for g in m.groups()[:6])
    t = calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0))
    if m.group(7) != "Z":
        sign = 1 if m.group(7)[0] == "+" else -1
        t -= sign * (int(m.group(7)[1:3]) * 3600 + int(m.group(7)[4:6]) * 60)
    return float(t)

def _ts_node(n):
    return {
        "name": str(n.get("HostName") or "")[:100],
        "dns": str(n.get("DNSName") or "").rstrip(".")[:200],
        "os": str(n.get("OS") or "")[:20],
        "ips": [str(ip) for ip in (n.get("TailscaleIPs") or [])[:2]],
        "online": bool(n.get("Online")),
        "key_expiry": parse_ts_time(n.get("KeyExpiry")),
        "expired": bool(n.get("Expired")),
    }

def parse_tailscale(data):
    """The parts of `tailscale status --json` the dashboard uses. Mullvad exit
    nodes (they carry a Location) are left out: there can be hundreds."""
    peers = []
    for p in (data.get("Peer") or {}).values():
        if p.get("Location") or p.get("ShareeNode"):
            continue
        node = _ts_node(p)
        node.update(active=bool(p.get("Active")), direct=bool(p.get("CurAddr")),
                    relay=str(p.get("Relay") or "")[:20], last_seen=parse_ts_time(p.get("LastSeen")))
        peers.append(node)
    peers.sort(key=lambda n: n["name"].lower())
    return {"state": str(data.get("BackendState") or "")[:40], "self": _ts_node(data.get("Self") or {}),
            "peers": peers[:100]}

def get_tailscale(now=None):
    """Tailscale as this machine sees it, once a minute; None without Tailscale.
    On the hub, with the latest pings to every other machine."""
    now = time.time() if now is None else now
    value = read_tailscale(now)
    if value and value.get("state") == "Running" and is_ts_hub():
        schedule_ts_pings(now, tailscale_binary(), value.get("peers") or [])
        return {**value, "hub": True, "pings": state.ts_pings}
    return value

def read_tailscale(now):
    if now - _tailscale_cache["at"] < TAILSCALE_INTERVAL:
        return _tailscale_cache["value"]
    _tailscale_cache["at"] = now
    value = None
    binary = tailscale_binary()
    if binary:
        try:
            res = subprocess.run([binary, "status", "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, timeout=8, creationflags=creationflags)
            if res.stdout.strip().startswith("{"):
                value = parse_tailscale(json.loads(res.stdout))
            elif res.returncode != 0:
                # Logged out or stopped: the daemon answers, without a status to read.
                value = {"state": "NoState", "self": None, "peers": [], "error": res.stderr.strip()[:200]}
        except Exception:
            value = None
    _tailscale_cache["value"] = value
    return value

# --- Tailscale paths, measured from the dashboard's machine -------------------------
# `tailscale status` only knows a path while two machines are talking, so most
# links read "idle". `tailscale ping` makes a path and says which it took: a
# direct one (on the LAN or across the internet) or a relay, and how long a
# round trip takes. One machine does it for all, every five minutes.

TS_PING_INTERVAL = 300
TS_PING_COUNT = 5     # tailscale ping stops at the first direct answer; 5 relayed ones means relayed

_ts_hub = {"value": None}

def is_ts_hub():
    """Whether this agent runs on the dashboard's own machine (WYRMWATCH_TS_PING=auto):
    the server address in WYRMWATCH_SERVER_URL is this machine's loopback or one of
    its own interface addresses."""
    if TS_PING_SETTING in ("on", "yes", "true", "1"):
        return True
    if TS_PING_SETTING != "auto":
        return False
    if _ts_hub["value"] is None:
        _ts_hub["value"] = server_is_local(SERVER_URL)
    return _ts_hub["value"]

def server_is_local(url):
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        return False
    try:
        targets = {info[4][0].split("%")[0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    own = {addr.address.split("%")[0] for addrs in psutil.net_if_addrs().values() for addr in addrs
           if addr.family in (socket.AF_INET, socket.AF_INET6)}
    return any(t.startswith("127.") or t == "::1" or t in own for t in targets)

_PONG = re.compile(r"pong from .* via (DERP\((?P<relay>[^)]*)\)|(?P<addr>\S+)) in (?P<ms>[\d.]+)ms")

def parse_ts_ping(text):
    """The last answer `tailscale ping` printed: {"via": "direct"|"relay", ...},
    or None if nothing answered."""
    found = None
    for line in text.splitlines():
        m = _PONG.search(line)
        if m:
            found = m
    if not found:
        return None
    if found.group("relay") is not None:
        return {"via": "relay", "relay": found.group("relay")[:20], "ms": float(found.group("ms"))}
    host = found.group("addr").rsplit(":", 1)[0].strip("[]")
    return {"via": "direct", "lan": on_local_network(host), "ms": float(found.group("ms"))}

# Tailscale's own ranges: an answer from one of these is not "on the LAN".
_TS_NETS = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")

def local_networks():
    """The networks this machine's own interfaces are on, Tailscale's left out."""
    import ipaddress
    nets = []
    for addrs in psutil.net_if_addrs().values():
        for a in addrs:
            if a.family not in (socket.AF_INET, socket.AF_INET6) or not a.netmask:
                continue
            try:
                ip = ipaddress.ip_address(a.address.split("%")[0])
                mask = a.netmask
                net = ipaddress.ip_network(f"{ip}/{mask}", strict=False) if ip.version == 4 \
                    else ipaddress.ip_network(f"{ip}/{bin(int(ipaddress.ip_address(mask))).count('1')}", strict=False)
            except ValueError:
                continue
            if ip.is_loopback or ip.is_link_local or any(ip in ipaddress.ip_network(n) for n in _TS_NETS):
                continue
            nets.append(net)
    return nets

def on_local_network(host, nets=None):
    """Whether an address is on one of this machine's own networks: the same
    LAN, not merely a private address (a VPS has those too, on its own)."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in (local_networks() if nets is None else nets) if net.version == ip.version)

def ping_peer(binary, peer):
    ip = (peer.get("ips") or [None])[0]
    result = {"dns": peer["dns"], "at": time.time()}
    try:
        res = subprocess.run([binary, "ping", "-c", str(TS_PING_COUNT), "--timeout", "3s", ip],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             timeout=TS_PING_COUNT * 3 + 5, creationflags=creationflags)
        answer = parse_ts_ping(res.stdout)
        if answer:
            result.update(answer)
        else:
            last = (res.stdout.strip().splitlines() or ["no answer"])[-1]
            result["error"] = last[:200]
    except subprocess.TimeoutExpired:
        result["error"] = "no answer"
    return result

def schedule_ts_pings(now, binary, peers):
    """In the background, a few at a time, so a slow peer never holds up a report."""
    if state.ts_pinging or now - state.last_ts_ping < TS_PING_INTERVAL:
        return
    targets = [p for p in peers if p.get("online") and p.get("ips") and p.get("dns")]
    if not targets:
        return
    state.ts_pinging, state.last_ts_ping = True, now
    def worker():
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=4) as pool:
                state.ts_pings = list(pool.map(lambda p: ping_peer(binary, p), targets))
        except Exception as e:
            print(f"Tailscale ping failed: {e}")
        finally:
            state.ts_pinging = False
    threading.Thread(target=worker, daemon=True).start()

# --- VPN leak check ---------------------------------------------------------------
# Every VPN_CHECK_INTERVAL the public address seen from inside each VPN
# container is compared with this machine's own. The same means traffic
# routed through the container is leaving through the home connection.
# Cloudflare's trace page answers with the caller's address; asking for it by
# IPv4 literal makes both sides compare IPv4 addresses.
VPN_CHECK_INTERVAL = 300
TRACE_URL = "https://1.1.1.1/cdn-cgi/trace"

def parse_trace(text):
    """{"ip": ..., "loc": ...} from Cloudflare's trace page (key=value lines)."""
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {"ip": fields.get("ip") or None, "loc": fields.get("loc") or None}

def home_public_ip():
    try:
        with urllib.request.urlopen(TRACE_URL, timeout=8) as response:
            return parse_trace(response.read(4096).decode("utf-8", "replace"))["ip"]
    except Exception:
        return None

def _docker(*args, timeout=15):
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, timeout=timeout, creationflags=creationflags)

def vpn_container_names():
    """The running containers to check, by name."""
    if VPN_CONTAINERS.lower() in ("off", "no", "none", ""):
        return []
    if VPN_CONTAINERS.lower() != "auto":
        return [n.strip() for n in VPN_CONTAINERS.split(",") if n.strip()]
    found = _docker("ps", "--format", "{{.Names}}\t{{.Image}}")
    if found.returncode != 0:
        return []
    return [line.split("\t")[0] for line in found.stdout.splitlines()
            if "\t" in line and "gluetun" in line.split("\t")[1].lower()]

def routed_through(container_id):
    """Names of the running containers sharing this container's network
    (network_mode: service:/container:), which the VPN carries."""
    ids = _docker("ps", "-q").stdout.split()
    if not ids:
        return []
    found = _docker("inspect", "--format", "{{.Name}}\t{{.HostConfig.NetworkMode}}", *ids)
    out = []
    for line in found.stdout.splitlines():
        name, _, mode = line.partition("\t")
        if mode == f"container:{container_id}":
            out.append(name.lstrip("/"))
    return sorted(out)

def check_vpn_container(name, home_ip):
    result = {"container": name, "vpn_ip": None, "vpn_loc": None, "home_ip": home_ip,
              "routed": [], "error": None, "checked": time.time()}
    try:
        info = _docker("inspect", "--format", "{{.Id}}\t{{.State.Running}}", name)
        if info.returncode != 0:
            result["error"] = "container not found"
            return result
        container_id, _, running = info.stdout.strip().partition("\t")
        if running != "true":
            result["error"] = "container is not running"
            return result
        result["routed"] = routed_through(container_id)
        # gluetun's image has busybox wget; fall back to curl for other VPN images.
        for command in (["wget", "-qO-", "-T", "8", TRACE_URL], ["curl", "-fsS", "-m", "8", TRACE_URL]):
            answer = _docker("exec", name, *command, timeout=20)
            if answer.returncode == 0 and "ip=" in answer.stdout:
                trace = parse_trace(answer.stdout)
                result["vpn_ip"], result["vpn_loc"] = trace["ip"], trace["loc"]
                break
        else:
            result["error"] = "no public address from inside it (tunnel down?)"
    except subprocess.TimeoutExpired:
        result["error"] = "timed out asking it for its public address"
    except Exception as e:
        result["error"] = str(e)[:200]
    if result["vpn_ip"] and not home_ip:
        result["error"] = "could not read this machine's own public address to compare"
    return result

def check_vpns():
    names = vpn_container_names()
    home_ip = home_public_ip() if names else None
    state.vpn_checks = [check_vpn_container(name, home_ip) for name in names]

def schedule_vpn_check(now, has_docker):
    """In the background, so a slow lookup never holds up a report."""
    if not has_docker or state.vpn_checking or now - state.last_vpn_check < VPN_CHECK_INTERVAL:
        return
    state.vpn_checking, state.last_vpn_check = True, now
    def worker():
        try:
            check_vpns()
        except Exception as e:
            print(f"VPN check failed: {e}")
        finally:
            state.vpn_checking = False
    threading.Thread(target=worker, daemon=True).start()

# --- Failed systemd units ---------------------------------------------------------

UNITS_CHECK_INTERVAL = 60
_units_cache = {"at": 0.0, "units": None}

def parse_failed_units(text):
    """`systemctl list-units --state=failed --plain --no-legend` lines: the unit,
    then LOAD ACTIVE SUB, then the description."""
    units = []
    for line in text.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and "." in parts[0]:
            units.append({"unit": parts[0][:200], "description": (parts[4] if len(parts) > 4 else "")[:200]})
    return units

def get_failed_units(now=None):
    """Failed systemd units, at most once a minute: a list (empty when none
    failed), or None where there is no systemd to ask (Windows, containers)."""
    now = time.time() if now is None else now
    if now - _units_cache["at"] < UNITS_CHECK_INTERVAL:
        return _units_cache["units"]
    _units_cache["at"] = now
    units = None
    if platform.system() == "Linux" and os.path.isdir("/run/systemd/system"):
        try:
            res = subprocess.run(["systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=10)
            if res.returncode == 0:
                units = parse_failed_units(res.stdout)
        except Exception:
            pass
    _units_cache["units"] = units
    return units

# --- Waiting for a restart -----------------------------------------------------------

REBOOT_CHECK_INTERVAL = 60
REBOOT_MARKERS = ("/run/reboot-required", "/var/run/reboot-required")
WINDOWS_REBOOT_KEYS = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired",
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending",
)
_reboot_cache = {"at": 0.0, "value": None}

def read_reboot_marker(markers=REBOOT_MARKERS, debian="/etc/debian_version"):
    """Debian and Ubuntu leave /run/reboot-required (and a .pkgs list beside it)
    after an update that only takes effect after a restart. Other distributions
    do not, so there the answer is None: cannot tell."""
    for marker in markers:
        if os.path.exists(marker):
            packages = []
            try:
                with open(marker + ".pkgs", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        name = line.strip()[:100]
                        if name and name not in packages:
                            packages.append(name)
            except OSError:
                pass
            try:
                since = os.path.getmtime(marker)
            except OSError:
                since = None
            return {"since": since, "packages": packages[:20]}
    return False if os.path.exists(debian) else None

def read_windows_reboot_flag():
    """Windows Update and component servicing each leave a registry key while a
    restart is pending."""
    import winreg
    for path in WINDOWS_REBOOT_KEYS:
        try:
            winreg.CloseKey(winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path))
            return {"since": None, "packages": []}
        except FileNotFoundError:
            continue
    return False

def get_reboot_required(now=None):
    """{"since", "packages"} when the machine waits for a restart to finish an
    update, False when it does not, None when it cannot tell. Once a minute."""
    now = time.time() if now is None else now
    if now - _reboot_cache["at"] < REBOOT_CHECK_INTERVAL:
        return _reboot_cache["value"]
    _reboot_cache["at"] = now
    value = None
    try:
        system = platform.system()
        if system == "Linux":
            value = read_reboot_marker()
        elif system == "Windows":
            value = read_windows_reboot_flag()
    except Exception:
        value = None
    _reboot_cache["value"] = value
    return value

# How often to ask the registries whether each container's image has moved
# on. Manifest HEAD requests do not count against Docker Hub's pull limit.
OS_UPDATE_INTERVAL = 4 * 3600
DOCKER_UPDATE_INTERVAL = 6 * 3600

MANIFEST_TYPES = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects so the caller can follow them with its token."""
    def redirect_request(self, *args, **kwargs):
        return None

_registry_opener = urllib.request.build_opener(_NoRedirect)

def parse_image_ref(ref):
    """Split an image reference into (registry host, repository, tag).

    Follows Docker's rules: without a registry host the image is on Docker
    Hub, where a bare name such as "nextcloud" lives under library/.
    """
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    first, _, rest = name.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, repo = first, rest
    else:
        registry, repo = "docker.io", name
    if registry == "docker.io":
        registry = "registry-1.docker.io"
        if "/" not in repo:
            repo = f"library/{repo}"
    return registry, repo, tag

def _bearer_token(challenge, cache):
    """Fetch an anonymous pull token for a WWW-Authenticate Bearer challenge."""
    if not challenge.lower().startswith("bearer "):
        return None
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.pop("realm", None)
    if not realm:
        return None
    url = f"{realm}?{urllib.parse.urlencode(params)}"
    if url not in cache:
        req = urllib.request.Request(url, headers={"User-Agent": "Wyrmwatch-Agent"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read())
        cache[url] = body.get("token") or body.get("access_token")
    return cache[url]

def registry_digest(ref, tokens):
    """Digest the registry serves for this image's tag right now."""
    registry, repo, tag = parse_image_ref(ref)
    url = f"https://{registry}/v2/{repo}/manifests/{tag}"
    token = None
    for _ in range(5):
        headers = {"Accept": MANIFEST_TYPES, "User-Agent": "Wyrmwatch-Agent"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with _registry_opener.open(req, timeout=10) as resp:
                return resp.headers.get("Docker-Content-Digest")
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                # lscr.io, for one, hands manifest requests over to ghcr.io.
                url = urllib.parse.urljoin(url, e.headers["Location"])
                continue
            if e.code == 401 and token is None:
                token = _bearer_token(e.headers.get("WWW-Authenticate", ""), tokens)
                if token:
                    continue
            raise
    raise RuntimeError("too many redirects")

def _registry_error(err):
    if isinstance(err, urllib.error.HTTPError):
        return {401: "registry needs a login", 403: "registry refused access",
                404: "tag not found on the registry"}.get(err.code, f"registry answered {err.code}")
    if isinstance(err, urllib.error.URLError):
        return f"registry unreachable ({err.reason})"
    return str(err) or type(err).__name__

def check_docker_updates():
    """Compare each container's image with what its registry serves now.

    Returns {container name: {"image", "update", "update_note"}}, where update
    is "available", "current", or None when it cannot be told. Nothing is
    pulled or restarted.
    """
    def docker(*args):
        return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, timeout=60, creationflags=creationflags).stdout

    def repo_digests(image):
        try:
            found = json.loads(docker("image", "inspect", "--format", "{{json .RepoDigests}}", image) or "null")
        except ValueError:
            return set()
        return {d.split("@", 1)[1] for d in found or [] if "@" in d}

    ids = docker("ps", "-aq", "--no-trunc").split()
    if not ids:
        return {}
    # Config.Image is the reference the container was created from; .Image is
    # the image it actually runs, which lags behind after a pull until the
    # container is recreated.
    rows = [line.split("\t") for line in
            docker("inspect", "--format", "{{.Name}}\t{{.Config.Image}}\t{{.Image}}", *ids).splitlines()]

    tokens, latest, results = {}, {}, {}
    for row in rows:
        if len(row) != 3:
            continue
        name, ref, image_id = row[0].lstrip("/"), row[1], row[2]
        result = {"image": ref, "update": None, "update_note": ""}
        results[name] = result
        if "@sha256:" in ref:
            result["update_note"] = "Pinned to a digest"
            continue
        running = repo_digests(image_id)
        if not running:
            result["update_note"] = "Built locally; nothing to compare against"
            continue
        if ref not in latest:
            try:
                latest[ref] = registry_digest(ref, tokens)
            except Exception as e:
                latest[ref] = e
        remote = latest[ref]
        if isinstance(remote, Exception) or not remote:
            result["update_note"] = f"Could not check: {_registry_error(remote) if remote else 'no digest returned'}"
        elif remote in running:
            result["update"] = "current"
        else:
            result["update"] = "available"
            result["update_note"] = ("Newer image already pulled; recreate the container to use it"
                                     if remote in repo_digests(ref) else "Newer image on the registry")
    return results

ARCSTATS = "/proc/spl/kstat/zfs/arcstats"

def zfs_arc_reclaimable():
    """Bytes of ZFS cache (ARC) that would be given back under memory pressure.

    Linux counts the ARC as used memory, so a ZFS NAS looks nearly full when
    most of that is cache. Everything above the ARC's minimum size counts as
    free instead. 0 without ZFS."""
    try:
        with open(ARCSTATS) as f:
            stats = {}
            for line in f:
                parts = line.split()
                if len(parts) == 3 and parts[2].isdigit():
                    stats[parts[0]] = int(parts[2])
    except OSError:
        return 0
    return max(0, stats.get("size", 0) - stats.get("c_min", 0))

def gather_metrics():
    """Gather all detailed system, GPU, storage, VPN, and Docker metrics."""
    hostname = socket.gethostname()
    ip = get_ip()
    os_info = get_os_info()
    cpu_model = get_cpu_model()
    
    # Core counts
    cpu_cores_logical = psutil.cpu_count(logical=True)
    cpu_cores_physical = psutil.cpu_count(logical=False)
    
    # CPU Usage (blocks for 0.5s)
    cpu_usage = psutil.cpu_percent(interval=0.5)
    
    # Virtual Memory, with reclaimable ZFS cache counted as free
    mem = psutil.virtual_memory()
    arc = zfs_arc_reclaimable()
    memory_info = {
        "total": mem.total,
        "used": max(0, mem.used - arc),
        "free": min(mem.total, mem.available + arc)
    }
    
    # Disks (Multiple) and speeds
    disks = get_disk_status()
    disk_speeds = get_disk_speeds()
    
    # Network bandwidth
    network = get_network_speeds()
    
    # Uptime
    uptime = time.time() - psutil.boot_time()
    
    # Temp and power
    temp = get_temperature()
    cpu_power = get_cpu_power()
    if cpu_power is None:
        cpu_power = estimate_cpu_power(cpu_model, cpu_usage)
    
    # GPU (RTX / Nvidia)
    gpu = get_gpu_status()
    
    # VPN
    vpns = get_vpn_status()
    
    # Docker
    docker_containers = get_docker_containers()
    
    schedule_update_checks(time.time(), bool(docker_containers))
    schedule_vpn_check(time.time(), bool(docker_containers) and platform.system() == "Linux")
    schedule_docker_usage(time.time(), bool(docker_containers))
    state.drive_health.maybe_start(time.time(), state.is_vm)

    return {
        "hostname": hostname,
        "ip": ip,
        "os_info": os_info,
        "cpu_model": cpu_model,
        "cpu_cores": {
            "physical": cpu_cores_physical,
            "logical": cpu_cores_logical
        },
        "cpu_usage": cpu_usage,
        "memory": memory_info,
        "disks": disks,
        "disk_speeds": disk_speeds,
        "network": network,
        "uptime": uptime,
        "temp": temp,
        "cpu_power": cpu_power,
        "gpu": gpu,
        "vpns": vpns,
        "docker_containers": docker_containers,
        "vpn_checks": state.vpn_checks,
        "failed_units": get_failed_units(),
        "reboot_required": get_reboot_required(),
        "tailscale": get_tailscale(),
        "oom_kills": list(state.oom_kills),
        "docker_disk": state.docker_disk,
        "pending_updates": state.pending_updates,
        "update_check": update_check_status(bool(docker_containers)),
        **state.drive_health.report(),
        "is_vm": state.is_vm
    }

def schedule_update_checks(now, has_docker):
    """Pending OS updates every 4 hours, container images every 6, each in
    the background; sooner when the dashboard asks (see check_requested)."""
    if now - state.last_update_check >= OS_UPDATE_INTERVAL and start_check("os", run_os_check):
        state.last_update_check = now
    if has_docker and now - state.last_docker_check >= DOCKER_UPDATE_INTERVAL \
            and start_check("docker", run_docker_check):
        state.last_docker_check = now

def update_check_status(has_docker):
    """{"done": the request id once every check this node runs has run since
    it, else null; "running": whether a check is running now}."""
    kinds = ("os", "docker") if has_docker else ("os",)
    request = state.update_request
    done = request is not None and all(state.checked_for[k] == request for k in kinds)
    return {"done": request if done else None, "running": bool(state.checking)}

def run_os_check():
    state.pending_updates = query_pending_updates()

def run_docker_check():
    state.docker_updates = check_docker_updates()

STARTUP = object()   # stands for "the request current at startup" until the first reply

def start_check(kind, run):
    """Run one kind of update check in the background, unless it is running
    already (then it is tried again on the next report). False if not started."""
    if kind in state.checking:
        return False
    state.checking.add(kind)
    # A check started after a request answers it. Those started before the
    # first reply answer whichever request was current then.
    covers = state.update_request if state.replied else STARTUP
    def worker():
        try:
            run()
        except Exception as e:
            print(f"{'OS' if kind == 'os' else 'Docker'} update check failed: {e}")
        finally:
            state.checked_for[kind] = state.startup_request if covers is STARTUP and state.replied else covers
            state.checking.discard(kind)
    threading.Thread(target=worker, daemon=True).start()
    return True

def check_requested(reply):
    """The dashboard asked every node to check for updates now: both checks
    run on the next report (or as soon as one already running finishes)."""
    request = reply.get("check_updates") if isinstance(reply, dict) else None
    if not isinstance(request, (int, float)) or isinstance(request, bool):
        request = None
    if not state.replied:
        # The checks every agent runs at startup answer the request already
        # current, so it is not run again.
        state.replied = True
        state.update_request = state.startup_request = request
        for kind, covered in state.checked_for.items():
            if covered is STARTUP:
                state.checked_for[kind] = request
        return
    if request is None or request == state.update_request:
        return
    state.update_request = request
    state.last_update_check = 0.0
    state.last_docker_check = 0.0

_sign_https_reports = False


def send_metrics(data):
    """POST JSON payload to server with verification key."""
    global _sign_https_reports
    # Last thing before sending: the dashboard compares it with its own clock.
    https = urllib.parse.urlsplit(SERVER_URL).scheme == "https"
    signed = (AGENT_KEY.startswith(update_auth.PREFIX) or update_auth.private_http(SERVER_URL)
              or (https and _sign_https_reports))
    data["software_update"] = software_updates.capabilities(SERVER_URL, signed)
    data["sent_at"] = time.time()
    payload = json.dumps(data).encode("utf-8")
    try:
        if signed:
            body, proof = update_auth.post(SERVER_URL, update_auth.REPORT, AGENT_KEY, payload, 3)
            direct = True
        else:
            req = urllib.request.Request(SERVER_URL, data=payload,
                headers={"Content-Type": "application/json", "X-Agent-Key": AGENT_KEY})
            with urllib.request.urlopen(req, timeout=3) as response:
                body = response.read()
                direct = response.geturl() == SERVER_URL
        try:
            reply = json.loads(body)
            check_requested(reply)
            # A TLS terminator may leave the dashboard seeing only HTTP.
            if direct and https and isinstance(reply, dict) and reply.get("sign_reports") is True:
                _sign_https_reports = True
                return True
            if direct and isinstance(reply, dict) and reply.get("software_update"):
                receipt = update_auth.job_token(AGENT_KEY, proof) if signed else None
                software_updates.dispatch(SERVER_URL, reply["software_update"], receipt)
        except ValueError:
            pass
        return True
    except urllib.error.URLError as e:
        print(f"Failed to connect to dashboard server: {e.reason}")
    except Exception as e:
        print(f"Error sending metrics: {e}")
    return False

def main():
    if not AGENT_KEY:
        print("WYRMWATCH_AGENT_KEY is not set. The server will reject every report.")
        print("Set it in the agent environment file, or re-run the install script.")
        return

    software_updates.revision()
    state.is_vm, reason = resolve_is_vm()

    print(f"Starting Wyrmwatch agent...")
    print(f"Target Server: {SERVER_URL}")
    print(f"Node type: {'virtual machine' if state.is_vm else 'physical'} ({reason})")
    backup = Backup(SERVER_URL)
    if backup.enabled:
        print(f"Dashboard backups: into {backup.directory} each day after {backup.hour}:00, keeping {backup.keep}")
    print(f"Press Ctrl+C to exit.")
    
    while True:
        try:
            start_time = time.time()
            
            # Gather and push
            metrics = gather_metrics()
            success = send_metrics(metrics)
            
            if success:
                print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Metrics sent successfully.")
            backup.maybe_start()
            
            # Account for processing time
            elapsed = time.time() - start_time
            sleep_time = max(0.1, INTERVAL - elapsed)
            time.sleep(sleep_time)
            
        except KeyboardInterrupt:
            print("\nAgent stopped.")
            break
        except Exception as e:
            print(f"Unexpected error: {e}")
            time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
