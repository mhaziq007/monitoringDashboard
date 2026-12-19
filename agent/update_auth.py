"""Authenticated HTTP for private agent traffic. No shared dashboard bearer keys."""
import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

REPORT = "/api/report"
PROGRESS = "/api/updater/progress"
HEADER = "X-Wyrmwatch-Auth"
PREFIX = "ww1_"
SKEW = 90
NETWORKS = tuple(map(ipaddress.ip_network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7",
)))


def private_ip(host):
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in block for block in NETWORKS)


def private_http(url):
    try:
        origin = urlsplit(url)
        return (origin.scheme == "http" and origin.username is None and not origin.query
                and not origin.fragment and private_ip(origin.hostname) and origin.port != 0)
    except ValueError:
        return False


def mac(key, label, data):
    return hmac.digest(key.encode("ascii"), b"wyrmwatch/1/" + label.encode("ascii") + b"\n" + data, "sha256")


def sign(key, path, body):
    nonce = f"{int(time.time())}.{secrets.token_hex(16)}"
    return nonce + "." + mac(key, "POST " + path + " " + nonce, body).hex()


def validate(key, path, body, header):
    if not re.fullmatch(r"[0-9]{10}\.[0-9a-f]{32}\.[0-9a-f]{64}", header):
        return False
    nonce, signature = header.rsplit(".", 1)
    if abs(time.time() - int(nonce[:10])) > SKEW:
        return False
    return hmac.compare_digest(mac(key, "POST " + path + " " + nonce, body).hex(), signature)


def reply_signature(key, challenge, body):
    return mac(key, "reply " + challenge, body).hex()


def job_token(key, challenge):
    # The bearer token never crosses the HTTP connection.
    return base64.urlsafe_b64encode(mac(key, "progress", challenge.encode("ascii"))).decode().rstrip("=")


def progress_key(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def post(url, path, key, payload, timeout):
    origin = urlsplit(url)
    if origin.path != path or not (private_http(url) or (
        origin.scheme == "https" and origin.hostname and origin.username is None
        and not origin.query and not origin.fragment
    ) or (origin.scheme == "http" and origin.hostname in ("127.0.0.1", "::1")
          and origin.username is None and not origin.query and not origin.fragment)):
        raise ValueError("Authenticated HTTP requires a private LAN or Tailscale IP")
    signature = sign(key, path, payload)
    req = Request(url, data=payload, headers={"Content-Type": "application/json", HEADER: signature})
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
        data = response.read(65537)
        proof = response.headers.get(HEADER, "")
        if (len(data) > 65536 or response.status != 200 or not re.fullmatch("[0-9a-f]{64}", proof)
                or not hmac.compare_digest(reply_signature(key, signature, data), proof)):
            raise ValueError("Dashboard response authentication failed")
        return data, signature
