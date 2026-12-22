"""No system services or network hosts are touched in these tests."""
import importlib.util
import shutil
import sqlite3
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
    c = TestClient(main.app, base_url="https://testserver")
    account = {"username": "admin", "password": "a-long-password"}
    c.post("/api/auth/register", json=account).raise_for_status()
    token = c.post("/api/auth/login", json=account).json()["token"]
    c.headers.update({"Authorization": "Bearer " + token})
    return c


def report(client, name, revision=OLD, secure=True):
    data = dict(hostname=name, software_update=dict(platform="Linux", revision=revision, secure=secure))
    response = client.post("/api/report", json=data, headers={"X-Agent-Key": main.get_agent_auth_key()})
    response.raise_for_status()
    return response.json().get("software_update")


def finish(client, name, command, state="done", revision=OLD):
    data = dict(name=name, revision=revision, job=command["job"], state=state)
    if command["action"] == "check" and state == "done":
        data.update(tag="v1.2.3", candidate=NEW)
    return client.post(URL + "/progress", headers={"X-Update-Token": command["token"]}, json=data)


def queue(c, targets, action="install"):
    return c.post(URL + "/jobs", json={"targets": targets, "action": action})


def test_access(client, monkeypatch):
    assert TestClient(main.app).get(URL).status_code == 401
    monkeypatch.setattr(main, "user_role", lambda _: "viewer")
    assert client.get(URL).status_code == 403
    assert queue(client, {"one": NEW}).status_code == 403


def test_discovery_and_transport(client):
    report(client, "one", secure=False)
    targets = {w["name"]: w for w in client.get(URL).json()["targets"]}
    assert targets["one"]["reason"] == "Update connection required"
    assert targets["two"]["reason"] == "Upgrade agent once"
    assert queue(client, {"one": ""}, "check").status_code == 409
    assert client.post(URL + "/workers", json={}).status_code in (404, 405)


@pytest.mark.parametrize("fails", [False, True])
def test_rolling_queue(client, fails):
    for host in ("one", "two"):
        assert report(client, host) is None
    assert queue(client, {"one": NEW}).status_code == 409
    queue(client, {"one": "", "two": ""}, "check").raise_for_status()
    for host in ("one", "two"):
        check = report(client, host)
        assert report(client, host) is None
        assert check["token"] not in client.get(URL).text
        assert finish(client, "wrong", check).status_code == 403
        finish(client, host, check).raise_for_status()
        assert finish(client, host, check).status_code == 403
    assert queue(client, {"one": NEW, "two": OLD}).status_code == 409
    queue(client, {"one": NEW, "two": NEW}).raise_for_status()
    assert report(client, "two") is None
    first = report(client, "one")
    assert first["target"] == NEW
    assert queue(client, {"one": NEW}).status_code == 409
    finish(client, "one", first, "restarting").raise_for_status()
    assert report(client, "two") is None
    if fails:
        finish(client, "one", first, "failed").raise_for_status()
        assert report(client, "two") is None
        assert client.get(URL).json()["jobs"][0]["state"] == "cancelled"
    else:
        finish(client, "one", first, revision=NEW).raise_for_status()
        assert report(client, "two")["action"] == "install"


def test_server_not_delivered_to_agent(client, monkeypatch):
    monkeypatch.setattr(api_updater, "SERVER", "one")
    monkeypatch.setattr(main, "RUNNING_COMMIT", OLD)
    monkeypatch.setattr(api_updater, "dispatch_server", lambda: None)
    queue(client, {"one": ""}, "check").raise_for_status()
    assert report(client, "one") is None
    job = api_updater.take("one")
    assert job["role"] == "both"
    assert finish(client, "one", job).json()["server"] == OLD


@pytest.mark.parametrize("legacy", [False, True])
def test_manual_upgrade_invalidates_old_check(client, legacy):
    report(client, "one")
    report(client, "two")
    queue(client, {"one": "", "two": ""}, "latest").raise_for_status()
    checking = report(client, "one")
    if legacy:
        with api_updater.store() as db:
            db.execute("UPDATE jobs SET check_revision=NULL WHERE id=?", (checking["job"],))
    assert report(client, "one") is None
    finish(client, "two", report(client, "two")).raise_for_status()
    assert report(client, "one", NEW) is None
    assert finish(client, "one", checking).status_code == 403
    assert report(client, "two")["action"] == "install"
    jobs = [j for j in client.get(URL).json()["jobs"] if j["name"] == "one"]
    assert len(jobs) == 2 and all(j["state"] == "cancelled" for j in jobs)
    queue(client, {"one": ""}, "check").raise_for_status()
    assert report(client, "one", NEW)["action"] == "check"


def test_legacy_db_migration_and_already_installed_target(client):
    with sqlite3.connect(str(main.DB_PATH) + ".updates") as db:
        db.execute("""CREATE TABLE jobs(id INTEGER PRIMARY KEY, name TEXT, action TEXT, actor TEXT,
                   created REAL, changed REAL, state TEXT, tag TEXT, target TEXT, detail TEXT DEFAULT '')""")
    report(client, "one")
    queue(client, {"one": ""}, "latest").raise_for_status()
    finish(client, "one", report(client, "one")).raise_for_status()
    assert report(client, "one", NEW) is None
    jobs = client.get(URL).json()["jobs"]
    assert jobs[0]["state"] == "cancelled" and jobs[0]["detail"] == "Release already installed"
    assert jobs[1]["check_revision"] == OLD


def test_live_install_survives_revision_change(client):
    report(client, "one")
    queue(client, {"one": ""}, "latest").raise_for_status()
    finish(client, "one", report(client, "one")).raise_for_status()
    install = report(client, "one")
    finish(client, "one", install, "restarting").raise_for_status()
    assert report(client, "one", NEW) is None
    finish(client, "one", install, revision=NEW).raise_for_status()


def test_git_failure_still_reports(monkeypatch, tmp_path):
    import io
    import json
    calls = []
    callbacks = []

    def denied(*args):
        calls.append(args)
        raise subprocess.CalledProcessError(128, args, stderr="fatal: detected dubious ownership in repository")

    def respond(self, req, timeout):
        callbacks.append(json.loads(req.data))
        return io.BytesIO(b"{}")

    monkeypatch.setattr(worker, "run", denied)
    monkeypatch.setattr(worker, "trusted_signers", lambda: tmp_path / "signers")
    monkeypatch.setattr("urllib.request.OpenerDirector.open", respond)
    worker.once(dict(name="kraken", token="test", url="https://example.invalid", action="check",
                     job=1, role="agent", revision=OLD))
    assert len(calls) == len(callbacks) == 1
    assert callbacks[0]["state"] == "failed" and callbacks[0]["revision"] == OLD
    assert "ownership" in callbacks[0]["detail"]


def test_transport(tmp_path):
    with pytest.raises(worker.Blocked):
        worker.Worker(dict(url="http://example.com"))


def test_automatic_checks(client, monkeypatch):
    report(client, "one")
    report(client, "two", secure=False)
    monkeypatch.setattr(main, "RUNNING_COMMIT", OLD)
    calls = []
    monkeypatch.setattr(api_updater, "dispatch_server", lambda: calls.append(True))
    api_updater.schedule_checks()
    api_updater.schedule_checks()
    jobs = client.get(URL).json()["jobs"]
    assert calls == [True]
    assert sorted(j["name"] for j in jobs) == sorted(["one", api_updater.SERVER])
    assert all(j["action"] == "check" for j in jobs)
    finish(client, "one", report(client, "one")).raise_for_status()
    api_updater.schedule_checks()
    assert report(client, "one") is None
    with api_updater.store() as db:
        db.execute("UPDATE releases SET checked=checked-2701")
    api_updater.schedule_checks()
    assert report(client, "one")["action"] == "check"


def test_latest_reuses_check_and_pins_release(client):
    report(client, "one")
    report(client, "two", revision=NEW)
    queue(client, {"one": ""}, "check").raise_for_status()
    first = report(client, "one")
    queue(client, {"one": "", "two": ""}, "latest").raise_for_status()
    assert report(client, "one") is None
    assert queue(client, {"one": ""}, "latest").status_code == 409
    assert queue(client, {api_updater.SERVER: ""}, "latest").status_code == 409
    finish(client, "two", report(client, "two", NEW), revision=NEW).raise_for_status()
    finish(client, "one", first).raise_for_status()
    install = report(client, "one")
    assert (install["action"], install["target"], install["tag"]) == ("install", NEW, "v1.2.3")
    finish(client, "one", install, revision=NEW).raise_for_status()
    assert report(client, "two", NEW) is None
    assert report(client, "one", NEW) is None
    agents = [t for t in client.get(URL).json()["targets"] if t["role"] == "agent"]
    assert all(t["fresh"] and not t["available"] for t in agents)


def test_latest_failure_stops_pending_install(client):
    for host in ("one", "two"):
        report(client, host)
    queue(client, {"one": "", "two": ""}, "latest").raise_for_status()
    finish(client, "one", report(client, "one")).raise_for_status()
    pending = report(client, "two")
    finish(client, "one", report(client, "one"), "failed").raise_for_status()
    finish(client, "two", pending).raise_for_status()
    assert report(client, "two") is None


def test_check_timeout_does_not_block_next_install(client):
    for host in ("one", "two"):
        report(client, host)
    queue(client, {"one": "", "two": ""}, "latest").raise_for_status()
    finish(client, "two", report(client, "two")).raise_for_status()
    assert report(client, "two") is None
    with api_updater.store() as db:
        db.execute("UPDATE jobs SET changed=0 WHERE name='one' AND action='check'")
    assert report(client, "two")["action"] == "install"
    assert report(client, "one") is None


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
    (root / "scripts").mkdir()
    shutil.copyfile(allowed, root / "scripts/release_signers")
    git("add", "scripts/release_signers")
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
    monkeypatch.setattr(worker, "check_permission", lambda role: None)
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


def test_restart_targets(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "run", lambda *args: calls.append(args))
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    worker.restart("both")
    assert [c[-1] for c in calls if "restart" in c] == ["wyrmwatch.service", "wyrmwatch-agent.service"]
    monkeypatch.setattr(worker.platform, "system", lambda: "Windows")
    worker.restart("agent")
    assert [c[1:] for c in calls if c[0] == "schtasks.exe"] == [
        ("/Query", "/TN", "Wyrmwatch Agent"), ("/End", "/TN", "Wyrmwatch Agent"), ("/Run", "/TN", "Wyrmwatch Agent")]


def test_restart_targets_installs_from_before_the_rename(monkeypatch):
    """A node still running homelab-dashboard / homelab-agent restarts those."""
    calls = []

    def run(*args):
        if args[1:3] == ("cat", "wyrmwatch.service") or args[1:3] == ("cat", "wyrmwatch-agent.service") \
                or args[1:] == ("/Query", "/TN", "Wyrmwatch Agent"):
            raise subprocess.CalledProcessError(1, args)
        calls.append(args)

    monkeypatch.setattr(worker, "run", run)
    monkeypatch.setattr(worker.platform, "system", lambda: "Linux")
    worker.restart("both")
    assert [c[-1] for c in calls if "restart" in c] == ["homelab-dashboard.service", "homelab-agent.service"]
    monkeypatch.setattr(worker.platform, "system", lambda: "Windows")
    worker.restart("agent")
    assert [c[-1] for c in calls if c[1] == "/Run"] == ["HomeLab Dashboard Agent"]


def test_report_to_signed_install(client, repo, monkeypatch):
    """Use the installed signer, an in-process HTTPS client and a temporary origin."""
    import io
    import json
    import threading
    import agent
    import software_updates

    allowed, base, tip = repo
    host = "one"
    monkeypatch.setattr(agent, "SERVER_URL", "https://dashboard.test/api/report")
    monkeypatch.setattr(agent, "AGENT_KEY", main.get_agent_auth_key())
    monkeypatch.setattr(software_updates.socket, "gethostname", lambda: host)
    monkeypatch.setattr(software_updates, "revision", lambda: base)
    monkeypatch.delenv("WYRMWATCH_UPDATE_SIGNERS", raising=False)
    monkeypatch.setattr(Path, "home", lambda: allowed.parent)
    monkeypatch.setattr(worker, "system_signers", lambda: allowed.parent / "missing")
    assert worker.trusted_signers() == worker.ROOT / "scripts/release_signers"
    restarts = []
    monkeypatch.setattr(worker, "restart", restarts.append)
    monkeypatch.setattr(worker, "check_permission", lambda role: None)
    monkeypatch.setattr(worker.sys, "argv", ["update_worker.py", "--once"])
    monkeypatch.setattr(worker.Worker, "healthy", lambda self, job, rev, state: rev == tip)

    class Reply(io.BytesIO):
        def geturl(self):
            return agent.SERVER_URL

    def respond(req, timeout):
        response = client.post("/api/report", json=json.loads(req.data),
                               headers={"X-Agent-Key": req.get_header("X-agent-key")})
        response.raise_for_status()
        return Reply(response.content)

    def progress(helper, **fields):
        payload = dict(fields, name=helper.name, revision=worker.git("rev-parse", "HEAD"))
        result = client.post(URL + "/progress", json=payload, headers={"X-Update-Token": helper.token})
        result.raise_for_status()
        return result.json()

    done = threading.Event()
    original_run = subprocess.run

    def launch(args, **kwargs):
        if len(args) == 2 and args[1] == str(software_updates.HELPER):
            command = json.loads(kwargs["input"])
            assert command["role"] == "agent" and command["url"] == "https://dashboard.test"
            worker.once(command)
            done.set()
            return
        return original_run(args, **kwargs)

    monkeypatch.setattr(agent.urllib.request, "urlopen", respond)
    monkeypatch.setattr(worker.Worker, "poll", progress)
    monkeypatch.setattr(subprocess, "run", launch)
    assert agent.send_metrics({"hostname": host})
    queue(client, {host: ""}, "check").raise_for_status()
    assert agent.send_metrics({"hostname": host})
    assert done.wait(20)
    data = client.get(URL).json()
    assert data["jobs"][0]["state"] == "done"
    assert next(t for t in data["targets"] if t["name"] == host)["candidate"] == tip
    assert worker.git("rev-parse", "HEAD") == base
    done.clear()
    queue(client, {host: tip}).raise_for_status()
    assert agent.send_metrics({"hostname": host})
    assert done.wait(30)
    assert client.get(URL).json()["jobs"][0]["state"] == "done"
    assert worker.git("rev-parse", "HEAD") == tip
    assert restarts == ["agent"]


def test_transient_passes_signers_set_under_the_old_name(monkeypatch):
    seen = {}
    monkeypatch.delenv("WYRMWATCH_UPDATE_SIGNERS", raising=False)
    monkeypatch.setenv("HOMELAB_UPDATE_SIGNERS", "/etc/old/allowed_signers")
    monkeypatch.setattr(worker.subprocess, "run", lambda args, **kw: seen.update(args=args, env=kw["env"]))
    worker.transient({"action": "install"})
    assert "--setenv=WYRMWATCH_UPDATE_SIGNERS=/etc/old/allowed_signers" in seen["args"]
    assert seen["env"]["HOMELAB_UPDATE_SIGNERS"] == "/etc/old/allowed_signers"
