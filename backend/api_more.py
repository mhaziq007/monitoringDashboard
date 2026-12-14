"""Speedtest Tracker (the Network page), Navidrome and Explo (the Music page),
Authelia's sign-ins (the Security page) and the public status page.

Each app has GET/PUT /api/settings/<name> (admin, audited), POST
/api/<name>/test (admin) and GET /api/<name>. Secrets never go back:
settings say has_token, has_password or has_api_key. What people listen to
(Navidrome's playing and played lists, Explo's playlists) reaches viewers only
when that app's "names" setting is "everyone". Authelia's counts are for
admins, as the rest of the Security page.

GET /api/public/status needs no sign-in: the status page's secret token, in
the X-Status-Token header, or a 404.
"""
import asyncio
import time

from fastapi import APIRouter, Header, HTTPException, Request, Depends
from fastapi.responses import Response

import authelia
import explo
import navidrome
import speedtest
import statuspage
from apiclient import ApiError, clean_secret
from api_integrations import _admin, _bad, _failed, _fields, _names, _save, _typed

import main

router = APIRouter()


def _choice(payload: dict, field: str, choices, out: dict):
    if field in payload:
        if payload[field] not in choices:
            _bad(f"{field} must be one of {', '.join(map(str, choices))}")
        out[field] = payload[field]


def _login(payload: dict, out: dict):
    if "username" in payload:
        name = str(payload["username"] or "").strip()
        if len(name) > 64 or any(c.isspace() for c in name):
            _bad("that does not look like a user name")
        out["username"] = name


# --- Speedtest Tracker ---------------------------------------------------------------

@router.get("/api/speedtest")
async def get_speedtest(current_user: str = Depends(main.get_current_user)):
    """The last 30 days of tests, oldest first, and their medians."""
    settings = await asyncio.to_thread(speedtest.read_settings, main.DB_PATH)
    status = main.speedtest_status
    data = status.data
    results = data["results"] if data else None
    return {"status": status.public(), "now": time.time(), "results": results,
            "summary": speedtest.summary(results) if results else None,
            "problem": speedtest.problem(results, settings["slow_pct"]) if results else None,
            "slow_pct": settings["slow_pct"],
            "url": settings["url"] if _admin(current_user) and speedtest.ready(settings) else ""}


def _speedtest_fields(payload: dict) -> dict:
    out = _fields(payload, "Speedtest Tracker", "token", modes=("alerts",))
    _choice(payload, "slow_pct", speedtest.SLOW_CHOICES, out)
    return out


@router.get("/api/settings/speedtest")
async def get_speedtest_settings(current_user: str = Depends(main.require_admin)):
    return speedtest.public_settings(await asyncio.to_thread(speedtest.read_settings, main.DB_PATH))


@router.put("/api/settings/speedtest")
async def set_speedtest_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "token", "slow_pct", "alerts"}: the fields present change."""
    return await _save(speedtest, main._speedtest_settings_lock, _speedtest_fields(payload), request, current_user,
                       "speedtest_changed", main.poll_speedtest, {"slow_pct": "slow below"})


@router.post("/api/speedtest/test")
async def test_speedtest(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"ok": true, "tests": 120, "latest": {...}}."""
    s = await _typed(speedtest, _speedtest_fields({k: payload[k] for k in ("url", "token") if payload.get(k)}))
    if not s["url"] or not s["token"]:
        _bad("Enter Speedtest Tracker's address and API token first")
    try:
        data = await asyncio.to_thread(speedtest.fetch, s["url"], s["token"], time.time())
    except ApiError as e:
        _failed("Speedtest Tracker", e)
    results = data["results"]
    return {"ok": True, "tests": len(results), "latest": results[-1] if results else None}


# --- Navidrome ------------------------------------------------------------------------

@router.get("/api/navidrome")
async def get_navidrome(current_user: str = Depends(main.get_current_user)):
    """The library's size and scan; what is playing and the album lists for
    accounts allowed them."""
    settings = await asyncio.to_thread(navidrome.read_settings, main.DB_PATH)
    status = main.navidrome_status
    data = status.data
    names = _names(current_user, settings)
    out = {"status": status.public(), "names": names, "now": time.time(), "scan": None, "playing": None,
           "lists": None, "url": settings["url"] if _admin(current_user) and navidrome.ready(settings) else ""}
    if data:
        out["scan"] = data["scan"]
        out["playing_count"] = len(data["playing"])
        if names:
            out["playing"] = data["playing"]
            out["lists"] = status.lists
    return out


@router.get("/api/navidrome/covers/{cover_id}")
async def navidrome_cover(cover_id: str, current_user: str = Depends(main.get_current_user)):
    """A cover the page is showing, fetched from Navidrome; any other is refused."""
    settings = await asyncio.to_thread(navidrome.read_settings, main.DB_PATH)
    status = main.navidrome_status
    if not _names(current_user, settings) or cover_id not in status.shown_covers():
        raise HTTPException(status_code=404, detail="No such cover")
    image = status.covers.get(cover_id)
    if image is None:
        try:
            image = await asyncio.to_thread(navidrome.fetch_cover, settings, cover_id)
        except ApiError as e:
            raise HTTPException(status_code=502, detail=f"Navidrome: {e}")
        status.covers[cover_id] = image
        while len(status.covers) > 80:
            status.covers.pop(next(iter(status.covers)))
    return Response(content=image[0], media_type=image[1], headers={"Cache-Control": "private, max-age=86400"})


def _navidrome_fields(payload: dict) -> dict:
    out = _fields(payload, "Navidrome", "password", modes=("alerts",), shown=("names",))
    _login(payload, out)
    if payload.get("api_key"):
        try:
            out["api_key"] = clean_secret(payload["api_key"], "Navidrome API key")
        except ValueError as e:
            _bad(str(e))
    elif "api_key" in payload and payload["api_key"] == "":
        out["api_key"] = ""                       # blank removes it: sign in with the user name
    return out


@router.get("/api/settings/navidrome")
async def get_navidrome_settings(current_user: str = Depends(main.require_admin)):
    return navidrome.public_settings(await asyncio.to_thread(navidrome.read_settings, main.DB_PATH))


@router.put("/api/settings/navidrome")
async def set_navidrome_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "username", "password", "api_key", "alerts", "names"}."""
    async def poll():
        await main.poll_navidrome(lists=True)
    return await _save(navidrome, main._navidrome_settings_lock, _navidrome_fields(payload), request, current_user,
                       "navidrome_changed", poll, {"names": "who sees what is played"})


@router.post("/api/navidrome/test")
async def test_navidrome(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"ok": true, "songs": 8120, "playing": 1}."""
    s = await _typed(navidrome, _navidrome_fields(
        {k: payload[k] for k in ("url", "username", "password", "api_key") if payload.get(k)}))
    if not navidrome.ready({**s, "enabled": True}):
        _bad("Enter Navidrome's address, and a user name and password or an API key")
    try:
        data = await asyncio.to_thread(navidrome.fetch_now, s)
    except ApiError as e:
        _failed("Navidrome", e)
    return {"ok": True, "songs": data["scan"]["songs"], "playing": len(data["playing"])}


# --- Explo ----------------------------------------------------------------------------

@router.get("/api/explo")
async def get_explo(current_user: str = Depends(main.get_current_user)):
    settings = await asyncio.to_thread(explo.read_settings, main.DB_PATH)
    status = main.explo_status
    data = status.data
    names = _names(current_user, settings)
    out = {"status": status.public(), "names": names, "now": time.time(), "run": None, "playlists": None,
           "counts": None, "url": settings["url"] if _admin(current_user) and explo.ready(settings) else ""}
    if data:
        out["run"] = data["run"]
        out["counts"] = [{"name": p["name"], "tracks": len(p["tracks"]),
                          "in_library": sum(t["in_library"] is True for t in p["tracks"])} for p in data["playlists"]]
        if names:
            out["playlists"] = data["playlists"]
    return out


@router.get("/api/explo/covers/{name}")
async def explo_cover(name: str, current_user: str = Depends(main.get_current_user)):
    settings = await asyncio.to_thread(explo.read_settings, main.DB_PATH)
    status = main.explo_status
    if not _names(current_user, settings) or name not in status.shown_covers():
        raise HTTPException(status_code=404, detail="No such cover")
    try:
        data, kind = await asyncio.to_thread(explo.fetch_cover, settings, status.session, name)
    except ApiError as e:
        raise HTTPException(status_code=502, detail=f"Explo: {e}")
    return Response(content=data, media_type=kind, headers={"Cache-Control": "private, max-age=86400"})


def _explo_fields(payload: dict) -> dict:
    out = _fields(payload, "Explo", "password", shown=("names",))
    _login(payload, out)
    return out


@router.get("/api/settings/explo")
async def get_explo_settings(current_user: str = Depends(main.require_admin)):
    return explo.public_settings(await asyncio.to_thread(explo.read_settings, main.DB_PATH))


@router.put("/api/settings/explo")
async def set_explo_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "username", "password", "names"}. A new login signs in afresh."""
    change = _explo_fields(payload)

    async def poll():
        main.explo_status.session = explo.Session()
        await main.poll_explo()
    return await _save(explo, main._explo_settings_lock, change, request, current_user, "explo_changed", poll,
                       {"names": "who sees the playlists"})


@router.post("/api/explo/test")
async def test_explo(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"ok": true, "playlists": 4, "tracks": 150}."""
    s = await _typed(explo, _explo_fields({k: payload[k] for k in ("url", "username", "password") if payload.get(k)}))
    if not s["url"]:
        _bad("Enter Explo's address first")
    try:
        data = await asyncio.to_thread(explo.fetch, s, explo.Session())
    except ApiError as e:
        _failed("Explo", e)
    return {"ok": True, "playlists": len(data["playlists"]), "tracks": sum(len(p["tracks"]) for p in data["playlists"])}


# --- Authelia -------------------------------------------------------------------------

AUTHELIA_RANGES = {"24h": (86400, 3600), "7d": (604800, 21600), "30d": (2592000, 86400)}


@router.get("/api/authelia")
async def get_authelia(range: str = "24h", current_user: str = Depends(main.require_admin)):
    """Sign-ins over a range: totals and one bucket per hour (24h), 6 hours
    (7d) or day (30d)."""
    settings = await asyncio.to_thread(authelia.read_settings, main.DB_PATH)
    status = main.authelia_status
    span, bucket = AUTHELIA_RANGES.get(range, AUTHELIA_RANGES["24h"])
    now = time.time()
    rows = await asyncio.to_thread(authelia.history, main.DB_PATH, now - span, bucket) if status.configured else []
    totals = {c: sum(r[c] for r in rows) for c in authelia.COLUMNS}
    return {"status": status.public(), "now": now, "range": range, "bucket": bucket, "history": rows,
            "totals": totals if status.configured else None, "burst": settings["burst"],
            "recent_failed": status.burst[0] if status.configured else None,
            "url": settings["url"] if authelia.ready(settings) else ""}


def _authelia_fields(payload: dict) -> dict:
    out = _fields(payload, "Authelia", modes=("alerts",))
    _choice(payload, "burst", authelia.BURST_CHOICES, out)
    return out


@router.get("/api/settings/authelia")
async def get_authelia_settings(current_user: str = Depends(main.require_admin)):
    return authelia.public_settings(await asyncio.to_thread(authelia.read_settings, main.DB_PATH))


@router.put("/api/settings/authelia")
async def set_authelia_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "burst", "alerts"}: the fields present change."""
    change = _authelia_fields(payload)

    async def poll():
        if "url" in change:
            main.authelia_status.totals = None      # another Authelia: start counting afresh
        await main.poll_authelia()
    return await _save(authelia, main._authelia_settings_lock, change, request, current_user, "authelia_changed", poll,
                       {"burst": "failed sign-ins that alert"})


@router.post("/api/authelia/test")
async def test_authelia(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"ok": true, "totals": {"ok": 120, "failed": 4, ...}}: the counters since Authelia started."""
    s = await _typed(authelia, _authelia_fields({k: payload[k] for k in ("url",) if payload.get(k)}))
    if not s["url"]:
        _bad("Enter the address of Authelia's metrics first")
    try:
        totals = await asyncio.to_thread(authelia.fetch, s["url"])
    except ApiError as e:
        _failed("Authelia", e)
    return {"ok": True, "totals": {k: int(v) for k, v in totals.items()}}


# --- The public status page -------------------------------------------------------------

@router.get("/api/public/status")
async def public_status(x_status_token: str = Header(None)):
    """The status page's services, without signing in: the link's token or a 404."""
    settings = await asyncio.to_thread(statuspage.read_settings, main.DB_PATH)
    if not statuspage.token_ok(settings, x_status_token):
        raise HTTPException(status_code=404, detail="Not Found")
    now = time.time()
    return await asyncio.to_thread(main.statuspage_cache.get, now, lambda: statuspage.public(
        settings, main.services_list, main.DB_PATH, now))


@router.get("/api/settings/statuspage")
async def get_statuspage_settings(current_user: str = Depends(main.require_admin)):
    """With the link's token, so an admin can copy the link, and the services to choose from."""
    settings = await asyncio.to_thread(statuspage.read_settings, main.DB_PATH)
    return {**statuspage.admin_view(settings), "available": [s.get("name") for s in main.services_list]}


@router.put("/api/settings/statuspage")
async def set_statuspage_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "title", "services": [names]}. Turning it on the first time makes the link."""
    change = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            _bad("enabled must be true or false")
        change["enabled"] = payload["enabled"]
    if "title" in payload:
        title = str(payload["title"] or "").strip()
        if not 0 < len(title) <= statuspage.TITLE_MAX:
            _bad(f"the title is 1 to {statuspage.TITLE_MAX} characters")
        change["title"] = title
    if "services" in payload:
        names = payload["services"]
        known = {s.get("name") for s in main.services_list}
        if not isinstance(names, list) or not all(isinstance(n, str) and n in known for n in names):
            _bad("services must be names from the Services page")
        change["services"] = list(dict.fromkeys(names))[:50]

    async def poll():
        main.statuspage_cache.clear()
    async with main._statuspage_settings_lock:
        settings = await asyncio.to_thread(statuspage.read_settings, main.DB_PATH)
        if change.get("enabled") and not settings["token"]:
            change["token"] = statuspage.new_token()
    out = await _save(statuspage, main._statuspage_settings_lock, change, request, current_user,
                      "statuspage_changed", poll, {"services": "services shown", "token": "link"})
    settings = await asyncio.to_thread(statuspage.read_settings, main.DB_PATH)
    return {**statuspage.admin_view(settings), "available": [s.get("name") for s in main.services_list]}


@router.post("/api/settings/statuspage/new-link")
async def new_statuspage_link(request: Request, current_user: str = Depends(main.require_admin)):
    """A new secret link; the old one stops working at once."""
    async def poll():
        main.statuspage_cache.clear()
    await _save(statuspage, main._statuspage_settings_lock, {"token": statuspage.new_token()}, request, current_user,
                "statuspage_changed", poll, {"token": "a new link"})
    settings = await asyncio.to_thread(statuspage.read_settings, main.DB_PATH)
    return {**statuspage.admin_view(settings), "available": [s.get("name") for s in main.services_list]}
