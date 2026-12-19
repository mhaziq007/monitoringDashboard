"""Private HTTP messages, receipts and replay rejection. No real service restarts."""
import json
import time

import pytest
from fastapi.testclient import TestClient

import agent
import main
import api_updater
import lan_auth
import software_updates
import update_auth as wire


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    monkeypatch.setattr(main, "devices", {})
    monkeypatch.setenv("HOMELAB_LAN_KEYS", str(tmp_path / "keys"))
    main.init_db()
    client = TestClient(main.app, client=("192.168.0.55", 9876))
    key = lan_auth.provision("example")
    return client, key


@pytest.mark.parametrize("address", ["192.168.0.107", "10.0.0.1", "172.16.8.6", "172.31.255.1",
                                    "100.74.164.111", "[fd7a:115c:a1e0::1234]", "[fd12::1]"])
def test_private_requires_authentication(address):
    url = f"http://{address}:8000/api/report"
    assert software_updates.capabilities(url, True)["secure"]
    assert not software_updates.capabilities(url)["secure"]


@pytest.mark.parametrize("address", ["8.8.8.8", "169.254.1.2", "172.32.0.1", "100.63.255.255",
                                    "100.128.0.0", "0.0.0.0", "example.com", "a@192.168.1.2", "[::]"])
def test_public_http_blocked(address):
    assert not software_updates.capabilities(f"http://{address}:8000/api/report", True)["secure"]


def request(client, path, key, data):
    payload = json.dumps(data).encode()
    proof = wire.sign(key, path, payload)
    headers = {"Content-Type": "application/json", wire.HEADER: proof}
    response = client.post(path, content=payload, headers=headers)
    response.raise_for_status()
    assert response.headers[wire.HEADER] == wire.reply_signature(key, proof, response.content)
    assert client.post(path, content=payload, headers=headers).status_code == 409
    return response.json(), proof


def test_report_and_callback(lab):
    client, key = lab
    data = dict(hostname="example", software_update=dict(revision="a"*40, platform="Linux", secure=True))
    request(client, wire.REPORT, key, data)
    with api_updater.store() as db:
        db.execute("""INSERT INTO jobs(name,action,state,created,changed)
                      VALUES('example','check','queued',?,?)""", (time.time(), time.time()))
    reply, proof = request(client, wire.REPORT, key, data)
    job = reply["software_update"]
    assert "token" not in job
    token = wire.job_token(key, proof)
    progress = dict(name="example", job=job["job"], revision="a"*40,
                    state="done", tag="v1.2.0", candidate="b"*40)
    assert client.post(wire.PROGRESS, json=progress, headers={"X-Update-Token": token}).status_code == 403
    payload = json.dumps(progress).encode()
    wrong = wire.sign("different", wire.PROGRESS, payload)
    assert client.post(wire.PROGRESS, json=progress, headers={wire.HEADER: wrong}).status_code == 401
    mac_key = wire.progress_key(token)
    headers = {wire.HEADER: wire.sign(mac_key, wire.PROGRESS, payload), "Content-Type": "application/json"}
    response = client.post(wire.PROGRESS, content=payload, headers=headers)
    assert response.json()["accepted"]
    assert response.headers[wire.HEADER] == wire.reply_signature(mac_key, headers[wire.HEADER], response.content)
    assert client.post(wire.PROGRESS, content=payload, headers=headers).status_code == 403
    with api_updater.store() as db:
        assert api_updater.target("example", db)["available"]


def test_reject_stale_tampered_and_downgraded_requests(lab, monkeypatch):
    client, key = lab
    data = {"hostname": "example", "cpu_usage": 10}
    payload = json.dumps(data).encode()
    headers = {wire.HEADER: wire.sign(key, wire.REPORT, payload), "Content-Type": "application/json"}
    assert client.post(wire.REPORT, json=dict(data, cpu_usage=99), headers=headers).status_code == 401
    assert client.post(wire.REPORT, json=data, headers={"X-Agent-Key": main.get_agent_auth_key()}).status_code == 401
    external = TestClient(main.app, client=("203.0.113.1", 9000))
    assert external.post(wire.REPORT, content=payload, headers=headers).status_code == 401
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 100)
    assert client.post(wire.REPORT, content=payload, headers=headers).status_code == 401
    assert "example" not in main.devices


def test_agent_rejects_replayed_reply(lab, monkeypatch):
    client, key = lab
    monkeypatch.setattr(agent, "SERVER_URL", "http://100.74.164.111:8000/api/report")
    monkeypatch.setattr(agent, "AGENT_KEY", key)
    saved = []

    class Transport:
        def open(self, req, timeout):
            assert not req.has_header("X-agent-key")
            assert key.encode() not in req.data
            if not saved:
                response = client.post(wire.REPORT, content=req.data, headers=dict(req.header_items()))
                response.raise_for_status()
                saved.append(response)

            class Response:
                status = 200
                headers = saved[0].headers

                def read(self, limit):
                    return saved[0].content

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    pass
            return Response()

    monkeypatch.setattr(wire, "build_opener", lambda *_: Transport())
    assert agent.send_metrics({"hostname": "example"})
    assert not agent.send_metrics({"hostname": "example"})


def test_signed_progress_is_idempotent_under_replay(lab):
    client, key = lab
    with api_updater.store() as db:
        db.execute("INSERT INTO jobs(id,name,action,state,changed) VALUES(1,'example','install','verifying',?)",
                   (time.time(),))
        db.execute("INSERT INTO receipts VALUES(1,?)", ("mac:" + wire.progress_key(key),))
    data = dict(name="example", job=1, revision="a"*40, state="restarting")
    request(client, wire.PROGRESS, wire.progress_key(key), data)
