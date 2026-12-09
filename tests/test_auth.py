"""Sign-in, the rate limit on it, changing the account, and the hardening
that matters once the dashboard is reachable from the internet."""

import hashlib
import sqlite3

import pytest
from fastapi.testclient import TestClient

import auth
import main

PASSWORD = "first-password"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    c = TestClient(main.app)
    assert c.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).status_code == 200
    return c


def login(c, username="admin", password=PASSWORD):
    return c.post("/api/auth/login", json={"username": username, "password": password})


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def db(sql, args=()):
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


# --- Rate limit -----------------------------------------------------------------

def test_five_wrong_passwords_lock_the_address_out(client):
    for _ in range(5):
        assert login(client, password="wrong-password").status_code == 401
    locked = login(client)   # even the right password, while locked
    assert locked.status_code == 429
    assert 0 < int(locked.headers["Retry-After"]) <= 900
    assert "Try again in" in locked.json()["detail"]


def test_the_lock_lifts_after_the_window(client, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(main.time, "time", lambda: now[0])
    for _ in range(5):
        login(client, password="wrong-password")
    assert login(client).status_code == 429
    now[0] += 901
    assert login(client).status_code == 200


def test_a_good_sign_in_forgives_earlier_mistakes(client):
    for _ in range(4):
        login(client, password="wrong-password")
    assert login(client).status_code == 200
    for _ in range(4):
        assert login(client, password="wrong-password").status_code == 401


def test_unknown_usernames_count_and_take_as_long_as_a_real_check(client, monkeypatch):
    burned = []
    monkeypatch.setattr(auth, "burn_time", lambda password: burned.append(password))
    for _ in range(5):
        assert login(client, username="nobody", password="guess-1234").status_code == 401
    assert len(burned) == 5
    assert login(client, username="nobody").status_code == 429


def test_the_limiter_counts_per_user_across_addresses():
    limiter = auth.LoginLimiter(per_ip=5, per_user=3, window=60)
    for ip in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        assert limiter.begin(ip, "admin", 0) == 0
    assert limiter.begin("4.4.4.4", "Admin ", 1) == 59   # names compare trimmed and case-blind
    assert limiter.begin("4.4.4.4", "someone-else", 1) == 0
    assert limiter.begin("5.5.5.5", "admin", 61) == 0     # the first attempt has aged out


def test_the_limiter_stays_bounded():
    limiter = auth.LoginLimiter(per_ip=5, per_user=5, window=60)
    limiter.MAX_KEYS = 10
    for i in range(50):
        limiter.begin(f"10.0.0.{i}", f"user{i}", 0)
    assert len(limiter._hits) <= 10


# --- Passwords and sessions -----------------------------------------------------

def test_passwords_use_the_current_work_factor(client):
    (stored,) = db("SELECT password_hash FROM users")[0]
    assert stored.startswith(f"pbkdf2_sha256${auth.ITERATIONS}$")


def test_an_old_hash_still_signs_in_and_is_upgraded(client, monkeypatch):
    monkeypatch.setattr(auth, "LEGACY_ITERATIONS", 500)   # below the (patched) current factor
    salt = b"0123456789abcdef"
    legacy = hashlib.pbkdf2_hmac("sha256", b"old-password", salt, auth.LEGACY_ITERATIONS).hex()
    db("UPDATE users SET password_hash = ?, salt = ?", (legacy, salt.hex()))
    assert login(client, password="old-password").status_code == 200
    (stored,) = db("SELECT password_hash FROM users")[0]
    assert stored.startswith(f"pbkdf2_sha256${auth.ITERATIONS}$")
    assert login(client, password="old-password").status_code == 200


def test_sessions_are_stored_hashed(client):
    token = login(client).json()["token"]
    stored = [row[0] for row in db("SELECT token FROM sessions")]
    assert token not in stored and auth.session_key(token) in stored
    assert client.get("/api/devices", headers=bearer(token)).status_code == 200


def test_sessions_from_before_hashing_survive_the_upgrade(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "old.db"))
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        conn.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, username TEXT, expires_at REAL)")
        conn.execute("INSERT INTO sessions VALUES ('raw-token', 'admin', 9e12)")
    conn.close()
    main.init_db()
    main.init_db()   # runs once only: a second pass must not hash the hashes
    assert db("SELECT token FROM sessions") == [(auth.session_key("raw-token"),)]
    assert main.verify_session_token("raw-token") == "admin"


def test_registration_wants_a_real_password_and_happens_once(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "new.db"))
    main.init_db()
    c = TestClient(main.app)
    short = c.post("/api/auth/register", json={"username": "admin", "password": "short"})
    assert short.status_code == 400 and "10" in short.json()["detail"]
    same = c.post("/api/auth/register", json={"username": "admin1234", "password": "Admin1234"})
    assert same.status_code == 400
    assert c.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).status_code == 200
    again = c.post("/api/auth/register", json={"username": "other", "password": PASSWORD})
    assert again.status_code == 403
    assert db("SELECT username FROM users") == [("admin",)]


# --- Changing the account -------------------------------------------------------

def test_changing_the_password_signs_everyone_out(client):
    old = login(client).json()["token"]
    other = login(client).json()["token"]
    changed = client.put("/api/auth/account", headers=bearer(old),
                         json={"current_password": PASSWORD, "new_password": "second-password"})
    assert changed.status_code == 200
    fresh = changed.json()["token"]
    assert changed.json()["username"] == "admin"
    for token in (old, other):
        assert client.get("/api/devices", headers=bearer(token)).status_code == 401
    assert client.get("/api/devices", headers=bearer(fresh)).status_code == 200
    assert login(client).status_code == 401
    assert login(client, password="second-password").status_code == 200


def test_changing_the_username(client):
    token = login(client).json()["token"]
    changed = client.put("/api/auth/account", headers=bearer(token),
                         json={"current_password": PASSWORD, "username": "  haziq  "})
    assert changed.status_code == 200 and changed.json()["username"] == "haziq"
    fresh = changed.json()["token"]
    assert client.get("/api/auth/me", headers=bearer(fresh)).json() == {"username": "haziq"}
    assert login(client).status_code == 401
    assert login(client, username="haziq").status_code == 200


def test_account_changes_need_the_current_password(client):
    token = login(client).json()["token"]
    change = lambda **body: client.put("/api/auth/account", headers=bearer(token), json=body)
    assert change(new_password="second-password").status_code == 400
    assert change(current_password=PASSWORD).status_code == 400                    # nothing to change
    assert change(current_password=PASSWORD, new_password="short").status_code == 400
    assert change(current_password=PASSWORD, username="ab").status_code == 400
    wrong = change(current_password="not-it", new_password="second-password")
    assert wrong.status_code == 403   # not 401, which would sign the page out
    assert login(client).status_code == 200   # nothing changed


def test_guessing_the_current_password_is_rate_limited(client):
    token = login(client).json()["token"]
    for _ in range(5):
        r = client.put("/api/auth/account", headers=bearer(token),
                       json={"current_password": "guess-guess", "new_password": "second-password"})
        assert r.status_code == 403
    r = client.put("/api/auth/account", headers=bearer(token),
                   json={"current_password": PASSWORD, "new_password": "second-password"})
    assert r.status_code == 429


def test_account_changes_need_a_session(client):
    r = TestClient(main.app).put("/api/auth/account", json={"current_password": PASSWORD, "username": "x" * 5})
    assert r.status_code == 401


# --- Hardening ------------------------------------------------------------------

def test_no_api_docs_are_served(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_responses_carry_security_headers(client):
    r = client.get("/api/auth/status")
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_no_cross_origin_access(client):
    r = client.get("/api/auth/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_oversized_bodies_are_refused(client):
    r = client.post("/ping/whatever/fail", content=b"x" * (main.MAX_BODY + 1))
    assert r.status_code == 413
