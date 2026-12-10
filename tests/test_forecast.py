"""Disk-full forecasts, drive health from Scrutiny, and their alerts."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import crowdsec
import forecast
import main
import scrutiny

GB = 1024 ** 3
DAY = 86400.0
NOW = 50_000_000.0


def hourly(days, start_used, per_day, total=100 * GB, end=NOW):
    """Hourly samples ending at `end`, growing `per_day` bytes a day."""
    n = int(days * 24)
    return [(end - (n - i) * 3600, start_used + per_day * (i / 24), total) for i in range(n + 1)]


# --- The forecast itself ---------------------------------------------------------

def test_a_steadily_filling_disk_gets_a_date():
    f = forecast.forecast_disk(hourly(5, 50 * GB, 2 * GB), NOW)
    assert f["status"] == "filling"
    assert f["rate_per_day"] == pytest.approx(2 * GB, rel=0.01)
    assert f["days_left"] == pytest.approx(20, abs=0.2)      # 60 GB used of 100, 2 GB a day
    assert f["full_at"] == pytest.approx(NOW + f["days_left"] * DAY, abs=60)


def test_flat_shrinking_and_very_slow_disks_are_stable():
    assert forecast.forecast_disk(hourly(3, 50 * GB, 0), NOW)["status"] == "stable"
    assert forecast.forecast_disk(hourly(3, 50 * GB, -1 * GB), NOW)["status"] == "stable"
    assert forecast.forecast_disk(hourly(3, 50 * GB, 0.05 * GB), NOW)["status"] == "stable"   # 1000 days out


def test_too_little_history_is_still_learning():
    f = forecast.forecast_disk(hourly(0.5, 50 * GB, 5 * GB), NOW)
    assert f["status"] == "learning" and f["days_left"] is None
    assert f["based_on_hours"] == pytest.approx(12)


def test_only_the_last_week_counts():
    old_burst = hourly(10, 10 * GB, 8 * GB, end=NOW - 7 * DAY)
    recent = hourly(7, 90 * GB, 0)
    assert forecast.forecast_disk(old_burst + recent, NOW)["status"] == "stable"


def test_a_resized_disk_starts_over():
    before = hourly(3, 90 * GB, 2 * GB, total=100 * GB, end=NOW - 2 * DAY)
    after = hourly(2, 96 * GB, 0, total=500 * GB)
    f = forecast.forecast_disk(before + after, NOW)
    assert f["status"] == "stable" and f["based_on_hours"] == pytest.approx(48)


def test_a_one_off_spike_does_not_swing_it():
    samples = hourly(5, 50 * GB, 1 * GB)
    t, used, total = samples[-1]
    samples[-1] = (t, used + 0.1 * GB, total)
    assert forecast.forecast_disk(samples, NOW)["days_left"] == pytest.approx(45, abs=1)


def test_samples_skip_stale_nodes_and_odd_disks():
    devices = {
        "apu2": {"last_seen": NOW - 5, "disks": [{"mount": "/", "used": 5, "total": 10},
                                                  {"mount": "/x", "used": 5, "total": 0},
                                                  {"mount": "", "used": 5, "total": 10}]},
        "gone": {"last_seen": NOW - 999, "disks": [{"mount": "/", "used": 5, "total": 10}]},
    }
    assert forecast.sample_rows(devices, NOW, 15) == [("apu2", "/", NOW, 5.0, 10.0)]


def test_samples_round_trip_through_the_database(tmp_path):
    import sqlite3
    path = str(tmp_path / "f.db")
    conn = sqlite3.connect(path)
    forecast.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    for t, used, total in hourly(3, 10 * GB, 3 * GB):
        forecast.record(path, [("apu2", "/data", t, used, total)], t)
    forecast.record(path, [("apu2", "/data", NOW - 40 * DAY, 1, 2)], NOW)   # past KEEP_DAYS: pruned
    result = forecast.forecasts(path, NOW)
    assert result["apu2"]["/data"]["status"] == "filling"
    assert result["apu2"]["/data"]["days_left"] == pytest.approx(27, abs=0.5)   # 81 GB free at 3 GB a day


# --- Forecast alerts -------------------------------------------------------------------

def filling(days):
    return {"status": "filling", "days_left": days, "rate_per_day": 3 * GB, "based_on_hours": 72,
            "full_at": NOW + days * DAY}


def test_forecast_alerts_fire_under_a_week_and_clear_with_a_margin():
    engine = alerting.AlertEngine(0)
    check = lambda days, settings=None: engine.check_forecasts(NOW, {"apu2": {"/data": filling(days)}},
                                                               settings or {}, 7, 10)
    assert check(8) == []
    fired = check(5)
    assert fired[0][0] == "fired" and fired[0][1]["title"] == "apu2 /data full in about 5 d"
    assert "3.0 GB a day" in fired[0][1]["message"]
    assert check(9) == []                                    # between 7 and 10: stays open
    assert [k for k, _ in check(12)] == ["resolved"]
    assert check(3, {"apu2": {"/data": "off"}}) == []        # switched off: never fires


def test_a_disk_that_stops_filling_resolves_and_one_that_vanishes_is_dropped():
    engine = alerting.AlertEngine(0)
    engine.check_forecasts(NOW, {"apu2": {"/data": filling(2)}}, {}, 7, 10)
    stable = {"status": "stable", "days_left": None, "rate_per_day": 0, "based_on_hours": 72}
    assert [k for k, _ in engine.check_forecasts(NOW, {"apu2": {"/data": stable}}, {}, 7, 10)] == ["resolved"]
    engine.check_forecasts(NOW, {"apu2": {"/data": filling(2)}}, {}, 7, 10)
    assert [k for k, _ in engine.check_forecasts(NOW, {}, {}, 7, 10)] == ["dropped"]


def test_node_checks_leave_other_kinds_of_alert_alone():
    """check_nodes used to close every alert whose key did not name a node, so
    CrowdSec's alerts were closed and re-sent every minute."""
    engine = alerting.AlertEngine(0)
    for key in ("crowdsec:lapi", "crowdsec:spike", "diskfill:apu2:/", "drive:scrutiny:abc", "scrutiny:api"):
        engine.active[key] = {"key": key, "title": key, "severity": "warn", "started": 0}
    events = engine.check_nodes(NOW, {}, {})
    assert [e for e in events if e[1]["key"] != "offline"] == []
    assert len(engine.active) == 5


# --- Scrutiny --------------------------------------------------------------------------

def entry(name, status=0, host="apu2", archived=False, **device):
    return {"device": {"device_name": name, "model_name": "WDC WD40EFRX", "serial_number": f"SN-{name}",
                       "wwn": f"0x5{name}", "host_id": host, "device_status": status, "archived": archived,
                       "capacity": 4 * 1000 ** 4, "device_protocol": "ATA", **device},
            "smart": {"collector_date": "2026-12-10T03:00:00Z", "temp": 34, "power_on_hours": 21000}}


def test_statuses_are_read_from_the_bit_field():
    drives = scrutiny.parse({"a": entry("sda", 0), "b": entry("sdb", 1), "c": entry("sdc", 2),
                             "d": entry("sdd", 3), "e": entry("sde", 2 | 8), "f": entry("sdf", archived=True)})
    by_name = {d["name"]: d for d in drives}
    assert set(by_name) == {"sda", "sdb", "sdc", "sdd", "sde"}
    assert [by_name[n]["status"] for n in ("sda", "sdb", "sdc", "sdd", "sde")] == \
        ["passed", "failed_smart", "failed_scrutiny", "failed", "passed"]
    assert drives[0]["failing"] and not drives[-1]["failing"]      # failing first
    assert by_name["sda"]["temp"] == 34 and by_name["sda"]["power_on_hours"] == 21000


def test_drives_match_nodes_by_host_id():
    nodes = ["haziq-apu2", "nas.lan", "phoenix"]
    assert scrutiny.match_host("HAZIQ-APU2", nodes) == "haziq-apu2"
    assert scrutiny.match_host("nas", nodes) == "nas.lan"
    assert scrutiny.match_host("other", nodes) is None
    assert scrutiny.match_host("", nodes) is None


class FakeScrutiny:
    def __init__(self):
        self.summary = {}
        self.status = 200
        self.body = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/api/summary":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(fake.status)
                self.end_headers()
                self.wfile.write(fake.body if fake.body is not None
                                 else json.dumps({"success": True, "data": {"summary": fake.summary}}).encode())

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake():
    f = FakeScrutiny()
    yield f
    f.server.shutdown()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.scrutiny_status.reset()
    main.alert_engine.active.clear()
    main.devices.clear()
    main.devices["apu2"] = {"hostname": "apu2", "last_seen": 0}
    sent = []

    async def capture(title, message, tone):
        sent.append(title)
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": "first-password"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.sent = sent
    yield client
    main.devices.clear()


def test_scrutiny_drives_show_with_their_node(c, fake):
    fake.summary = {"u1": entry("sda"), "u2": entry("sdb", host="unknown-box")}
    assert c.post("/api/scrutiny/test", json={"url": fake.url}).json() == {"ok": True, "drives": 2, "failing": 0}
    assert c.put("/api/settings/scrutiny", json={"enabled": True, "url": fake.url + "/"}).status_code == 200
    data = c.get("/api/drives").json()
    assert data["status"]["ok"] is True and data["url"] == fake.url
    assert {d["name"]: d["node"] for d in data["drives"]} == {"sda": "apu2", "sdb": None}
    assert c.get("/api/audit").json()[0]["event"] == "scrutiny_changed"


def test_a_failing_drive_alerts_once_and_resolves(c, fake):
    fake.summary = {"u1": entry("sda", status=2)}
    c.put("/api/settings/scrutiny", json={"enabled": True, "url": fake.url})
    asyncio.run(main.poll_scrutiny())                         # again: no second alert
    assert c.sent == ["apu2 /dev/sda is failing"]
    alert = main.alert_engine.active["drive:apu2:u1"]
    assert alert["host"] == "apu2" and "Backblaze" not in alert["message"] and "WDC" in alert["message"]
    fake.summary = {"u1": entry("sda", status=0)}
    asyncio.run(main.poll_scrutiny())
    assert c.sent[-1] == "apu2 /dev/sda passes again"


def test_while_scrutiny_is_unreachable_drive_alerts_hold(c, fake, monkeypatch):
    fake.summary = {"u1": entry("sda", status=1)}
    c.put("/api/settings/scrutiny", json={"enabled": True, "url": fake.url})
    fake.status, fake.body = 500, b""
    clock = {"now": main.time.time()}
    monkeypatch.setattr(main.time, "time", lambda: clock["now"])
    asyncio.run(main.poll_scrutiny())
    assert "drive:apu2:u1" in main.alert_engine.active          # not dropped for want of news
    clock["now"] += scrutiny.DOWN_AFTER + 1
    asyncio.run(main.poll_scrutiny())
    assert main.alert_engine.active["scrutiny:api"]["title"] == "Scrutiny is not answering"


@pytest.mark.parametrize("status, body, reason", [
    (200, b"<html>login</html>", "not JSON"),
    (200, b'{"hello": 1}', "does not look like Scrutiny"),
    (302, b"", "redirect"),
    (401, b"", "behind a login"),
])
def test_wrong_answers_explain_themselves(c, fake, status, body, reason):
    fake.status, fake.body = status, body
    response = c.post("/api/scrutiny/test", json={"url": fake.url})
    assert response.status_code == 502 and reason in response.json()["detail"]


def test_settings_validate_and_are_for_admins(c):
    assert c.put("/api/settings/scrutiny", json={"url": "ftp://x"}).status_code == 400
    assert c.put("/api/settings/scrutiny", json={"enabled": "yes"}).status_code == 400
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": "first-password"})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    viewer = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/drives", headers=viewer).status_code == 200            # health is for everyone
    assert c.get("/api/disks/forecast", headers=viewer).status_code == 200
    assert c.put("/api/settings/scrutiny", json={"enabled": True}, headers=viewer).status_code == 403
    assert c.post("/api/scrutiny/test", json={}, headers=viewer).status_code == 403


def test_forecasts_are_served_for_known_nodes(c):
    for t, used, total in hourly(3, 10 * GB, 3 * GB, end=main.time.time()):
        forecast.record(main.DB_PATH, [("apu2", "/data", t, used, total), ("gone", "/", t, used, total)], t)
    asyncio.run(main.refresh_disk_forecasts(sample=False))
    data = c.get("/api/disks/forecast").json()
    assert list(data) == ["apu2"] and data["apu2"]["/data"]["status"] == "filling"


def test_forecasts_made_before_a_node_reports_are_kept(c):
    # Just after a restart the forecasts come from stored samples, before any node reports.
    main.devices.pop("apu2", None)
    for t, used, total in hourly(3, 10 * GB, 3 * GB, end=main.time.time()):
        forecast.record(main.DB_PATH, [("apu2", "/data", t, used, total)], t)
    asyncio.run(main.refresh_disk_forecasts(sample=False))
    assert c.get("/api/disks/forecast").json() == {}
    main.devices["apu2"] = {"hostname": "apu2", "last_seen": main.time.time()}
    assert c.get("/api/disks/forecast").json()["apu2"]["/data"]["status"] == "filling"


def test_a_failing_drive_is_not_announced_twice_when_its_node_reports_late(c, fake):
    # After a restart Scrutiny can be read before the node's first report.
    main.devices.clear()
    fake.summary = {"u1": entry("sda", status=2)}
    c.put("/api/settings/scrutiny", json={"enabled": True, "url": fake.url})
    main.devices["apu2"] = {"hostname": "apu2", "last_seen": main.time.time()}
    asyncio.run(main.poll_scrutiny())
    assert c.sent == ["apu2 /dev/sda is failing"]
