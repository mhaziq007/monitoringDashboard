import asyncio
import contextlib
import ipaddress
import json
import math
import os
import platform
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional
from fastapi import FastAPI, Request, Header, HTTPException, Depends, status
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

import audit
from envvars import env
import auth
import certcheck
import checkins
import crowdsec
import dnscheck
import drives
import forecast
import geo
import heartbeat
import weekly
import inventory
import alerting
import mutes
import report_shape
import scrutiny
import immich
import downloads
import jellyfin
import backrest
import netalertx
import router
import seerr
import tdarr
import omniroute
import openwebui
import ollama
import speedtest
import navidrome
import explo
import authelia
import statuspage
import apiclient
import sessions as session_store

# WYRMWATCH_DB_PATH points the code at another copy: scripts/restore.sh opens
# a backup with it to prove this version can read it, without serving it.
DB_PATH = env("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.db")
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def read_git_commit() -> str:
    """The checkout's current commit, read from .git without running git
    (the service user may not be the checkout's owner). "" when unknown."""
    git_dir = os.path.join(REPO_ROOT, ".git")
    try:
        with open(os.path.join(git_dir, "HEAD")) as f:
            head = f.read().strip()
        if not head.startswith("ref: "):
            return head   # detached HEAD
        ref = head[5:]
        ref_path = os.path.join(git_dir, ref)
        if os.path.exists(ref_path):
            with open(ref_path) as f:
                return f.read().strip()
        with open(os.path.join(git_dir, "packed-refs")) as f:
            for line in f:
                if line.rstrip().endswith(" " + ref):
                    return line.split()[0]
    except OSError:
        pass
    return ""

# The code this process started with. A `git pull` without a restart moves
# the checkout (and so the pages it serves) ahead of it.
RUNNING_COMMIT = read_git_commit()

# No /docs, /redoc or /openapi.json: a public map of every endpoint helps
# nobody but someone probing the server. docs/API_REFERENCE.md has the API.
@contextlib.asynccontextmanager
async def lifespan(_app):
    await startup_event()
    yield
    await shutdown_event()


app = FastAPI(title="Wyrmwatch API", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)

# The pages are served from this same origin, so no CORS: other websites'
# scripts get no readable answer from this API.

MAX_BODY = 2 * 1024 * 1024   # far above any agent report; bounds what an anonymous caller can make us buffer

SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    # Scripts only from this server's own files: no inline <script>, no
    # onclick= attributes, no eval. A slip in escaping somewhere cannot then
    # run anything. Inline styles stay allowed (the pages set widths and
    # colours that way); fonts and icons come from Google Fonts and cdnjs.
    (b"content-security-policy",
     b"default-src 'self'; script-src 'self'; "
     b"style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
     b"font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
     b"img-src 'self' data: blob:; connect-src 'self'; "
     b"frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'"),
]


class HardeningMiddleware:
    """Security headers on every response, and a cap on request bodies.

    Plain ASGI rather than @app.middleware("http"), which buffers responses
    and so would break the event stream.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        length = dict(scope["headers"]).get(b"content-length", b"")
        if length.isdigit() and int(length) > MAX_BODY:
            response = PlainTextResponse("Request body too large", status_code=413)
            return await response(scope, receive, send)

        received = 0

        async def capped_receive():
            # Covers chunked bodies, which carry no Content-Length.
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY:
                    return {"type": "http.disconnect"}
            return message

        # API answers hold lab details and keys: kept out of every cache. Pages
        # and scripts are revalidated on each load (a cheap 304 when nothing
        # changed), so a browser never runs stale modules after an update.
        cache = b"no-store" if scope["path"].startswith("/api/") else b"no-cache"

        async def with_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name.lower() == b"cache-control" for name, _ in headers):
                    headers.append((b"cache-control", cache))
                message["headers"] = headers + SECURITY_HEADERS
            await send(message)

        await self.app(scope, capped_receive, with_headers)


app.add_middleware(HardeningMiddleware)

# Failed sign-ins per client address and per username (auth.LoginLimiter).
login_limiter = auth.LoginLimiter()


def client_ip(request: Request) -> str:
    """The caller's address. Behind a reverse proxy this is only the real
    client when uvicorn trusts that proxy's X-Forwarded-For (it trusts
    127.0.0.1 by default; see --forwarded-allow-ips in DEPLOYMENT_GUIDE.md)."""
    return request.client.host if request.client else ""


def too_many_attempts(wait: int) -> HTTPException:
    minutes = math.ceil(wait / 60)
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Too many failed attempts. Try again in {minutes} minute{'s' if minutes != 1 else ''}.",
        headers={"Retry-After": str(wait)},
    )

# Where addresses are, from a geolocation database on this server (geo.py).
locator = geo.Locator()

def with_locations(rows: List[dict], field: str = "ip") -> List[dict]:
    """Each row gains "location": "London, GB", or "" when unknown."""
    return [{**row, "location": locator.label(row.get(field) or "")} for row in rows]

# --- Audit log (audit.py) -------------------------------------------------------

# A lockout is refused again on every attempt; it is logged once per address
# and username a window, and notified once a window whoever it is.
lockouts_logged = audit.Cooldown(auth.LoginLimiter().window)
lockout_notice = audit.Cooldown(auth.LoginLimiter().window)
_background: set = set()   # notification tasks, kept so they are not garbage-collected

def _in_background(coro):
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)

async def audit_event(request: Request, event: str, username: Optional[str] = None,
                      actor: Optional[str] = None, detail: str = "") -> bool:
    """Record one audit row; never lets a logging failure break the request.
    Returns audit.record's answer (a sign-in from a new address)."""
    try:
        return await asyncio.to_thread(
            audit.record, DB_PATH, event, time.time(), ip=client_ip(request),
            user_agent=request.headers.get("user-agent", ""), username=username,
            actor=actor, detail=detail)
    except Exception as e:
        print(f"Could not write the audit log: {e}")
        return False

async def audit_lockout(request: Request, username: str, wait: int, step: str = ""):
    ip = client_ip(request)
    if not lockouts_logged.ready(f"{ip}|{(username or '').strip().lower()}", time.time()):
        return
    minutes = math.ceil(wait / 60)
    await audit_event(request, "login_locked", username=username,
                      detail=f"{step + ': ' if step else ''}refused for {minutes} min")
    if lockout_notice.ready("all", time.time()):
        _in_background(deliver(
            "Sign-in lockout",
            f"Too many failed attempts for \"{audit._clip(username, 40)}\" from {ip or 'an unknown address'}. "
            f"Further attempts are refused for {minutes} min. See the Security page.",
            "warn"))

def _browser(user_agent: str) -> str:
    """A short name for a User-Agent, for notifications."""
    ua = user_agent or ""
    for name, mark in (("Edge", "Edg/"), ("Firefox", "Firefox/"), ("Chrome", "Chrome/"),
                       ("Safari", "Safari/"), ("curl", "curl/"), ("Python", "python")):
        if mark.lower() in ua.lower():
            browser = name
            break
    else:
        browser = "an unknown client"
    for name, mark in (("Android", "Android"), ("iOS", "iPhone"), ("iOS", "iPad"), ("Windows", "Windows"),
                       ("macOS", "Mac OS X"), ("Linux", "Linux")):
        if mark in ua:
            return f"{browser} on {name}"
    return browser

# In-memory store for device metrics
# Key: hostname, Value: device metrics dict
devices: Dict[str, dict] = {}
device_persist_lock = asyncio.Lock()

# In-memory store for the last 6 hours of samples: lab power plus fleet load
power_history: List[dict] = []

# Fleet load recorded beside the power total. These arrived after power_log
# existed, so older databases gain the columns on startup; their earlier rows
# read as NULL, which the charts draw as a gap.
FLEET_COLUMNS = ("cpu", "mem", "net_down", "net_up")
# A node's GPU in its own history: load %, VRAM in use %, temperature. Empty without one.
GPU_COLUMNS = ("gpu", "vram", "gpu_temp")
MAX_POWER_HISTORY = 360  # 6 hours of 1-minute intervals

# Services monitoring list
services_list: List[dict] = []

def init_db():
    """Create the SQLite history and auth tables and indexes if not exists."""
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        # Power log table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS power_log (
                timestamp REAL,
                power REAL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_power_log_timestamp ON power_log(timestamp)")
        # Every service probe (one row per service every 30 s), for uptime.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS service_log (
                name TEXT,
                timestamp REAL,
                online INTEGER,
                latency REAL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_service_log_time ON service_log(timestamp)")

        # Each online node's own load, one row a minute, for its history charts.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS node_log (
                hostname TEXT,
                timestamp REAL,
                cpu REAL,
                mem REAL,
                net_down REAL,
                net_up REAL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_node_log_host_time ON node_log(hostname, timestamp)")

        # Server-side alert history (alerting.py).
        alerting.create_tables(cursor)
        checkins.create_tables(cursor)
        audit.create_tables(cursor)
        crowdsec.create_tables(cursor)
        authelia.create_tables(cursor)
        forecast.create_tables(cursor)
        inventory.create_tables(cursor)
        drives.create_tables(cursor)

        existing = {row[1] for row in cursor.execute("PRAGMA table_info(power_log)")}
        for column in FLEET_COLUMNS:
            if column not in existing:
                cursor.execute(f"ALTER TABLE power_log ADD COLUMN {column} REAL")
        existing = {row[1] for row in cursor.execute("PRAGMA table_info(node_log)")}
        for column in GPU_COLUMNS:
            if column not in existing:
                cursor.execute(f"ALTER TABLE node_log ADD COLUMN {column} REAL")

        # Last report of every node. Without it a restart forgot any node that
        # was offline at the time, and blanked the rest until they reported.
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS devices (
                hostname TEXT PRIMARY KEY,
                data TEXT
            )
        """)
        
        # Users table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                username TEXT PRIMARY KEY,
                password_hash TEXT,
                salt TEXT,
                created_at REAL
            )
        """)
        
        user_columns = {row[1] for row in cursor.execute("PRAGMA table_info(users)")}
        if "role" not in user_columns:
            # Accounts from before roles were all admins.
            cursor.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")

        # Sessions table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                username TEXT,
                expires_at REAL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)")
        session_store.migrate(cursor)

        # Settings table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # Sessions used to be stored as the raw token; now only its hash is
        # (auth.session_key). Hash the old rows once, so nobody is signed out.
        if not cursor.execute("SELECT 1 FROM settings WHERE key = 'sessions_hashed'").fetchone():
            rows = cursor.execute("SELECT token FROM sessions").fetchall()
            cursor.executemany("UPDATE sessions SET token = ? WHERE token = ?",
                               [(auth.session_key(t), t) for (t,) in rows])
            cursor.execute("INSERT INTO settings (key, value) VALUES ('sessions_hashed', '1')")

        # Generate agent key if not exists
        cursor.execute("SELECT value FROM settings WHERE key = 'agent_auth_key'")
        row = cursor.fetchone()
        if not row:
            # Generate a 32-character secure random agent key
            new_key = secrets.token_hex(16)
            cursor.execute("INSERT INTO settings (key, value) VALUES ('agent_auth_key', ?)", (new_key,))
            
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error initializing database: {e}")

def get_agent_auth_key() -> str:
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM settings WHERE key = 'agent_auth_key'")
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else ""
    except Exception:
        return ""

def verify_session_token(token: str) -> Optional[str]:
    """Verifies a session token. Returns username if valid, otherwise None."""
    return verify_session_key(auth.session_key(token)) if token else None

def verify_session_key(key: str) -> Optional[str]:
    """The username of a live session, by its stored key (auth.session_key)."""
    if not key:
        return None
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        current_time = time.time()
        cursor.execute("SELECT username FROM sessions WHERE token = ? AND expires_at > ?",
                       (key, current_time))
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None

def bearer_token(authorization: Optional[str]) -> str:
    return authorization[7:] if authorization and authorization.startswith("Bearer ") else ""

def get_current_user(request: Request, authorization: str = Header(None)) -> str:
    token = bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid authentication credentials"
        )
    username = verify_session_token(token)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has expired or is invalid"
        )
    try:
        session_store.touch(DB_PATH, auth.session_key(token), client_ip(request),
                            request.headers.get("user-agent", ""), time.time())
    except Exception as e:
        print(f"Could not note session use: {e}")
    return username

# Roles. An admin can do everything. A viewer sees the dashboard (nodes,
# services, alerts, history) but changes nothing and is shown no secret: no
# agent or backup key, no notification settings, no check-in tokens and no
# database download. Made for scripts and agents that only read.
ROLES = ("admin", "viewer")

def user_role(username: str) -> Optional[str]:
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT role FROM users WHERE username = ?", (username,)).fetchone()
        conn.close()
        return row[0] if row else None
    except Exception:
        return None

def require_admin(current_user: str = Depends(get_current_user)) -> str:
    """For anything that changes a setting or shows a secret."""
    if user_role(current_user) != "admin":
        raise HTTPException(status_code=403, detail="This account is read-only")
    return current_user

async def confirm_password(request: Request, username: str, password, step: str = "") -> None:
    """Check the signed-in user's password again before a sensitive step,
    against the same limits as signing in. `step` names it in the audit log."""
    if not isinstance(password, str) or not password:
        raise HTTPException(status_code=400, detail="Enter your current password")
    ip = client_ip(request)
    wait = login_limiter.begin(ip, username, time.time())
    if wait:
        await audit_lockout(request, username, wait, step)
        raise too_many_attempts(wait)
    if await asyncio.to_thread(_check_password, username, password) is None:
        await audit_event(request, "password_check_failed", username=username, detail=step)
        # 403, not 401: the session is fine, and 401 would bounce the page to sign-in.
        raise HTTPException(status_code=403, detail="Your current password is wrong")
    login_limiter.succeeded(ip, username)

def load_power_history_from_db():
    """Load the last 6 hours of power history from SQLite on startup."""
    global power_history
    if not os.path.exists(DB_PATH):
        return
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        six_hours_ago = time.time() - 21600
        cursor.execute(f"SELECT timestamp, power, {', '.join(FLEET_COLUMNS)} FROM power_log "
                       "WHERE timestamp >= ? ORDER BY timestamp ASC", (six_hours_ago,))
        rows = cursor.fetchall()
        power_history = [{"time": r[0], "power": r[1], **dict(zip(FLEET_COLUMNS, r[2:]))} for r in rows]
        conn.close()
    except Exception as e:
        print(f"Error loading power history: {e}")

def load_devices_from_db():
    """Restore every known node; each shows offline until it reports again."""
    try:
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("SELECT hostname, data FROM devices").fetchall()
        conn.close()
        for hostname, data in rows:
            device = json.loads(data)
            # Saved before reports were checked on arrival, a node could hold anything.
            if not report_shape.valid_hostname(hostname) or not isinstance(device, dict):
                continue
            device = report_shape.clean(device)
            device["latency"] = None
            devices[hostname] = device
    except Exception as e:
        print(f"Error loading devices: {e}")

def device_rows() -> List[tuple]:
    """Serialise the registry on the event loop, before a thread writes it."""
    return [(name, json.dumps(info)) for name, info in list(devices.items())]

def save_devices_to_db(rows: List[tuple]):
    """Replace the stored registry, so forgotten nodes drop out of it too."""
    try:
        conn = sqlite3.connect(DB_PATH)
        with conn:
            conn.execute("DELETE FROM devices")
            conn.executemany("INSERT INTO devices (hostname, data) VALUES (?, ?)", rows)
        conn.close()
    except Exception as e:
        print(f"Error saving devices: {e}")

async def persist_devices_snapshot():
    """Persist one consistent snapshot; serialize full-table writes."""
    async with device_persist_lock:
        await asyncio.to_thread(save_devices_to_db, device_rows())

def load_services_config(backend_dir: Optional[str] = None):
    """Load services to monitor from services.local.json when it exists, else
    services.json. The local file is git-ignored: it holds this server's own
    URLs (domain names, tailnet hosts) that should not be published, and it
    keeps the checkout clean so scripts/update.sh can pull."""
    global services_list
    backend_dir = backend_dir or os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(backend_dir, "services.local.json")
    if not os.path.exists(config_path):
        config_path = os.path.join(backend_dir, "services.json")
    if os.path.exists(config_path):
        try:
            with open(config_path, "r") as f:
                services_list = json.load(f)
                # Initialize status keys
                for s in services_list:
                    s["online"] = False
                    s["latency"] = 0.0
        except Exception as e:
            print(f"Error reading {os.path.basename(config_path)}: {e}")

def get_sanitized_services() -> List[dict]:
    """Return services list with URLs stripped out for security."""
    return [
        {
            "name": s["name"],
            "icon": s["icon"],
            "category": s.get("category", "General"),
            "online": s.get("online", False),
            "latency": s.get("latency", 0.0)
        }
        for s in services_list
    ]

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect already proves the service is up. Following it only adds a
    second request, often for a full app shell, to the measured latency."""
    def redirect_request(self, *args, **kwargs):
        return None

_service_opener = urllib.request.build_opener(_NoRedirect)

# Firing every check at once piled them onto the same host and queued them
# behind the default thread pool, which reported 5 ms services as ~1 s.
_service_check_slots = asyncio.Semaphore(4)

async def ping_service(service: dict):
    """Check if an HTTP service is online internally (APU backend side) and record response time."""
    url = service.get("url")
    if not url:
        return

    def run() -> float:
        # Timed inside the worker so waiting for a free thread is not counted.
        start = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": "Wyrmwatch-Monitor"})
        try:
            with _service_opener.open(req, timeout=2.0) as response:
                response.read(1)
        except urllib.error.HTTPError:
            pass  # Any HTTP status, including 3xx and 401, means it answered.
        return (time.time() - start) * 1000.0

    try:
        async with _service_check_slots:
            latency = await asyncio.to_thread(run)
        service["online"] = True
        service["latency"] = round(latency, 1)
    except Exception:
        service["online"] = False
        service["latency"] = 0.0

# Active SSE listener queues
listeners: List[asyncio.Queue] = []

# Offline threshold in seconds
OFFLINE_THRESHOLD = 15

def get_device_status(device_info: dict, current_time: float) -> dict:
    """Helper to enrich device info with live online/offline status."""
    info = device_info.copy()
    last_seen = info.get("last_seen", 0)
    info["online"] = (current_time - last_seen) < OFFLINE_THRESHOLD
    # Seconds since the last report, by this server's clock. Browsers anchor it
    # to their own clock rather than comparing last_seen across two clocks.
    info["age"] = max(0.0, current_time - last_seen)
    return info

async def broadcast(event_type: str, data: dict):
    """Broadcast an event to all connected SSE clients."""
    payload = f"event: {event_type}\ndata: {json.dumps(data)}\n\n"
    for queue in list(listeners):
        try:
            await queue.put(payload)
        except Exception:
            pass

async def ping_host(ip: str) -> float:
    """Ping a host and return round-trip latency in ms, or None if unreachable."""
    try:
        is_win = platform.system() == "Windows"
        # 1 packet, 1 second timeout (Linux -W, Windows -w 1000)
        cmd = ["ping", "-n", "1", "-w", "1000", ip] if is_win else ["ping", "-c", "1", "-W", "1", ip]
        
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        
        if proc.returncode == 0:
            output = stdout.decode(errors='ignore')
            # Look for "time=Xms" or "time=X.Y ms"
            match = re.search(r'time[=<]([\d\.]+)\s*ms', output, re.IGNORECASE)
            if match:
                return float(match.group(1))
            match = re.search(r'time=([\d\.]+)', output, re.IGNORECASE)
            if match:
                return float(match.group(1))
    except Exception:
        pass
    return None

async def ping_background_loop():
    """Background task to periodically ping registered nodes and update latency."""
    while True:
        try:
            for hostname in list(devices.keys()):
                device = devices.get(hostname)
                if not device:
                    continue
                # Check if device is active before pinging
                is_active = (time.time() - device.get("last_seen", 0)) < OFFLINE_THRESHOLD
                latency = None
                if is_active and device.get("ip"):
                    latency = await ping_host(device["ip"])

                # A report may have replaced this device's dict while the ping
                # was awaited. Updating the stale copy lost the latency and
                # broadcast an older snapshot with last_seen moving backwards.
                current = devices.get(hostname)
                if current is None:
                    continue
                current["latency"] = latency

                # Broadcast latency update
                await broadcast("metrics", get_device_status(current, time.time()))
        except Exception as e:
            print(f"Error in ping loop: {e}")
        # Sleep for 10 seconds before next ping sweep
        await asyncio.sleep(10.0)

def gpu_load(device: dict) -> tuple:
    """(load %, VRAM in use %, temperature) of a node's GPU, Nones without one."""
    gpu = device.get("gpu") if isinstance(device.get("gpu"), dict) else {}
    num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    used, total = num(gpu.get("mem_used")), num(gpu.get("mem_total"))
    return (num(gpu.get("utilization")), 100.0 * used / total if used is not None and total else None,
            num(gpu.get("temp")))

def fleet_load(active: List[dict]) -> dict:
    """Average CPU, share of memory in use and total network throughput.

    VMs count here: unlike power, their load is their own. frontend/js/devices.js
    computes the live headline values the same way.
    """
    cpus = [d["cpu_usage"] for d in active if isinstance(d.get("cpu_usage"), (int, float))]
    mems = [d["memory"] for d in active if isinstance(d.get("memory"), dict) and d["memory"].get("total")]
    nets = [d["network"] for d in active if isinstance(d.get("network"), dict)]
    return {
        "cpu": sum(cpus) / len(cpus) if cpus else None,
        # Used over total rather than a mean of percentages, so a small box at
        # 90% does not outweigh a 64 GB one at 10%.
        "mem": 100.0 * sum(m.get("used") or 0 for m in mems) / sum(m["total"] for m in mems) if mems else None,
        "net_down": sum(n.get("down_speed") or 0 for n in nets) if nets else None,
        "net_up": sum(n.get("up_speed") or 0 for n in nets) if nets else None,
    }

async def record_power_history_loop():
    """Background task to periodically record lab power and fleet load."""
    while True:
        # Sleep first: sampling at startup, before any agent had reported,
        # wrote a 0 W point into the history on every restart.
        await asyncio.sleep(60.0)
        try:
            current_time = time.time()
            total_power = 0.0
            active = [d for d in list(devices.values())
                      if (current_time - d.get("last_seen", 0)) < OFFLINE_THRESHOLD]
            for device in active:
                # A VM's draw is either already in its host's reading or, for
                # a cloud instance, not on this lab's bill at all.
                if not device.get("is_vm"):
                    cpu_p = device.get("cpu_power")
                    gpu_info = device.get("gpu")
                    gpu_p = gpu_info.get("power") if gpu_info else None
                    
                    device_power = 0.0
                    if isinstance(cpu_p, (int, float)):
                        device_power += cpu_p
                    if isinstance(gpu_p, (int, float)):
                        device_power += gpu_p
                    total_power += device_power
            
            load = fleet_load(active)
            # A fleet of one gives a node's own figures.
            node_rows = [(d.get("hostname"), current_time, *(fleet_load([d])[c] for c in FLEET_COLUMNS), *gpu_load(d))
                         for d in active]
            power_history.append({
                "time": current_time,
                "power": total_power,
                **load
            })
            
            if len(power_history) > MAX_POWER_HISTORY:
                power_history.pop(0)
                
            # Persistent DB insert & prune (Non-blocking background thread)
            def db_write():
                try:
                    conn = sqlite3.connect(DB_PATH)
                    cursor = conn.cursor()
                    cursor.execute(
                        f"INSERT INTO power_log (timestamp, power, {', '.join(FLEET_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?)",
                        (current_time, total_power, *(load[c] for c in FLEET_COLUMNS)))
                    
                    cursor.executemany(
                        f"INSERT INTO node_log (hostname, timestamp, {', '.join(FLEET_COLUMNS + GPU_COLUMNS)}) "
                        f"VALUES ({', '.join('?' * (2 + len(FLEET_COLUMNS + GPU_COLUMNS)))})",
                        node_rows)

                    # Delete values older than 30 days (30 * 24 * 3600 seconds)
                    limit_time = current_time - (30 * 24 * 3600)
                    cursor.execute("DELETE FROM power_log WHERE timestamp < ?", (limit_time,))
                    cursor.execute("DELETE FROM node_log WHERE timestamp < ?", (limit_time,))
                    conn.commit()
                    conn.close()
                except Exception as db_err:
                    print(f"Error writing power to db: {db_err}")
            
            await asyncio.to_thread(db_write)
            await persist_devices_snapshot()
        except Exception as e:
            print(f"Error in power history loop: {e}")

def record_service_checks(rows: List[tuple], prune_before: float = None):
    """Store one round of probes, and drop rounds older than 30 days when asked."""
    try:
        conn = sqlite3.connect(DB_PATH)
        with conn:
            conn.executemany("INSERT INTO service_log (name, timestamp, online, latency) VALUES (?, ?, ?, ?)", rows)
            if prune_before is not None:
                conn.execute("DELETE FROM service_log WHERE timestamp < ?", (prune_before,))
        conn.close()
    except Exception as e:
        print(f"Error writing service checks: {e}")

async def check_services_loop():
    """Background task to query services status every 30 seconds."""
    last_prune = 0.0
    while True:
        try:
            tasks = [ping_service(s) for s in services_list]
            if tasks:
                await asyncio.gather(*tasks)
                now = time.time()
                rows = [(s["name"], now, int(s.get("online", False)), s.get("latency") or None)
                        for s in services_list]
                # Pruning scans the table, so once an hour is plenty.
                prune = now - 30 * 86400 if now - last_prune > 3600 else None
                if prune is not None:
                    last_prune = now
                await asyncio.to_thread(record_service_checks, rows, prune)
                await refresh_mutes()
                await handle_alert_events(alert_engine.check_services(now, services_list))
            
            sanitized = get_sanitized_services()
            await broadcast("services", sanitized)
        except Exception as e:
            print(f"Error in services loop: {e}")
        await asyncio.sleep(30.0)

# --- Server-side alerts (rules in alerting.py) -------------------------------

alert_engine = alerting.AlertEngine(started_at=time.time())
_notification_settings_lock = asyncio.Lock()

node_mutes: Dict[str, dict] = {}   # hostname -> mute (see mutes.py), loaded at startup

async def save_mutes():
    await asyncio.to_thread(mutes.write, DB_PATH, dict(node_mutes))
    await broadcast("mutes", mutes.public(node_mutes))

async def refresh_mutes():
    """End mutes that are over, and tell the alert engine what is muted now."""
    if mutes.advance(node_mutes, devices, time.time()):
        await save_mutes()
    alert_engine.muted_hosts = set(node_mutes)
    alert_engine.muted_services = mutes.services_on(set(node_mutes), devices, services_list)

async def update_notification_settings(change) -> dict:
    """Read-modify-write the stored settings; two writers must not lose a change."""
    async with _notification_settings_lock:
        def apply():
            settings = alerting.read_settings(DB_PATH)
            change(settings)
            alerting.write_settings(DB_PATH, settings)
            return settings
        return await asyncio.to_thread(apply)

async def deliver(title: str, message: str, tone: str):
    """Send to every enabled channel; one failing never stops the others.
    Each channel's outcome is kept for the Alerts page."""
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    outcomes = {}
    for channel in alerting.CHANNELS:
        if not alerting.channel_ready(settings, channel):
            continue
        try:
            await asyncio.to_thread(alerting.send, settings, channel, title, message, tone)
            outcomes[channel] = alerting.now_status(True)
        except Exception as e:
            print(f"{channel} notification failed: {e}")
            outcomes[channel] = alerting.now_status(False, str(e))
    if outcomes:
        await update_notification_settings(lambda s: s["status"].update(outcomes))

async def handle_alert_events(events: List[tuple]):
    if not events:
        return
    await asyncio.to_thread(alerting.log_events, DB_PATH, events, time.time())
    for kind, alert in events:
        # A removed node or service is not news; a quiet alert stays on the Alerts page.
        if kind != "dropped" and not alert_engine.is_quiet(alert):
            await deliver(*alerting.notification_for(kind, alert))
    await broadcast("alerts", alert_engine.snapshot())

async def maybe_send_digest():
    """Once a day, after digest_hour (server local time): pending OS and image updates."""
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    hour, today = settings["digest_hour"], time.strftime("%Y-%m-%d")
    if hour is None or time.localtime().tm_hour < hour or settings["last_digest"] == today:
        return
    # Marked first, so a failing ntfy does not mean a retry every 30 seconds.
    await update_notification_settings(lambda s: s.update(last_digest=today))
    message = alerting.build_digest(devices)
    if message:
        await asyncio.to_thread(alerting.log_digest, DB_PATH, message, time.time())
        await deliver("Updates available", message, "digest")

# --- Reminders and the weekly report ------------------------------------------------

GROUP_REMINDERS_OVER = 3   # more due at once than this go out as one message

async def send_reminders(now: float):
    """Critical alerts nobody has acknowledged go out again (AlertEngine.due_reminders)."""
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    due = alert_engine.due_reminders(now, settings["remind_every"])
    if not due:
        return
    await asyncio.to_thread(alerting.log_reminders, DB_PATH, due)
    if len(due) > GROUP_REMINDERS_OVER:
        await deliver(*alerting.grouped_reminder(due, now))
    else:
        for alert in due:
            await deliver(*alerting.reminder(alert, now))
    await broadcast("alerts", alert_engine.snapshot())

def build_weekly_report(now: float):
    return weekly.build(DB_PATH, now, dict(devices), len(alert_engine.active), known_forecasts(),
                        [s["name"] for s in services_list])

async def send_weekly_report(now: float):
    title, message = await asyncio.to_thread(build_weekly_report, now)
    await asyncio.to_thread(alerting.log_note, DB_PATH, "weekly", None, title, message, now)
    await deliver(title, message, "digest")
    await broadcast("alerts", alert_engine.snapshot())   # the Alerts page reloads its history

async def maybe_send_weekly(now: float):
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    today = weekly.due(settings, now)
    if today:
        # Marked first, so a failing channel does not mean a retry every 30 seconds.
        await update_notification_settings(lambda s: s.update(last_weekly=today))
        await send_weekly_report(now)

# --- "Check for updates now" -----------------------------------------------------
# Agents check OS packages every 4 hours and container images every 6. An admin
# can ask every node to check at once: the request's id goes back in the reply
# to each report, and a node reports {"update_check": {"done": id}} once both
# of its checks have run since. Kept in memory; a restart forgets it.

UPDATE_CHECK_COOLDOWN = 60   # seconds between requests
update_check: Dict = {"id": None, "by": "", "nodes": []}

def update_check_view() -> dict:
    return {"id": update_check["id"], "by": update_check["by"], "nodes": list(update_check["nodes"])}

async def check_checkins_now():
    checks = await asyncio.to_thread(checkins.list_all, DB_PATH, time.time())
    await handle_alert_events(alert_engine.check_checkins(time.time(), checks))

# --- Hardware a node had, its clock, and reboots (inventory.py) -------------------

hardware = inventory.Inventory()

async def check_hardware_now(save_due: bool = False):
    now = time.time()
    problems = {host: hardware.problems(host, device) for host, device in devices.items()}
    await handle_alert_events(alert_engine.check_hardware(now, devices, problems))
    await handle_alert_events(alert_engine.check_clock(now, devices))
    await handle_alert_events(alert_engine.check_gpu_slowdown(now, devices))
    if hardware.changed or save_due:
        await asyncio.to_thread(hardware.save, DB_PATH)

async def notify_reboot(host: str, info: dict):
    """A note, not an alert: nothing stays open. Not for a muted node."""
    if alert_engine.is_muted(f"reboot:{host}"):
        return
    now = time.time()
    title = f"{host} restarted"
    message = f"Up {alerting.duration(info['uptime'])}; before that it had been up {alerting.duration(info['was_up'])}."
    if info["silent"] > 60:
        message += f" No report for {alerting.duration(info['silent'])}."
    try:
        await asyncio.to_thread(alerting.log_note, DB_PATH, "reboot", host, title, message, now)
        # Sent in the background: the agent waits for this report's answer.
        _in_background(deliver(title, message, "info"))
        await broadcast("alerts", alert_engine.snapshot())   # the Alerts page reloads its history
    except Exception as e:
        print(f"Reboot notice for {host} failed: {e}")

# --- Containers killed for running out of memory ---------------------------------
# Agents report each OOM kill for 15 minutes (so a missed report does not lose
# one); each is noted once. Kept in memory: a restart may repeat one at most.

oom_seen: Dict[tuple, float] = {}

async def note_oom_kills(host: str, kills, containers: list, now: float):
    if not isinstance(kills, list):
        return
    for t in [t for t, at in oom_seen.items() if now - at > 3600]:
        del oom_seen[t]
    limits = {c.get("name"): c.get("mem_limit") for c in containers if isinstance(c, dict)}
    for kill in kills[:20]:
        name, at = (kill.get("name"), kill.get("at")) if isinstance(kill, dict) else (None, None)
        if not isinstance(name, str) or not name or not isinstance(at, (int, float)) or (host, name, at) in oom_seen:
            continue
        oom_seen[(host, name, at)] = now
        if alert_engine.is_muted(f"oom:{host}"):
            continue
        limit = limits.get(name)
        title = f"{host}: {name} ran out of memory"
        message = (f"The kernel killed a process in it at its {alerting.size(limit)} memory limit."
                   if isinstance(limit, (int, float)) else
                   "The kernel killed a process in it for memory. With no limit set, the whole machine was short.")
        message += f" See what happened with: docker logs --tail 50 {name}"
        try:
            await asyncio.to_thread(alerting.log_note, DB_PATH, "oom", host, title, message, now)
            _in_background(deliver(title, message, "warn"))
        except Exception as e:
            print(f"OOM notice for {host} failed: {e}")
    await broadcast("alerts", alert_engine.snapshot())

# --- Heartbeat to an outside service (heartbeat.py) --------------------------------

heartbeat_status = heartbeat.Status()

async def send_heartbeat(now: float):
    """Called only after a full round of alert checks: a hung or failing loop sends none."""
    settings = await asyncio.to_thread(heartbeat.read_settings, DB_PATH)
    if not settings["enabled"] or not settings["url"] or not heartbeat_status.due(now):
        return
    try:
        await asyncio.to_thread(heartbeat.ping, settings["url"])
        heartbeat_status.record(True, now=now)
    except heartbeat.HeartbeatError as e:
        heartbeat_status.record(False, str(e), now=now)
    except Exception as e:
        heartbeat_status.record(False, str(e)[:200] or type(e).__name__, now=now)

async def alerts_loop():
    """Node rules every 30 s; services are checked after each probe round instead."""
    state = {"audit_pruned": 0.0, "inventory_saved": time.time()}
    while True:
        await asyncio.sleep(30.0)
        await alerts_round(state)

async def alerts_round(state: dict) -> bool:
    """One round of the loop's checks. Each step runs even when one before it
    fails (a broken node rule must not stop reminders or check-ins); the
    heartbeat goes out only after a round in which every step ran."""
    async def prune_audit():
        if time.time() - state["audit_pruned"] > 3600:
            state["audit_pruned"] = time.time()
            await asyncio.to_thread(audit.prune, DB_PATH, state["audit_pruned"])

    async def node_rules():
        await refresh_mutes()
        disk_settings = await asyncio.to_thread(read_disk_alerts)
        ignored = await asyncio.to_thread(read_ignored_units)
        await handle_alert_events(alert_engine.check_nodes(time.time(), devices, disk_settings, ignored))

    async def hardware_now():
        # "Last seen" times move on every report; they are written now and then.
        save_due = time.time() - state["inventory_saved"] > inventory.SAVE_EVERY
        await check_hardware_now(save_due)
        if save_due:
            state["inventory_saved"] = time.time()

    steps = [
        ("audit pruning", prune_audit),
        ("node rules", node_rules),
        ("VPN checks", lambda: handle_alert_events(alert_engine.check_vpn(time.time(), devices, VPN_DOWN_HELD))),
        ("Tailscale checks", lambda: handle_alert_events(alert_engine.check_tailscale(time.time(), devices))),
        ("hardware checks", hardware_now),
        ("drive checks", check_drives_now),
        ("daily digest", maybe_send_digest),
        ("weekly report", lambda: maybe_send_weekly(time.time())),
        ("reminders", lambda: send_reminders(time.time())),
        ("check-ins", check_checkins_now),
    ]
    clean = True
    for name, step in steps:
        try:
            await step()
        except Exception as e:
            clean = False
            print(f"Error in alerts loop ({name}): {e!r}")
    if clean:
        try:
            await send_heartbeat(time.time())
        except Exception as e:
            print(f"Error in alerts loop (heartbeat): {e!r}")
    return clean

# --- CrowdSec (crowdsec.py) ---------------------------------------------------------

crowdsec_status = crowdsec.Status()
_crowdsec_settings_lock = asyncio.Lock()
_crowdsec_poll_lock = asyncio.Lock()

async def poll_crowdsec():
    """Read the bans from CrowdSec's LAPI, note new ones, and run its alert rules."""
    async with _crowdsec_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(crowdsec.read_settings, DB_PATH)
        if not crowdsec.ready(settings):
            crowdsec_status.reset()
        else:
            crowdsec_status.configured = True
            try:
                raw = await asyncio.to_thread(crowdsec.fetch_decisions, settings["url"], settings["key"])
                bans = crowdsec.normalise(raw, now)
                await asyncio.to_thread(crowdsec.record, DB_PATH, bans, now)
                crowdsec_status.succeeded(bans, now)
                crowdsec_status.new_recent = (await asyncio.to_thread(crowdsec.history, DB_PATH, now))["new_recent"]
            except crowdsec.LapiError as e:
                crowdsec_status.failed(str(e), now)
            except Exception as e:
                crowdsec_status.failed(f"unexpected error: {e}", now)
        await handle_alert_events(alert_engine.check_crowdsec(
            now, crowdsec_status, settings["spike"], crowdsec.DOWN_AFTER, crowdsec.SPIKE_WINDOW))

async def crowdsec_loop():
    while True:
        try:
            await poll_crowdsec()
        except Exception as e:
            print(f"Error in CrowdSec loop: {e}")
        await asyncio.sleep(crowdsec.POLL_EVERY)

# --- Immich (immich.py) ---------------------------------------------------------------

immich_status = immich.Status()
_immich_settings_lock = asyncio.Lock()
_immich_poll_lock = asyncio.Lock()

async def poll_immich():
    """Read Immich's version, storage, library and queues, and run its alert rules."""
    async with _immich_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(immich.read_settings, DB_PATH)
        if not immich.ready(settings):
            immich_status.reset()
        else:
            immich_status.configured = True
            try:
                overview = await asyncio.to_thread(immich.fetch_overview, settings["url"], settings["key"])
                immich_status.succeeded(overview, now)
            except immich.ImmichError as e:
                immich_status.failed(e, now)
            except Exception as e:
                immich_status.failed(immich.ImmichError(f"unexpected error: {e}"), now)
            day = time.strftime("%Y-%m-%d", time.localtime(now))
            if immich_status.ok and immich_status.memories_due(day, now):
                immich_status.memories_day, immich_status.memories_at = day, now
                try:
                    immich_status.memories = await asyncio.to_thread(
                        immich.fetch_memories, settings["url"], settings["key"], day)
                    immich_status.memories_error = ""
                except immich.ImmichError as e:
                    immich_status.memories = None
                    immich_status.memories_error = (
                        "give the API key the memory.read permission to see On this day"
                        if e.status == 403 else str(e))
        await handle_alert_events(alert_engine.check_immich(now, immich_status, immich.REFUSED_AFTER,
                                                            immich.STUCK_AFTER))

async def immich_loop():
    while True:
        try:
            await poll_immich()
        except Exception as e:
            print(f"Error in Immich loop: {e}")
        await asyncio.sleep(immich.POLL_EVERY)

# --- Backrest (backrest.py) -------------------------------------------------------------

backrest_status = backrest.Status()
_backrest_settings_lock = asyncio.Lock()
_backrest_poll_lock = asyncio.Lock()

async def poll_backrest():
    """Read each backup plan's runs from Backrest, and run their alert rules."""
    async with _backrest_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(backrest.read_settings, DB_PATH)
        if not backrest.ready(settings):
            backrest_status.reset()
        else:
            backrest_status.configured = True
            try:
                plans = await asyncio.to_thread(backrest.fetch_plans, settings["url"], settings["username"],
                                                settings["password"])
                backrest_status.reading.succeeded(plans, now)
            except backrest.ApiError as e:
                backrest_status.reading.failed(e, now)
            except Exception as e:
                backrest_status.reading.failed(backrest.ApiError(f"unexpected error: {e}"), now)
        await handle_alert_events(alert_engine.check_backrest(now, backrest_status, settings["stale_hours"],
                                                              backrest.REFUSED_AFTER))

async def backrest_loop():
    while True:
        try:
            await poll_backrest()
        except Exception as e:
            print(f"Error in Backrest loop: {e}")
        await asyncio.sleep(backrest.POLL_EVERY)

# --- Notes from the integrations ----------------------------------------------------------

async def note(kind: str, title: str, message: str, mode: str = "notify"):
    """Something that happened, not a state: logged on the Alerts page and,
    unless `mode` is "quiet", sent. "off" drops it."""
    if mode == "off":
        return
    await asyncio.to_thread(alerting.log_note, DB_PATH, kind, None, title, message, time.time())
    if mode == "notify":
        await deliver(title, message, "info")
    await broadcast("alerts", alert_engine.snapshot())   # the Alerts page reloads its history


async def _read(status, fetch, *args):
    """Run `fetch` in a thread; record what it read or why it could not."""
    now = time.time()
    try:
        data = await asyncio.to_thread(fetch, *args)
    except apiclient.ApiError as e:
        status.reading.failed(e, now)
        return None
    except Exception as e:
        status.reading.failed(apiclient.ApiError(f"unexpected error: {e}"), now)
        return None
    if hasattr(status, "read"):
        status.read(data, now)
    else:
        status.reading.succeeded(data, now)
    return data

def _loop(poll, every: float, name: str):
    async def loop():
        while True:
            try:
                await poll()
            except Exception as e:
                print(f"Error in {name} loop: {e}")
            await asyncio.sleep(every)
    return loop

# --- NetAlertX (netalertx.py) -----------------------------------------------------------

netalertx_status = netalertx.Status()
_netalertx_settings_lock = asyncio.Lock()
_netalertx_poll_lock = asyncio.Lock()

async def poll_netalertx():
    """The devices on the network; a note for each never seen before."""
    async with _netalertx_poll_lock:
        settings = await asyncio.to_thread(netalertx.read_settings, DB_PATH)
        if not netalertx.ready(settings):
            netalertx_status.reset()
        else:
            netalertx_status.configured = True
            devices = await _read(netalertx_status, netalertx.fetch_devices, settings["url"], settings["token"])
            if devices is not None:
                await _note_new_devices(settings, devices)
        await handle_alert_events(alert_engine.check_netalertx(time.time(), netalertx_status, settings["down"]))

async def _note_new_devices(settings: dict, devices: list):
    status = netalertx_status
    if status.known is None:
        status.known = await asyncio.to_thread(netalertx.read_known, DB_PATH)
    macs = {d["mac"] for d in devices}
    if status.known is None:          # the first read ever: learn what is there, tell nothing
        status.known = macs
        await asyncio.to_thread(netalertx.write_known, DB_PATH, macs)
        return
    found = netalertx.newcomers(devices, status.known, settings["skip_random"])
    if macs - status.known:
        status.known |= macs
        await asyncio.to_thread(netalertx.write_known, DB_PATH, status.known)
    if found:
        await note("network", *netalertx.describe_new(found), mode=settings["new_devices"])

netalertx_loop = _loop(poll_netalertx, netalertx.POLL_EVERY, "NetAlertX")

# --- The router (router.py) ---------------------------------------------------------------

router_status = router.Status()
_router_settings_lock = asyncio.Lock()
_router_poll_lock = asyncio.Lock()

async def poll_router():
    """The router's WAN, address and uptime; notes when the address changes or it restarts."""
    async with _router_poll_lock:
        settings = await asyncio.to_thread(router.read_settings, DB_PATH)
        if not router.ready(settings):
            router_status.reset()
        else:
            router_status.configured = True
            data = await _read(router_status, router.fetch_router, settings, router_status.session)
            if data is not None:
                await _router_notes(settings, data)
        await handle_alert_events(alert_engine.check_router(time.time(), router_status))

async def _router_notes(settings: dict, data: dict):
    last = await asyncio.to_thread(router.read_last, DB_PATH)
    ip, up = data["wan"]["public"], data["uptime"]
    if last.get("ip") and ip and ip != last["ip"]:
        await note("router", "Public IP address changed",
                   f"The router's WAN address is now {ip} (it was {last['ip']})."
                   + (" It is a private or carrier-grade NAT address: something else in front of the router "
                      "has the public one." if data["wan"]["behind_nat"] else ""), mode=settings["notes"])
    if isinstance(last.get("uptime"), int) and up is not None and up < last["uptime"]:
        await note("router", f"{data['hostname'] or 'The router'} restarted",
                   f"Up {alerting.duration(up)}; before that it had been up {alerting.duration(last['uptime'])}.",
                   mode=settings["notes"])
    await asyncio.to_thread(router.write_last, DB_PATH, {"ip": ip or last.get("ip"), "uptime": up})

router_loop = _loop(poll_router, router.POLL_EVERY, "router")

# --- Seerr (seerr.py) -------------------------------------------------------------------

seerr_status = seerr.Status()
_seerr_settings_lock = asyncio.Lock()
_seerr_poll_lock = asyncio.Lock()

async def poll_seerr():
    """Requests waiting, stuck or failed, and their alert rules."""
    async with _seerr_poll_lock:
        settings = await asyncio.to_thread(seerr.read_settings, DB_PATH)
        if not seerr.ready(settings):
            seerr_status.reset()
        else:
            seerr_status.configured = True
            await _read(seerr_status, seerr.fetch, settings["url"], settings["key"], seerr_status.titles)
        await handle_alert_events(alert_engine.check_seerr(time.time(), seerr_status, settings["stuck_days"],
                                                           settings["alerts"]))

seerr_loop = _loop(poll_seerr, seerr.POLL_EVERY, "Seerr")

# --- Tdarr (tdarr.py) ---------------------------------------------------------------------

tdarr_status = tdarr.Status()
_tdarr_settings_lock = asyncio.Lock()
_tdarr_poll_lock = asyncio.Lock()

async def poll_tdarr():
    """Queues, workers and failures; a note when more files fail."""
    async with _tdarr_poll_lock:
        settings = await asyncio.to_thread(tdarr.read_settings, DB_PATH)
        if not tdarr.ready(settings):
            tdarr_status.reset()
        else:
            tdarr_status.configured = True
            data = await _read(tdarr_status, tdarr.fetch, settings["url"], settings["key"])
            if data is not None:
                failed, seen = tdarr.failed(data), tdarr_status.failed_seen
                if seen is not None and failed > seen:
                    more = failed - seen
                    latest = ", ".join(data["failed_files"][:3])
                    await note("transcode", f"Tdarr: {more} more file{'s' if more != 1 else ''} failed",
                               f"{failed} failed in all." + (f" Latest: {latest}." if latest else "")
                               + " See Tdarr's Error/Cancelled tab.", mode=settings["alerts"])
                tdarr_status.failed_seen = failed
        await handle_alert_events(alert_engine.check_tdarr(time.time(), tdarr_status, settings["alerts"]))

tdarr_loop = _loop(poll_tdarr, tdarr.POLL_EVERY, "Tdarr")

# --- AI: OmniRoute, Open WebUI and Ollama (omniroute.py, openwebui.py, ollama.py) -------

omniroute_status = omniroute.Status()
_omniroute_settings_lock = asyncio.Lock()
_omniroute_poll_lock = asyncio.Lock()

async def poll_omniroute():
    """Each provider's state and the latest requests."""
    async with _omniroute_poll_lock:
        settings = await asyncio.to_thread(omniroute.read_settings, DB_PATH)
        if not omniroute.ready(settings):
            omniroute_status.reset()
        else:
            omniroute_status.configured = True
            data = await _read(omniroute_status, omniroute.fetch, settings["url"], settings["token"])
            now = time.time()
            if data is not None and omniroute_status.slow_due(now):
                omniroute_status.slow_at = now
                try:
                    omniroute_status.slow = await asyncio.to_thread(
                        omniroute.fetch_slow, settings["url"], settings["token"], data["owners"], now)
                except Exception as e:
                    print(f"OmniRoute usage and quotas: {e}")
        await handle_alert_events(alert_engine.check_omniroute(time.time(), omniroute_status, settings["alerts"],
                                                               settings["quota_alerts"]))

omniroute_loop = _loop(poll_omniroute, omniroute.POLL_EVERY, "OmniRoute")

openwebui_status = openwebui.Status()
_openwebui_settings_lock = asyncio.Lock()
_openwebui_poll_lock = asyncio.Lock()

async def poll_openwebui():
    """Open WebUI's version and the models its key may use."""
    async with _openwebui_poll_lock:
        settings = await asyncio.to_thread(openwebui.read_settings, DB_PATH)
        if not openwebui.ready(settings):
            openwebui_status.reset()
        else:
            openwebui_status.configured = True
            await _read(openwebui_status, openwebui.fetch, settings["url"], settings["key"])
        await handle_alert_events(alert_engine.check_openwebui(time.time(), openwebui_status, settings["alerts"]))

openwebui_loop = _loop(poll_openwebui, openwebui.POLL_EVERY, "Open WebUI")

ollama_status = ollama.Status()
_ollama_settings_lock = asyncio.Lock()
_ollama_poll_lock = asyncio.Lock()

async def poll_ollama():
    """The models Ollama has loaded."""
    async with _ollama_poll_lock:
        settings = await asyncio.to_thread(ollama.read_settings, DB_PATH)
        if not ollama.ready(settings):
            ollama_status.reset()
        else:
            ollama_status.configured = True
            await _read(ollama_status, ollama.fetch, settings["url"])

ollama_loop = _loop(poll_ollama, ollama.POLL_EVERY, "Ollama")

# --- Speed tests (speedtest.py), music (navidrome.py, explo.py), Authelia (authelia.py) ---

speedtest_status = speedtest.Status()
_speedtest_settings_lock = asyncio.Lock()
_speedtest_poll_lock = asyncio.Lock()

async def poll_speedtest():
    """Speedtest Tracker's results for the last 30 days."""
    async with _speedtest_poll_lock:
        settings = await asyncio.to_thread(speedtest.read_settings, DB_PATH)
        if not speedtest.ready(settings):
            speedtest_status.reset()
        else:
            speedtest_status.configured = True
            await _read(speedtest_status, speedtest.fetch, settings["url"], settings["token"], time.time())
        await handle_alert_events(alert_engine.check_speedtest(time.time(), speedtest_status, settings["slow_pct"],
                                                               settings["alerts"]))

speedtest_loop = _loop(poll_speedtest, speedtest.POLL_EVERY, "Speedtest Tracker")

navidrome_status = navidrome.Status()
_navidrome_settings_lock = asyncio.Lock()
_navidrome_poll_lock = asyncio.Lock()

async def poll_navidrome(lists: bool = False):
    """What is playing and the scan; the album lists every 10 minutes."""
    async with _navidrome_poll_lock:
        settings = await asyncio.to_thread(navidrome.read_settings, DB_PATH)
        if not navidrome.ready(settings):
            navidrome_status.reset()
        else:
            navidrome_status.configured = True
            data = await _read(navidrome_status, navidrome.fetch_now, settings)
            now = time.time()
            if data is not None and (lists or now - navidrome_status.lists_at >= navidrome.LISTS_EVERY):
                try:
                    navidrome_status.lists = await asyncio.to_thread(navidrome.fetch_lists, settings)
                    navidrome_status.lists_at = now
                except Exception as e:
                    print(f"Navidrome album lists: {e}")
        await handle_alert_events(alert_engine.check_navidrome(time.time(), navidrome_status, settings["alerts"]))

navidrome_loop = _loop(poll_navidrome, navidrome.POLL_EVERY, "Navidrome")

explo_status = explo.Status()
_explo_settings_lock = asyncio.Lock()
_explo_poll_lock = asyncio.Lock()

async def poll_explo():
    """Explo's playlists and whether it is running."""
    async with _explo_poll_lock:
        settings = await asyncio.to_thread(explo.read_settings, DB_PATH)
        if not explo.ready(settings):
            explo_status.reset()
        else:
            explo_status.configured = True
            await _read(explo_status, explo.fetch, settings, explo_status.session)

explo_loop = _loop(poll_explo, explo.POLL_EVERY, "Explo")

authelia_status = authelia.Status()
_authelia_settings_lock = asyncio.Lock()
_authelia_poll_lock = asyncio.Lock()

async def poll_authelia():
    """Authelia's sign-in counters; each minute's rise is kept."""
    async with _authelia_poll_lock:
        settings = await asyncio.to_thread(authelia.read_settings, DB_PATH)
        now = time.time()
        if not authelia.ready(settings):
            authelia_status.reset()
        else:
            authelia_status.configured = True
            totals = await _read(authelia_status, authelia.fetch, settings["url"])
            if totals is not None:
                rise = authelia.increase(authelia_status.totals, totals)
                authelia_status.totals = totals
                await asyncio.to_thread(authelia.record, DB_PATH, now, rise)
                failed = await asyncio.to_thread(authelia.failed_since, DB_PATH, now - authelia.BURST_WINDOW)
                authelia_status.burst = (failed, now)
        await handle_alert_events(alert_engine.check_authelia(now, authelia_status, settings["burst"],
                                                              settings["alerts"]))

authelia_loop = _loop(poll_authelia, authelia.POLL_EVERY, "Authelia")

statuspage_cache = statuspage.Cache()
_statuspage_settings_lock = asyncio.Lock()

# --- Jellyfin (jellyfin.py) -------------------------------------------------------------

jellyfin_status = jellyfin.Status()
_jellyfin_settings_lock = asyncio.Lock()
_jellyfin_poll_lock = asyncio.Lock()

async def poll_jellyfin(library: bool = False):
    """What is playing; every 10 minutes (or when asked) the counts and what was added."""
    async with _jellyfin_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(jellyfin.read_settings, DB_PATH)
        if not jellyfin.ready(settings):
            jellyfin_status.reset()
        else:
            jellyfin_status.configured = True
            url, key = settings["url"], settings["key"]
            readings = [(jellyfin_status.sessions, lambda: jellyfin.fetch_sessions(url, key))]
            if library or jellyfin_status.library_due(now):
                readings.append((jellyfin_status.library,
                                 lambda: jellyfin.fetch_library(url, key, settings["hidden_libraries"])))
            for reading, fetch in readings:
                try:
                    reading.succeeded(await asyncio.to_thread(fetch), now)
                except jellyfin.ApiError as e:
                    reading.failed(e, now)
                except Exception as e:
                    reading.failed(jellyfin.ApiError(f"unexpected error: {e}"), now)
        await handle_alert_events(alert_engine.check_jellyfin(now, jellyfin_status, jellyfin.REFUSED_AFTER))

async def jellyfin_loop():
    while True:
        try:
            await poll_jellyfin()
        except Exception as e:
            print(f"Error in Jellyfin loop: {e}")
        await asyncio.sleep(jellyfin.POLL_EVERY)

# --- Downloads: the Arr apps and qBittorrent (downloads.py) ----------------------------

downloads_status = downloads.Status()
_downloads_settings_lock = asyncio.Lock()
_downloads_poll_lock = asyncio.Lock()

async def _read_app(app: dict, now: float):
    try:
        data = await asyncio.to_thread(downloads.fetch_app, app)
        downloads_status.app_read(app["id"], data, None, now)
    except Exception as e:
        error = e if isinstance(e, downloads.ApiError) else downloads.ApiError(f"unexpected error: {e}")
        downloads_status.app_read(app["id"], None, error, now)

async def _read_qbit(q: dict, now: float):
    try:
        data = await asyncio.to_thread(downloads.fetch_qbit, q, downloads_status.session, now,
                                       downloads_status.stalled_since)
        downloads_status.qbit_read(data, None, now)
    except Exception as e:
        error = e if isinstance(e, downloads.ApiError) else downloads.ApiError(f"unexpected error: {e}")
        downloads_status.qbit_read(None, error, now)

async def poll_downloads():
    """Read every Arr app and qBittorrent at once, and run their alert rules."""
    async with _downloads_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(downloads.read_settings, DB_PATH)
        apps = [a for a in settings["apps"] if downloads.app_ready(a)]
        downloads_status.keep_apps({a["id"] for a in apps})
        downloads_status.qbit_on = downloads.qbit_ready(settings)
        if not downloads_status.qbit_on:
            downloads_status.qbit = downloads.Reading()
            downloads_status.stalled_since.clear()
        jobs = [_read_app(a, now) for a in apps]
        if downloads_status.qbit_on:
            jobs.append(_read_qbit(settings["qbit"], now))
        await asyncio.gather(*jobs)
        await handle_alert_events(alert_engine.check_downloads(now, downloads_status, settings["apps"],
                                                               settings["stalled_hours"],
                                                               settings["stalled_alert"], settings["arr_alert"]))

async def downloads_loop():
    while True:
        try:
            await poll_downloads()
        except Exception as e:
            print(f"Error in downloads loop: {e}")
        await asyncio.sleep(downloads.POLL_EVERY)

# --- Disk forecasts (forecast.py) -------------------------------------------------

disk_forecasts: Dict[str, Dict[str, dict]] = {}   # {hostname: {mount: forecast}}, refreshed hourly

def known_forecasts() -> Dict[str, Dict[str, dict]]:
    return {h: d for h, d in disk_forecasts.items() if h in devices}

async def refresh_disk_forecasts(sample: bool = True):
    now = time.time()
    if sample:
        rows = forecast.sample_rows(devices, now, OFFLINE_THRESHOLD)
        await asyncio.to_thread(forecast.record, DB_PATH, rows, now)
    found = await asyncio.to_thread(forecast.forecasts, DB_PATH, now)
    # Kept whole: right after a restart no node has reported yet, and their
    # forecasts are still good. Readers keep only the nodes known now.
    disk_forecasts.clear()
    disk_forecasts.update(found)
    disk_settings = await asyncio.to_thread(read_disk_alerts)
    await handle_alert_events(alert_engine.check_forecasts(
        now, known_forecasts(), disk_settings, forecast.WARN_DAYS, forecast.CLEAR_DAYS))

async def disk_forecast_loop():
    # Forecasts from what is already stored at once; the first new sample
    # waits a few minutes, for nodes to report after a restart.
    with contextlib.suppress(Exception):
        await refresh_disk_forecasts(sample=False)
    await asyncio.sleep(300)
    while True:
        try:
            await refresh_disk_forecasts()
        except Exception as e:
            print(f"Error in disk forecast loop: {e}")
        await asyncio.sleep(forecast.SAMPLE_EVERY)

# --- DNS health (dnscheck.py) and certificate expiry (certcheck.py) -------------------

# A VPN container with no public address for this long alerts (agents check every 5 min).
VPN_DOWN_HELD = 600

dns_status = dnscheck.Status()
_dns_settings_lock = asyncio.Lock()
_dns_poll_lock = asyncio.Lock()

def _run_dns_checks(settings: dict) -> List[dict]:
    return [dnscheck.check_server(s, settings["name"], settings["expect"],
                                  settings["username"], settings["password"])
            for s in settings["servers"]]

async def poll_dns():
    """Ask every DNS server for the test name, read AdGuard's stats, run the rules."""
    async with _dns_poll_lock:
        settings = await asyncio.to_thread(dnscheck.read_settings, DB_PATH)
        if not dnscheck.ready(settings):
            dns_status.reset()
        else:
            dns_status.configured, dns_status.name = True, settings["name"]
            results = await asyncio.to_thread(_run_dns_checks, settings)
            dns_status.update(results, time.time())
        await handle_alert_events(alert_engine.check_dns(
            time.time(), dns_status, dnscheck.FAILS_BEFORE_ALERT, dnscheck.PROTECTION_OFF_HELD))

async def dns_check_loop():
    while True:
        try:
            await poll_dns()
        except Exception as e:
            print(f"Error in DNS check loop: {e}")
        await asyncio.sleep(dnscheck.POLL_EVERY)

cert_status = certcheck.Status()
_cert_settings_lock = asyncio.Lock()
_cert_poll_lock = asyncio.Lock()

async def poll_certs():
    """Check every HTTPS certificate the services and extra hosts serve."""
    async with _cert_poll_lock:
        settings = await asyncio.to_thread(certcheck.read_settings, DB_PATH)
        if not settings["enabled"]:
            cert_status.reset()
        else:
            cert_status.configured = True
            hosts = certcheck.targets(services_list, settings["hosts"])
            results = await asyncio.to_thread(certcheck.check_all, hosts)
            now = time.time()
            cert_status.update(certcheck.summarise(results, now), now)
        await handle_alert_events(alert_engine.check_certs(
            time.time(), cert_status, settings["warn_days"], certcheck.CRIT_DAYS))

async def cert_check_loop():
    while True:
        try:
            await poll_certs()
        except Exception as e:
            print(f"Error in certificate check loop: {e}")
        await asyncio.sleep(certcheck.POLL_EVERY)

# --- Drive health from the agents (drives.py) ---------------------------------------

drive_health = drives.DriveHealth()
_drive_save_lock = asyncio.Lock()

async def save_drive_health():
    async with _drive_save_lock:
        rows, log = drive_health.pending_save()
        await asyncio.to_thread(drive_health.save, DB_PATH, rows, log, time.time())

async def check_drives_now():
    if drive_health.changed:
        await save_drive_health()
    if (await asyncio.to_thread(drives.read_source, DB_PATH))["source"] == "agents":
        await handle_alert_events(alert_engine.check_agent_drives(time.time(), drive_health.view()))

# --- Drive health from Scrutiny (scrutiny.py) ------------------------------------

scrutiny_status = scrutiny.Status()
_scrutiny_settings_lock = asyncio.Lock()
_scrutiny_poll_lock = asyncio.Lock()

async def poll_scrutiny():
    async with _scrutiny_poll_lock:
        now = time.time()
        settings = await asyncio.to_thread(scrutiny.read_settings, DB_PATH)
        if not scrutiny.ready(settings):
            scrutiny_status.reset()
        else:
            scrutiny_status.configured = True
            try:
                summary = await asyncio.to_thread(scrutiny.fetch_summary, settings["url"])
                scrutiny_status.succeeded(scrutiny.parse(summary), now)
            except scrutiny.ScrutinyError as e:
                scrutiny_status.failed(str(e), now)
            except Exception as e:
                scrutiny_status.failed(f"unexpected error: {e}", now)
        # While the agents are the source, Scrutiny is only read to compare the two.
        if (await asyncio.to_thread(drives.read_source, DB_PATH))["source"] == "scrutiny":
            await handle_alert_events(alert_engine.check_drives(now, scrutiny_status, list(devices),
                                                                scrutiny.DOWN_AFTER))

async def scrutiny_loop():
    while True:
        try:
            await poll_scrutiny()
        except Exception as e:
            print(f"Error in Scrutiny loop: {e}")
        await asyncio.sleep(scrutiny.POLL_EVERY)

async def startup_event():
    init_db()
    # Alerts still open from before a restart: tracked again, not re-sent.
    alert_engine.restore(alerting.open_alerts(DB_PATH))
    node_mutes.update(mutes.read(DB_PATH))
    load_power_history_from_db()
    load_devices_from_db()
    hardware.load(DB_PATH)
    drive_health.load(DB_PATH)
    load_services_config()
    # Start the non-blocking background ping sweep
    asyncio.create_task(ping_background_loop())
    # Start the power history loop
    asyncio.create_task(record_power_history_loop())
    # Start the services loop
    asyncio.create_task(check_services_loop())
    asyncio.create_task(alerts_loop())
    asyncio.create_task(crowdsec_loop())
    asyncio.create_task(immich_loop())
    asyncio.create_task(downloads_loop())
    asyncio.create_task(jellyfin_loop())
    asyncio.create_task(backrest_loop())
    asyncio.create_task(netalertx_loop())
    asyncio.create_task(router_loop())
    asyncio.create_task(seerr_loop())
    asyncio.create_task(tdarr_loop())
    asyncio.create_task(omniroute_loop())
    asyncio.create_task(openwebui_loop())
    asyncio.create_task(ollama_loop())
    asyncio.create_task(speedtest_loop())
    asyncio.create_task(navidrome_loop())
    asyncio.create_task(explo_loop())
    asyncio.create_task(authelia_loop())
    asyncio.create_task(disk_forecast_loop())
    asyncio.create_task(scrutiny_loop())
    asyncio.create_task(dns_check_loop())
    asyncio.create_task(cert_check_loop())
    asyncio.create_task(api_updater.check_loop())

async def shutdown_event():
    # The loop only saves once a minute; keep the latest reports on a restart.
    await persist_devices_snapshot()
    await asyncio.to_thread(hardware.save, DB_PATH)
    if drive_health.changed:
        await save_drive_health()

def _check_password(username: str, password: str) -> Optional[str]:
    """The stored username when the password is right, else None. Runs in a
    thread: a check takes about as long on purpose, and must not stall the
    event loop (and with it every live stream) while it does."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT username, password_hash, salt FROM users WHERE username = ?",
                           (username,)).fetchone()
        if row is None:
            auth.burn_time(password)
            return None
        stored_name, stored_hash, salt = row
        if not auth.verify_password(password, stored_hash, salt):
            return None
        if auth.needs_rehash(stored_hash):
            new_hash, new_salt = auth.hash_password(password)
            with conn:
                conn.execute("UPDATE users SET password_hash = ?, salt = ? WHERE username = ?",
                             (new_hash, new_salt, stored_name))
        return stored_name
    finally:
        conn.close()

def is_local_address(host: str) -> bool:
    """A loopback, private (LAN), CGNAT/Tailscale or link-local address.
    uvicorn always gives an IP; no address at all means a Unix socket (or a
    test client), which is local too."""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return True

# Per-disk alert thresholds, kept in the settings table as
# {hostname: {mount: percent | "off"}}. A disk without an entry alerts at the
# default (THRESHOLDS.disk in frontend/js/config.js).
def read_disk_alerts() -> dict:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT value FROM settings WHERE key = 'disk_alerts'").fetchone()
    conn.close()
    return json.loads(row[0]) if row else {}

def read_ignored_units() -> dict:
    """{hostname: [unit, ...]}: failed systemd units that do not alert."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'ignored_units'").fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else {}
old_key_hosts: set = set()         # nodes whose latest report used the old key

def read_previous_agent_key(now: float) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT value FROM settings WHERE key = 'agent_key_previous'").fetchone()
    conn.close()
    previous = json.loads(row[0]) if row else None
    return previous if previous and previous.get("until", 0) > now else None

def clean_reboot_required(value, clock_offset):
    """{"since", "packages"} with `since` on the server's clock; False; or None
    when the agent cannot tell (or is too old to say)."""
    if value is False:
        return False
    if not isinstance(value, dict):
        return None
    since = value.get("since")
    if not (isinstance(since, (int, float)) and not isinstance(since, bool) and math.isfinite(since)):
        since = None
    elif isinstance(clock_offset, (int, float)):
        since -= clock_offset
    packages = [p[:100] for p in value.get("packages") or [] if isinstance(p, str)][:20]
    return {"since": since, "packages": packages}

STREAM_SESSION_RECHECK = 30   # seconds
stream_tickets = auth.StreamTickets()

# --- HTTP endpoints, by area (api_*.py) ------------------------------------------
# Imported here, at the end: they read this module's state and helpers at call
# time, as main.<name>, so a test or a restart that replaces one is seen.

import api_accounts  # noqa: E402
import api_checks  # noqa: E402
import api_alerts  # noqa: E402
import api_backups  # noqa: E402
import api_nodes  # noqa: E402
import api_media  # noqa: E402
import api_downloads  # noqa: E402
import api_integrations  # noqa: E402
import api_ai  # noqa: E402
import api_more  # noqa: E402

for _area in (api_accounts, api_checks, api_alerts, api_backups, api_nodes, api_media, api_downloads,
              api_integrations, api_ai, api_more):
    app.include_router(_area.router)

import api_updater  # noqa: E402
app.include_router(api_updater.router)

# Mount frontend static files
backend_dir = os.path.dirname(os.path.abspath(__file__))
frontend_dir = os.path.abspath(os.path.join(backend_dir, "../frontend"))

if os.path.exists(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="static")
else:
    print(f"Warning: Static files directory '{frontend_dir}' not found.")
