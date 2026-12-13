"""Acknowledging alerts and reminders, the weekly report, and machines that
wait for a restart."""

import asyncio
import os
import re
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

import agent
import alerting
import main
import weekly
from alerting import AlertEngine

T0 = 1_000_000.0
HOUR = 3600.0
PASSWORD = "first-password"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def crit(engine, key="offline:nas", severity="crit", started=T0, alert_id=1):
    alert = {"key": key, "kind": key.split(":")[0], "host": "nas", "severity": severity,
             "title": f"{key} title", "message": "Last report 3 min ago.", "started": started, "id": alert_id}
    engine.active[key] = alert
    return alert


# --- Reminders -----------------------------------------------------------------------

def test_reminders_come_after_the_wait_then_twice_as_long_each_time():
    engine = AlertEngine(started_at=T0 - HOUR)
    crit(engine)
    assert engine.due_reminders(T0 + HOUR - 1, HOUR) == []
    assert len(engine.due_reminders(T0 + HOUR, HOUR)) == 1
    assert engine.due_reminders(T0 + HOUR + 60, HOUR) == []
    assert engine.due_reminders(T0 + 3 * HOUR - 1, HOUR) == []         # next one 2 h later
    assert len(engine.due_reminders(T0 + 3 * HOUR, HOUR)) == 1
    assert engine.due_reminders(T0 + 7 * HOUR - 1, HOUR) == []         # then 4 h later
    [alert] = engine.due_reminders(T0 + 7 * HOUR, HOUR)
    assert alert["reminders"] == 3 and alert["reminded_at"] == T0 + 7 * HOUR


def test_only_unacknowledged_critical_unmuted_alerts_are_reminded():
    engine = AlertEngine(started_at=T0 - HOUR)
    crit(engine, "container:nas:sonarr", severity="warn", alert_id=1)
    crit(engine, "offline:nas", alert_id=2)
    crit(engine, "offline:griffin", alert_id=3)
    crit(engine, "service:jellyfin", alert_id=4)
    engine.acknowledge(3, "haziq", T0 + 10)
    engine.muted_hosts = {"nas"}
    assert [a["id"] for a in engine.due_reminders(T0 + 2 * HOUR, HOUR)] == [4]
    assert engine.due_reminders(T0 + 9 * HOUR, None) == []              # turned off


def test_acknowledging_can_be_taken_back():
    engine = AlertEngine(started_at=T0 - HOUR)
    crit(engine)
    assert engine.acknowledge(1, "haziq", T0 + 5)["acked_by"] == "haziq"
    assert engine.due_reminders(T0 + 5 * HOUR, HOUR) == []
    assert engine.acknowledge(1, None, T0 + 6)["acked_at"] is None
    assert len(engine.due_reminders(T0 + 5 * HOUR, HOUR)) == 1
    assert engine.acknowledge(99, "haziq", T0) is None


def test_a_reminder_says_how_long_and_how_to_stop_it():
    title, message, tone = alerting.reminder({"title": "nas is offline", "message": "Last report 3 min ago.",
                                              "started": T0}, T0 + 2 * HOUR)
    assert title == "Still: nas is offline" and tone == "crit"
    assert message.startswith("Still open after 2 h. Last report 3 min ago.")
    assert "Acknowledge it on the Alerts page" in message


def test_older_alert_logs_gain_the_new_columns(tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE alert_log (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, kind TEXT, host TEXT, "
                 "severity TEXT, title TEXT, message TEXT, started REAL, resolved REAL, resolved_title TEXT, "
                 "resolved_message TEXT)")
    conn.execute("INSERT INTO alert_log (key, kind, host, severity, title, message, started) "
                 "VALUES ('offline:nas', 'offline', 'nas', 'crit', 'nas is offline', '', 1)")
    conn.commit()
    alerting.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    [alert] = alerting.open_alerts(db)
    assert alert["acked_at"] is None and alert["reminders"] is None

    alert.update(acked_at=5.0, acked_by="haziq", reminded_at=7.0, reminders=2)
    alerting.log_ack(db, alert)
    alerting.log_reminders(db, [alert])
    [again] = alerting.open_alerts(db)
    assert (again["acked_by"], again["acked_at"], again["reminders"], again["reminded_at"]) == ("haziq", 5.0, 2, 7.0)


# --- Through the server --------------------------------------------------------------

@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    monkeypatch.setattr(main.alert_engine, "muted_hosts", set())
    monkeypatch.setattr(main.alert_engine, "muted_services", set())
    monkeypatch.setattr(main.alert_engine, "started_at", time.time() - 3 * HOUR)   # not just restarted
    monkeypatch.setattr(main, "services_list", [])
    monkeypatch.setattr(main, "disk_forecasts", {})
    sent = []

    async def capture(title, message, tone):
        sent.append((title, message, tone))
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.sent = sent
    yield client
    main.devices.clear()
    main.alert_engine.active.clear()


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def fire(started):
    """An offline alert, logged as the server would."""
    alert = {"key": "offline:nas", "kind": "offline", "host": "nas", "severity": "crit",
             "title": "nas is offline", "message": "Last report 3 min ago.", "started": started}
    alerting.log_events(main.DB_PATH, [("fired", alert)], started)
    main.alert_engine.active[alert["key"]] = alert
    return alert


def test_acknowledging_through_the_api(c):
    alert = fire(time.time())
    r = c.post(f"/api/alerts/{alert['id']}/ack")
    assert r.status_code == 200 and r.json()["acked_by"] == "admin"
    [active] = c.get("/api/alerts").json()["active"]
    assert active["acked_by"] == "admin"
    assert alerting.open_alerts(main.DB_PATH)[0]["acked_by"] == "admin"   # kept for a restart

    assert c.delete(f"/api/alerts/{alert['id']}/ack").json()["acked_at"] is None
    assert alerting.open_alerts(main.DB_PATH)[0]["acked_by"] is None
    assert c.post("/api/alerts/12345/ack").status_code == 404
    assert c.post(f"/api/alerts/{alert['id']}/ack", headers=viewer(c)).status_code == 403


def test_the_loop_sends_reminders_and_keeps_count(c):
    alert = fire(time.time() - 2 * HOUR)
    asyncio.run(main.send_reminders(time.time()))
    assert [(t, tone) for t, _, tone in c.sent] == [("Still: nas is offline", "crit")]
    assert alerting.open_alerts(main.DB_PATH)[0]["reminders"] == 1
    asyncio.run(main.send_reminders(time.time()))
    assert len(c.sent) == 1                                     # not again for 2 h
    c.post(f"/api/alerts/{alert['id']}/ack")
    asyncio.run(main.send_reminders(time.time() + 10 * HOUR))
    assert len(c.sent) == 1


def test_reminder_and_weekly_settings(c):
    s = c.get("/api/settings/notifications").json()
    assert (s["remind_every"], s["weekly_day"], s["weekly_hour"]) == (3600, 6, 18)
    s = c.put("/api/settings/notifications", json={"remind_every": None, "weekly_day": 0, "weekly_hour": 8}).json()
    assert (s["remind_every"], s["weekly_day"], s["weekly_hour"]) == (None, 0, 8)
    assert c.put("/api/settings/notifications", json={"weekly_day": None}).json()["weekly_day"] is None
    for bad in ({"remind_every": 60}, {"remind_every": "3600"}, {"weekly_day": 7}, {"weekly_day": True},
                {"weekly_hour": 24}, {"weekly_hour": None}):
        assert c.put("/api/settings/notifications", json=bad).status_code == 400, bad
    [entry] = [e for e in c.get("/api/audit").json() if e["event"] == "notifications_changed"][-1:]
    assert entry["detail"] == "remind every, weekly day, weekly hour"


# --- Weekly report -------------------------------------------------------------------

NOW = time.mktime((2026, 12, 13, 18, 0, 0, 0, 0, -1))   # a Sunday, 6 pm local
GB = 1024 ** 3


def seed(db):
    conn = sqlite3.connect(db)
    with conn:
        rows = [
            # nas offline twice: 1 h fully inside the week, and one that began before it
            ("offline:nas", "offline", "nas", "crit", "nas is offline", NOW - 3 * 86400, NOW - 3 * 86400 + HOUR),
            ("offline:nas", "offline", "nas", "crit", "nas is offline", NOW - 7 * 86400 - HOUR, NOW - 7 * 86400 + HOUR),
            ("container:griffin:sonarr", "container", "griffin", "warn", "griffin: sonarr stopped", NOW - 86400, NOW - 86000),
            ("container:griffin:sonarr", "container", "griffin", "warn", "griffin: sonarr stopped", NOW - 2 * 86400, NOW - 2 * 86000),
            ("reboot", "reboot", "griffin", "info", "griffin restarted", NOW - 4 * 86400, NOW - 4 * 86400),
            ("offline:old", "offline", "old", "crit", "old is offline", NOW - 30 * 86400, NOW - 29 * 86400),
        ]
        conn.executemany("INSERT INTO alert_log (key, kind, host, severity, title, message, started, resolved) "
                         "VALUES (?, ?, ?, ?, ?, '', ?, ?)", rows)
        probes = [("jellyfin", NOW - i * 30, 0 if i <= 120 else 1, 5) for i in range(1, 1001)]
        probes += [("adguard", NOW - i * 30, 1, 5) for i in range(1, 1001)]
        conn.executemany("INSERT INTO service_log (name, timestamp, online, latency) VALUES (?, ?, ?, ?)", probes)
        conn.executemany("INSERT INTO power_log (timestamp, power) VALUES (?, ?)",
                         [(NOW - i * 60, 200.0) for i in range(1, 7 * 24 * 60)])


DEVICES = {
    "nas": {"pending_updates": 0},
    "griffin": {"pending_updates": 14, "docker_containers": [{"name": "sonarr", "update": "available"}],
                "reboot_required": {"since": NOW - 3 * 86400, "packages": ["linux-image-6.8.0-51-generic"]}},
}
FORECASTS = {"griffin": {"/mnt/media": {"status": "filling", "days_left": 40.2, "rate_per_day": 3.1 * GB},
                         "/": {"status": "stable"}}}


def test_the_weekly_report(c):
    seed(main.DB_PATH)
    title, message = weekly.build(main.DB_PATH, NOW, DEVICES, 1, FORECASTS, ["jellyfin", "adguard"])
    assert title == "Weekly report: 6 Dec to 13 Dec"
    sections = dict(part.split("\n", 1) for part in message.split("\n\n"))
    assert sections["Machines"] == "• griffin: restarted once\n• nas: offline 2 h 3 min (twice)"
    assert sections["Services"] == "• jellyfin: 88.0% up (down about 1 h)"
    # the outage that began before the week counts as downtime, not as an alert raised this week
    assert sections["Alerts"] == ("• 3 raised, 1 critical.\n"
                                  "• Most often: griffin: sonarr stopped (twice).\n"
                                  "• 1 still open.")
    assert sections["Disks filling up"] == "• griffin /mnt/media: full in about 40 days (+3.1 GB/day)"
    assert sections["Power"].startswith("• Averaged 200 W: about 33.6 kWh, $")
    assert sections["Waiting"] == "• griffin: 14 OS packages, 1 image, needs a restart (for 3 d)"


def test_a_quiet_week(c):
    title, message = weekly.build(main.DB_PATH, NOW, {"nas": {}}, 0, {}, [])
    assert message == "Machines\n• All 1 stayed online, with no restarts.\n\nAlerts\n• None raised."


def test_power_cost_follows_the_tariff():
    off_peak = time.mktime((2026, 12, 13, 10, 0, 0, 0, 0, -1))
    peak = time.mktime((2026, 12, 13, 16, 0, 0, 0, 0, -1))
    april_peak_hour = time.mktime((2026, 4, 13, 16, 0, 0, 0, 0, -1))
    assert weekly.rate_at(off_peak) == pytest.approx(0.1988 * 1.1)
    assert weekly.rate_at(peak) == pytest.approx(0.4979 * 1.1)
    assert weekly.rate_at(april_peak_hour) == pytest.approx(0.1988 * 1.1)


def test_the_tariff_matches_the_one_the_browser_uses():
    with open(os.path.join(ROOT, "frontend", "js", "config.js")) as f:
        js = f.read()
    block = js[js.index("export const TARIFF"):js.index("};", js.index("export const TARIFF"))]
    number = lambda name: float(re.search(rf"{name}:\s*([\d.]+)", block).group(1))
    assert number("peak") == weekly.TARIFF["peak"]
    assert number("offPeak") == weekly.TARIFF["off_peak"]
    assert number("gst") == weekly.TARIFF["gst"]
    assert [int(n) for n in re.search(r"peakHours:\s*\[([^\]]*)\]", block).group(1).split(",")] \
        == list(weekly.TARIFF["peak_hours"])
    assert [int(n) for n in re.search(r"peakMonths:\s*\[([^\]]*)\]", block).group(1).split(",")] \
        == list(weekly.TARIFF["peak_months"])


def test_when_it_is_due():
    settings = {"weekly_day": 6, "weekly_hour": 18, "last_weekly": ""}
    assert weekly.due(settings, NOW) == "2026-12-13"
    assert weekly.due(settings, NOW - 60) is None                                  # 5:59 pm
    assert weekly.due(settings, NOW - 86400) is None                               # Saturday
    assert weekly.due({**settings, "last_weekly": "2026-12-13"}, NOW) is None      # sent already
    assert weekly.due({**settings, "weekly_day": None}, NOW) is None


def test_it_goes_out_once_on_its_day(c, monkeypatch):
    monkeypatch.setattr(main.time, "time", lambda: NOW + 60)
    asyncio.run(main.maybe_send_weekly(NOW + 60))
    asyncio.run(main.maybe_send_weekly(NOW + 120))
    assert [t for t, _, _ in c.sent] == ["Weekly report: 6 Dec to 13 Dec"]
    assert c.sent[0][2] == "digest"
    history = c.get("/api/alerts").json()["history"]
    assert history[0]["kind"] == "weekly" and history[0]["severity"] == "info"


def test_preview_and_send_now_are_for_admins(c):
    r = c.get("/api/weekly-report")
    assert r.status_code == 200 and r.json()["title"].startswith("Weekly report:")
    assert c.post("/api/weekly-report/send").json() == {"ok": True}
    assert len(c.sent) == 1
    headers = viewer(c)
    assert c.get("/api/weekly-report", headers=headers).status_code == 403
    assert c.post("/api/weekly-report/send", headers=headers).status_code == 403


# --- Waiting for a restart -----------------------------------------------------------

def test_the_debian_marker_and_its_packages(tmp_path):
    marker = tmp_path / "reboot-required"
    debian = tmp_path / "debian_version"
    assert agent.read_reboot_marker((str(marker),), str(debian)) is None       # not Debian: cannot tell
    debian.write_text("12\n")
    assert agent.read_reboot_marker((str(marker),), str(debian)) is False
    marker.write_text("*** System restart required ***\n")
    (tmp_path / "reboot-required.pkgs").write_text("linux-image-6.8.0-51-generic\nlibc6\nlibc6\n\n")
    found = agent.read_reboot_marker((str(marker),), str(debian))
    assert found["packages"] == ["linux-image-6.8.0-51-generic", "libc6"]
    assert found["since"] == pytest.approx(os.path.getmtime(marker))


def test_the_agent_asks_once_a_minute(monkeypatch):
    calls = []
    monkeypatch.setattr(agent.platform, "system", lambda: "Linux")
    monkeypatch.setattr(agent, "read_reboot_marker", lambda: calls.append(1) or False)
    monkeypatch.setattr(agent, "_reboot_cache", {"at": 0.0, "value": None})
    assert agent.get_reboot_required(T0) is False
    agent.get_reboot_required(T0 + 30)
    agent.get_reboot_required(T0 + agent.REBOOT_CHECK_INTERVAL)
    assert len(calls) == 2


def test_the_server_moves_the_time_onto_its_clock_and_cleans_the_rest():
    assert main.clean_reboot_required({"since": 1000.0, "packages": ["a", 5, "b" * 300]}, 30.0) \
        == {"since": 970.0, "packages": ["a", "b" * 100]}
    assert main.clean_reboot_required({"since": "soon"}, None) == {"since": None, "packages": []}
    assert main.clean_reboot_required(False, None) is False
    assert main.clean_reboot_required("yes", None) is None
    assert main.clean_reboot_required(None, None) is None


def test_a_report_carries_it_to_the_dashboard(c):
    payload = {"hostname": "griffin", "cpu_usage": 1, "memory": {"total": 1, "used": 1}, "disks": [],
               "sent_at": time.time() + 100, "reboot_required": {"since": time.time() + 100 - 3600, "packages": ["libc6"]}}
    assert c.post("/api/report", json=payload, headers={"X-Agent-Key": main.get_agent_auth_key()}).status_code == 200
    reboot = main.devices["griffin"]["reboot_required"]
    assert reboot["packages"] == ["libc6"] and abs(reboot["since"] - (time.time() - 3600)) < 5


def test_a_long_list_of_services_is_cut_short(c):
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        conn.executemany("INSERT INTO service_log (name, timestamp, online, latency) VALUES (?, ?, ?, ?)",
                         [(f"svc{n:02}", NOW - i * 30, int(i % (n + 2) != 0), 5)
                          for n in range(12) for i in range(1, 100)])
    lines = weekly.services(sqlite3.connect(main.DB_PATH), NOW - weekly.WEEK, NOW, [f"svc{n:02}" for n in range(12)])
    assert len(lines) == weekly.SERVICES_LISTED and lines[0].startswith("svc00: ")
    assert lines[-1] == "and 5 more below 100%"


def test_alerts_open_before_a_restart_wait_from_the_restart():
    engine = AlertEngine(started_at=T0 + 10 * HOUR)
    crit(engine)                                                        # opened long before
    assert engine.due_reminders(T0 + 10 * HOUR + 60, HOUR) == []
    assert len(engine.due_reminders(T0 + 11 * HOUR, HOUR)) == 1


def test_many_reminders_at_once_go_out_as_one(c):
    for n in range(5):
        alert = {"key": f"service:svc{n}", "kind": "service", "host": None, "severity": "crit",
                 "title": f"svc{n} is down", "message": "", "started": time.time() - 2 * HOUR}
        alerting.log_events(main.DB_PATH, [("fired", alert)], alert["started"])
        main.alert_engine.active[alert["key"]] = alert
    asyncio.run(main.send_reminders(time.time()))
    [(title, message, tone)] = c.sent
    assert title == "Still open: 5 critical alerts" and tone == "crit"
    assert "• svc0 is down (2 h)" in message
