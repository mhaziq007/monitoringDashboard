"""Navigation from saved configuration and existing agent reports. No probes."""

import json
import sqlite3
from contextlib import closing

import authelia
import backrest
import certcheck
import crowdsec
import dnscheck
import downloads
import explo
import immich
import jellyfin
import navidrome
import netalertx
import ollama
import omniroute
import openwebui
import router
import scrutiny
import seerr
import speedtest
import tdarr


def pages(db_path, admin, services, locator):
    """Read only integration rows, using the same readiness rules as the pollers."""
    groups = {
        "music": (navidrome, explo),
        "media": (immich, jellyfin, seerr, tdarr),
        "ai": (omniroute, openwebui, ollama),
        "network": (router, netalertx, speedtest),
        "health": (scrutiny, backrest, dnscheck),
        "security": (crowdsec, authelia) if admin else (),
    }

    def key(module):
        return "dns" if module is dnscheck else module.__name__

    keys = [key(m) for modules in groups.values() for m in modules] + ["downloads", "certs"]
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT key, value FROM settings WHERE key IN ("
                            + ",".join("?" for _ in keys) + ")", keys)
        saved = {}
        for name, value in rows:
            # A damaged integration row must not prevent sign-in or access to Settings.
            try:
                settings = json.loads(value)
            except (TypeError, ValueError):
                continue
            if isinstance(settings, dict):
                saved[name] = settings

    result = {
        page: [key(m) for m in modules if m.ready({**m.DEFAULT_SETTINGS, **saved.get(key(m), {})})]
        for page, modules in groups.items()
    }
    transfer = {**downloads.DEFAULT_SETTINGS, **saved.get("downloads", {})}
    transfer["qbit"] = {**downloads.DEFAULT_QBIT, **(transfer.get("qbit") or {})}
    if downloads.qbit_ready(transfer) or any(downloads.app_ready(a) for a in transfer["apps"]):
        result["media"].append("downloads")
    certs = {**certcheck.DEFAULT_SETTINGS, **saved.get("certs", {})}
    if certs["enabled"] and certcheck.targets(services, certs["hosts"]):
        result["health"].append("certs")
    result["security"].append("sessions")
    if admin and locator.info():
        result["security"].append("geo")
    return result


def add_reports(result, devices, drives=False):
    # Read the live device dictionary on the event loop, not in the DB thread.
    if any(d.get("gpu") for d in devices.values()):
        result["ai"].append("gpu")
    if any(isinstance(d.get("tailscale"), dict) for d in devices.values()):
        result["network"].append("tailscale")
    if any(d.get("vpn_checks") for d in devices.values()):
        result["health"].append("vpn")
    if drives:
        result["health"].append("drives")
