"""Disk forecasts, drive health, DNS, certificates, CrowdSec, the map, Tailscale and Dozzle.

Endpoints only: shared state and helpers live in main.py and are read
from it at call time.
"""

import asyncio
import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List

from fastapi import APIRouter, Request, Query, HTTPException, Depends

import audit
import certcheck
import crowdsec
import dnscheck
import drives
import geo
import alerting
import scrutiny

import main

router = APIRouter()

# --- Disk forecasts and drive health -------------------------------------------------

@router.get("/api/disks/forecast")
async def get_disk_forecasts(current_user: str = Depends(main.get_current_user)):
    """{hostname: {mount: {"status": "learning" | "stable" | "filling", "days_left",
    "full_at", "rate_per_day", "based_on_hours"}}}, refreshed hourly."""
    return main.known_forecasts()

def _drive_view(drive: dict) -> dict:
    return {**drive, "node": scrutiny.match_host(drive["host"], list(main.devices))}

@router.get("/api/drives")
async def get_drives(current_user: str = Depends(main.get_current_user)):
    """Drive health from the source in use (drives.py). With Scrutiny, "node" is
    the dashboard node the drive's host ID matched, or null. "compare" lists
    where the two disagree while both are running."""
    settings, source = await asyncio.to_thread(lambda: (scrutiny.read_settings(main.DB_PATH),
                                                        drives.read_source(main.DB_PATH)))
    health, theirs = main.drive_health, [_drive_view(d) for d in main.scrutiny_status.drives]
    out = {"source": source["source"], "url": settings["url"] if source["scrutiny"] else "",
           "problems": health.problems(),
           "compare": health.compare(theirs) if source["scrutiny"] and theirs and health.any() else None}
    if source["source"] == "scrutiny":
        return {**out, "status": main.scrutiny_status.public(), "drives": theirs}
    trends = await asyncio.to_thread(drives.read_trends, main.DB_PATH)
    return {**out, "status": health.status(), "drives": health.view(trends)}

@router.get("/api/settings/drives")
async def get_drive_settings(current_user: str = Depends(main.require_admin)):
    """{"source": "scrutiny" | "agents", "scrutiny": whether it is connected}."""
    return await asyncio.to_thread(drives.read_source, main.DB_PATH)

@router.put("/api/settings/drives")
async def set_drive_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    source = payload.get("source")
    if source not in drives.SOURCES:
        raise HTTPException(status_code=400, detail="source must be scrutiny or agents")
    before = await asyncio.to_thread(drives.read_source, main.DB_PATH)
    if source == "scrutiny" and not before["scrutiny"]:
        raise HTTPException(status_code=400, detail="Connect Scrutiny first")
    await asyncio.to_thread(drives.write_source, main.DB_PATH, source)
    if source != before["source"]:
        await main.audit_event(request, "drives_changed", username=current_user, actor=current_user,
                               detail=f"drive health from {source}")
        await (main.poll_scrutiny() if source == "scrutiny" else main.check_drives_now())
    return {**before, "source": source}

def _drive_named(payload: dict):
    node, key = payload.get("node"), payload.get("id")
    if not isinstance(node, str) or not isinstance(key, str):
        raise HTTPException(status_code=400, detail="Give the drive's node and id")
    record = (main.drive_health.records.get(node) or {}).get(key)
    if record is None:
        raise HTTPException(status_code=404, detail="Unknown drive")
    return node, key, f"{node} /dev/{record['data'].get('name')}"

@router.post("/api/drives/accept")
async def accept_drive(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"node": "griffin", "id": "0x5000...", "accepted": true}: take its counters
    as they are, so it alerts only when they get worse. false undoes that."""
    accepted = payload.get("accepted", True)
    if not isinstance(accepted, bool):
        raise HTTPException(status_code=400, detail="accepted must be true or false")
    node, key, name = _drive_named(payload)
    main.drive_health.accept(node, key, accepted)
    if accepted:
        for alert in (f"drive:{node}:{key}", f"drive:{node}:{key}:warn"):
            await main.handle_alert_events(main.alert_engine.dismiss(time.time(), alert))
    await main.audit_event(request, "drives_changed", username=current_user, actor=current_user,
                           detail=f"{name}: {'accepted as it is' if accepted else 'judged from zero again'}")
    await main.check_drives_now()
    return {"status": "ok"}

@router.post("/api/drives/remove")
async def remove_drive(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"node", "id"}: stop watching a drive that is no longer there."""
    node, key, name = _drive_named(payload)
    if not main.drive_health.remove(node, key):
        raise HTTPException(status_code=409, detail="That drive is still being reported")
    await main.audit_event(request, "drives_changed", username=current_user, actor=current_user,
                           detail=f"{name}: no longer watched")
    await main.check_drives_now()
    return {"status": "ok"}

def no_login_in_link(url: str):
    """Scrutiny's and Dozzle's addresses are shown to every signed-in account,
    viewers included, as links: a user:password@ in one would be shown too."""
    if "@" in urllib.parse.urlsplit(url.strip()).netloc:
        raise HTTPException(status_code=400, detail="Leave the user name and password out of the address: "
                                                    "every account, read-only ones too, is shown it as a link")

def _scrutiny_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "url" in payload:
        url = payload["url"]
        if not isinstance(url, str) or len(url) > 300 or not (
                url.strip() == "" or (url.strip().startswith(("http://", "https://"))
                                      and urllib.parse.urlsplit(url.strip()).hostname)):
            raise HTTPException(status_code=400, detail="Scrutiny's URL must start with http:// or https://")
        no_login_in_link(url)
        out["url"] = url.strip().rstrip("/")
    return out

@router.get("/api/settings/scrutiny")
async def get_scrutiny_settings(current_user: str = Depends(main.require_admin)):
    return await asyncio.to_thread(scrutiny.read_settings, main.DB_PATH)

@router.put("/api/settings/scrutiny")
async def set_scrutiny_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled": true, "url": "http://192.168.0.105:8080"}: the fields present change."""
    change = _scrutiny_fields(payload)
    async with main._scrutiny_settings_lock:
        def apply():
            settings = scrutiny.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            scrutiny.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "scrutiny_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
        await main.poll_scrutiny()
    return settings

@router.post("/api/scrutiny/test")
async def test_scrutiny(payload: dict, current_user: str = Depends(main.require_admin)):
    """Read Scrutiny at the typed URL (or the saved one): {"ok": true, "drives": 4, "failing": 0}."""
    url = _scrutiny_fields({"url": payload.get("url") or ""}).get("url") \
        or (await asyncio.to_thread(scrutiny.read_settings, main.DB_PATH))["url"]
    if not url:
        raise HTTPException(status_code=400, detail="Enter Scrutiny's URL first")
    try:
        drives = scrutiny.parse(await asyncio.to_thread(scrutiny.fetch_summary, url))
    except scrutiny.ScrutinyError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "drives": len(drives), "failing": sum(d["failing"] for d in drives)}

# --- Network checks: DNS, certificates, VPN -------------------------------------------

def vpn_view() -> List[dict]:
    """Every VPN container the agents report, with the node and a verdict."""
    out = []
    now = time.time()
    for host, device in main.devices.items():
        for check in device.get("vpn_checks") or []:
            if not isinstance(check, dict) or not check.get("container"):
                continue
            vpn_ip, home_ip = check.get("vpn_ip"), check.get("home_ip")
            if not vpn_ip:
                verdict = "down"
            elif not home_ip:
                verdict = "unknown"
            else:
                verdict = "leak" if vpn_ip == home_ip else "ok"
            out.append({"host": host, "container": str(check["container"]), "verdict": verdict,
                        "vpn_ip": vpn_ip, "vpn_loc": check.get("vpn_loc"), "home_ip": home_ip,
                        "routed": [str(r) for r in check.get("routed") or []],
                        "error": check.get("error") or "",
                        "stale": now - device.get("last_seen", 0) >= alerting.OFFLINE_AFTER})
    return out

@router.get("/api/netchecks")
async def get_netchecks(current_user: str = Depends(main.get_current_user)):
    """DNS servers, certificates and VPN containers, as last checked."""
    cert_settings = await asyncio.to_thread(certcheck.read_settings, main.DB_PATH)
    certs = {**main.cert_status.public(time.time()), "warn_days": cert_settings["warn_days"]}
    return {"dns": main.dns_status.public(), "certs": certs, "vpn": vpn_view()}

def _dns_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    try:
        if "name" in payload:
            name = payload["name"]
            if not isinstance(name, str) or len(name.strip()) > 253:
                raise ValueError("Enter a name to look up")
            name = name.strip().rstrip(".").lower()
            if name:
                dnscheck.build_query(name, 0)   # raises on an invalid name
            out["name"] = name
        if "expect" in payload:
            if not isinstance(payload["expect"], str):
                raise ValueError("The expected address must be text")
            out["expect"] = dnscheck.parse_expect(payload["expect"])
        if "servers" in payload:
            if not isinstance(payload["servers"], str):
                raise ValueError("Servers must be text, one per line")
            out["servers"] = dnscheck.parse_servers(payload["servers"])
    except (ValueError, dnscheck.DnsError) as e:
        raise HTTPException(status_code=400, detail=str(e))
    if "username" in payload:
        if not isinstance(payload["username"], str) or len(payload["username"]) > 128:
            raise HTTPException(status_code=400, detail="That username is too long")
        out["username"] = payload["username"].strip()
    if payload.get("password") is not None:
        if not isinstance(payload["password"], str) or len(payload["password"]) > 256:
            raise HTTPException(status_code=400, detail="That password is too long")
        out["password"] = payload["password"]
    return out

def _dns_settings_view(settings: dict) -> dict:
    view = dnscheck.public_settings(settings)
    view["servers_text"] = dnscheck.format_servers(settings["servers"])
    view["expect_text"] = ", ".join(settings["expect"])
    return view

@router.get("/api/settings/dns")
async def get_dns_settings(current_user: str = Depends(main.require_admin)):
    return _dns_settings_view(await asyncio.to_thread(dnscheck.read_settings, main.DB_PATH))

@router.put("/api/settings/dns")
async def set_dns_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "name", "expect", "servers", "username", "password"}: the
    fields present change; expect and servers are text as typed in the form.
    A password of null (or absent) keeps the stored one; "" clears it."""
    change = _dns_fields(payload)
    async with main._dns_settings_lock:
        def apply():
            settings = dnscheck.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            dnscheck.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "dns_check_changed", username=current_user, actor=current_user,
                          detail=", ".join("AdGuard password" if k == "password" else k for k in changed))
        await main.poll_dns()
    return _dns_settings_view(settings)

@router.post("/api/dns/test")
async def test_dns(payload: dict, current_user: str = Depends(main.require_admin)):
    """Check the servers as typed in the form, unsaved; a blank password uses
    the saved one. Returns each server's result."""
    saved = await asyncio.to_thread(dnscheck.read_settings, main.DB_PATH)
    typed = _dns_fields({k: v for k, v in payload.items() if k != "enabled"})
    settings = {**saved, **{k: v for k, v in typed.items() if k != "password" or v}}
    if not settings["name"] or not settings["servers"]:
        raise HTTPException(status_code=400, detail="Enter a name to look up and at least one server")
    return {"servers": await asyncio.to_thread(main._run_dns_checks, settings)}

def _cert_fields(payload: dict) -> dict:
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "hosts" in payload:
        if not isinstance(payload["hosts"], str):
            raise HTTPException(status_code=400, detail="Hosts must be text, one per line")
        try:
            out["hosts"] = certcheck.parse_hosts(payload["hosts"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    if "warn_days" in payload:
        low, high = certcheck.WARN_DAYS_RANGE
        days = payload["warn_days"]
        if not isinstance(days, int) or isinstance(days, bool) or not low <= days <= high:
            raise HTTPException(status_code=400, detail=f"Warn between {low} and {high} days ahead")
        out["warn_days"] = days
    return out

@router.get("/api/settings/certs")
async def get_cert_settings(current_user: str = Depends(main.require_admin)):
    settings = await asyncio.to_thread(certcheck.read_settings, main.DB_PATH)
    return {**settings, "hosts_text": "\n".join(settings["hosts"]),
            "service_hosts": [f"{h}" if p == 443 else f"{h}:{p}"
                              for h, p in certcheck.targets(main.services_list, [])]}

@router.put("/api/settings/certs")
async def set_cert_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "hosts" (text, one per line), "warn_days"}: the fields present change."""
    change = _cert_fields(payload)
    async with main._cert_settings_lock:
        def apply():
            settings = certcheck.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            certcheck.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "cert_check_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
        await main.poll_certs()
    return await get_cert_settings(current_user)

# --- CrowdSec (admins only) --------------------------------------------------------

@router.get("/api/crowdsec")
async def get_crowdsec(limit: int = Query(200, ge=1, le=1000), current_user: str = Depends(main.require_admin)):
    """The latest poll, the active bans (latest-expiring first), new bans over
    time, and which banned addresses also failed to sign in here (7 days)."""
    now = time.time()
    settings = await asyncio.to_thread(crowdsec.read_settings, main.DB_PATH)
    tried = await asyncio.to_thread(audit.failing_ips, main.DB_PATH, now - 7 * 86400)
    bans = main.crowdsec_status.bans
    return {
        "settings": crowdsec.public_settings(settings),
        "status": main.crowdsec_status.public(),
        "active": len(bans),
        "bans": await asyncio.to_thread(
            main.with_locations, [{**b, "tried_dashboard": b["value"] in tried} for b in bans[:limit]], "value"),
        "tried_dashboard": sorted({b["value"] for b in bans if b["value"] in tried}),
        "history": await asyncio.to_thread(crowdsec.history, main.DB_PATH, now),
    }

# --- The map: where addresses are (geo.py) -------------------------------------------

GEO_LAYERS = {
    "bans": "Active CrowdSec bans",
    "bans_30d": "CrowdSec bans, last 30 days",
    "failures": "Failed sign-ins, last 30 days",
    "signins": "Sign-ins, last 30 days",
}

def _geo_counts(layer: str, now: float) -> Dict[str, int]:
    month = now - 30 * 86400
    if layer == "bans":
        counts: Dict[str, int] = {}
        for ban in main.crowdsec_status.bans:
            if ban["scope"].lower() == "ip":
                counts[ban["value"]] = counts.get(ban["value"], 0) + 1
        return counts
    if layer == "bans_30d":
        return crowdsec.counts_by_ip(main.DB_PATH, month)
    if layer == "failures":
        return audit.counts_by_ip(main.DB_PATH, ("login_failed", "login_locked", "password_check_failed"), month)
    return audit.counts_by_ip(main.DB_PATH, ("login_ok",), month)

@router.get("/api/geo")
async def get_geo(layer: str = "bans", current_user: str = Depends(main.require_admin)):
    """Addresses of one layer grouped by country and by place, for the map."""
    if layer not in GEO_LAYERS:
        raise HTTPException(status_code=400, detail=f"layer must be one of: {', '.join(GEO_LAYERS)}")

    def build():
        info = main.locator.info()
        counts = _geo_counts(layer, time.time())
        grouped = geo.aggregate(main.locator, counts) if info else {
            "countries": {}, "points": [], "unlocated": sum(counts.values()), "total": sum(counts.values())}
        return {"layer": layer, "label": GEO_LAYERS[layer], "database": info, **grouped}

    return await asyncio.to_thread(build)

def _crowdsec_fields(payload: dict) -> dict:
    """Validated changes from a settings payload; only the fields present."""
    out = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        out["enabled"] = payload["enabled"]
    if "url" in payload:
        url = payload["url"]
        if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="The LAPI URL must start with http:// or https://")
        out["url"] = url.strip().rstrip("/")
    if payload.get("key") is not None:
        key = payload["key"]
        if not isinstance(key, str) or len(key) > 256 or any(c.isspace() for c in key.strip()):
            raise HTTPException(status_code=400, detail="That does not look like a bouncer key")
        out["key"] = key.strip()
    if "spike" in payload:
        low, high = crowdsec.SPIKE_RANGE
        spike = payload["spike"]
        if not isinstance(spike, int) or isinstance(spike, bool) or not low <= spike <= high:
            raise HTTPException(status_code=400, detail=f"The spike threshold must be {low} to {high} bans")
        out["spike"] = spike
    return out

@router.get("/api/settings/crowdsec")
async def get_crowdsec_settings(current_user: str = Depends(main.require_admin)):
    return crowdsec.public_settings(await asyncio.to_thread(crowdsec.read_settings, main.DB_PATH))

@router.put("/api/settings/crowdsec")
async def set_crowdsec_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled", "url", "key", "spike"}: the fields present change. A key of
    null (or absent) keeps the stored one; "" clears it."""
    change = _crowdsec_fields(payload)
    async with main._crowdsec_settings_lock:
        def apply():
            settings = crowdsec.read_settings(main.DB_PATH)
            changed = [k for k, v in change.items() if settings.get(k) != v]
            settings.update(change)
            crowdsec.write_settings(main.DB_PATH, settings)
            return settings, changed
        settings, changed = await asyncio.to_thread(apply)
    if changed:
        await main.audit_event(request, "crowdsec_changed", username=current_user, actor=current_user,
                          detail=", ".join("bouncer key" if k == "key" else k for k in changed))
        await main.poll_crowdsec()
    return crowdsec.public_settings(settings)

@router.post("/api/crowdsec/test")
async def test_crowdsec(payload: dict, current_user: str = Depends(main.require_admin)):
    """Try the LAPI with the typed URL and key, or the saved ones for any left blank."""
    typed = _crowdsec_fields({k: payload[k] for k in ("url", "key") if payload.get(k)})
    settings = {**await asyncio.to_thread(crowdsec.read_settings, main.DB_PATH), **typed}
    if not settings["url"] or not settings["key"]:
        raise HTTPException(status_code=400, detail="Enter the LAPI URL and a bouncer key first")
    try:
        raw = await asyncio.to_thread(crowdsec.fetch_decisions, settings["url"], settings["key"])
    except crowdsec.LapiError as e:
        raise HTTPException(status_code=502, detail=f"CrowdSec: {e}")
    return {"ok": True, "active": len(crowdsec.normalise(raw, time.time()))}

# --- Tailscale and Dozzle ------------------------------------------------------------

@router.get("/api/tailscale")
async def get_tailscale(current_user: str = Depends(main.get_current_user)):
    """Every machine on the tailnet as the agents see it, and the path to each
    from the hub (the dashboard's own machine): direct, relayed, idle or offline."""
    now = time.time()
    reports = {h: d["tailscale"] for h, d in main.devices.items()
               if isinstance(d.get("tailscale"), dict) and now - d.get("last_seen", 0) <= alerting.FRESH_WITHIN}
    hub = alerting.tailnet_hub(reports)
    links = alerting.hub_links(reports[hub], now) if hub else {}
    machines = sorted(alerting.tailnet_machines(reports).values(), key=lambda m: (m.get("name") or m["dns"]).lower())
    for m in machines:
        m.pop("own", None)
        m["hub"] = bool(hub) and m.get("node") == hub
        link = links.get(m["dns"])
        if link:
            m["link"] = {k: v for k, v in link.items() if k not in ("name", "phone")}
    pinged = [p.get("at") for p in (reports[hub].get("pings") or []) if isinstance(p, dict)] if hub else []
    return {"reporting": sorted(reports), "hub": hub, "measured_at": max(pinged, default=None),
            "machines": machines}

def read_dozzle() -> dict:
    conn = sqlite3.connect(main.DB_PATH)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'dozzle'").fetchone()
    finally:
        conn.close()
    return {"url": "", "match_host": True, **(json.loads(row[0]) if row else {})}

@router.get("/api/settings/dozzle")
async def get_dozzle(current_user: str = Depends(main.get_current_user)):
    """Where Dozzle is, for the "Logs" links beside each container (any account:
    the links are for everyone, and the address is no secret)."""
    return await asyncio.to_thread(read_dozzle)

@router.put("/api/settings/dozzle")
async def set_dozzle(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"url": "http://192.168.0.108:8888", "match_host": true}: "" turns the links off."""
    current = await asyncio.to_thread(read_dozzle)
    url = payload.get("url", current["url"])
    if not isinstance(url, str) or len(url) > 300:
        raise HTTPException(status_code=400, detail="The Dozzle address must start with http:// or https://")
    url = url.strip().rstrip("/")
    if url and not (url.startswith(("http://", "https://")) and urllib.parse.urlsplit(url).hostname):
        raise HTTPException(status_code=400, detail="The Dozzle address must start with http:// or https://")
    no_login_in_link(url)
    match_host = payload.get("match_host", current["match_host"])
    if not isinstance(match_host, bool):
        raise HTTPException(status_code=400, detail="match_host must be true or false")
    settings = {"url": url, "match_host": match_host}
    def save():
        conn = sqlite3.connect(main.DB_PATH)
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('dozzle', ?)", (json.dumps(settings),))
        finally:
            conn.close()
    await asyncio.to_thread(save)
    changed = [k for k in settings if settings[k] != current[k]]
    if changed:
        await main.audit_event(request, "dozzle_changed", username=current_user, actor=current_user,
                          detail=", ".join(c.replace("_", " ") for c in changed))
    return settings
