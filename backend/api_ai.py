"""The AI page: OmniRoute, Open WebUI and Ollama, and the chat.

Each has GET/PUT /api/settings/<name> (admin, audited), POST /api/<name>/test
(admin) and GET /api/<name> (any account). Secrets never go back: settings
say has_token or has_key. OmniRoute's requests (models and token counts)
reach viewers only when its "names" setting is "everyone"; failure messages
and addresses only ever reach admins.

POST /api/openwebui/chat (admins only) sends a conversation to Open WebUI
and streams the answer back as lines of JSON: {"delta": text}, then
{"done": true}, or {"error": why}. Nothing of it is stored or logged.
"""
import asyncio
import json
import threading
import time

from fastapi import APIRouter, Request, HTTPException, Depends
from fastapi.responses import StreamingResponse

import ollama
import omniroute
import openwebui
from apiclient import ApiError
from api_integrations import _admin, _bad, _failed, _fields, _names, _save, _typed

import main

router = APIRouter()
CHATS_AT_ONCE = 3
_chats = {"open": 0}


# --- OmniRoute --------------------------------------------------------------------

@router.get("/api/omniroute")
async def get_omniroute(current_user: str = Depends(main.get_current_user)):
    """Each provider's state; the latest requests for accounts allowed them."""
    settings = await asyncio.to_thread(omniroute.read_settings, main.DB_PATH)
    status = main.omniroute_status
    data = status.data
    admin, names = _admin(current_user), _names(current_user, settings)
    now = time.time()
    out = {"status": status.public(), "names": names, "now": now, "providers": None, "requests": None,
           "usage": None, "quotas": None,
           "url": settings["url"] if admin and omniroute.ready(settings) else ""}
    if data:
        out["providers"] = omniroute.providers(data, now)
        if names:
            out["requests"] = [r if admin else {**r, "error": ""} for r in data["requests"]]
    slow = status.slow if data else None
    if slow:
        usage = slow.get("usage")
        if usage and not names:           # the days' totals, without which models
            usage = {"models": [], "days": [{**d, "models": {}, "other": d["tokens"]} for d in usage["days"]]}
        out["usage"] = usage
        out["quotas"] = slow.get("quotas")
        out["slow_at"] = status.slow_at
        out["slow_errors"] = slow.get("errors", []) if admin else []
    return out


def _omniroute_fields(payload: dict) -> dict:
    return _fields(payload, "OmniRoute", "token", modes=("alerts", "quota_alerts"), shown=("names",))


@router.get("/api/settings/omniroute")
async def get_omniroute_settings(current_user: str = Depends(main.require_admin)):
    return omniroute.public_settings(await asyncio.to_thread(omniroute.read_settings, main.DB_PATH))


@router.put("/api/settings/omniroute")
async def set_omniroute_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "token", "alerts", "names"}: the fields present change."""
    return await _save(omniroute, main._omniroute_settings_lock, _omniroute_fields(payload), request, current_user,
                       "omniroute_changed", main.poll_omniroute,
                       {"alerts": "provider alerts", "names": "who sees requests", "quota_alerts": "quota alerts"})


@router.post("/api/omniroute/test")
async def test_omniroute(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try OmniRoute with the typed address and token, or the saved ones:
    {"ok": true, "providers": 6, "failing": 1}."""
    s = await _typed(omniroute, _omniroute_fields({k: payload[k] for k in ("url", "token") if payload.get(k)}))
    if not s["url"] or not s["token"]:
        _bad("Enter OmniRoute's address and access token first")
    try:
        data = await asyncio.to_thread(omniroute.fetch, s["url"], s["token"])
    except ApiError as e:
        _failed("OmniRoute", e)
    shown = omniroute.providers(data, time.time())
    return {"ok": True, "providers": len(shown), "failing": sum(p["state"] == "error" for p in shown)}


# --- Open WebUI -------------------------------------------------------------------

@router.get("/api/openwebui")
async def get_openwebui(current_user: str = Depends(main.get_current_user)):
    """Its version and how many models it offers; the models themselves, and
    whether this account may chat, for admins."""
    settings = await asyncio.to_thread(openwebui.read_settings, main.DB_PATH)
    status = main.openwebui_status
    data = status.data
    admin = _admin(current_user)
    out = {"status": status.public(), "now": time.time(), "version": None, "count": None, "models": None,
           "chat": admin and openwebui.ready(settings),
           "url": settings["url"] if admin and openwebui.ready(settings) else ""}
    if data:
        out.update(version=data["version"], count=data["count"])
        if admin:
            out["models"] = data["models"]
    return out


def _openwebui_fields(payload: dict) -> dict:
    return _fields(payload, "Open WebUI", "key", modes=("alerts",))


@router.get("/api/settings/openwebui")
async def get_openwebui_settings(current_user: str = Depends(main.require_admin)):
    return openwebui.public_settings(await asyncio.to_thread(openwebui.read_settings, main.DB_PATH))


@router.put("/api/settings/openwebui")
async def set_openwebui_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "alerts"}: the fields present change."""
    return await _save(openwebui, main._openwebui_settings_lock, _openwebui_fields(payload), request, current_user,
                       "openwebui_changed", main.poll_openwebui, {"alerts": "key alerts"})


@router.post("/api/openwebui/test")
async def test_openwebui(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Open WebUI with the typed address and key, or the saved ones:
    {"ok": true, "version": "0.9.1", "models": 14}."""
    s = await _typed(openwebui, _openwebui_fields({k: payload[k] for k in ("url", "key") if payload.get(k)}))
    if not s["url"] or not s["key"]:
        _bad("Enter Open WebUI's address and API key first")
    try:
        data = await asyncio.to_thread(openwebui.fetch, s["url"], s["key"])
    except ApiError as e:
        _failed("Open WebUI", e)
    return {"ok": True, "version": data["version"], "models": data["count"]}


@router.post("/api/openwebui/chat")
async def chat(payload: dict, current_user: str = Depends(main.require_admin)):
    """{"model", "messages": [{"role", "content"}]}: the answer, streamed."""
    settings = await asyncio.to_thread(openwebui.read_settings, main.DB_PATH)
    if not openwebui.ready(settings):
        _bad("Connect Open WebUI under Settings first")
    model = payload.get("model")
    if not isinstance(model, str) or not 0 < len(model) <= 200:
        _bad("choose a model")
    try:
        messages = openwebui.clean_messages(payload.get("messages"))
    except ValueError as e:
        _bad(str(e))
    if _chats["open"] >= CHATS_AT_ONCE:
        raise HTTPException(status_code=429, detail="Too many answers on the way: wait for one to finish")

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    stop = threading.Event()

    def put(kind: str, value):
        loop.call_soon_threadsafe(queue.put_nowait, (kind, value))

    def work():
        try:
            openwebui.stream_chat(settings["url"], settings["key"], model, messages, put, stop.is_set)
        except ApiError as e:
            put("error", str(e))
        except Exception as e:
            put("error", f"unexpected error: {e}")
        finally:
            put("end", None)

    async def answer():
        _chats["open"] += 1
        asyncio.create_task(asyncio.to_thread(work))      # work() reports its own errors
        failed = False
        try:
            while True:
                kind, value = await queue.get()
                if kind == "end":
                    break
                failed = failed or kind == "error"
                yield json.dumps({kind: value}) + "\n"
            if not failed:
                yield json.dumps({"done": True}) + "\n"
        finally:
            stop.set()                     # the page went away: stop reading Open WebUI
            _chats["open"] -= 1

    # No buffering on the way (nginx), so the words arrive as they are written.
    return StreamingResponse(answer(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# --- Ollama -------------------------------------------------------------------------

@router.get("/api/ollama")
async def get_ollama(current_user: str = Depends(main.get_current_user)):
    """The models loaded now, how much of each is in the GPU's memory, and how
    many are installed."""
    settings = await asyncio.to_thread(ollama.read_settings, main.DB_PATH)
    status = main.ollama_status
    return {"status": status.public(), "now": time.time(), "data": status.data,
            "url": settings["url"] if _admin(current_user) and ollama.ready(settings) else ""}


@router.get("/api/settings/ollama")
async def get_ollama_settings(current_user: str = Depends(main.require_admin)):
    return ollama.public_settings(await asyncio.to_thread(ollama.read_settings, main.DB_PATH))


@router.put("/api/settings/ollama")
async def set_ollama_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url"}: the fields present change."""
    return await _save(ollama, main._ollama_settings_lock, _fields(payload, "Ollama"), request, current_user,
                       "ollama_changed", main.poll_ollama)


@router.post("/api/ollama/test")
async def test_ollama(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try Ollama at the typed address, or the saved one:
    {"ok": true, "version": "0.13.0", "loaded": 1, "installed": 9}."""
    s = await _typed(ollama, _fields({k: payload[k] for k in ("url",) if payload.get(k)}, "Ollama"))
    if not s["url"]:
        _bad("Enter Ollama's address first")
    try:
        data = await asyncio.to_thread(ollama.fetch, s["url"])
    except ApiError as e:
        _failed("Ollama", e)
    return {"ok": True, "version": data["version"], "loaded": len(data["loaded"]), "installed": data["installed"]}
