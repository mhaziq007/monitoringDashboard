"""Admin-managed releases. Each independently installed worker owns one checkout."""
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

import main
import report_shape

router = APIRouter(prefix="/api/updater")
ACTIVE = ("queued", "checking", "verifying", "restarting", "recovering")
TAG = r"^v[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}$"
SHA = r"^[0-9a-f]{40}$"


@contextmanager
def store():
    # Separate from history snapshots so restoring metrics cannot replay jobs.
    with closing(sqlite3.connect(str(main.DB_PATH) + ".updates")) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS workers(
            name TEXT PRIMARY KEY, role TEXT, digest TEXT UNIQUE, seen REAL DEFAULT 0,
            revision TEXT, tag TEXT, candidate TEXT, checked REAL, platform TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY, name TEXT, action TEXT, actor TEXT, created REAL,
            changed REAL, state TEXT, tag TEXT, target TEXT, detail TEXT DEFAULT '')""")
        now = time.time()
        expired = db.execute("""UPDATE jobs SET state='failed', detail='Timed out. Check the host before retrying.'
            WHERE (state='queued' AND created<?) OR
            (state IN ('checking','verifying','restarting','recovering') AND changed<?)""",
            (now - 3600, now - 900))
        if expired.rowcount:
            stop_queue(db)
        yield db


def stop_queue(db):
    db.execute("""UPDATE jobs SET state='cancelled', detail='Stopped after an earlier failure'
                  WHERE state='queued' AND action='install'""")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Enrollment(BaseModel):
    name: str
    role: Literal["agent", "server", "both"]


@router.post("/workers")
def enroll(body: Enrollment, user: str = Depends(main.require_admin)):
    if not report_shape.valid_hostname(body.name):
        raise HTTPException(400, "Enter the exact hostname from Devices")
    token = secrets.token_urlsafe(32)
    with store() as db:
        if db.execute("SELECT 1 FROM workers WHERE name=? COLLATE NOCASE", (body.name,)).fetchone():
            raise HTTPException(409, "Already registered. Revoke the old worker first.")
        if body.role != "agent" and db.execute("SELECT 1 FROM workers WHERE role!='agent'").fetchone():
            raise HTTPException(409, "A server is already registered")
        db.execute("INSERT INTO workers(name,role,digest) VALUES(?,?,?)", (body.name, body.role, digest(token)))
    return {"token": token}


@router.delete("/workers/{name}")
def revoke(name: str, user: str = Depends(main.require_admin)):
    with store() as db:
        running = db.execute("""SELECT 1 FROM jobs WHERE name=?
            AND state IN ('verifying','restarting','recovering')""", (name,)).fetchone()
        if running:
            stop_queue(db)
        db.execute("DELETE FROM workers WHERE name=?", (name,))
        db.execute("""UPDATE jobs SET state='cancelled', detail='Registration revoked'
            WHERE name=? AND state IN ('queued','checking','verifying','restarting','recovering')""", (name,))
    return {"ok": True}


@router.get("")
def overview(user: str = Depends(main.require_admin)):
    with store() as db:
        workers = [dict(r) for r in db.execute(
            "SELECT name,role,seen,revision,tag,candidate,checked,platform FROM workers ORDER BY role='agent',name")]
        jobs = [dict(r) for r in db.execute("""SELECT * FROM jobs WHERE
            state IN ('queued','checking','verifying','restarting','recovering')
            OR id IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 40) ORDER BY id DESC""")]
    for w in workers:
        w["online"] = w["seen"] > time.time() - 60
        w["fresh"] = bool(w["candidate"] and w["checked"] > time.time() - 3600)
        w["available"] = w["fresh"] and w["candidate"] != w["revision"]
    managed = {w["name"] for w in workers if w["role"] != "server"}
    return {"workers": workers, "jobs": jobs, "server": main.RUNNING_COMMIT,
            "unmanaged": sorted(set(main.devices) - managed)}


class Batch(BaseModel):
    action: Literal["check", "install"]
    # Pin exactly what was shown at confirmation. A check has no target.
    targets: dict[str, str] = Field(min_length=1, max_length=201)


@router.post("/jobs")
def enqueue(body: Batch, user: str = Depends(main.require_admin)):
    now = time.time()
    with store() as db:
        for name, target in body.targets.items():
            w = db.execute("SELECT * FROM workers WHERE name=?", (name,)).fetchone()
            if not w or w["seen"] < now - 60:
                raise HTTPException(409, f"{name} is offline")
            if db.execute("""SELECT 1 FROM jobs WHERE name=? AND state IN
                    ('queued','checking','verifying','restarting','recovering')""", (name,)).fetchone():
                raise HTTPException(409, f"{name} already has a job")
            if body.action == "install":
                if (not target or w["candidate"] != target or w["revision"] == target
                        or w["checked"] < now - 3600):
                    raise HTTPException(409, f"Check {name} for updates again")
            elif target:
                raise HTTPException(400, "Checks cannot specify a release")
            db.execute("""INSERT INTO jobs(name,action,actor,created,changed,state,tag,target)
                VALUES(?,?,?,?,?,'queued',?,?)""",
                (name, body.action, user, now, now, w["tag"] if target else None, target))
    return {"queued": len(body.targets)}


class Poll(BaseModel):
    name: str
    role: Literal["agent", "server", "both"]
    platform: Literal["Linux", "Windows"]
    revision: str = Field(pattern=SHA)
    job: int = 0
    state: Literal["idle", "restarting", "recovering", "failed", "done"] = "idle"
    detail: str = Field(default="", max_length=200)
    tag: str | None = Field(default=None, pattern=TAG)
    candidate: str | None = Field(default=None, pattern=SHA)


@router.post("/poll")
def poll(body: Poll, x_update_token: str = Header(default="")):
    now = time.time()
    with store() as db:
        w = db.execute("SELECT * FROM workers WHERE digest=?", (digest(x_update_token),)).fetchone()
        if not w or w["name"] != body.name or w["role"] != body.role:
            raise HTTPException(403, "Invalid worker registration")
        db.execute("UPDATE workers SET seen=?,revision=?,platform=? WHERE name=?",
                   (now, body.revision, body.platform, body.name))
        if body.job:
            job = db.execute("SELECT * FROM jobs WHERE id=? AND name=?", (body.job, body.name)).fetchone()
            if not job or job["state"] not in ACTIVE or job["state"] == "queued":
                return {"accepted": False}
            if body.state == "idle" or (job["action"] == "check" and body.state not in ("failed", "done")):
                raise HTTPException(400, "Unexpected job state")
            if job["action"] == "check":
                if body.state == "done" and not (body.tag and body.candidate):
                    raise HTTPException(400, "Missing release")
                db.execute("UPDATE workers SET tag=?,candidate=?,checked=? WHERE name=?",
                           (body.tag, body.candidate, now, body.name))
            elif body.state == "done" and job["target"] != body.revision:
                raise HTTPException(409, "Installed revision differs from the approved release")
            db.execute("UPDATE jobs SET changed=?,state=?,detail=? WHERE id=?",
                       (now, body.state, body.detail, body.job))
            if body.state == "failed" and job["action"] == "install":
                stop_queue(db)
            return {"accepted": True, "server": main.RUNNING_COMMIT,
                    "agent_age": now - main.devices.get(body.name, {}).get("last_seen", 0)}
        job = db.execute("SELECT * FROM jobs WHERE name=? AND state='queued'", (body.name,)).fetchone()
        if not job:
            return {}
        if job["action"] == "install":
            first = db.execute("""SELECT id FROM jobs WHERE action='install'
                AND state IN ('queued','verifying','restarting','recovering') ORDER BY id LIMIT 1""").fetchone()
            if first["id"] != job["id"]:
                return {}
            if w["checked"] < now - 3600 or w["revision"] != body.revision:
                db.execute("UPDATE jobs SET state='failed',detail='Run another check' WHERE id=?", (job["id"],))
                stop_queue(db)
                return {}
        state = "checking" if job["action"] == "check" else "verifying"
        db.execute("UPDATE jobs SET state=?,changed=? WHERE id=?", (state, now, job["id"]))
        return {"job": job["id"], "action": job["action"], "tag": job["tag"], "target": job["target"]}
