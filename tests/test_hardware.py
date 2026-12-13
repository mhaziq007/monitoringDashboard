"""Hardware a machine had (inventory.py), its clock, and reboot notices."""

import pytest
from fastapi.testclient import TestClient

import alerting
import inventory
import main

GB = 1024 ** 3
HOUR, DAY = 3600.0, 86400.0
T0 = 1_000_000.0


def node(mem=16, threads=16, gpu="RTX 3070", mounts=("/", "/mnt/media"), vm=False, uptime=1000.0):
    return {"memory": {"total": mem * GB, "used": GB}, "cpu_cores": {"physical": threads // 2, "logical": threads},
            "gpu": {"name": gpu} if gpu else None, "is_vm": vm, "uptime": uptime,
            "disks": [{"mount": m, "device": f"/dev/sd{i}", "total": 100 * GB} for i, m in enumerate(mounts)]}


def learned(device=None, span=2 * DAY, host="griffin"):
    inv = inventory.Inventory()
    inv.observe(host, device or node(), T0)
    inv.observe(host, device or node(), T0 + span)
    return inv


def items(inv, device, host="griffin"):
    return [p["item"] for p in inv.problems(host, device)]


# --- What counts as missing ----------------------------------------------------------

def test_a_machine_as_it_was_has_no_problems():
    assert items(learned(), node()) == []


def test_less_memory_than_it_had_is_noticed():
    inv = learned()
    problem = inv.problems("griffin", node(mem=8))[0]
    assert problem["item"] == "mem" and "8.0 GB of memory, not 16.0 GB" in problem["title"]
    assert items(inv, node(mem=15.5)) == []            # within 5%: kernel versions differ a little


def test_more_memory_is_simply_learned():
    inv = learned()
    inv.observe("griffin", node(mem=32), T0 + 3 * DAY)
    assert items(inv, node(mem=16)) == ["mem"]


def test_virtual_machines_are_only_checked_against_a_set_size():
    inv = learned(node(vm=True))
    assert items(inv, node(mem=4, vm=True)) == []      # a balloon driver changes a VM's size
    inv.set_expected_memory("griffin", 8, T0)
    assert items(inv, node(mem=4, vm=True)) == ["mem"]


def test_a_machine_short_from_the_start_needs_its_size_set():
    inv = learned(node(mem=8))
    assert items(inv, node(mem=8)) == []
    inv.set_expected_memory("griffin", 16, T0)
    assert items(inv, node(mem=8)) == ["mem"]
    inv.set_expected_memory("griffin", None, T0)
    assert items(inv, node(mem=8)) == []


def test_fewer_threads_are_noticed():
    assert items(learned(), node(threads=8)) == ["cores"]


def test_a_gpu_is_watched_once_it_has_been_there_an_hour():
    inv = learned(span=10 * 60)
    assert "gpu" not in items(inv, node(gpu=None))
    inv.observe("griffin", node(), T0 + HOUR)
    assert items(inv, node(gpu=None, mounts=("/", "/mnt/media"))) == ["gpu"]


def test_a_mount_is_watched_once_it_has_been_there_a_day():
    inv = learned(span=HOUR)
    assert items(inv, node(mounts=("/",))) == []       # a USB stick for an afternoon
    inv.observe("griffin", node(), T0 + DAY)
    problem = inv.problems("griffin", node(mounts=("/",)))[0]
    assert problem["item"] == "mount:/mnt/media" and "is not mounted" in problem["title"]


def test_no_disks_at_all_is_a_failed_read_not_missing_mounts():
    assert items(learned(), node(mounts=())) == []


def test_accepting_takes_the_machine_as_it_is():
    inv = learned()
    now = node(mem=8, threads=8, gpu=None, mounts=("/",))
    assert sorted(items(inv, now)) == ["cores", "gpu", "mem", "mount:/mnt/media"]
    for item in ("mem", "cores", "gpu", "mount:/mnt/media"):
        assert inv.accept("griffin", item, now, T0 + 3 * DAY)
    assert items(inv, now) == []
    assert not inv.accept("griffin", "mount:/nope", now, T0)


def test_it_survives_a_restart(tmp_path):
    db = str(tmp_path / "h.db")
    import sqlite3
    conn = sqlite3.connect(db)
    inventory.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    inv = learned()
    inv.set_expected_memory("griffin", 32, T0)
    inv.save(db)
    again = inventory.Inventory()
    again.load(db)
    assert again.items == inv.items and not again.changed


# --- Alerts --------------------------------------------------------------------------

def fresh(device, at):
    return {**device, "last_seen": at}


def test_missing_hardware_alerts_after_two_minutes_and_resolves():
    engine = alerting.AlertEngine(0)
    inv = learned()
    short = fresh(node(mem=8), T0)
    problems = {"griffin": inv.problems("griffin", short)}
    assert engine.check_hardware(T0, {"griffin": short}, problems) == []
    later = fresh(node(mem=8), T0 + 130)
    fired = engine.check_hardware(T0 + 130, {"griffin": later}, problems)
    assert [(k, a["title"]) for k, a in fired] == [("fired", "griffin has 8.0 GB of memory, not 16.0 GB")]
    back = fresh(node(), T0 + 200)
    resolved = engine.check_hardware(T0 + 200, {"griffin": back}, {"griffin": []})
    assert resolved[0][0] == "resolved" and resolved[0][1]["resolved_title"] == "griffin: memory is back"


def test_a_missing_mount_is_critical_and_a_muted_node_stays_quiet():
    engine = alerting.AlertEngine(0)
    inv = learned()
    device = fresh(node(mounts=("/",)), T0)
    problems = {"griffin": inv.problems("griffin", device)}
    engine.check_hardware(T0, {"griffin": device}, problems)
    fired = engine.check_hardware(T0 + 130, {"griffin": fresh(device, T0 + 130)}, problems)
    assert fired[0][1]["severity"] == "crit"
    quiet = alerting.AlertEngine(0)
    quiet.muted_hosts = {"griffin"}
    quiet.check_hardware(T0, {"griffin": device}, problems)
    assert quiet.check_hardware(T0 + 130, {"griffin": fresh(device, T0 + 130)}, problems) == []


def test_an_accepted_change_closes_without_a_notice():
    engine = alerting.AlertEngine(0)
    device = fresh(node(mem=8), T0)
    problems = {"griffin": learned().problems("griffin", device)}
    engine.check_hardware(T0, {"griffin": device}, problems)
    engine.check_hardware(T0 + 130, {"griffin": fresh(device, T0 + 130)}, problems)
    events = engine.dismiss(T0 + 140, "hw:griffin:mem")
    assert [k for k, _ in events] == ["dropped"] and "accepted" in events[0][1]["resolved_title"]


def test_a_clock_far_off_alerts_after_five_minutes():
    engine = alerting.AlertEngine(0)
    device = {"last_seen": T0, "clock_offset": -95.0}
    assert engine.check_clock(T0, {"kraken": device}) == []
    fired = engine.check_clock(T0 + 301, {"kraken": {**device, "last_seen": T0 + 301}})
    assert fired[0][1]["title"] == "kraken's clock is 1 min behind"
    assert engine.check_clock(T0 + 320, {"kraken": {"last_seen": T0 + 320, "clock_offset": 0.4}})[0][0] == "resolved"
    assert engine.check_clock(T0, {"old": {"last_seen": T0}}) == []    # an agent that sends no time


def test_a_reboot_is_told_apart_from_clock_noise():
    before = {"uptime": 50_000.0, "last_seen": T0}
    assert alerting.rebooted(before, {"uptime": 50_005.0}, T0 + 5) is None
    assert alerting.rebooted(before, {"uptime": 50_005.0 - 30}, T0 + 5) is None     # NTP stepped 30 s
    info = alerting.rebooted(before, {"uptime": 40.0}, T0 + 100)
    assert info == {"uptime": 40.0, "was_up": 50_000.0, "silent": 100.0}
    assert alerting.rebooted(None, {"uptime": 40.0}, T0) is None


# --- Through the server --------------------------------------------------------------

@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    monkeypatch.setattr(main, "hardware", inventory.Inventory())
    monkeypatch.setattr(main.alert_engine, "muted_hosts", set())
    sent = []

    async def nothing():
        pass

    def capture(title, message, tone):   # records when called: the real one runs in the background
        sent.append((title, tone))
        return nothing()
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": "first-password"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.agent = {"X-Agent-Key": main.get_agent_auth_key()}
    client.sent = sent
    yield client
    main.devices.clear()


def report(c, host="griffin", **fields):
    return c.post("/api/report", json={"hostname": host, **node(), **fields}, headers=c.agent)


def test_reports_carry_the_clock_offset(c):
    report(c, sent_at=main.time.time() + 42)
    assert 41 <= c.get("/api/devices").json()["griffin"]["clock_offset"] <= 43
    view = c.get("/api/inventory").json()["griffin"]
    assert 41 <= view["clock_offset"] <= 43 and view["memory"]["learned"] == 16 * GB


def test_a_restarted_machine_is_announced(c, monkeypatch):
    report(c, uptime=90_000.0)
    report(c, uptime=30.0)
    assert ("griffin restarted", "info") in c.sent
    history = c.get("/api/alerts").json()["history"]
    assert history[0]["kind"] == "reboot" and history[0]["severity"] == "info"


def test_a_muted_machine_restarts_quietly(c):
    report(c, uptime=90_000.0)
    main.alert_engine.muted_hosts = {"griffin"}
    report(c, uptime=30.0)
    assert c.sent == []


def test_accepting_and_setting_memory(c):
    report(c)
    main.hardware.observe("griffin", node(), main.time.time() + 2 * DAY)
    report(c, memory={"total": 8 * GB, "used": GB})
    assert c.get("/api/inventory").json()["griffin"]["problems"] == ["mem"]
    view = c.post("/api/inventory/griffin/accept", json={"item": "mem"}).json()
    assert view["problems"] == [] and view["memory"]["learned"] == 8 * GB
    assert c.post("/api/inventory/griffin/accept", json={"item": "gpu-nope"}).status_code == 404
    assert c.put("/api/inventory/griffin/memory", json={"expected_gb": "lots"}).status_code == 400
    assert c.put("/api/inventory/griffin/memory", json={"expected_gb": 16}).json()["problems"] == ["mem"]
    assert c.get("/api/audit").json()[0]["event"] == "hardware_changed"


def test_viewers_can_look_but_not_change(c):
    report(c)
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": "first-password"})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    viewer = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/inventory", headers=viewer).status_code == 200
    assert c.post("/api/inventory/griffin/accept", json={"item": "mem"}, headers=viewer).status_code == 403
    assert c.put("/api/inventory/griffin/memory", json={"expected_gb": 16}, headers=viewer).status_code == 403


def test_forgetting_a_node_forgets_its_hardware(c):
    report(c)
    assert c.delete("/api/devices/griffin").status_code == 200
    assert "griffin" not in main.hardware.items
