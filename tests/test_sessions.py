"""Signed-in sessions: listing them, where they were used, and signing them out."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

import auth
import main
import sessions

PASSWORD = "first-password"
FIREFOX = "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0"
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Safari/604.1"


@pytest.fixture
def address(monkeypatch):
    current = {"ip": "192.168.0.20"}
    monkeypatch.setattr(main, "client_ip", lambda request: current["ip"])
    return current


@pytest.fixture
def c(tmp_path, monkeypatch, address):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    client = TestClient(main.app)
    assert client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD},
                       headers={"User-Agent": FIREFOX}).status_code == 200
    return client


def sign_in(c, username="admin", password=PASSWORD, agent=FIREFOX):
    response = c.post("/api/auth/login", json={"username": username, "password": password},
                      headers={"User-Agent": agent})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}", "User-Agent": agent}


def add_viewer(c, admin):
    assert c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                                      "current_password": PASSWORD}, headers=admin).status_code == 200
    return sign_in(c, "hermes", "viewer-pass-1", agent="python-requests/2.31")


def test_sessions_list_where_and_when_with_this_one_marked(c, address):
    laptop = sign_in(c)
    address["ip"] = "81.2.69.160"
    phone = sign_in(c, agent=IPHONE)

    rows = c.get("/api/sessions", headers=phone).json()
    assert len(rows) == 3   # registration's, the laptop's, the phone's
    assert rows[0]["current"] and rows[0]["ip"] == "81.2.69.160" and "iPhone" in rows[0]["user_agent"]
    assert sum(r["current"] for r in rows) == 1
    assert all(len(r["id"]) == sessions.ID_LENGTH for r in rows)
    assert all(r["created_at"] and r["last_seen"] for r in rows)
    # The id is no credential.
    assert c.get("/api/devices", headers={"Authorization": f"Bearer {rows[1]['id']}"}).status_code == 401
    assert laptop


def test_use_moves_last_seen_and_address(c, address, monkeypatch):
    laptop = sign_in(c)
    key = auth.session_key(laptop["Authorization"][7:])
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        conn.execute("UPDATE sessions SET last_seen = 1 WHERE token = ?", (key,))
    conn.close()

    address["ip"] = "10.0.0.9"
    c.get("/api/devices", headers=laptop)
    mine = next(r for r in c.get("/api/sessions", headers=laptop).json() if r["current"])
    assert mine["last_seen"] > 1 and mine["ip"] == "10.0.0.9"


def test_signing_out_one_session_ends_it(c):
    laptop, phone = sign_in(c), sign_in(c, agent=IPHONE)
    phone_id = next(r["id"] for r in c.get("/api/sessions", headers=phone).json() if r["current"])

    assert c.delete(f"/api/sessions/{phone_id}", headers=laptop).status_code == 200
    assert c.get("/api/devices", headers=phone).status_code == 401
    assert c.get("/api/devices", headers=laptop).status_code == 200
    assert c.delete(f"/api/sessions/{phone_id}", headers=laptop).status_code == 404

    log = c.get("/api/audit", headers=laptop).json()
    assert log[0]["event"] == "session_revoked" and log[0]["actor"] == "admin"


def test_sign_out_everywhere_else_keeps_this_browser(c):
    laptop = sign_in(c)
    sign_in(c, agent=IPHONE)
    assert c.post("/api/sessions/revoke-others", headers=laptop).json() == {"revoked": 2}
    rows = c.get("/api/sessions", headers=laptop).json()
    assert len(rows) == 1 and rows[0]["current"]


def test_a_viewer_sees_and_ends_only_its_own(c):
    admin = sign_in(c)
    viewer = add_viewer(c, admin)

    mine = c.get("/api/sessions", headers=viewer).json()
    assert [r["username"] for r in mine] == ["hermes"]
    assert c.get("/api/sessions?all=true", headers=viewer).status_code == 403

    admin_id = next(r["id"] for r in c.get("/api/sessions", headers=admin).json() if r["current"])
    assert c.delete(f"/api/sessions/{admin_id}", headers=viewer).status_code == 404
    assert c.get("/api/devices", headers=admin).status_code == 200
    assert c.delete("/api/users/admin/sessions", headers=viewer).status_code == 403


def test_an_admin_sees_everyone_and_signs_an_account_out(c):
    admin = sign_in(c)
    viewer = add_viewer(c, admin)

    everyone = c.get("/api/sessions?all=true", headers=admin).json()
    assert {r["username"] for r in everyone} == {"admin", "hermes"}

    viewer_id = next(r["id"] for r in everyone if r["username"] == "hermes")
    assert c.delete(f"/api/sessions/{viewer_id}", headers=admin).status_code == 200
    assert c.get("/api/devices", headers=viewer).status_code == 401

    viewer = sign_in(c, "hermes", "viewer-pass-1")
    assert c.delete("/api/users/hermes/sessions", headers=admin).json() == {"revoked": 1}
    assert c.get("/api/devices", headers=viewer).status_code == 401
    assert c.delete("/api/users/admin/sessions", headers=admin).status_code == 400


@pytest.mark.parametrize("sid", ["", "zz", "0" * 15, "g" * 16, "' OR 1=1 --xxxxx"])
def test_malformed_ids_are_simply_not_found(c, sid):
    admin = sign_in(c)
    assert c.delete(f"/api/sessions/{sid}", headers=admin).status_code in (404, 405)
    assert c.get("/api/devices", headers=admin).status_code == 200


def test_sessions_from_before_this_gain_the_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, username TEXT, expires_at REAL)")
        conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO settings VALUES ('sessions_hashed', '1')")
        conn.execute("INSERT INTO sessions VALUES (?, 'admin', 9e12)", ("a" * 64,))
    conn.close()
    monkeypatch.setattr(main, "DB_PATH", str(path))
    main.init_db()
    rows = sessions.listing(str(path), 0, "")
    assert rows[0]["id"] == "a" * 16 and rows[0]["last_seen"] is None and rows[0]["ip"] == ""
