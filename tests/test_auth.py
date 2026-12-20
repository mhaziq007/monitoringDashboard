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
    assert client.get("/api/auth/me", headers=bearer(fresh)).json() == {"username": "haziq", "role": "admin"}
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


def test_scripts_run_only_from_the_servers_own_files(client):
    import pathlib, re
    policy = client.get("/").headers["content-security-policy"]
    script_src = re.search(r"script-src ([^;]*)", policy).group(1).split()
    assert script_src == ["'self'"]
    # So the pages must not depend on anything the policy blocks.
    frontend = pathlib.Path(main.__file__).resolve().parent.parent / "frontend"
    for page in frontend.glob("*.html"):
        html = page.read_text(encoding="utf-8")
        assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", html), f"inline script in {page.name}"
        assert not re.search(r"\son[a-z]+=", html), f"inline handler in {page.name}"
    for script in frontend.glob("js/*.js"):
        js = script.read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]+=[\"']", js), f"inline handler in {script.name}"
        assert "eval(" not in js and "new Function" not in js, script.name


def test_no_cross_origin_access(client):
    r = client.get("/api/auth/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_oversized_bodies_are_refused(client):
    r = client.post("/ping/whatever/fail", content=b"x" * (main.MAX_BODY + 1))
    assert r.status_code == 413


# --- Event stream tickets -------------------------------------------------------

def ticket(c, token):
    r = c.post("/api/stream/ticket", headers=bearer(token))
    assert r.status_code == 200 and r.json()["expires_in"] == auth.StreamTickets.LIFETIME
    return r.json()["ticket"]


def test_the_stream_needs_a_ticket(client):
    token = login(client).json()["token"]
    assert client.get("/api/stream").status_code == 401
    assert client.get("/api/stream?token=made-up").status_code == 401
    # The session token itself no longer opens it (it did, for a while, for cached pages).
    assert client.get(f"/api/stream?token={token}").status_code == 401
    assert client.get("/api/stream?ticket=made-up").status_code == 401
    assert client.post("/api/stream/ticket").status_code == 401


def test_a_ticket_opens_the_stream_once_and_it_ends_with_the_session(client, monkeypatch):
    token = login(client).json()["token"]
    url = f"/api/stream?ticket={ticket(client, token)}"
    # Live when the stream opens, gone at its first recheck, so the stream
    # ends by itself (the test client reads a response to its end).
    answers = iter(["admin"])
    monkeypatch.setattr(main, "verify_session_key", lambda key: next(answers, None))
    monkeypatch.setattr(main, "STREAM_SESSION_RECHECK", 0)
    r = client.get(url)
    assert r.status_code == 200
    assert r.text.startswith("event: init")
    assert client.get(url).status_code == 401   # used up


def test_tickets_expire_and_die_with_their_session():
    tickets = auth.StreamTickets()
    one = tickets.issue("session-a", 0)
    assert tickets.redeem(one, auth.StreamTickets.LIFETIME) is None
    two = tickets.issue("session-a", 100)
    assert tickets.redeem(two, 101) == "session-a"
    assert tickets.redeem(two, 101) is None
    tickets.MAX = 3
    for i in range(10):
        tickets.issue(f"s{i}", 200)
    assert len(tickets._tickets) <= 3


def test_a_signed_out_sessions_ticket_is_refused(client):
    token = login(client).json()["token"]
    url = f"/api/stream?ticket={ticket(client, token)}"
    client.post("/api/auth/logout", json={"token": token})
    assert client.get(url).status_code == 401


# --- Agent key and first run ----------------------------------------------------

def test_sign_in_no_longer_hands_out_the_agent_key(client):
    body = login(client).json()
    assert "agent_auth_key" not in body
    key = client.get("/api/auth/agent-key", headers=bearer(body["token"])).json()["agent_auth_key"]
    assert key == main.get_agent_auth_key()


@pytest.mark.parametrize("address, allowed", [
    ("127.0.0.1", True), ("192.168.0.50", True), ("10.1.2.3", True), ("100.101.102.103", True),
    ("::1", True), ("fd00::5", True), ("", True), ("8.8.8.8", False), ("2606:4700::1111", False),
])
def test_first_run_registration_only_from_the_local_network(tmp_path, monkeypatch, address, allowed):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "new.db"))
    monkeypatch.setattr(main, "client_ip", lambda request: address)
    main.init_db()
    r = TestClient(main.app).post("/api/auth/register", json={"username": "admin", "password": PASSWORD})
    assert r.status_code == (200 if allowed else 403)
    assert bool(db("SELECT username FROM users")) == allowed


def test_api_answers_are_never_cached_and_pages_are_revalidated(client):
    assert client.get("/api/auth/status").headers["cache-control"] == "no-store"
    assert client.get("/js/api.js").headers["cache-control"] == "no-cache"
    assert client.get("/").headers["cache-control"] == "no-cache"


# --- Agent key rotation ---------------------------------------------------------

def report_with(c, key, hostname="nas"):
    return c.post("/api/report", json={"hostname": hostname, "cpu_usage": 5}, headers={"X-Agent-Key": key})


@pytest.fixture
def signed_in(client):
    main.devices.clear()
    main.old_key_hosts.clear()
    client.headers["Authorization"] = f"Bearer {login(client).json()['token']}"
    yield client
    main.devices.clear()
    main.old_key_hosts.clear()


def rotate(c, keep, password=PASSWORD):
    return c.post("/api/agent-key/rotate", json={"current_password": password, "keep_old_hours": keep})


def test_rotation_needs_the_password_and_a_known_grace(signed_in):
    old = main.get_agent_auth_key()
    assert rotate(signed_in, 0, password="not-it").status_code == 403
    assert signed_in.post("/api/agent-key/rotate", json={"keep_old_hours": 0}).status_code == 400
    assert rotate(signed_in, 12).status_code == 400
    assert rotate(signed_in, True).status_code == 400
    assert main.get_agent_auth_key() == old
    assert TestClient(main.app).post("/api/agent-key/rotate", json={}).status_code == 401


def test_rotating_without_grace_cuts_the_old_key_off(signed_in):
    old = main.get_agent_auth_key()
    r = rotate(signed_in, 0)
    assert r.status_code == 200
    new = r.json()["agent_auth_key"]
    assert new != old and new == main.get_agent_auth_key()
    assert r.json()["previous_valid_until"] is None
    assert report_with(signed_in, old).status_code == 401
    assert report_with(signed_in, new).status_code == 200


def test_rotating_with_grace_tracks_nodes_still_on_the_old_key(signed_in, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(main.time, "time", lambda: now[0])
    old = main.get_agent_auth_key()
    report_with(signed_in, old, "nas")
    report_with(signed_in, old, "pi")

    r = rotate(signed_in, 24).json()
    new = r["agent_auth_key"]
    assert r["previous_valid_until"] == now[0] + 24 * 3600
    assert r["on_old_key"] == ["nas", "pi"]

    assert report_with(signed_in, old, "nas").status_code == 200     # still accepted
    assert report_with(signed_in, new, "pi").status_code == 200
    assert signed_in.get("/api/agent-key/status").json()["on_old_key"] == ["nas"]

    signed_in.delete("/api/devices/nas")
    assert signed_in.get("/api/agent-key/status").json()["on_old_key"] == []

    now[0] += 24 * 3600 + 1
    assert report_with(signed_in, old, "nas").status_code == 401
    assert signed_in.get("/api/agent-key/status").json() == {"previous_valid_until": None, "on_old_key": []}


def test_a_second_rotation_retires_the_first_old_key(signed_in):
    first = main.get_agent_auth_key()
    second = rotate(signed_in, 24).json()["agent_auth_key"]
    third = rotate(signed_in, 24).json()["agent_auth_key"]
    assert report_with(signed_in, first).status_code == 401
    assert report_with(signed_in, second).status_code == 200
    assert report_with(signed_in, third).status_code == 200


# --- Users and roles ------------------------------------------------------------

VIEWER_PASSWORD = "viewer-password-1"


def add_user(c, username="hermes", password=VIEWER_PASSWORD, role="viewer", current=PASSWORD):
    return c.post("/api/users", json={"username": username, "password": password, "role": role,
                                      "current_password": current})


@pytest.fixture
def viewer(signed_in):
    """(admin client, viewer client)"""
    assert add_user(signed_in).status_code == 200
    v = TestClient(main.app)
    v.headers["Authorization"] = f"Bearer {login(v, 'hermes', VIEWER_PASSWORD).json()['token']}"
    return signed_in, v


def test_accounts_from_before_roles_become_admins(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    conn = sqlite3.connect(main.DB_PATH)
    with conn:
        conn.execute("CREATE TABLE users (username TEXT PRIMARY KEY, password_hash TEXT, salt TEXT, created_at REAL)")
        conn.execute("INSERT INTO users VALUES ('old-admin', 'x', 'y', 1)")
    conn.close()
    main.init_db()
    assert db("SELECT username, role FROM users") == [("old-admin", "admin")]


def test_admins_add_viewers_with_their_password(signed_in):
    assert add_user(signed_in, current="not-it").status_code == 403
    assert add_user(signed_in, current="").status_code == 400
    assert add_user(signed_in, role="owner").status_code == 400
    assert add_user(signed_in, password="short").status_code == 400
    assert add_user(signed_in, username="x").status_code == 400
    listed = add_user(signed_in)
    assert listed.status_code == 200
    assert [(u["username"], u["role"], u["you"]) for u in listed.json()] == [
        ("admin", "admin", True), ("hermes", "viewer", False)]
    assert add_user(signed_in).status_code == 409
    me = TestClient(main.app).get("/api/auth/me", headers=bearer(login(signed_in, "hermes", VIEWER_PASSWORD).json()["token"]))
    assert me.json() == {"username": "hermes", "role": "viewer"}


def test_a_viewer_reads_the_dashboard(viewer):
    _, v = viewer
    for path in ("/api/devices", "/api/services", "/api/alerts", "/api/mutes", "/api/settings/disk-alerts",
                 "/api/checkins", "/api/power-history", "/api/lab-power", "/api/services/history"):
        assert v.get(path).status_code == 200, path
    assert v.post("/api/stream/ticket").status_code == 200


@pytest.mark.parametrize("method, path, body", [
    ("GET", "/api/auth/agent-key", None),
    ("GET", "/api/agent-key/status", None),
    ("POST", "/api/agent-key/rotate", {"current_password": VIEWER_PASSWORD, "keep_old_hours": 0}),
    ("GET", "/api/backup", None),
    ("POST", "/api/backup/key", None),
    ("POST", "/api/backup/download", {"current_password": VIEWER_PASSWORD}),
    ("GET", "/api/settings/notifications", None),
    ("PUT", "/api/settings/notifications", {}),
    ("POST", "/api/notifications/test", {"channel": "ntfy"}),
    ("POST", "/api/notifications/telegram/chats", {"token": "x"}),
    ("PUT", "/api/settings/disk-alerts", {"hostname": "nas", "mount": "/", "percent": 90}),
    ("PUT", "/api/mutes/nas", {"minutes": 60}),
    ("DELETE", "/api/mutes/nas", None),
    ("POST", "/api/checkins", {"name": "x", "every": 3600, "grace": 60}),
    ("PUT", "/api/checkins/1", {"name": "y"}),
    ("DELETE", "/api/checkins/1", None),
    ("DELETE", "/api/devices/nas", None),
    ("GET", "/api/users", None),
    ("POST", "/api/users", {"username": "sneaky", "password": "sneaky-password", "role": "admin",
                            "current_password": VIEWER_PASSWORD}),
    ("PUT", "/api/users/admin/password", {"new_password": "taken-over-1", "current_password": VIEWER_PASSWORD}),
    ("DELETE", "/api/users/admin", {"current_password": VIEWER_PASSWORD}),
])
def test_a_viewer_changes_nothing_and_sees_no_secret(viewer, method, path, body):
    _, v = viewer
    r = v.request(method, path, json=body) if body is not None else v.request(method, path)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == "This account is read-only"


def test_viewers_see_check_ins_without_their_tokens(viewer):
    admin, v = viewer
    made = admin.post("/api/checkins", json={"name": "Nightly", "every": 86400, "grace": 3600}).json()
    assert made["token"]
    assert "token" in admin.get("/api/checkins").json()[0]
    seen = v.get("/api/checkins").json()[0]
    assert seen["name"] == "Nightly" and "token" not in seen


def test_a_viewer_may_change_its_own_password(viewer):
    _, v = viewer
    r = v.put("/api/auth/account", json={"current_password": VIEWER_PASSWORD, "new_password": "viewer-password-2"})
    assert r.status_code == 200
    assert db("SELECT role FROM users WHERE username = 'hermes'") == [("viewer",)]


def test_resetting_a_password_signs_that_account_out(viewer):
    admin, v = viewer
    reset = lambda body: admin.put("/api/users/hermes/password", json=body)
    assert reset({"new_password": "brand-new-pass", "current_password": "not-it"}).status_code == 403
    assert reset({"new_password": "short", "current_password": PASSWORD}).status_code == 400
    assert admin.put("/api/users/admin/password",
                     json={"new_password": "brand-new-pass", "current_password": PASSWORD}).status_code == 400
    assert admin.put("/api/users/ghost/password",
                     json={"new_password": "brand-new-pass", "current_password": PASSWORD}).status_code == 404
    assert reset({"new_password": "brand-new-pass", "current_password": PASSWORD}).status_code == 200
    assert v.get("/api/devices").status_code == 401
    assert login(admin, "hermes", VIEWER_PASSWORD).status_code == 401
    assert login(admin, "hermes", "brand-new-pass").status_code == 200


def test_removing_an_account_signs_it_out_and_never_the_last_admin(viewer):
    admin, v = viewer
    remove = lambda name, pw=PASSWORD: admin.request("DELETE", f"/api/users/{name}", json={"current_password": pw})
    assert remove("admin").status_code == 400
    assert remove("hermes", "not-it").status_code == 403
    assert remove("ghost").status_code == 404
    listed = remove("hermes")
    assert listed.status_code == 200 and [u["username"] for u in listed.json()] == ["admin"]
    assert v.get("/api/devices").status_code == 401
    assert db("SELECT COUNT(*) FROM sessions WHERE username = 'hermes'") == [(0,)]


def test_admin_password_checks_count_toward_the_limit(signed_in):
    for _ in range(5):
        assert add_user(signed_in, current="wrong-guess").status_code == 403
    assert add_user(signed_in).status_code == 429


def test_navigation_tracks_configuration_and_reports(viewer, monkeypatch):
    admin, reader = viewer
    monkeypatch.setattr(main, "services_list", [])
    monkeypatch.setattr(main.locator, "info", lambda: None)
    path = "/api/auth/me?navigation=true"
    assert TestClient(main.app).get(path).status_code == 401

    def pages(c):
        return c.get(path).json()["pages"]

    empty = {"music": [], "media": [], "network": [], "health": [], "ai": [], "security": ["sessions"]}
    assert pages(admin) == pages(reader) == empty
    main.navidrome.write_settings(main.DB_PATH, {"enabled": True, "url": "https://offline"})
    assert pages(admin) == empty  # missing credentials
    music = {"enabled": True, "url": "https://offline", "api_key": "private"}
    main.navidrome.write_settings(main.DB_PATH, music)
    # No successful poll is needed, even for viewers. Only panel names are returned.
    assert pages(admin) == pages(reader) == {**empty, "music": ["navidrome"]}
    main.navidrome.write_settings(main.DB_PATH, {**music, "enabled": False})
    assert pages(reader) == empty

    main.devices["host"] = {"gpu": {"name": "GPU"}, "vpn_checks": [{"name": "vpn"}],
                            "tailscale": {"peers": []}}
    assert pages(reader) == {**empty, "ai": ["gpu"], "health": ["vpn"], "network": ["tailscale"]}
    main.devices.clear()
    main.services_list.append({"url": "https://example.org"})
    main.authelia.write_settings(main.DB_PATH, {"enabled": True, "url": "https://login"})
    assert pages(admin) == {**empty, "health": ["certs"], "security": ["authelia", "sessions"]}
    assert pages(reader) == {**empty, "health": ["certs"]}


def test_navigation_groups_enabled_panels(signed_in, monkeypatch):
    monkeypatch.setattr(main, "services_list", [])
    main.downloads.write_settings(main.DB_PATH, {"qbit": {"enabled": True, "url": "http://local"}})
    main.ollama.write_settings(main.DB_PATH, {"enabled": True, "url": "http://local"})
    main.scrutiny.write_settings(main.DB_PATH, {"enabled": True, "url": "http://local"})
    main.tdarr.write_settings(main.DB_PATH, {"enabled": True, "url": "http://local"})
    pages = signed_in.get("/api/auth/me?navigation=true").json()["pages"]
    assert pages["media"] == ["tdarr", "downloads"]
    assert pages["ai"] == ["ollama"]
    assert pages["health"] == ["scrutiny"]
