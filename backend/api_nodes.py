"""Agent reports, devices and their history, hardware watch, update checks, power, services and the live stream.

Endpoints only: shared state and helpers live in main.py and are read
from it at call time.
"""

import asyncio
import contextlib
import json
import math
import secrets
import sqlite3
import time

from fastapi import APIRouter, Request, Header, Query, HTTPException, Depends, status
from fastapi.responses import StreamingResponse

import auth
import alerting
import mutes
import report_shape
import lan_auth
import sessions as session_store

import main

router = APIRouter()

# Secured Dashboard Metrics Endpoints

@router.get("/api/inventory")
async def get_inventory(current_user: str = Depends(main.get_current_user)):
    """Per node: the memory, threads, GPU and mounts it is watched for, which are
    missing now, its clock against the server's, and when it last booted."""
    now = time.time()
    out = {}
    for host, device in main.devices.items():
        view = main.hardware.view(host, device)
        up = device.get("uptime")
        view["clock_offset"] = device.get("clock_offset")
        view["booted"] = device.get("last_seen", now) - up if isinstance(up, (int, float)) else None
        out[host] = view
    return out

@router.post("/api/inventory/{hostname}/accept")
async def accept_inventory(hostname: str, payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"item": "mem" | "cores" | "gpu" | "mount:<path>"}: take the node as it is now
    for that item (less memory, a disk retired). Its alert closes without a notice."""
    item = payload.get("item")
    if not isinstance(item, str) or not main.hardware.accept(hostname, item, main.devices.get(hostname), time.time()):
        raise HTTPException(status_code=404, detail="Nothing like that is watched on this node")
    await main.handle_alert_events(main.alert_engine.dismiss(time.time(), f"hw:{hostname}:{item}"))
    await asyncio.to_thread(main.hardware.save, main.DB_PATH)
    await main.audit_event(request, "hardware_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: accepted {alerting.hardware_name(item)}")
    return main.hardware.view(hostname, main.devices.get(hostname))

@router.put("/api/inventory/{hostname}/memory")
async def set_expected_memory(hostname: str, payload: dict, request: Request,
                              current_user: str = Depends(main.require_admin)):
    """{"expected_gb": 16} or {"expected_gb": null} to go back to learning it."""
    gb = payload.get("expected_gb")
    if gb is not None and (not isinstance(gb, (int, float)) or isinstance(gb, bool) or not 0.5 <= gb <= 16384):
        raise HTTPException(status_code=400, detail="expected_gb must be a size in GB, or null")
    if hostname not in main.devices:
        raise HTTPException(status_code=404, detail="Unknown device")
    main.hardware.set_expected_memory(hostname, gb, time.time())
    await asyncio.to_thread(main.hardware.save, main.DB_PATH)
    await main.audit_event(request, "hardware_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: expected memory {f'{gb:g} GB' if gb else 'learned'}")
    await main.check_hardware_now()
    return main.hardware.view(hostname, main.devices.get(hostname))

@router.get("/api/updates/check")
async def get_update_check(current_user: str = Depends(main.get_current_user)):
    """The latest "check now" request: {"id", "by", "nodes"} (the nodes online
    when it was made); "id" is null when there has been none since a restart."""
    return main.update_check_view()

@router.post("/api/updates/check")
async def request_update_check(current_user: str = Depends(main.require_admin)):
    """Ask every node to check for OS and container image updates now."""
    now = time.time()
    last = main.update_check["id"]
    if last is not None and now - last < main.UPDATE_CHECK_COOLDOWN:
        raise HTTPException(status_code=429, detail=f"A check was asked for {int(now - last)} s ago; "
                                                    f"try again in {int(main.UPDATE_CHECK_COOLDOWN - (now - last)) + 1} s")
    online = sorted(h for h, d in main.devices.items() if now - d.get("last_seen", 0) < main.OFFLINE_THRESHOLD)
    main.update_check.update(id=round(now, 3), by=current_user, nodes=online)
    view = main.update_check_view()
    await main.broadcast("update_check", view)
    return view

# Nodes kept at most: past it a new hostname is turned away, so a leaked agent
# key cannot fill the server's memory with made-up nodes.
MAX_NODES = 200

def signed_report(request, name, raw):
    current = True
    try:
        key = lan_auth.key_file(name).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        # An explicitly provisioned device key always takes precedence.
        key = main.get_agent_auth_key()
        header = request.headers.get(lan_auth.wire.HEADER, "")
        if not key or not lan_auth.wire.validate(key, lan_auth.wire.REPORT, raw, header):
            previous = main.read_previous_agent_key(time.time())
            if not previous:
                raise HTTPException(401, "Authentication failed") from None
            key = previous["key"]
            current = False
    with main.api_updater.store() as db:
        proof = lan_auth.authenticate(db, request, key, lan_auth.wire.REPORT, raw)
    return key, proof, current


@router.post("/api/report")
async def report_metrics(data: dict, request: Request, x_agent_key: str = Header(None)):
    hostname = data.get("hostname")
    signed = lan_auth.wire.HEADER in request.headers
    key = proof = None
    if signed:
        if not report_shape.valid_hostname(hostname) or x_agent_key is not None:
            raise HTTPException(401, "Authentication failed")
        key, proof, on_new_key = await asyncio.to_thread(signed_report, request, hostname, await request.body())
    else:
        stored_key = main.get_agent_auth_key()
        on_new_key = bool(x_agent_key and stored_key and secrets.compare_digest(x_agent_key, stored_key))
        if not on_new_key:
            previous = await asyncio.to_thread(main.read_previous_agent_key, time.time()) if x_agent_key else None
            if not previous or not secrets.compare_digest(x_agent_key, previous["key"]):
                raise HTTPException(status_code=401, detail="Unauthorized agent key")
        if report_shape.valid_hostname(hostname) and lan_auth.key_file(hostname).exists():
            raise HTTPException(401, "Signed report required")

    if not hostname:
        return {"status": "error", "message": "Missing hostname"}
    if not report_shape.valid_hostname(hostname):
        raise HTTPException(status_code=400, detail="Hostname must be 1-63 letters, digits, dots, dashes or underscores")
    if hostname not in main.devices and len(main.devices) >= MAX_NODES:
        raise HTTPException(status_code=429, detail=f"Already watching {MAX_NODES} nodes; remove one first")
    data = report_shape.clean(data)
    info = data.get("software_update")
    request_proof = False
    if info:
        # Never trust a client-supplied claim that its connection was secure.
        tls = request.url.scheme == "https" or (request.client and request.client.host in ("127.0.0.1", "::1"))
        request_proof = bool(not signed and not tls and info.get("secure") and lan_auth.allowed(request))
        info["secure"] = bool(signed or (tls and info.get("secure")))
        info["authenticated"] = signed
    if on_new_key:
        main.old_key_hosts.discard(hostname)
    else:
        main.old_key_hosts.add(hostname)
    
    current_time = time.time()
    # Preserving latency from background ping loop if already present
    if hostname in main.devices and "latency" in main.devices[hostname]:
        data["latency"] = main.devices[hostname]["latency"]
    else:
        data["latency"] = None
        
    # A muted node back after a gap (a reboot, say) starts its mute's grace period.
    previous_report = main.devices.get(hostname, {}).get("last_seen")
    if hostname in main.node_mutes and mutes.note_report(main.node_mutes[hostname], previous_report, current_time):
        await main.save_mutes()

    # The agent's own clock against ours (agents send the time they sent it).
    sent_at = data.pop("sent_at", None)
    if isinstance(sent_at, (int, float)) and not isinstance(sent_at, bool) and math.isfinite(sent_at):
        data["clock_offset"] = round(sent_at - current_time, 1)
    data["reboot_required"] = main.clean_reboot_required(data.get("reboot_required"), data.get("clock_offset"))
    restart = alerting.rebooted(main.devices.get(hostname), data, current_time)
    if restart:
        await main.notify_reboot(hostname, restart)
    if data.get("oom_kills"):
        await main.note_oom_kills(hostname, data["oom_kills"], data.get("docker_containers") or [], current_time)

    data["last_seen"] = current_time
    previous_revision = (main.devices.get(hostname, {}).get("software_update") or {}).get("revision")
    # Kept by drives.py, not in the live state every browser is sent.
    main.drive_health.observe(hostname, data.pop("drives", None), data.pop("drive_check", None), current_time)
    main.devices[hostname] = data
    main.hardware.observe(hostname, data, current_time)
    
    enriched = main.get_device_status(data, current_time)
    await main.broadcast("metrics", enriched)
    reply = {"status": "ok"}
    if request_proof:
        reply["sign_reports"] = True
    if main.update_check["id"] is not None:
        reply["check_updates"] = main.update_check["id"]   # agents older than this ignore it
    if info and info.get("secure") and hostname != main.api_updater.SERVER and on_new_key:
        try:
            receipt = lan_auth.wire.job_token(key, proof) if signed else None
            job = await asyncio.to_thread(main.api_updater.take, hostname, receipt, previous_revision)
            if job:
                reply["software_update"] = job
        except sqlite3.Error:
            # A busy update queue must not break monitoring.
            pass
    return lan_auth.answer(reply, key, proof) if signed else reply

@router.get("/api/devices")
async def get_devices(current_user: str = Depends(main.get_current_user)):
    current_time = time.time()
    return {
        name: main.get_device_status(info, current_time)
        for name, info in main.devices.items()
    }

@router.delete("/api/devices/{hostname}")
async def forget_device(hostname: str, current_user: str = Depends(main.require_admin)):
    """Drop a retired or renamed node. One still running an agent comes back."""
    if main.devices.pop(hostname, None) is None:
        raise HTTPException(status_code=404, detail="Unknown device")
    main.old_key_hosts.discard(hostname)
    main.hardware.forget(hostname)
    main.drive_health.forget(hostname)
    for key, alert in list(main.alert_engine.active.items()):
        if key.startswith("drive:") and alert.get("host") == hostname:
            await main.handle_alert_events(main.alert_engine.dismiss(time.time(), key, "node removed"))
    await asyncio.to_thread(main.hardware.save, main.DB_PATH)
    await main.persist_devices_snapshot()

    def drop_history():
        conn = sqlite3.connect(main.DB_PATH)
        with conn:
            conn.execute("DELETE FROM node_log WHERE hostname = ?", (hostname,))
            conn.execute("DELETE FROM drive_log WHERE hostname = ?", (hostname,))
        conn.close()
    await asyncio.to_thread(drop_history)
    await main.broadcast("removed", {"hostname": hostname})
    return {"status": "ok"}

# Window and bucket size in seconds for each history range.
HISTORY_RANGES = {"6h": (21600, 60), "24h": (86400, 300), "7d": (604800, 1800), "30d": (2592000, 7200)}

@router.get("/api/devices/{hostname}/history")
async def get_device_history(hostname: str, range: str = "6h", current_user: str = Depends(main.get_current_user)):
    """One node's CPU, memory and network over a range, bucketed like /api/power-history,
    and its GPU's load, VRAM in use and temperature where it has one."""
    span, interval = HISTORY_RANGES.get(range, HISTORY_RANGES["6h"])
    columns = main.FLEET_COLUMNS + main.GPU_COLUMNS

    def fetch_data():
        conn = sqlite3.connect(main.DB_PATH)
        rows = conn.execute(f"""
            SELECT CAST(timestamp / ? AS INTEGER) * ? AS grp, {', '.join(f'AVG({c})' for c in columns)}
            FROM node_log
            WHERE hostname = ? AND timestamp >= ?
            GROUP BY grp
            ORDER BY grp ASC
        """, (interval, interval, hostname, time.time() - span)).fetchall()
        conn.close()
        return [
            {"time": r[0], **{c: (round(v, 1) if v is not None else None) for c, v in zip(columns, r[1:])
                              if c in main.FLEET_COLUMNS or v is not None}}
            for r in rows
        ]

    return await asyncio.to_thread(fetch_data)

@router.get("/api/power-history")
async def get_power_history(range: str = "6h", current_user: str = Depends(main.get_current_user)):
    current_time = time.time()
    
    # 6h range defaults to the in-memory array for speed
    if range == "6h":
        return main.power_history
        
    def fetch_data():
        try:
            conn = sqlite3.connect(main.DB_PATH)
            cursor = conn.cursor()
            
            span, interval = HISTORY_RANGES.get(range, HISTORY_RANGES["6h"])
            start_time = current_time - span

            cursor.execute(f"""
                SELECT CAST(timestamp / ? AS INTEGER) * ? as grp, AVG(power),
                       {', '.join(f'AVG({c})' for c in main.FLEET_COLUMNS)}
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
                    **{c: (round(v, 1) if v is not None else None) for c, v in zip(main.FLEET_COLUMNS, r[2:])},
                }
                for r in rows
            ]
        except Exception as query_err:
            print(f"Error querying power history database: {query_err}")
            return []

    return await asyncio.to_thread(fetch_data)

@router.get("/api/lab-power")
async def get_lab_power(current_user: str = Depends(main.get_current_user)):
    """Fleet draw averaged over trailing windows.

    The header's cost is a projection of this instant, so it swings with
    whatever the lab happens to be doing; these means are what it settles to.
    A 0 W sample is left out: nothing reported during that minute, not a lab
    drawing nothing, and keeping it would drag every average down."""

    def fetch_data():
        try:
            conn = sqlite3.connect(main.DB_PATH)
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

@router.get("/api/services/history")
async def get_services_history(range: str = "24h", current_user: str = Depends(main.get_current_user)):
    """Uptime per service over a range: an overall percentage plus one entry per
    slot (share of probes answered and mean latency of the answered ones).
    A slot with no probes is null, e.g. while the dashboard server was down."""
    span = SERVICE_RANGES.get(range, SERVICE_RANGES["24h"])
    slot = span / SERVICE_SLOTS
    start = time.time() - span

    def fetch_data():
        conn = sqlite3.connect(main.DB_PATH)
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

@router.get("/api/services")
async def get_services_endpoint(current_user: str = Depends(main.get_current_user)):
    return main.get_sanitized_services()

@router.post("/api/stream/ticket")
async def stream_ticket(authorization: str = Header(None), current_user: str = Depends(main.get_current_user)):
    """A single-use ticket, good for 30 seconds, to open /api/stream with."""
    ticket = main.stream_tickets.issue(auth.session_key(main.bearer_token(authorization)), time.time())
    return {"ticket": ticket, "expires_in": auth.StreamTickets.LIFETIME}

@router.get("/api/stream")
async def message_stream(request: Request, ticket: str = Query(None)):
    session = main.stream_tickets.redeem(ticket, time.time())
    if not session or not await asyncio.to_thread(main.verify_session_key, session):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized stream connection"
        )
        
    queue = asyncio.Queue()
    main.listeners.append(queue)
    
    current_time = time.time()
    initial_state = [
        main.get_device_status(info, current_time)
        for info in main.devices.values()
    ]
    initial_services = main.get_sanitized_services()
    
    async def event_generator():
        try:
            yield f"event: init\ndata: {json.dumps(initial_state)}\n\n"
            yield f"event: services_init\ndata: {json.dumps(initial_services)}\n\n"
            yield f"event: alerts\ndata: {json.dumps(main.alert_engine.snapshot())}\n\n"
            yield f"event: mutes\ndata: {json.dumps(mutes.public(main.node_mutes))}\n\n"

            checked = time.time()
            while True:
                if await request.is_disconnected():
                    break
                # A stream outlives the request that opened it: end it once its
                # session is signed out, expires or loses its password.
                if time.time() - checked >= main.STREAM_SESSION_RECHECK:
                    checked = time.time()
                    if not await asyncio.to_thread(main.verify_session_key, session):
                        break
                    # An open dashboard counts as using the session.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(session_store.touch, main.DB_PATH, session, main.client_ip(request),
                                                request.headers.get("user-agent", ""), checked)
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield data
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if queue in main.listeners:
                main.listeners.remove(queue)

    return StreamingResponse(event_generator(), media_type="text/event-stream")
