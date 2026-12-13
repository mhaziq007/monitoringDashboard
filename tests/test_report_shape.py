"""Agent reports are checked on arrival (report_shape.py): one malformed report
must not stop the loops that walk every node, nor break the live stream."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

import inventory
import main
import report_shape

GB = 1024 ** 3
PASSWORD = "first-password"


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(main, "hardware", inventory.Inventory())
    main.init_db()
    main.devices.clear()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()

    async def nothing(*args, **kwargs):
        pass
    monkeypatch.setattr(main, "deliver", lambda *a: nothing())
    monkeypatch.setattr(main, "broadcast", nothing)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.agent = {"X-Agent-Key": main.get_agent_auth_key(), "Content-Type": "application/json"}
    yield client
    main.devices.clear()
    main.alert_engine.active.clear()


def post(c, body):
    return c.post("/api/report", content=body if isinstance(body, str) else json.dumps(body), headers=c.agent)


GOOD = {"hostname": "griffin", "cpu_usage": 12.5, "memory": {"total": 16 * GB, "used": GB},
        "disks": [{"device": "/dev/sda1", "mount": "/", "total": 100 * GB, "used": 50 * GB, "percent": 50}]}


def test_a_well_formed_report_comes_through_unchanged():
    report = {**GOOD, "gpu": None, "reboot_required": False, "future_field": {"a": [1, 2]}}
    assert report_shape.clean(report) == report


def test_fields_of_the_wrong_type_are_dropped_as_if_never_sent():
    cleaned = report_shape.clean({
        "hostname": "griffin", "memory": 5, "gpu": [1, 2], "cpu_usage": "lots", "is_vm": "yes",
        "disks": "nope", "docker_containers": {"a": 1}, "os_info": {"x": 1},
        "tailscale": {"state": "Running", "self": "me", "peers": [{"name": "a", "online": "yes"}, 7]},
    })
    assert cleaned == {"hostname": "griffin",
                       "tailscale": {"state": "Running", "peers": [{"name": "a"}]}}


def test_list_items_without_what_they_need_are_dropped():
    cleaned = report_shape.clean({"disks": [
        {"mount": "/", "total": 10, "used": 5, "percent": 50},
        {"mount": "/data", "total": "10", "used": 5, "percent": 50},     # total is a string
        {"total": 10, "used": 5, "percent": 50},                         # no mount
        "rubbish",
    ], "docker_containers": [{"name": "sonarr", "cpu": True}, {"image": "nameless"}]})
    assert cleaned["disks"] == [{"mount": "/", "total": 10, "used": 5, "percent": 50}]
    assert cleaned["docker_containers"] == [{"name": "sonarr"}]   # a bool is not a number


def test_no_nan_or_infinity_survives_anywhere():
    nan = float("nan")
    cleaned = report_shape.clean({"temp": nan, "cpu_usage": float("inf"), "memory": {"total": nan, "used": 1},
                                  "extra": [1.0, nan], "fine": 1.5})
    assert cleaned == {"memory": {"used": 1}, "fine": 1.5}
    json.dumps(cleaned, allow_nan=False)


def test_strings_and_lists_are_capped():
    cleaned = report_shape.clean({"os_info": "x" * 10_000,
                                  "failed_units": [{"unit": f"u{i}.service"} for i in range(5000)]})
    assert len(cleaned["os_info"]) == report_shape.MAX_STR
    assert len(cleaned["failed_units"]) == report_shape.MAX_LIST


@pytest.mark.parametrize("name, ok", [
    ("griffin", True), ("DESKTOP-ABC123", True), ("nas.lan", True), ("apu_2", True), ("a" * 63, True),
    ("a" * 64, False), ("-leading", False), ("has space", False), ("<b>x</b>", False),
    ("new\nline", False), ("ünïcode", False), (123, False), (["griffin"], False),
])
def test_hostnames(name, ok):
    assert report_shape.valid_hostname(name) is ok


def test_bad_hostnames_are_turned_away(c):
    for host in [["a"], {"a": 1}, 123, "<script>", "x" * 100]:
        assert post(c, {"hostname": host}).status_code == 400
    assert main.devices == {}


def test_a_malformed_report_breaks_nothing_for_the_other_nodes(c, monkeypatch):
    assert post(c, GOOD).status_code == 200
    rubbish = ('{"hostname": "broken", "cpu_usage": NaN, "temp": Infinity, "memory": 5, "gpu": [1], '
               '"disks": "nope", "docker_containers": {"a": 1}, "failed_units": [7], "tailscale": "up", '
               '"oom_kills": [{"name": 5}], "docker_disk": [], "reboot_required": "soon"}')
    assert post(c, rubbish).status_code == 200

    # Every page that walks the nodes still answers...
    for path in ("/api/devices", "/api/inventory", "/api/weekly-report", "/api/alerts", "/api/tailscale"):
        assert c.get(path).status_code == 200, path
    # ...the stream's JSON is valid for a browser...
    for device in main.devices.values():
        json.dumps(main.get_device_status(device, device["last_seen"]), allow_nan=False)

    # ...and a whole round of the alert loop runs clean.
    async def nothing(*args, **kwargs):
        pass
    for name in ("maybe_send_digest", "maybe_send_weekly", "send_reminders", "check_checkins_now", "send_heartbeat"):
        monkeypatch.setattr(main, name, nothing)
    assert asyncio.run(main.alerts_round({"audit_pruned": 0.0, "inventory_saved": 0.0})) is True


def test_new_nodes_stop_at_the_limit(c, monkeypatch):
    monkeypatch.setattr(main.api_nodes, "MAX_NODES", 2)   # imported through main: see its end
    assert post(c, {**GOOD, "hostname": "one"}).status_code == 200
    assert post(c, {**GOOD, "hostname": "two"}).status_code == 200
    assert post(c, {**GOOD, "hostname": "three"}).status_code == 429
    assert post(c, {**GOOD, "hostname": "one"}).status_code == 200   # known nodes keep reporting


# --- Links every account is shown -----------------------------------------------------

@pytest.mark.parametrize("path, field", [("/api/settings/scrutiny", "url"), ("/api/settings/dozzle", "url")])
def test_links_shown_to_viewers_carry_no_login(c, path, field):
    for url in ("http://admin:hunter2@192.168.0.105:8080", "https://me@dozzle.lan"):
        r = c.put(path, json={field: url})
        assert r.status_code == 400 and "password" in r.json()["detail"]
    assert c.put(path, json={field: "http://192.168.0.105:8080"}).status_code == 200
    assert c.put(path, json={field: "http://"}).status_code == 400


def test_nodes_saved_before_the_check_are_cleaned_on_load(c):
    import sqlite3
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        conn.executemany("INSERT OR REPLACE INTO devices (hostname, data) VALUES (?, ?)", [
            ("griffin", json.dumps({**GOOD, "last_seen": 1.0, "memory": 5, "gpu": [1]})),
            ("<b>bad</b>", json.dumps({**GOOD, "last_seen": 1.0})),
            ("odd", "[1, 2]"),
        ])
    conn.close()
    main.devices.clear()
    main.load_devices_from_db()
    assert list(main.devices) == ["griffin"]
    assert "memory" not in main.devices["griffin"] and "gpu" not in main.devices["griffin"]
    assert main.devices["griffin"]["last_seen"] == 1.0 and main.devices["griffin"]["latency"] is None
