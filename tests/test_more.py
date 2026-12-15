"""Speedtest Tracker, Navidrome, Explo, Authelia's metrics and the public status
page, read from stand-ins: secrets kept, who sees what, the alerts, and the
status page's link."""

import asyncio
import hashlib
import json
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import authelia
import main
import speedtest

PASSWORD = "first-password"
ST_TOKEN = "3|" + "s" * 40
ND_USER, ND_PASS = "dash", "nd-secret"
EX_USER, EX_PASS = "admin", "explo-secret"


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def result(i, down_mbps, hours_ago, status="completed", up_mbps=40.0):
    return {"id": i, "status": status, "ping": 12.5, "download": down_mbps * 1e6 / 8, "upload": up_mbps * 1e6 / 8,
            "healthy": True, "created_at": "2001-01-01 00:00:00",
            "data": {"timestamp": iso(hours_ago * 3600), "isp": "Fibre Co",
                     "server": {"name": "Lahore", "location": "Pakistan"},
                     "interface": {"externalIp": "81.2.69.142"}, **({"message": "No server"} if status == "failed" else {})}}


METRICS = """# HELP authelia_authn The number of 1FA authentications processed.
# TYPE authelia_authn counter
authelia_authn{banned="false",success="true"} %d
authelia_authn{banned="false",success="false"} %d
authelia_authn{banned="true",success="false"} 1
authelia_authn_second_factor{banned="false",success="true",type="totp"} 7
authelia_authn_second_factor{banned="false",success="false",type="totp"} 2
authelia_authn_passkey{success="true"} 3
authelia_request{code="200",method="GET"} 900
"""


class Fake:
    """Speedtest Tracker under /st, Navidrome under /nd, Explo under /ex,
    Authelia's metrics under /au."""

    def __init__(self):
        self.results = [result(i, 300 + i, 48 - i) for i in range(10)]
        self.max_page = 500
        self.plain_date_filter, self.st_asked = False, []      # Speedtest Tracker's API_MAX_RESULTS
        self.nd_playing = [{"id": "s1", "title": "Song", "artist": "Band", "album": "Record", "coverArt": "al-1",
                            "duration": 200, "username": "amna", "playerName": "Feishin", "minutesAgo": 0,
                            "positionMs": 61000, "state": "playing", "year": 2020}]
        self.nd_scan = {"scanning": False, "count": 8120, "folderCount": 300, "lastScan": iso(3600)}
        self.explo_auth = True
        self.explo_logins = 0
        self.ok, self.failed = 120, 4
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body, kind="application/json", headers=None):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", kind)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def subsonic(self, body):
                return self.reply(200, {"subsonic-response": {"status": "ok", "version": "1.16.1", **body}})

            def do_GET(self):
                path, _, query = self.path.partition("?")
                q = dict(urllib.parse.parse_qsl(query))
                if path == "/st/api/v1/results":
                    if self.headers.get("Authorization") != f"Bearer {ST_TOKEN}":
                        return self.reply(401, {"message": "Unauthenticated."})
                    assert q["sort"] == "-created_at"
                    size, number = int(q["page[size]"]), int(q.get("page[number]", 1))
                    fake.st_asked.append((size, "filter[start_at]" in q))
                    if size > fake.max_page:
                        return self.reply(422, {"message": "Validation failed."})
                    if fake.plain_date_filter and q.get("filter[start_at]", "").startswith(">="):
                        return self.reply(422, {"message": "Validation failed.", "data": {
                            "filter.start_at": ["The filter.start at field must be a valid date."]}})
                    newest = list(reversed(fake.results))
                    last = max(1, -(-len(newest) // size))
                    return self.reply(200, {"data": newest[(number - 1) * size:number * size],
                                            "meta": {"last_page": last}})
                if path.startswith("/nd/rest/"):
                    ok = (q.get("u") == ND_USER and q.get("t") == hashlib.md5((ND_PASS + q.get("s", "")).encode()).hexdigest()
                          and q.get("f") == "json")
                    if not ok:
                        return self.reply(200, {"subsonic-response": {"status": "failed", "error": {
                            "code": 40, "message": "Wrong username or password"}}})
                    method = path[len("/nd/rest/"):]
                    if method == "ping":
                        return self.subsonic({})
                    if method == "getNowPlaying":
                        return self.subsonic({"nowPlaying": {"entry": fake.nd_playing}})
                    if method == "getScanStatus":
                        return self.subsonic({"scanStatus": fake.nd_scan})
                    if method == "getAlbumList2":
                        albums = [{"id": f"al-{i}", "name": f"{q['type']} {i}", "artist": "Band", "coverArt": f"al-{i}",
                                   "songCount": 10, "year": 2020, "playCount": i, "created": iso(i * 86400)}
                                  for i in range(1, 4)]
                        return self.subsonic({"albumList2": {"album": albums}})
                    if method == "getCoverArt":
                        return self.reply(200, b"\x89PNGcover", "image/png")
                if path.startswith("/ex/api/"):
                    signed = "sid=signed" in (self.headers.get("Cookie") or "")
                    if path == "/ex/api/ui/auth/status":
                        if not fake.explo_auth:
                            return self.reply(200, {"authenticated": True, "auth_disabled": True})
                        return self.reply(200, {"authenticated": True, "auth_disabled": False}) if signed \
                            else self.reply(401, b"unauthorized", "text/plain")
                    if path == "/ex/api/ui/csrf":
                        return self.reply(200, {"csrf_token": "c" * 20}, headers={"Set-Cookie": "sid=anon; Path=/"})
                    if path.startswith("/ex/api/covers/"):
                        return self.reply(200, b"\xff\xd8cover", "image/jpeg")
                    if fake.explo_auth and not signed:
                        return self.reply(401, b"unauthorized", "text/plain")
                    if path == "/ex/api/ui/playlists":
                        if q["type"] == "weekly-exploration":
                            return self.reply(200, {"tracks": [
                                {"rank": 1, "title": "Found", "artist": "New Band", "release": "LP",
                                 "coverPath": "/api/covers/abc.jpg", "inLibrary": True},
                                {"rank": 2, "title": "Missed", "artist": "Other", "release": "EP", "inLibrary": False}]})
                        if q["type"] == "fresh-releases":      # older Explo releases lack it
                            return self.reply(400, b"unknown playlist type\n", "text/plain")
                        if q["type"] == "x1":
                            return self.reply(200, {"tracks": [{"rank": 1, "title": "Imported", "artist": "A"}]})
                        return self.reply(200, {"tracks": []})
                    if path == "/ex/api/ui/custom-playlists":
                        return self.reply(200, [{"id": "x1", "name": "Road trip", "source": "spotify",
                                                 "track_count": 1, "last_fetched": "2026-12-10T10:00:00Z"}])
                    if path == "/ex/api/ui/run/status":
                        return self.reply(200, {"running": False, "exit_code": 0})
                    if path == "/ex/api/ui/config":
                        raise AssertionError("the config holds Explo's secrets and must never be read")
                if path == "/au/metrics":
                    return self.reply(200, (METRICS % (fake.ok, fake.failed)).encode(), "text/plain; version=0.0.4")
                self.reply(404, {})

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                if self.path == "/ex/api/ui/login":
                    form = dict(urllib.parse.parse_qsl(body))
                    fake.explo_logins += 1
                    if form == {"username": EX_USER, "password": EX_PASS, "csrf_token": "c" * 20} \
                            and self.headers.get("X-CSRF-Token") == "c" * 20:
                        return self.reply(200, b"", "text/plain", {"Set-Cookie": "sid=signed; Path=/"})
                    return self.reply(401, b"invalid credentials", "text/plain")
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

    async def deliver(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", deliver)
    main.init_db()
    for status in (main.speedtest_status, main.navidrome_status, main.explo_status, main.authelia_status):
        status.reset()
    main.statuspage_cache.clear()
    engine = main.alert_engine
    for kept in (engine.active, engine.pending, engine.quiet_keys, engine.calm_since):
        kept.clear()
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def put(c, name, body):
    r = c.put(f"/api/settings/{name}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def setup_all(c, fake):
    put(c, "speedtest", {"enabled": True, "url": fake.url + "/st", "token": ST_TOKEN})
    put(c, "navidrome", {"enabled": True, "url": fake.url + "/nd", "username": ND_USER, "password": ND_PASS})
    put(c, "explo", {"enabled": True, "url": fake.url + "/ex", "username": EX_USER, "password": EX_PASS})
    put(c, "authelia", {"enabled": True, "url": fake.url + "/au"})


def test_secrets_never_come_back(c, fake):
    setup_all(c, fake)
    put(c, "navidrome", {"api_key": "nd-api-key-123"})
    dumped = json.dumps([c.get(f"/api/settings/{n}").json() for n in ("speedtest", "navidrome", "explo", "authelia")])
    for secret in (ST_TOKEN, ND_PASS, EX_PASS, "nd-api-key-123"):
        assert secret not in dumped
    assert c.get("/api/settings/navidrome").json()["has_api_key"] is True
    assert put(c, "navidrome", {"api_key": ""})["has_api_key"] is False
    for name in ("speedtest", "navidrome", "explo", "authelia", "statuspage"):
        assert c.get(f"/api/settings/{name}", headers=viewer(c)).status_code == 403


# --- Speedtest Tracker ---------------------------------------------------------------------

def test_speed_tests_with_their_medians_and_no_external_address(c, fake):
    setup_all(c, fake)
    data = c.get("/api/speedtest").json()
    assert len(data["results"]) == 10 and data["results"][-1]["down"] == 309e6
    assert data["results"][0]["at"] < data["results"][-1]["at"]                # oldest first, by Ookla's time
    assert data["summary"]["down"] == 304.5e6 and data["summary"]["ping"] == 12.5
    assert data["results"][-1]["server"] == "Lahore, Pakistan" and data["results"][-1]["isp"] == "Fibre Co"
    assert "81.2.69.142" not in json.dumps(data)


def test_a_slow_or_failed_test_alerts_until_one_is_fine(c, fake):
    setup_all(c, fake)
    fake.results.append(result(11, 90, 0.3))
    asyncio.run(main.poll_speedtest())
    alert = main.alert_engine.active["speedtest:latest"]
    assert alert["title"] == "Internet slow: 90 Mbps down" and "usual is 304 Mbps" in alert["message"]
    fake.results.append(result(12, 0, 0.2, status="failed"))
    asyncio.run(main.poll_speedtest())
    assert "speedtest:latest" in main.alert_engine.active          # still open, now for a failure
    fake.results.append(result(13, 310, 0.1))
    asyncio.run(main.poll_speedtest())
    assert "speedtest:latest" not in main.alert_engine.active
    assert speedtest.problem([result(1, 0, 0, "failed")] and [speedtest.parse_result(result(1, 0, 0, "failed"))],
                             50) == "failed"


# --- Navidrome ---------------------------------------------------------------------------

def test_navidrome_playing_scan_and_albums_for_admins(c, fake):
    setup_all(c, fake)
    data = c.get("/api/navidrome").json()
    assert data["scan"]["songs"] == 8120 and data["playing_count"] == 1
    [p] = data["playing"]
    assert (p["user"], p["player"], p["title"], p["position"]) == ("amna", "Feishin", "Song", 61.0)
    assert [a["name"] for a in data["lists"]["newest"]] == ["newest 1", "newest 2", "newest 3"]
    cover = c.get("/api/navidrome/covers/al-1")
    assert cover.status_code == 200 and cover.content == b"\x89PNGcover"
    assert c.get("/api/navidrome/covers/al-999").status_code == 404           # not one being shown
    seen = c.get("/api/navidrome", headers=viewer(c)).json()
    assert seen["scan"]["songs"] == 8120 and seen["playing"] is None and seen["lists"] is None
    assert "amna" not in json.dumps(seen)
    assert c.get("/api/navidrome/covers/al-1", headers=viewer(c)).status_code == 404


def test_navidrome_refusing_the_login_and_a_failed_scan(c, fake):
    put(c, "navidrome", {"enabled": True, "url": fake.url + "/nd", "username": ND_USER, "password": "wrong"})
    status = main.navidrome_status
    assert status.reading.refused and "Wrong username or password" in status.reading.error
    put(c, "navidrome", {"password": ND_PASS})
    fake.nd_scan = {**fake.nd_scan, "error": "permission denied: /music/x"}
    asyncio.run(main.poll_navidrome())
    assert main.alert_engine.active["navidrome:scan"]["title"] == "Navidrome's library scan failed"


# --- Explo -------------------------------------------------------------------------------

def test_explo_signs_in_once_and_never_reads_its_config(c, fake):
    setup_all(c, fake)
    data = c.get("/api/explo").json()
    assert [p["name"] for p in data["playlists"]] == ["Weekly Exploration", "Road trip"]
    found, missed = data["playlists"][0]["tracks"]
    assert (found["title"], found["in_library"], found["cover"]) == ("Found", True, "abc.jpg")
    assert missed["in_library"] is False and data["run"] == {"running": False, "exit_code": 0}
    assert data["counts"][0] == {"name": "Weekly Exploration", "tracks": 2, "in_library": 1}
    asyncio.run(main.poll_explo())
    assert fake.explo_logins == 1                       # the session is kept
    assert c.get("/api/explo/covers/abc.jpg").content == b"\xff\xd8cover"
    assert c.get("/api/explo/covers/other.jpg").status_code == 404
    seen = c.get("/api/explo", headers=viewer(c)).json()
    assert seen["playlists"] is None and seen["counts"][0]["tracks"] == 2


def test_explo_without_a_login_needs_none(c, fake):
    fake.explo_auth = False
    put(c, "explo", {"enabled": True, "url": fake.url + "/ex"})
    assert len(c.get("/api/explo").json()["playlists"]) == 2 and fake.explo_logins == 0


# --- Authelia ----------------------------------------------------------------------------

def test_authelia_counts_each_minutes_rise_through_a_restart(c, fake):
    setup_all(c, fake)
    fake.ok, fake.failed = 125, 6
    asyncio.run(main.poll_authelia())
    fake.ok, fake.failed = 2, 1                         # Authelia restarted: counters from zero
    asyncio.run(main.poll_authelia())
    data = c.get("/api/authelia").json()
    assert data["totals"]["ok"] == 5 + 2 and data["totals"]["failed"] == 2 + 1
    assert data["totals"]["ok_2fa"] == 7 and data["totals"]["ok_passkey"] == 3   # the restart counts them anew
    assert c.get("/api/authelia", headers=viewer(c)).status_code == 403


def test_a_burst_of_failed_sign_ins_alerts(c, fake):
    setup_all(c, fake)
    fake.failed += 12
    asyncio.run(main.poll_authelia())
    assert main.alert_engine.active["authelia:burst"]["title"] == "Authelia: 12 failed sign-ins in 15 minutes"


def test_metrics_that_are_not_authelias_are_refused():
    with pytest.raises(Exception) as e:
        authelia.parse_metrics("node_cpu_seconds_total 5\n")
    assert "telemetry.metrics" in str(e.value)
    assert authelia.increase(None, dict.fromkeys(authelia.COLUMNS, 9))["ok"] == 0


# --- The public status page --------------------------------------------------------------

def test_the_status_page_needs_its_link_and_shows_only_what_was_picked(c, monkeypatch):
    monkeypatch.setattr(main, "services_list", [
        {"name": "Jellyfin", "url": "http://192.168.0.10:8096", "online": True, "latency": 4},
        {"name": "Immich", "url": "http://192.168.0.10:2283", "online": False, "latency": None},
        {"name": "Secret admin", "url": "http://10.0.0.1", "online": True}])
    anon = TestClient(main.app)
    assert anon.get("/api/public/status").status_code == 404
    settings = put(c, "statuspage", {"enabled": True, "title": "Family", "services": ["Jellyfin", "Immich"]})
    token = settings["token"]
    assert len(token) >= 30 and settings["available"] == ["Jellyfin", "Immich", "Secret admin"]
    assert anon.get("/api/public/status", headers={"X-Status-Token": "wrong"}).status_code == 404
    page = anon.get("/api/public/status", headers={"X-Status-Token": token}).json()
    assert page["title"] == "Family" and [(s["name"], s["up"]) for s in page["services"]] == [
        ("Jellyfin", True), ("Immich", False)]
    assert page["all_up"] is False and "192.168" not in json.dumps(page) and "Secret" not in json.dumps(page)
    old = token
    token = c.post("/api/settings/statuspage/new-link").json()["token"]
    assert token != old
    assert anon.get("/api/public/status", headers={"X-Status-Token": old}).status_code == 404
    put(c, "statuspage", {"enabled": False})
    assert anon.get("/api/public/status", headers={"X-Status-Token": token}).status_code == 404
    assert c.put("/api/settings/statuspage", json={"services": ["Nope"]}).status_code == 400
    assert "Family" not in json.dumps(c.get("/api/audit").json())                 # the link is not logged


def test_speedtest_pages_down_when_its_page_limit_is_lower(c, fake, monkeypatch):
    """Older Speedtest Tracker, or API_MAX_RESULTS set low: 422 for a big
    page, so smaller pages are read, as many as 30 days take."""
    monkeypatch.setattr(speedtest, "_page_size", {})
    fake.max_page = 25
    fake.results = [result(i, 300 + i, 48 - i * 0.1) for i in range(60)]
    data = speedtest.fetch(fake.url + "/st", ST_TOKEN, time.time())
    assert len(data["results"]) == 60 and len({r["id"] for r in data["results"]}) == 60
    assert speedtest._page_size[fake.url + "/st"] == (25, True)


def test_speedtest_without_the_date_filter_when_its_version_refuses_it(c, fake, monkeypatch):
    """Versions that check filter[start_at] as a plain date answer ">=<date>"
    with 422 at any page size: read without it, stopping 30 days back."""
    monkeypatch.setattr(speedtest, "_page_size", {})
    fake.plain_date_filter = True
    fake.results = [result(i, 300, 24 * 40 - i * 12) for i in range(80)]     # 40 days, twice a day
    data = speedtest.fetch(fake.url + "/st", ST_TOKEN, time.time())
    assert len(data["results"]) in (59, 60)                                     # only the last 30 days
    assert speedtest._page_size[fake.url + "/st"] == (500, False)
    asked = len(fake.st_asked)
    speedtest.fetch(fake.url + "/st", ST_TOKEN, time.time())
    assert fake.st_asked[asked] == (500, False)                                 # straight to what worked


def test_a_refusal_says_what_the_app_said(fake, monkeypatch):
    import apiclient
    fake.plain_date_filter = True
    with pytest.raises(apiclient.ApiError) as e:
        apiclient.call("Speedtest Tracker", fake.url + "/st",
                       "/api/v1/results?sort=-created_at&page%5Bsize%5D=25&filter%5Bstart_at%5D=%3E%3D2026-01-01",
                       {"Authorization": f"Bearer {ST_TOKEN}"})
    assert e.value.status == 422
    assert "Validation failed. filter.start_at: The filter.start at field must be a valid date." in str(e.value)
