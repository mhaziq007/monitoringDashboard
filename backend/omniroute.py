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

Every 10 minutes also: GET /api/usage/analytics?range=30d (tokens per day,
and per model) and GET /api/usage/provider-limits (each connection's quota
windows: how much is left and when it resets).

Told: a provider in error for 15 minutes (one alert each, until it has worked
again for 10), a quota window under 10% left (until it is back over 20% or
resets; "quota_alerts", the Alerts page only by default), and OmniRoute
refusing the token. Down is its service probe's job.
"""

from datetime import datetime, timezone
from typing import Dict, List, Optional

from apiclient import ApiError, Reading, as_int, call, load_settings, save_settings  # noqa: F401

POLL_EVERY = 30
SLOW_EVERY = 600           # token usage and quotas: every 10 minutes
USAGE_DAYS = 14            # days of tokens per day kept
USAGE_MODELS = 5           # models named in the chart; the rest are "other"
QUOTA_LOW = 10             # % left of a quota window that counts as running out
QUOTA_CLEAR = 20           # % left at which that ends
REFUSED_AFTER = 600
FAILING_AFTER = 900
CLEAR_AFTER = 600
ACTIVE_FOR = 120           # a request this recent makes its provider "active"
RECENT_FOR = 3600
SEEN_WITHIN = 7 * 86400    # providers known only from traffic: drawn if used this week
REQUESTS_SHOWN = 20
PROVIDERS_SHOWN = 24

SETTINGS_KEY = "omniroute"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "token": "", "alerts": "notify", "names": "admins",
                    "quota_alerts": "quiet"}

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
            "alerts": settings["alerts"], "names": settings["names"], "quota_alerts": settings["quota_alerts"]}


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
    owners: Dict[str, str] = {}          # connection id -> provider, for the quotas
    for c in conns["connections"]:
        if isinstance(c, dict) and _pid(c.get("provider")):
            connections.setdefault(_pid(c.get("provider")), []).append(
                {k: c.get(k) for k in ("isActive", "testStatus", "rateLimitedUntil")})
            if c.get("id") is not None and c.get("isActive") is not False:
                owners[str(c["id"])[:80]] = _pid(c.get("provider"))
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
    return {"connections": connections, "stats": stats, "requests": requests, "owners": owners,
            "in_flight": sorted({r["provider"] for r in requests if r["state"] == "active"}),
            "labels": {r["provider"]: r["provider_label"] for r in requests}}


# --- Token usage and quotas, every 10 minutes ----------------------------------------

def parse_usage(data) -> dict:
    """GET /api/usage/analytics?range=30d: dailyTrend [{date, requests,
    promptTokens, completionTokens, totalTokens, cost}] and dailyByModel
    [{date, <model>: tokens, ...}]. The last USAGE_DAYS days, each with its
    tokens split over the busiest models and "other"."""
    if not isinstance(data, dict) or not isinstance(data.get("dailyTrend"), list):
        raise ApiError("OmniRoute's answer was not its usage analytics", refused=True)
    trend = [d for d in data["dailyTrend"] if isinstance(d, dict) and isinstance(d.get("date"), str)]
    trend = sorted(trend, key=lambda d: d["date"])[-USAGE_DAYS:]
    by_model = {d["date"]: d for d in data.get("dailyByModel") or [] if isinstance(d, dict) and "date" in d}
    totals: Dict[str, float] = {}
    for d in trend:
        for model, tokens in by_model.get(d["date"], {}).items():
            if model != "date" and _num(tokens):
                totals[model] = totals.get(model, 0) + tokens
    top = [m for m, _ in sorted(totals.items(), key=lambda kv: -kv[1])[:USAGE_MODELS]]
    days = []
    for d in trend:
        row = by_model.get(d["date"], {})
        split = {m: int(_num(row.get(m)) or 0) for m in top}
        total = int(_num(d.get("totalTokens")) or 0)
        days.append({"date": d["date"][:10], "requests": int(_num(d.get("requests")) or 0), "tokens": total,
                     "in": int(_num(d.get("promptTokens")) or 0), "out": int(_num(d.get("completionTokens")) or 0),
                     "cost": round(_num(d.get("cost")) or 0, 4),
                     "models": split, "other": max(0, total - sum(split.values()))})
    return {"days": days, "models": [m[:120] for m in top]}


def _pct_left(q: dict) -> Optional[float]:
    """As OmniRoute's getQuotaRemainingPercentage: unlimited is 100, else the
    reported share left, else worked out from used and total."""
    if q.get("unlimited") is True:
        return 100.0
    if _num(q.get("remainingPercentage")) is not None:
        return max(0.0, min(100.0, _num(q["remainingPercentage"])))
    used, total = _num(q.get("used")), _num(q.get("total"))
    if not total:
        return None
    return max(0.0, min(100.0, round((total - (used or 0)) / total * 100, 1)))


def parse_quotas(data, owners: Dict[str, str], now: float) -> List[dict]:
    """GET /api/usage/provider-limits: {"caches": {connection id: {quotas:
    {window: {used, total, remaining, remainingPercentage, resetAt,
    unlimited}}, plan, fetchedAt, message}}}. One entry per connection
    switched on, its provider named, its account not."""
    caches = data.get("caches") if isinstance(data, dict) and isinstance(data.get("caches"), dict) else {}
    out, seen = [], {}
    for cid, entry in caches.items():
        provider = owners.get(str(cid))
        if not provider or not isinstance(entry, dict) or not isinstance(entry.get("quotas"), dict):
            continue
        seen[provider] = seen.get(provider, 0) + 1
        windows = []
        for name, q in list(entry["quotas"].items())[:12]:
            if not isinstance(q, dict):
                continue
            reset = q.get("resetAt")
            reset = _when(reset) if isinstance(reset, str) else (_num(reset) or 0) / 1000 or None
            credits = q.get("isCredits") is True
            windows.append({
                "name": str(q.get("displayName") or name)[:60], "key": str(name)[:60],
                "left": None if credits else _pct_left(q), "unlimited": q.get("unlimited") is True,
                "used": _num(q.get("used")), "total": _num(q.get("total")),
                "remaining": _num(q.get("remaining")), "credits": credits,
                "reset_at": reset if reset and reset > now else None,
            })
        if windows:
            plan = entry.get("plan")
            plan = plan if isinstance(plan, str) else (plan.get("name") if isinstance(plan, dict) else "")
            out.append({"id": str(cid)[:80], "provider": provider, "label": label(provider),
                        "account": seen[provider], "plan": str(plan or "")[:40], "windows": windows,
                        "fetched_at": _when(entry.get("fetchedAt"))})
    multi = {p for p, n in seen.items() if n > 1}
    for q in out:                    # "OpenRouter 2" only when there is more than one account
        if q["provider"] not in multi:
            q["account"] = None
    return sorted(out, key=lambda q: (min((w["left"] for w in q["windows"] if w["left"] is not None),
                                          default=100), q["label"]))


def fetch_slow(url: str, token: str, owners: Dict[str, str], now: float) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    out = {"usage": None, "quotas": None, "errors": []}
    try:
        out["usage"] = parse_usage(call("OmniRoute", url, "/api/usage/analytics?range=30d", headers, timeout=30))
    except ApiError as e:
        out["errors"].append(f"usage: {e}")
    try:
        out["quotas"] = parse_quotas(call("OmniRoute", url, "/api/usage/provider-limits", headers), owners, now)
    except ApiError as e:
        out["errors"].append(f"quotas: {e}")
    return out


def low_quotas(quotas: Optional[List[dict]]) -> Dict[str, tuple]:
    """Quota windows nearly used up: key -> (quota, window)."""
    found = {}
    for q in quotas or []:
        for w in q["windows"]:
            if w["left"] is not None and not w["unlimited"]:
                found[f"{q['id']}:{w['key']}"] = (q, w)
    return found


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
        self.slow: Optional[dict] = None              # usage and quotas (fetch_slow)
        self.slow_at = 0.0

    def read(self, data: dict, now: float):
        self.reading.succeeded(data, now)
        failing = {p["id"] for p in providers(data, now) if p["state"] == "error"}
        self.failing_since = {p: self.failing_since.get(p, now) for p in failing}

    def slow_due(self, now: float) -> bool:
        return now - self.slow_at >= SLOW_EVERY

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
