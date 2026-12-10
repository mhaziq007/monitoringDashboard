"""CrowdSec: reading bans from a (stand-in) LAPI, history, settings and alerts."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import audit
import crowdsec
import main

PASSWORD = "first-password"
KEY = "bouncer-key-123"


class FakeLapi:
    """A stand-in for CrowdSec's local API on a free local port."""

    def __init__(self):
        self.decisions = []
        self.status = 200
        self.body = None        # raw body to send instead of the decisions
        self.requests = []
        lapi = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                lapi.requests.append((self.path, self.headers.get("X-Api-Key")))
                if self.headers.get("X-Api-Key") != KEY:
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(lapi.status)
                if lapi.status in (301, 302):
                    self.send_header("Location", "http://example.com/")
                self.end_headers()
                body = lapi.body if lapi.body is not None else json.dumps(lapi.decisions or None).encode()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


def decision(i, ip, scenario="crowdsecurity/ssh-bf", duration="3h59m0.5s", **extra):
    return {"id": i, "origin": "crowdsec", "type": "ban", "scope": "Ip", "value": ip,
            "duration": duration, "scenario": scenario, **extra}


@pytest.fixture
def lapi():
    fake = FakeLapi()
    yield fake
    fake.close()


@pytest.fixture
def c(tmp_path, monkeypatch, lapi):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.crowdsec_status.reset()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()

    async def no_delivery(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", no_delivery)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def configure(c, lapi, **extra):
    response = c.put("/api/settings/crowdsec", json={"enabled": True, "url": lapi.url, "key": KEY, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def poll():
    asyncio.run(main.poll_crowdsec())


def test_go_durations():
    assert crowdsec.parse_duration("3h59m48.5s") == pytest.approx(3 * 3600 + 59 * 60 + 48.5)
    assert crowdsec.parse_duration("150ms") == pytest.approx(0.15)
    assert crowdsec.parse_duration("-2m") == -120
    assert crowdsec.parse_duration("") is None and crowdsec.parse_duration("soon") is None


def test_only_crowdsecs_own_bans_are_asked_for_with_the_key(c, lapi):
    configure(c, lapi)
    path, key = lapi.requests[-1]
    assert path == "/v1/decisions?origins=crowdsec%2Ccscli" and key == KEY


def test_bans_are_listed_and_counted_once(c, lapi):
    lapi.decisions = [decision(1, "81.2.69.160"), decision(2, "81.2.69.161", scenario="crowdsecurity/http-probing"),
                      decision(3, "81.2.69.162", simulated=True), decision(4, "81.2.69.163", duration="-5s")]
    configure(c, lapi)
    poll()   # the same bans again are not new
    data = c.get("/api/crowdsec").json()
    assert data["status"]["ok"] is True and data["active"] == 2
    assert {b["value"] for b in data["bans"]} == {"81.2.69.160", "81.2.69.161"}
    assert data["history"]["new_24h"] == 2 and sum(data["history"]["hours"]) == 2
    assert data["history"]["scenarios"][0]["count"] == 1
    assert "key" not in data["settings"] and data["settings"]["has_key"] is True


def test_no_decisions_is_null_from_the_lapi_and_fine(c, lapi):
    configure(c, lapi)
    data = c.get("/api/crowdsec").json()
    assert data["status"]["ok"] is True and data["active"] == 0 and data["bans"] == []


def test_banned_addresses_that_tried_the_dashboard_are_flagged(c, lapi):
    audit.record(main.DB_PATH, "login_failed", __import__("time").time(), ip="81.2.69.160", username="admin")
    lapi.decisions = [decision(1, "81.2.69.160"), decision(2, "81.2.69.161")]
    configure(c, lapi)
    data = c.get("/api/crowdsec").json()
    assert data["tried_dashboard"] == ["81.2.69.160"]
    assert [b["tried_dashboard"] for b in sorted(data["bans"], key=lambda b: b["value"])] == [True, False]


@pytest.mark.parametrize("status, body, reason", [
    (200, b"<html>not the lapi</html>", "not JSON"),
    (200, b'{"message": "hi"}', "not a list"),
    (302, b"", "redirect"),
    (500, b"", "answered 500"),
])
def test_wrong_answers_explain_themselves(c, lapi, status, body, reason):
    lapi.status, lapi.body = status, body
    response = c.post("/api/crowdsec/test", json={"url": lapi.url, "key": KEY})
    assert response.status_code == 502 and reason in response.json()["detail"]


def test_a_refused_key_says_so(c, lapi):
    response = c.post("/api/crowdsec/test", json={"url": lapi.url, "key": "wrong"})
    assert response.status_code == 502 and "bouncer key was refused" in response.json()["detail"]
    assert c.post("/api/crowdsec/test", json={"url": lapi.url, "key": KEY}).json() == {"ok": True, "active": 0}


def test_settings_validate_keep_the_key_and_are_audited(c, lapi):
    assert c.put("/api/settings/crowdsec", json={"url": "ftp://x"}).status_code == 400
    assert c.put("/api/settings/crowdsec", json={"spike": 1}).status_code == 400
    assert c.put("/api/settings/crowdsec", json={"key": "has spaces in"}).status_code == 400
    configure(c, lapi)
    kept = c.put("/api/settings/crowdsec", json={"spike": 50, "key": None}).json()
    assert kept["has_key"] and kept["spike"] == 50
    assert crowdsec.read_settings(main.DB_PATH)["key"] == KEY
    log = c.get("/api/audit").json()
    assert log[0]["event"] == "crowdsec_changed" and log[0]["detail"] == "spike"
    assert KEY not in json.dumps(log)


def test_crowdsec_is_for_admins(c, lapi):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    viewer = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/crowdsec", headers=viewer).status_code == 403
    assert c.get("/api/settings/crowdsec", headers=viewer).status_code == 403
    assert c.put("/api/settings/crowdsec", json={"enabled": True}, headers=viewer).status_code == 403


def test_lapi_down_alerts_after_three_minutes_and_resolves(c, lapi, monkeypatch):
    configure(c, lapi)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(main.time, "time", lambda: clock["now"])
    lapi.status, lapi.body = 500, b""
    poll()
    assert "crowdsec:lapi" not in main.alert_engine.active
    clock["now"] += crowdsec.DOWN_AFTER + 1
    poll()
    alert = main.alert_engine.active["crowdsec:lapi"]
    assert alert["severity"] == "crit" and "not being blocked" in alert["message"]
    lapi.status, lapi.body = 200, None
    clock["now"] += 60
    poll()
    assert "crowdsec:lapi" not in main.alert_engine.active


def test_a_surge_of_bans_alerts_and_settles(c, lapi):
    configure(c, lapi, spike=5)
    lapi.decisions = [decision(i, f"81.2.69.{i}") for i in range(1, 7)]
    poll()
    assert "6 new bans" in main.alert_engine.active["crowdsec:spike"]["message"]

    engine = alerting.AlertEngine(0)
    status = crowdsec.Status()
    status.configured, status.ok, status.new_recent = True, True, 3
    engine.active["crowdsec:spike"] = {"title": "x", "severity": "warn"}
    assert engine.check_crowdsec(0, status, 5, 180, 600) == []          # still busy: no flapping
    status.new_recent = 1                                                # under half the threshold
    assert [kind for kind, _ in engine.check_crowdsec(0, status, 5, 180, 600)] == ["resolved"]


def test_switching_it_off_clears_its_alerts(c, lapi):
    configure(c, lapi, spike=5)
    lapi.decisions = [decision(i, f"81.2.69.{i}") for i in range(1, 7)]
    poll()
    assert "crowdsec:spike" in main.alert_engine.active
    c.put("/api/settings/crowdsec", json={"enabled": False})
    assert "crowdsec:spike" not in main.alert_engine.active
    assert c.get("/api/crowdsec").json()["status"]["configured"] is False


def test_history_is_pruned(tmp_path):
    import sqlite3
    path = str(tmp_path / "h.db")
    conn = sqlite3.connect(path)
    crowdsec.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    now = 50_000_000.0
    ban = {"id": 1, "value": "1.2.3.4", "scope": "Ip", "scenario": "s", "origin": "crowdsec"}
    assert crowdsec.record(path, [ban], now - 40 * 86400) == 1
    assert crowdsec.record(path, [{**ban, "id": 2}], now) == 1
    assert crowdsec.history(path, now)["new_7d"] == 1
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM crowdsec_bans").fetchone()[0] == 1
    conn.close()
