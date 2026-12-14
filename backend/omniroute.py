"""OmniRoute, the AI gateway: which providers it routes to and how each is
doing, and its latest requests, read every 30 seconds and shown on the AI page.

OmniRoute's management API takes an access token in Authorization: Bearer.
Made under its Settings, Access Tokens, a token with the "read" scope can
make every GET below and change nothing (src/server/authz/accessScopes.ts).
Read, as OmniRoute's own home page does:
- GET /api/providers: {"connections": [...]}, each with provider, isActive,
  testStatus ("active", "success", "unknown" are connected; "error",
  "expired", "unavailable" during a rate-limit cooldown are errors) and
  rateLimitedUntil. Keys come back masked; nothing but the fields used here
  is kept.
- GET /api/provider-metrics: {"metrics": {provider: {totalRequests,
  successRate, avgLatencyMs, lastRequestAt, lastErrorAt, lastStatus}}}.
- GET /api/usage/call-logs?limit=60&excludeTests=1: the latest requests,
  newest first, those in flight on top (active, status 0), each with model,
  provider, status, tokens {in, out, cacheRead, reasoning} and generationMs.

A provider is drawn in error when its connections are all failing or its last
request failed; active when a request is in flight or one finished in the
last 2 minutes; recent within the hour; idle otherwise.

Told: a provider in error for 15 minutes (one alert each, until it has worked
again for 10), and OmniRoute refusing the token. Down is its service probe's job.
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 30
REFUSED_AFTER = 600
FAILING_AFTER = 900
CLEAR_AFTER = 600
ACTIVE_FOR = 120           # a request this recent makes its provider "active"
RECENT_FOR = 3600
SEEN_WITHIN = 7 * 86400    # providers known only from traffic: drawn if used this week
REQUESTS_SHOWN = 20
PROVIDERS_SHOWN = 24

SETTINGS_KEY = "omniroute"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "token": "", "alerts": "notify", "names": "admins"}

CONNECTED = {"active", "success", "unknown"}
ERRORED = {"error", "expired", "unavailable", "prefix_shadowed"}
TEST_MARKS = {"connection-test", "test"}

# How OmniRoute names the common providers; anything else is spelled from its id.
KNOWN_NAMES = {
    "openai": "OpenAI", "anthropic": "Anthropic", "claude": "Claude", "openrouter": "OpenRouter",
    "ollama": "Ollama", "ollama-cloud": "Ollama Cloud", "gemini": "Gemini", "gemini-cli": "Gemini CLI",
    "groq": "Groq", "mistral": "Mistral", "deepseek": "DeepSeek", "xai": "xAI", "cerebras": "Cerebras",
    "together": "Together AI", "fireworks": "Fireworks", "nvidia": "NVIDIA NIM", "github": "GitHub Models",
    "cloudflare-ai": "Cloudflare AI", "duckduckgo": "DuckDuckGo AI Chat", "opencode": "OpenCode",
    "kimi": "Kimi", "qwen": "Qwen", "codex": "Codex", "cursor": "Cursor", "huggingface": "Hugging Face",
    "lmstudio": "LM Studio", "perplexity": "Perplexity", "cohere": "Cohere", "sambanova": "SambaNova",
}


# --- Settings -------------------------------------------------------------------

def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "has_token": bool(settings["token"]),
            "alerts": settings["alerts"], "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"] and settings["token"])


# --- Reading OmniRoute ---------------------------------------------------------------

def _when(value) -> Optional[float]:
    """An ISO time ("2026-12-14T09:00:00.000Z", or SQLite's "2026-12-14 09:00:00",
    which OmniRoute writes in UTC) as seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _num(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        return None
    return float(value)


def _pid(value) -> str:
    return str(value or "").strip().lower()[:80]


def label(provider: str, shown: str = "") -> str:
    if shown:
        return shown[:60]
    if provider in KNOWN_NAMES:
        return KNOWN_NAMES[provider]
    words = provider.replace("_", "-").split("-")
    return " ".join(w[:1].upper() + w[1:] for w in words if w)[:60] or "Unknown"


def connection_health(connections: List[dict], now: float) -> str:
    """"ok" when any connection works, "error" when none does and one fails,
    else "unknown" (as OmniRoute's getProviderHealth)."""
    errored = False
    for c in connections:
        if c.get("isActive") is False:
            continue
        status = str(c.get("testStatus") or "unknown")
        if status == "unavailable":
            raw = c.get("rateLimitedUntil")
            until = _when(raw) if isinstance(raw, str) else (_num(raw) or 0) / 1000   # a number is in ms
            if not until or until <= now:
                status = "active"        # the cooldown is over
        if status in CONNECTED:
            return "ok"
        if status in ERRORED:
            errored = True
    return "error" if errored else "unknown"


def parse_request(row: dict) -> Optional[dict]:
    if row.get("model") in TEST_MARKS or row.get("sourceFormat") == "test" or row.get("targetFormat") == "test" \
            or row.get("path") == "/api/providers/test":
        return None
    tokens = row.get("tokens") if isinstance(row.get("tokens"), dict) else {}
    tin, tout = _num(tokens.get("in")) or 0, _num(tokens.get("out")) or 0
    cache = _num(tokens.get("cacheRead"))
    reasoning = _num(tokens.get("reasoning")) or 0
    status = as_int(row.get("status"))
    active = bool(row.get("active")) or status == 0
    error = str(row.get("error") or "")[:200]
    failed = not active and (bool(error) or (status is not None and status >= 400))
    gen = _num(row.get("generationMs"))
    # Output tokens per second over the generation time, as OmniRoute's computeLogTps.
    out_tokens = max(tout, reasoning) - 1
    tps = round(out_tokens / (gen / 1000), 1) if gen and gen > 0 and out_tokens > 0 else None
    provider = _pid(row.get("provider"))
    return {
        "at": _when(row.get("timestamp")), "model": str(row.get("model") or "")[:120],
        "provider": provider, "provider_label": label(provider, str(row.get("providerDisplay") or "")),
        "state": "active" if active else "error" if failed else "ok", "status": status,
        "in": int(tin), "out": int(tout), "cache": int(cache) if cache is not None else None,
        "cache_pct": round(min(1.0, cache / tin) * 100) if cache is not None and tin > 0 else None,
        "tps": tps, "error": error if failed else "",
    }


def fetch(url: str, token: str) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    conns = call("OmniRoute", url, "/api/providers", headers)
    if not isinstance(conns, dict) or not isinstance(conns.get("connections"), list):
        raise ApiError("OmniRoute's answer was not its provider list: is this the right URL?", refused=True)
    metrics = call("OmniRoute", url, "/api/provider-metrics", headers)
    metrics = metrics.get("metrics") if isinstance(metrics, dict) and isinstance(metrics.get("metrics"), dict) else {}
    logs = call("OmniRoute", url, "/api/usage/call-logs?limit=60&excludeTests=1", headers)
    logs = logs if isinstance(logs, list) else []

    connections: Dict[str, List[dict]] = {}
    for c in conns["connections"]:
        if isinstance(c, dict) and _pid(c.get("provider")):
            connections.setdefault(_pid(c.get("provider")), []).append(
                {k: c.get(k) for k in ("isActive", "testStatus", "rateLimitedUntil")})
    requests = [r for r in (parse_request(x) for x in logs if isinstance(x, dict)) if r][:REQUESTS_SHOWN]
    stats = {}
    for name, m in metrics.items():
        if isinstance(m, dict) and _pid(name):
            stats[_pid(name)] = {
                "total": as_int(m.get("totalRequests")) or 0, "success_rate": _num(m.get("successRate")),
                "latency_ms": _num(m.get("avgLatencyMs")), "last_at": _when(m.get("lastRequestAt")),
                "last_error_at": _when(m.get("lastErrorAt")), "last_status": as_int(m.get("lastStatus")),
                "last_error_status": as_int(m.get("lastErrorStatus")),
            }
    return {"connections": connections, "stats": stats, "requests": requests,
            "in_flight": sorted({r["provider"] for r in requests if r["state"] == "active"}),
            "labels": {r["provider"]: r["provider_label"] for r in requests}}


def providers(data: dict, now: float) -> List[dict]:
    """Each provider to draw: those with a connection switched on, and those
    seen in traffic this week (keyless ones have no connection)."""
    out = {}
    conns, stats = data["connections"], data["stats"]
    ids = [p for p, cs in conns.items() if any(c.get("isActive") is not False for c in cs)]
    ids += [p for p, s in stats.items() if s["last_at"] and now - s["last_at"] <= SEEN_WITHIN]
    ids += data["in_flight"]
    for p in ids:
        if p in out or p == "unknown":
            continue
        s = stats.get(p) or {}
        health = connection_health(conns.get(p, []), now)
        last, status = s.get("last_at"), s.get("last_status")
        last_failed = status is not None and (status < 200 or status >= 400)
        if health == "error" or last_failed:
            state = "error"
        elif p in data["in_flight"] or (last and now - last <= ACTIVE_FOR):
            state = "active"
        elif last and now - last <= RECENT_FOR:
            state = "recent"
        else:
            state = "idle"
        out[p] = {"id": p, "label": label(p, data["labels"].get(p, "")), "state": state,
                  "connections": len(conns.get(p, [])), "keyless": p not in conns,
                  "last_at": last, "total": s.get("total", 0), "success_rate": s.get("success_rate"),
                  "latency_ms": s.get("latency_ms"),
                  "last_error_status": s.get("last_error_status") if state == "error" else None,
                  "last_error_at": s.get("last_error_at") if state == "error" else None}
    order = {"error": 0, "active": 1, "recent": 2, "idle": 3}
    return sorted(out.values(), key=lambda v: (order[v["state"]], -(v["last_at"] or 0), v["label"]))[:PROVIDERS_SHOWN]


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.failing_since: Dict[str, float] = {}     # provider -> since when it is in error

    def read(self, data: dict, now: float):
        self.reading.succeeded(data, now)
        failing = {p["id"] for p in providers(data, now) if p["state"] == "error"}
        self.failing_since = {p: self.failing_since.get(p, now) for p in failing}

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
