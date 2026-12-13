"""Jellyfin: what is playing and how, what was added, posters through the
server and only for listed items, who sees it, and the refused-key alert."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import alerting
import jellyfin
import main

PASSWORD = "first-password"
KEY = "0123456789abcdef0123456789abcdef"
MOVIES, SHOWS, PRIVATE = "a" * 32, "b" * 32, "c" * 32
SERIES = "d" * 32
JPEG = b"\xff\xd8\xff\xe0poster"


def episode(n, day):
    return {"Id": f"{n:032x}", "Type": "Episode", "Name": f"Episode {n}", "SeriesName": "The Show",
            "SeriesId": SERIES, "ParentIndexNumber": 2, "IndexNumber": n, "DateCreated": f"2026-12-{day:02d}T10:00:00Z"}


class FakeJellyfin:
    def __init__(self):
        self.key = KEY
        self.sessions = [
            {"Id": "s1", "UserName": "haziq", "Client": "Jellyfin Web", "DeviceName": "Firefox",
             "LastActivityDate": "2026-12-13T10:00:00Z",
             "NowPlayingItem": episode(3, 10),
             "PlayState": {"PositionTicks": 600 * 10_000_000, "IsPaused": False, "PlayMethod": "Transcode"},
             "TranscodingInfo": {"IsVideoDirect": False, "IsAudioDirect": True, "VideoCodec": "h264",
                                 "AudioCodec": "aac", "Height": 1080, "Bitrate": 8_000_000,
                                 "HardwareAccelerationType": "vaapi",
                                 "TranscodeReasons": ["VideoCodecNotSupported", "ContainerBitrateExceedsLimit"]}},
            {"Id": "s2", "UserName": "guest", "Client": "Android TV", "DeviceName": "Living room",
             "LastActivityDate": "2026-12-13T09:00:00Z",
             "NowPlayingItem": {"Id": "e" * 32, "Type": "Movie", "Name": "A Film", "ProductionYear": 1999,
                                "RunTimeTicks": 7200 * 10_000_000},
             "PlayState": {"PositionTicks": 0, "IsPaused": True, "PlayMethod": "DirectPlay"}},
            {"Id": "s3", "UserName": "idle", "Client": "Jellyfin Web"},        # signed in, nothing playing
        ]
        self.items = {
            MOVIES: [{"Id": "f" * 32, "Type": "Movie", "Name": "New Film", "ProductionYear": 2026,
                      "DateCreated": "2026-12-12T10:00:00Z"}],
            SHOWS: [episode(1, 9), episode(2, 11), episode(3, 10)],
            PRIVATE: [{"Id": "9" * 32, "Type": "Movie", "Name": "Private Film", "DateCreated": "2026-12-13T10:00:00Z"}],
        }
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, body, kind="application/json"):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

            def do_GET(self):
                fake.requests.append(self.path)
                if f'Token="{fake.key}"' not in (self.headers.get("Authorization") or ""):
                    return self.reply(401, {})
                path, _, query = self.path.partition("?")
                if path == "/System/Info":
                    return self.reply(200, {"Version": "10.11.4", "ServerName": "drogon"})
                if path == "/Items/Counts":
                    return self.reply(200, {"MovieCount": 812, "SeriesCount": 140, "EpisodeCount": 9321,
                                            "AlbumCount": 0, "SongCount": 0, "BookCount": 0})
                if path == "/Library/VirtualFolders":
                    return self.reply(200, [{"Name": "Movies", "ItemId": MOVIES, "CollectionType": "movies"},
                                            {"Name": "Shows", "ItemId": SHOWS, "CollectionType": "tvshows"},
                                            {"Name": "Private", "ItemId": PRIVATE, "CollectionType": "movies"}])
                if path == "/Items":
                    parent = dict(p.split("=", 1) for p in query.split("&"))["ParentId"]
                    return self.reply(200, {"Items": fake.items[parent]})
                if path == "/Sessions":
                    return self.reply(200, fake.sessions)
                if path.startswith("/Items/") and path.endswith("/Images/Primary"):
                    return self.reply(200, JPEG, "image/jpeg")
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
    server = FakeJellyfin()
    yield server
    server.close()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.jellyfin_status.reset()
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
    r = c.put("/api/settings/jellyfin", json={"enabled": True, "url": fake.url + "/", "key": KEY, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_key_never_comes_back_and_the_libraries_do(c, fake):
    saved = configure(c, fake)
    assert saved["has_key"] is True and saved["url"] == fake.url and KEY not in json.dumps(saved)
    assert [lib["name"] for lib in saved["libraries"]] == ["Movies", "Shows", "Private"]
    assert KEY not in json.dumps(c.get("/api/jellyfin").json())
    for bad in ({"url": "jellyfin.lan"}, {"key": "a b"}, {"show": "all"}, {"hidden_libraries": ["../x"]}):
        assert c.put("/api/settings/jellyfin", json=bad).status_code == 400, bad
    v = viewer(c)
    assert c.get("/api/settings/jellyfin", headers=v).status_code == 403
    assert c.post("/api/jellyfin/test", json={}, headers=v).status_code == 403


def test_the_connection_test(c, fake):
    r = c.post("/api/jellyfin/test", json={"url": fake.url, "key": KEY}).json()
    assert (r["ok"], r["version"], r["server"], r["playing"], len(r["libraries"])) == (True, "10.11.4", "drogon", 2, 3)
    r = c.post("/api/jellyfin/test", json={"url": fake.url, "key": "f" * 32})
    assert r.status_code == 502 and "refused" in r.json()["detail"]


def test_what_is_playing_and_how(c, fake):
    configure(c, fake)
    data = c.get("/api/jellyfin").json()
    assert data["version"] == "10.11.4" and data["counts"]["movies"] == 812 and data["shown"] is True
    first, second = data["playing"]
    assert first["user"] == "haziq" and first["device"] == "Firefox" and first["position"] == 600
    assert first["item"] == {"id": f"{3:032x}", "type": "Episode", "title": "The Show",
                             "subtitle": "S02E03 · Episode 3", "poster": SERIES, "runtime": None}
    assert first["method"] == "Transcode"
    assert first["transcode"]["hardware"] == "vaapi" and first["transcode"]["video_direct"] is False
    assert first["transcode"]["reasons"] == ["video codec not supported", "container bitrate exceeds limit"]
    assert second["item"]["subtitle"] == "1999" and second["paused"] is True and second["transcode"] is None
    assert second["method"] == "Direct play" and second["item"]["runtime"] == 7200
    assert data["playing_at"] <= data["now"]
    # A player that has not said where it is: unknown, not 0:00.
    del fake.sessions[1]["PlayState"]["PositionTicks"]
    asyncio.run(main.poll_jellyfin())
    second = c.get("/api/jellyfin").json()["playing"][1]
    assert second["position"] is None and second["paused"] is True


def test_recently_added_groups_episodes_and_leaves_out_hidden_libraries(c, fake):
    configure(c, fake)
    recent = c.get("/api/jellyfin").json()["recent"]
    assert [(r["title"], r["subtitle"]) for r in recent] == [
        ("Private Film", ""), ("New Film", "2026"), ("The Show", "3 new episodes")]
    configure(c, fake, hidden_libraries=[PRIVATE])
    recent = c.get("/api/jellyfin").json()["recent"]
    assert [r["title"] for r in recent] == ["New Film", "The Show"]
    assert not any(PRIVATE in p for p in fake.requests[-6:])


def test_posters_only_for_what_was_listed_and_who_may_see(c, fake):
    configure(c, fake)
    assert c.get(f"/api/jellyfin/posters/{SERIES}").status_code == 404     # not listed yet
    c.get("/api/jellyfin")
    r = c.get(f"/api/jellyfin/posters/{SERIES}")
    assert r.status_code == 200 and r.content == JPEG
    assert c.get(f"/api/jellyfin/posters/{'7' * 32}").status_code == 404   # a real id, never listed
    v = viewer(c)
    seen = c.get("/api/jellyfin", headers=v).json()
    assert seen["shown"] is False and seen["playing"] is None and seen["recent"] is None
    assert seen["counts"]["movies"] == 812 and seen["url"] == ""
    assert "haziq" not in json.dumps(seen) and "The Show" not in json.dumps(seen)
    assert c.get(f"/api/jellyfin/posters/{SERIES}", headers=v).status_code == 404
    c.put("/api/settings/jellyfin", json={"show": "everyone"})
    assert c.get(f"/api/jellyfin/posters/{SERIES}", headers=v).status_code == 200
    c.put("/api/settings/jellyfin", json={"show": "off"})
    assert c.get("/api/jellyfin").json()["playing"] is None


def test_a_refused_key_alerts_after_ten_minutes(c, fake):
    configure(c, fake)
    fake.key = "rotated"
    asyncio.run(main.poll_jellyfin())
    status = main.jellyfin_status
    reading = status.refusing
    assert reading.refused is True
    engine = alerting.AlertEngine(started_at=0)
    assert engine.check_jellyfin(reading.failing_since + 60, status, jellyfin.REFUSED_AFTER) == []
    [(kind, alert)] = engine.check_jellyfin(reading.failing_since + jellyfin.REFUSED_AFTER, status,
                                            jellyfin.REFUSED_AFTER)
    assert alert["title"] == "Jellyfin refuses the dashboard" and alert["kind"] == "jellyfin"
    fake.key = KEY
    asyncio.run(main.poll_jellyfin())
    [(kind, alert)] = engine.check_jellyfin(reading.failing_since or 0, status, jellyfin.REFUSED_AFTER)
    assert kind == "resolved"
