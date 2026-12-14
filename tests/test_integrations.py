"""NetAlertX, the OpenWrt router, Seerr and Tdarr, read from stand-ins:
settings that keep secrets, who sees names, the alerts and the notes."""

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import main
import netalertx
import router
import seerr
import tdarr

PASSWORD = "first-password"
NAX_TOKEN = "t" * 40
SEERR_KEY = "s" * 44
TDARR_KEY = "tapi_" + "k" * 20
ROUTER_PASSWORD = "router-pass"
SID = "f" * 32


def iso(seconds_ago: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def device(mac, name, ip, present=1, new=0, alert_down=0, archived=0, vendor="", first="2026-12-01 10:00:00"):
    return {"devMac": mac, "devName": name, "devVendor": vendor, "devLastIP": ip, "devType": "Phone",
            "devFirstConnection": first, "devLastConnection": "2026-12-14 09:00:00",
            "devPresentLastScan": present, "devIsNew": new, "devFavorite": 0, "devAlertDown": alert_down,
            "devIsArchived": archived, "devIsSleeping": 0, "devStatus": "On-line" if present else "Off-line"}


def request(rid, kind, tmdb, status, media_status, by="dana", age=0, updated=None):
    return {"id": rid, "type": kind, "status": status, "is4k": False, "createdAt": iso(age),
            "updatedAt": iso(updated if updated is not None else age),
            "media": {"mediaType": kind, "tmdbId": tmdb, "status": media_status, "status4k": 1},
            "requestedBy": {"displayName": by}, "seasons": [{"seasonNumber": 1}] if kind == "tv" else []}


class Fake:
    """NetAlertX's API server under /nax, a router's ubus under /owrt, Seerr
    under /seerr and Tdarr under /tdarr, on one free port."""

    def __init__(self):
        self.devices = [device("00:11:22:00:00:01", "NAS", "192.168.1.10", alert_down=1),
                        device("00:11:22:00:00:02", "Phone", "192.168.1.20", present=0),
                        device("00:11:22:00:00:03", "(unknown)", "192.168.1.30", vendor="Espressif"),
                        device("00:11:22:00:00:04", "Old TV", "192.168.1.40", present=0, archived=1)]
        self.wan_up, self.wan_ip, self.uptime = True, "81.2.69.142", 86400
        self.rx = 1_000_000
        self.acl = {"system": {"board", "info"}, "network.interface": {"dump"}, "network.device": {"status"}}
        self.logins = 0
        self.sessions = set()
        self.requests = {
            "pending": [request(1, "movie", 603, 1, 2, age=2 * 3600)],
            "processing": [request(2, "tv", 1399, 2, 3, age=10 * 86400, updated=5 * 86400),
                           request(3, "movie", 550, 2, 3, age=3600)],
            "failed": [],
        }
        self.tdarr = {"table1Count": 12, "table2Count": 300, "table3Count": 2, "table4Count": 0,
                      "table5Count": 280, "table6Count": 0, "sizeDiff": 42.5, "totalFileCount": 400}
        self.nodes = {"n1": {"nodeName": "norbert1", "nodePaused": False, "workers": {
            "w1": {"file": "/media/tv/Show/Show.S01E01.mkv", "percentage": 41.234, "ETA": "0:12:00", "fps": 88,
                   "status": "Processing", "workerType": "transcodegpu"}}}}
        self.failed_files = ["/media/movies/Broken (2001)/Broken.mkv", "/media/tv/Bad/Bad.S02E03.mkv"]
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(data)

            def body(self):
                return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"null")

            def do_GET(self):
                path, _, query = self.path.partition("?")
                if path == "/nax/devices":
                    if self.headers.get("Authorization") != f"Bearer {NAX_TOKEN}":
                        return self.reply(403, {"success": False, "error": "Forbidden"})
                    return self.reply(200, {"success": True, "devices": fake.devices})
                if path.startswith("/seerr/"):
                    if self.headers.get("X-Api-Key") != SEERR_KEY:
                        return self.reply(401, {})
                    route = path[len("/seerr"):]
                    if route == "/api/v1/status":
                        return self.reply(200, {"version": "2.7.3", "commitTag": "local"})
                    if route == "/api/v1/request/count":
                        return self.reply(200, {"total": 9, "movie": 6, "tv": 3, "pending": 1, "approved": 2,
                                                "declined": 0, "processing": 2, "available": 6, "completed": 6})
                    if route == "/api/v1/request":
                        args = dict(p.split("=") for p in query.split("&"))
                        found = fake.requests[args["filter"]]
                        return self.reply(200, {"pageInfo": {"pages": 1, "pageSize": 20, "results": len(found),
                                                             "page": 1}, "results": found})
                    if route == "/api/v1/movie/603":
                        return self.reply(200, {"title": "The Matrix", "releaseDate": "1999-03-30"})
                    if route == "/api/v1/movie/550":
                        return self.reply(200, {"title": "Fight Club", "releaseDate": "1999-10-15"})
                    if route == "/api/v1/tv/1399":
                        return self.reply(200, {"name": "Game Show", "firstAirDate": "2011-04-17"})
                if path == "/tdarr/api/v2/get-nodes":
                    if self.headers.get("X-Api-Key") != TDARR_KEY:
                        return self.reply(401, {})
                    return self.reply(200, fake.nodes)
                self.reply(404, {})

            def do_POST(self):
                path = self.path
                body = self.body()
                if path == "/owrt/ubus":
                    sid, obj, method, args = body["params"]
                    if obj == "session" and method == "login":
                        fake.logins += 1
                        if args == {"username": "dashboard", "password": ROUTER_PASSWORD}:
                            new = f"{fake.logins:032x}"
                            fake.sessions.add(new)
                            return self.reply(200, {"jsonrpc": "2.0", "id": 1, "result": [0, {
                                "ubus_rpc_session": new, "timeout": 300}]})
                        return self.reply(200, {"jsonrpc": "2.0", "id": 1, "result": [6]})
                    if sid not in fake.sessions:
                        return self.reply(200, {"jsonrpc": "2.0", "id": 1,
                                                "error": {"code": -32002, "message": "Access denied"}})
                    if method not in fake.acl.get(obj, ()):
                        return self.reply(200, {"jsonrpc": "2.0", "id": 1, "result": [6]})
                    data = {
                        ("system", "board"): {"model": "GL.iNet GL-MT6000", "hostname": "gate",
                                              "release": {"description": "OpenWrt 24.10.0"}},
                        ("system", "info"): {"uptime": fake.uptime, "load": [32768, 16384, 8192],
                                             "memory": {"total": 1_000_000_000, "free": 500_000_000,
                                                        "available": 700_000_000}},
                        ("network.interface", "dump"): {"interface": [
                            {"interface": "lan", "up": True, "proto": "static", "l3_device": "br-lan",
                             "ipv4-address": [{"address": "192.168.1.1", "mask": 24}]},
                            {"interface": "wan", "up": fake.wan_up, "uptime": 3600, "proto": "dhcp",
                             "l3_device": "eth1",
                             "ipv4-address": [{"address": fake.wan_ip, "mask": 24}] if fake.wan_up else [],
                             "ipv6-address": [{"address": "fe80::1", "mask": 64}]}]},
                        ("network.device", "status"): {"statistics": {"rx_bytes": fake.rx, "tx_bytes": 500_000}},
                    }[(obj, method)]
                    return self.reply(200, {"jsonrpc": "2.0", "id": 1, "result": [0, data]})
                if path.startswith("/tdarr/"):
                    if self.headers.get("X-Api-Key") != TDARR_KEY:
                        return self.reply(401, {})
                    if path == "/tdarr/api/v2/cruddb":
                        return self.reply(200, fake.tdarr)
                    if path == "/tdarr/api/v2/client/status-tables":
                        assert body["data"]["opts"]["table"] == "table3"
                        return self.reply(200, {"array": [{"file": f} for f in fake.failed_files],
                                                "totalCount": len(fake.failed_files)})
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
def notes(monkeypatch):
    sent = []

    async def deliver(title, message, tone):
        if tone == "info":                    # notes; alerts are tested on the engine
            sent.append((title, message, tone))
    monkeypatch.setattr(main, "deliver", deliver)
    return sent


@pytest.fixture
def c(tmp_path, monkeypatch, notes):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    for status in (main.netalertx_status, main.router_status, main.seerr_status, main.tdarr_status):
        status.reset()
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
    put(c, "netalertx", {"enabled": True, "url": fake.url + "/nax", "token": NAX_TOKEN})
    put(c, "router", {"enabled": True, "url": fake.url + "/owrt", "username": "dashboard",
                      "password": ROUTER_PASSWORD})
    put(c, "seerr", {"enabled": True, "url": fake.url + "/seerr", "key": SEERR_KEY})
    put(c, "tdarr", {"enabled": True, "url": fake.url + "/tdarr", "key": TDARR_KEY})


# --- Settings ------------------------------------------------------------------------

def test_secrets_never_come_back_and_are_kept(c, fake):
    setup_all(c, fake)
    shown = json.dumps([c.get(f"/api/settings/{n}").json() for n in ("netalertx", "router", "seerr", "tdarr")]
                       + [c.get(f"/api/{n}").json() for n in ("netalertx", "router", "seerr", "tdarr")])
    for secret in (NAX_TOKEN, ROUTER_PASSWORD, SEERR_KEY, TDARR_KEY):
        assert secret not in shown
    assert c.get("/api/settings/netalertx").json()["has_token"] is True
    assert c.get("/api/settings/router").json()["has_password"] is True
    assert c.get("/api/settings/seerr").json()["has_key"] is True
    # Saving without the secret keeps it.
    assert put(c, "seerr", {"url": fake.url + "/seerr/", "key": None})["has_key"] is True
    assert seerr.read_settings(main.DB_PATH)["key"] == SEERR_KEY
    # Tdarr's key is optional: "" removes it.
    assert put(c, "tdarr", {"key": ""})["has_key"] is False


def test_settings_are_checked_and_admin_only(c):
    for name, bad in (("netalertx", {"url": "nax.lan"}), ("netalertx", {"down": "loud"}),
                      ("netalertx", {"names": "strangers"}), ("netalertx", {"skip_random": "yes"}),
                      ("netalertx", {"token": "a b"}), ("router", {"wan": "wan; rm"}), ("router", {"wan": ""}),
                      ("router", {"username": "a b"}), ("router", {"notes": "x"}),
                      ("seerr", {"stuck_days": 0}), ("seerr", {"stuck_days": 61}), ("seerr", {"stuck_days": True}),
                      ("seerr", {"url": "http://u:p@seerr.lan"}), ("tdarr", {"alerts": "maybe"}),
                      ("tdarr", {"enabled": 1})):
        assert c.put(f"/api/settings/{name}", json=bad).status_code == 400, (name, bad)
    v = viewer(c)
    for name in ("netalertx", "router", "seerr", "tdarr"):
        assert c.get(f"/api/settings/{name}", headers=v).status_code == 403
        assert c.put(f"/api/settings/{name}", json={"enabled": True}, headers=v).status_code == 403
        assert c.post(f"/api/{name}/test", json={}, headers=v).status_code == 403
        assert c.get(f"/api/{name}", headers=v).status_code == 200


def test_changes_are_audited(c, fake):
    put(c, "router", {"enabled": True, "url": fake.url + "/owrt", "username": "dashboard",
                      "password": ROUTER_PASSWORD, "wan": "wan"})
    put(c, "router", {"wan": "wan"})                                   # nothing changed: no row
    events = [e for e in c.get("/api/audit").json() if e["event"] == "router_changed"]
    assert len(events) == 1 and "password" in events[0]["detail"] and ROUTER_PASSWORD not in events[0]["detail"]


def test_the_connection_tests(c, fake):
    r = c.post("/api/netalertx/test", json={"url": fake.url + "/nax", "token": NAX_TOKEN})
    assert r.json() == {"ok": True, "devices": 3, "online": 2}
    r = c.post("/api/netalertx/test", json={"url": fake.url + "/nax", "token": "wrong"})
    assert r.status_code == 502 and "NetAlertX" in r.json()["detail"]
    r = c.post("/api/netalertx/test", json={"url": fake.url, "token": NAX_TOKEN})
    assert r.status_code == 502 and "20212" in r.json()["detail"]

    r = c.post("/api/router/test", json={"url": fake.url + "/owrt", "username": "dashboard",
                                         "password": ROUTER_PASSWORD})
    assert r.json() == {"ok": True, "model": "GL.iNet GL-MT6000", "release": "OpenWrt 24.10.0", "wan_up": True,
                        "traffic": True}
    r = c.post("/api/router/test", json={"url": fake.url + "/owrt", "username": "dashboard", "password": "no"})
    assert r.status_code == 502 and "refused the user name or password" in r.json()["detail"]
    r = c.post("/api/router/test", json={"url": fake.url + "/owrt", "username": "dashboard",
                                         "password": ROUTER_PASSWORD, "wan": "wwan"})
    assert r.status_code == 502 and "no interface called wwan" in r.json()["detail"] and "lan, wan" in r.json()["detail"]
    fake.acl["system"] = {"board"}
    r = c.post("/api/router/test", json={"url": fake.url + "/owrt", "username": "dashboard",
                                         "password": ROUTER_PASSWORD})
    assert r.status_code == 502 and "ACL" in r.json()["detail"]

    r = c.post("/api/seerr/test", json={"url": fake.url + "/seerr", "key": SEERR_KEY})
    assert r.json() == {"ok": True, "version": "2.7.3", "pending": 1}
    r = c.post("/api/seerr/test", json={"url": fake.url + "/seerr", "key": "nope"})
    assert r.status_code == 502

    r = c.post("/api/tdarr/test", json={"url": fake.url + "/tdarr", "key": TDARR_KEY})
    assert r.json() == {"ok": True, "nodes": 1, "queued": 12}
    r = c.post("/api/tdarr/test", json={"url": fake.url + "/tdarr"})
    assert r.status_code == 502 and "401" in r.json()["detail"]


# --- NetAlertX -----------------------------------------------------------------------

def test_netalertx_devices_and_who_sees_them(c, fake):
    setup_all(c, fake)
    data = c.get("/api/netalertx").json()
    assert data["counts"] == {"total": 3, "online": 2, "offline": 1, "new": 0, "recent": 0, "favorites": 0,
                              "archived": 1, "down": 0}
    # Every device but the archived one, online first, then by name.
    assert [d["label"] for d in data["devices"]] == ["Espressif device at 192.168.1.30", "NAS", "Phone"]
    assert data["new"] == []
    v = viewer(c)
    seen = c.get("/api/netalertx", headers=v).json()
    assert seen["counts"]["total"] == 3 and "devices" not in seen and seen["url"] == ""
    assert "192.168.1" not in json.dumps(seen) and "NAS" not in json.dumps(seen)
    put(c, "netalertx", {"names": "everyone"})
    assert c.get("/api/netalertx", headers=v).json()["devices"]


def test_new_means_joined_this_week_and_placeholders_are_no_names(c, fake):
    yesterday = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 86400))
    fake.devices.append(device("00:11:22:00:00:0c", "(Unknown: locally administered)", "192.168.1.90",
                               vendor="(Unknown: locally administered)", first=yesterday))
    setup_all(c, fake)
    data = c.get("/api/netalertx").json()
    assert data["counts"]["recent"] == 1
    assert [(d["name"], d["vendor"], d["label"]) for d in data["new"]] == [("", "", "192.168.1.90")]
    assert 86000 < data["now"] - data["new"][0]["first_at"] < 86800
    assert [d["recent"] for d in data["devices"] if d["ip"] == "192.168.1.90"] == [True]


def test_new_devices_are_a_note_but_not_on_the_first_read(c, fake, notes):
    setup_all(c, fake)                       # the first read learns the three devices
    assert notes == [] and netalertx.read_known(main.DB_PATH) == {d["devMac"] for d in fake.devices}
    fake.devices.append(device("00:11:22:00:00:05", "", "192.168.1.50", vendor="Apple", new=1))
    fake.devices.append(device("2a:00:00:00:00:06", "", "192.168.1.60", new=1))      # a made-up MAC
    asyncio.run(main.poll_netalertx())
    assert notes == [("New device on the network: Apple device at 192.168.1.50",
                      "Apple device at 192.168.1.50 (00:11:22:00:00:05). First seen by NetAlertX 2026-12-01 10:00:00.",
                      "info")]
    asyncio.run(main.poll_netalertx())       # told once
    assert len(notes) == 1
    # A restart of the dashboard remembers what it has seen.
    main.netalertx_status.reset()
    asyncio.run(main.poll_netalertx())
    assert len(notes) == 1
    history = c.get("/api/alerts").json()
    assert any(a["title"].startswith("New device") for a in history["history"])


def test_new_device_notes_can_be_quiet_or_off(c, fake, notes):
    setup_all(c, fake)
    put(c, "netalertx", {"new_devices": "quiet"})
    fake.devices.append(device("00:11:22:00:00:07", "Laptop", "192.168.1.70"))
    asyncio.run(main.poll_netalertx())
    assert notes == []
    assert any(a["title"] == "New device on the network: Laptop" for a in c.get("/api/alerts").json()["history"])
    put(c, "netalertx", {"new_devices": "off"})
    fake.devices.append(device("00:11:22:00:00:08", "Tablet", "192.168.1.80"))
    asyncio.run(main.poll_netalertx())
    assert not any("Tablet" in a["title"] for a in c.get("/api/alerts").json()["history"])


class NaxStatus:
    def __init__(self, devices):
        self.configured = True
        self.reading = netalertx.Reading()
        self.reading.succeeded(devices, 0)
        self.down_since = {}

    @property
    def devices(self):
        return self.reading.data

    def set(self, devices, since):
        self.reading.succeeded(devices, since)
        self.down_since = {d["mac"]: since for d in devices if netalertx.down(d)}


def test_a_device_set_to_alert_down_alerts_and_resolves_calmly():
    nas = netalertx.parse_device(device("00:11:22:00:00:01", "NAS", "192.168.1.10", alert_down=1, present=0))
    back = {**nas, "online": True}
    status = NaxStatus([nas])
    status.down_since = {nas["mac"]: 0}
    engine = alerting.AlertEngine(started_at=0)
    assert engine.check_netalertx(100, status) == []                            # not five minutes yet
    events = engine.check_netalertx(400, status)
    assert [(k, a["title"]) for k, a in events] == [("fired", "NAS is offline")]
    status.set([back], 400)
    status.down_since = {}
    assert engine.check_netalertx(500, status) == []                             # back, but not for long
    status.set([nas], 600)
    status.down_since = {nas["mac"]: 0}
    assert engine.check_netalertx(700, status) == []                             # flapping stays one alert
    status.set([back], 800)
    status.down_since = {}
    assert engine.check_netalertx(900, status) == []
    events = engine.check_netalertx(1500, status)
    assert [(k, a["resolved_title"]) for k, a in events] == [("resolved", "NAS is back online")]


def test_turning_offline_alerts_off_closes_them():
    nas = netalertx.parse_device(device("00:11:22:00:00:01", "NAS", "192.168.1.10", alert_down=1, present=0))
    status = NaxStatus([nas])
    status.down_since = {nas["mac"]: 0}
    engine = alerting.AlertEngine(started_at=0)
    assert engine.check_netalertx(400, status)[0][0] == "fired"
    events = engine.check_netalertx(500, status, "off")
    assert [k for k, _ in events] == ["dropped"] and not engine.active


# --- The router ----------------------------------------------------------------------

def test_router_reading_and_addresses_for_admins_only(c, fake):
    setup_all(c, fake)
    data = c.get("/api/router").json()["data"]
    assert data["model"] == "GL.iNet GL-MT6000" and data["hostname"] == "gate" and data["uptime"] == 86400
    assert data["load"] == [0.5, 0.25, 0.12] and data["memory"] == {"total": 1_000_000_000, "available": 700_000_000}
    assert data["wan"]["up"] is True and data["wan"]["public"] == "81.2.69.142" and data["wan"]["ipv6"] == []
    assert data["wan"]["behind_nat"] is False
    fake.rx += 3_000_000
    main.router_status._last_traffic = (main.router_status._last_traffic[0] - 60, *main.router_status._last_traffic[1:])
    asyncio.run(main.poll_router())
    rates = c.get("/api/router").json()["data"]["rates"]
    assert 45_000 < rates["rx"] < 55_000 and rates["tx"] == 0
    seen = c.get("/api/router", headers=viewer(c)).json()
    assert seen["data"]["model"] and "public" not in seen["data"]["wan"] and "81.2.69" not in json.dumps(seen)
    assert fake.logins == 1                                                    # the session is kept


def test_an_expired_router_session_logs_in_again(c, fake):
    setup_all(c, fake)
    fake.sessions.clear()
    asyncio.run(main.poll_router())
    assert main.router_status.reading.ok is True and fake.logins == 2


def test_a_new_public_address_and_a_restart_are_notes(c, fake, notes):
    setup_all(c, fake)
    assert notes == []
    fake.wan_ip = "81.2.69.160"
    asyncio.run(main.poll_router())
    assert notes[-1][0] == "Public IP address changed" and "81.2.69.160" in notes[-1][1]
    fake.uptime = 120
    asyncio.run(main.poll_router())
    assert notes[-1][0] == "gate restarted"
    fake.wan_ip = "100.64.3.4"                                               # carrier-grade NAT
    asyncio.run(main.poll_router())
    assert "carrier-grade NAT" in notes[-1][1]
    put(c, "router", {"notes": "off"})
    fake.wan_ip = "81.2.69.142"
    asyncio.run(main.poll_router())
    assert notes[-1][1].count("100.64.3.4") == 1 and len(notes) == 3


def test_a_wan_down_for_two_minutes_alerts():
    status = router.Status()
    status.configured = True
    data = {"wan": {"name": "wan", "up": False, "proto": "pppoe"}}
    engine = alerting.AlertEngine(started_at=0)
    status.read(data, 0)
    assert engine.check_router(60, status) == []
    status.read(data, 130)
    events = engine.check_router(130, status)
    assert [(k, a["title"], a["severity"]) for k, a in events] == [
        ("fired", "Internet is down: the router's WAN is down", "crit")]
    status.read({"wan": {"name": "wan", "up": True, "proto": "pppoe"}}, 200)
    events = engine.check_router(200, status)
    assert [(k, a["resolved_title"]) for k, a in events] == [("resolved", "Internet is back: the router's WAN is up")]


# --- Seerr ------------------------------------------------------------------------

def test_seerr_requests_with_titles_for_admins(c, fake):
    setup_all(c, fake)
    data = c.get("/api/seerr").json()
    assert data["version"] == "2.7.3" and data["counts"]["pending"] == 1
    assert [r["title"] for r in data["pending"]] == ["The Matrix (1999)"]
    assert [r["title"] for r in data["waiting"]] == ["Game Show (2011)", "Fight Club (1999)"]
    assert [r["title"] for r in data["stuck"]] == ["Game Show (2011)"] and data["stuck_count"] == 1
    assert data["pending"][0]["requested_by"] == "dana"
    seen = c.get("/api/seerr", headers=viewer(c)).json()
    assert seen["counts"]["pending"] == 1 and seen["stuck_count"] == 1 and "pending" not in seen
    assert "Matrix" not in json.dumps(seen) and "dana" not in json.dumps(seen)
    # Titles are asked for once.
    assert set(main.seerr_status.titles) == {"movie:603", "movie:550", "tv:1399"}


def test_seerr_alerts_pending_stuck_and_failed(c, fake):
    setup_all(c, fake)
    titles = {a["title"] for a in main.alert_engine.active.values()}
    assert "Seerr: 1 request waiting for approval" in titles
    assert "Seerr: 1 request approved over 3 days ago has not arrived" in titles
    fake.requests["failed"] = [request(4, "movie", 550, 4, 2)]
    asyncio.run(main.poll_seerr())
    failed = [a for a in main.alert_engine.active.values() if a["title"] == "Seerr: 1 request failed"]
    assert failed and "Fight Club (1999) (by dana)" in failed[0]["message"]
    put(c, "seerr", {"stuck_days": 7})
    assert "seerr:stuck" in main.alert_engine.calm_since                       # clearing, not gone yet
    put(c, "seerr", {"alerts": "off"})
    assert not [k for k in main.alert_engine.active if k.startswith("seerr:")]


def test_seerr_alerts_end_only_after_half_an_hour_clear():
    status = seerr.Status()
    status.configured = True
    data = {"pending": [], "waiting": [], "failed": [{"title": "X", "requested_by": ""}], "failed_total": 1}
    status.reading.succeeded(data, 0)
    engine = alerting.AlertEngine(started_at=0)
    assert [k for k, _ in engine.check_seerr(0, status, 3)] == ["fired"]
    status.reading.succeeded({**data, "failed": [], "failed_total": 0}, 100)
    assert engine.check_seerr(100, status, 3) == []
    assert [k for k, _ in engine.check_seerr(100 + seerr.CLEAR_AFTER, status, 3)] == ["resolved"]


# --- Tdarr ------------------------------------------------------------------------

def test_tdarr_queues_workers_and_names(c, fake):
    setup_all(c, fake)
    data = c.get("/api/tdarr").json()["data"]
    assert data["transcode_queue"] == 12 and data["transcode_failed"] == 2 and data["saved"] == 42_500_000_000
    assert data["nodes"] == [{"name": "norbert1", "paused": False, "workers": [
        {"type": "transcodegpu", "file": "Show.S01E01.mkv", "percent": 41.2, "eta": "0:12:00", "fps": 88,
         "status": "Processing"}]}]
    assert data["failed_files"] == ["Broken.mkv", "Bad.S02E03.mkv"]
    seen = c.get("/api/tdarr", headers=viewer(c)).json()["data"]
    assert seen["transcode_queue"] == 12 and seen["nodes"][0]["workers"][0]["file"] == ""
    assert seen["failed_files"] == [] and "Show.S01" not in json.dumps(seen)


def test_more_failed_files_are_a_note(c, fake, notes):
    setup_all(c, fake)
    assert notes == []                                       # failures already there are not news
    fake.tdarr["table3Count"] = 5
    asyncio.run(main.poll_tdarr())
    assert notes[-1][0] == "Tdarr: 3 more files failed" and "5 failed in all" in notes[-1][1]
    asyncio.run(main.poll_tdarr())
    assert len(notes) == 1


def test_a_stopped_queue_alerts_after_half_an_hour():
    status = tdarr.Status()
    status.configured = True
    data = {"transcode_queue": 4, "health_queue": 0, "transcode_failed": 0, "health_failed": 0,
            "nodes": [{"name": "n", "paused": False, "workers": []}], "failed_files": []}
    engine = alerting.AlertEngine(started_at=0)
    status.read(data, 0)
    assert engine.check_tdarr(0, status) == []
    status.read(data, tdarr.IDLE_AFTER)
    events = engine.check_tdarr(tdarr.IDLE_AFTER, status)
    assert [(k, a["title"]) for k, a in events] == [("fired", "Tdarr: 4 files waiting, no worker running")]
    paused = {**data, "nodes": [{"name": "n", "paused": True, "workers": []}]}
    status.read(paused, tdarr.IDLE_AFTER + 60)                 # paused on purpose: not idle
    assert engine.check_tdarr(tdarr.IDLE_AFTER + 60, status) == []
    t = tdarr.IDLE_AFTER + 60 + tdarr.CLEAR_AFTER
    status.read(paused, t)
    assert [k for k, _ in engine.check_tdarr(t, status)] == ["resolved"]
    # Nothing waiting is never idle.
    assert not tdarr.idle({**data, "transcode_queue": 0})
