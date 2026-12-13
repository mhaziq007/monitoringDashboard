"""The Media page: Immich (immich.py). Jellyfin and the *arr apps can join here.

Endpoints only: shared state and helpers live in main.py and are read from it
at call time.
"""

import asyncio
import time
import urllib.parse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

import immich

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
async def photo(asset_id: str, current_user: str = Depends(main.get_current_user)):
    """A photo handed out by /api/immich/photos, as Immich's screen-sized
    preview. Any other id is refused, so this cannot browse the library."""
    settings = await asyncio.to_thread(immich.read_settings, main.DB_PATH)
    status = main.immich_status
    if not photos_allowed(current_user, settings) or not immich.UUID.match(asset_id) \
            or not status.may_serve(asset_id):
        raise HTTPException(status_code=404, detail="No such photo")
    image = status.cached_image(asset_id)
    if image is None:
        try:
            image = await asyncio.to_thread(immich.fetch_preview, settings["url"], settings["key"], asset_id)
        except immich.ImmichError as e:
            raise HTTPException(status_code=502, detail=f"Immich: {e}")
        status.keep_image(asset_id, image)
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
