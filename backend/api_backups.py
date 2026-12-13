"""Check-ins, backups of this database, the agent key, and Backrest (backrest.py).

Endpoints only: shared state and helpers live in main.py and are read
from it at call time.
"""

import asyncio
import json
import os
import secrets
import sqlite3
import time

from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import FileResponse, PlainTextResponse
from starlette.background import BackgroundTask

import backrest
import backups
import checkins
from apiclient import clean_url

import main

router = APIRouter()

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

@router.get("/api/checkins")
async def get_checkins(current_user: str = Depends(main.get_current_user)):
    checks = await asyncio.to_thread(checkins.list_all, main.DB_PATH, time.time())
    if await asyncio.to_thread(main.user_role, current_user) != "admin":
        for check in checks:
            check.pop("token", None)   # the token alone is enough to report in
    return checks

@router.post("/api/checkins")
async def add_checkin(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"name": "Backup to OCI", "every": 86400, "grace": 3600}, in seconds."""
    fields = _checkin_fields(payload, partial=False)
    check = await asyncio.to_thread(checkins.create, main.DB_PATH, fields["name"], fields["every"],
                                    fields["grace"], time.time())
    check["state"] = "new"
    return check

@router.put("/api/checkins/{check_id}")
async def edit_checkin(check_id: int, payload: dict, current_user: str = Depends(main.require_admin)):
    check = await asyncio.to_thread(checkins.update, main.DB_PATH, check_id, _checkin_fields(payload, partial=True))
    if check is None:
        raise HTTPException(status_code=404, detail="Unknown check-in")
    check["state"] = checkins.state(check, time.time())
    await main.check_checkins_now()   # a longer period can make a late one on time
    return check

@router.delete("/api/checkins/{check_id}")
async def remove_checkin(check_id: int, current_user: str = Depends(main.require_admin)):
    if not await asyncio.to_thread(checkins.delete, main.DB_PATH, check_id):
        raise HTTPException(status_code=404, detail="Unknown check-in")
    await main.check_checkins_now()   # closes its alert, if it had one
    return {"status": "ok"}

@router.api_route("/ping/{token}", methods=["GET", "POST", "HEAD"])
@router.api_route("/ping/{token}/{outcome}", methods=["GET", "POST", "HEAD"])
async def checkin_ping(token: str, request: Request, outcome: str = "ok"):
    """Called by a job: /ping/<token> when it worked, /ping/<token>/fail when
    it did not. The token is the only key, so these need no session. A
    failure's request body (the end of a log, say) goes into the alert."""
    if outcome not in ("ok", "fail"):
        raise HTTPException(status_code=404, detail="Use /ping/<token> or /ping/<token>/fail")
    note = (await request.body()).decode("utf-8", "replace").strip() if outcome == "fail" else ""
    if not await asyncio.to_thread(checkins.ping, main.DB_PATH, token, outcome == "ok", note, time.time()):
        raise HTTPException(status_code=404, detail="Unknown check-in")
    await main.check_checkins_now()   # a failure alerts now, not at the next check
    return PlainTextResponse("OK\n")

# --- Backups of this database (backups.py) -------------------------------------

_snapshot_lock = asyncio.Lock()

@router.get("/api/backup")
async def get_backup(current_user: str = Depends(main.require_admin)):
    return await asyncio.to_thread(backups.status, main.DB_PATH)

@router.post("/api/backup/key")
async def rotate_backup_key(request: Request, current_user: str = Depends(main.require_admin)):
    """A new backup key; the node keeping backups needs it before its next run."""
    await asyncio.to_thread(backups.key, main.DB_PATH, True)
    await main.audit_event(request, "backup_key_rotated", username=current_user, actor=current_user)
    return await asyncio.to_thread(backups.status, main.DB_PATH)

@router.get("/api/backup/snapshot")
async def backup_snapshot(request: Request):
    """For the node keeping backups, by the backup key: a gzipped,
    integrity-checked copy of the database, with its SHA-256 in
    X-Backup-SHA256 so the receiver can check the download."""
    if not backups.key_matches(main.DB_PATH, request.headers.get("X-Backup-Key")):
        raise HTTPException(status_code=401, detail="Wrong or missing backup key")
    return await _snapshot_response()

@router.post("/api/backup/download")
async def backup_download(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """The same copy for a browser: {"current_password": "..."}. The database
    holds every secret here (password hashes, tokens, keys), so a session
    alone is not enough to take it away."""
    await main.confirm_password(request, current_user, payload.get("current_password"), "download the database")
    response = await _snapshot_response()
    await main.audit_event(request, "backup_downloaded", username=current_user, actor=current_user)
    return response

async def _snapshot_response() -> FileResponse:
    async with _snapshot_lock:   # one at a time: each reads the whole database
        try:
            path, digest, size = await asyncio.to_thread(
                backups.snapshot, main.DB_PATH, os.path.join(os.path.dirname(main.DB_PATH), ".backup-tmp"))
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not make a snapshot: {e}")
    return FileResponse(path, media_type="application/gzip",
                        filename=f"homelab-dashboard-{time.strftime('%Y-%m-%d')}.db.gz",
                        headers={"X-Backup-SHA256": digest},
                        background=BackgroundTask(os.remove, path))

@router.post("/api/backup/report")
async def backup_report(payload: dict, request: Request):
    """How a node's backup went: {"ok": true, "detail": "...", "host": "haziq-apu2"}."""
    if not backups.key_matches(main.DB_PATH, request.headers.get("X-Backup-Key")):
        raise HTTPException(status_code=401, detail="Wrong or missing backup key")
    ok, detail, host = payload.get("ok"), payload.get("detail", ""), payload.get("host")
    if not isinstance(ok, bool) or not isinstance(detail, str) or not isinstance(host, str) or not host.strip():
        raise HTTPException(status_code=400, detail='Send "ok" (true or false), "detail" and "host"')
    await asyncio.to_thread(backups.record, main.DB_PATH, ok, detail.strip(), host.strip(), time.time())
    await main.check_checkins_now()   # a failed backup alerts now
    return {"status": "ok"}

@router.get("/api/auth/agent-key")
async def get_agent_key_endpoint(current_user: str = Depends(main.require_admin)):
    return {"agent_auth_key": main.get_agent_auth_key()}

# --- Agent key rotation --------------------------------------------------------
# A new key can leave the old one working for a while, so nodes can be moved
# over one by one instead of all dropping off at once. Kept in the settings
# table as agent_key_previous: {"key": ..., "until": epoch seconds}.

AGENT_KEY_GRACE_HOURS = (0, 24)    # choices offered: cut the old key off now, or keep it a day

def agent_key_status(now: float) -> dict:
    previous = main.read_previous_agent_key(now)
    return {
        "previous_valid_until": previous["until"] if previous else None,
        "on_old_key": sorted(main.old_key_hosts) if previous else [],
    }

@router.get("/api/agent-key/status")
async def get_agent_key_status(current_user: str = Depends(main.require_admin)):
    return await asyncio.to_thread(agent_key_status, time.time())

@router.post("/api/agent-key/rotate")
async def rotate_agent_key(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """A new agent key: {"current_password": "...", "keep_old_hours": 24 | 0}.
    Every node needs the new key; with keep_old_hours the old one still works
    for that long, otherwise nodes drop off until they have the new one."""
    keep = payload.get("keep_old_hours", 0)
    if keep not in AGENT_KEY_GRACE_HOURS or isinstance(keep, bool):
        raise HTTPException(status_code=400, detail="keep_old_hours must be 0 or 24")
    await main.confirm_password(request, current_user, payload.get("current_password"), "rotate the agent key")

    def rotate():
        now = time.time()
        old, new = main.get_agent_auth_key(), secrets.token_hex(16)
        conn = sqlite3.connect(main.DB_PATH)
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
    await main.audit_event(request, "agent_key_rotated", username=current_user, actor=current_user,
                      detail=f"old key kept {keep} h" if keep else "old key cut off")
    # Every node reported with the old key until now; each drops off this list
    # with its first report on the new one.
    main.old_key_hosts.clear()
    main.old_key_hosts.update(main.devices)
    return {"agent_auth_key": new_key, **await asyncio.to_thread(agent_key_status, time.time())}


# --- Backrest (backrest.py) -------------------------------------------------------------

@router.get("/api/backrest")
async def get_backrest(current_user: str = Depends(main.get_current_user)):
    """Each backup plan's last run, last good backup and 30 days, as last read."""
    settings = await asyncio.to_thread(backrest.read_settings, main.DB_PATH)
    admin = main.user_role(current_user) == "admin"
    return {"status": main.backrest_status.public(), "plans": main.backrest_status.plans,
            "stale_hours": settings["stale_hours"], "now": time.time(),
            "url": settings["url"] if admin and backrest.ready(settings) else ""}


def _backrest_fields(payload: dict) -> dict:
    out = {}
    if "url" in payload:
        try:
            out["url"] = clean_url(payload["url"], "Backrest")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if "username" in payload:
        out["username"] = str(payload["username"] or "").strip()[:100]
    if payload.get("password") is not None:
        if not isinstance(payload["password"], str) or len(payload["password"]) > 256:
            raise HTTPException(status_code=400, detail="that password is too long")
        out["password"] = payload["password"]
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "stale_hours" in payload:
        hours = payload["stale_hours"]
        if not isinstance(hours, int) or isinstance(hours, bool) or not 2 <= hours <= 24 * 31:
            raise HTTPException(status_code=400, detail="stale_hours must be 2 to 744")
        out["stale_hours"] = hours
    return out


@router.get("/api/settings/backrest")
async def get_backrest_settings(current_user: str = Depends(main.require_admin)):
    return backrest.public_settings(await asyncio.to_thread(backrest.read_settings, main.DB_PATH))


@router.put("/api/settings/backrest")
async def set_backrest_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "username", "password", "stale_hours"}: the fields
    present change. A password left out or null keeps the stored one."""
    change = _backrest_fields(payload)
    async with main._backrest_settings_lock:
        def apply():
            settings = backrest.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            backrest.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "backrest_changed", username=current_user, actor=current_user,
                               detail=", ".join("alert after" if k == "stale_hours" else k for k in changed))
        await main.poll_backrest()
    return backrest.public_settings(settings)


@router.post("/api/backrest/test")
async def test_backrest(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Backrest with the typed address and login, or the saved ones for
    any left blank: {"ok": true, "plans": 3, "failing": 0}."""
    typed = _backrest_fields({k: payload[k] for k in ("url", "username", "password") if payload.get(k)})
    settings = {**await asyncio.to_thread(backrest.read_settings, main.DB_PATH), **typed}
    if not settings["url"]:
        raise HTTPException(status_code=400, detail="Enter Backrest's address first")
    try:
        plans = await asyncio.to_thread(backrest.fetch_plans, settings["url"], settings["username"],
                                        settings["password"])
    except backrest.ApiError as e:
        raise HTTPException(status_code=502, detail=f"Backrest: {e}")
    return {"ok": True, "plans": len(plans), "failing": sum(1 for p in plans if backrest.failed(p))}

