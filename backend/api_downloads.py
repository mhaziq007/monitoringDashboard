"""Downloads on the Media page: the Arr apps and qBittorrent (downloads.py).

Endpoints only: shared state and helpers live in main.py and are read from it
at call time.
"""

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException, Request

import downloads
from apiclient import ApiError, clean_secret, clean_url

import main

router = APIRouter()


def titles_allowed(username: str, settings: dict) -> bool:
    return settings["titles"] == "everyone" or main.user_role(username) == "admin"


@router.get("/api/downloads")
async def get_downloads(current_user: str = Depends(main.get_current_user)):
    """Each Arr app's health and queue, and qBittorrent's speeds and downloads,
    as last read (any account). Titles only for accounts allowed them."""
    settings = await asyncio.to_thread(downloads.read_settings, main.DB_PATH)
    titles = titles_allowed(current_user, settings)
    status = main.downloads_status
    apps = []
    for app in settings["apps"]:
        if not downloads.app_ready(app):
            continue
        reading = status.apps.get(app["id"]) or downloads.Reading()
        data = reading.data or {}
        queue = data.get("queue")
        if queue is not None:
            queue = {"total": queue["total"], "problem_count": len(queue["problems"]),
                     "problems": queue["problems"] if titles else None}
        apps.append({"id": app["id"], "kind": app["kind"], "name": app["name"] or downloads.KINDS[app["kind"]][0],
                     "status": reading.public(), "version": data.get("version"),
                     "health": data.get("health", []), "queue": queue})
    qbit = None
    if status.qbit_on:
        data = status.qbit.data or {}
        qbit = {"status": status.qbit.public(), **{k: data.get(k) for k in (
            "version", "connection", "dl_speed", "up_speed", "counts", "listed_total")},
            "torrents": data.get("torrents") if titles else None}
    return {"apps": apps, "qbit": qbit, "titles": titles, "stalled_hours": settings["stalled_hours"],
            "now": time.time()}


def _app_fields(app, existing: dict, taken: set) -> dict:
    if not isinstance(app, dict):
        raise HTTPException(status_code=400, detail="each app must be an object")
    kind = app.get("kind")
    if kind not in downloads.KINDS:
        raise HTTPException(status_code=400, detail=f"kind must be one of {', '.join(downloads.KINDS)}")
    label = downloads.KINDS[kind][0]
    name = str(app.get("name") or "").strip()[:40] or label
    before = existing.get(app.get("id")) if isinstance(app.get("id"), str) else None
    try:
        url = clean_url(app.get("url"), name)
        key = clean_secret(app["key"], f"{label} API key") if app.get("key") is not None else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not isinstance(app.get("enabled", True), bool):
        raise HTTPException(status_code=400, detail="enabled must be true or false")
    app_id = before["id"] if before else downloads.make_id(name, taken)
    taken.add(app_id)
    return {"id": app_id, "kind": kind, "name": name, "url": url,
            "key": key if key is not None else (before["key"] if before and before["kind"] == kind else ""),
            "enabled": app.get("enabled", True)}


def _qbit_fields(payload, before: dict) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="qbit must be an object")
    out = dict(before)
    try:
        if "url" in payload:
            out["url"] = clean_url(payload["url"], "qBittorrent")
        if "username" in payload:
            out["username"] = str(payload["username"] or "").strip()[:100]
        if payload.get("password") is not None:
            password = str(payload["password"])
            if len(password) > 256:
                raise ValueError("that password is too long")
            out["password"] = password
        if payload.get("key") is not None:
            out["key"] = clean_secret(payload["key"], "qBittorrent API key")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    return out


def _changes(payload: dict, settings: dict) -> dict:
    change = {}
    if "apps" in payload:
        if not isinstance(payload["apps"], list) or len(payload["apps"]) > downloads.MAX_APPS:
            raise HTTPException(status_code=400, detail=f"apps must be a list of at most {downloads.MAX_APPS}")
        existing = {a["id"]: a for a in settings["apps"]}
        taken = {a.get("id") for a in payload["apps"] if isinstance(a, dict) and a.get("id") in existing}
        change["apps"] = [_app_fields(a, existing, taken) for a in payload["apps"]]
    if "qbit" in payload:
        change["qbit"] = _qbit_fields(payload["qbit"], settings["qbit"])
    if "titles" in payload:
        if payload["titles"] not in downloads.VISIBILITY:
            raise HTTPException(status_code=400, detail="titles must be admins or everyone")
        change["titles"] = payload["titles"]
    if "stalled_hours" in payload:
        hours = payload["stalled_hours"]
        if not isinstance(hours, int) or isinstance(hours, bool) or not 1 <= hours <= 168:
            raise HTTPException(status_code=400, detail="stalled_hours must be 1 to 168")
        change["stalled_hours"] = hours
    for field in ("stalled_alert", "arr_alert"):
        if field in payload:
            if payload[field] not in downloads.ALERT_MODES:
                raise HTTPException(status_code=400, detail=f"{field} must be notify, quiet or off")
            change[field] = payload[field]
    return change


@router.get("/api/settings/downloads")
async def get_downloads_settings(current_user: str = Depends(main.require_admin)):
    return downloads.public_settings(await asyncio.to_thread(downloads.read_settings, main.DB_PATH))


@router.put("/api/settings/downloads")
async def set_downloads_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"apps": [...], "qbit": {...}, "titles", "stalled_hours", "stalled_alert", "arr_alert"}: the fields
    present change. "apps" is the whole list; an app's key (and qBittorrent's
    password and key) left out or null keeps the stored one."""
    async with main._downloads_settings_lock:
        def apply():
            settings = downloads.read_settings(main.DB_PATH)
            change = _changes(payload, settings)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            downloads.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        names = {"apps": "Arr apps", "qbit": "qBittorrent", "titles": "who sees titles",
                 "stalled_hours": "stalled after", "stalled_alert": "stalled-download alerts",
                 "arr_alert": "Arr app alerts"}
        await main.audit_event(request, "downloads_changed", username=current_user, actor=current_user,
                               detail=", ".join(names[k] for k in changed))
        if {"apps", "qbit", "stalled_hours", "stalled_alert", "arr_alert"} & set(changed):
            if "qbit" in changed:
                main.downloads_status.session = downloads.QbitSession()
            await main.poll_downloads()
    return downloads.public_settings(settings)


@router.post("/api/downloads/test")
async def test_downloads(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"app": {"id"?, "kind", "url", "key"?}} or {"qbit": {...}}, with blanks
    taken from what is saved. Answers what the app said, or 502 with why."""
    settings = await asyncio.to_thread(downloads.read_settings, main.DB_PATH)
    try:
        if isinstance(payload.get("app"), dict):
            existing = {a["id"]: a for a in settings["apps"]}
            app = _app_fields(payload["app"], existing, set(existing))
            if not app["url"] or not app["key"]:
                raise HTTPException(status_code=400, detail="Enter the app's address and its API key first")
            data = await asyncio.to_thread(downloads.fetch_app, app)
            return {"ok": True, "version": data["version"],
                    "warnings": sum(1 for h in data["health"] if h["type"] != "notice"),
                    "queue": data["queue"]["total"] if data["queue"] else None}
        if isinstance(payload.get("qbit"), dict):
            q = _qbit_fields(payload["qbit"], settings["qbit"])
            if not q["url"]:
                raise HTTPException(status_code=400, detail="Enter qBittorrent's address first")
            data = await asyncio.to_thread(downloads.fetch_qbit, q, downloads.QbitSession(), time.time(), {})
            return {"ok": True, "version": data["version"], "connection": data["connection"],
                    "torrents": sum(data["counts"].values())}
    except ApiError as e:
        raise HTTPException(status_code=502, detail=str(e)[:1].upper() + str(e)[1:])
    raise HTTPException(status_code=400, detail="Say which to test: app or qbit")
