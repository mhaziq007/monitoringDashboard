"""'Check for updates now': the request, and how it reaches the agents."""

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    monkeypatch.setitem(main.update_check, "id", None)
    monkeypatch.setitem(main.update_check, "by", "")
    monkeypatch.setitem(main.update_check, "nodes", [])
    events = []

    async def capture(kind, data):
        events.append((kind, data))
    monkeypatch.setattr(main, "broadcast", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": "first-password"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.agent = {"X-Agent-Key": main.get_agent_auth_key()}
    client.events = events
    yield client
    main.devices.clear()


def report(c, host, **extra):
    return c.post("/api/report", json={"hostname": host, **extra}, headers=c.agent).json()


def test_agents_hear_of_a_request_in_the_reply_to_their_report(c):
    assert "check_updates" not in report(c, "apu2")
    assert c.get("/api/updates/check").json() == {"id": None, "by": "", "nodes": []}
    asked = c.post("/api/updates/check").json()
    assert asked["by"] == "admin" and asked["nodes"] == ["apu2"]
    assert ("update_check", asked) in c.events
    assert report(c, "apu2")["check_updates"] == asked["id"]
    assert report(c, "new-node")["check_updates"] == asked["id"]
    assert c.get("/api/updates/check").json() == asked


def test_progress_is_what_each_node_reports(c):
    report(c, "apu2")
    asked = c.post("/api/updates/check").json()
    report(c, "apu2", update_check={"done": asked["id"], "running": False})
    assert c.get("/api/devices").json()["apu2"]["update_check"]["done"] == asked["id"]


def test_offline_nodes_are_not_waited_for(c):
    report(c, "apu2")
    main.devices["old-box"] = {"hostname": "old-box", "last_seen": 0}
    assert c.post("/api/updates/check").json()["nodes"] == ["apu2"]


def test_requests_are_spaced_out(c):
    assert c.post("/api/updates/check").status_code == 200
    second = c.post("/api/updates/check")
    assert second.status_code == 429 and "try again" in second.json()["detail"]


def test_only_admins_can_ask(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": "first-password"})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    viewer = {"Authorization": f"Bearer {token}"}
    assert c.post("/api/updates/check", headers=viewer).status_code == 403
    assert c.get("/api/updates/check", headers=viewer).status_code == 200
