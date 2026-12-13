"""Tailscale health, each container's CPU and memory, OOM kills, Docker's disk
use, and the Dozzle links."""

import json
import time

import pytest
from fastapi.testclient import TestClient

import agent
import alerting
import main
import weekly
from alerting import AlertEngine, CTR_MEM_HELD, TS_DOWN_HELD, TS_RELAY_HELD

T0 = 1_000_000.0
DAY = 86400.0
GB = 1024 ** 3
PASSWORD = "first-password"


# --- The agent: Docker ---------------------------------------------------------------

def test_docker_sizes():
    assert agent.parse_size("123.4MiB") == round(123.4 * 1024 ** 2)
    assert agent.parse_size("1.2GB") == 1_200_000_000
    assert agent.parse_size("0B") == 0
    assert agent.parse_size(" 15.5GiB ") == round(15.5 * GB)
    assert agent.parse_size("12.3kB") == 12_300
    assert agent.parse_size("lots") is None and agent.parse_size("") is None


def test_docker_stats_keep_a_limit_only_when_one_is_set():
    text = ("immich_ml\t2.50%\t1.2GiB / 4GiB\n"
            "sonarr\t0.31%\t250MiB / 15.5GiB\n"
            "starting\t--\t-- / --\n")
    stats = agent.parse_stats(text, host_memory=int(15.5 * GB))   # docker shows the same total as the machine
    assert stats["immich_ml"] == {"cpu": 2.5, "mem": round(1.2 * GB), "mem_limit": 4 * GB}
    assert stats["sonarr"] == {"cpu": 0.3, "mem": 250 * 1024 ** 2}      # 15.5 GiB is the machine: no limit
    assert "starting" not in stats


def test_docker_disk_use():
    text = "\n".join(json.dumps(row) for row in [
        {"Type": "Images", "TotalCount": "45", "Active": "30", "Size": "12.3GB", "Reclaimable": "4.1GB (33%)"},
        {"Type": "Containers", "TotalCount": "32", "Active": "30", "Size": "120MB", "Reclaimable": "2MB (1%)"},
        {"Type": "Local Volumes", "TotalCount": "20", "Active": "18", "Size": "50GB", "Reclaimable": "3GB (6%)"},
        {"Type": "Build Cache", "TotalCount": "10", "Active": "0", "Size": "1.5GB", "Reclaimable": "1.5GB"},
    ]) + "\nnot json\n"
    disk = agent.parse_df(text)
    assert disk["images"] == {"count": 45, "active": 30, "size": 12_300_000_000, "reclaimable": 4_100_000_000}
    assert disk["volumes"]["reclaimable"] == 3_000_000_000
    assert disk["build_cache"]["reclaimable"] == 1_500_000_000


def test_oom_kills_are_collected_once_and_kept_for_a_while(monkeypatch):
    calls = []

    class Done:
        def __init__(self, out, code=0):
            self.stdout, self.returncode = out, code

    def docker(*args, timeout=15):
        calls.append(args[0])
        if args[0] == "stats":
            return Done("immich_ml\t2.50%\t3.9GiB / 4GiB\n")
        if args[0] == "events":
            return Done(f"immich_ml\t{int(T0) - 30}\n")
        if args[0] == "info":
            return Done("/var/lib/docker\n")
        return Done(json.dumps({"Type": "Images", "TotalCount": "1", "Active": "1", "Size": "1GB",
                                "Reclaimable": "0B (0%)"}) + "\n")
    monkeypatch.setattr(agent, "_docker", docker)
    monkeypatch.setattr(agent, "state", agent.AgentState())
    agent.collect_docker_usage(T0)
    agent.collect_docker_usage(T0 + 60)                 # the same event again: not doubled
    assert agent.state.oom_kills == [{"name": "immich_ml", "at": T0 - 30}]
    assert agent.state.container_stats["immich_ml"]["mem_limit"] == 4 * GB
    assert agent.state.docker_disk["root"] == "/var/lib/docker"
    assert calls.count("system") == 1                   # docker system df: every half hour
    monkeypatch.setattr(agent, "_docker", lambda *a, **k: Done("", 1))
    agent.collect_docker_usage(T0 + agent.OOM_KEEP)
    assert agent.state.oom_kills == []                  # reported for 15 minutes, then let go


# --- The agent: Tailscale ------------------------------------------------------------

STATUS = {
    "BackendState": "Running",
    "Self": {"HostName": "apu2", "DNSName": "apu2.tail1234.ts.net.", "OS": "linux",
             "TailscaleIPs": ["100.64.0.2", "fd7a::2"], "Online": True, "KeyExpiry": "2027-05-01T10:00:00Z"},
    "Peer": {
        "k1": {"HostName": "phoenix", "DNSName": "phoenix.tail1234.ts.net.", "OS": "linux", "Online": True,
               "Active": True, "CurAddr": "", "Relay": "syd", "TailscaleIPs": ["100.64.0.1"],
               "LastSeen": "0001-01-01T00:00:00Z"},
        "k2": {"HostName": "Pixel 8", "DNSName": "pixel-8.tail1234.ts.net.", "OS": "android", "Online": False,
               "KeyExpiry": "2026-12-20T00:00:00.123456+10:00", "LastSeen": "2026-12-12T08:00:00Z"},
        "k3": {"HostName": "au-syd-wg-001", "DNSName": "au-syd-wg-001.mullvad.ts.net.", "Location": {"City": "Sydney"}},
    },
}


def test_tailscale_status_is_read():
    ts = agent.parse_tailscale(STATUS)
    assert ts["state"] == "Running"
    assert ts["self"]["dns"] == "apu2.tail1234.ts.net" and ts["self"]["ips"] == ["100.64.0.2", "fd7a::2"]
    assert ts["self"]["key_expiry"] == agent.parse_ts_time("2027-05-01T10:00:00Z")
    assert [p["name"] for p in ts["peers"]] == ["phoenix", "Pixel 8"]          # no Mullvad exit nodes
    phoenix = ts["peers"][0]
    assert (phoenix["active"], phoenix["direct"], phoenix["relay"], phoenix["key_expiry"]) == (True, False, "syd", None)
    assert ts["peers"][1]["key_expiry"] == agent.parse_ts_time("2026-12-19T14:00:00Z")


def test_go_times():
    assert agent.parse_ts_time("1970-01-02T00:00:00Z") == DAY
    assert agent.parse_ts_time("1970-01-02T10:00:00+10:00") == DAY
    assert agent.parse_ts_time("0001-01-01T00:00:00Z") is None
    assert agent.parse_ts_time(None) is None and agent.parse_ts_time("soon") is None


def test_tailscale_ping_answers(monkeypatch):
    import ipaddress
    monkeypatch.setattr(agent, "local_networks", lambda: [ipaddress.ip_network("192.168.0.0/24")])
    first = "pong from phoenix (100.64.0.1) via DERP(syd) in 120ms"
    assert agent.parse_ts_ping(first) == {"via": "relay", "relay": "syd", "ms": 120.0}
    assert agent.parse_ts_ping(first + "\npong from phoenix (100.64.0.1) via 192.168.0.12:41641 in 2.5ms") \
        == {"via": "direct", "lan": True, "ms": 2.5}                    # the last answer counts
    assert agent.parse_ts_ping("pong from x (100.64.0.9) via 1.1.1.1:41641 in 30ms")["lan"] is False
    # a VPS answering from its cloud network's private address is not on this LAN
    assert agent.parse_ts_ping("pong from phoenix (100.64.0.1) via 10.0.0.14:41641 in 19ms")["lan"] is False
    assert agent.parse_ts_ping("pong from nas (100.64.0.5) via [2001:db8::5]:41641 in 1ms")["lan"] is False


def test_the_local_networks_come_from_the_interfaces(monkeypatch):
    from types import SimpleNamespace as NS
    import socket
    monkeypatch.setattr(agent.psutil, "net_if_addrs", lambda: {
        "eth0": [NS(family=socket.AF_INET, address="192.168.0.21", netmask="255.255.255.0"),
                 NS(family=socket.AF_INET6, address="2001:db8:1::21", netmask="ffff:ffff:ffff:ffff::"),
                 NS(family=socket.AF_INET6, address="fe80::1%eth0", netmask="ffff:ffff:ffff:ffff::")],
        "lo": [NS(family=socket.AF_INET, address="127.0.0.1", netmask="255.0.0.0")],
        "tailscale0": [NS(family=socket.AF_INET, address="100.64.0.2", netmask="255.255.255.255")],
    })
    nets = [str(n) for n in agent.local_networks()]
    assert nets == ["192.168.0.0/24", "2001:db8:1::/64"]
    assert agent.on_local_network("192.168.0.40") and agent.on_local_network("2001:db8:1::9")
    assert not agent.on_local_network("10.0.0.14") and not agent.on_local_network("100.64.0.9")
    assert agent.parse_ts_ping("ping \"100.64.0.9\" timed out") is None


def test_the_agent_on_the_dashboards_machine_pings(monkeypatch):
    assert agent.server_is_local("http://127.0.0.1:8000/api/report")
    assert agent.server_is_local("http://localhost:8000/api/report")
    assert not agent.server_is_local("http://192.0.2.9:8000/api/report")
    assert not agent.server_is_local("not a url")
    monkeypatch.setattr(agent, "TS_PING_SETTING", "off")
    assert agent.is_ts_hub() is False


def test_pings_go_out_in_the_background_and_ride_on_the_report(monkeypatch):
    monkeypatch.setattr(agent, "tailscale_binary", lambda: "/usr/bin/tailscale")
    monkeypatch.setattr(agent, "_tailscale_cache", {"at": 0.0, "value": None})
    monkeypatch.setattr(agent, "TS_PING_SETTING", "on")
    import ipaddress
    monkeypatch.setattr(agent, "local_networks", lambda: [ipaddress.ip_network("192.168.0.0/24")])
    monkeypatch.setattr(agent.state, "ts_pings", [])
    monkeypatch.setattr(agent.state, "last_ts_ping", 0.0)
    calls = []

    class Done:
        def __init__(self, out):
            self.stdout, self.stderr, self.returncode = out, "", 0

    def run(args, **kwargs):
        calls.append(args[1:])
        if args[1] == "status":
            return Done(json.dumps(STATUS))
        return Done("pong from phoenix (100.64.0.1) via 192.168.0.12:41641 in 2ms")
    monkeypatch.setattr(agent.subprocess, "run", run)
    ts = agent.get_tailscale(T0)
    assert ts["hub"] is True and ts["pings"] == []                       # the first round is still running
    for _ in range(200):
        if not agent.state.ts_pinging:
            break
        time.sleep(0.01)
    assert calls[1] == ["ping", "-c", "5", "--timeout", "3s", "100.64.0.1"]   # only phoenix: the phone is offline
    assert [(p["dns"], p["via"], p["lan"]) for p in agent.state.ts_pings] == [("phoenix.tail1234.ts.net", "direct", True)]
    assert agent.get_tailscale(T0 + 1)["pings"][0]["ms"] == 2.0               # cached status, fresh pings


def test_no_tailscale_command_means_nothing_to_say(monkeypatch):
    monkeypatch.setattr(agent, "tailscale_binary", lambda: None)
    monkeypatch.setattr(agent, "_tailscale_cache", {"at": 0.0, "value": None})
    assert agent.get_tailscale(T0) is None


# --- Alert rules: containers ---------------------------------------------------------

def titles(events, kind="fired"):
    return [a["title"] if k == "fired" else a["resolved_title"] for k, a in events if k == kind]


def node(containers=None, ts=None, at=T0):
    return {"cpu_usage": 1, "temp": 40, "last_seen": at, "disks": [],
            "docker_containers": containers or [], "tailscale": ts}


def ctr(mem, limit=4 * GB, name="immich_ml"):
    return {"name": name, "state": "Running", "status": "Up 2 days", "uptime": 2 * DAY, "mem": mem, "mem_limit": limit}


def check(engine, now, devices):
    for d in devices.values():
        d["last_seen"] = now
    return engine.check_nodes(now, devices, {}) + engine.check_tailscale(now, devices)


def test_a_container_near_its_memory_limit_alerts_after_ten_minutes():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"griffin": node([ctr(3.8 * GB)])}
    assert check(engine, T0, devices) == []
    assert titles(check(engine, T0 + CTR_MEM_HELD, devices)) == ["griffin: immich_ml at 95% of its memory limit"]
    devices["griffin"]["docker_containers"] = [ctr(3.5 * GB)]           # 88%: not clear yet
    assert check(engine, T0 + CTR_MEM_HELD + 60, devices) == []
    devices["griffin"]["docker_containers"] = [ctr(2 * GB)]
    assert titles(check(engine, T0 + CTR_MEM_HELD + 120, devices), "resolved") \
        == ["griffin: immich_ml back to 50% of its memory limit"]


def test_containers_without_a_limit_never_alert_and_gone_ones_close():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"griffin": node([ctr(15 * GB, limit=None)])}
    check(engine, T0, devices)
    assert check(engine, T0 + DAY, devices) == []
    devices["griffin"]["docker_containers"] = [ctr(3.9 * GB)]
    check(engine, T0 + DAY, devices)
    check(engine, T0 + DAY + CTR_MEM_HELD, devices)
    devices["griffin"]["docker_containers"] = [{"name": "immich_ml", "state": "Running"}]   # no stats yet: kept
    check(engine, T0 + DAY + CTR_MEM_HELD + 5, devices)
    assert "ctrmem:griffin:immich_ml" in engine.active
    devices["griffin"]["docker_containers"] = [ctr(GB, name="other")]
    events = check(engine, T0 + DAY + CTR_MEM_HELD + 10, devices)
    assert [k for k, _ in events] == ["dropped"]


# --- Alert rules: Tailscale ----------------------------------------------------------

def ts_report(state="Running", expiry=None, peers=(), name="apu2", expired=False, pings=None):
    report = {"state": state, "self": {"name": name, "dns": f"{name}.tail.ts.net", "online": state == "Running",
                                       "key_expiry": expiry, "expired": expired, "ips": ["100.64.0.2"]},
              "peers": list(peers)}
    if pings is not None:
        report.update(hub=True, pings=pings)
    return report


def pong(name, via="direct", at=T0, **extra):
    return {"dns": f"{name}.tail.ts.net", "via": via, "at": at, **extra}


def peer(name, online=True, active=True, direct=True, expiry=None, relay="syd"):
    return {"name": name, "dns": f"{name}.tail.ts.net", "online": online, "active": active,
            "direct": direct, "relay": relay, "key_expiry": expiry, "expired": False}


def test_a_logged_out_node_alerts_after_two_minutes():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"apu2": node(ts=ts_report("NeedsLogin"))}
    assert check(engine, T0, devices) == []
    [alert] = [a for k, a in check(engine, T0 + TS_DOWN_HELD, devices) if k == "fired"]
    assert alert["title"] == "apu2: Tailscale is logged out" and "sudo tailscale up" in alert["message"]
    devices["apu2"]["tailscale"] = ts_report()
    assert titles(check(engine, T0 + TS_DOWN_HELD + 30, devices), "resolved") == ["apu2: Tailscale is connected again"]


def test_keys_expiring_soon_alert_for_any_machine_on_the_tailnet():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"apu2": node(ts=ts_report(expiry=T0 + 200 * DAY,
                                         peers=[peer("pixel", expiry=T0 + 10 * DAY), peer("phoenix")]))}
    events = check(engine, T0, devices)
    assert titles(events) == ["pixel's Tailscale key expires in 10 days"]
    assert events[0][1]["severity"] == "warn"
    # it expires: a critical alert of its own
    assert titles(check(engine, T0 + 11 * DAY, devices)) == ["pixel's Tailscale key has expired"]
    # renewed (or expiry turned off): both close
    devices["apu2"]["tailscale"]["peers"][0]["key_expiry"] = None
    assert sorted(titles(check(engine, T0 + 12 * DAY, devices), "resolved")) \
        == ["pixel is back on the tailnet", "pixel's Tailscale key was renewed"]


def test_a_machine_gone_from_the_tailnet_takes_its_alert_with_it():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"apu2": node(ts=ts_report(peers=[peer("pixel", expiry=T0 + 3 * DAY)]))}
    check(engine, T0, devices)
    devices["apu2"]["tailscale"]["peers"] = []
    assert [k for k, _ in check(engine, T0 + 60, devices)] == ["dropped"]


def test_a_path_from_the_hub_turned_relayed_alerts_after_fifteen_minutes():
    engine = AlertEngine(started_at=T0 - DAY)
    devices = {"apu2": node(ts=ts_report(peers=[peer("phoenix", active=False)], pings=[pong("phoenix", lan=True, ms=2)])),
               "phoenix": node(ts=ts_report(name="phoenix", peers=[peer("apu2", direct=False)]))}
    assert check(engine, T0, devices) == []                              # seen direct; phoenix's own view is not used
    devices["apu2"]["tailscale"]["pings"] = [pong("phoenix", "relay", T0 + 60, relay="syd", ms=48)]
    assert check(engine, T0 + 60, devices) == []
    assert titles(check(engine, T0 + 60 + TS_RELAY_HELD, devices)) == ["apu2 reaches phoenix through a Tailscale relay"]
    devices["apu2"]["tailscale"]["pings"] = [pong("phoenix", at=T0 + 120 + TS_RELAY_HELD)]
    assert titles(check(engine, T0 + 120 + TS_RELAY_HELD, devices), "resolved") == ["apu2 reaches phoenix directly again"]


def test_a_path_that_was_never_direct_or_goes_to_a_phone_does_not_alert():
    engine = AlertEngine(started_at=T0 - DAY)
    pixel = {**peer("pixel"), "os": "android"}
    devices = {"apu2": node(ts=ts_report(peers=[peer("phoenix"), pixel],
                                         pings=[pong("phoenix", "relay"), pong("pixel")]))}
    check(engine, T0, devices)
    devices["apu2"]["tailscale"]["pings"] = [pong("phoenix", "relay", T0 + 2 * TS_RELAY_HELD),
                                             pong("pixel", "relay", T0 + 2 * TS_RELAY_HELD)]
    check(engine, T0 + 60, devices)
    assert check(engine, T0 + 2 * TS_RELAY_HELD, devices) == []


def test_without_a_hub_no_paths_are_judged(monkeypatch):
    monkeypatch.setattr(alerting.socket, "gethostname", lambda: "elsewhere")
    reports = {"apu2": ts_report(peers=[peer("phoenix")]), "phoenix": ts_report(name="phoenix")}
    assert alerting.tailnet_hub(reports) is None
    monkeypatch.setattr(alerting.socket, "gethostname", lambda: "APU2.lan")
    assert alerting.tailnet_hub(reports) == "apu2"                       # the server's own machine
    reports["phoenix"]["hub"] = True
    assert alerting.tailnet_hub(reports) == "phoenix"                    # the agent that pings wins


def test_hub_links_prefer_a_fresh_ping_to_the_status():
    ts = ts_report(peers=[peer("a", active=False), peer("b", direct=False), peer("c", online=False),
                          peer("d", active=False), peer("e")],
                   pings=[pong("a", lan=True, ms=1.5), pong("b", "relay", relay="syd", ms=40),
                          {"dns": "d.tail.ts.net", "error": "no answer", "at": T0},
                          pong("e", "relay", at=T0 - alerting.TS_PING_FRESH - 1)])
    links = alerting.hub_links(ts, T0)
    state = {dns.split(".")[0]: (l["state"], l["lan"], l["ms"], l["relay"]) for dns, l in links.items()}
    assert state == {"a": ("direct", True, 1.5, ""), "b": ("relayed", None, 40, "syd"),
                     "c": ("offline", None, None, ""), "d": ("unreachable", None, None, ""),
                     "e": ("direct", None, None, "")}                    # an old ping: back to the status


def test_a_machines_own_report_wins_and_anyone_seeing_it_online_counts():
    reports = {
        "apu2": ts_report(expiry=T0 + 100 * DAY, peers=[peer("phoenix", expiry=T0 + 5 * DAY)]),
        "phoenix": ts_report(name="phoenix", expiry=T0 + 90 * DAY, peers=[peer("apu2", online=False)]),
    }
    machines = alerting.tailnet_machines(reports)
    assert machines["phoenix.tail.ts.net"]["key_expiry"] == T0 + 90 * DAY
    assert machines["phoenix.tail.ts.net"]["node"] == "phoenix"
    assert machines["apu2.tail.ts.net"]["online"] is True and machines["apu2.tail.ts.net"]["seen_by"] == ["phoenix"]


# --- Through the server --------------------------------------------------------------

@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.devices.clear()
    main.oom_seen.clear()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    monkeypatch.setattr(main.alert_engine, "muted_hosts", set())
    sent = []

    async def nothing():
        pass

    def capture(title, message, tone):
        sent.append((title, message, tone))
        return nothing()
    monkeypatch.setattr(main, "deliver", capture)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    client.agent = {"X-Agent-Key": main.get_agent_auth_key()}
    client.sent = sent
    yield client
    main.devices.clear()
    main.alert_engine.active.clear()


def viewer(c):
    c.post("/api/users", json={"username": "hermes", "password": "viewer-pass-1", "role": "viewer",
                               "current_password": PASSWORD})
    token = c.post("/api/auth/login", json={"username": "hermes", "password": "viewer-pass-1"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def report(c, host="griffin", **extra):
    payload = {"hostname": host, "cpu_usage": 1, "memory": {"total": 16 * GB, "used": GB}, "disks": [], **extra}
    assert c.post("/api/report", json=payload, headers=c.agent).status_code == 200


def test_an_oom_kill_is_noted_once(c):
    kill = {"name": "immich_ml", "at": time.time() - 20}
    report(c, docker_containers=[ctr(3.9 * GB)], oom_kills=[kill])
    report(c, docker_containers=[ctr(1 * GB)], oom_kills=[kill])        # reported again: not repeated
    assert [(t, tone) for t, _, tone in c.sent] == [("griffin: immich_ml ran out of memory", "warn")]
    assert "at its 4.0 GB memory limit" in c.sent[0][1]
    history = c.get("/api/alerts").json()["history"]
    assert history[0]["kind"] == "oom" and history[0]["host"] == "griffin"


def test_oom_kills_on_a_muted_node_are_quiet(c, monkeypatch):
    monkeypatch.setattr(main.alert_engine, "muted_hosts", {"griffin"})
    report(c, oom_kills=[{"name": "x", "at": time.time()}, "junk", {"name": 5, "at": "now"}])
    assert c.sent == []


def test_the_tailnet_as_the_agents_see_it(c):
    report(c, "apu2", tailscale=ts_report(expiry=time.time() + 100 * DAY,
                                          peers=[peer("phoenix", direct=False), peer("pixel", online=False)]))
    report(c, "phoenix", tailscale=ts_report(name="phoenix", peers=[peer("apu2")]))
    data = c.get("/api/tailscale").json()
    assert data["reporting"] == ["apu2", "phoenix"]
    assert [m["name"] for m in data["machines"]] == ["apu2", "phoenix", "pixel"]
    assert data["hub"] is None                                           # no agent on the server's machine
    assert all("link" not in m for m in data["machines"])
    now = time.time()
    report(c, "apu2", tailscale=ts_report(expiry=now + 100 * DAY, peers=[peer("phoenix"), peer("pixel", online=False)],
                                          pings=[pong("phoenix", at=now, lan=True, ms=2.5)]))
    data = c.get("/api/tailscale").json()
    assert data["hub"] == "apu2" and data["measured_at"] == now
    by_name = {m["name"]: m for m in data["machines"]}
    assert by_name["apu2"]["hub"] is True and "link" not in by_name["apu2"]
    assert by_name["phoenix"]["link"] == {"state": "direct", "relay": "", "lan": True, "ms": 2.5, "measured": True}
    assert by_name["pixel"]["link"]["state"] == "offline"
    assert c.get("/api/tailscale", headers=viewer(c)).status_code == 200


def test_dozzle_settings(c):
    assert c.get("/api/settings/dozzle").json() == {"url": "", "match_host": True}
    r = c.put("/api/settings/dozzle", json={"url": " http://192.168.0.108:8888/ ", "match_host": False})
    assert r.json() == {"url": "http://192.168.0.108:8888", "match_host": False}
    assert c.get("/api/settings/dozzle", headers=viewer(c)).json()["url"] == "http://192.168.0.108:8888"
    for bad in ({"url": "javascript:alert(1)"}, {"url": "192.168.0.108"}, {"url": 5}, {"match_host": "yes"}):
        assert c.put("/api/settings/dozzle", json=bad).status_code == 400, bad
    assert c.put("/api/settings/dozzle", json={"url": ""}).json()["url"] == ""
    assert c.put("/api/settings/dozzle", headers=viewer(c), json={"url": ""}).status_code == 403
    events = [e for e in c.get("/api/audit").json() if e["event"] == "dozzle_changed"]
    assert [e["detail"] for e in events] == ["url", "url, match host"]


def test_the_weekly_report_mentions_docker_space_worth_freeing():
    devices = {"griffin": {"docker_disk": {"images": {"reclaimable": 30 * GB}, "build_cache": {"reclaimable": 8 * GB},
                                           "volumes": {"reclaimable": 100 * GB}}},
               "nas": {"docker_disk": {"images": {"reclaimable": GB}}}}
    assert weekly.upkeep(devices, T0) == ["griffin: 38.0 GB of unused Docker images and build cache"]


def test_phones_keys_do_not_alert():
    engine = AlertEngine(started_at=T0 - DAY)
    phone = {**peer("pixel", expiry=T0 + 3 * DAY), "os": "android"}
    devices = {"apu2": node(ts=ts_report(peers=[phone]))}
    assert check(engine, T0, devices) == []
    assert check(engine, T0 + 4 * DAY, devices) == []
