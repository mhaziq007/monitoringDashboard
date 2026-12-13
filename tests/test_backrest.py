"""Backrest: each plan's runs read from a stand-in's summary dashboard, the
login, and the failed, stale and refused alerts."""

import asyncio
import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import backrest
import main

PASSWORD = "first-password"
HOUR = 3600 * 1000


def chart(*runs):
    """Backrest's BackupChart: parallel arrays, 64-bit numbers quoted."""
    return {"flowId": [str(i) for i, _ in enumerate(runs)], "timestampMs": [str(t) for t, s in runs],
            "durationMs": ["90000"] * len(runs), "status": [s for t, s in runs], "bytesAdded": ["1048576"] * len(runs)}


class FakeBackrest:
    def __init__(self):
        now = int(time.time() * 1000)
        self.login = ("admin", "backrest-pass")
        self.plans = [
            {"id": "photos", "backupsSuccessLast30days": "29", "backupsFailed30days": "1", "totalSnapshots": "180",
             "bytesAddedAvg": "52428800", "nextBackupTimeMs": str(now + 20 * HOUR), "protectedBytes": "900000000000",
             "recentBackups": chart((now - 52 * HOUR, "STATUS_SUCCESS"), (now - 4 * HOUR, "STATUS_ERROR")),
             "historyLast30days": [{"timestampMs": str(now - 24 * HOUR), "statusCounts": [
                 {"count": "1", "status": "STATUS_ERROR"}], "overdue": True},
                 {"timestampMs": str(now - 48 * HOUR), "statusCounts": [{"count": "1", "status": "STATUS_SUCCESS"}]}]},
            {"id": "docker-volumes", "backupsSuccessLast30days": "30", "totalSnapshots": "30",
             "nextBackupTimeMs": str(now + 3 * HOUR),
             "recentBackups": chart((now - 21 * HOUR, "STATUS_SUCCESS"), (now - 60_000, "STATUS_INPROGRESS"))},
            {"id": "archive", "totalSnapshots": "4",   # unscheduled, last ran long ago
             "recentBackups": chart((now - 40 * 24 * HOUR, "STATUS_WARNING"))},
        ]
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body):
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                fake.requests.append(self.path)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                expected = "Basic " + base64.b64encode(":".join(fake.login).encode()).decode()
                if self.headers.get("Authorization") != expected:
                    return self.reply(401, {"code": "unauthenticated"})
                if self.path == "/v1.Backrest/GetSummaryDashboard" and json.loads(body) == {}:
                    return self.reply(200, {"planSummaries": fake.plans, "repoSummaries": [], "configPath": "/config"})
                self.reply(404, {"code": "not_found"})

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    server = FakeBackrest()
    yield server
    server.close()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.backrest_status.reset()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()

    async def no_delivery(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", no_delivery)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def configure(c, fake, **extra):
    r = c.put("/api/settings/backrest", json={"enabled": True, "url": fake.url, "username": "admin",
                                              "password": "backrest-pass", **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_password_never_comes_back(c, fake):
    saved = configure(c, fake)
    assert saved == {"enabled": True, "url": fake.url, "username": "admin", "has_password": True, "stale_hours": 36}
    assert "backrest-pass" not in json.dumps([c.get("/api/settings/backrest").json(), c.get("/api/backrest").json()])
    assert c.put("/api/settings/backrest", json={"stale_hours": 1}).status_code == 400
    assert c.put("/api/settings/backrest", json={"url": "backrest.lan"}).status_code == 400


def test_the_connection_test(c, fake):
    r = c.post("/api/backrest/test", json={"url": fake.url, "username": "admin", "password": "backrest-pass"})
    assert r.json() == {"ok": True, "plans": 3, "failing": 1}
    r = c.post("/api/backrest/test", json={"url": fake.url, "username": "admin", "password": "wrong"})
    assert r.status_code == 502 and "refused" in r.json()["detail"]


def test_each_plans_runs(c, fake):
    configure(c, fake)
    plans = {p["id"]: p for p in c.get("/api/backrest").json()["plans"]}
    assert list(plans) == ["archive", "docker-volumes", "photos"]
    photos = plans["photos"]
    assert photos["last"]["status"] == "failed" and photos["last_finished"]["status"] == "failed"
    assert time.time() - photos["last_good"] == pytest.approx(52 * 3600, abs=60)
    assert (photos["ok_30d"], photos["failed_30d"], photos["snapshots"]) == (29, 1, 180)
    assert photos["protected"] == 900000000000 and photos["bytes_added_avg"] == 52428800
    assert [(d["state"], d["overdue"]) for d in photos["history"]] == [("failed", True), ("ok", False)]
    volumes = plans["docker-volumes"]
    assert volumes["last"]["status"] == "running" and volumes["last_finished"]["status"] == "ok"
    assert plans["archive"]["next"] is None and plans["archive"]["last"]["status"] == "warning"


def test_failed_and_stale_alerts(c, fake):
    configure(c, fake)
    status = main.backrest_status
    engine = alerting.AlertEngine(started_at=0)
    now = time.time()
    events = engine.check_backrest(now, status, 36, backrest.REFUSED_AFTER)
    titles = sorted(a["title"] for k, a in events)
    # photos failed and its last good backup is 52 h old; archive is unscheduled, so never stale
    assert titles == ["Backrest: backup photos failed", "Backrest: no backup of photos for 2 d 4 h"]
    failed = next(a for k, a in events if "failed" in a["title"])
    assert failed["severity"] == "crit" and failed["kind"] == "backup"
    assert "the last good backup was 2 d 4 h ago" in failed["message"]

    fake.plans[0]["recentBackups"] = chart((int(now * 1000) - 60_000, "STATUS_SUCCESS"))
    asyncio.run(main.poll_backrest())
    events = engine.check_backrest(time.time(), status, 36, backrest.REFUSED_AFTER)
    assert sorted(a["resolved_title"] for k, a in events) == [
        "Backrest: backup photos succeeded again", "Backrest: photos is backed up again"]


def test_a_refused_login_alerts_and_a_removed_plan_drops(c, fake):
    configure(c, fake)
    status = main.backrest_status
    engine = alerting.AlertEngine(started_at=0)
    engine.check_backrest(time.time(), status, 36, backrest.REFUSED_AFTER)
    assert "backrest:failed:photos" in engine.active
    fake.plans = fake.plans[1:]
    asyncio.run(main.poll_backrest())
    events = engine.check_backrest(time.time(), status, 36, backrest.REFUSED_AFTER)
    assert {k for k, a in events} == {"dropped"} and not any(k.startswith("backrest:failed") for k in engine.active)

    fake.login = ("admin", "changed")
    asyncio.run(main.poll_backrest())
    assert status.reading.refused is True
    events = engine.check_backrest(status.reading.failing_since + backrest.REFUSED_AFTER, status, 36,
                                   backrest.REFUSED_AFTER)
    assert [a["title"] for k, a in events] == ["Backrest refuses the dashboard"]
