"""Settings and readings for NetAlertX, the OpenWrt router, Seerr and Tdarr.

Each has GET/PUT /api/settings/<name> (admin, audited), POST /api/<name>/test
(admin) and GET /api/<name> (any account). Secrets are never sent back:
settings say has_token, has_password or has_key. Device names, request titles,
requesters and file names reach viewers only when the setting "names" is
"everyone"; the router's addresses only ever reach admins.
"""
import asyncio
import time

from fastapi import APIRouter, Request, HTTPException, Depends

import netalertx
import router as openwrt
import seerr
import tdarr
from apiclient import ALERT_MODES, SHOWN_TO, ApiError, clean_secret, clean_url

import main

router = APIRouter()
SHOWN_MAX = 300          # devices listed at most


def _admin(username: str) -> bool:
    return main.user_role(username) == "admin"


def _names(username: str, settings: dict) -> bool:
    return settings.get("names") == "everyone" or _admin(username)


def _bad(detail: str):
    raise HTTPException(status_code=400, detail=detail)


def _fields(payload: dict, app: str, secret: str = "", flags=(), modes=(), shown=()) -> dict:
    """The common fields present in `payload`, checked. A secret left out,
    null or blank keeps the stored one."""
    out = {}
    if "url" in payload:
        try:
            out["url"] = clean_url(payload["url"], app)
        except ValueError as e:
            _bad(str(e))
    if secret and payload.get(secret):
        if secret == "password":
            if not isinstance(payload[secret], str) or len(payload[secret]) > 256:
                _bad("that password is too long")
            out[secret] = payload[secret]
        else:
            try:
                out[secret] = clean_secret(payload[secret], f"{app} API {secret}")
            except ValueError as e:
                _bad(str(e))
    for flag in ("enabled",) + tuple(flags):
        if flag in payload:
            if not isinstance(payload[flag], bool):
                _bad(f"{flag} must be true or false")
            out[flag] = payload[flag]
    for field in modes:
        if field in payload:
            if payload[field] not in ALERT_MODES:
                _bad(f"{field} must be one of {', '.join(ALERT_MODES)}")
            out[field] = payload[field]
    for field in shown:
        if field in payload:
            if payload[field] not in SHOWN_TO:
                _bad(f"{field} must be one of {', '.join(SHOWN_TO)}")
            out[field] = payload[field]
    return out


async def _save(module, lock, change: dict, request: Request, user: str, event: str, poll, labels=None):
    """Apply `change` under `lock`, audit what changed and read again."""
    async with lock:
        def apply():
            settings = module.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            module.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, event, username=user, actor=user,
                               detail=", ".join((labels or {}).get(k, k) for k in changed))
        await poll()
    return module.public_settings(settings)


async def _typed(module, fields: dict) -> dict:
    """The saved settings with what is typed in the test form on top."""
    return {**await asyncio.to_thread(module.read_settings, main.DB_PATH), **fields}


def _failed(app: str, e: ApiError):
    raise HTTPException(status_code=502, detail=f"{app}: {e}")


# --- NetAlertX ----------------------------------------------------------------------

@router.get("/api/netalertx")
async def get_netalertx(current_user: str = Depends(main.get_current_user)):
    """How many devices are on the network; every device, the ones that joined
    this week and the ones down, for accounts allowed names."""
    settings = await asyncio.to_thread(netalertx.read_settings, main.DB_PATH)
    status = main.netalertx_status
    devices = status.devices
    names = _names(current_user, settings)
    out = {"status": status.public(), "names": names, "now": time.time(),
           "counts": netalertx.counts(devices) if devices else None,
           "url": settings["url"] if _admin(current_user) and netalertx.ready(settings) else ""}
    if names and devices:
        def short(d):
            return {k: d[k] for k in ("mac", "name", "vendor", "ip", "type", "first_seen", "last_seen", "first_at",
                                      "last_at", "online",
                                      "favorite", "random")} | {"label": netalertx.label(d)}
        newest = sorted((d for d in devices if not d["archived"]), key=lambda d: d["first_at"] or 0, reverse=True)
        out["down"] = [short(d) | {"since": status.down_since.get(d["mac"])} for d in devices if netalertx.down(d)]
        out["new"] = [short(d) | {"recent": True} for d in newest if netalertx.recent(d)][:netalertx.LISTED]
        # Every device: online first, then by name.
        out["devices"] = [short(d) | {"recent": netalertx.recent(d)} for d in sorted(
            newest, key=lambda d: (not d["online"], (d["name"] or d["vendor"] or "~").lower(), d["ip"]))][:SHOWN_MAX]
    return out


def _netalertx_fields(payload: dict) -> dict:
    return _fields(payload, "NetAlertX", "token", flags=("skip_random",), modes=("new_devices", "down"),
                   shown=("names",))


@router.get("/api/settings/netalertx")
async def get_netalertx_settings(current_user: str = Depends(main.require_admin)):
    return netalertx.public_settings(await asyncio.to_thread(netalertx.read_settings, main.DB_PATH))


@router.put("/api/settings/netalertx")
async def set_netalertx_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "token", "new_devices", "skip_random", "down", "names"}:
    the fields present change."""
    return await _save(netalertx, main._netalertx_settings_lock, _netalertx_fields(payload), request,
                       current_user, "netalertx_changed", main.poll_netalertx,
                       {"new_devices": "new device alerts", "down": "offline alerts", "skip_random": "random MACs",
                        "names": "who sees names"})


@router.post("/api/netalertx/test")
async def test_netalertx(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try NetAlertX with the typed address and token, or the saved ones:
    {"ok": true, "devices": 31, "online": 24}."""
    s = await _typed(netalertx, _netalertx_fields({k: payload[k] for k in ("url", "token") if payload.get(k)}))
    if not s["url"]:
        _bad("Enter NetAlertX's API address first")
    if not s["token"]:
        _bad("Enter NetAlertX's API token first")
    try:
        devices = await asyncio.to_thread(netalertx.fetch_devices, s["url"], s["token"])
    except ApiError as e:
        _failed("NetAlertX", e)
    c = netalertx.counts(devices)
    return {"ok": True, "devices": c["total"], "online": c["online"]}


# --- The router ---------------------------------------------------------------------

@router.get("/api/router")
async def get_router(current_user: str = Depends(main.get_current_user)):
    """The router's model, uptime, load, memory and WAN as last read; its
    addresses for admins only."""
    settings = await asyncio.to_thread(openwrt.read_settings, main.DB_PATH)
    status = main.router_status
    data = status.data
    admin = _admin(current_user)
    out = {"status": status.public(), "now": time.time(), "data": None,
           "url": settings["url"] if admin and openwrt.ready(settings) else ""}
    if data:
        wan = data["wan"]
        out["data"] = {**{k: data[k] for k in ("model", "hostname", "release", "uptime", "load", "memory")},
                       "wan": {"name": wan["name"], "up": wan["up"], "uptime": wan["uptime"], "proto": wan["proto"],
                               "down_since": status.wan_down_since,
                               **({k: wan[k] for k in ("ipv4", "ipv6", "public", "behind_nat")} if admin else {})},
                       "rates": status.rates}
    return out


def _router_fields(payload: dict) -> dict:
    out = _fields(payload, "the router", "password", modes=("notes",))
    if "username" in payload:
        name = str(payload["username"] or "").strip()
        if len(name) > 64 or any(c.isspace() for c in name):
            _bad("that does not look like a login name")
        out["username"] = name
    if "wan" in payload:
        wan = str(payload["wan"] or "").strip()
        if not wan or len(wan) > 32 or not all(c.isalnum() or c in "_-." for c in wan):
            _bad("the WAN interface is a name such as wan, wwan or pppoe")
        out["wan"] = wan
    return out


@router.get("/api/settings/router")
async def get_router_settings(current_user: str = Depends(main.require_admin)):
    return openwrt.public_settings(await asyncio.to_thread(openwrt.read_settings, main.DB_PATH))


@router.put("/api/settings/router")
async def set_router_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "username", "password", "wan", "notes"}: the fields
    present change. A new address or login starts a new session."""
    change = _router_fields(payload)

    async def poll():
        main.router_status.reset()
        await main.poll_router()
    return await _save(openwrt, main._router_settings_lock, change, request, current_user, "router_changed", poll,
                       {"wan": "WAN interface", "notes": "address and restart alerts"})


@router.post("/api/router/test")
async def test_router(payload: dict, current_user: str = Depends(main.require_admin)):
    """Log in to the router with the typed details, or the saved ones, and
    read it: {"ok": true, "model": "...", "wan_up": true}."""
    s = await _typed(openwrt, _router_fields(
        {k: payload[k] for k in ("url", "username", "password", "wan") if payload.get(k)}))
    if not s["url"] or not s["username"]:
        _bad("Enter the router's address and login first")
    try:
        data = await asyncio.to_thread(openwrt.fetch_router, s, openwrt.Session())
    except ApiError as e:
        _failed("The router", e)
    return {"ok": True, "model": data["model"], "release": data["release"], "wan_up": data["wan"]["up"],
            "traffic": data["traffic"] is not None}


# --- Seerr ------------------------------------------------------------------------

@router.get("/api/seerr")
async def get_seerr(current_user: str = Depends(main.get_current_user)):
    """Request counts; the waiting, stuck and failed requests for accounts
    allowed titles."""
    settings = await asyncio.to_thread(seerr.read_settings, main.DB_PATH)
    status = main.seerr_status
    data = status.data
    names = _names(current_user, settings)
    now = time.time()
    out = {"status": status.public(), "names": names, "now": now, "stuck_days": settings["stuck_days"],
           "version": None, "counts": None,
           "url": settings["url"] if _admin(current_user) and seerr.ready(settings) else ""}
    if data:
        stuck = seerr.stuck(data, now, settings["stuck_days"])
        out.update(version=data["version"], counts=data["counts"], waiting_total=data["waiting_total"],
                   failed_total=data["failed_total"], stuck_count=len(stuck))
        if names:
            out.update(pending=data["pending"], stuck=stuck, failed=data["failed"],
                       waiting=data["waiting"][:seerr.LISTED])
    return out


def _seerr_fields(payload: dict) -> dict:
    out = _fields(payload, "Seerr", "key", modes=("alerts",), shown=("names",))
    if "stuck_days" in payload:
        days = payload["stuck_days"]
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 60:
            _bad("stuck_days must be 1 to 60")
        out["stuck_days"] = days
    return out


@router.get("/api/settings/seerr")
async def get_seerr_settings(current_user: str = Depends(main.require_admin)):
    return seerr.public_settings(await asyncio.to_thread(seerr.read_settings, main.DB_PATH))


@router.put("/api/settings/seerr")
async def set_seerr_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "stuck_days", "alerts", "names"}: the fields present change."""
    return await _save(seerr, main._seerr_settings_lock, _seerr_fields(payload), request, current_user,
                       "seerr_changed", main.poll_seerr,
                       {"stuck_days": "not arrived after", "names": "who sees titles"})


@router.post("/api/seerr/test")
async def test_seerr(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Seerr with the typed address and key, or the saved ones:
    {"ok": true, "version": "2.7.0", "pending": 2}."""
    s = await _typed(seerr, _seerr_fields({k: payload[k] for k in ("url", "key") if payload.get(k)}))
    if not s["url"] or not s["key"]:
        _bad("Enter Seerr's address and API key first")
    try:
        data = await asyncio.to_thread(seerr.fetch, s["url"], s["key"], {})
    except ApiError as e:
        _failed("Seerr", e)
    return {"ok": True, "version": data["version"], "pending": data["counts"].get("pending", 0)}


# --- Tdarr ------------------------------------------------------------------------

@router.get("/api/tdarr")
async def get_tdarr(current_user: str = Depends(main.get_current_user)):
    """Queues, failures, space saved and the workers running; file names for
    accounts allowed them."""
    settings = await asyncio.to_thread(tdarr.read_settings, main.DB_PATH)
    status = main.tdarr_status
    data = status.data
    names = _names(current_user, settings)
    out = {"status": status.public(), "names": names, "now": time.time(), "data": None,
           "idle_since": status.idle_since,
           "url": settings["url"] if _admin(current_user) and tdarr.ready(settings) else ""}
    if data:
        nodes = [{**n, "workers": [{**w, "file": w["file"] if names else ""} for w in n["workers"]]}
                 for n in data["nodes"]]
        out["data"] = {**data, "nodes": nodes, "failed_files": data["failed_files"] if names else []}
    return out


def _tdarr_fields(payload: dict) -> dict:
    out = _fields(payload, "Tdarr", "key", modes=("alerts",), shown=("names",))
    if "key" in payload and payload["key"] == "":
        out["key"] = ""            # Tdarr's key is optional: blank clears it
    return out


@router.get("/api/settings/tdarr")
async def get_tdarr_settings(current_user: str = Depends(main.require_admin)):
    return tdarr.public_settings(await asyncio.to_thread(tdarr.read_settings, main.DB_PATH))


@router.put("/api/settings/tdarr")
async def set_tdarr_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "alerts", "names"}: the fields present change.
    A key of "" removes it (Tdarr asks for one only with auth turned on)."""
    return await _save(tdarr, main._tdarr_settings_lock, _tdarr_fields(payload), request, current_user,
                       "tdarr_changed", main.poll_tdarr, {"names": "who sees file names"})


@router.post("/api/tdarr/test")
async def test_tdarr(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Tdarr with the typed address and key, or the saved ones:
    {"ok": true, "nodes": 2, "queued": 40}."""
    s = await _typed(tdarr, _tdarr_fields({k: payload[k] for k in ("url", "key") if payload.get(k)}))
    if not s["url"]:
        _bad("Enter Tdarr's address first")
    try:
        data = await asyncio.to_thread(tdarr.fetch, s["url"], s["key"])
    except ApiError as e:
        _failed("Tdarr", e)
    return {"ok": True, "nodes": len(data["nodes"]), "queued": tdarr.queued(data)}
