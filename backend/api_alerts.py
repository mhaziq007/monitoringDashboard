"""Alerts and their settings: notifications, reminders, the weekly report, mutes, disk thresholds, ignored units and the heartbeat.

Endpoints only: shared state and helpers live in main.py and are read
from it at call time.
"""

import asyncio
import json
import re
import sqlite3
import time
from typing import List, Optional

from fastapi import APIRouter, Request, HTTPException, Depends

import heartbeat
import alerting
import mutes

import main

router = APIRouter()

_disk_alerts_lock = asyncio.Lock()

_ignored_units_lock = asyncio.Lock()

@router.get("/api/settings/heartbeat")
async def get_heartbeat(current_user: str = Depends(main.require_admin)):
    """{"enabled", "has_url", "host", "status"}: the URL itself is never shown."""
    return heartbeat.public_settings(await asyncio.to_thread(heartbeat.read_settings, main.DB_PATH), main.heartbeat_status)

@router.put("/api/settings/heartbeat")
async def set_heartbeat(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"enabled": true, "url": "https://hc-ping.com/<uuid>"}: the fields present
    change; a url of null keeps the saved one and "" removes it."""
    change = {}
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
        change["enabled"] = payload["enabled"]
    url = payload.get("url")
    if url is not None:
        url = url.strip() if isinstance(url, str) else url
        if url != "" and not heartbeat.valid_url(url):
            raise HTTPException(status_code=400, detail="The ping URL must start with http:// or https://")
        change["url"] = url
    def apply():
        settings = heartbeat.read_settings(main.DB_PATH)
        changed = [k for k, v in change.items() if settings.get(k) != v]
        settings.update(change)
        if settings["enabled"] and not settings["url"]:
            raise HTTPException(status_code=400, detail="Enter the ping URL first")
        heartbeat.write_settings(main.DB_PATH, settings)
        return settings, changed
    settings, changed = await asyncio.to_thread(apply)
    if changed:
        main.heartbeat_status.__init__()   # a new URL starts with a clean slate, and is pinged on the next round
        await main.audit_event(request, "heartbeat_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed))
    return heartbeat.public_settings(settings, main.heartbeat_status)

@router.post("/api/heartbeat/test")
async def test_heartbeat(payload: dict, current_user: str = Depends(main.require_admin)):
    """Ping the typed URL (or the saved one) once: {"ok": true}, or 502 with why."""
    url = (payload.get("url") or "").strip() if isinstance(payload.get("url"), str) else ""
    if url and not heartbeat.valid_url(url):
        raise HTTPException(status_code=400, detail="The ping URL must start with http:// or https://")
    url = url or (await asyncio.to_thread(heartbeat.read_settings, main.DB_PATH))["url"]
    if not url:
        raise HTTPException(status_code=400, detail="Enter the ping URL first")
    try:
        await asyncio.to_thread(heartbeat.ping, url)
    except heartbeat.HeartbeatError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True, "host": heartbeat.host_of(url)}

@router.get("/api/settings/ignored-units")
async def get_ignored_units(current_user: str = Depends(main.get_current_user)):
    return await asyncio.to_thread(main.read_ignored_units)

@router.put("/api/settings/ignored-units")
async def set_ignored_unit(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"hostname": "griffin", "unit": "foo.service", "ignored": true}: a failed unit
    that should not alert (or should again). Ignoring closes its alert quietly."""
    hostname, unit, ignored = payload.get("hostname"), payload.get("unit"), payload.get("ignored")
    if not isinstance(hostname, str) or not 0 < len(hostname) <= 200 or not isinstance(unit, str) \
            or not re.fullmatch(r"[\w@:.\\-]{1,200}", unit) or not isinstance(ignored, bool):
        raise HTTPException(status_code=400, detail="Give hostname, a unit name and ignored: true or false")
    async with _ignored_units_lock:
        def apply():
            current = main.read_ignored_units()
            units = set(current.get(hostname) or [])
            (units.add if ignored else units.discard)(unit)
            if units:
                current[hostname] = sorted(units)
            else:
                current.pop(hostname, None)
            conn = sqlite3.connect(main.DB_PATH)
            try:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ignored_units', ?)",
                                 (json.dumps(current),))
            finally:
                conn.close()
            return current
        current = await asyncio.to_thread(apply)
    if ignored:
        await main.handle_alert_events(main.alert_engine.dismiss(time.time(), f"unit:{hostname}:{unit}", "ignored"))
    await main.audit_event(request, "units_changed", username=current_user, actor=current_user,
                      detail=f"{hostname}: {'ignored' if ignored else 'watching'} {unit}")
    return current

@router.get("/api/settings/disk-alerts")
async def get_disk_alerts(current_user: str = Depends(main.get_current_user)):
    return await asyncio.to_thread(main.read_disk_alerts)

@router.put("/api/settings/disk-alerts")
async def set_disk_alert(payload: dict, current_user: str = Depends(main.require_admin)):
    """Set one disk's threshold: a percent from 50 to 99, "off", or null for the default."""
    hostname, mount, trip = payload.get("hostname"), payload.get("mount"), payload.get("trip")
    if not isinstance(hostname, str) or not hostname or not isinstance(mount, str) or not mount:
        raise HTTPException(status_code=400, detail="hostname and mount are required")
    valid_percent = isinstance(trip, (int, float)) and not isinstance(trip, bool) and 50 <= trip <= 99
    if trip is not None and trip != "off" and not valid_percent:
        raise HTTPException(status_code=400, detail='trip must be 50-99, "off" or null')

    def write():
        alerts = main.read_disk_alerts()
        host = alerts.setdefault(hostname, {})
        if trip is None:
            host.pop(mount, None)
        else:
            host[mount] = trip
        if not host:
            alerts.pop(hostname)
        conn = sqlite3.connect(main.DB_PATH)
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('disk_alerts', ?)",
                         (json.dumps(alerts),))
        conn.close()
        return alerts

    # Read-modify-write: two changes at once must not drop one of them.
    async with _disk_alerts_lock:
        alerts = await asyncio.to_thread(write)
    await main.broadcast("disk_alerts", alerts)
    return alerts

@router.get("/api/mutes")
async def get_mutes(current_user: str = Depends(main.get_current_user)):
    return mutes.public(main.node_mutes)

@router.put("/api/mutes/{hostname}")
async def mute_node(hostname: str, payload: dict, current_user: str = Depends(main.require_admin)):
    """Mute a node's alerts: {"minutes": 60}, or {"until_back": true} for until
    it has gone down and come back (a reboot)."""
    if hostname not in main.devices:
        raise HTTPException(status_code=404, detail="Unknown device")
    now = time.time()
    if payload.get("until_back") is True:
        main.node_mutes[hostname] = mutes.until_back(now, main.devices[hostname])
    else:
        minutes = payload.get("minutes")
        if not (isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
                and 1 <= minutes <= mutes.LONGEST / 60):
            raise HTTPException(status_code=400, detail='Send "minutes" (1 to 10080) or "until_back": true')
        main.node_mutes[hostname] = mutes.timed(now, minutes * 60)
    await main.save_mutes()
    await main.refresh_mutes()
    return mutes.public(main.node_mutes)

@router.delete("/api/mutes/{hostname}")
async def unmute_node(hostname: str, current_user: str = Depends(main.require_admin)):
    if main.node_mutes.pop(hostname, None) is not None:
        await main.save_mutes()
        await main.refresh_mutes()
    return mutes.public(main.node_mutes)

@router.get("/api/alerts")
async def get_alerts(current_user: str = Depends(main.get_current_user)):
    history = await asyncio.to_thread(alerting.recent_alerts, main.DB_PATH)
    return {"active": main.alert_engine.snapshot(), "history": history}

@router.post("/api/alerts/{alert_id}/ack")
async def acknowledge_alert(alert_id: int, current_user: str = Depends(main.require_admin)):
    """Mark an open alert as seen: no more reminders. It still resolves as usual."""
    return await _set_ack(alert_id, current_user)

@router.delete("/api/alerts/{alert_id}/ack")
async def unacknowledge_alert(alert_id: int, current_user: str = Depends(main.require_admin)):
    return await _set_ack(alert_id, None)

async def _set_ack(alert_id: int, by: Optional[str]):
    alert = main.alert_engine.acknowledge(alert_id, by, time.time())
    if alert is None:
        raise HTTPException(status_code=404, detail="No open alert with that id")
    await asyncio.to_thread(alerting.log_ack, main.DB_PATH, alert)
    await main.broadcast("alerts", main.alert_engine.snapshot())
    return alert

@router.get("/api/weekly-report")
async def preview_weekly_report(current_user: str = Depends(main.require_admin)):
    """The report as it would go out now: {"title", "message"}."""
    title, message = await asyncio.to_thread(main.build_weekly_report, time.time())
    return {"title": title, "message": message}

@router.post("/api/weekly-report/send")
async def send_weekly_report_now(current_user: str = Depends(main.require_admin)):
    """Send it now, to every channel; the scheduled one still goes out on its day."""
    await main.send_weekly_report(time.time())
    return {"ok": True}

@router.get("/api/settings/notifications")
async def get_notification_settings(current_user: str = Depends(main.require_admin)):
    return alerting.public_settings(await asyncio.to_thread(alerting.read_settings, main.DB_PATH))

def _is_http_url(value) -> bool:
    return isinstance(value, str) and (value == "" or value.startswith(("http://", "https://")))

@router.put("/api/settings/notifications")
async def set_notification_settings(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """Update the fields present. A token of null (or absent) keeps the stored one; "" clears it."""
    ntfy = payload.get("ntfy") or {}
    telegram = payload.get("telegram") or {}
    if "url" in ntfy and not _is_http_url(ntfy["url"]):
        raise HTTPException(status_code=400, detail="The ntfy URL must start with http:// or https://")
    if ntfy.get("token") is not None and not isinstance(ntfy["token"], str):
        raise HTTPException(status_code=400, detail="The ntfy token must be text")
    for channel in (ntfy, telegram):
        if "enabled" in channel and not isinstance(channel["enabled"], bool):
            raise HTTPException(status_code=400, detail="enabled must be true or false")
    tg_token = telegram.get("token")
    if tg_token is not None and not (isinstance(tg_token, str)
                                     and (tg_token.strip() == "" or alerting.TELEGRAM_TOKEN.match(tg_token.strip()))):
        raise HTTPException(status_code=400, detail="That does not look like a bot token from @BotFather")
    if "chat_id" in telegram and not (isinstance(telegram["chat_id"], str)
                                      and (telegram["chat_id"].strip() == ""
                                           or alerting.TELEGRAM_CHAT.match(telegram["chat_id"].strip()))):
        raise HTTPException(status_code=400, detail="The chat ID should be a number such as 123456789")
    if "click_url" in payload and not _is_http_url(payload["click_url"]):
        raise HTTPException(status_code=400, detail="The dashboard link must start with http:// or https://")
    hour = payload.get("digest_hour", "unset")
    if hour != "unset" and hour is not None and not (isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23):
        raise HTTPException(status_code=400, detail="digest_hour must be 0-23 or null")

    remind = payload.get("remind_every", "unset")
    if remind != "unset" and remind not in alerting.REMIND_CHOICES:
        raise HTTPException(status_code=400, detail="remind_every must be null, 1800, 3600, 7200 or 14400")
    day = payload.get("weekly_day", "unset")
    if day != "unset" and day is not None and not (isinstance(day, int) and not isinstance(day, bool) and 0 <= day <= 6):
        raise HTTPException(status_code=400, detail="weekly_day must be 0 (Monday) to 6 (Sunday) or null")
    weekly_hour = payload.get("weekly_hour", "unset")
    if weekly_hour != "unset" and not (isinstance(weekly_hour, int) and not isinstance(weekly_hour, bool)
                                       and 0 <= weekly_hour <= 23):
        raise HTTPException(status_code=400, detail="weekly_hour must be 0-23")
    SIMPLE = ("click_url", "digest_hour", "remind_every", "weekly_day", "weekly_hour")

    changed: List[str] = []

    def change(settings):
        before = json.loads(json.dumps({k: settings[k] for k in ("ntfy", "telegram", *SIMPLE)}))
        _apply(settings)
        for channel in ("ntfy", "telegram"):
            changed.extend(f"{channel} {field}" for field in sorted(settings[channel])
                           if settings[channel][field] != before[channel].get(field))
        changed.extend(f for f in SIMPLE if settings[f] != before[f])

    def _apply(settings):
        for field in ("url", "enabled"):
            if field in ntfy:
                settings["ntfy"][field] = ntfy[field].strip() if field == "url" else ntfy[field]
        if ntfy.get("token") is not None:
            settings["ntfy"]["token"] = ntfy["token"].strip()
        if "enabled" in telegram:
            settings["telegram"]["enabled"] = telegram["enabled"]
        if "chat_id" in telegram:
            settings["telegram"]["chat_id"] = telegram["chat_id"].strip()
        if tg_token is not None:
            settings["telegram"]["token"] = tg_token.strip()
        if "click_url" in payload:
            settings["click_url"] = payload["click_url"].strip()
        if hour != "unset":
            settings["digest_hour"] = hour
        if remind != "unset":
            settings["remind_every"] = remind
        if day != "unset":
            settings["weekly_day"] = day
        if weekly_hour != "unset":
            settings["weekly_hour"] = weekly_hour

    saved = await main.update_notification_settings(change)
    if changed:
        # Field names only: tokens and topic URLs are secrets.
        await main.audit_event(request, "notifications_changed", username=current_user, actor=current_user,
                          detail=", ".join(changed).replace("_", " "))
    return alerting.public_settings(saved)

def _typed_or_saved(payload: dict, field: str, saved: str) -> str:
    value = payload.get(field)
    return value.strip() if isinstance(value, str) and value.strip() else saved

@router.post("/api/notifications/test")
async def send_test_notification(payload: dict, current_user: str = Depends(main.require_admin)):
    """Send a test to one channel ("ntfy" unless "channel" says "telegram"). Values
    typed into the form are used, unsaved; anything left blank falls back to the
    saved settings, the token included."""
    settings = await asyncio.to_thread(alerting.read_settings, main.DB_PATH)
    channel = payload.get("channel", "ntfy")
    title, message = "Test from Wyrmwatch", "Alerts from your dashboard will arrive here."
    try:
        if channel == "telegram":
            saved = settings["telegram"]
            token = _typed_or_saved(payload, "token", saved["token"])
            chat_id = _typed_or_saved(payload, "chat_id", saved["chat_id"])
            if not token or not chat_id:
                raise HTTPException(status_code=400, detail="Enter the bot token and pick a chat first")
            await asyncio.to_thread(alerting.telegram_send, token, chat_id, title, message, "resolved",
                                    settings["click_url"])
        elif channel == "ntfy":
            url = _typed_or_saved(payload, "url", settings["ntfy"]["url"])
            if not url:
                raise HTTPException(status_code=400, detail="Set the ntfy topic URL first")
            token = _typed_or_saved(payload, "token", settings["ntfy"]["token"])
            await asyncio.to_thread(alerting.ntfy_publish, url, token, title, message, "resolved",
                                    settings["click_url"])
        else:
            raise HTTPException(status_code=400, detail='channel must be "ntfy" or "telegram"')
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}

@router.post("/api/notifications/telegram/chats")
async def find_telegram_chats(payload: dict, current_user: str = Depends(main.require_admin)):
    """Chats that recently messaged the bot (typed token, or the saved one)."""
    settings = await asyncio.to_thread(alerting.read_settings, main.DB_PATH)
    token = _typed_or_saved(payload, "token", settings["telegram"]["token"])
    if not token:
        raise HTTPException(status_code=400, detail="Enter the bot token first")
    try:
        return {"chats": await asyncio.to_thread(alerting.telegram_chats, token)}
    except Exception as e:
        return {"chats": [], "error": str(e)}
