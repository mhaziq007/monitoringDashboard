"""Locating addresses with a local .mmdb database, and the map endpoint."""

import os
import time

import pytest
from fastapi.testclient import TestClient
from mmdb_writer import MMDBWriter
from netaddr import IPSet

import audit
import crowdsec
import geo
import main

PASSWORD = "first-password"

PLACES = {
    "81.2.69.0/24": {"country": {"iso_code": "GB", "names": {"en": "United Kingdom"}},
                     "city": {"names": {"en": "London"}},
                     "location": {"latitude": 51.5142, "longitude": -0.0931}},
    "175.16.199.0/24": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                        "city": {"names": {"en": "Changchun"}},
                        "location": {"latitude": 43.88, "longitude": 125.3228}},
    "89.160.20.0/24": {"country": {"iso_code": "SE", "names": {"en": "Sweden"}}},   # country only
}


def build(path, places=PLACES, kind="DBIP-City-Lite"):
    writer = MMDBWriter(ip_version=6, ipv4_compatible=True, database_type=kind)
    for network, record in places.items():
        writer.insert_network(IPSet([network]), record)
    writer.to_db_file(str(path))
    return str(path)


@pytest.fixture
def locator(tmp_path):
    return geo.Locator(paths=[build(tmp_path / "dbip-city-lite-2026-12.mmdb")])


def test_lookups_give_country_city_and_coordinates(locator):
    london = locator.lookup("81.2.69.160")
    assert london == {"country": "GB", "country_name": "United Kingdom", "city": "London",
                      "lat": 51.5142, "lon": -0.0931}
    assert locator.label("81.2.69.160") == "London, GB"
    assert locator.label("89.160.20.112") == "SE"
    assert locator.lookup("89.160.20.112")["lat"] is None


@pytest.mark.parametrize("ip", ["192.168.0.5", "10.1.2.3", "127.0.0.1", "100.64.0.1", "not-an-ip", "", "8.8.8.8"])
def test_private_invalid_and_unknown_addresses_have_no_place(locator, ip):
    assert locator.lookup(ip) is None and locator.label(ip) == ""


def test_info_names_the_database_and_its_credit(locator):
    info = locator.info()
    assert info["type"] == "DBIP-City-Lite" and info["path"].endswith(".mmdb")
    assert "DB-IP" in info["attribution"]
    assert "MaxMind" in geo.attribution("GeoLite2-City", "/var/lib/crowdsec/data/GeoLite2-City.mmdb")


def test_no_database_means_no_places(tmp_path):
    missing = geo.Locator(paths=[str(tmp_path / "nothing.mmdb")])
    assert missing.info() is None and missing.lookup("81.2.69.160") is None
    junk = tmp_path / "junk.mmdb"
    junk.write_bytes(b"not a database")
    assert geo.Locator(paths=[str(junk)]).info() is None


def test_a_replaced_file_is_picked_up_without_a_restart(tmp_path):
    path = tmp_path / "db.mmdb"
    build(path)
    locator = geo.Locator(paths=[str(path)])
    assert locator.label("81.2.69.160") == "London, GB"
    build(path, {"81.2.69.0/24": {"country": {"iso_code": "IE", "names": {"en": "Ireland"}}}})
    os.utime(path, (time.time() + 5, time.time() + 5))
    locator.refresh()
    assert locator.label("81.2.69.160") == "IE"


def test_the_newest_local_file_comes_first(tmp_path, monkeypatch):
    monkeypatch.setattr(geo, "LOCAL_DIR", str(tmp_path))
    monkeypatch.delenv("WYRMWATCH_GEOIP", raising=False)
    for month in ("2026-10", "2026-12", "2026-11"):
        (tmp_path / f"dbip-city-lite-{month}.mmdb").write_bytes(b"")
    assert os.path.basename(geo.candidates()[0]) == "dbip-city-lite-2026-12.mmdb"
    monkeypatch.setenv("WYRMWATCH_GEOIP", "/srv/my.mmdb")
    assert geo.candidates()[0] == "/srv/my.mmdb"


def test_aggregate_groups_by_country_and_place(locator):
    grouped = geo.aggregate(locator, {"81.2.69.160": 3, "81.2.69.161": 1, "175.16.199.5": 2,
                                      "89.160.20.112": 4, "192.168.0.5": 7})
    assert grouped["countries"]["GB"] == {"name": "United Kingdom", "count": 4, "ips": 2}
    assert grouped["countries"]["SE"]["count"] == 4
    assert grouped["unlocated"] == 7 and grouped["total"] == 17
    london = next(p for p in grouped["points"] if p["city"] == "London")
    assert london["count"] == 4 and london["top"] == ["81.2.69.160", "81.2.69.161"]
    assert len(grouped["points"]) == 2   # Sweden has no coordinates: a country, not a dot


@pytest.fixture
def c(tmp_path, monkeypatch, locator):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(main, "locator", locator)
    monkeypatch.setattr(main, "client_ip", lambda request: "81.2.69.160")
    main.init_db()
    main.crowdsec_status.reset()
    client = TestClient(main.app)
    monkeypatch.setattr(main, "is_local_address", lambda host: True)   # allow first-run registration
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def test_the_map_layers(c):
    now = time.time()
    main.crowdsec_status.bans = [
        {"id": 1, "value": "175.16.199.5", "scope": "Ip", "type": "ban", "origin": "crowdsec", "scenario": "s", "until": None},
        {"id": 2, "value": "1.2.3.0/24", "scope": "Range", "type": "ban", "origin": "crowdsec", "scenario": "s", "until": None},
    ]
    crowdsec.record(main.DB_PATH, main.crowdsec_status.bans, now)
    audit.record(main.DB_PATH, "login_failed", now, ip="89.160.20.112", username="admin")

    bans = c.get("/api/geo?layer=bans").json()
    assert bans["database"]["type"] == "DBIP-City-Lite" and bans["label"] == "Active CrowdSec bans"
    assert list(bans["countries"]) == ["CN"] and bans["total"] == 1     # ranges are not placed
    assert list(c.get("/api/geo?layer=bans_30d").json()["countries"]) == ["CN"]
    assert list(c.get("/api/geo?layer=failures").json()["countries"]) == ["SE"]
    signins = c.get("/api/geo?layer=signins").json()
    assert signins["points"][0]["city"] == "London"
    assert c.get("/api/geo?layer=everything").status_code == 400


def test_places_appear_beside_addresses(c):
    assert c.get("/api/audit").json()[0]["location"] == "London, GB"
    assert c.get("/api/sessions").json()[0]["location"] == "London, GB"


def test_without_a_database_the_map_says_so(c, monkeypatch):
    monkeypatch.setattr(main, "locator", geo.Locator(paths=[]))
    data = c.get("/api/geo?layer=signins").json()
    assert data["database"] is None and data["countries"] == {} and data["unlocated"] == 1


def test_the_map_is_for_admins(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    assert c.get("/api/geo", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_the_world_map_file_is_sound():
    import json
    path = os.path.join(os.path.dirname(__file__), "..", "frontend", "data", "world-map.json")
    with open(path) as f:
        world = json.load(f)
    assert world["width"] == 1000 and 400 < world["height"] < 600
    assert {"GB", "US", "CN", "RU", "BR", "FJ"} <= set(world["countries"])
    assert "AQ" not in world["countries"]
    assert all(c["d"].startswith("M") and c["name"] for c in world["countries"].values())
