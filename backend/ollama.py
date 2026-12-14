"""Ollama: the models it has loaded and how much of each sits in the GPU's
memory, read every 30 seconds and shown on the AI page.

Ollama's API needs no key (api/types.go, server/routes.go). Read:
- GET /api/version: {"version": "0.13.0"}.
- GET /api/ps: {"models": [{name, model, size, size_vram, expires_at,
  context_length, details: {family, parameter_size, quantization_level}}]}:
  what is loaded now. size_vram below size means part of the model runs on
  the CPU.
- GET /api/tags: {"models": [{name, size, ...}]}: what is installed.

Told: nothing. Ollama being down is its service probe's job.
"""

import re
from datetime import datetime
from typing import Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 30
LOADED_SHOWN = 12

SETTINGS_KEY = "ollama"
DEFAULT_SETTINGS = {"enabled": False, "url": ""}


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


def _when(value) -> Optional[float]:
    """Go's time ("2026-12-14T10:05:00.123456789+05:00") as seconds."""
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return None
    # Python reads at most 6 fractional digits; Go writes up to 9.
    text = re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def parse_loaded(m: dict) -> dict:
    details = m.get("details") if isinstance(m.get("details"), dict) else {}
    size, vram = as_int(m.get("size")) or 0, as_int(m.get("size_vram")) or 0
    return {
        "name": str(m.get("name") or m.get("model") or "")[:120],
        "size": size, "vram": vram, "gpu_pct": round(vram / size * 100) if size > 0 else None,
        "context": as_int(m.get("context_length")) or as_int(details.get("context_length")),
        "until": _when(m.get("expires_at")),
        "family": str(details.get("family") or "")[:40],
        "params": str(details.get("parameter_size") or "")[:20],
        "quant": str(details.get("quantization_level") or "")[:20],
    }


def fetch(url: str) -> dict:
    version = call("Ollama", url, "/api/version")
    if not isinstance(version, dict) or "version" not in version:
        raise ApiError("Ollama's answer was not its version: is this the right URL?", refused=True)
    ps = call("Ollama", url, "/api/ps")
    tags = call("Ollama", url, "/api/tags")
    loaded = [parse_loaded(m) for m in (ps.get("models") or [] if isinstance(ps, dict) else [])
              if isinstance(m, dict)]
    installed = [m for m in (tags.get("models") or [] if isinstance(tags, dict) else []) if isinstance(m, dict)]
    return {
        "version": str(version.get("version") or "")[:20],
        "loaded": sorted(loaded, key=lambda m: -m["size"])[:LOADED_SHOWN],
        "installed": len(installed),
        "installed_bytes": sum(as_int(m.get("size")) or 0 for m in installed),
    }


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
