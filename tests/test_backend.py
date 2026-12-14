"""Backend API: reports, devices, history, disk alert settings, uptime."""

import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    main.power_history.clear()
    # Not used as a context manager, so the startup tasks (pings, service
    # probes) never start and nothing reaches the network.
    c = TestClient(main.app)
    token = c.post("/api/auth/register", json={"username": "tester", "password": "secret-1234"}).json()["token"]
    c.headers["Authorization"] = f"Bearer {token}"
    return c


def report(c, hostname, **fields):
    body = {"hostname": hostname, "ip": "192.168.0.10", "cpu_usage": 10,
            "memory": {"total": 1000, "used": 250, "free": 750}, **fields}
    return c.post("/api/report", json=body, headers={"X-Agent-Key": main.get_agent_auth_key()})


def db(sql, args=()):
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def test_endpoints_need_a_session(client):
    anonymous = TestClient(main.app)
    assert anonymous.get("/api/devices").status_code == 401
    assert anonymous.get("/api/lab-power").status_code == 401


def test_reports_need_the_agent_key(client):
    bad = client.post("/api/report", json={"hostname": "x"}, headers={"X-Agent-Key": "wrong"})
    assert bad.status_code == 401
    assert report(client, "nas").json() == {"status": "ok"}
    device = client.get("/api/devices").json()["nas"]
    assert device["online"] is True and device["cpu_usage"] == 10


def test_forgetting_a_node_drops_it_and_its_history(client):
    assert client.delete("/api/devices/nas").status_code == 404
    report(client, "nas")
    db("INSERT INTO node_log (hostname, timestamp, cpu, mem, net_down, net_up) VALUES ('nas', ?, 1, 2, 3, 4)", (time.time(),))
    assert client.delete("/api/devices/nas").status_code == 200
    assert "nas" not in client.get("/api/devices").json()
    assert db("SELECT COUNT(*) FROM node_log WHERE hostname = 'nas'") == [(0,)]


def test_disk_alert_settings_validate_and_persist(client):
    url = "/api/settings/disk-alerts"
    for bad in ({"hostname": "nas", "mount": "/m", "trip": 40}, {"hostname": "nas", "mount": "/m", "trip": "never"},
                {"mount": "/m", "trip": 95}, {"hostname": "nas", "mount": "/m", "trip": True}):
        assert client.put(url, json=bad).status_code == 400, bad
    client.put(url, json={"hostname": "nas", "mount": "/mnt/media", "trip": "off"})
    client.put(url, json={"hostname": "nas", "mount": "/mnt/backup", "trip": 95})
    assert client.get(url).json() == {"nas": {"/mnt/media": "off", "/mnt/backup": 95}}
    client.put(url, json={"hostname": "nas", "mount": "/mnt/media", "trip": None})
    client.put(url, json={"hostname": "nas", "mount": "/mnt/backup", "trip": None})
    assert client.get(url).json() == {}


def test_device_history_is_bucketed_by_range(client):
    now = time.time()
    start = (int(now) // 300) * 300 - 3000           # well inside the 24 h window
    db("INSERT INTO node_log (hostname, timestamp, cpu, mem, net_down, net_up) VALUES ('nas', ?, 10, 50, 100, 10)", (start + 10,))
    db("INSERT INTO node_log (hostname, timestamp, cpu, mem, net_down, net_up) VALUES ('nas', ?, 30, 50, 300, 30)", (start + 70,))
    db("INSERT INTO node_log (hostname, timestamp, cpu, mem, net_down, net_up) VALUES ('pc', ?, 99, 99, 9, 9)", (start + 10,))
    points = client.get("/api/devices/nas/history?range=24h").json()
    assert points == [{"time": start, "cpu": 20.0, "mem": 50.0, "net_down": 200.0, "net_up": 20.0}]


def test_device_history_carries_the_gpu_where_there_is_one(client):
    start = (int(time.time()) // 300) * 300 - 3000
    db("INSERT INTO node_log VALUES ('drogon', ?, 10, 50, 100, 10, 40, 70, 60)", (start + 10,))
    db("INSERT INTO node_log VALUES ('drogon', ?, 30, 50, 300, 30, 60, 72, 64)", (start + 70,))
    points = client.get("/api/devices/drogon/history?range=24h").json()
    assert points == [{"time": start, "cpu": 20.0, "mem": 50.0, "net_down": 200.0, "net_up": 20.0,
                       "gpu": 50.0, "vram": 71.0, "gpu_temp": 62.0}]


def test_the_gpu_is_recorded_as_load_vram_share_and_temperature():
    assert main.gpu_load({"gpu": {"utilization": 41, "mem_used": 3e9, "mem_total": 12e9, "temp": 66}}) == (41, 25.0, 66)
    assert main.gpu_load({}) == (None, None, None)
    assert main.gpu_load({"gpu": {"utilization": None, "mem_total": 0, "temp": True}}) == (None, None, None)


def test_older_databases_gain_the_fleet_columns(tmp_path, monkeypatch):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE power_log (timestamp REAL, power REAL)")
    conn.execute("INSERT INTO power_log VALUES (?, 42)", (time.time() - 600,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(main, "DB_PATH", path)
    main.init_db()
    c = TestClient(main.app)
    token = c.post("/api/auth/register", json={"username": "tester", "password": "secret-1234"}).json()["token"]
    points = c.get("/api/power-history?range=24h", headers={"Authorization": f"Bearer {token}"}).json()
    assert points[0]["power"] == 42 and points[0]["cpu"] is None and points[0]["net_up"] is None
    cols = [r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(node_log)")]
    assert cols[-3:] == ["gpu", "vram", "gpu_temp"]


def test_service_uptime_has_48_slots_with_gaps(client):
    now = time.time()
    for i in range(10):                               # the last five minutes: 9 up, 1 down
        db("INSERT INTO service_log VALUES ('Jellyfin', ?, ?, 5)", (now - 300 + i * 30, 0 if i == 4 else 1))
    history = client.get("/api/services/history?range=24h").json()["Jellyfin"]
    assert len(history["slots"]) == 48
    assert history["uptime"] == 90.0
    assert history["slots"][0] is None                # nothing recorded a day ago
    assert history["slots"][-1]["up"] == pytest.approx(0.9)


def test_lab_power_averages_windows_and_skips_unreported_minutes(client):
    now = time.time()
    db("INSERT INTO power_log (timestamp, power) VALUES (?, ?)", (now - 600, 100))
    db("INSERT INTO power_log (timestamp, power) VALUES (?, ?)", (now - 300, 200))
    db("INSERT INTO power_log (timestamp, power) VALUES (?, ?)", (now - 240, 0))          # no report that minute
    db("INSERT INTO power_log (timestamp, power) VALUES (?, ?)", (now - 29 * 86400, 999))  # a month back
    lab = client.get("/api/lab-power").json()
    assert lab["avg_24h"] == 150.0 and lab["samples_24h"] == 2
    assert lab["avg_7d"] == 150.0 and lab["samples_7d"] == 2
    assert lab["avg_30d"] == 433.0
    assert lab["samples_30d"] == 3


def test_lab_power_with_no_history_is_null(client):
    assert client.get("/api/lab-power").json() == {
        "avg_24h": None, "samples_24h": 0,
        "avg_7d": None, "samples_7d": 0,
        "avg_30d": None, "samples_30d": 0,
    }


def test_fleet_load_counts_vms_and_weights_memory():
    active = [
        {"cpu_usage": 10, "memory": {"total": 4, "used": 3}, "network": {"down_speed": 100, "up_speed": 10}},
        {"cpu_usage": 30, "memory": {"total": 60, "used": 6}, "network": {"down_speed": 50, "up_speed": 5}, "is_vm": True},
    ]
    load = main.fleet_load(active)
    assert load["cpu"] == 20
    assert load["mem"] == pytest.approx(100 * 9 / 64)   # used over total, not a mean of 75% and 10%
    assert (load["net_down"], load["net_up"]) == (150, 15)
    assert main.fleet_load([]) == {"cpu": None, "mem": None, "net_down": None, "net_up": None}


TG_TOKEN = "123456789:AAH-test_token"


def test_telegram_settings_validate_and_never_return_the_token(client):
    put = lambda body: client.put("/api/settings/notifications", json=body)
    assert put({"telegram": {"token": "abc"}}).status_code == 400
    assert put({"telegram": {"chat_id": "my chat"}}).status_code == 400
    assert put({"telegram": {"enabled": "yes"}}).status_code == 400
    saved = put({"telegram": {"enabled": True, "token": TG_TOKEN, "chat_id": " 42 "}}).json()
    assert saved["telegram"] == {"chat_id": "42", "enabled": True, "has_token": True}
    assert TG_TOKEN not in client.get("/api/settings/notifications").text
    # A null token keeps the saved one; "" removes it.
    assert put({"telegram": {"token": None, "chat_id": "-1001"}}).json()["telegram"]["has_token"] is True
    assert put({"telegram": {"token": ""}}).json()["telegram"] == {"chat_id": "-1001", "enabled": True,
                                                                     "has_token": False}


def test_telegram_test_uses_the_saved_token_and_reports_failures(client, monkeypatch):
    sent = []
    monkeypatch.setattr(main.alerting, "telegram_send", lambda *a: sent.append(a))
    test = lambda body: client.post("/api/notifications/test", json=body)
    assert test({"channel": "telegram"}).status_code == 400          # nothing saved yet
    assert test({"channel": "email"}).status_code == 400
    client.put("/api/settings/notifications", json={"telegram": {"token": TG_TOKEN, "chat_id": "42"}})
    assert test({"channel": "telegram", "token": None, "chat_id": "-1001"}).json() == {"ok": True}
    assert sent[-1][:2] == (TG_TOKEN, "-1001")

    def refuse(*a):
        raise RuntimeError("Telegram rejected the bot token")
    monkeypatch.setattr(main.alerting, "telegram_send", refuse)
    assert test({"channel": "telegram"}).json() == {"ok": False, "error": "Telegram rejected the bot token"}


def test_one_failing_channel_never_stops_the_other(client, monkeypatch):
    import asyncio
    client.put("/api/settings/notifications", json={
        "ntfy": {"enabled": True, "url": "http://192.168.0.105:7070/homelab"},
        "telegram": {"enabled": True, "token": TG_TOKEN, "chat_id": "42"}})
    delivered = []

    def send(settings, channel, title, message, tone):
        if channel == "ntfy":
            raise RuntimeError("connection refused")
        delivered.append((channel, title))
    monkeypatch.setattr(main.alerting, "send", send)
    asyncio.run(main.deliver("nas is offline", "No report.", "crit"))
    assert delivered == [("telegram", "nas is offline")]
    status = client.get("/api/settings/notifications").json()["status"]
    assert status["ntfy"]["ok"] is False and status["ntfy"]["error"] == "connection refused"
    assert status["telegram"]["ok"] is True


def test_services_local_json_wins_over_services_json(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "services_list", [])
    (tmp_path / "services.json").write_text(
        '[{"name": "Shared", "url": "http://10.0.0.1", "icon": "fa-a"}]')
    main.load_services_config(str(tmp_path))
    assert [s["name"] for s in main.services_list] == ["Shared"]

    (tmp_path / "services.local.json").write_text(
        '[{"name": "Mine", "url": "https://mine.example", "icon": "fa-b"}]')
    main.load_services_config(str(tmp_path))
    assert [s["name"] for s in main.services_list] == ["Mine"]
    assert main.services_list[0]["online"] is False
