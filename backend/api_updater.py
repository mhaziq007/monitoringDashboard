"""Software updates ride on authenticated reports. Only admins can enqueue work."""
import hashlib
import os
import platform
import re
import secrets
import socket
import json
import subprocess
import sys
import sqlite3
import time
from contextlib import closing, contextmanager
from typing import Literal

from fastapi import Request, APIRouter, BackgroundTasks, Depends, Header, HTTPException
from pydantic import BaseModel, Field

import main
import lan_auth

router = APIRouter(prefix="/api/updater")
ACTIVE = ("queued", "checking", "verifying", "restarting", "recovering")
TAG = r"^v[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}$"
SHA = r"^[0-9a-f]{40}$"
SERVER = socket.gethostname()


@contextmanager
def store():
    with closing(sqlite3.connect(str(main.DB_PATH) + ".updates")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY, name TEXT, action TEXT, actor TEXT, created REAL,
            changed REAL, state TEXT, tag TEXT, target TEXT, detail TEXT DEFAULT '')""")
        db.execute("""CREATE TABLE IF NOT EXISTS releases(
            name TEXT PRIMARY KEY, revision TEXT, tag TEXT, candidate TEXT, checked REAL)""")
        # A random receipt authenticates progress for a single job across restarts.
        db.execute("CREATE TABLE IF NOT EXISTS receipts(job INTEGER PRIMARY KEY, digest TEXT)")
        now = time.time()
        expired = db.execute("""UPDATE jobs SET state='failed', detail='Timed out. Check the host before retrying.'
            WHERE (state='queued' AND created<?) OR
            (state IN ('checking','verifying','restarting','recovering') AND changed<?)""",
            (now - 3600, now - 900))
        if expired.rowcount:
            stop_queue(db)
            db.execute("DELETE FROM receipts WHERE job IN (SELECT id FROM jobs WHERE state='failed')")
        yield db


def stop_queue(db):
    db.execute("""UPDATE jobs SET state='cancelled', detail='Stopped after an earlier failure'
                  WHERE state='queued' AND action='install'""")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def target(name, db):
    d = main.devices.get(name, {})
    if name == SERVER:
        role = "both" if d else "server"
        info = {"revision": main.RUNNING_COMMIT, "platform": platform.system(), "secure": True}
    else:
        role = "agent"
        info = d.get("software_update") or {}
    revision = info.get("revision") or ""
    reason = ""
    if not info:
        reason = "Upgrade agent once"
    elif not info.get("secure"):
        reason = "Set a LAN key or use HTTPS"
    elif not re.fullmatch(SHA, revision):
        reason = "Git checkout required"
    elif info.get("platform") not in ("Linux", "Windows"):
        reason = "Unsupported platform"
    row = db.execute("SELECT * FROM releases WHERE name=? AND revision=?", (name, revision)).fetchone()
    fresh = bool(row and row["checked"] > time.time() - 3600)
    return dict(name=name, role=role, authenticated=bool(info.get("authenticated")),
                needs_lan_key=bool(info and not info.get("secure")),
                revision=revision, platform=info.get("platform") or d.get("os_info"),
                online=name == SERVER or time.time() - d.get("last_seen", 0) < main.OFFLINE_THRESHOLD,
                reason=reason, fresh=fresh, available=fresh and row["candidate"] != revision,
                tag=row and row["tag"], candidate=row and row["candidate"])


@router.get("")
def overview(user: str = Depends(main.require_admin)):
    with store() as db:
        names = [SERVER, *sorted(set(main.devices) - {SERVER})]
        targets = [target(name, db) for name in names]
        jobs = [dict(r) for r in db.execute("""SELECT * FROM jobs WHERE
            state IN ('queued','checking','verifying','restarting','recovering')
            OR id IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 40) ORDER BY id DESC""")]
    return {"targets": targets, "jobs": jobs, "server": main.RUNNING_COMMIT}


class Batch(BaseModel):
    action: Literal["check", "install"]
    targets: dict[str, str] = Field(min_length=1, max_length=201)


@router.post("/jobs")
def enqueue(body: Batch, background: BackgroundTasks, user: str = Depends(main.require_admin)):
    now = time.time()
    with store() as db:
        if body.action == "install" and SERVER in body.targets and len(body.targets) != 1:
            raise HTTPException(409, "Update the dashboard separately")
        for name, requested in body.targets.items():
            w = target(name, db)
            if not w["online"] or w["reason"]:
                raise HTTPException(409, f"{name}: " + (w["reason"] or "Offline"))
            if db.execute("""SELECT 1 FROM jobs WHERE name=? AND state IN
                    ('queued','checking','verifying','restarting','recovering')""", (name,)).fetchone():
                raise HTTPException(409, f"{name} already has a job")
            if body.action == "install":
                if not w["available"] or w["candidate"] != requested:
                    raise HTTPException(409, f"Check {name} for updates again")
                if name == SERVER and db.execute("""SELECT 1 FROM jobs WHERE action='install'
                       AND state IN ('queued','verifying','restarting','recovering')""").fetchone():
                    raise HTTPException(409, "Wait for agent installations to finish")
            elif requested:
                raise HTTPException(400, "Checks cannot specify a release")
            db.execute("""INSERT INTO jobs(name,action,actor,created,changed,state,tag,target)
                VALUES(?,?,?,?,?,'queued',?,?)""",
                (name, body.action, user, now, now, w["tag"] if requested else None, requested))
    if SERVER in body.targets:
        background.add_task(dispatch_server)
    return {"queued": len(body.targets)}


def dispatch_server():
    command = take(SERVER)
    if command:
        command.update(name=SERVER, url="http://127.0.0.1:" + os.getenv("HOMELAB_UPDATE_PORT", "8000"))
        helper = os.path.join(main.REPO_ROOT, "scripts", "update_worker.py")
        try:
            subprocess.run([sys.executable, helper], input=json.dumps(command), text=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            with store() as db:
                db.execute("""UPDATE jobs SET state='failed',detail='Dashboard helper could not start'
                              WHERE id=? AND state IN ('checking','verifying')""", (command["job"],))
                stop_queue(db)


def take(name, receipt=None):
    """Claim at most one job. Never expose a server job on the reporting route."""
    with store() as db:
        job = db.execute("SELECT * FROM jobs WHERE name=? AND state='queued'", (name,)).fetchone()
        if not job:
            return None
        w = target(name, db)
        if w["reason"] or not w["online"]:
            return None
        if job["action"] == "install":
            first = db.execute("""SELECT id FROM jobs WHERE action='install'
                AND state IN ('queued','verifying','restarting','recovering') ORDER BY id LIMIT 1""").fetchone()
            if first["id"] != job["id"]:
                return None
            if not w["available"] or w["candidate"] != job["target"]:
                db.execute("UPDATE jobs SET state='failed',detail='Run another check' WHERE id=?", (job["id"],))
                stop_queue(db)
                return None
        token = receipt or secrets.token_urlsafe(32)
        state = "checking" if job["action"] == "check" else "verifying"
        db.execute("UPDATE jobs SET state=?,changed=? WHERE id=?", (state, time.time(), job["id"]))
        stored = "mac:" + digest(token) if receipt else digest(token)
        db.execute("INSERT INTO receipts VALUES(?,?)", (job["id"], stored))
        command = dict(job=job["id"], action=job["action"], tag=job["tag"], target=job["target"], role=w["role"])
        if not receipt:
            command["token"] = token
        return command


class Progress(BaseModel):
    name: str
    revision: str = Field(pattern=SHA)
    job: int
    state: Literal["restarting", "recovering", "failed", "done"]
    detail: str = Field(default="", max_length=200)
    tag: str | None = Field(default=None, pattern=TAG)
    candidate: str | None = Field(default=None, pattern=SHA)


@router.post("/progress")
def progress(body: Progress, request: Request, raw: bytes = Depends(lan_auth.raw_body),
             x_update_token: str = Header(default="")):
    now = time.time()
    with store() as db:
        job = db.execute("""SELECT jobs.*, receipts.digest FROM jobs JOIN receipts ON jobs.id=receipts.job
                          WHERE id=? AND name=?""", (body.job, body.name)).fetchone()
        if not job or job["state"] not in ACTIVE:
            raise HTTPException(403, "Unknown update job")
        stored = job["digest"]
        proof = None
        if stored.startswith("mac:"):
            if x_update_token:
                raise HTTPException(403, "Signed callback required")
            proof = lan_auth.authenticate(db, request, stored[4:], lan_auth.wire.PROGRESS, raw)
        elif not secrets.compare_digest(stored, digest(x_update_token)):
            raise HTTPException(403, "Unknown update job")
        if job["action"] == "check":
            if body.state not in ("failed", "done"):
                raise HTTPException(400, "Unexpected job state")
            db.execute("DELETE FROM releases WHERE name=?", (body.name,))
            if body.state == "done":
                if not body.tag or not body.candidate:
                    raise HTTPException(400, "Missing release")
                db.execute("INSERT INTO releases VALUES(?,?,?,?,?)",
                           (body.name, body.revision, body.tag, body.candidate, now))
        elif body.state == "done" and job["target"] != body.revision:
            raise HTTPException(409, "Installed revision differs from the approved release")
        db.execute("UPDATE jobs SET changed=?,state=?,detail=? WHERE id=?",
                   (now, body.state, body.detail, body.job))
        if body.state in ("failed", "done"):
            db.execute("DELETE FROM receipts WHERE job=?", (body.job,))
        if body.state == "failed" and job["action"] == "install":
            stop_queue(db)
        device = main.devices.get(body.name, {})
        response = {"accepted": True, "server": main.RUNNING_COMMIT,
                "agent_age": now - device.get("last_seen", 0),
                "agent_revision": (device.get("software_update") or {}).get("revision")}
    return lan_auth.answer(response, stored[4:], proof) if proof else response
