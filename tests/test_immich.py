"""Immich: settings, reading a (stand-in) Immich, the photo frame's proxy, and alerts."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import immich
import main

PASSWORD = "first-password"
KEY = "immich-key-abc123"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
IDS = [f"0f8fad5b-d9cb-469f-a165-70867728950{i}" for i in range(10)]


def asset(i, **extra):
    return {"id": IDS[i], "type": "IMAGE", "visibility": "timeline", "isTrashed": False,
            "width": 4032, "height": 3024, "localDateTime": "2024-03-14T10:00:00.000Z",
            "exifInfo": {"city": "Lahore", "country": "Pakistan", "dateTimeOriginal": "2024-03-14T10:00:00+05:00"},
            **extra}


class FakeImmich:
    """A stand-in for Immich 3's API on a free local port."""

    def __init__(self):
        self.admin = True          # the key is an admin's
        self.legacy = False        # an older server: /jobs, no /queues
        self.key = KEY
        self.assets = [asset(i) for i in range(10)]
        self.queues = [{"name": "thumbnailGeneration", "isPaused": False,
                        "statistics": {"active": 2, "waiting": 40, "delayed": 0, "failed": 1, "paused": 0, "completed": 9}},
                       {"name": "smartSearch", "isPaused": False,
                        "statistics": {"active": 0, "waiting": 0, "delayed": 0, "failed": 0, "paused": 0, "completed": 3}},
                       {"name": "somethingNew", "isPaused": False, "statistics": {}}]
        self.memory_read = True    # the key may read memories
        self.memories = [
            {"id": "m1", "type": "on_this_day", "data": {"year": 2023}, "assets": [asset(5), asset(6)]},
            {"id": "m2", "type": "on_this_day", "data": {"year": 2019},
             "assets": [asset(7), asset(8, visibility="archive")]},
            {"id": "m3", "type": "birthday", "data": {"year": 2020, "personName": "Sam"}, "assets": [asset(9)]},
        ]
        self.requests = []
        self.bodies = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body=None, kind="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.end_headers()
                if body is not None:
                    self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            def route(self):
                fake.requests.append(self.path)
                path = self.path.split("?")[0]
                if path == "/api/server/version":
                    return self.reply(200, {"major": 3, "minor": 4, "patch": 2})
                if self.headers.get("x-api-key") != fake.key:
                    return self.reply(401, {"message": "Invalid API key"})
                if path == "/api/server/storage":
                    return self.reply(200, {"diskSizeRaw": 4_000_000_000_000, "diskUseRaw": 1_000_000_000_000,
                                            "diskAvailableRaw": 3_000_000_000_000, "diskUsagePercentage": 25.0})
                if path == "/api/server/statistics":
                    if not fake.admin:
                        return self.reply(403, {"message": "Forbidden"})
                    return self.reply(200, {"photos": 51234, "videos": 1200, "usage": 700_000_000_000,
                                            "usageByUser": [{}, {}]})
                if path == "/api/assets/statistics":
                    return self.reply(200, {"images": 40000, "videos": 900, "total": 40900})
                if path == "/api/queues":
                    if fake.legacy:
                        return self.reply(404, {"message": "Not Found"})
                    return self.reply(200, fake.queues) if fake.admin else self.reply(403, {})
                if path == "/api/jobs":
                    return self.reply(200, {q["name"]: {"jobCounts": q["statistics"],
                                                        "queueStatus": {"isPaused": q["isPaused"]}}
                                            for q in fake.queues})
                if path == "/api/search/random":
                    return self.reply(200, fake.assets)
                if path == "/api/memories":
                    if not fake.memory_read:
                        return self.reply(403, {"message": "Missing required permission: memory.read"})
                    return self.reply(200, fake.memories)
                if path.startswith("/api/assets/") and path.endswith("/thumbnail"):
                    return self.reply(200, JPEG, "image/jpeg")
                return self.reply(404, {"message": "Not Found"})

            def do_GET(self):
                self.route()

            def do_POST(self):
                fake.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.route()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def fake():
    server = FakeImmich()
    yield server
    server.close()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.immich_status.reset()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()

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
    response = c.put("/api/settings/immich", json={"enabled": True, "url": fake.url, "key": KEY, **extra})
    assert response.status_code == 200, response.text
    return response.json()


# --- Settings ----------------------------------------------------------------------

def test_the_key_never_comes_back(c, fake):
    assert c.get("/api/settings/immich").json() == {"enabled": False, "url": "", "photos": "admins", "has_key": False}
    saved = configure(c, fake)
    assert saved == {"enabled": True, "url": fake.url, "photos": "admins", "has_key": True}
    assert KEY not in json.dumps(c.get("/api/settings/immich").json())
    assert KEY not in json.dumps(c.get("/api/immich").json())
    # leaving the key out keeps it; an address ending in /api is Immich's own
    assert c.put("/api/settings/immich", json={"url": fake.url + "/api/"}).json()["url"] == fake.url
    assert c.get("/api/settings/immich").json()["has_key"] is True


def test_settings_are_checked_and_admin_only(c, fake):
    for bad in ({"url": "immich.lan"}, {"url": "http://me:pw@immich.lan"}, {"key": "has space"},
                {"photos": "strangers"}, {"enabled": "yes"}):
        assert c.put("/api/settings/immich", json=bad).status_code == 400, bad
    v = viewer(c)
    assert c.get("/api/settings/immich", headers=v).status_code == 403
    assert c.put("/api/settings/immich", json={"enabled": False}, headers=v).status_code == 403
    assert c.post("/api/immich/test", json={}, headers=v).status_code == 403


def test_the_connection_test(c, fake):
    assert c.post("/api/immich/test", json={}).status_code == 400          # nothing to try yet
    r = c.post("/api/immich/test", json={"url": fake.url, "key": KEY})
    assert r.json() == {"ok": True, "version": "3.4.2", "notes": [], "photos": True}
    r = c.post("/api/immich/test", json={"url": fake.url, "key": "wrong-key"})
    assert r.status_code == 502 and "refused the API key" in r.json()["detail"]


# --- Reading Immich ------------------------------------------------------------------

def test_the_library_storage_and_queues(c, fake):
    configure(c, fake)            # saving reads Immich at once
    data = c.get("/api/immich").json()
    assert data["status"]["ok"] is True and data["version"] == "3.4.2"
    assert data["storage"] == {"size": 4_000_000_000_000, "used": 1_000_000_000_000,
                               "free": 3_000_000_000_000, "percent": 25.0}
    assert data["library"] == {"photos": 51234, "videos": 1200, "size": 700_000_000_000, "users": 2, "everyone": True}
    assert [(q["label"], q["active"], q["waiting"], q["failed"]) for q in data["queues"]] \
        == [("Thumbnails", 2, 40, 1), ("Smart search", 0, 0, 0)]          # unknown queues left out
    assert data["url"] == fake.url and data["photos"] is True and data["stuck"] == []
    seen = c.get("/api/immich", headers=viewer(c)).json()
    assert seen["queues"] and seen["url"] == "" and seen["photos"] is False   # viewers: no address, no photos


def test_a_key_that_is_not_an_admins_shows_what_it_can(c, fake):
    fake.admin = False
    configure(c, fake)
    data = c.get("/api/immich").json()
    assert data["status"]["ok"] is True
    assert data["library"] == {"photos": 40000, "videos": 900, "size": None, "users": 1, "everyone": False}
    assert data["queues"] is None
    assert data["notes"] == ["library totals for every user need an admin's key", "the job queues need an admin's key"]


def test_on_older_servers_the_queues_come_from_jobs(c, fake):
    fake.legacy = True
    configure(c, fake)
    assert [q["label"] for q in c.get("/api/immich").json()["queues"]] == ["Thumbnails", "Smart search"]
    assert "/api/jobs" in fake.requests


# --- The photo frame -------------------------------------------------------------------

def test_photos_are_random_timeline_images_with_where_and_when(c, fake):
    fake.assets[1]["visibility"] = "locked"       # never shown, whatever Immich sends
    fake.assets[2]["type"] = "VIDEO"
    configure(c, fake)
    photos = c.get("/api/immich/photos?count=3").json()
    assert fake.bodies[-1] == {"size": immich.POOL_SIZE, "withExif": True,
                               "filter": {"type": {"eq": "IMAGE"}, "visibility": {"eq": "timeline"}}}
    assert [p["id"] for p in photos] == [IDS[0], IDS[3], IDS[4]]
    assert photos[0] == {"id": IDS[0], "taken": "2024-03-14T10:00:00+05:00", "place": "Lahore, Pakistan",
                         "width": 4032, "height": 3024}


def test_only_photos_handed_out_can_be_fetched(c, fake):
    configure(c, fake)
    [first] = c.get("/api/immich/photos?count=1").json()
    r = c.get(f"/api/immich/photos/{first['id']}")
    assert r.status_code == 200 and r.content == JPEG and r.headers["content-type"] == "image/jpeg"
    assert c.get(f"/api/immich/photos/{IDS[9]}").status_code == 404        # a real photo, never handed out
    assert c.get("/api/immich/photos/..%2Fserver%2Fstatistics").status_code == 404
    asked = len([p for p in fake.requests if p.endswith("/thumbnail?size=preview")])
    c.get(f"/api/immich/photos/{first['id']}")
    assert len([p for p in fake.requests if p.endswith("/thumbnail?size=preview")]) == asked   # kept in memory


def test_who_sees_the_photo_frame(c, fake):
    configure(c, fake)
    v = viewer(c)
    assert c.get("/api/immich/photos", headers=v).status_code == 404       # admins only, by default
    [p] = c.get("/api/immich/photos?count=1").json()
    assert c.get(f"/api/immich/photos/{p['id']}", headers=v).status_code == 404
    c.put("/api/settings/immich", json={"photos": "everyone"})
    assert c.get(f"/api/immich/photos/{p['id']}", headers=v).status_code == 200
    c.put("/api/settings/immich", json={"photos": "off"})
    assert c.get("/api/immich/photos").status_code == 404
    assert c.get("/api/immich").json()["photos"] is False


def test_photos_may_be_shown_as_blob_images(c):
    assert "img-src 'self' data: blob:" in c.get("/api/settings/immich").headers["content-security-policy"]


# --- Alerts ------------------------------------------------------------------------------

def test_a_refused_key_alerts_after_ten_minutes(c, fake):
    configure(c, fake)
    fake.key = "rotated"
    asyncio.run(main.poll_immich())
    status = main.immich_status
    assert status.ok is False and status.refused is True
    engine = alerting.AlertEngine(started_at=0)
    t0 = status.failing_since
    assert engine.check_immich(t0 + 60, status, immich.REFUSED_AFTER, immich.STUCK_AFTER) == []
    [(kind, alert)] = engine.check_immich(t0 + immich.REFUSED_AFTER, status, immich.REFUSED_AFTER, immich.STUCK_AFTER)
    assert kind == "fired" and alert["title"] == "Immich refuses the dashboard's API key"


def test_immich_down_is_left_to_the_service_probe(c, fake):
    configure(c, fake)
    fake.close()
    asyncio.run(main.poll_immich())
    status = main.immich_status
    assert status.ok is False and status.refused is False
    engine = alerting.AlertEngine(started_at=0)
    assert engine.check_immich(status.failing_since + 86400, status, immich.REFUSED_AFTER, immich.STUCK_AFTER) == []


def test_a_queue_with_jobs_waiting_and_none_running_alerts_after_half_an_hour():
    status = immich.Status()
    status.configured = True
    engine = alerting.AlertEngine(started_at=0)

    def poll(t, active, waiting, paused=False):
        status.succeeded({"queues": immich.parse_queues([{"name": "faceDetection", "isPaused": paused,
                                                           "statistics": {"active": active, "waiting": waiting}}])}, t)
        return engine.check_immich(t, status, immich.REFUSED_AFTER, immich.STUCK_AFTER)

    assert poll(0, 3, 500) == []                     # busy
    assert poll(100, 0, 500) == []                   # stalls
    assert poll(100 + immich.STUCK_AFTER - 1, 0, 500) == []
    [(kind, alert)] = poll(100 + immich.STUCK_AFTER, 0, 500)
    assert alert["title"] == "Immich: Face detection is stuck" and "500 jobs" in alert["message"]
    [(kind, alert)] = poll(200 + immich.STUCK_AFTER, 1, 499)
    assert kind == "resolved" and alert["resolved_title"] == "Immich: Face detection is moving again"
    assert poll(300 + immich.STUCK_AFTER, 0, 10, paused=True) == []         # paused on purpose
    assert poll(400 + 3 * immich.STUCK_AFTER, 0, 10, paused=True) == []


# --- On this day ------------------------------------------------------------------------

def test_on_this_day_comes_from_immichs_memories(c, fake):
    configure(c, fake)
    data = c.get("/api/immich").json()
    asked = [p for p in fake.requests if p.startswith("/api/memories")]
    assert len(asked) == 1 and "type=on_this_day" in asked[0] and "for=" in asked[0]
    assert [(m["year"], [p["id"] for p in m["photos"]]) for m in data["memories"]] == [
        (2023, [IDS[5], IDS[6]]), (2019, [IDS[7]])]          # newest first, archived and birthdays left out
    assert data["memories"][0]["photos"][0]["place"] == "Lahore, Pakistan"
    # Memory photos may be fetched, small or large; the rest of the library still may not.
    small = c.get(f"/api/immich/photos/{IDS[5]}?size=thumbnail")
    assert small.status_code == 200 and fake.requests[-1].endswith("/thumbnail?size=thumbnail")
    assert c.get(f"/api/immich/photos/{IDS[8]}").status_code == 404
    assert c.get(f"/api/immich/photos/{IDS[5]}?size=original").status_code == 422
    # Read hourly, not on every poll.
    asyncio.run(main.poll_immich())
    assert len([p for p in fake.requests if p.startswith("/api/memories")]) == 1


def test_on_this_day_follows_who_sees_photos_and_says_when_the_key_cannot(c, fake):
    fake.memory_read = False
    configure(c, fake)
    data = c.get("/api/immich").json()
    assert data["memories"] is None and "memory.read" in data["memories_note"]
    assert data["library"] is not None                       # the rest still works
    fake.memory_read = True
    main.immich_status.memories_at = 0
    asyncio.run(main.poll_immich())
    v = viewer(c)
    seen = c.get("/api/immich", headers=v).json()
    assert seen["memories"] is None and seen["memories_note"] == ""
    assert c.get(f"/api/immich/photos/{IDS[5]}", headers=v).status_code == 404
    c.put("/api/settings/immich", json={"photos": "everyone"})
    assert len(c.get("/api/immich", headers=v).json()["memories"]) == 2
