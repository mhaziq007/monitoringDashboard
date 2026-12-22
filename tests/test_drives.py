"""Drive health from the agents (backend/drives.py): verdicts, accepting and alerts."""

import asyncio

import pytest
from fastapi.testclient import TestClient

import drives
import main

DAY = 86400.0


def drive(name="sda", serial="S1", checked=1000.0, passed=True, **counts):
    return {"name": name, "model": "WDC", "serial": serial, "wwn": "", "protocol": "ATA", "passed": passed,
            "checked": checked, "counts": counts}


@pytest.mark.parametrize("data, status, reason", [
    (drive(reallocated=0, pending=0), "passed", None),
    (drive(passed=False), "failed", "fails its own SMART test"),
    (drive(pending=9, reallocated=17), "failed", "9 pending sectors"),
    (drive(uncorrectable=1), "failed", "1 uncorrectable sector"),
    (drive(critical_warning=4), "failed", "NVMe critical warning"),
    (drive(spare=5, spare_min=10), "failed", "5% spare blocks left"),
    (drive(spare=100, spare_min=10, wear=2), "passed", None),
    (drive(reallocated=17), "warning", "17 reallocated sectors"),
    (drive(reported_uncorrectable=270), "warning", "270 reported uncorrectable errors"),
    (drive(media_errors=1), "warning", "1 media error"),
    (drive(wear=90), "warning", "90% of its rated life"),
    (drive(crc=500), "passed", None),
])
def test_verdicts(data, status, reason):
    verdict = drives.judge(data)
    assert verdict["status"] == status
    assert reason is None and not verdict["reasons"] or reason in "; ".join(verdict["reasons"])


def test_cable_errors_count_only_when_they_rise():
    assert drives.judge(drive(crc=500), None, 500)["status"] == "passed"
    assert "3 new cable errors" in drives.judge(drive(crc=503), None, 500)["reasons"][0]


def test_accepted_counters_alert_again_only_when_passed():
    health = drives.DriveHealth()
    health.observe("griffin", [drive("sdf", pending=9, reallocated=17)], {"at": 1}, 1)
    assert health.view()[0]["failing"]
    health.accept("griffin", "S1")
    shown = health.view()[0]
    assert shown["status"] == "passed" and shown["accepted"]
    health.observe("griffin", [drive("sdf", checked=2000.0, pending=9, reallocated=18)], {"at": 2}, 2)
    assert health.view()[0]["status_text"] == "18 reallocated sectors, up from the accepted 17"
    health.accept("griffin", "S1", False)
    assert health.view()[0]["failing"]


def test_worn_out_warns_again_after_accepting_ninety():
    accepted = {"wear": 91}
    assert drives.judge(drive(wear=95), accepted)["status"] == "passed"
    assert drives.judge(drive(wear=100), accepted)["status"] == "warning"


def test_a_drive_moves_name_and_keeps_its_record():
    health = drives.DriveHealth()
    health.observe("n", [drive("sda", pending=1)], {"at": 1}, 1)
    health.accept("n", "S1")
    health.observe("n", [drive("sdb", pending=1)], {"at": 2}, 2)
    assert [(d["name"], d["status"]) for d in health.view()] == [("sdb", "passed")]


def test_two_drives_with_one_serial_stay_two():
    health = drives.DriveHealth()
    health.observe("n", [drive("sda"), drive("sdb")], {"at": 1}, 1)
    assert [d["id"] for d in health.view()] == ["S1", "S1-sdb"]


def test_missing_asleep_and_off():
    health = drives.DriveHealth()
    health.observe("n", [drive()], {"at": 1}, 1)
    health.observe("n", [], {"at": 2, "asleep": ["sda"]}, 2)       # asleep since the agent restarted
    assert not health.view()[0]["missing"] and not health.remove("n", "S1")
    health.observe("n", [], {"at": 3, "asleep": []}, 3)
    assert health.view()[0]["missing"] and health.remove("n", "S1") and not health.view()
    health.observe("n", [drive()], {"at": 4}, 4)
    health.observe("n", None, {"off": True}, 5)
    assert not health.any()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.drive_health.reset()
    main.alert_engine.active.clear()
    main.devices.clear()
    sent = []

    async def capture(title, message, tone):
        sent.append((title, tone))
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": "first-password"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.sent = sent
    client.at = 0
    yield client
    main.devices.clear()
    main.drive_health.reset()


def report(c, *found, host="griffin", error="", asleep=()):
    c.at += 1
    r = c.post("/api/report", json={"hostname": host, "drives": list(found),
                                    "drive_check": {"at": c.at, "error": error, "asleep": list(asleep)}},
               headers={"X-Agent-Key": main.get_agent_auth_key()})
    assert r.status_code == 200
    asyncio.run(main.check_drives_now())


def test_from_report_to_alert_to_accept(c):
    report(c, drive("sdf", reallocated=17, pending=9))
    data = c.get("/api/drives").json()
    shown = data["drives"][0]
    # What the page and the status report have always read.
    assert {"id", "name", "label", "model", "serial", "wwn", "host", "node", "protocol", "capacity", "status",
            "status_text", "failing", "temp", "power_on_hours", "collected"} <= set(shown)
    assert shown["node"] == "griffin" and shown["failing"] and shown["collected"] == "1970-01-01T00:16:40Z"
    assert "drives" not in main.devices["griffin"]
    assert [t for t, _ in c.sent] == ["griffin /dev/sdf is failing"]

    c.post("/api/drives/accept", json={"node": "griffin", "id": "S1"})
    assert len(c.sent) == 1 and not main.alert_engine.active                 # accepted quietly
    report(c, drive("sdf", checked=2000.0, reallocated=17, pending=9))
    assert len(c.sent) == 1
    report(c, drive("sdf", checked=3000.0, reallocated=17, pending=10))
    assert c.sent[-1] == ("griffin /dev/sdf is failing", "crit") and len(c.sent) == 2
    assert c.get("/api/audit").json()[0]["event"] == "drives_changed"


def test_a_warning_that_turns_into_a_failure_alerts_again(c):
    report(c, drive(reallocated=1))
    report(c, drive(checked=2000.0, reallocated=1, pending=1))
    assert c.sent == [("griffin /dev/sda shows wear or errors", "warn"), ("griffin /dev/sda is failing", "crit")]
    assert list(main.alert_engine.active) == ["drive:griffin:S1"]


def test_a_dead_drive_keeps_its_alert(c):
    report(c, drive(pending=1))
    report(c, error="sda did not answer within 60 seconds")
    assert "drive:griffin:S1" in main.alert_engine.active and len(c.sent) == 1
    data = c.get("/api/drives").json()
    assert data["drives"][0]["missing"] and data["problems"][0]["node"] == "griffin"
    assert c.post("/api/drives/remove", json={"node": "griffin", "id": "S1"}).status_code == 200
    assert not main.alert_engine.active and len(c.sent) == 1


def test_a_restart_keeps_drives_acceptance_and_alerts(c):
    report(c, drive("sda", pending=1), drive("sdb", "S2", pending=5))
    c.post("/api/drives/accept", json={"node": "griffin", "id": "S2"})
    before = main.drive_health.view()
    main.drive_health.load(main.DB_PATH)
    assert main.drive_health.view() == before and before[1]["accepted"]
    asyncio.run(main.check_drives_now())
    assert len(c.sent) == 2


def test_an_older_agent_changes_nothing(c):
    report(c, drive(pending=1))
    c.post("/api/report", json={"hostname": "griffin"}, headers={"X-Agent-Key": main.get_agent_auth_key()})
    asyncio.run(main.check_drives_now())
    assert len(main.drive_health.view()) == 1 and len(c.sent) == 1


def test_a_windows_drive_keeps_its_own_name(c):
    report(c, drive("Disk 0", pending=1), drive("Disk 1", "S2", reallocated=1), host="kraken")
    assert {t for t, _ in c.sent} == {"kraken Disk 0 is failing", "kraken Disk 1 shows wear or errors"}
    assert [d["device"] for d in c.get("/api/drives").json()["drives"]] == ["Disk 0", "Disk 1"]
    c.post("/api/drives/accept", json={"node": "kraken", "id": "S1"})
    assert c.get("/api/audit").json()[0]["detail"] == "kraken Disk 0: accepted as it is"
    report(c, drive("sda", "S3", pending=1))
    assert c.sent[-1][0] == "griffin /dev/sda is failing"


def test_what_rose_in_a_month(c):
    now = main.time.time()
    key = ("griffin", "S1")
    log = [(*key, now - 40 * DAY, '{"reallocated": 1}'), (*key, now - 20 * DAY, '{"reallocated": 5}'),
           (*key, now - 1, '{"reallocated": 8, "crc": 2}')]
    drives.DriveHealth.save(main.DB_PATH, [], log, now)
    assert drives.read_trends(main.DB_PATH, now) == {key: {"reallocated": 3}}


def scrutiny_alert(host, key="0x5000", node=...):
    """An alert left open by a version that read Scrutiny."""
    main.alert_engine.active[f"drive:{host}:{key}"] = {
        "key": f"drive:{host}:{key}", "kind": "drive", "host": host if node is ... else node, "severity": "crit",
        "title": f"{host} /dev/sdf is failing", "message": "Failed Scrutiny's checks.", "started": 1.0}


def test_scrutinys_alert_stays_until_the_node_has_read_its_drives(c):
    scrutiny_alert("griffin", "S3")
    main.alert_engine.active["scrutiny:api"] = {
        "key": "scrutiny:api", "kind": "drive", "host": None, "severity": "warn",
        "title": "Scrutiny is not answering", "message": "", "started": 1.0}
    asyncio.run(main.check_drives_now())                                  # the dashboard is updated first
    main.alert_engine.check_nodes(main.time.time(), {}, {})
    assert list(main.alert_engine.active) == ["drive:griffin:S3"]
    report(c, error="smartctl is not installed (package smartmontools)")  # then the agent
    assert "drive:griffin:S3" in main.alert_engine.active
    report(c, drive("sdf", "S3", pending=9))                              # then smartmontools
    assert main.alert_engine.active["drive:griffin:S3"]["message"].startswith("9 pending sectors.")
    assert c.sent == []                                                   # known already: not sent again


def test_scrutinys_alert_closes_when_the_agent_finds_no_such_drive(c):
    scrutiny_alert("griffin", "old-id")
    scrutiny_alert("elsewhere", node=None)      # Scrutiny watched it, but it is no node here
    asyncio.run(main.check_drives_now())
    assert list(main.alert_engine.active) == ["drive:griffin:old-id"]
    report(c, drive(pending=0))
    assert not main.alert_engine.active and c.sent == []


def test_removing_a_node_closes_its_drive_alerts(c):
    report(c, host="griffin", error="could not be read")
    scrutiny_alert("griffin")
    c.delete("/api/devices/griffin")
    assert not main.alert_engine.active


def test_actions_are_checked_and_for_admins(c):
    report(c, drive(pending=1))
    assert c.post("/api/drives/accept", json={"node": "griffin", "id": "nope"}).status_code == 404
    assert c.post("/api/drives/accept", json={"node": "griffin", "id": "S1", "accepted": 1}).status_code == 400
    assert c.post("/api/drives/remove", json={"node": "griffin", "id": "S1"}).status_code == 409
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": "first-password"})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    viewer = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/drives", headers=viewer).status_code == 200
    for path in ("/api/drives/accept", "/api/drives/remove"):
        assert c.post(path, json={"node": "griffin", "id": "S1"}, headers=viewer).status_code == 403


def test_forgetting_a_node_forgets_its_drives(c):
    report(c, drive(pending=1))
    assert "drives" in c.get("/api/auth/me?navigation=true").json()["pages"]["health"]
    c.delete("/api/devices/griffin")
    asyncio.run(main.check_drives_now())
    assert not main.drive_health.view() and not main.alert_engine.active


def test_a_malformed_report_does_no_harm(c):
    report(c, {"model": "no name"}, {"name": "sda", "serial": 5, "counts": {"pending": "9"}, "checked": "x"})
    assert [d["status"] for d in c.get("/api/drives").json()["drives"]] == ["passed"]
