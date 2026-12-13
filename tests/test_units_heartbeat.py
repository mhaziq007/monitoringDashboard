"""Failed systemd units (agent, alert rules, ignore list) and the heartbeat
to an outside check (heartbeat.py)."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import agent
import alerting
import heartbeat
import main
from alerting import AlertEngine, UNIT_HELD

T0 = 1_000_000.0
PASSWORD = "first-password"


# --- The agent -----------------------------------------------------------------------

SYSTEMCTL = """restic-backup.service loaded failed failed Restic backup to the NAS
mnt-media.mount       loaded failed failed /mnt/media
"""


def test_failed_units_are_read_from_systemctl():
    assert agent.parse_failed_units(SYSTEMCTL) == [
        {"unit": "restic-backup.service", "description": "Restic backup to the NAS"},
        {"unit": "mnt-media.mount", "description": "/mnt/media"},
    ]
    assert agent.parse_failed_units("") == []
    assert agent.parse_failed_units("0 loaded units listed.\n") == []


def test_failed_units_are_asked_for_at_most_once_a_minute(monkeypatch):
    calls = []

    class Done:
        returncode, stdout = 0, SYSTEMCTL

    def run(cmd, **kw):
        calls.append(cmd)
        return Done()
    monkeypatch.setattr(agent.platform, "system", lambda: "Linux")
    monkeypatch.setattr(agent.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(agent.subprocess, "run", run)
    monkeypatch.setattr(agent, "_units_cache", {"at": 0.0, "units": None})
    assert len(agent.get_failed_units(T0)) == 2
    agent.get_failed_units(T0 + 30)
    assert len(calls) == 1
    agent.get_failed_units(T0 + agent.UNITS_CHECK_INTERVAL)
    assert len(calls) == 2


def test_without_systemd_the_agent_sends_null(monkeypatch):
    monkeypatch.setattr(agent.platform, "system", lambda: "Windows")
    monkeypatch.setattr(agent, "_units_cache", {"at": 0.0, "units": None})
    assert agent.get_failed_units(T0) is None


# --- Alert rules ---------------------------------------------------------------------

def node(units, last_seen=T0):
    return {"cpu_usage": 1, "temp": 40, "last_seen": last_seen, "disks": [], "failed_units": units}


def unit(name="restic-backup.service", description="Restic backup"):
    return {"unit": name, "description": description}


def titles(events, kind="fired"):
    return [a["title"] if k == "fired" else a["resolved_title"] for k, a in events if k == kind]


def check(engine, now, devices, ignored=None):
    """One round, with every node having just reported."""
    for device in devices.values():
        device["last_seen"] = now
    return engine.check_nodes(now, devices, {}, ignored)


def test_a_failed_unit_alerts_after_a_minute_and_resolves():
    engine = AlertEngine(started_at=T0 - 3600)
    devices = {"griffin": node([unit()])}
    assert check(engine, T0, devices) == []
    events = check(engine, T0 + UNIT_HELD, devices)
    assert titles(events) == ["griffin: restic-backup.service failed"]
    alert = events[0][1]
    assert alert["kind"] == "unit" and alert["severity"] == "warn"
    assert "journalctl -u restic-backup.service" in alert["message"]
    assert check(engine, T0 + 600, devices) == []       # no repeat
    devices["griffin"]["failed_units"] = []
    assert titles(check(engine, T0 + 700, devices), "resolved") \
        == ["griffin: restic-backup.service is no longer failed"]


def test_a_unit_that_recovers_within_the_minute_never_alerts():
    engine = AlertEngine(started_at=T0 - 3600)
    devices = {"griffin": node([unit()])}
    check(engine, T0, devices)
    devices["griffin"]["failed_units"] = []
    check(engine, T0 + 30, devices)
    devices["griffin"]["failed_units"] = [unit()]
    assert check(engine, T0 + UNIT_HELD + 10, devices) == []


def test_ignored_units_do_not_alert():
    engine = AlertEngine(started_at=T0 - 3600)
    devices = {"griffin": node([unit(), unit("other.service")])}
    ignored = {"griffin": ["restic-backup.service"]}
    check(engine, T0, devices, ignored)
    assert titles(check(engine, T0 + UNIT_HELD, devices, ignored)) == ["griffin: other.service failed"]


def test_an_agent_that_cannot_tell_changes_nothing():
    engine = AlertEngine(started_at=T0 - 3600)
    devices = {"griffin": node([unit()])}
    check(engine, T0, devices)
    check(engine, T0 + UNIT_HELD, devices)
    devices["griffin"]["failed_units"] = None    # e.g. an older agent after a rollback
    assert check(engine, T0 + 3600, devices) == []
    assert "unit:griffin:restic-backup.service" in engine.active


def test_dismiss_closes_quietly_with_the_reason():
    engine = AlertEngine(started_at=T0 - 3600)
    devices = {"griffin": node([unit()])}
    check(engine, T0, devices)
    check(engine, T0 + UNIT_HELD, devices)
    events = engine.dismiss(T0 + 100, "unit:griffin:restic-backup.service", "ignored")
    assert events[0][1]["resolved_title"] == "griffin: restic-backup.service failed: ignored"
    assert check(engine, T0 + 200, devices, {"griffin": ["restic-backup.service"]}) == []


# --- Through the server --------------------------------------------------------------

@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    main.heartbeat_status.__init__()
    monkeypatch.setattr(main.alert_engine, "muted_hosts", set())
    sent = []

    async def nothing():
        pass

    def capture(title, message, tone):
        sent.append((title, tone))
        return nothing()
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.sent = sent
    yield client
    main.devices.clear()
    main.alert_engine.active.clear()
    main.heartbeat_status.__init__()


def viewer(c):
    assert c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                                     "current_password": PASSWORD}).status_code in (200, 201)
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_ignoring_a_unit_saves_it_and_closes_its_alert(c):
    devices = {"griffin": node([unit()])}
    check(main.alert_engine, T0, devices)
    check(main.alert_engine, T0 + UNIT_HELD, devices)
    assert "unit:griffin:restic-backup.service" in main.alert_engine.active

    r = c.put("/api/settings/ignored-units",
              json={"hostname": "griffin", "unit": "restic-backup.service", "ignored": True})
    assert r.status_code == 200 and r.json() == {"griffin": ["restic-backup.service"]}
    assert "unit:griffin:restic-backup.service" not in main.alert_engine.active
    assert c.sent == []                                           # closed quietly
    assert main.read_ignored_units() == {"griffin": ["restic-backup.service"]}
    assert c.get("/api/settings/ignored-units").json() == {"griffin": ["restic-backup.service"]}

    r = c.put("/api/settings/ignored-units",
              json={"hostname": "griffin", "unit": "restic-backup.service", "ignored": False})
    assert r.json() == {}
    events = [e for e in c.get("/api/audit").json() if e["event"] == "units_changed"]
    assert [e["detail"] for e in events] == ["griffin: watching restic-backup.service",
                                             "griffin: ignored restic-backup.service"]


@pytest.mark.parametrize("body", [
    {"hostname": "griffin", "unit": "a b.service", "ignored": True},
    {"hostname": "griffin", "unit": "x" * 201, "ignored": True},
    {"hostname": "griffin", "unit": "foo.service", "ignored": "yes"},
    {"hostname": "", "unit": "foo.service", "ignored": True},
    {"unit": "foo.service", "ignored": True},
])
def test_ignored_units_are_checked(c, body):
    assert c.put("/api/settings/ignored-units", json=body).status_code == 400


def test_unit_names_with_templates_and_escapes_are_accepted(c):
    for name in ("getty@tty1.service", r"mnt-my\x2ddisk.mount", "systemd-fsck@dev-disk-by\\x2duuid-1.service"):
        assert c.put("/api/settings/ignored-units",
                     json={"hostname": "griffin", "unit": name, "ignored": True}).status_code == 200


def test_viewers_see_ignored_units_but_cannot_change_them(c):
    headers = viewer(c)
    assert c.get("/api/settings/ignored-units", headers=headers).status_code == 200
    assert c.put("/api/settings/ignored-units", headers=headers,
                 json={"hostname": "griffin", "unit": "foo.service", "ignored": True}).status_code == 403


def test_failed_units_reach_the_node_details(c):
    payload = {"hostname": "griffin", "cpu_usage": 1, "memory": {"total": 1, "used": 1}, "disks": [],
               "failed_units": [unit()]}
    r = c.post("/api/report", json=payload, headers={"X-Agent-Key": main.get_agent_auth_key()})
    assert r.status_code == 200
    assert main.devices["griffin"]["failed_units"] == [unit()]


# --- Heartbeat -----------------------------------------------------------------------

class Pings(BaseHTTPRequestHandler):
    status = 200
    seen = []

    def do_GET(self):
        Pings.seen.append(self.path)
        self.send_response(Pings.status)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args):
        pass


@pytest.fixture
def pinged():
    server = HTTPServer(("127.0.0.1", 0), Pings)
    Pings.status, Pings.seen = 200, []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.url = f"http://127.0.0.1:{server.server_port}/ping/secret-uuid"
    yield server
    server.shutdown()


def test_a_ping_and_its_failures(pinged):
    heartbeat.ping(pinged.url)
    assert Pings.seen == ["/ping/secret-uuid"]
    Pings.status = 404
    with pytest.raises(heartbeat.HeartbeatError, match="404: the check does not exist"):
        heartbeat.ping(pinged.url)
    with pytest.raises(heartbeat.HeartbeatError, match="could not reach it"):
        heartbeat.ping("http://127.0.0.1:1/ping")


def test_only_web_urls_are_accepted():
    assert heartbeat.valid_url("https://hc-ping.com/abc")
    assert heartbeat.valid_url("http://kuma.lan:3001/api/push/x")
    for url in ("file:///etc/passwd", "ftp://x", "hc-ping.com/abc", "https://", 5, "https://x/" + "a" * 500):
        assert not heartbeat.valid_url(url)


def test_the_url_is_saved_but_never_shown(c, pinged):
    assert c.get("/api/settings/heartbeat").json()["has_url"] is False
    r = c.put("/api/settings/heartbeat", json={"enabled": True, "url": pinged.url})
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] and body["has_url"] and body["host"] == "127.0.0.1"
    assert "secret-uuid" not in r.text
    assert "secret-uuid" not in c.get("/api/settings/heartbeat").text
    assert heartbeat.read_settings(main.DB_PATH)["url"] == pinged.url

    # null keeps the saved URL; "" removes it, and then it cannot stay on
    assert c.put("/api/settings/heartbeat", json={"enabled": False, "url": None}).json()["has_url"]
    assert c.put("/api/settings/heartbeat", json={"enabled": True, "url": ""}).status_code == 400
    assert c.put("/api/settings/heartbeat", json={"enabled": False, "url": ""}).json()["has_url"] is False

    events = [e for e in c.get("/api/audit").json() if e["event"] == "heartbeat_changed"]
    assert events and all("secret-uuid" not in json.dumps(e) for e in events)


def test_bad_heartbeat_settings_are_refused(c):
    assert c.put("/api/settings/heartbeat", json={"url": "ftp://x"}).status_code == 400
    assert c.put("/api/settings/heartbeat", json={"enabled": "yes"}).status_code == 400
    assert c.put("/api/settings/heartbeat", json={"enabled": True}).status_code == 400   # no URL yet


def test_only_admins_reach_the_heartbeat(c):
    headers = viewer(c)
    assert c.get("/api/settings/heartbeat", headers=headers).status_code == 403
    assert c.put("/api/settings/heartbeat", headers=headers, json={"enabled": False}).status_code == 403
    assert c.post("/api/heartbeat/test", headers=headers, json={}).status_code == 403


def test_a_test_ping_uses_the_typed_url_or_the_saved_one(c, pinged):
    assert c.post("/api/heartbeat/test", json={}).status_code == 400
    r = c.post("/api/heartbeat/test", json={"url": pinged.url})
    assert r.status_code == 200 and r.json() == {"ok": True, "host": "127.0.0.1"}
    c.put("/api/settings/heartbeat", json={"enabled": False, "url": pinged.url})
    assert c.post("/api/heartbeat/test", json={}).status_code == 200
    assert len(Pings.seen) == 2
    Pings.status = 500
    r = c.post("/api/heartbeat/test", json={})
    assert r.status_code == 502 and "answered 500" in r.json()["detail"]


def test_the_loop_pings_at_most_once_a_minute_and_only_when_on(c, pinged):
    run = lambda now: asyncio.run(main.send_heartbeat(now))
    heartbeat.write_settings(main.DB_PATH, {"enabled": False, "url": pinged.url})
    run(T0)
    assert Pings.seen == []
    heartbeat.write_settings(main.DB_PATH, {"enabled": True, "url": pinged.url})
    run(T0)
    run(T0 + 30)
    assert len(Pings.seen) == 1
    run(T0 + heartbeat.EVERY)
    assert len(Pings.seen) == 2
    status = c.get("/api/settings/heartbeat").json()["status"]
    assert status["ok"] is True and status["at"] == T0 + heartbeat.EVERY

    Pings.status = 503
    run(T0 + 2 * heartbeat.EVERY)
    status = c.get("/api/settings/heartbeat").json()["status"]
    assert status["ok"] is False and "503" in status["error"] and status["last_ok"] == T0 + heartbeat.EVERY


def test_a_failing_alert_round_sends_no_heartbeat_but_runs_every_step(c, monkeypatch):
    """One broken step no longer stops the others (reminders, check-ins), but the
    heartbeat goes out only after a round in which every step ran."""
    ran = []

    def step(name, fail=False):
        async def fn(*args, **kwargs):
            ran.append(name)
            if fail:
                raise TypeError("a node sent rubbish")
        return fn

    for name in ("refresh_mutes", "maybe_send_digest", "maybe_send_weekly", "send_reminders",
                 "check_checkins_now", "send_heartbeat", "handle_alert_events"):
        monkeypatch.setattr(main, name, step(name))
    monkeypatch.setattr(main, "check_hardware_now", step("check_hardware_now", fail=True))
    state = {"audit_pruned": 0.0, "inventory_saved": 0.0}

    assert asyncio.run(main.alerts_round(state)) is False
    assert {"send_reminders", "check_checkins_now", "maybe_send_weekly"} <= set(ran)
    assert "send_heartbeat" not in ran

    ran.clear()
    monkeypatch.setattr(main, "check_hardware_now", step("check_hardware_now"))
    assert asyncio.run(main.alerts_round(state)) is True
    assert ran[-1] == "send_heartbeat"
