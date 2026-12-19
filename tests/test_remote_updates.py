"""No system services or network hosts are touched in these tests."""
import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
import api_updater

spec = importlib.util.spec_from_file_location("worker", Path(__file__).parents[1] / "scripts/update_worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
URL = "/api/updater"
OLD, NEW = "a" * 40, "b" * 40


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "lab.db"))
    monkeypatch.setattr(main, "devices", {"one": {}, "two": {}})
    main.init_db()
    c = TestClient(main.app)
    account = {"username": "admin", "password": "a-long-password"}
    c.post("/api/auth/register", json=account).raise_for_status()
    token = c.post("/api/auth/login", json=account).json()["token"]
    c.headers.update({"Authorization": "Bearer " + token})
    return c


def register(client, name):
    key = client.post(URL + "/workers", json={"name": name, "role": "agent"}).json()["token"]
    assert key not in client.get(URL).text

    def poll(**fields):
        data = dict(name=name, role="agent", platform="Linux", revision=OLD)
        data.update(fields)
        response = client.post(URL + "/poll", headers={"X-Update-Token": key}, json=data)
        response.raise_for_status()
        return response.json()
    assert poll() == {}
    return poll


def queue(c, targets, action="install"):
    return c.post(URL + "/jobs", json={"targets": targets, "action": action})


def test_access(client, monkeypatch):
    assert TestClient(main.app).get(URL).status_code == 401
    assert client.post(URL + "/poll", json=dict(name="one", role="agent",
                       platform="Linux", revision=OLD)).status_code == 403
    monkeypatch.setattr(main, "user_role", lambda _: "viewer")
    assert client.get(URL).status_code == 403
    assert queue(client, {"one": NEW}).status_code == 403
    assert client.post(URL + "/workers", json=dict(name="one", role="agent")).status_code == 403


def test_rolling_queue(client):
    one, two = register(client, "one"), register(client, "two")
    assert queue(client, {"one": NEW}).status_code == 409
    queue(client, {"one": "", "two": ""}, "check").raise_for_status()
    for poll in (one, two):
        check = poll()
        assert poll() == {}  # no duplicate delivery
        poll(job=check["job"], state="done", tag="v1.2.3", candidate=NEW)
    assert queue(client, {"one": NEW, "two": OLD}).status_code == 409
    queue(client, {"one": NEW, "two": NEW}).raise_for_status()
    assert two() == {}
    first = one()
    assert first["target"] == NEW
    assert queue(client, {"one": NEW}).status_code == 409
    assert two(job=first["job"], state="failed") == {"accepted": False}
    one(job=first["job"], state="restarting")
    assert two() == {}
    one(job=first["job"], state="done", revision=NEW)
    assert two()["action"] == "install"
    data = client.get(URL).json()
    assert not data["unmanaged"]
    assert not data["workers"][0]["available"]


def test_failure_stops_queue(client):
    one, two = register(client, "one"), register(client, "two")
    queue(client, {"one": "", "two": ""}, "check").raise_for_status()
    for poll in (one, two):
        poll(job=poll()["job"], state="done", tag="v1.0.0", candidate=NEW)
    queue(client, {"one": NEW, "two": NEW}).raise_for_status()
    one(job=one()["job"], state="failed")
    assert two() == {}
    assert client.get(URL).json()["jobs"][0]["state"] == "cancelled"
    client.delete(URL + "/workers/one").raise_for_status()
    with api_updater.store() as db:
        assert not db.execute("SELECT 1 FROM workers WHERE name='one'").fetchone()


def test_transport(tmp_path):
    with pytest.raises(worker.Blocked):
        worker.Worker(dict(url="http://example.com"))


@pytest.fixture
def repo(tmp_path, monkeypatch):
    if not shutil.which("ssh-keygen"):
        pytest.skip("SSH tag signing unavailable")
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setattr(worker, "ROOT", root)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-config"))
    key = tmp_path / "signing"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    allowed = tmp_path / "allowed"
    allowed.write_text("publisher " + key.with_suffix(".pub").read_text())
    git = worker.git
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "gpg.format", "ssh")
    git("config", "user.signingkey", key.as_posix())
    git("remote", "add", "origin", ".")
    git("commit", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    git("switch", "-c", "release")
    git("commit", "--allow-empty", "-m", "release")
    git("tag", "-s", "v1.0.0", "-m", "signed release")
    tip = git("rev-parse", "HEAD")
    git("switch", "main")
    return allowed, base, tip


@pytest.mark.parametrize("healthy", [True, False])
def test_signed_install_and_recovery(repo, monkeypatch, healthy):
    allowed, base, tip = repo
    w = worker.Worker(dict(name="one", role="agent", token="test",
                           url="https://example.invalid", signers=allowed))
    monkeypatch.setattr(w, "poll", lambda **kwargs: {"accepted": True})
    monkeypatch.setattr(w, "healthy", lambda job, rev, state: healthy or rev == base)
    calls = []
    monkeypatch.setattr(worker, "restart", calls.append)
    result = w.execute(dict(job=1, action="check"))
    assert result["candidate"] == tip
    cmd = dict(job=2, action="install", tag=result["tag"], target=tip)
    with pytest.raises(worker.Blocked, match="Release changed"):
        w.execute(dict(cmd, target=OLD))
    if healthy:
        assert w.execute(cmd)["state"] == "done"
        assert worker.git("rev-parse", "HEAD") == tip
        assert calls == ["agent"]
    else:
        with pytest.raises(worker.Blocked, match="Previous version restored"):
            w.execute(cmd)
        assert worker.git("rev-parse", "HEAD") == base
        assert calls == ["agent", "agent"]


def test_unsigned_and_dirty(repo):
    allowed, _, tip = repo
    allowed.write_text("")
    with pytest.raises(worker.Blocked):
        worker.release(allowed)
    worker.git("tag", "v2.0.0", tip)
    with pytest.raises(worker.Blocked):
        worker.release(allowed)
    (worker.ROOT / "edits").write_text("local")
    worker.git("add", "edits")
    with pytest.raises(worker.Blocked, match="Local edits"):
        worker.clean()


def test_server_registration_and_health(client, monkeypatch):
    monkeypatch.setattr(main, "RUNNING_COMMIT", NEW)
    monkeypatch.setattr(main, "devices", {"one": {"last_seen": api_updater.time.time()}})
    reg = dict(name="one", role="both")
    key = client.post(URL + "/workers", json=reg).json()["token"]
    assert client.post(URL + "/workers", json=dict(name="two", role="server")).status_code == 409
    headers = {"X-Update-Token": key}
    data = dict(**reg, platform="Linux", revision=OLD)
    assert client.post(URL + "/poll", headers=headers, json=dict(data, name="two")).status_code == 403
    client.post(URL + "/poll", headers=headers, json=data).raise_for_status()
    queue(client, {"one": ""}, "check").raise_for_status()
    job = client.post(URL + "/poll", headers=headers, json=data).json()["job"]
    result = client.post(URL + "/poll", headers=headers, json=dict(
        data, job=job, state="done", candidate=NEW, tag="v2.0.0")).json()
    assert result["server"] == NEW and result["agent_age"] < 10
    client.delete(URL + "/workers/one").raise_for_status()
    assert client.post(URL + "/poll", headers=headers, json=data).status_code == 403


def test_restart_targets(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "run", lambda *args: calls.append(args))
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    worker.restart("both")
    assert [c[-1] for c in calls if "restart" in c] == ["homelab-dashboard.service", "homelab-agent.service"]
    monkeypatch.setattr(worker.platform, "system", lambda: "Windows")
    worker.restart("agent")
    assert [c[1] for c in calls if c[0] == "schtasks.exe"] == ["/End", "/Run"]
