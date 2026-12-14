"""Open WebUI: whether it answers and which models it offers, read every 5
minutes, and a chat with those models on the AI page (admins only).

Open WebUI takes an API key in Authorization: Bearer (an admin turns API keys
on under Admin Panel, Settings, General; then each user makes one under
Settings, Account). Read (backend/open_webui/main.py):
- GET /api/version: {"version": "0.9.1", ...}, no key needed.
- GET /api/models: {"data": [{id, name, owned_by, ...}]}, the models that
  key's user may use, Ollama's and OmniRoute's included when Open WebUI is
  connected to them.
- POST /api/chat/completions with {"model", "messages", "stream": true}:
  OpenAI's streamed answer, lines of "data: {choices: [{delta: {content}}]}"
  ending with "data: [DONE]". Sent without a chat_id, nothing is saved in
  Open WebUI's chat list; the dashboard keeps nothing either.

Told: Open WebUI refusing the key. Down is its service probe's job.
"""

import json
from typing import Callable, List, Optional

from apiclient import ApiError, Reading, call, load_settings, open_stream, save_settings  # noqa: F401

POLL_EVERY = 300
REFUSED_AFTER = 600
MODELS_SHOWN = 200
CHAT_TIMEOUT = 180            # seconds Open WebUI may go quiet mid-answer (a model loading)
MESSAGES_MAX = 40
MESSAGE_CHARS = 20000
CHAT_CHARS = 100000
ROLES = ("system", "user", "assistant")

SETTINGS_KEY = "openwebui"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "key": "", "alerts": "notify"}


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_key": bool(settings["key"]),
            "alerts": settings["alerts"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["key"])


def fetch(url: str, key: str) -> dict:
    version = call("Open WebUI", url, "/api/version")
    if not isinstance(version, dict) or "version" not in version:
        raise ApiError("Open WebUI's answer was not its version: is this the right URL?", refused=True)
    models = call("Open WebUI", url, "/api/models", {"Authorization": f"Bearer {key}"})
    if not isinstance(models, dict) or not isinstance(models.get("data"), list):
        raise ApiError("Open WebUI's answer was not its model list: is this the right URL?", refused=True)
    found = []
    for m in models["data"]:
        if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"]:
            found.append({"id": m["id"][:200], "name": str(m.get("name") or m["id"])[:120],
                          "owned_by": str(m.get("owned_by") or "")[:40]})
    return {"version": str(version.get("version") or "")[:20], "models": found[:MODELS_SHOWN],
            "count": len(found)}


def clean_messages(messages) -> List[dict]:
    """The conversation as sent by the page, checked: ValueError says what is wrong."""
    if not isinstance(messages, list) or not messages:
        raise ValueError("send at least one message")
    if len(messages) > MESSAGES_MAX:
        raise ValueError(f"at most {MESSAGES_MAX} messages: start a new chat")
    out, total = [], 0
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ROLES or not isinstance(m.get("content"), str):
            raise ValueError("each message needs a role (system, user or assistant) and text")
        if len(m["content"]) > MESSAGE_CHARS:
            raise ValueError(f"a message can be at most {MESSAGE_CHARS:,} characters")
        total += len(m["content"])
        out.append({"role": m["role"], "content": m["content"]})
    if total > CHAT_CHARS:
        raise ValueError("this chat is too long: start a new one")
    if out[-1]["role"] != "user":
        raise ValueError("the last message must be yours")
    return out


def _delta(payload: dict) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    part = choices[0].get("delta") or choices[0].get("message") or {}
    text = part.get("content") if isinstance(part, dict) else None
    return text if isinstance(text, str) else ""


def _error(payload: dict) -> str:
    error = payload.get("error") or payload.get("detail")
    if isinstance(error, dict):
        error = error.get("message") or error.get("detail") or ""
    return str(error or "")[:300]


def stream_chat(url: str, key: str, model: str, messages: List[dict], put: Callable[[str, str], None],
                stopped: Callable[[], bool]):
    """Send the chat and call put("delta", text) as the answer arrives;
    put("error", why) when Open WebUI reports one. Stops when `stopped()`."""
    response = open_stream("Open WebUI", url, "/api/chat/completions", {"Authorization": f"Bearer {key}"},
                           {"model": model, "messages": messages, "stream": True}, timeout=CHAT_TIMEOUT)
    try:
        if "text/event-stream" not in response.headers.get("Content-Type", ""):
            # Some errors (and models that cannot stream) come back as one JSON answer.
            payload = json.loads(response.read(4 * 1024 * 1024) or b"null")
            if isinstance(payload, dict) and _error(payload):
                put("error", _error(payload))
            elif isinstance(payload, dict):
                put("delta", _delta(payload))
            return
        for raw in response:
            if stopped():
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                return
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            if not isinstance(payload, dict):
                continue
            if _error(payload) and not payload.get("choices"):
                put("error", _error(payload))
                return
            text = _delta(payload)
            if text:
                put("delta", text)
    except (TimeoutError, OSError) as e:
        raise ApiError(f"Open WebUI stopped answering: {e}")
    finally:
        response.close()


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
