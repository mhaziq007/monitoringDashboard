"""Network checks: DNS health (dnscheck.py), certificate expiry (certcheck.py)
and the agent's VPN leak check, with their settings and alerts."""

import asyncio
import base64
import json
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import agent
import alerting
import certcheck
import dnscheck
import main

PASSWORD = "first-password"
NAME = "dashboard.home.example"


# --- A stand-in DNS server ------------------------------------------------------------

class FakeDns:
    """Answers A queries on 127.0.0.1 with `self.answers` (or an error code)."""

    def __init__(self):
        self.answers = ["192.168.0.104"]
        self.rcode = 0
        self.silent = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                data, peer = self.sock.recvfrom(512)
            except OSError:
                return
            if self.silent:
                continue
            qid = data[:2]
            question = data[12:]
            header = qid + struct.pack(">HHHHH", 0x8180 | self.rcode, 1,
                                       0 if self.rcode else len(self.answers), 0, 0)
            # Each answer points back at the question's name (compression).
            answers = b"".join(b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(a)
                               for a in ([] if self.rcode else self.answers))
            self.sock.sendto(header + question + answers, peer)

    def close(self):
        self.sock.close()


@pytest.fixture
def dns(monkeypatch):
    fake = FakeDns()
    monkeypatch.setattr(dnscheck, "DNS_PORT", fake.port)
    monkeypatch.setattr(dnscheck, "TIMEOUT", 0.3)
    yield fake
    fake.close()


class FakeAdGuard:
    def __init__(self):
        self.protection = True
        ag = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                good = "Basic " + base64.b64encode(b"admin:ag-pass").decode()
                if self.headers.get("Authorization") != good:
                    self.send_response(401)
                    self.end_headers()
                    return
                body = {"/control/status": {"protection_enabled": ag.protection, "version": "v0.107.70"},
                        "/control/stats": {"num_dns_queries": 2000, "num_blocked_filtering": 300,
                                           "avg_processing_time": 0.0042, "time_units": "hours",
                                           "dns_queries": [0] * 24,
                                           "top_clients": [{"192.168.0.111": 900}, {"192.168.0.104": 500}],
                                           "top_blocked_domains": [{"ads.example": 120}]}}.get(self.path)
                self.send_response(200 if body else 404)
                self.end_headers()
                self.wfile.write(json.dumps(body or {}).encode())

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def adguard():
    fake = FakeAdGuard()
    yield fake
    fake.close()


@pytest.fixture
def c(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "history.db"))
    main.init_db()
    main.dns_status.reset()
    main.cert_status.reset()
    main.alert_engine.active.clear()
    main.alert_engine.pending.clear()
    monkeypatch.setattr(main, "services_list", [])

    async def no_delivery(title, message, tone):
        pass
    monkeypatch.setattr(main, "deliver", no_delivery)
    client = TestClient(main.app)
    token = client.post("/api/auth/register", json={"username": "admin", "password": PASSWORD}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client


# --- DNS ------------------------------------------------------------------------------

def test_a_query_round_trip(dns):
    answers, ms = dnscheck.query("127.0.0.1", NAME)
    assert answers == ["192.168.0.104"] and ms >= 0
    dns.answers = ["10.0.0.1", "10.0.0.2"]
    assert dnscheck.query("127.0.0.1", NAME)[0] == ["10.0.0.1", "10.0.0.2"]


def test_dns_errors_explain_themselves(dns):
    dns.rcode = 3
    with pytest.raises(dnscheck.DnsError, match="NXDOMAIN"):
        dnscheck.query("127.0.0.1", NAME)
    dns.rcode, dns.silent = 0, True
    with pytest.raises(dnscheck.DnsError, match="no answer"):
        dnscheck.query("127.0.0.1", NAME)
    with pytest.raises(dnscheck.DnsError):
        dnscheck.build_query("bad..name", 1)


def test_server_lines_and_expected_addresses_are_validated():
    servers = dnscheck.parse_servers("griffin 192.168.0.105 http://192.168.0.105/\n# a note\n\nnorbert3 192.168.0.108")
    assert servers == [{"label": "griffin", "address": "192.168.0.105", "admin_url": "http://192.168.0.105"},
                       {"label": "norbert3", "address": "192.168.0.108", "admin_url": ""}]
    assert dnscheck.format_servers(servers) == "griffin 192.168.0.105 http://192.168.0.105\nnorbert3 192.168.0.108"
    for bad in ("griffin", "griffin dns.example", "a 1.2.3.4 ftp://x", "a 1.2.3.4\nb 1.2.3.4"):
        with pytest.raises(ValueError):
            dnscheck.parse_servers(bad)
    assert dnscheck.parse_expect("192.168.0.104, 10.0.0.1") == ["192.168.0.104", "10.0.0.1"]
    with pytest.raises(ValueError):
        dnscheck.parse_expect("not-an-ip")


def test_wrong_answer_and_adguard_stats(dns, adguard):
    server = {"label": "griffin", "address": "127.0.0.1", "admin_url": adguard.url}
    good = dnscheck.check_server(server, NAME, ["192.168.0.104"], "admin", "ag-pass")
    assert good["ok"] and good["stats"]["blocked_percent"] == 15.0 and good["stats"]["protection"]
    assert good["stats"]["top_clients"][0] == {"name": "192.168.0.111", "count": 900}
    assert good["stats"]["avg_ms"] == 4.2 and good["stats"]["period_hours"] == 24
    dns.answers = ["161.33.80.100"]
    wrong = dnscheck.check_server(server, NAME, ["192.168.0.104"], "admin", "wrong")
    assert not wrong["ok"] and "expected 192.168.0.104" in wrong["error"]
    assert wrong["stats"] is None and "refused the login" in wrong["stats_error"]


def configure_dns(c, dns, adguard=None, **extra):
    line = f"griffin 127.0.0.1 {adguard.url}" if adguard else "griffin 127.0.0.1"
    body = {"enabled": True, "name": NAME, "expect": "192.168.0.104", "servers": line,
            "username": "admin", "password": "ag-pass", **extra}
    response = c.put("/api/settings/dns", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_dns_settings_hide_the_password_and_are_audited(c, dns):
    assert c.put("/api/settings/dns", json={"servers": "x y"}).status_code == 400
    assert c.put("/api/settings/dns", json={"name": "a..b"}).status_code == 400
    view = configure_dns(c, dns)
    assert view["has_password"] and "password" not in view
    assert view["servers_text"] == "griffin 127.0.0.1" and view["expect_text"] == "192.168.0.104"
    kept = c.put("/api/settings/dns", json={"username": "admin", "password": None}).json()
    assert kept["has_password"] and dnscheck.read_settings(main.DB_PATH)["password"] == "ag-pass"
    log = c.get("/api/audit").json()
    assert log[0]["event"] == "dns_check_changed" and "ag-pass" not in json.dumps(log)
    assert c.get("/api/netchecks").json()["dns"]["servers"][0]["ok"]


def test_dns_test_uses_typed_values_unsaved(c, dns):
    result = c.post("/api/dns/test", json={"name": NAME, "expect": "10.9.9.9", "servers": "x 127.0.0.1"})
    assert result.status_code == 200 and "expected 10.9.9.9" in result.json()["servers"][0]["error"]
    assert not dnscheck.read_settings(main.DB_PATH)["servers"]


def test_dns_alerts_after_two_bad_checks_and_resolves(c, dns):
    configure_dns(c, dns)
    dns.answers = ["161.33.80.100"]
    asyncio.run(main.poll_dns())
    assert "dns:127.0.0.1" not in main.alert_engine.active
    asyncio.run(main.poll_dns())
    alert = main.alert_engine.active["dns:127.0.0.1"]
    assert alert["severity"] == "crit" and "wrong address" in alert["title"]
    dns.answers = ["192.168.0.104"]
    asyncio.run(main.poll_dns())
    assert "dns:127.0.0.1" not in main.alert_engine.active


def test_a_silent_server_says_not_answering(c, dns):
    configure_dns(c, dns)
    dns.silent = True
    asyncio.run(main.poll_dns())
    asyncio.run(main.poll_dns())
    assert "not answering" in main.alert_engine.active["dns:127.0.0.1"]["title"]
    c.put("/api/settings/dns", json={"enabled": False})
    assert not [k for k in main.alert_engine.active if k.startswith("dns:")]


def test_adguard_protection_off_alerts_after_it_holds():
    engine = alerting.AlertEngine(0)
    status = dnscheck.Status()
    status.configured, status.name = True, NAME
    result = {"label": "griffin", "address": "192.168.0.105", "ok": True, "answers": ["192.168.0.104"],
              "error": "", "stats": {"protection": False}, "stats_error": ""}
    status.update([dict(result)], 0)
    assert not engine.check_dns(0, status, 2, 900)
    status.update([dict(result)], 600)
    assert not engine.check_dns(600, status, 2, 900)
    status.update([dict(result)], 900)
    (kind, alert), = engine.check_dns(900, status, 2, 900)
    assert kind == "fired" and "protection switched off" in alert["title"]
    status.update([{**result, "stats": None, "stats_error": "down"}], 1200)
    assert not engine.check_dns(1200, status, 2, 900)   # unknown: kept as it was
    status.update([{**result, "stats": {"protection": True}}], 1500)
    (kind, _), = engine.check_dns(1500, status, 2, 900)
    assert kind == "resolved"


# --- Certificates ---------------------------------------------------------------------

def test_targets_and_extra_hosts():
    services = [{"url": "https://jellyfin.home.example"}, {"url": "http://192.168.0.104:8096"},
                {"url": "https://kuma.home.example/dashboard"}, {"url": "https://jellyfin.home.example/web"},
                {"url": "https://box.example:8443"}]
    extra = certcheck.parse_hosts("photos.example.com\nhttps://vault.example.com:8443/x, photos.example.com")
    assert extra == ["photos.example.com", "vault.example.com:8443"]
    assert certcheck.targets(services, extra) == [
        ("jellyfin.home.example", 443), ("kuma.home.example", 443), ("box.example", 8443),
        ("photos.example.com", 443), ("vault.example.com", 8443)]
    with pytest.raises(ValueError):
        certcheck.parse_hosts("ftp://x")


def test_unreachable_host_is_reported_not_raised():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()   # nothing listens here now
    result = certcheck.check("127.0.0.1", port, timeout=1)
    assert result["state"] == "unreachable" and result["error"]


def ok(host, serial="A1", days=60, now=0, subject="*.home.example"):
    return {"host": host, "port": 443, "state": "ok", "error": "", "subject": subject,
            "issuer": "Let's Encrypt", "serial": serial, "not_after": now + days * 86400}


def test_hosts_sharing_a_certificate_are_grouped():
    summary = certcheck.summarise([
        ok("a.home.example"), ok("b.home.example"), ok("vault.example", "B2", 10, subject="vault.example"),
        {"host": "nas", "port": 443, "state": "untrusted", "error": "self-signed", "subject": "",
         "issuer": "", "serial": "", "not_after": None}], 0)
    assert [c["subject"] for c in summary["certs"]] == ["vault.example", "*.home.example"]
    assert summary["certs"][1]["hosts"] == ["a.home.example", "b.home.example"]
    assert summary["problems"] == [{"host": "nas", "state": "untrusted", "error": "self-signed"}]


def cert_status(results, now):
    status = certcheck.Status()
    status.configured = True
    status.update(certcheck.summarise(results, now), now)
    return status


def test_expiring_certificate_warns_then_goes_crit_and_resolves_on_renewal():
    engine = alerting.AlertEngine(0)
    assert not engine.check_certs(0, cert_status([ok("a.home.example", days=30)], 0), 14, 3)
    (kind, alert), = engine.check_certs(0, cert_status([ok("a.home.example", days=10)], 0), 14, 3)
    assert kind == "fired" and alert["severity"] == "warn" and "expires in 10 days" in alert["title"]
    (kind, _), = engine.check_certs(0, cert_status([ok("a.home.example", serial="NEW", days=89)], 0), 14, 3)
    assert kind == "resolved"
    engine2 = alerting.AlertEngine(0)
    (_, alert), = engine2.check_certs(0, cert_status([ok("a.home.example", days=2)], 0), 14, 3)
    assert alert["severity"] == "crit"


def test_untrusted_never_alerts_but_expired_does():
    engine = alerting.AlertEngine(0)
    bad = lambda state: {"host": "x.example", "port": 443, "state": state, "error": "boom", "subject": "",
                         "issuer": "", "serial": "", "not_after": None}
    assert not engine.check_certs(0, cert_status([bad("untrusted")], 0), 14, 3)
    (kind, alert), = engine.check_certs(0, cert_status([bad("expired")], 0), 14, 3)
    assert kind == "fired" and alert["severity"] == "crit" and "has expired" in alert["title"]
    assert not engine.check_certs(1, cert_status([bad("unreachable")], 1), 14, 3)   # kept
    (kind, _), = engine.check_certs(2, cert_status([ok("x.example", subject="x.example")], 2), 14, 3)
    assert kind == "resolved"


def test_cert_settings_and_view(c, monkeypatch):
    monkeypatch.setattr(main, "services_list", [{"url": "https://a.home.example"}])
    monkeypatch.setattr(certcheck, "check_all", lambda hosts: [ok(h) for h, _ in hosts])
    assert c.put("/api/settings/certs", json={"warn_days": 0}).status_code == 400
    view = c.put("/api/settings/certs", json={"hosts": "photos.example.com", "warn_days": 21}).json()
    assert view["hosts_text"] == "photos.example.com" and view["service_hosts"] == ["a.home.example"]
    certs = c.get("/api/netchecks").json()["certs"]
    assert certs["configured"] and certs["certs"][0]["hosts"] == ["a.home.example", "photos.example.com"]


# --- VPN ------------------------------------------------------------------------------

def device(now, checks):
    return {"last_seen": now, "vpn_checks": checks}


def vpn(vpn_ip="103.1.1.1", home_ip="110.2.2.2", error=None):
    return {"container": "gluetun", "vpn_ip": vpn_ip, "vpn_loc": "AU", "home_ip": home_ip,
            "routed": ["prowlarr", "qbittorrent"], "error": error}


def test_a_leak_alerts_at_once_and_resolves():
    engine = alerting.AlertEngine(0)
    assert not engine.check_vpn(100, {"drogon": device(100, [vpn()])}, 600)
    (kind, alert), = engine.check_vpn(200, {"drogon": device(200, [vpn(vpn_ip="110.2.2.2")])}, 600)
    assert kind == "fired" and alert["severity"] == "crit" and "prowlarr, qbittorrent" in alert["title"]
    (kind, _), = engine.check_vpn(300, {"drogon": device(300, [vpn()])}, 600)
    assert kind == "resolved"


def test_no_tunnel_alerts_after_it_holds_and_unknown_home_is_no_leak():
    engine = alerting.AlertEngine(0)
    down = {"drogon": device(100, [vpn(vpn_ip=None, error="tunnel down")])}
    assert not engine.check_vpn(100, down, 600)
    down["drogon"]["last_seen"] = 700
    (kind, alert), = engine.check_vpn(700, down, 600)
    assert kind == "fired" and "no VPN connection" in alert["title"] and "tunnel down" in alert["message"]
    assert not engine.check_vpn(800, {"drogon": device(800, [vpn(vpn_ip=None, home_ip=None)])}, 600)
    events = engine.check_vpn(900, {"drogon": device(900, [vpn(home_ip=None)])}, 600)
    assert [k for k, _ in events] == ["resolved"]   # reconnected; home unknown is not a leak


def test_vpn_alerts_drop_when_the_container_goes():
    engine = alerting.AlertEngine(0)
    engine.check_vpn(1, {"drogon": device(1, [vpn(vpn_ip="110.2.2.2")])}, 600)
    (kind, _), = engine.check_vpn(2, {"drogon": device(2, [])}, 600)
    assert kind == "dropped"


def test_agent_reads_both_addresses_and_what_is_routed(monkeypatch):
    calls = []

    class Done:
        def __init__(self, out, code=0):
            self.stdout, self.returncode = out, code

    def fake_docker(*args, timeout=15):
        calls.append(args)
        if args[:2] == ("inspect", "--format") and args[2].startswith("{{.Id}}"):
            return Done("abc123\ttrue\n")
        if args == ("ps", "-q"):
            return Done("abc123\ndef456\nfff789\n")
        if args[0] == "inspect":
            return Done("/gluetun\tbridge\n/qbittorrent\tcontainer:abc123\n/prowlarr\tcontainer:abc123\n")
        if args[0] == "exec":
            return Done("fl=1\nip=103.1.1.1\nloc=AU\n")
        return Done("", 1)

    monkeypatch.setattr(agent, "_docker", fake_docker)
    result = agent.check_vpn_container("gluetun", "110.2.2.2")
    assert result["vpn_ip"] == "103.1.1.1" and result["vpn_loc"] == "AU"
    assert result["routed"] == ["prowlarr", "qbittorrent"] and result["error"] is None
    no_home = agent.check_vpn_container("gluetun", None)
    assert "own public address" in no_home["error"]


def test_agent_picks_gluetun_containers(monkeypatch):
    class Done:
        returncode, stdout = 0, "gluetun\tqmcgaw/gluetun:latest\njellyfin\tjellyfin/jellyfin\n"
    monkeypatch.setattr(agent, "_docker", lambda *a, **k: Done())
    monkeypatch.setattr(agent, "VPN_CONTAINERS", "auto")
    assert agent.vpn_container_names() == ["gluetun"]
    monkeypatch.setattr(agent, "VPN_CONTAINERS", "off")
    assert agent.vpn_container_names() == []
    monkeypatch.setattr(agent, "VPN_CONTAINERS", "vpn1, vpn2")
    assert agent.vpn_container_names() == ["vpn1", "vpn2"]
    assert agent.parse_trace("ip=1.2.3.4\nloc=AU\n") == {"ip": "1.2.3.4", "loc": "AU"}
