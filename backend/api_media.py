"""The Media page: Immich (immich.py) and Jellyfin (jellyfin.py). Downloads: api_downloads.py.

Endpoints only: shared state and helpers live in main.py and are read from it
at call time.
"""

import asyncio
import time
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

import immich
import jellyfin
from apiclient import clean_secret, clean_url

import main

router = APIRouter()


def photos_allowed(username: str, settings: dict) -> bool:
    if not immich.ready(settings) or settings["photos"] == "off":
        return False
    return settings["photos"] == "everyone" or main.user_role(username) == "admin"


@router.get("/api/immich")
async def get_immich(current_user: str = Depends(main.get_current_user)):
    """The library, its storage and its job queues, as last read (any account),
    and whether this account is shown the photo frame."""
    settings = await asyncio.to_thread(immich.read_settings, main.DB_PATH)
    admin = main.user_role(current_user) == "admin"
    return {
        "status": main.immich_status.public(),
        **(main.immich_status.overview or {"version": None, "storage": None, "library": None,
                                           "queues": None, "notes": []}),
        # Queues with jobs waiting and none running for as long as the alert waits.
        "stuck": [q["name"] for q in immich.stuck_queues(main.immich_status, time.time(), immich.STUCK_AFTER)],
        "photos": photos_allowed(current_user, settings),
        # "On this day", to the same accounts as the photo frame.
        "memories": main.immich_status.memories if photos_allowed(current_user, settings) else None,
        "memories_note": main.immich_status.memories_error if admin else "",
        # Only admins are told where Immich is, for "Open in Immich".
        "url": settings["url"] if admin and immich.ready(settings) else "",
    }


@router.get("/api/immich/photos")
async def next_photos(count: int = Query(6, ge=1, le=12), current_user: str = Depends(main.get_current_user)):
    """The next few photos for the frame: [{"id", "taken", "place", "width", "height"}]."""
    settings = await asyncio.to_thread(immich.read_settings, main.DB_PATH)
    if not photos_allowed(current_user, settings):
        raise HTTPException(status_code=404, detail="The photo frame is off")

    def pick():
        return main.immich_status.next_photos(
            count, time.time(), lambda: immich.random_photos(settings["url"], settings["key"]))
    try:
        return await asyncio.to_thread(pick)
    except immich.ImmichError as e:
        raise HTTPException(status_code=502, detail=f"Immich: {e}")


@router.get("/api/immich/photos/{asset_id}")
async def photo(asset_id: str, size: str = Query("preview", pattern="^(preview|thumbnail)$"),
                current_user: str = Depends(main.get_current_user)):
    """A photo handed out by /api/immich/photos or in today's memories, as
    Immich's screen-sized preview (or its thumbnail). Any other id is refused,
    so this cannot browse the library."""
    settings = await asyncio.to_thread(immich.read_settings, main.DB_PATH)
    status = main.immich_status
    if not photos_allowed(current_user, settings) or not immich.UUID.match(asset_id) \
            or not status.may_serve(asset_id):
        raise HTTPException(status_code=404, detail="No such photo")
    cached = f"{asset_id}:{size}"
    image = status.cached_image(cached)
    if image is None:
        try:
            image = await asyncio.to_thread(immich.fetch_preview, settings["url"], settings["key"], asset_id, size)
        except immich.ImmichError as e:
            raise HTTPException(status_code=502, detail=f"Immich: {e}")
        status.keep_image(cached, image)
    data, kind = image
    return Response(content=data, media_type=kind, headers={"Cache-Control": "private, max-age=3600"})


# --- Settings -------------------------------------------------------------------------

def _immich_fields(payload: dict) -> dict:
    """Validated changes from a settings payload; only the fields present."""
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "url" in payload:
        url = payload["url"]
        if not isinstance(url, str) or len(url) > 300 or not (
                url.strip() == "" or (url.strip().startswith(("http://", "https://"))
                                      and urllib.parse.urlsplit(url.strip()).hostname)):
            raise HTTPException(status_code=400, detail="Immich's address must start with http:// or https://")
        if "@" in urllib.parse.urlsplit(url.strip()).netloc:
            raise HTTPException(status_code=400, detail="Leave the user name and password out of the address; "
                                                        "the API key is all Immich needs")
        url = url.strip().rstrip("/")
        if url.endswith("/api"):
            url = url[:-4]   # the address of Immich, not of its API
        out["url"] = url
    if payload.get("key") is not None:
        key = payload["key"]
        if not isinstance(key, str) or len(key) > 256 or any(c.isspace() for c in key.strip()):
            raise HTTPException(status_code=400, detail="That does not look like an Immich API key")
        out["key"] = key.strip()
    if "photos" in payload:
        if payload["photos"] not in immich.VISIBILITY:
            raise HTTPException(status_code=400, detail="photos must be admins, everyone or off")
        out["photos"] = payload["photos"]
    return out


@router.get("/api/settings/immich")
async def get_immich_settings(current_user: str = Depends(main.require_admin)):
    return immich.public_settings(await asyncio.to_thread(immich.read_settings, main.DB_PATH))


@router.put("/api/settings/immich")
async def set_immich_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "photos"}: the fields present change. A key of
    null (or absent) keeps the stored one; "" clears it."""
    change = _immich_fields(payload)
    async with main._immich_settings_lock:
        def apply():
            settings = immich.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            immich.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "immich_changed", username=current_user, actor=current_user,
                               detail=", ".join("API key" if k == "key" else k for k in changed))
        if any(k in changed for k in ("enabled", "url", "key")):
            main.immich_status.pool, main.immich_status.pool_at = [], 0.0
            await main.poll_immich()
    return immich.public_settings(settings)


@router.post("/api/immich/test")
async def test_immich(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Immich with the typed address and key, or the saved ones for any
    left blank: {"ok": true, "version": "3.4.2", "notes": [...]}."""
    typed = _immich_fields({k: payload[k] for k in ("url", "key") if payload.get(k)})
    settings = {**await asyncio.to_thread(immich.read_settings, main.DB_PATH), **typed}
    if not settings["url"] or not settings["key"]:
        raise HTTPException(status_code=400, detail="Enter Immich's address and an API key first")
    try:
        overview = await asyncio.to_thread(immich.fetch_overview, settings["url"], settings["key"])
        photos = await asyncio.to_thread(immich.random_photos, settings["url"], settings["key"], 1)
    except immich.ImmichError as e:
        raise HTTPException(status_code=502, detail=f"Immich: {e}")
    return {"ok": True, "version": overview["version"], "notes": overview["notes"], "photos": bool(photos)}


# --- Jellyfin (jellyfin.py) ------------------------------------------------------------

def jellyfin_allowed(username: str, settings: dict) -> bool:
    """Whether this account sees what is playing and what was added."""
    if not jellyfin.ready(settings) or settings["show"] == "off":
        return False
    return settings["show"] == "everyone" or main.user_role(username) == "admin"


@router.get("/api/jellyfin")
async def get_jellyfin(current_user: str = Depends(main.get_current_user)):
    """The library's counts to any account; what is playing and what was
    added only to accounts the setting allows."""
    settings = await asyncio.to_thread(jellyfin.read_settings, main.DB_PATH)
    status = main.jellyfin_status
    library = status.library.data or {}
    shown = jellyfin_allowed(current_user, settings)
    playing = recent = None
    if shown:
        playing = status.sessions.data or []
        recent = library.get("recent") or []
        status.hand_out([p["item"]["poster"] for p in playing] + [r["poster"] for r in recent])
    admin = main.user_role(current_user) == "admin"
    return {"status": status.public(), "version": library.get("version"), "server": library.get("server"),
            "counts": library.get("counts"), "shown": shown, "playing": playing, "recent": recent,
            # When `playing` was read, by the server's clock: the page moves positions on from there.
            "playing_at": status.sessions.checked if shown else None, "now": time.time(),
            "url": settings["url"] if admin and jellyfin.ready(settings) else ""}


@router.get("/api/jellyfin/posters/{item_id}")
async def jellyfin_poster(item_id: str, current_user: str = Depends(main.get_current_user)):
    """The poster of an item /api/jellyfin has just listed; nothing else."""
    settings = await asyncio.to_thread(jellyfin.read_settings, main.DB_PATH)
    status = main.jellyfin_status
    if not jellyfin_allowed(current_user, settings) or not jellyfin.ITEM_ID.match(item_id) \
            or not status.may_serve(item_id):
        raise HTTPException(status_code=404, detail="No such poster")
    image = status.cached_image(item_id)
    if image is None:
        try:
            image = await asyncio.to_thread(jellyfin.fetch_poster, settings["url"], settings["key"], item_id)
        except jellyfin.ApiError as e:
            raise HTTPException(status_code=404 if e.status == 404 else 502, detail=f"Jellyfin: {e}")
        status.keep_image(item_id, image)
    return Response(content=image[0], media_type=image[1], headers={"Cache-Control": "private, max-age=86400"})


def _jellyfin_fields(payload: dict) -> dict:
    out = {}
    try:
        if "url" in payload:
            out["url"] = clean_url(payload["url"], "Jellyfin")
        if payload.get("key") is not None:
            out["key"] = clean_secret(payload["key"], "Jellyfin API key")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)[:1].upper() + str(e)[1:])
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "show" in payload:
        if payload["show"] not in jellyfin.VISIBILITY:
            raise HTTPException(status_code=400, detail="show must be admins, everyone or off")
        out["show"] = payload["show"]
    if "hidden_libraries" in payload:
        hidden = payload["hidden_libraries"]
        if not isinstance(hidden, list) or len(hidden) > 100 or not all(
                isinstance(h, str) and jellyfin.ITEM_ID.match(h) for h in hidden):
            raise HTTPException(status_code=400, detail="hidden_libraries must be a list of library ids")
        out["hidden_libraries"] = list(dict.fromkeys(hidden))
    return out


@router.get("/api/settings/jellyfin")
async def get_jellyfin_settings(current_user: str = Depends(main.require_admin)):
    settings = jellyfin.public_settings(await asyncio.to_thread(jellyfin.read_settings, main.DB_PATH))
    # The libraries as last read, for the "leave out of Recently added" list.
    settings["libraries"] = (main.jellyfin_status.library.data or {}).get("libraries", [])
    return settings


@router.put("/api/settings/jellyfin")
async def set_jellyfin_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "show", "hidden_libraries"}: the fields present
    change. A key left out or null keeps the stored one."""
    change = _jellyfin_fields(payload)
    async with main._jellyfin_settings_lock:
        def apply():
            settings = jellyfin.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            jellyfin.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        names = {"key": "API key", "show": "who sees it", "hidden_libraries": "libraries left out"}
        await main.audit_event(request, "jellyfin_changed", username=current_user, actor=current_user,
                               detail=", ".join(names.get(k, k) for k in changed))
        if any(k in changed for k in ("enabled", "url", "key", "hidden_libraries")):
            await main.poll_jellyfin(library=True)
    return await get_jellyfin_settings(current_user)


@router.post("/api/jellyfin/test")
async def test_jellyfin(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Jellyfin with the typed address and key, or the saved ones for any
    left blank: {"ok", "version", "server", "playing", "libraries"}."""
    typed = _jellyfin_fields({k: payload[k] for k in ("url", "key") if payload.get(k)})
    settings = {**await asyncio.to_thread(jellyfin.read_settings, main.DB_PATH), **typed}
    if not settings["url"] or not settings["key"]:
        raise HTTPException(status_code=400, detail="Enter Jellyfin's address and an API key first")
    try:
        library = await asyncio.to_thread(jellyfin.fetch_library, settings["url"], settings["key"],
                                          settings["hidden_libraries"])
        playing = await asyncio.to_thread(jellyfin.fetch_sessions, settings["url"], settings["key"])
    except jellyfin.ApiError as e:
        raise HTTPException(status_code=502, detail=f"Jellyfin: {e}")
    return {"ok": True, "version": library["version"], "server": library["server"], "playing": len(playing),
            "libraries": library["libraries"]}
