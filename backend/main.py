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
from fastapi import FastAPI, Request, Header, Query, HTTPException, Depends, status
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

import audit
import auth
import backups
import certcheck
import checkins
import crowdsec
import dnscheck
import forecast
import geo
import heartbeat
import weekly
import inventory
import alerting
import mutes
import scrutiny
import sessions as session_store

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history.db")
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


app = FastAPI(title="Home Lab Dashboard API", docs_url=None, redoc_url=None, openapi_url=None,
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
     b"img-src 'self' data:; connect-src 'self'; "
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
        forecast.create_tables(cursor)
        inventory.create_tables(cursor)

        existing = {row[1] for row in cursor.execute("PRAGMA table_info(power_log)")}
        for column in FLEET_COLUMNS:
            if column not in existing:
                cursor.execute(f"ALTER TABLE power_log ADD COLUMN {column} REAL")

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
            import secrets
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
        req = urllib.request.Request(url, headers={"User-Agent": "HomeLab-Dashboard-Monitor"})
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
            node_rows = [(d.get("hostname"), current_time, *(fleet_load([d])[c] for c in FLEET_COLUMNS))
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
                        f"INSERT INTO node_log (hostname, timestamp, {', '.join(FLEET_COLUMNS)}) VALUES (?, ?, ?, ?, ?, ?)",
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
        if kind != "dropped":   # a removed node or service is not news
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
    last_audit_prune = 0.0
    last_inventory_save = time.time()
    while True:
        await asyncio.sleep(30.0)
        try:
            if time.time() - last_audit_prune > 3600:
                last_audit_prune = time.time()
                await asyncio.to_thread(audit.prune, DB_PATH, last_audit_prune)
            await refresh_mutes()
            disk_settings = await asyncio.to_thread(read_disk_alerts)
            ignored = await asyncio.to_thread(read_ignored_units)
            await handle_alert_events(alert_engine.check_nodes(time.time(), devices, disk_settings, ignored))
            await handle_alert_events(alert_engine.check_vpn(time.time(), devices, VPN_DOWN_HELD))
            await handle_alert_events(alert_engine.check_tailscale(time.time(), devices))
            # "Last seen" times move on every report; they are written now and then.
            save_due = time.time() - last_inventory_save > inventory.SAVE_EVERY
            await check_hardware_now(save_due)
            if save_due:
                last_inventory_save = time.time()
            await maybe_send_digest()
            await maybe_send_weekly(time.time())
            await send_reminders(time.time())
            await check_checkins_now()
            await send_heartbeat(time.time())   # last: everything above ran
        except Exception as e:
            print(f"Error in alerts loop: {e}")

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
    load_services_config()
    # Start the non-blocking background ping sweep
    asyncio.create_task(ping_background_loop())
    # Start the power history loop
    asyncio.create_task(record_power_history_loop())
    # Start the services loop
    asyncio.create_task(check_services_loop())
    asyncio.create_task(alerts_loop())
    asyncio.create_task(crowdsec_loop())
    asyncio.create_task(disk_forecast_loop())
    asyncio.create_task(scrutiny_loop())
    asyncio.create_task(dns_check_loop())
    asyncio.create_task(cert_check_loop())

async def shutdown_event():
    # The loop only saves once a minute; keep the latest reports on a restart.
    await persist_devices_snapshot()
    await asyncio.to_thread(hardware.save, DB_PATH)

# Authentication & User Management Endpoints

@app.get("/api/version")
async def get_version():
    """Commits running and installed; "stale" means the server needs a restart."""
    installed = read_git_commit()
    return {
        "running": RUNNING_COMMIT[:7],
        "installed": installed[:7],
        "stale": bool(RUNNING_COMMIT and installed and RUNNING_COMMIT != installed),
    }

@app.get("/api/auth/status")
async def auth_status():
    """Check if any user exists in the system."""
    try:
        conn = sqlite3.connect(DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        return {"users_exist": count > 0}
    except Exception as e:
        print(f"Error reading users: {e}")
        return {"users_exist": False}

def _client(request: Request) -> tuple:
    """(address, User-Agent) to keep with a new session."""
    return client_ip(request), session_store._clip(request.headers.get("user-agent", ""))

def _open_session(conn, username: str, client: tuple = ("", "")) -> dict:
    """Start a session for `username` on an open connection (the caller
    commits), clearing out expired ones while it is there."""
    now = time.time()
    token = auth.new_session_token()
    expires_at = now + auth.SESSION_DAYS * 86400
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.execute("INSERT INTO sessions (token, username, expires_at, created_at, last_seen, ip, user_agent) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (auth.session_key(token), username, expires_at, now, now, *client))
    return {"token": token, "username": username, "expires_at": expires_at}

def _session_for(username: str, client: tuple = ("", "")) -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        with conn:
            session = _open_session(conn, username, client)
    finally:
        conn.close()
    return session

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

def _credentials(payload: dict):
    username, password = payload.get("username"), payload.get("password")
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
        raise HTTPException(status_code=400, detail="Missing username or password")
    return username.strip(), password

def is_local_address(host: str) -> bool:
    """A loopback, private (LAN), CGNAT/Tailscale or link-local address.
    uvicorn always gives an IP; no address at all means a Unix socket (or a
    test client), which is local too."""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return True

@app.post("/api/auth/register")
async def register(payload: dict, request: Request):
    """First run only: creates the first admin account, then refuses (more
    accounts are added from /api/users). Only from
    the local network, so a dashboard put online before its account was made
    cannot be claimed by whoever finds it first."""
    if not is_local_address(client_ip(request)):
        raise HTTPException(status_code=403, detail="Create the admin account from your local network, "
                                                    "not over the internet.")
    username, password = _credentials(payload)
    problem = auth.username_problem(username) or auth.password_problem(password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    def user_count() -> int:
        conn = sqlite3.connect(DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        return count

    def create() -> bool:
        pw_hash, salt = auth.hash_password(password)
        conn = sqlite3.connect(DB_PATH, isolation_level=None)
        try:
            # IMMEDIATE takes the write lock first, so two first-run
            # registrations cannot both see an empty table.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                conn.execute("ROLLBACK")
                return False
            conn.execute("INSERT INTO users (username, password_hash, salt, created_at, role) "
                         "VALUES (?, ?, ?, ?, 'admin')", (username, pw_hash, salt, time.time()))
            conn.execute("COMMIT")
            return True
        finally:
            conn.close()

    # Counted before hashing, so callers cannot make the server hash for free.
    if await asyncio.to_thread(user_count) or not await asyncio.to_thread(create):
        raise HTTPException(status_code=403, detail="Registration is disabled. Admin user already exists.")
    session = await asyncio.to_thread(_session_for, username, _client(request))
    # Recorded as a sign-in too, so this address is known and the next sign-in from it is not "new".
    await audit_event(request, "register", username=username)
    await audit_event(request, "login_ok", username=username)
    return session

@app.post("/api/auth/login")
async def login(payload: dict, request: Request):
    username, password = _credentials(payload)
    ip = client_ip(request)
    wait = login_limiter.begin(ip, username, time.time())
    if wait:
        await audit_lockout(request, username, wait)
        raise too_many_attempts(wait)
    stored = await asyncio.to_thread(_check_password, username, password)
    if stored is None:
        await audit_event(request, "login_failed", username=username)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    login_limiter.succeeded(ip, username)
    session = await asyncio.to_thread(_session_for, stored, _client(request))
    if await audit_event(request, "login_ok", username=stored) and not is_local_address(ip):
        place = await asyncio.to_thread(locator.label, ip)
        _in_background(deliver(
            "New sign-in address",
            f"{stored} signed in from {ip}{f' ({place})' if place else ''}, an address this account has not used in the last "
            f"{audit.RETENTION_DAYS} days ({_browser(request.headers.get('user-agent', ''))}). "
            f"If this was not you, change your password and check the Security page.",
            "warn"))
    return session

@app.get("/api/auth/me")
async def who_am_i(current_user: str = Depends(get_current_user)):
    return {"username": current_user, "role": await asyncio.to_thread(user_role, current_user)}

@app.put("/api/auth/account")
async def change_account(payload: dict, request: Request, current_user: str = Depends(get_current_user)):
    """Change the username and/or password: {"current_password": "...",
    "username": "new name", "new_password": "..."}; leave out what stays.
    Every session is signed out, this one included; the answer carries a
    fresh session for the browser that made the change."""
    current_password = payload.get("current_password")
    if not isinstance(current_password, str) or not current_password:
        raise HTTPException(status_code=400, detail="Enter your current password")

    new_username = payload.get("username")
    if new_username is not None:
        problem = auth.username_problem(new_username)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        new_username = new_username.strip()
    target = new_username or current_user

    new_password = payload.get("new_password") or None
    if new_password is not None:
        problem = auth.password_problem(new_password, target)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    if target == current_user and new_password is None:
        raise HTTPException(status_code=400, detail="Nothing to change")

    ip = client_ip(request)
    client = _client(request)
    wait = login_limiter.begin(ip, current_user, time.time())
    if wait:
        await audit_lockout(request, current_user, wait, "change account")
        raise too_many_attempts(wait)

    def apply():
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT password_hash, salt FROM users WHERE username = ?",
                               (current_user,)).fetchone()
            if row is None or not auth.verify_password(current_password, *row):
                return "wrong"
            if target != current_user and conn.execute(
                    "SELECT 1 FROM users WHERE username = ?", (target,)).fetchone():
                return "taken"
            pw_hash, salt = auth.hash_password(new_password) if new_password is not None else row
            with conn:
                conn.execute("UPDATE users SET username = ?, password_hash = ?, salt = ? WHERE username = ?",
                             (target, pw_hash, salt, current_user))
                conn.execute("DELETE FROM sessions WHERE username = ?", (current_user,))
                session = _open_session(conn, target, client)
            return session
        finally:
            conn.close()

    outcome = await asyncio.to_thread(apply)
    if outcome == "wrong":
        await audit_event(request, "password_check_failed", username=current_user, detail="change account")
        # 403, not 401: the session is fine, and 401 would bounce the page to sign-in.
        raise HTTPException(status_code=403, detail="Your current password is wrong")
    login_limiter.succeeded(ip, current_user)
    if outcome == "taken":
        raise HTTPException(status_code=409, detail="That username is taken")
    changes = []
    if target != current_user:
        await asyncio.to_thread(audit.rename_user, DB_PATH, current_user, target)
        changes.append(f"renamed from {current_user}")
    if new_password is not None:
        changes.append("new password")
    await audit_event(request, "account_changed", username=target, actor=target, detail=", ".join(changes))
    return outcome

@app.post("/api/auth/logout")
async def logout(payload: dict, request: Request):
    token = payload.get("token")
    if isinstance(token, str) and token:
        username = await asyncio.to_thread(verify_session_token, token)
        try:
            conn = sqlite3.connect(DB_PATH)
            with conn:
                conn.execute("DELETE FROM sessions WHERE token = ?", (auth.session_key(token),))
            conn.close()
        except Exception:
            pass
        if username:
            await audit_event(request, "logout", username=username)
    return {"status": "ok"}

# --- Audit log (admins only) ------------------------------------------------------

@app.get("/api/audit")
async def get_audit(limit: int = Query(100, ge=1, le=audit.PAGE_MAX), before: Optional[int] = None,
                    failures: bool = False, user: Optional[str] = None,
                    current_user: str = Depends(require_admin)):
    """Newest first. Page with ?before=<id of the last row you have>."""
    rows = await asyncio.to_thread(audit.entries, DB_PATH, limit=limit, before=before,
                                   failures_only=failures, username=(user or "").strip() or None)
    return await asyncio.to_thread(with_locations, rows)

@app.get("/api/audit/summary")
async def get_audit_summary(current_user: str = Depends(require_admin)):
    return {**await asyncio.to_thread(audit.summary, DB_PATH, time.time()),
            "retention_days": audit.RETENTION_DAYS}

# --- Signed-in sessions (sessions.py) ---------------------------------------------
# Everyone sees and signs out their own; admins see everyone's and can sign
# out any of them. No password is asked: signing out only ever takes access away.

@app.get("/api/sessions")
async def list_sessions(all: bool = False, authorization: str = Header(None),
                        current_user: str = Depends(get_current_user)):
    """Your live sessions; ?all=true lists every account's (admins only)."""
    if all and await asyncio.to_thread(user_role, current_user) != "admin":
        raise HTTPException(status_code=403, detail="This account is read-only")
    rows = await asyncio.to_thread(session_store.listing, DB_PATH, time.time(),
                                   auth.session_key(bearer_token(authorization)),
                                   None if all else current_user)
    return await asyncio.to_thread(with_locations, rows)

@app.delete("/api/sessions/{sid}")
async def revoke_session(sid: str, request: Request, current_user: str = Depends(get_current_user)):
    """Sign out one session: your own, or anyone's for an admin. Revoking the
    session making the call signs this browser out."""
    owner = None if await asyncio.to_thread(user_role, current_user) == "admin" else current_user
    gone = await asyncio.to_thread(session_store.revoke, DB_PATH, sid, time.time(), owner)
    if gone is None:
        raise HTTPException(status_code=404, detail="No such session (it may have ended already)")
    stream_tickets.forget(gone["key"])
    await audit_event(request, "session_revoked", username=gone["username"], actor=current_user,
                      detail=f"session from {gone['ip'] or 'an unknown address'}")
    return {"status": "ok"}

@app.post("/api/sessions/revoke-others")
async def revoke_other_sessions(request: Request, authorization: str = Header(None),
                                current_user: str = Depends(get_current_user)):
    """Sign your account out everywhere except this browser."""
    count = await asyncio.to_thread(session_store.revoke_others, DB_PATH, current_user,
                                    auth.session_key(bearer_token(authorization)))
    if count:
        await audit_event(request, "sessions_revoked", username=current_user, actor=current_user,
                          detail=f"{count} other session{'s' if count != 1 else ''}")
    return {"revoked": count}

@app.delete("/api/users/{username}/sessions")
async def revoke_user_sessions(username: str, request: Request, current_user: str = Depends(require_admin)):
    """Sign an account out everywhere (admins). For your own account, use
    revoke-others, which keeps you signed in here."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="Use \"Sign out other sessions\" for your own account")
    count = await asyncio.to_thread(session_store.revoke_all, DB_PATH, username)
    if count:
        await audit_event(request, "sessions_revoked", username=username, actor=current_user,
                          detail=f"all {count} session{'s' if count != 1 else ''}")
    return {"revoked": count}

# --- Disk forecasts and drive health -------------------------------------------------

@app.get("/api/disks/forecast")
async def get_disk_forecasts(current_user: str = Depends(get_current_user)):
    """{hostname: {mount: {"status": "learning" | "stable" | "filling", "days_left",
    "full_at", "rate_per_day", "based_on_hours"}}}, refreshed hourly."""
    return known_forecasts()

def _drive_view(drive: dict) -> dict:
    return {**drive, "node": scrutiny.match_host(drive["host"], list(devices))}

@app.get("/api/drives")
async def get_drives(current_user: str = Depends(get_current_user)):
    """Drive health as Scrutiny last reported it; "node" is the dashboard node
    the drive's host ID matched, or null."""
    settings = await asyncio.to_thread(scrutiny.read_settings, DB_PATH)
    return {"status": scrutiny_status.public(), "url": settings["url"] if scrutiny.ready(settings) else "",
            "drives": [_drive_view(d) for d in scrutiny_status.drives]}

def _scrutiny_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "url" in payload:
        url = payload["url"]
        if not isinstance(url, str) or not (url.strip() == "" or url.strip().startswith(("http://", "https://"))):
            raise HTTPException(status_code=400, detail="Scrutiny's URL must start with http:// or https://")
        out["url"] = url.strip().rstrip("/")
    return out

@app.get("/api/settings/scrutiny")
async def get_scrutiny_settings(current_user: str = Depends(require_admin)):
    return await asyncio.to_thread(scrutiny.read_settings, DB_PATH)

@app.put("/api/settings/scrutiny")
async def set_scrutiny_settings(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"enabled": true, "url": "http://192.168.0.105:8080"}: the fields present change."""
    change = _scrutiny_fields(payload)
    async with _scrutiny_settings_lock:
        def apply():
            settings = scrutiny.read_settings(DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            scrutiny.write_settings(DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await audit_event(request, "scrutiny_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
        await poll_scrutiny()
    return settings

@app.post("/api/scrutiny/test")
async def test_scrutiny(payload: dict, current_user: str = Depends(require_admin)):
    """Read Scrutiny at the typed URL (or the saved one): {"ok": true, "drives": 4, "failing": 0}."""
    url = _scrutiny_fields({"url": payload.get("url") or ""}).get("url") \
        or (await asyncio.to_thread(scrutiny.read_settings, DB_PATH))["url"]
    if not url:
        raise HTTPException(status_code=400, detail="Enter Scrutiny's URL first")
    try:
        drives = scrutiny.parse(await asyncio.to_thread(scrutiny.fetch_summary, url))
    except scrutiny.ScrutinyError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "drives": len(drives), "failing": sum(d["failing"] for d in drives)}

# --- Network checks: DNS, certificates, VPN -------------------------------------------

def vpn_view() -> List[dict]:
    """Every VPN container the agents report, with the node and a verdict."""
    out = []
    now = time.time()
    for host, device in devices.items():
        for check in device.get("vpn_checks") or []:
            if not isinstance(check, dict) or not check.get("container"):
                continue
            vpn_ip, home_ip = check.get("vpn_ip"), check.get("home_ip")
            if not vpn_ip:
                verdict = "down"
            elif not home_ip:
                verdict = "unknown"
            else:
                verdict = "leak" if vpn_ip == home_ip else "ok"
            out.append({"host": host, "container": str(check["container"]), "verdict": verdict,
                        "vpn_ip": vpn_ip, "vpn_loc": check.get("vpn_loc"), "home_ip": home_ip,
                        "routed": [str(r) for r in check.get("routed") or []],
                        "error": check.get("error") or "",
                        "stale": now - device.get("last_seen", 0) >= alerting.OFFLINE_AFTER})
    return out

@app.get("/api/netchecks")
async def get_netchecks(current_user: str = Depends(get_current_user)):
    """DNS servers, certificates and VPN containers, as last checked."""
    cert_settings = await asyncio.to_thread(certcheck.read_settings, DB_PATH)
    certs = {**cert_status.public(time.time()), "warn_days": cert_settings["warn_days"]}
    return {"dns": dns_status.public(), "certs": certs, "vpn": vpn_view()}

def _dns_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    try:
        if "name" in payload:
            name = payload["name"]
            if not isinstance(name, str) or len(name.strip()) > 253:
                raise ValueError("Enter a name to look up")
            name = name.strip().rstrip(".").lower()
            if name:
                dnscheck.build_query(name, 0)   # raises on an invalid name
            out["name"] = name
        if "expect" in payload:
            if not isinstance(payload["expect"], str):
                raise ValueError("The expected address must be text")
            out["expect"] = dnscheck.parse_expect(payload["expect"])
        if "servers" in payload:
            if not isinstance(payload["servers"], str):
                raise ValueError("Servers must be text, one per line")
            out["servers"] = dnscheck.parse_servers(payload["servers"])
    except (ValueError, dnscheck.DnsError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if "username" in payload:
        if not isinstance(payload["username"], str) or len(payload["username"]) > 128:
            raise HTTPException(status_code=400, detail="That username is too long")
        out["username"] = payload["username"].strip()
    if payload.get("password") is not None:
        if not isinstance(payload["password"], str) or len(payload["password"]) > 256:
            raise HTTPException(status_code=400, detail="That password is too long")
        out["password"] = payload["password"]
    return out

def _dns_settings_view(settings: dict) -> dict:
    view = dnscheck.public_settings(settings)
    view["servers_text"] = dnscheck.format_servers(settings["servers"])
    view["expect_text"] = ", ".join(settings["expect"])
    return view

@app.get("/api/settings/dns")
async def get_dns_settings(current_user: str = Depends(require_admin)):
    return _dns_settings_view(await asyncio.to_thread(dnscheck.read_settings, DB_PATH))

@app.put("/api/settings/dns")
async def set_dns_settings(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"enabled", "name", "expect", "servers", "username", "password"}: the
    fields present change; expect and servers are text as typed in the form.
    A password of null (or absent) keeps the stored one; "" clears it."""
    change = _dns_fields(payload)
    async with _dns_settings_lock:
        def apply():
            settings = dnscheck.read_settings(DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            dnscheck.write_settings(DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await audit_event(request, "dns_check_changed", username=current_user, actor=current_user,
                          detail=", ".join("AdGuard password" if k == "password" else k for k in changed))
        await poll_dns()
    return _dns_settings_view(settings)

@app.post("/api/dns/test")
async def test_dns(payload: dict, current_user: str = Depends(require_admin)):
    """Check the servers as typed in the form, unsaved; a blank password uses
    the saved one. Returns each server's result."""
    saved = await asyncio.to_thread(dnscheck.read_settings, DB_PATH)
    typed = _dns_fields({k: v for k, v in payload.items() if k != "enabled"})
    settings = {**saved, **{k: v for k, v in typed.items() if k != "password" or v}}
    if not settings["name"] or not settings["servers"]:
        raise HTTPException(status_code=400, detail="Enter a name to look up and at least one server")
    return {"servers": await asyncio.to_thread(_run_dns_checks, settings)}

def _cert_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "hosts" in payload:
        if not isinstance(payload["hosts"], str):
            raise HTTPException(status_code=400, detail="Hosts must be text, one per line")
        try:
            out["hosts"] = certcheck.parse_hosts(payload["hosts"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if "warn_days" in payload:
        low, high = certcheck.WARN_DAYS_RANGE
        days = payload["warn_days"]
        if not isinstance(days, int) or isinstance(days, bool) or not low <= days <= high:
            raise HTTPException(status_code=400, detail=f"Warn between {low} and {high} days ahead")
        out["warn_days"] = days
    return out

@app.get("/api/settings/certs")
async def get_cert_settings(current_user: str = Depends(require_admin)):
    settings = await asyncio.to_thread(certcheck.read_settings, DB_PATH)
    return {**settings, "hosts_text": "\n".join(settings["hosts"]),
            "service_hosts": [f"{h}" if p == 443 else f"{h}:{p}"
                              for h, p in certcheck.targets(services_list, [])]}

@app.put("/api/settings/certs")
async def set_cert_settings(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"enabled", "hosts" (text, one per line), "warn_days"}: the fields present change."""
    change = _cert_fields(payload)
    async with _cert_settings_lock:
        def apply():
            settings = certcheck.read_settings(DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            certcheck.write_settings(DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await audit_event(request, "cert_check_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
        await poll_certs()
    return await get_cert_settings(current_user)

# --- CrowdSec (admins only) --------------------------------------------------------

@app.get("/api/crowdsec")
async def get_crowdsec(limit: int = Query(200, ge=1, le=1000), current_user: str = Depends(require_admin)):
    """The latest poll, the active bans (latest-expiring first), new bans over
    time, and which banned addresses also failed to sign in here (7 days)."""
    now = time.time()
    settings = await asyncio.to_thread(crowdsec.read_settings, DB_PATH)
    tried = await asyncio.to_thread(audit.failing_ips, DB_PATH, now - 7 * 86400)
    bans = crowdsec_status.bans
    return {
        "settings": crowdsec.public_settings(settings),
        "status": crowdsec_status.public(),
        "active": len(bans),
        "bans": await asyncio.to_thread(
            with_locations, [{**b, "tried_dashboard": b["value"] in tried} for b in bans[:limit]], "value"),
        "tried_dashboard": sorted({b["value"] for b in bans if b["value"] in tried}),
        "history": await asyncio.to_thread(crowdsec.history, DB_PATH, now),
    }

# --- The map: where addresses are (geo.py) -------------------------------------------

GEO_LAYERS = {
    "bans": "Active CrowdSec bans",
    "bans_30d": "CrowdSec bans, last 30 days",
    "failures": "Failed sign-ins, last 30 days",
    "signins": "Sign-ins, last 30 days",
}

def _geo_counts(layer: str, now: float) -> Dict[str, int]:
    month = now - 30 * 86400
    if layer == "bans":
        counts: Dict[str, int] = {}
        for ban in crowdsec_status.bans:
            if ban["scope"].lower() == "ip":
                counts[ban["value"]] = counts.get(ban["value"], 0) + 1
        return counts
    if layer == "bans_30d":
        return crowdsec.counts_by_ip(DB_PATH, month)
    if layer == "failures":
        return audit.counts_by_ip(DB_PATH, ("login_failed", "login_locked", "password_check_failed"), month)
    return audit.counts_by_ip(DB_PATH, ("login_ok",), month)

@app.get("/api/geo")
async def get_geo(layer: str = "bans", current_user: str = Depends(require_admin)):
    """Addresses of one layer grouped by country and by place, for the map."""
    if layer not in GEO_LAYERS:
        raise HTTPException(status_code=400, detail=f"layer must be one of: {', '.join(GEO_LAYERS)}")

    def build():
        info = locator.info()
        counts = _geo_counts(layer, time.time())
        grouped = geo.aggregate(locator, counts) if info else {
            "countries": {}, "points": [], "unlocated": sum(counts.values()), "total": sum(counts.values())}
        return {"layer": layer, "label": GEO_LAYERS[layer], "database": info, **grouped}

    return await asyncio.to_thread(build)

def _crowdsec_fields(payload: dict) -> dict:
    """Validated changes from a settings payload; only the fields present."""
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "url" in payload:
        url = payload["url"]
        if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="The LAPI URL must start with http:// or https://")
        out["url"] = url.strip().rstrip("/")
    if payload.get("key") is not None:
        key = payload["key"]
        if not isinstance(key, str) or len(key) > 256 or any(c.isspace() for c in key.strip()):
            raise HTTPException(status_code=400, detail="That does not look like a bouncer key")
        out["key"] = key.strip()
    if "spike" in payload:
        low, high = crowdsec.SPIKE_RANGE
        spike = payload["spike"]
        if not isinstance(spike, int) or isinstance(spike, bool) or not low <= spike <= high:
            raise HTTPException(status_code=400, detail=f"The spike threshold must be {low} to {high} bans")
        out["spike"] = spike
    return out

@app.get("/api/settings/crowdsec")
async def get_crowdsec_settings(current_user: str = Depends(require_admin)):
    return crowdsec.public_settings(await asyncio.to_thread(crowdsec.read_settings, DB_PATH))

@app.put("/api/settings/crowdsec")
async def set_crowdsec_settings(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"enabled", "url", "key", "spike"}: the fields present change. A key of
    null (or absent) keeps the stored one; "" clears it."""
    change = _crowdsec_fields(payload)
    async with _crowdsec_settings_lock:
        def apply():
            settings = crowdsec.read_settings(DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            crowdsec.write_settings(DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await audit_event(request, "crowdsec_changed", username=current_user, actor=current_user,
                          detail=", ".join("bouncer key" if k == "key" else k for k in changed))
        await poll_crowdsec()
    return crowdsec.public_settings(settings)

@app.post("/api/crowdsec/test")
async def test_crowdsec(payload: dict, current_user: str = Depends(require_admin)):
    """Try the LAPI with the typed URL and key, or the saved ones for any left blank."""
    typed = _crowdsec_fields({k: payload[k] for k in ("url", "key") if payload.get(k)})
    settings = {**await asyncio.to_thread(crowdsec.read_settings, DB_PATH), **typed}
    if not settings["url"] or not settings["key"]:
        raise HTTPException(status_code=400, detail="Enter the LAPI URL and a bouncer key first")
    try:
        raw = await asyncio.to_thread(crowdsec.fetch_decisions, settings["url"], settings["key"])
    except crowdsec.LapiError as e:
        raise HTTPException(status_code=502, detail=f"CrowdSec: {e}")
    return {"ok": True, "active": len(crowdsec.normalise(raw, time.time()))}

# --- Users ----------------------------------------------------------------------
# Managed by admins. Each change asks for the admin's own password again, and
# signs the account it touches out everywhere.

def _list_users(current_user: str) -> list:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("""
            SELECT u.username, u.role, u.created_at,
                   (SELECT COUNT(*) FROM sessions s WHERE s.username = u.username AND s.expires_at > ?)
            FROM users u ORDER BY u.created_at, u.username
        """, (time.time(),)).fetchall()
    finally:
        conn.close()
    return [{"username": name, "role": role, "created_at": created, "sessions": sessions,
             "you": name == current_user} for name, role, created, sessions in rows]

def _new_user_fields(payload: dict):
    username, password = payload.get("username"), payload.get("password")
    role = payload.get("role", "viewer")
    if role not in ROLES:
        raise HTTPException(status_code=400, detail='role must be "admin" or "viewer"')
    problem = auth.username_problem(username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    username = username.strip()
    problem = auth.password_problem(password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return username, password, role

@app.get("/api/users")
async def list_users(current_user: str = Depends(require_admin)):
    return await asyncio.to_thread(_list_users, current_user)

@app.post("/api/users")
async def add_user(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"username": "hermes", "password": "...", "role": "viewer" | "admin",
    "current_password": "..."}; role defaults to viewer."""
    username, password, role = _new_user_fields(payload)
    await confirm_password(request, current_user, payload.get("current_password"), "add a user")

    def create() -> bool:
        pw_hash, salt = auth.hash_password(password)
        conn = sqlite3.connect(DB_PATH)
        try:
            with conn:
                conn.execute("INSERT INTO users (username, password_hash, salt, created_at, role) "
                             "VALUES (?, ?, ?, ?, ?)", (username, pw_hash, salt, time.time(), role))
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

    if not await asyncio.to_thread(create):
        raise HTTPException(status_code=409, detail="That username is taken")
    await audit_event(request, "user_added", username=username, actor=current_user, detail=role)
    return await asyncio.to_thread(_list_users, current_user)

@app.put("/api/users/{username}/password")
async def reset_user_password(username: str, payload: dict, request: Request,
                              current_user: str = Depends(require_admin)):
    """Set another account's password: {"new_password": "...", "current_password": "..."}."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="Change your own password from Account")
    new_password = payload.get("new_password")
    problem = auth.password_problem(new_password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    await confirm_password(request, current_user, payload.get("current_password"), "reset a password")

    def apply() -> bool:
        pw_hash, salt = auth.hash_password(new_password)
        conn = sqlite3.connect(DB_PATH)
        try:
            with conn:
                found = conn.execute("UPDATE users SET password_hash = ?, salt = ? WHERE username = ?",
                                     (pw_hash, salt, username)).rowcount
                conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
            return bool(found)
        finally:
            conn.close()

    if not await asyncio.to_thread(apply):
        raise HTTPException(status_code=404, detail="No such user")
    await audit_event(request, "user_password_reset", username=username, actor=current_user)
    return await asyncio.to_thread(_list_users, current_user)

@app.delete("/api/users/{username}")
async def remove_user(username: str, payload: dict, request: Request,
                      current_user: str = Depends(require_admin)):
    """{"current_password": "..."}. Your own account cannot be removed, so an
    admin always remains."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="You cannot remove your own account")
    await confirm_password(request, current_user, payload.get("current_password"), "remove a user")

    def remove() -> bool:
        conn = sqlite3.connect(DB_PATH)
        try:
            with conn:
                found = conn.execute("DELETE FROM users WHERE username = ?", (username,)).rowcount
                conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
            return bool(found)
        finally:
            conn.close()

    if not await asyncio.to_thread(remove):
        raise HTTPException(status_code=404, detail="No such user")
    await audit_event(request, "user_removed", username=username, actor=current_user)
    return await asyncio.to_thread(_list_users, current_user)

# Per-disk alert thresholds, kept in the settings table as
# {hostname: {mount: percent | "off"}}. A disk without an entry alerts at the
# default (THRESHOLDS.disk in frontend/js/config.js).
_disk_alerts_lock = asyncio.Lock()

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

_ignored_units_lock = asyncio.Lock()

# --- Tailscale and Dozzle ------------------------------------------------------------

@app.get("/api/tailscale")
async def get_tailscale(current_user: str = Depends(get_current_user)):
    """Every machine on the tailnet as the agents see it, and the links between
    dashboard nodes: direct, relayed or idle."""
    now = time.time()
    reports = {h: d["tailscale"] for h, d in devices.items()
               if isinstance(d.get("tailscale"), dict) and now - d.get("last_seen", 0) <= alerting.FRESH_WITHIN}
    machines = sorted(alerting.tailnet_machines(reports).values(), key=lambda m: (m.get("name") or m["dns"]).lower())
    for m in machines:
        m.pop("own", None)
    by_name = {h.lower(): h for h in devices}
    links = {}
    for host, ts in reports.items():
        for peer in ts.get("peers") or []:
            other = alerting.match_node(peer, by_name)
            if not other or other == host:
                continue
            pair = tuple(sorted((host, other)))
            state = ("offline" if not peer.get("online") else "idle" if not peer.get("active")
                     else "direct" if peer.get("direct") else "relayed")
            rank = ["offline", "idle", "direct", "relayed"]   # the worse of what the two ends see
            link = links.get(pair)
            if link is None or rank.index(state) > rank.index(link["state"]):
                links[pair] = {"a": pair[0], "b": pair[1], "state": state, "relay": peer.get("relay") or ""}
    return {"reporting": sorted(reports), "machines": machines,
            "links": sorted(links.values(), key=lambda l: (l["a"], l["b"]))}

def read_dozzle() -> dict:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'dozzle'").fetchone()
    finally:
        conn.close()
    return {"url": "", "match_host": True, **(json.loads(row[0]) if row else {})}

@app.get("/api/settings/dozzle")
async def get_dozzle(current_user: str = Depends(get_current_user)):
    """Where Dozzle is, for the "Logs" links beside each container (any account:
    the links are for everyone, and the address is no secret)."""
    return await asyncio.to_thread(read_dozzle)

@app.put("/api/settings/dozzle")
async def set_dozzle(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"url": "http://192.168.0.108:8888", "match_host": true}: "" turns the links off."""
    current = await asyncio.to_thread(read_dozzle)
    url = payload.get("url", current["url"])
    if not isinstance(url, str) or len(url) > 300:
        raise HTTPException(status_code=400, detail="The Dozzle address must start with http:// or https://")
    url = url.strip().rstrip("/")
    if url and not (url.startswith(("http://", "https://")) and urllib.parse.urlsplit(url).hostname):
        raise HTTPException(status_code=400, detail="The Dozzle address must start with http:// or https://")
    match_host = payload.get("match_host", current["match_host"])
    if not isinstance(match_host, bool):
        raise HTTPException(status_code=400, detail="match_host must be true or false")
    settings = {"url": url, "match_host": match_host}
    def save():
        conn = sqlite3.connect(DB_PATH)
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('dozzle', ?)", (json.dumps(settings),))
        finally:
            conn.close()
    await asyncio.to_thread(save)
    changed = [k for k in settings if settings[k] != current[k]]
    if changed:
        await audit_event(request, "dozzle_changed", username=current_user, actor=current_user,
                          detail=", ".join(c.replace("_", " ") for c in changed))
    return settings

@app.get("/api/settings/heartbeat")
async def get_heartbeat(current_user: str = Depends(require_admin)):
    """{"enabled", "has_url", "host", "status"}: the URL itself is never shown."""
    return heartbeat.public_settings(await asyncio.to_thread(heartbeat.read_settings, DB_PATH), heartbeat_status)

@app.put("/api/settings/heartbeat")
async def set_heartbeat(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"enabled": true, "url": "https://hc-ping.com/<uuid>"}: the fields present
    change; a url of null keeps the saved one and "" removes it."""
    change = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        change["enabled"] = payload["enabled"]
    url = payload.get("url")
    if url is not None:
        url = url.strip() if isinstance(url, str) else url
        if url != "" and not heartbeat.valid_url(url):
            raise HTTPException(status_code=400, detail="The ping URL must start with http:// or https://")
        change["url"] = url
    def apply():
        settings = heartbeat.read_settings(DB_PATH)
        changed = [k for k, v in change.items() if settings.get(k) != v]
        settings.update(change)
        if settings["enabled"] and not settings["url"]:
            raise HTTPException(status_code=400, detail="Enter the ping URL first")
        heartbeat.write_settings(DB_PATH, settings)
        return settings, changed
    settings, changed = await asyncio.to_thread(apply)
    if changed:
        heartbeat_status.__init__()   # a new URL starts with a clean slate, and is pinged on the next round
        await audit_event(request, "heartbeat_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
    return heartbeat.public_settings(settings, heartbeat_status)

@app.post("/api/heartbeat/test")
async def test_heartbeat(payload: dict, current_user: str = Depends(require_admin)):
    """Ping the typed URL (or the saved one) once: {"ok": true}, or 502 with why."""
    url = (payload.get("url") or "").strip() if isinstance(payload.get("url"), str) else ""
    if url and not heartbeat.valid_url(url):
        raise HTTPException(status_code=400, detail="The ping URL must start with http:// or https://")
    url = url or (await asyncio.to_thread(heartbeat.read_settings, DB_PATH))["url"]
    if not url:
        raise HTTPException(status_code=400, detail="Enter the ping URL first")
    try:
        await asyncio.to_thread(heartbeat.ping, url)
    except heartbeat.HeartbeatError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "host": heartbeat.host_of(url)}

@app.get("/api/settings/ignored-units")
async def get_ignored_units(current_user: str = Depends(get_current_user)):
    return await asyncio.to_thread(read_ignored_units)

@app.put("/api/settings/ignored-units")
async def set_ignored_unit(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"hostname": "griffin", "unit": "foo.service", "ignored": true}: a failed unit
    that should not alert (or should again). Ignoring closes its alert quietly."""
    hostname, unit, ignored = payload.get("hostname"), payload.get("unit"), payload.get("ignored")
    if not isinstance(hostname, str) or not 0 < len(hostname) <= 200 or not isinstance(unit, str) \
            or not re.fullmatch(r"[\w@:.\\-]{1,200}", unit) or not isinstance(ignored, bool):
        raise HTTPException(status_code=400, detail="Give hostname, a unit name and ignored: true or false")
    async with _ignored_units_lock:
        def apply():
            current = read_ignored_units()
            units = set(current.get(hostname) or [])
            (units.add if ignored else units.discard)(unit)
            if units:
                current[hostname] = sorted(units)
            else:
                current.pop(hostname, None)
            conn = sqlite3.connect(DB_PATH)
            try:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ignored_units', ?)",
                                 (json.dumps(current),))
            finally:
                conn.close()
            return current
        current = await asyncio.to_thread(apply)
    if ignored:
        await handle_alert_events(alert_engine.dismiss(time.time(), f"unit:{hostname}:{unit}", "ignored"))
    await audit_event(request, "units_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: {'ignored' if ignored else 'watching'} {unit}")
    return current

@app.get("/api/settings/disk-alerts")
async def get_disk_alerts(current_user: str = Depends(get_current_user)):
    return await asyncio.to_thread(read_disk_alerts)

@app.put("/api/settings/disk-alerts")
async def set_disk_alert(payload: dict, current_user: str = Depends(require_admin)):
    """Set one disk's threshold: a percent from 50 to 99, "off", or null for the default."""
    hostname, mount, trip = payload.get("hostname"), payload.get("mount"), payload.get("trip")
    if not isinstance(hostname, str) or not hostname or not isinstance(mount, str) or not mount:
        raise HTTPException(status_code=400, detail="hostname and mount are required")
    valid_percent = isinstance(trip, (int, float)) and not isinstance(trip, bool) and 50 <= trip <= 99
    if trip is not None and trip != "off" and not valid_percent:
        raise HTTPException(status_code=400, detail='trip must be 50-99, "off" or null')

    def write():
        alerts = read_disk_alerts()
        host = alerts.setdefault(hostname, {})
        if trip is None:
            host.pop(mount, None)
        else:
            host[mount] = trip
        if not host:
            alerts.pop(hostname)
        conn = sqlite3.connect(DB_PATH)
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('disk_alerts', ?)",
                         (json.dumps(alerts),))
        conn.close()
        return alerts

    # Read-modify-write: two changes at once must not drop one of them.
    async with _disk_alerts_lock:
        alerts = await asyncio.to_thread(write)
    await broadcast("disk_alerts", alerts)
    return alerts

@app.get("/api/mutes")
async def get_mutes(current_user: str = Depends(get_current_user)):
    return mutes.public(node_mutes)

@app.put("/api/mutes/{hostname}")
async def mute_node(hostname: str, payload: dict, current_user: str = Depends(require_admin)):
    """Mute a node's alerts: {"minutes": 60}, or {"until_back": true} for until
    it has gone down and come back (a reboot)."""
    if hostname not in devices:
        raise HTTPException(status_code=404, detail="Unknown device")
    now = time.time()
    if payload.get("until_back") is True:
        node_mutes[hostname] = mutes.until_back(now, devices[hostname])
    else:
        minutes = payload.get("minutes")
        if not (isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
                and 1 <= minutes <= mutes.LONGEST / 60):
            raise HTTPException(status_code=400, detail='Send "minutes" (1 to 10080) or "until_back": true')
        node_mutes[hostname] = mutes.timed(now, minutes * 60)
    await save_mutes()
    await refresh_mutes()
    return mutes.public(node_mutes)

@app.delete("/api/mutes/{hostname}")
async def unmute_node(hostname: str, current_user: str = Depends(require_admin)):
    if node_mutes.pop(hostname, None) is not None:
        await save_mutes()
        await refresh_mutes()
    return mutes.public(node_mutes)

@app.get("/api/alerts")
async def get_alerts(current_user: str = Depends(get_current_user)):
    history = await asyncio.to_thread(alerting.recent_alerts, DB_PATH)
    return {"active": alert_engine.snapshot(), "history": history}

@app.post("/api/alerts/{alert_id}/ack")
async def acknowledge_alert(alert_id: int, current_user: str = Depends(require_admin)):
    """Mark an open alert as seen: no more reminders. It still resolves as usual."""
    return await _set_ack(alert_id, current_user)

@app.delete("/api/alerts/{alert_id}/ack")
async def unacknowledge_alert(alert_id: int, current_user: str = Depends(require_admin)):
    return await _set_ack(alert_id, None)

async def _set_ack(alert_id: int, by: Optional[str]):
    alert = alert_engine.acknowledge(alert_id, by, time.time())
    if alert is None:
        raise HTTPException(status_code=404, detail="No open alert with that id")
    await asyncio.to_thread(alerting.log_ack, DB_PATH, alert)
    await broadcast("alerts", alert_engine.snapshot())
    return alert

@app.get("/api/weekly-report")
async def preview_weekly_report(current_user: str = Depends(require_admin)):
    """The report as it would go out now: {"title", "message"}."""
    title, message = await asyncio.to_thread(build_weekly_report, time.time())
    return {"title": title, "message": message}

@app.post("/api/weekly-report/send")
async def send_weekly_report_now(current_user: str = Depends(require_admin)):
    """Send it now, to every channel; the scheduled one still goes out on its day."""
    await send_weekly_report(time.time())
    return {"ok": True}

@app.get("/api/settings/notifications")
async def get_notification_settings(current_user: str = Depends(require_admin)):
    return alerting.public_settings(await asyncio.to_thread(alerting.read_settings, DB_PATH))

def _is_http_url(value) -> bool:
    return isinstance(value, str) and (value == "" or value.startswith(("http://", "https://")))

@app.put("/api/settings/notifications")
async def set_notification_settings(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """Update the fields present. A token of null (or absent) keeps the stored one; "" clears it."""
    ntfy = payload.get("ntfy") or {}
    telegram = payload.get("telegram") or {}
    if "url" in ntfy and not _is_http_url(ntfy["url"]):
        raise HTTPException(status_code=400, detail="The ntfy URL must start with http:// or https://")
    if ntfy.get("token") is not None and not isinstance(ntfy["token"], str):
        raise HTTPException(status_code=400, detail="The ntfy token must be text")
    for channel in (ntfy, telegram):
        if "enabled" in channel and not isinstance(channel["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
    tg_token = telegram.get("token")
    if tg_token is not None and not (isinstance(tg_token, str)
                                     and (tg_token.strip() == "" or alerting.TELEGRAM_TOKEN.match(tg_token.strip()))):
        raise HTTPException(status_code=400, detail="That does not look like a bot token from @BotFather")
    if "chat_id" in telegram and not (isinstance(telegram["chat_id"], str)
                                      and (telegram["chat_id"].strip() == ""
                                           or alerting.TELEGRAM_CHAT.match(telegram["chat_id"].strip()))):
        raise HTTPException(status_code=400, detail="The chat ID should be a number such as 123456789")
    if "click_url" in payload and not _is_http_url(payload["click_url"]):
        raise HTTPException(status_code=400, detail="The dashboard link must start with http:// or https://")
    hour = payload.get("digest_hour", "unset")
    if hour != "unset" and hour is not None and not (isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23):
        raise HTTPException(status_code=400, detail="digest_hour must be 0-23 or null")

    remind = payload.get("remind_every", "unset")
    if remind != "unset" and remind not in alerting.REMIND_CHOICES:
        raise HTTPException(status_code=400, detail="remind_every must be null, 1800, 3600, 7200 or 14400")
    day = payload.get("weekly_day", "unset")
    if day != "unset" and day is not None and not (isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 6):
        raise HTTPException(status_code=400, detail="weekly_day must be 0 (Monday) to 6 (Sunday) or null")
    weekly_hour = payload.get("weekly_hour", "unset")
    if weekly_hour != "unset" and not (isinstance(weekly_hour, int) and not isinstance(weekly_hour, bool)
                                       and 0 <= weekly_hour <= 23):
        raise HTTPException(status_code=400, detail="weekly_hour must be 0-23")
    SIMPLE = ("click_url", "digest_hour", "remind_every", "weekly_day", "weekly_hour")

    changed: List[str] = []

    def change(settings):
        before = json.loads(json.dumps({k: settings[k] for k in ("ntfy", "telegram", *SIMPLE)}))
        _apply(settings)
        for channel in ("ntfy", "telegram"):
            changed.extend(f"{channel} {field}" for field in sorted(settings[channel])
                           if settings[channel][field] != before[channel].get(field))
        changed.extend(f for f in SIMPLE if settings[f] != before[f])

    def _apply(settings):
        for field in ("url", "enabled"):
            if field in ntfy:
                settings["ntfy"][field] = ntfy[field].strip() if field == "url" else ntfy[field]
        if ntfy.get("token") is not None:
            settings["ntfy"]["token"] = ntfy["token"].strip()
        if "enabled" in telegram:
            settings["telegram"]["enabled"] = telegram["enabled"]
        if "chat_id" in telegram:
            settings["telegram"]["chat_id"] = telegram["chat_id"].strip()
        if tg_token is not None:
            settings["telegram"]["token"] = tg_token.strip()
        if "click_url" in payload:
            settings["click_url"] = payload["click_url"].strip()
        if hour != "unset":
            settings["digest_hour"] = hour
        if remind != "unset":
            settings["remind_every"] = remind
        if day != "unset":
            settings["weekly_day"] = day
        if weekly_hour != "unset":
            settings["weekly_hour"] = weekly_hour

    saved = await update_notification_settings(change)
    if changed:
        # Field names only: tokens and topic URLs are secrets.
        await audit_event(request, "notifications_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed).replace("_", " "))
    return alerting.public_settings(saved)

def _typed_or_saved(payload: dict, field: str, saved: str) -> str:
    value = payload.get(field)
    return value.strip() if isinstance(value, str) and value.strip() else saved

@app.post("/api/notifications/test")
async def send_test_notification(payload: dict, current_user: str = Depends(require_admin)):
    """Send a test to one channel ("ntfy" unless "channel" says "telegram"). Values
    typed into the form are used, unsaved; anything left blank falls back to the
    saved settings, the token included."""
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    channel = payload.get("channel", "ntfy")
    title, message = "Test from Wyrmwatch", "Alerts from your dashboard will arrive here."
    try:
        if channel == "telegram":
            saved = settings["telegram"]
            token = _typed_or_saved(payload, "token", saved["token"])
            chat_id = _typed_or_saved(payload, "chat_id", saved["chat_id"])
            if not token or not chat_id:
                raise HTTPException(status_code=400, detail="Enter the bot token and pick a chat first")
            await asyncio.to_thread(alerting.telegram_send, token, chat_id, title, message, "resolved",
                                    settings["click_url"])
        elif channel == "ntfy":
            url = _typed_or_saved(payload, "url", settings["ntfy"]["url"])
            if not url:
                raise HTTPException(status_code=400, detail="Set the ntfy topic URL first")
            token = _typed_or_saved(payload, "token", settings["ntfy"]["token"])
            await asyncio.to_thread(alerting.ntfy_publish, url, token, title, message, "resolved",
                                    settings["click_url"])
        else:
            raise HTTPException(status_code=400, detail='channel must be "ntfy" or "telegram"')
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}

@app.post("/api/notifications/telegram/chats")
async def find_telegram_chats(payload: dict, current_user: str = Depends(require_admin)):
    """Chats that recently messaged the bot (typed token, or the saved one)."""
    settings = await asyncio.to_thread(alerting.read_settings, DB_PATH)
    token = _typed_or_saved(payload, "token", settings["telegram"]["token"])
    if not token:
        raise HTTPException(status_code=400, detail="Enter the bot token first")
    try:
        return {"chats": await asyncio.to_thread(alerting.telegram_chats, token)}
    except Exception as e:
        return {"chats": [], "error": str(e)}

# --- Check-ins (checkins.py) ---------------------------------------------------

CHECKIN_EVERY = (60, 31 * 86400)   # seconds: a minute to a month
CHECKIN_GRACE = (60, 7 * 86400)

def _checkin_fields(payload: dict, partial: bool) -> dict:
    fields = {}
    if "name" in payload or not partial:
        name = payload.get("name")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60:
            raise HTTPException(status_code=400, detail="Give the check-in a name of up to 60 characters")
        fields["name"] = name.strip()
    for field, (low, high) in (("every", CHECKIN_EVERY), ("grace", CHECKIN_GRACE)):
        if field in payload or not partial:
            value = payload.get(field)
            if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                raise HTTPException(status_code=400, detail=f"{field} must be {low} to {high} seconds")
            fields[field] = value
    return fields

@app.get("/api/checkins")
async def get_checkins(current_user: str = Depends(get_current_user)):
    checks = await asyncio.to_thread(checkins.list_all, DB_PATH, time.time())
    if await asyncio.to_thread(user_role, current_user) != "admin":
        for check in checks:
            check.pop("token", None)   # the token alone is enough to report in
    return checks

@app.post("/api/checkins")
async def add_checkin(payload: dict, current_user: str = Depends(require_admin)):
    """{"name": "Backup to OCI", "every": 86400, "grace": 3600}, in seconds."""
    fields = _checkin_fields(payload, partial=False)
    check = await asyncio.to_thread(checkins.create, DB_PATH, fields["name"], fields["every"],
                                    fields["grace"], time.time())
    check["state"] = "new"
    return check

@app.put("/api/checkins/{check_id}")
async def edit_checkin(check_id: int, payload: dict, current_user: str = Depends(require_admin)):
    check = await asyncio.to_thread(checkins.update, DB_PATH, check_id, _checkin_fields(payload, partial=True))
    if check is None:
        raise HTTPException(status_code=404, detail="Unknown check-in")
    check["state"] = checkins.state(check, time.time())
    await check_checkins_now()   # a longer period can make a late one on time
    return check

@app.delete("/api/checkins/{check_id}")
async def remove_checkin(check_id: int, current_user: str = Depends(require_admin)):
    if not await asyncio.to_thread(checkins.delete, DB_PATH, check_id):
        raise HTTPException(status_code=404, detail="Unknown check-in")
    await check_checkins_now()   # closes its alert, if it had one
    return {"status": "ok"}

@app.api_route("/ping/{token}", methods=["GET", "POST", "HEAD"])
@app.api_route("/ping/{token}/{outcome}", methods=["GET", "POST", "HEAD"])
async def checkin_ping(token: str, request: Request, outcome: str = "ok"):
    """Called by a job: /ping/<token> when it worked, /ping/<token>/fail when
    it did not. The token is the only key, so these need no session. A
    failure's request body (the end of a log, say) goes into the alert."""
    if outcome not in ("ok", "fail"):
        raise HTTPException(status_code=404, detail="Use /ping/<token> or /ping/<token>/fail")
    note = (await request.body()).decode("utf-8", "replace").strip() if outcome == "fail" else ""
    if not await asyncio.to_thread(checkins.ping, DB_PATH, token, outcome == "ok", note, time.time()):
        raise HTTPException(status_code=404, detail="Unknown check-in")
    await check_checkins_now()   # a failure alerts now, not at the next check
    return PlainTextResponse("OK\n")

# --- Backups of this database (backups.py) -------------------------------------

_snapshot_lock = asyncio.Lock()

@app.get("/api/backup")
async def get_backup(current_user: str = Depends(require_admin)):
    return await asyncio.to_thread(backups.status, DB_PATH)

@app.post("/api/backup/key")
async def rotate_backup_key(request: Request, current_user: str = Depends(require_admin)):
    """A new backup key; the node keeping backups needs it before its next run."""
    await asyncio.to_thread(backups.key, DB_PATH, True)
    await audit_event(request, "backup_key_rotated", username=current_user, actor=current_user)
    return await asyncio.to_thread(backups.status, DB_PATH)

@app.get("/api/backup/snapshot")
async def backup_snapshot(request: Request):
    """For the node keeping backups, by the backup key: a gzipped,
    integrity-checked copy of the database, with its SHA-256 in
    X-Backup-SHA256 so the receiver can check the download."""
    if not backups.key_matches(DB_PATH, request.headers.get("X-Backup-Key")):
        raise HTTPException(status_code=401, detail="Wrong or missing backup key")
    return await _snapshot_response()

@app.post("/api/backup/download")
async def backup_download(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """The same copy for a browser: {"current_password": "..."}. The database
    holds every secret here (password hashes, tokens, keys), so a session
    alone is not enough to take it away."""
    await confirm_password(request, current_user, payload.get("current_password"), "download the database")
    response = await _snapshot_response()
    await audit_event(request, "backup_downloaded", username=current_user, actor=current_user)
    return response

async def _snapshot_response() -> FileResponse:
    async with _snapshot_lock:   # one at a time: each reads the whole database
        try:
            path, digest, size = await asyncio.to_thread(
                backups.snapshot, DB_PATH, os.path.join(os.path.dirname(DB_PATH), ".backup-tmp"))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not make a snapshot: {e}")
    return FileResponse(path, media_type="application/gzip",
                        filename=f"homelab-dashboard-{time.strftime('%Y-%m-%d')}.db.gz",
                        headers={"X-Backup-SHA256": digest},
                        background=BackgroundTask(os.remove, path))

@app.post("/api/backup/report")
async def backup_report(payload: dict, request: Request):
    """How a node's backup went: {"ok": true, "detail": "...", "host": "haziq-apu2"}."""
    if not backups.key_matches(DB_PATH, request.headers.get("X-Backup-Key")):
        raise HTTPException(status_code=401, detail="Wrong or missing backup key")
    ok, detail, host = payload.get("ok"), payload.get("detail", ""), payload.get("host")
    if not isinstance(ok, bool) or not isinstance(detail, str) or not isinstance(host, str) or not host.strip():
        raise HTTPException(status_code=400, detail='Send "ok" (true or false), "detail" and "host"')
    await asyncio.to_thread(backups.record, DB_PATH, ok, detail.strip(), host.strip(), time.time())
    await check_checkins_now()   # a failed backup alerts now
    return {"status": "ok"}

@app.get("/api/auth/agent-key")
async def get_agent_key_endpoint(current_user: str = Depends(require_admin)):
    return {"agent_auth_key": get_agent_auth_key()}

# --- Agent key rotation --------------------------------------------------------
# A new key can leave the old one working for a while, so nodes can be moved
# over one by one instead of all dropping off at once. Kept in the settings
# table as agent_key_previous: {"key": ..., "until": epoch seconds}.

AGENT_KEY_GRACE_HOURS = (0, 24)    # choices offered: cut the old key off now, or keep it a day
old_key_hosts: set = set()         # nodes whose latest report used the old key

def read_previous_agent_key(now: float) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT value FROM settings WHERE key = 'agent_key_previous'").fetchone()
    conn.close()
    previous = json.loads(row[0]) if row else None
    return previous if previous and previous.get("until", 0) > now else None

def agent_key_status(now: float) -> dict:
    previous = read_previous_agent_key(now)
    return {
        "previous_valid_until": previous["until"] if previous else None,
        "on_old_key": sorted(old_key_hosts) if previous else [],
    }

@app.get("/api/agent-key/status")
async def get_agent_key_status(current_user: str = Depends(require_admin)):
    return await asyncio.to_thread(agent_key_status, time.time())

@app.post("/api/agent-key/rotate")
async def rotate_agent_key(payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """A new agent key: {"current_password": "...", "keep_old_hours": 24 | 0}.
    Every node needs the new key; with keep_old_hours the old one still works
    for that long, otherwise nodes drop off until they have the new one."""
    keep = payload.get("keep_old_hours", 0)
    if keep not in AGENT_KEY_GRACE_HOURS or isinstance(keep, bool):
        raise HTTPException(status_code=400, detail="keep_old_hours must be 0 or 24")
    await confirm_password(request, current_user, payload.get("current_password"), "rotate the agent key")

    def rotate():
        now = time.time()
        old, new = get_agent_auth_key(), secrets.token_hex(16)
        conn = sqlite3.connect(DB_PATH)
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('agent_auth_key', ?)", (new,))
            if keep and old:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('agent_key_previous', ?)",
                             (json.dumps({"key": old, "until": now + keep * 3600}),))
            else:
                conn.execute("DELETE FROM settings WHERE key = 'agent_key_previous'")
        conn.close()
        return new

    new_key = await asyncio.to_thread(rotate)
    await audit_event(request, "agent_key_rotated", username=current_user, actor=current_user,
                      detail=f"old key kept {keep} h" if keep else "old key cut off")
    # Every node reported with the old key until now; each drops off this list
    # with its first report on the new one.
    old_key_hosts.clear()
    old_key_hosts.update(devices)
    return {"agent_auth_key": new_key, **await asyncio.to_thread(agent_key_status, time.time())}


# Secured Dashboard Metrics Endpoints

@app.get("/api/inventory")
async def get_inventory(current_user: str = Depends(get_current_user)):
    """Per node: the memory, threads, GPU and mounts it is watched for, which are
    missing now, its clock against the server's, and when it last booted."""
    now = time.time()
    out = {}
    for host, device in devices.items():
        view = hardware.view(host, device)
        up = device.get("uptime")
        view["clock_offset"] = device.get("clock_offset")
        view["booted"] = device.get("last_seen", now) - up if isinstance(up, (int, float)) else None
        out[host] = view
    return out

@app.post("/api/inventory/{hostname}/accept")
async def accept_inventory(hostname: str, payload: dict, request: Request, current_user: str = Depends(require_admin)):
    """{"item": "mem" | "cores" | "gpu" | "mount:<path>"}: take the node as it is now
    for that item (less memory, a disk retired). Its alert closes without a notice."""
    item = payload.get("item")
    if not isinstance(item, str) or not hardware.accept(hostname, item, devices.get(hostname), time.time()):
        raise HTTPException(status_code=404, detail="Nothing like that is watched on this node")
    await handle_alert_events(alert_engine.dismiss(time.time(), f"hw:{hostname}:{item}"))
    await asyncio.to_thread(hardware.save, DB_PATH)
    await audit_event(request, "hardware_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: accepted {alerting.hardware_name(item)}")
    return hardware.view(hostname, devices.get(hostname))

@app.put("/api/inventory/{hostname}/memory")
async def set_expected_memory(hostname: str, payload: dict, request: Request,
                              current_user: str = Depends(require_admin)):
    """{"expected_gb": 16} or {"expected_gb": null} to go back to learning it."""
    gb = payload.get("expected_gb")
    if gb is not None and (not isinstance(gb, (int, float)) or isinstance(gb, bool) or not 0.5 <= gb <= 16384):
        raise HTTPException(status_code=400, detail="expected_gb must be a size in GB, or null")
    if hostname not in devices:
        raise HTTPException(status_code=404, detail="Unknown device")
    hardware.set_expected_memory(hostname, gb, time.time())
    await asyncio.to_thread(hardware.save, DB_PATH)
    await audit_event(request, "hardware_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: expected memory {f'{gb:g} GB' if gb else 'learned'}")
    await check_hardware_now()
    return hardware.view(hostname, devices.get(hostname))

@app.get("/api/updates/check")
async def get_update_check(current_user: str = Depends(get_current_user)):
    """The latest "check now" request: {"id", "by", "nodes"} (the nodes online
    when it was made); "id" is null when there has been none since a restart."""
    return update_check_view()

@app.post("/api/updates/check")
async def request_update_check(current_user: str = Depends(require_admin)):
    """Ask every node to check for OS and container image updates now."""
    now = time.time()
    last = update_check["id"]
    if last is not None and now - last < UPDATE_CHECK_COOLDOWN:
        raise HTTPException(status_code=429, detail=f"A check was asked for {int(now - last)} s ago; "
                                                    f"try again in {int(UPDATE_CHECK_COOLDOWN - (now - last)) + 1} s")
    online = sorted(h for h, d in devices.items() if now - d.get("last_seen", 0) < OFFLINE_THRESHOLD)
    update_check.update(id=round(now, 3), by=current_user, nodes=online)
    view = update_check_view()
    await broadcast("update_check", view)
    return view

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

@app.post("/api/report")
async def report_metrics(data: dict, x_agent_key: str = Header(None)):
    stored_key = get_agent_auth_key()
    on_new_key = bool(x_agent_key and stored_key and secrets.compare_digest(x_agent_key, stored_key))
    if not on_new_key:
        previous = await asyncio.to_thread(read_previous_agent_key, time.time()) if x_agent_key else None
        if not previous or not secrets.compare_digest(x_agent_key, previous["key"]):
            raise HTTPException(status_code=401, detail="Unauthorized agent key")

    hostname = data.get("hostname")
    if not hostname:
        return {"status": "error", "message": "Missing hostname"}
    if on_new_key:
        old_key_hosts.discard(hostname)
    else:
        old_key_hosts.add(hostname)
    
    current_time = time.time()
    # Preserving latency from background ping loop if already present
    if hostname in devices and "latency" in devices[hostname]:
        data["latency"] = devices[hostname]["latency"]
    else:
        data["latency"] = None
        
    # A muted node back after a gap (a reboot, say) starts its mute's grace period.
    previous_report = devices.get(hostname, {}).get("last_seen")
    if hostname in node_mutes and mutes.note_report(node_mutes[hostname], previous_report, current_time):
        await save_mutes()

    # The agent's own clock against ours (agents send the time they sent it).
    sent_at = data.pop("sent_at", None)
    if isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool) and math.isfinite(sent_at):
        data["clock_offset"] = round(sent_at - current_time, 1)
    data["reboot_required"] = clean_reboot_required(data.get("reboot_required"), data.get("clock_offset"))
    restart = alerting.rebooted(devices.get(hostname), data, current_time)
    if restart:
        await notify_reboot(hostname, restart)
    if data.get("oom_kills"):
        await note_oom_kills(hostname, data["oom_kills"], data.get("docker_containers") or [], current_time)

    data["last_seen"] = current_time
    devices[hostname] = data
    hardware.observe(hostname, data, current_time)
    
    enriched = get_device_status(data, current_time)
    await broadcast("metrics", enriched)
    reply = {"status": "ok"}
    if update_check["id"] is not None:
        reply["check_updates"] = update_check["id"]   # agents older than this ignore it
    return reply

@app.get("/api/devices")
async def get_devices(current_user: str = Depends(get_current_user)):
    current_time = time.time()
    return {
        name: get_device_status(info, current_time)
        for name, info in devices.items()
    }

@app.delete("/api/devices/{hostname}")
async def forget_device(hostname: str, current_user: str = Depends(require_admin)):
    """Drop a retired or renamed node. One still running an agent comes back."""
    if devices.pop(hostname, None) is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    old_key_hosts.discard(hostname)
    hardware.forget(hostname)
    await asyncio.to_thread(hardware.save, DB_PATH)
    await persist_devices_snapshot()

    def drop_history():
        conn = sqlite3.connect(DB_PATH)
        with conn:
            conn.execute("DELETE FROM node_log WHERE hostname = ?", (hostname,))
        conn.close()
    await asyncio.to_thread(drop_history)
    await broadcast("removed", {"hostname": hostname})
    return {"status": "ok"}

# Window and bucket size in seconds for each history range.
HISTORY_RANGES = {"6h": (21600, 60), "24h": (86400, 300), "7d": (604800, 1800), "30d": (2592000, 7200)}

@app.get("/api/devices/{hostname}/history")
async def get_device_history(hostname: str, range: str = "6h", current_user: str = Depends(get_current_user)):
    """One node's CPU, memory and network over a range, bucketed like /api/power-history."""
    span, interval = HISTORY_RANGES.get(range, HISTORY_RANGES["6h"])

    def fetch_data():
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute(f"""
            SELECT CAST(timestamp / ? AS INTEGER) * ? AS grp, {', '.join(f'AVG({c})' for c in FLEET_COLUMNS)}
            FROM node_log
            WHERE hostname = ? AND timestamp >= ?
            GROUP BY grp
            ORDER BY grp ASC
        """, (interval, interval, hostname, time.time() - span)).fetchall()
        conn.close()
        return [
            {"time": r[0], **{c: (round(v, 1) if v is not None else None) for c, v in zip(FLEET_COLUMNS, r[1:])}}
            for r in rows
        ]

    return await asyncio.to_thread(fetch_data)

@app.get("/api/power-history")
async def get_power_history(range: str = "6h", current_user: str = Depends(get_current_user)):
    current_time = time.time()
    
    # 6h range defaults to the in-memory array for speed
    if range == "6h":
        return power_history
        
    def fetch_data():
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            
            span, interval = HISTORY_RANGES.get(range, HISTORY_RANGES["6h"])
            start_time = current_time - span

            cursor.execute(f"""
                SELECT CAST(timestamp / ? AS INTEGER) * ? as grp, AVG(power),
                       {', '.join(f'AVG({c})' for c in FLEET_COLUMNS)}
                FROM power_log
                WHERE timestamp >= ?
                GROUP BY grp
                ORDER BY grp ASC
            """, (interval, interval, start_time))
            rows = cursor.fetchall()
            conn.close()
            
            return [
                {
                    "time": r[0],
                    "power": round(r[1], 1) if r[1] is not None else 0.0,
                    **{c: (round(v, 1) if v is not None else None) for c, v in zip(FLEET_COLUMNS, r[2:])},
                }
                for r in rows
            ]
        except Exception as query_err:
            print(f"Error querying power history database: {query_err}")
            return []

    return await asyncio.to_thread(fetch_data)

@app.get("/api/lab-power")
async def get_lab_power(current_user: str = Depends(get_current_user)):
    """Fleet draw averaged over trailing windows.

    The header's cost is a projection of this instant, so it swings with
    whatever the lab happens to be doing; these means are what it settles to.
    A 0 W sample is left out: nothing reported during that minute, not a lab
    drawing nothing, and keeping it would drag every average down."""

    def fetch_data():
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            now = time.time()
            out = {}
            for label, span in (("24h", 86400), ("7d", 604800), ("30d", 2592000)):
                count, average = cursor.execute(
                    "SELECT COUNT(*), AVG(power) FROM power_log "
                    "WHERE timestamp >= ? AND power > 0", (now - span,)).fetchone()
                out[f"avg_{label}"] = round(average, 1) if average is not None else None
                out[f"samples_{label}"] = count
            conn.close()
            return out
        except Exception as query_err:
            print(f"Error querying lab power averages: {query_err}")
            return {}

    return await asyncio.to_thread(fetch_data)

# Window per uptime range; each is split into this many slots for the bar.
SERVICE_RANGES = {"24h": 86400, "7d": 604800, "30d": 2592000}
SERVICE_SLOTS = 48

@app.get("/api/services/history")
async def get_services_history(range: str = "24h", current_user: str = Depends(get_current_user)):
    """Uptime per service over a range: an overall percentage plus one entry per
    slot (share of probes answered and mean latency of the answered ones).
    A slot with no probes is null, e.g. while the dashboard server was down."""
    span = SERVICE_RANGES.get(range, SERVICE_RANGES["24h"])
    slot = span / SERVICE_SLOTS
    start = time.time() - span

    def fetch_data():
        conn = sqlite3.connect(DB_PATH)
        rows = conn.execute("""
            SELECT name, MIN(CAST((timestamp - ?) / ? AS INTEGER), ?) AS i,
                   SUM(online), COUNT(*), AVG(CASE WHEN online THEN latency END)
            FROM service_log
            WHERE timestamp >= ?
            GROUP BY name, i
        """, (start, slot, SERVICE_SLOTS - 1, start)).fetchall()
        conn.close()

        out = {}
        for name, i, up, total, latency in rows:
            entry = out.setdefault(name, {"slots": [None] * SERVICE_SLOTS, "up": 0, "total": 0})
            entry["slots"][i] = {
                "start": start + i * slot,
                "up": up / total,
                "latency": round(latency, 1) if latency is not None else None,
            }
            entry["up"] += up
            entry["total"] += total
        return {
            name: {"uptime": round(100.0 * e["up"] / e["total"], 2), "slots": e["slots"], "slot_seconds": slot}
            for name, e in out.items()
        }

    return await asyncio.to_thread(fetch_data)

@app.get("/api/services")
async def get_services_endpoint(current_user: str = Depends(get_current_user)):
    return get_sanitized_services()

STREAM_SESSION_RECHECK = 30   # seconds
stream_tickets = auth.StreamTickets()

@app.post("/api/stream/ticket")
async def stream_ticket(authorization: str = Header(None), current_user: str = Depends(get_current_user)):
    """A single-use ticket, good for 30 seconds, to open /api/stream with."""
    ticket = stream_tickets.issue(auth.session_key(bearer_token(authorization)), time.time())
    return {"ticket": ticket, "expires_in": auth.StreamTickets.LIFETIME}

@app.get("/api/stream")
async def message_stream(request: Request, ticket: str = Query(None)):
    session = stream_tickets.redeem(ticket, time.time())
    if not session or not await asyncio.to_thread(verify_session_key, session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized stream connection"
        )
        
    queue = asyncio.Queue()
    listeners.append(queue)
    
    current_time = time.time()
    initial_state = [
        get_device_status(info, current_time)
        for info in devices.values()
    ]
    initial_services = get_sanitized_services()
    
    async def event_generator():
        try:
            yield f"event: init\ndata: {json.dumps(initial_state)}\n\n"
            yield f"event: services_init\ndata: {json.dumps(initial_services)}\n\n"
            yield f"event: alerts\ndata: {json.dumps(alert_engine.snapshot())}\n\n"
            yield f"event: mutes\ndata: {json.dumps(mutes.public(node_mutes))}\n\n"

            checked = time.time()
            while True:
                if await request.is_disconnected():
                    break
                # A stream outlives the request that opened it: end it once its
                # session is signed out, expires or loses its password.
                if time.time() - checked >= STREAM_SESSION_RECHECK:
                    checked = time.time()
                    if not await asyncio.to_thread(verify_session_key, session):
                        break
                    # An open dashboard counts as using the session.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(session_store.touch, DB_PATH, session, client_ip(request),
                                                request.headers.get("user-agent", ""), checked)
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield data
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if queue in listeners:
                listeners.remove(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")

# Mount frontend static files
backend_dir = os.path.dirname(os.path.abspath(__file__))
frontend_dir = os.path.abspath(os.path.join(backend_dir, "../frontend"))

if os.path.exists(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="static")
else:
    print(f"Warning: Static files directory '{frontend_dir}' not found.")
