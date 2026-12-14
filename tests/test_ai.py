"""OmniRoute, Open WebUI and Ollama, read from stand-ins: secrets kept, who
sees what, the provider states and their alerts, and the chat."""

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import main
import ollama
import omniroute

PASSWORD = "first-password"
OMNI_TOKEN = "oma_live_" + "r" * 32
OWUI_KEY = "sk-" + "w" * 32


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def call_log(model, provider, seconds_ago, status=200, tin=40000, tout=800, cache=38000, gen=1000, **extra):
    return {"id": f"{provider}-{seconds_ago}", "timestamp": iso(seconds_ago), "status": status, "model": model,
            "provider": provider, "providerDisplay": None, "path": "/v1/chat/completions",
            "tokens": {"in": tin, "out": tout, "cacheRead": cache, "reasoning": None}, "generationMs": gen,
            "error": None, **extra}


class Fake:
    """OmniRoute under /omni, Open WebUI under /owui and Ollama under /ollama."""

    def __init__(self):
        self.connections = [
            {"id": "c1", "provider": "openrouter", "name": "someone@example.com", "isActive": True,
             "testStatus": "active", "apiKey": "sk-or-****abcd"},
            {"id": "c2", "provider": "ollama", "isActive": True, "testStatus": "success"},
            {"id": "c3", "provider": "gemini", "isActive": True, "testStatus": "unknown"},
            {"id": "c4", "provider": "opencode", "isActive": True, "testStatus": "error"},
            {"id": "c5", "provider": "mistral", "isActive": False, "testStatus": "error"},
        ]
        self.metrics = {
            "openrouter": {"totalRequests": 120, "totalSuccesses": 119, "successRate": 99, "avgLatencyMs": 900,
                           "lastRequestAt": iso(30), "lastErrorAt": None, "lastStatus": 200},
            "ollama": {"totalRequests": 40, "totalSuccesses": 40, "successRate": 100, "avgLatencyMs": 400,
                       "lastRequestAt": iso(1800), "lastStatus": 200},
            "duckduckgo": {"totalRequests": 3, "totalSuccesses": 3, "successRate": 100,
                           "lastRequestAt": iso(86400), "lastStatus": 200},
            "gone": {"totalRequests": 3, "lastRequestAt": iso(30 * 86400), "lastStatus": 200},
        }
        self.logs = [
            {**call_log("meta/muse-ember", "openrouter", 5, status=0, gen=None), "active": True},
            call_log("meta/muse-ember", "openrouter", 30, tin=42300, tout=1400, cache=41600, gen=1704),
            call_log("connection-test", "opencode", 60),
            call_log("llama3.2:3b", "ollama", 1800, cache=None),
            call_log("broken", "opencode", 3000, status=502, error="Upstream answered 502 from 10.0.0.5"),
        ]
        self.loaded = [{"name": "llama3.2:3b", "model": "llama3.2:3b", "size": 3_400_000_000,
                        "size_vram": 3_400_000_000, "expires_at": "2026-12-14T10:05:00.123456789+05:00",
                        "context_length": 8192, "details": {"family": "llama", "parameter_size": "3.2B",
                                                            "quantization_level": "Q4_K_M"}},
                       {"name": "qwen3:32b", "size": 22_000_000_000, "size_vram": 11_000_000_000,
                        "details": {"parameter_size": "32.8B"}}]
        self.analytics = {
            "dailyTrend": [{"date": f"2026-12-{d:02d}", "requests": d, "promptTokens": d * 900, "completionTokens": d * 100,
                            "totalTokens": d * 1000, "cost": d * 0.01} for d in range(1, 16)],
            "dailyByModel": [{"date": f"2026-12-{d:02d}", "meta/muse-ember": d * 600, "llama3.2:3b": d * 300,
                              "tiny": d * 100} for d in range(1, 16)],
            "modelNames": ["meta/muse-ember", "llama3.2:3b", "tiny"],
        }
        self.limits = {"caches": {
            "c1": {"quotas": {"daily": {"used": 46, "total": 50, "resetAt": iso(-3600)},
                              "credits": {"isCredits": True, "remaining": 4.2}}, "plan": "free",
                   "fetchedAt": iso(60)},
            "c3": {"quotas": {"rpd": {"remainingPercentage": 55, "resetAt": iso(-7200)}}, "plan": None,
                   "fetchedAt": iso(60)},
            "c5": {"quotas": {"daily": {"used": 0, "total": 10}}, "fetchedAt": iso(60)},   # switched off
            "gone": {"quotas": {"daily": {"used": 0, "total": 10}}, "fetchedAt": iso(60)},
        }}
        self.chats = []
        self.asked = []
        self.chat_reply = ["Hello", " there", "!"]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                path, _, query = self.path.partition("?")
                fake.asked.append(path)
                if path.startswith("/omni/"):
                    if self.headers.get("Authorization") != f"Bearer {OMNI_TOKEN}":
                        return self.reply(401, {"error": {"message": "Invalid or expired access token"}})
                    route = path[len("/omni"):]
                    if route == "/api/providers":
                        return self.reply(200, {"connections": fake.connections, "total": len(fake.connections)})
                    if route == "/api/provider-metrics":
                        return self.reply(200, {"metrics": fake.metrics, "topology": {}})
                    if route == "/api/usage/call-logs":
                        assert "excludeTests=1" in query
                        return self.reply(200, fake.logs)
                    if route == "/api/usage/analytics":
                        assert query == "range=30d"
                        return self.reply(200, fake.analytics)
                    if route == "/api/usage/provider-limits":
                        return self.reply(200, fake.limits)
                if path == "/owui/api/version":
                    return self.reply(200, {"version": "0.9.1", "deployment_id": ""})
                if path == "/owui/api/models":
                    if self.headers.get("Authorization") != f"Bearer {OWUI_KEY}":
                        return self.reply(401, {"detail": "Not authenticated"})
                    return self.reply(200, {"data": [{"id": "llama3.2:3b", "name": "Llama 3.2", "owned_by": "ollama"},
                                                     {"id": "auto", "name": "OmniRoute auto", "owned_by": "openai"}]})
                if path == "/ollama/api/version":
                    return self.reply(200, {"version": "0.13.0"})
                if path == "/ollama/api/ps":
                    return self.reply(200, {"models": fake.loaded})
                if path == "/ollama/api/tags":
                    return self.reply(200, {"models": [{"name": "a", "size": 1000}, {"name": "b", "size": 2000}]})
                self.reply(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")
                if self.path == "/owui/api/chat/completions":
                    if self.headers.get("Authorization") != f"Bearer {OWUI_KEY}":
                        return self.reply(401, {"detail": "Not authenticated"})
                    fake.chats.append(body)
                    if body["model"] == "missing":
                        return self.reply(400, {"detail": "Model not found"})
                    assert body["stream"] is True and "chat_id" not in body
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.end_headers()
                    for word in fake.chat_reply:
                        chunk = {"choices": [{"index": 0, "delta": {"content": word}}]}
                        self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                        self.wfile.flush()
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                self.reply(404, {})

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    server = Fake()
    yield server
    server.close()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))

    async def deliver(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", deliver)
    main.init_db()
    for status in (main.omniroute_status, main.openwebui_status, main.ollama_status):
        status.reset()
    engine = main.alert_engine
    for kept in (engine.active, engine.pending, engine.quiet_keys, engine.calm_since):
        kept.clear()
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def put(c, name, body):
    r = c.put(f"/api/settings/{name}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def fake_paths(fake):
    return [p.rsplit("/", 1)[-1] for p in fake.asked]


def setup_all(c, fake):
    put(c, "omniroute", {"enabled": True, "url": fake.url + "/omni", "token": OMNI_TOKEN})
    put(c, "openwebui", {"enabled": True, "url": fake.url + "/owui", "key": OWUI_KEY})
    put(c, "ollama", {"enabled": True, "url": fake.url + "/ollama"})


# --- Settings ------------------------------------------------------------------------

def test_secrets_never_come_back_and_are_kept(c, fake):
    setup_all(c, fake)
    everything = json.dumps([c.get(f"/api/settings/{n}").json() for n in ("omniroute", "openwebui", "ollama")])
    assert OMNI_TOKEN not in everything and OWUI_KEY not in everything
    assert c.get("/api/settings/omniroute").json()["has_token"] is True
    assert put(c, "openwebui", {"key": ""})["has_key"] is True        # blank keeps it
    for path in ("/api/omniroute", "/api/openwebui", "/api/ollama"):
        assert OMNI_TOKEN not in c.get(path).text and OWUI_KEY not in c.get(path).text


def test_settings_are_admin_only_and_checked(c, fake):
    h = viewer(c)
    for name in ("omniroute", "openwebui", "ollama"):
        assert c.get(f"/api/settings/{name}", headers=h).status_code == 403
        assert c.put(f"/api/settings/{name}", json={"enabled": True}, headers=h).status_code == 403
        assert c.put(f"/api/settings/{name}", json={"url": "ftp://x"}).status_code == 400
    assert c.put("/api/settings/omniroute", json={"names": "nobody"}).status_code == 400
    assert c.put("/api/settings/openwebui", json={"alerts": "loud"}).status_code == 400


def test_the_connection_tests(c, fake):
    r = c.post("/api/omniroute/test", json={"url": fake.url + "/omni", "token": OMNI_TOKEN})
    assert r.json() == {"ok": True, "providers": 5, "failing": 1}
    r = c.post("/api/omniroute/test", json={"url": fake.url + "/omni", "token": "oma_live_wrong"})
    assert r.status_code == 502 and "refused" in r.json()["detail"]
    r = c.post("/api/openwebui/test", json={"url": fake.url + "/owui", "key": OWUI_KEY})
    assert r.json() == {"ok": True, "version": "0.9.1", "models": 2}
    r = c.post("/api/ollama/test", json={"url": fake.url + "/ollama"})
    assert r.json() == {"ok": True, "version": "0.13.0", "loaded": 2, "installed": 2}
    assert c.post("/api/ollama/test", json={}).status_code == 400


# --- OmniRoute -------------------------------------------------------------------------

def test_providers_and_their_states(c, fake):
    setup_all(c, fake)
    data = c.get("/api/omniroute").json()
    states = {p["id"]: (p["label"], p["state"]) for p in data["providers"]}
    assert states == {
        "opencode": ("OpenCode", "error"),            # every connection failing
        "openrouter": ("OpenRouter", "active"),       # a request in flight
        "ollama": ("Ollama", "recent"),
        "gemini": ("Gemini", "idle"),                 # connected, unused
        "duckduckgo": ("DuckDuckGo AI Chat", "idle"), # keyless: known from its traffic this week
    }
    assert [p["id"] for p in data["providers"]][0] == "opencode"          # errors first
    assert "mistral" not in states and "gone" not in states               # switched off; not used for a month
    assert "someone@example.com" not in json.dumps(data) and "abcd" not in json.dumps(data)


def test_requests_their_rates_and_who_sees_them(c, fake):
    setup_all(c, fake)
    data = c.get("/api/omniroute").json()
    reqs = data["requests"]
    assert [r["model"] for r in reqs] == ["meta/muse-ember", "meta/muse-ember", "llama3.2:3b", "broken"]
    live, done = reqs[0], reqs[1]
    assert live["state"] == "active" and live["tps"] is None
    assert (done["in"], done["cache"], done["out"], done["cache_pct"]) == (42300, 41600, 1400, 98)
    assert done["tps"] == round(1399 / 1.704, 1)
    assert reqs[2]["cache"] is None and reqs[2]["cache_pct"] is None
    assert reqs[3]["state"] == "error" and "10.0.0.5" in reqs[3]["error"]
    seen = c.get("/api/omniroute", headers=viewer(c)).json()
    assert seen["providers"] and seen["requests"] is None and seen["url"] == ""
    put(c, "omniroute", {"names": "everyone"})
    seen = c.get("/api/omniroute", headers=viewer(c)).json()
    assert len(seen["requests"]) == 4 and "10.0.0.5" not in json.dumps(seen)   # errors stay with admins


def test_a_failing_provider_alerts_after_fifteen_minutes_and_resolves_calmly():
    status = omniroute.Status()
    status.configured = True
    t = time.time()
    data = {"connections": {"opencode": [{"isActive": True, "testStatus": "error"}]}, "stats": {},
            "requests": [], "in_flight": [], "labels": {}}
    engine = alerting.AlertEngine(started_at=0)
    status.read(data, t)
    assert engine.check_omniroute(t, status) == []
    status.read(data, t + omniroute.FAILING_AFTER)
    events = engine.check_omniroute(t + omniroute.FAILING_AFTER, status)
    assert [(k, a["title"]) for k, a in events] == [("fired", "OmniRoute: OpenCode is failing")]
    healthy = {**data, "connections": {"opencode": [{"isActive": True, "testStatus": "active"}]}}
    later = t + omniroute.FAILING_AFTER + 60
    status.read(healthy, later)
    assert engine.check_omniroute(later, status) == []                     # calm for 10 minutes first
    status.read(healthy, later + omniroute.CLEAR_AFTER)
    assert [k for k, _ in engine.check_omniroute(later + omniroute.CLEAR_AFTER, status)] == ["resolved"]


def test_a_short_failure_does_not_alert_later():
    status = omniroute.Status()
    status.configured = True
    t = time.time()
    failing = {"connections": {"x": [{"isActive": True, "testStatus": "error"}]}, "stats": {},
               "requests": [], "in_flight": [], "labels": {}}
    fine = {**failing, "connections": {"x": [{"isActive": True, "testStatus": "active"}]}}
    engine = alerting.AlertEngine(started_at=0)
    status.read(failing, t)
    engine.check_omniroute(t, status)
    status.read(fine, t + 60)
    engine.check_omniroute(t + 60, status)
    status.read(failing, t + 2000)                     # fails again much later: the 15 minutes start over
    assert engine.check_omniroute(t + 2000, status) == []


def test_provider_alerts_can_be_turned_off(c, fake):
    setup_all(c, fake)
    main.omniroute_status.failing_since = {"opencode": time.time() - 2 * omniroute.FAILING_AFTER}
    asyncio.run(main.handle_alert_events(main.alert_engine.check_omniroute(time.time(), main.omniroute_status)))
    assert "omniroute:failing:opencode" in main.alert_engine.active
    put(c, "omniroute", {"alerts": "off"})
    assert not [k for k in main.alert_engine.active if k.startswith("omniroute:failing:")]


def test_a_refused_token_alerts_after_ten_minutes(c, fake):
    put(c, "omniroute", {"enabled": True, "url": fake.url + "/omni", "token": "oma_live_wrong"})
    assert main.omniroute_status.reading.refused
    main.omniroute_status.reading.failing_since -= omniroute.REFUSED_AFTER
    asyncio.run(main.poll_omniroute())
    assert main.alert_engine.active["omniroute:refused"]["title"] == "OmniRoute refuses the dashboard"


# --- Open WebUI -------------------------------------------------------------------------

def test_open_webui_models_for_admins_and_chat_for_admins_only(c, fake):
    setup_all(c, fake)
    data = c.get("/api/openwebui").json()
    assert data["version"] == "0.9.1" and data["count"] == 2 and data["chat"] is True
    assert [m["id"] for m in data["models"]] == ["llama3.2:3b", "auto"]
    h = viewer(c)
    seen = c.get("/api/openwebui", headers=h).json()
    assert seen["count"] == 2 and seen["models"] is None and seen["chat"] is False and seen["url"] == ""
    r = c.post("/api/openwebui/chat", json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
               headers=h)
    assert r.status_code == 403 and not fake.chats


def test_the_chat_streams_and_stores_nothing(c, fake):
    setup_all(c, fake)
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello!"},
                {"role": "user", "content": "a secret question"}]
    with c.stream("POST", "/api/openwebui/chat", json={"model": "auto", "messages": messages}) as r:
        assert r.status_code == 200 and r.headers["x-accel-buffering"] == "no"
        lines = [json.loads(line) for line in r.iter_lines() if line]
    assert lines == [{"delta": "Hello"}, {"delta": " there"}, {"delta": "!"}, {"done": True}]
    assert fake.chats[-1]["messages"] == messages
    import sqlite3
    conn = sqlite3.connect(main.DB_PATH)
    dumped = "\n".join(conn.iterdump())
    conn.close()
    assert "a secret question" not in dumped


def test_chat_errors_come_back_as_lines_and_input_is_checked(c, fake):
    setup_all(c, fake)
    with c.stream("POST", "/api/openwebui/chat",
                  json={"model": "missing", "messages": [{"role": "user", "content": "hi"}]}) as r:
        lines = [json.loads(line) for line in r.iter_lines() if line]
    assert len(lines) == 1 and "Model not found" in lines[0]["error"]
    for bad in ({"model": "auto", "messages": []},
                {"model": "auto", "messages": [{"role": "tool", "content": "x"}]},
                {"model": "auto", "messages": [{"role": "assistant", "content": "x"}]},
                {"model": "", "messages": [{"role": "user", "content": "x"}]},
                {"model": "auto", "messages": [{"role": "user", "content": "x" * 20001}]}):
        assert c.post("/api/openwebui/chat", json=bad).status_code == 400
    put(c, "openwebui", {"enabled": False})
    assert c.post("/api/openwebui/chat", json={"model": "auto", "messages": [
        {"role": "user", "content": "x"}]}).status_code == 400


# --- Ollama -----------------------------------------------------------------------------

def test_ollama_loaded_models(c, fake):
    setup_all(c, fake)
    data = c.get("/api/ollama", headers=viewer(c)).json()["data"]
    assert data["version"] == "0.13.0" and data["installed"] == 2 and data["installed_bytes"] == 3000
    big, small = data["loaded"]
    assert (big["name"], big["gpu_pct"], big["params"]) == ("qwen3:32b", 50, "32.8B")
    assert (small["gpu_pct"], small["context"], small["quant"]) == (100, 8192, "Q4_K_M")
    assert small["until"] == ollama._when("2026-12-14T05:05:00.123456Z")


# --- The GPU, from nvidia-smi ------------------------------------------------------------

def test_the_agent_reads_more_from_nvidia_smi(monkeypatch):
    import agent
    full = agent.GPU_BASIC + agent.GPU_EXTRA
    line = ("NVIDIA GeForce RTX 3060, 34, 12, 12288, 6100, 61, 98.20, 170.00, [N/A], 1830, 2100, 7500, P2, "
            "18, 9, 560.35.03, 0x0000000000000044")
    gpu = agent.parse_gpu_line(line, full)
    assert (gpu["utilization"], gpu["mem_total"], gpu["power_limit"], gpu["fan"]) == (34, 12288 * 1024 ** 2, 170, None)
    assert (gpu["pstate"], gpu["enc"], gpu["dec"], gpu["driver"]) == ("P2", 18, 9, "560.35.03")
    assert gpu["slowdown"] == ["power cap", "thermal (hardware)"]

    calls = []

    def smi(*args, timeout=3):
        calls.append(args)
        out, code = "", 0
        if args and args[0].startswith("--query-gpu="):
            if "clocks_event_reasons.active" in args[0]:
                code = 9                                       # an older driver: an unknown field
            else:
                out = "Tesla T4, 5, 1, 15360, 300, 40, 27.5\nTesla T4, 0, 0, 15360, 0, 35, 9.0\n"
        elif args and args[0].startswith("--query-compute-apps"):
            out = "4242, /usr/bin/ollama, 5120\n"
        else:
            out = "| NVIDIA-SMI 535.1   Driver Version: 535.1   CUDA Version: 12.2 |"
        return type("R", (), {"returncode": code, "stdout": out})()
    monkeypatch.setattr(agent, "_smi", smi)
    monkeypatch.setattr(agent, "_gpu", {"fields": None, "cuda": None, "cuda_at": None, "procs": [], "procs_at": 0,
                                        "ids": {}, "ids_at": 0})
    monkeypatch.setattr(agent, "container_of", lambda pid: "a" * 64)
    monkeypatch.setattr(agent, "_docker", lambda *a, **k: type("R", (), {"stdout": "a" * 64 + "\tollama\n"})())
    gpu = agent.get_gpu_status(now=1000)
    assert gpu["name"] == "Tesla T4" and gpu["power"] == 27.5 and "power_limit" not in gpu   # the first GPU
    assert gpu["cuda"] == "12.2"
    assert gpu["processes"] == [{"pid": 4242, "name": "ollama", "mem": 5120 * 1024 ** 2, "container": "ollama"}]
    asked = len([a for a in calls if a and a[0].startswith("--query-gpu=")])
    agent.get_gpu_status(now=1005)                     # the basic fields from now on; processes are cached
    assert len([a for a in calls if a and a[0].startswith("--query-gpu=")]) == asked + 1
    assert len([a for a in calls if a and a[0].startswith("--query-compute-apps")]) == 1


def test_the_server_keeps_the_new_gpu_fields():
    import report_shape
    gpu = {"name": "RTX", "power_limit": 170.0, "pstate": "P2", "slowdown": ["power cap"], "cuda": "12.2",
           "processes": [{"pid": 1, "name": "ollama", "container": "ollama", "mem": 5.0}], "fan": "loud"}
    kept = report_shape.clean({"hostname": "drogon", "gpu": gpu})["gpu"]
    assert kept["pstate"] == "P2" and kept["slowdown"] == ["power cap"] and "fan" not in kept
    assert kept["processes"][0]["container"] == "ollama"


def test_a_gpu_slowing_from_heat_alerts_after_ten_minutes_but_a_power_cap_does_not():
    engine = alerting.AlertEngine(started_at=0)
    t = time.time()

    def node(slow, at):
        return {"drogon": {"last_seen": at, "gpu": {"temp": 87.0, "slowdown": slow}}}
    assert engine.check_gpu_slowdown(t, node(["power cap"], t)) == []
    assert engine.check_gpu_slowdown(t + 3600, node(["power cap"], t + 3600)) == []
    assert engine.check_gpu_slowdown(t + 3600, node(["thermal (hardware)"], t + 3600)) == []
    later = t + 3600 + alerting.GPU_SLOW_HELD
    events = engine.check_gpu_slowdown(later, node(["thermal (hardware)", "power cap"], later))
    assert [(k, a["title"]) for k, a in events] == [("fired", "drogon's GPU is slowing itself down")]
    assert "thermal (hardware), at 87°C" in events[0][1]["message"]
    assert [k for k, _ in engine.check_gpu_slowdown(later + 5, node(["power cap"], later + 5))] == ["resolved"]
    assert engine.check_gpu_slowdown(later, {"old": {"last_seen": later, "gpu": {"temp": 99.0}}}) == []



# --- OmniRoute's token usage and quotas ------------------------------------------------------

def test_tokens_per_day_split_over_the_busiest_models(c, fake, monkeypatch):
    monkeypatch.setattr(omniroute, "USAGE_MODELS", 2)
    setup_all(c, fake)
    usage = c.get("/api/omniroute").json()["usage"]
    assert usage["models"] == ["meta/muse-ember", "llama3.2:3b"]
    assert len(usage["days"]) == omniroute.USAGE_DAYS and usage["days"][-1]["date"] == "2026-12-15"
    last = usage["days"][-1]
    assert last["tokens"] == 15000 and last["models"] == {"meta/muse-ember": 9000, "llama3.2:3b": 4500}
    assert last["other"] == 1500 and last["cost"] == 0.15
    seen = c.get("/api/omniroute", headers=viewer(c)).json()["usage"]      # totals, no model names
    assert seen["models"] == [] and seen["days"][-1]["other"] == 15000 and "muse" not in json.dumps(seen)


def test_quotas_per_connection_without_the_account(c, fake):
    setup_all(c, fake)
    quotas = c.get("/api/omniroute").json()["quotas"]
    assert [(q["label"], q["plan"]) for q in quotas] == [("OpenRouter", "free"), ("Gemini", "")]   # lowest first
    daily, credits = quotas[0]["windows"]
    assert (daily["left"], daily["used"], daily["total"]) == (8.0, 46, 50) and daily["reset_at"] > time.time()
    assert credits["credits"] and credits["left"] is None and credits["remaining"] == 4.2
    assert quotas[1]["windows"][0]["left"] == 55
    assert "someone@example.com" not in json.dumps(quotas)


def test_a_quota_nearly_used_alerts_quietly_by_default_and_ends_when_it_resets(c, fake):
    setup_all(c, fake)
    key = "omniroute:quota:c1:daily"
    alert = main.alert_engine.active[key]
    assert alert["title"] == "OmniRoute: OpenRouter daily quota nearly used" and key in main.alert_engine.quiet_keys
    assert "8% left, resets in" in alert["message"]
    fake.limits["caches"]["c1"]["quotas"]["daily"]["used"] = 5
    main.omniroute_status.slow_at = 0
    asyncio.run(main.poll_omniroute())
    assert key not in main.alert_engine.active
    put(c, "omniroute", {"quota_alerts": "off"})
    fake.limits["caches"]["c1"]["quotas"]["daily"]["used"] = 50
    main.omniroute_status.slow_at = 0
    asyncio.run(main.poll_omniroute())
    assert key not in main.alert_engine.active


def test_usage_and_quotas_are_read_every_ten_minutes(c, fake):
    setup_all(c, fake)
    asked = len([p for p in fake_paths(fake) if p == "analytics"])
    asyncio.run(main.poll_omniroute())
    assert len([p for p in fake_paths(fake) if p == "analytics"]) == asked
