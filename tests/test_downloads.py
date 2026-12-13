"""Downloads: the Arr apps' health and queues and qBittorrent, read from
stand-ins; settings that keep secrets; who sees titles; the alerts."""

import asyncio
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import downloads
import main

PASSWORD = "first-password"
SONARR_KEY = "a" * 32
BAZARR_KEY = "b" * 32


class Fake:
    """A stand-in for Sonarr, Bazarr and qBittorrent on one free port: the
    Arr API under /sonarr, Bazarr's under /bazarr, qBittorrent's at /."""

    def __init__(self):
        now = int(time.time())
        self.health = [
            {"source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable due to failures: NZBgeek",
             "wikiUrl": "https://wiki.servarr.com/sonarr/system#indexers-are-unavailable-due-to-failures"},
            {"source": "UpdateCheck", "type": "notice", "message": "New update is available"},
            {"source": "RootFolderCheck", "type": "ok", "message": ""},
        ]
        self.queue = [
            {"id": 11, "title": "Show.S01E01.1080p", "status": "completed", "trackedDownloadStatus": "warning",
             "trackedDownloadState": "importBlocked",
             "statusMessages": [{"title": "Show.S01E01.1080p", "messages": ["No files found are eligible for import"]}]},
            {"id": 12, "title": "Show.S01E02.1080p", "status": "downloading", "trackedDownloadStatus": "ok",
             "trackedDownloadState": "downloading", "statusMessages": []},
        ]
        self.torrents = [
            {"hash": "h1", "name": "Show.S01E02.1080p", "state": "downloading", "progress": 0.42, "size": 2_000_000_000,
             "dlspeed": 5_000_000, "eta": 300, "added_on": now - 600, "last_activity": now, "category": "tv"},
            {"hash": "h2", "name": "Old.Movie.2001", "state": "stalledDL", "progress": 0.13, "size": 8_000_000_000,
             "dlspeed": 0, "eta": 8640000, "added_on": now - 3 * 86400, "last_activity": now - 9 * 3600, "category": "movies"},
            {"hash": "h3", "name": "Seeding.Thing", "state": "stalledUP", "progress": 1, "size": 1, "dlspeed": 0,
             "eta": 8640000, "added_on": now - 86400, "last_activity": now - 100},
            {"hash": "h4", "name": "Broken.Thing", "state": "missingFiles", "progress": 0.5, "size": 1, "dlspeed": 0,
             "eta": 8640000, "added_on": now - 86400, "last_activity": now - 100},
        ]
        self.connection = "connected"
        self.qbit_user, self.qbit_password, self.logins = "admin", "qbit-pass", 0
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body, kind="application/json", headers=()):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                for k, v in headers:
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fake.requests.append(self.path)
                path = self.path.split("?")[0]
                if path.startswith("/sonarr/"):
                    if self.headers.get("X-Api-Key") != SONARR_KEY:
                        return self.reply(401, {})
                    route = path[len("/sonarr"):]
                    if route == "/api/v3/system/status":
                        return self.reply(200, {"appName": "Sonarr", "version": "4.0.15.2941"})
                    if route == "/api/v3/health":
                        return self.reply(200, fake.health)
                    if route == "/api/v3/queue":
                        return self.reply(200, {"page": 1, "pageSize": 200, "totalRecords": len(fake.queue),
                                                "records": fake.queue})
                if path.startswith("/bazarr/"):
                    if self.headers.get("X-Api-Key") != BAZARR_KEY:
                        return self.reply(401, {})
                    route = path[len("/bazarr"):]
                    if route == "/api/system/status":
                        return self.reply(200, {"data": {"bazarr_version": "1.5.3"}})
                    if route == "/api/system/health":
                        return self.reply(200, {"data": [{"object": "/tv", "issue": "path is not writable"}]})
                if path.startswith("/api/v2/"):
                    if self.headers.get("Cookie") != "SID=good-session":
                        return self.reply(403, b"Forbidden", "text/plain")
                    if path == "/api/v2/app/version":
                        return self.reply(200, b"v5.3.1", "text/plain")
                    if path == "/api/v2/transfer/info":
                        return self.reply(200, {"dl_info_speed": 5_000_000, "up_info_speed": 120_000,
                                                "connection_status": fake.connection})
                    if path == "/api/v2/torrents/info":
                        return self.reply(200, fake.torrents)
                self.reply(404, {})

            def do_POST(self):
                fake.requests.append(self.path)
                form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                if self.path == "/api/v2/auth/login":
                    fake.logins += 1
                    if form.get("username") == [fake.qbit_user] and form.get("password") == [fake.qbit_password]:
                        return self.reply(200, b"Ok.", "text/plain", [("Set-Cookie", "SID=good-session; HttpOnly; path=/")])
                    return self.reply(200, b"Fails.", "text/plain")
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
    main.init_db()
    main.downloads_status.reset()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    main.alert_engine.quiet_keys.clear()
    main.alert_engine.calm_since.clear()

    async def no_delivery(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", no_delivery)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def configure(c, fake, **extra):
    body = {"apps": [{"kind": "sonarr", "name": "Sonarr", "url": fake.url + "/sonarr", "key": SONARR_KEY},
                     {"kind": "bazarr", "name": "", "url": fake.url + "/bazarr/", "key": BAZARR_KEY}],
            "qbit": {"enabled": True, "url": fake.url, "username": "admin", "password": "qbit-pass"}, **extra}
    r = c.put("/api/settings/downloads", json=body)
    assert r.status_code == 200, r.text
    return r.json()


# --- Settings --------------------------------------------------------------------------

def test_keys_and_passwords_never_come_back(c, fake):
    saved = configure(c, fake)
    assert saved["apps"] == [
        {"id": "sonarr", "kind": "sonarr", "name": "Sonarr", "url": fake.url + "/sonarr", "enabled": True, "has_key": True},
        {"id": "bazarr", "kind": "bazarr", "name": "Bazarr", "url": fake.url + "/bazarr", "enabled": True, "has_key": True}]
    assert saved["qbit"] == {"enabled": True, "url": fake.url, "username": "admin", "has_password": True, "has_key": False}
    everything = json.dumps([c.get("/api/settings/downloads").json(), c.get("/api/downloads").json()])
    for secret in (SONARR_KEY, BAZARR_KEY, "qbit-pass"):
        assert secret not in everything
    # Sending the list back without keys keeps them; a renamed app keeps its id.
    apps = [{**a, "name": "TV"} if a["id"] == "sonarr" else a for a in saved["apps"]]
    again = c.put("/api/settings/downloads", json={"apps": apps, "qbit": {"url": fake.url}}).json()
    assert [(a["id"], a["name"], a["has_key"]) for a in again["apps"]] == [("sonarr", "TV", True), ("bazarr", "Bazarr", True)]
    assert again["qbit"]["has_password"] is True
    assert main.downloads_status.apps["sonarr"].ok is True


def test_settings_are_checked_and_admin_only(c):
    for bad in ({"apps": [{"kind": "plex", "url": "http://x"}]}, {"apps": [{"kind": "sonarr", "url": "sonarr.lan"}]},
                {"apps": [{"kind": "sonarr", "url": "http://u:p@sonarr.lan"}]}, {"apps": [{"kind": "sonarr", "key": "a b"}]},
                {"titles": "strangers"}, {"stalled_hours": 0}, {"qbit": {"enabled": "yes"}}, {"apps": "sonarr"}):
        assert c.put("/api/settings/downloads", json=bad).status_code == 400, bad
    v = viewer(c)
    assert c.get("/api/settings/downloads", headers=v).status_code == 403
    assert c.put("/api/settings/downloads", json={"titles": "everyone"}, headers=v).status_code == 403
    assert c.post("/api/downloads/test", json={"qbit": {}}, headers=v).status_code == 403


def test_the_connection_tests(c, fake):
    r = c.post("/api/downloads/test", json={"app": {"kind": "sonarr", "url": fake.url + "/sonarr", "key": SONARR_KEY}})
    assert r.json() == {"ok": True, "version": "4.0.15.2941", "warnings": 1, "queue": 2}
    r = c.post("/api/downloads/test", json={"app": {"kind": "sonarr", "url": fake.url + "/sonarr", "key": "c" * 32}})
    assert r.status_code == 502 and "refused" in r.json()["detail"]
    r = c.post("/api/downloads/test", json={"qbit": {"url": fake.url, "username": "admin", "password": "qbit-pass"}})
    assert r.json() == {"ok": True, "version": "v5.3.1", "connection": "connected", "torrents": 4}
    r = c.post("/api/downloads/test", json={"qbit": {"url": fake.url, "username": "admin", "password": "nope"}})
    assert r.status_code == 502 and "refused the user name or password" in r.json()["detail"]


# --- Reading ---------------------------------------------------------------------------

def test_health_queues_and_downloads(c, fake):
    configure(c, fake)
    data = c.get("/api/downloads").json()
    sonarr, bazarr = data["apps"]
    assert sonarr["version"] == "4.0.15.2941" and sonarr["status"]["ok"] is True
    assert [(h["type"], h["source"]) for h in sonarr["health"]] == [("warning", "IndexerStatusCheck"), ("notice", "UpdateCheck")]
    assert sonarr["health"][0]["wiki"].startswith("https://wiki.servarr.com/")
    assert sonarr["queue"] == {"total": 2, "problem_count": 1, "problems": [
        {"id": "11", "title": "Show.S01E01.1080p", "state": "importBlocked",
         "message": "No files found are eligible for import"}]}
    assert bazarr["name"] == "Bazarr" and bazarr["version"] == "1.5.3" and bazarr["queue"] is None
    assert bazarr["health"] == [{"source": "/tv", "type": "warning", "message": "path is not writable", "wiki": ""}]

    q = data["qbit"]
    assert q["version"] == "v5.3.1" and q["connection"] == "connected" and q["dl_speed"] == 5_000_000
    assert q["counts"]["downloading"] == 1 and q["counts"]["stalled"] == 1 and q["counts"]["seeding"] == 1
    assert [t["name"] for t in q["torrents"]] == ["Broken.Thing", "Old.Movie.2001", "Show.S01E02.1080p"]
    stalled = q["torrents"][1]
    assert 9 * 3600 - 60 < stalled["stalled_for"] < 9 * 3600 + 60      # from qBittorrent's last activity
    assert q["torrents"][2]["stalled_for"] is None
    assert fake.logins == 1
    asyncio.run(main.poll_downloads())
    assert fake.logins == 1                                              # the session is kept


def test_a_lost_qbittorrent_session_logs_in_again(c, fake):
    configure(c, fake)
    main.downloads_status.session.cookie = "SID=expired"
    asyncio.run(main.poll_downloads())
    assert main.downloads_status.qbit.ok is True and fake.logins == 2


def test_titles_are_for_admins_unless_shared(c, fake):
    configure(c, fake)
    v = viewer(c)
    seen = c.get("/api/downloads", headers=v).json()
    assert seen["titles"] is False and seen["qbit"]["torrents"] is None
    assert seen["apps"][0]["queue"] == {"total": 2, "problem_count": 1, "problems": None}
    assert seen["qbit"]["counts"]["stalled"] == 1                        # the figures stay
    assert "Old.Movie" not in json.dumps(seen) and "Show.S01" not in json.dumps(seen)
    c.put("/api/settings/downloads", json={"titles": "everyone"})
    assert c.get("/api/downloads", headers=v).json()["qbit"]["torrents"]


# --- Alerts ----------------------------------------------------------------------------

def run(status, apps, now, hours=6, engine=None):
    engine = engine or alerting.AlertEngine(started_at=0)
    return engine, engine.check_downloads(now, status, apps, hours)


def health(events):
    return [(k, a) for k, a in events if a["key"].endswith(":health")]


def test_health_warnings_alert_once_per_app_after_fifteen_minutes(c, fake):
    configure(c, fake)
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    t0 = status.health_since["sonarr:IndexerStatusCheck"]
    engine, events = run(status, apps, t0 + 60)
    assert health(events) == []
    engine, events = run(status, apps, t0 + downloads.HEALTH_AFTER, engine=engine)
    titles = sorted(a["title"] for kind, a in health(events))
    assert titles == ["Bazarr: path is not writable", "Sonarr: Indexers unavailable due to failures: NZBgeek"]
    assert all(a["kind"] == "downloads" and a["severity"] == "warn" for k, a in health(events))

    # A second warning joins Sonarr's alert rather than adding one.
    fake.health.append({"source": "DownloadClientCheck", "type": "error", "message": "qBittorrent is unavailable"})
    asyncio.run(main.poll_downloads())
    engine, events = run(status, apps, time.time() + downloads.HEALTH_AFTER, engine=engine)
    assert health(events) == []

    # Gone for a moment and back: nothing is sent either way.
    fake.health = [h for h in fake.health if h["type"] != "warning" and h["type"] != "error"]
    asyncio.run(main.poll_downloads())
    later = time.time() + downloads.HEALTH_AFTER
    engine, events = run(status, apps, later, engine=engine)
    assert health(events) == [] and "arr:sonarr:health" in engine.active
    # Gone for half an hour: it ends.
    engine, events = run(status, apps, later + downloads.CLEAR_AFTER, engine=engine)
    assert [(k, a["resolved_title"]) for k, a in health(events)
            if a["key"] == "arr:sonarr:health"] == [("resolved", "Sonarr is healthy again")]


def test_several_warnings_make_one_alert_and_old_alerts_close_quietly(c, fake):
    fake.health.append({"source": "DownloadClientCheck", "type": "error", "message": "qBittorrent is unavailable"})
    configure(c, fake)
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    engine = alerting.AlertEngine(started_at=0)
    engine.restore([{"key": "arr:sonarr:health:IndexerStatusCheck", "kind": "downloads", "severity": "warn",
                     "title": "Sonarr: old", "started": 1}])
    engine, events = run(status, apps, time.time() + downloads.HEALTH_AFTER, engine=engine)
    assert ("dropped", "arr:sonarr:health:IndexerStatusCheck") in [(k, a["key"]) for k, a in events]
    [sonarr] = [a for k, a in health(events) if a["key"] == "arr:sonarr:health"]
    assert sonarr["title"] == "Sonarr: 2 health warnings" and sonarr["severity"] == "crit"
    assert "Indexers unavailable" in sonarr["message"] and "qBittorrent is unavailable" in sonarr["message"]


def test_arr_alerts_can_be_quiet_or_off(c, fake, monkeypatch):
    sent = []

    async def record(title, message, tone):
        sent.append(title)
    monkeypatch.setattr(main, "deliver", record)
    monkeypatch.setattr(downloads, "HEALTH_AFTER", 0)
    assert c.put("/api/settings/downloads", json={"arr_alert": "loud"}).status_code == 400
    saved = configure(c, fake, arr_alert="quiet")
    assert saved["arr_alert"] == "quiet"
    assert "arr:sonarr:health" in main.alert_engine.active
    assert not [t for t in sent if t.startswith(("Sonarr", "Bazarr"))]

    c.put("/api/settings/downloads", json={"arr_alert": "off"})
    assert not [k for k in main.alert_engine.active if k.endswith((":health", ":queue"))]
    assert not [t for t in sent if t.startswith(("Sonarr", "Bazarr"))]

    c.put("/api/settings/downloads", json={"arr_alert": "notify"})
    assert "Sonarr: Indexers unavailable due to failures: NZBgeek" in sent


def test_a_blocked_import_alerts_after_an_hour(c, fake):
    configure(c, fake)
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    t0 = status.problem_since["sonarr:11"]
    engine, events = run(status, apps, t0 + downloads.PROBLEM_AFTER - 1)
    assert not [a for k, a in events if "attention" in a["title"]]
    engine, events = run(status, apps, t0 + downloads.PROBLEM_AFTER, engine=engine)
    [alert] = [a for k, a in events if "attention" in a["title"]]
    assert alert["title"] == "Sonarr: 1 download needs attention"
    assert alert["message"].startswith("Show.S01E01.1080p: No files found are eligible for import")


def test_qbittorrent_stalled_errored_and_offline(c, fake):
    configure(c, fake)
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    now = time.time()
    engine, events = run(status, apps, now, hours=12)
    assert not [a for k, a in events if a["key"] == "qbit:stalled"]       # 9 h is under 12
    engine, events = run(status, apps, now, hours=6)
    [stalled] = [a for k, a in events if a["key"] == "qbit:stalled"]
    assert stalled["title"] == "qBittorrent: 1 download stalled" and "Old.Movie.2001 (13%, 9 h" in stalled["message"]
    engine, events = run(status, apps, status.errored_since + downloads.ERRORED_AFTER, engine=engine)
    [errored] = [a for k, a in events if a["key"] == "qbit:errored"]
    assert errored["title"] == "qBittorrent: 1 torrent in error" and "Broken.Thing (missingFiles)" in errored["message"]

    fake.connection = "disconnected"
    asyncio.run(main.poll_downloads())
    t0 = status.offline_since
    engine, events = run(status, apps, t0 + downloads.OFFLINE_AFTER, engine=engine)
    assert [a["title"] for k, a in events if k == "fired"] == ["qBittorrent has no connection"]


def test_a_refused_key_alerts_and_switching_off_drops_alerts(c, fake):
    configure(c, fake)
    fake.qbit_password = "changed"
    main.downloads_status.session.cookie = ""
    asyncio.run(main.poll_downloads())
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    assert status.qbit.refused is True
    engine, events = run(status, apps, status.qbit.failing_since + downloads.REFUSED_AFTER)
    assert "qBittorrent refuses the dashboard" in [a["title"] for k, a in events]
    c.put("/api/settings/downloads", json={"apps": [], "qbit": {"enabled": False}})
    engine, events = run(status, [], time.time(), engine=engine)
    assert engine.active == {}


def test_a_torrent_that_flaps_keeps_its_stall_time(c, fake):
    configure(c, fake)
    old = fake.torrents[1]
    # For a moment it is "downloading" and uploads a piece, without getting anything.
    old["state"] = "downloading"
    asyncio.run(main.poll_downloads())
    old["state"], old["last_activity"] = "stalledDL", int(time.time())
    asyncio.run(main.poll_downloads())
    [t] = [t for t in c.get("/api/downloads").json()["qbit"]["torrents"] if t["name"] == "Old.Movie.2001"]
    assert t["stalled_for"] > 9 * 3600 - 60
    # Real progress starts the clock again.
    old["progress"] = 0.2
    asyncio.run(main.poll_downloads())
    [t] = [t for t in c.get("/api/downloads").json()["qbit"]["torrents"] if t["name"] == "Old.Movie.2001"]
    assert t["stalled_for"] < 60


def stalled_events(events):
    return [(k, a) for k, a in events if a["key"] == "qbit:stalled"]


def test_the_stalled_alert_ends_after_half_an_hour_without_stalls(c, fake):
    configure(c, fake)
    status, apps = main.downloads_status, downloads.read_settings(main.DB_PATH)["apps"]
    now = time.time()
    engine, events = run(status, apps, now)
    assert [a["key"] for k, a in events if k == "fired" and a["key"] == "qbit:stalled"]
    fake.torrents[1]["state"] = "downloading"
    asyncio.run(main.poll_downloads())
    engine, events = run(status, apps, now + 60, engine=engine)
    assert not stalled_events(events) and "qbit:stalled" in engine.active  # a moment is not enough
    fake.torrents[1]["state"] = "stalledDL"
    asyncio.run(main.poll_downloads())
    engine, events = run(status, apps, now + 120, engine=engine)
    assert not stalled_events(events) and "qbit:stalled" in engine.active  # back: nothing sent either way
    fake.torrents[1]["state"] = "downloading"
    asyncio.run(main.poll_downloads())
    run(status, apps, now + 180, engine=engine)
    engine, events = run(status, apps, now + 180 + downloads.CLEAR_AFTER, engine=engine)
    assert [(k, a["resolved_title"]) for k, a in stalled_events(events)] == [
        ("resolved", "qBittorrent: no stalled downloads")]


def test_stalled_downloads_can_be_quiet_or_off(c, fake, monkeypatch):
    sent = []

    async def record(title, message, tone):
        sent.append(title)
    monkeypatch.setattr(main, "deliver", record)
    assert c.put("/api/settings/downloads", json={"stalled_alert": "loud"}).status_code == 400

    saved = configure(c, fake, stalled_alert="quiet")
    assert saved["stalled_alert"] == "quiet"
    assert "qbit:stalled" in main.alert_engine.active                     # on the Alerts page
    assert not [t for t in sent if "stalled" in t]                          # but not sent
    assert "qBittorrent: 1 download stalled" in [a["title"] for a in c.get("/api/alerts").json()["active"]]

    c.put("/api/settings/downloads", json={"stalled_alert": "off"})
    assert "qbit:stalled" not in main.alert_engine.active
    assert not [t for t in sent if "stalled" in t]                          # dropped, not news

    c.put("/api/settings/downloads", json={"stalled_alert": "notify"})
    assert "qbit:stalled" in main.alert_engine.active
    assert sent.count("qBittorrent: 1 download stalled") == 1

