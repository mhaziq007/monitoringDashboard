"""The security audit log: what is recorded, who may read it, and the
notifications for a new sign-in address and for lockouts."""

import pytest
from fastapi.testclient import TestClient

import audit
import main

PASSWORD = "first-password"


@pytest.fixture
def sent(monkeypatch):
    """Notifications the server would have sent, as (title, message, tone)."""
    out = []

    async def nothing():
        pass

    def fake_deliver(title, message, tone):
        # Recorded when queued: the real send runs in the background, so a
        # sign-in never waits on ntfy or Telegram.
        out.append((title, message, tone))
        return nothing()
    monkeypatch.setattr(main, "deliver", fake_deliver)
    return out


@pytest.fixture
def address(monkeypatch):
    """The caller's address, changeable mid-test: address["ip"] = "..."."""
    current = {"ip": "81.2.69.160"}
    monkeypatch.setattr(main, "client_ip", lambda request: current["ip"])
    return current


@pytest.fixture
def client(tmp_path, monkeypatch, sent, address):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    c = TestClient(main.app)
    address["ip"] = "192.168.0.20"   # first-run registration is local only
    token = c.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    c.headers["Authorization"] = f"Bearer {token}"
    address["ip"] = "81.2.69.160"
    return c


def login(c, username="admin", password=PASSWORD, agent="Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0"):
    return c.post("/api/auth/login", json={"username": username, "password": password},
                  headers={"User-Agent": agent, "Authorization": ""})


def events(c, **params):
    response = c.get("/api/audit", params=params)
    assert response.status_code == 200
    return response.json()


def test_sign_ins_and_failures_are_recorded_with_address_and_browser(client):
    assert login(client, password="wrong-one").status_code == 401
    assert login(client, username="ghost", password="nope").status_code == 401
    assert login(client).status_code == 200

    rows = events(client)
    assert [r["event"] for r in rows[:3]] == ["login_ok", "login_failed", "login_failed"]
    assert rows[0]["ip"] == "81.2.69.160"
    assert "Firefox" in rows[0]["user_agent"]
    assert rows[2]["username"] == "admin" and rows[1]["username"] == "ghost"
    assert rows[1]["severity"] == "warn"
    # Registration counts as the first sign-in from its address.
    assert [r["event"] for r in rows[-2:]] == ["login_ok", "register"]


def test_a_new_address_notifies_once_and_a_known_or_local_one_never(client, sent, address):
    assert login(client).status_code == 200
    assert len(sent) == 1
    title, message, tone = sent[0]
    assert title == "New sign-in address" and "81.2.69.160" in message and "Firefox on Linux" in message

    assert login(client).status_code == 200            # known now
    address["ip"] = "10.0.0.5"
    assert login(client).status_code == 200            # new, but on the local network
    assert len(sent) == 1


def test_a_lockout_is_logged_and_notified_once_per_window(client, sent):
    for _ in range(5):
        login(client, password="wrong-one")
    for _ in range(4):
        assert login(client, password="wrong-one").status_code == 429

    locked = events(client, failures="true")
    assert sum(r["event"] == "login_locked" for r in locked) == 1
    assert sum(r["event"] == "login_failed" for r in locked) == 5
    assert [t for t, *_ in sent] == ["Sign-in lockout"]


def test_sensitive_steps_and_account_changes_are_recorded(client):
    wrong = client.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1",
                                            "role": "viewer", "current_password": "not-it"})
    assert wrong.status_code == 403
    ok = client.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1",
                                         "role": "viewer", "current_password": PASSWORD})
    assert ok.status_code == 200
    assert client.post("/api/agent-key/rotate", json={"current_password": PASSWORD}).status_code == 200
    assert client.put("/api/settings/notifications",
                      json={"ntfy": {"url": "https://ntfy.example/lab", "enabled": True}}).status_code == 200
    # Saving without a change is not news.
    assert client.put("/api/settings/notifications",
                      json={"ntfy": {"url": "https://ntfy.example/lab"}}).status_code == 200

    rows = events(client)
    kinds = [r["event"] for r in rows]
    assert kinds[:4] == ["notifications_changed", "agent_key_rotated", "user_added", "password_check_failed"]
    assert rows[0]["detail"] == "ntfy enabled, ntfy url"
    assert "ntfy.example" not in rows[0]["detail"]
    assert rows[2]["username"] == "hermes" and rows[2]["actor"] == "admin" and rows[2]["detail"] == "viewer"
    assert rows[3]["detail"] == "add a user"


def test_renaming_carries_the_history_and_known_addresses(client, sent):
    assert login(client).status_code == 200
    renamed = client.put("/api/auth/account", json={"current_password": PASSWORD, "username": "boss"})
    assert renamed.status_code == 200
    client.headers["Authorization"] = f"Bearer {renamed.json()['token']}"

    sent.clear()
    assert login(client, username="boss").status_code == 200
    assert sent == []   # 81.2.69.160 was already known for this account
    assert events(client, user="boss")[1]["event"] == "account_changed"
    assert events(client, user="admin") == []


def test_sign_out_is_recorded(client):
    token = login(client).json()["token"]
    client.post("/api/auth/logout", json={"token": token})
    client.post("/api/auth/logout", json={"token": "not-a-session"})
    rows = events(client)
    assert rows[0]["event"] == "logout" and rows[0]["username"] == "admin"
    assert sum(r["event"] == "logout" for r in rows) == 1


def test_only_admins_read_the_log(client):
    client.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1",
                                    "role": "viewer", "current_password": PASSWORD})
    token = login(client, username="hermes", password="viewer-pass-1").json()["token"]
    for path in ("/api/audit", "/api/audit/summary"):
        assert client.get(path, headers={"Authorization": f"Bearer {token}"}).status_code == 403
        assert client.get(path, headers={"Authorization": ""}).status_code == 401


def test_paging_and_summary(client):
    for _ in range(3):
        login(client, password="wrong-one")
    first = events(client, limit=2)
    second = events(client, limit=2, before=first[-1]["id"])
    assert len(first) == 2 and second and second[0]["id"] < first[-1]["id"]

    summary = client.get("/api/audit/summary").json()
    assert summary["failures"] == 3 and summary["failing_ips"] == 1
    assert summary["top_failing"] == [{"ip": "81.2.69.160", "count": 3}]
    assert summary["retention_days"] == audit.RETENTION_DAYS


def test_hostile_values_are_clipped_and_made_printable(tmp_path):
    path = str(tmp_path / "a.db")
    import sqlite3
    conn = sqlite3.connect(path)
    audit.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    audit.record(path, "login_failed", 1.0, ip="1.2.3.4", user_agent="x" * 5000,
                 username="evil\n\x1b[31mname" + "y" * 500)
    row = audit.entries(path)[0]
    assert len(row["user_agent"]) == audit.AGENT_MAX
    assert len(row["username"]) == audit.USERNAME_MAX and "\n" not in row["username"]


def test_old_rows_are_pruned_and_the_table_is_bounded(tmp_path, monkeypatch):
    import sqlite3
    path = str(tmp_path / "a.db")
    conn = sqlite3.connect(path)
    audit.create_tables(conn.cursor())
    conn.commit()
    conn.close()
    now = 10_000_000.0
    audit.record(path, "login_ok", now - (audit.RETENTION_DAYS + 1) * 86400, ip="1.1.1.1", username="a")
    for i in range(5):
        audit.record(path, "login_failed", now - i, ip="2.2.2.2", username="a")
    monkeypatch.setattr(audit, "MAX_ROWS", 3)
    assert audit.prune(path, now) == 3
    assert len(audit.entries(path)) == 3


def test_cooldown_holds_a_key_for_its_window():
    c = audit.Cooldown(60)
    assert c.ready("k", 0) and not c.ready("k", 59) and c.ready("k", 61)


def test_every_settings_event_the_server_writes_is_known():
    """A settings change audited under a name audit.EVENTS lacks was only
    printed, never logged: every "<x>_changed" in the code must be listed."""
    import pathlib
    import re
    backend = pathlib.Path(__file__).resolve().parent.parent / "backend"
    used = set()
    for path in backend.glob("*.py"):
        used |= set(re.findall(r'"([a-z_]+_changed)"', path.read_text()))
    assert used and used <= set(audit.EVENTS), sorted(used - set(audit.EVENTS))
