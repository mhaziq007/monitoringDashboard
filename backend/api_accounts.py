"""Sign-in, accounts, users, sessions and the audit log.

Endpoints only: shared state and helpers live in main.py and are read
from it at call time.
"""

import asyncio
import sqlite3
import time
from typing import Optional

from fastapi import APIRouter, Request, Header, Query, HTTPException, Depends

import audit
import capabilities
import auth
import sessions as session_store

import main

router = APIRouter()

# Authentication & User Management Endpoints

@router.get("/api/version")
async def get_version():
    """Commits running and installed; "stale" means the server needs a restart."""
    installed = main.read_git_commit()
    return {
        "running": main.RUNNING_COMMIT[:7],
        "installed": installed[:7],
        "stale": bool(main.RUNNING_COMMIT and installed and main.RUNNING_COMMIT != installed),
    }

@router.get("/api/auth/status")
async def auth_status():
    """Check if any user exists in the system."""
    try:
        conn = sqlite3.connect(main.DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        return {"users_exist": count > 0}
    except Exception as e:
        print(f"Error reading users: {e}")
        return {"users_exist": False}

def _client(request: Request) -> tuple:
    """(address, User-Agent) to keep with a new session."""
    return main.client_ip(request), session_store._clip(request.headers.get("user-agent", ""))

def _open_session(conn, username: str, client: tuple = ("", "")) -> dict:
    """Start a session for `username` on an open connection (the caller
    commits), clearing out expired ones while it is there."""
    now = time.time()
    token = auth.new_session_token()
    expires_at = now + auth.SESSION_DAYS * 86400
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    conn.execute("INSERT INTO sessions (token, username, expires_at, created_at, last_seen, ip, user_agent) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (auth.session_key(token), username, expires_at, now, now, *client))
    return {"token": token, "username": username, "expires_at": expires_at}

def _session_for(username: str, client: tuple = ("", "")) -> dict:
    conn = sqlite3.connect(main.DB_PATH)
    try:
        with conn:
            session = _open_session(conn, username, client)
    finally:
        conn.close()
    return session

def _credentials(payload: dict):
    username, password = payload.get("username"), payload.get("password")
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
        raise HTTPException(status_code=400, detail="Missing username or password")
    return username.strip(), password

@router.post("/api/auth/register")
async def register(payload: dict, request: Request):
    """First run only: creates the first admin account, then refuses (more
    accounts are added from /api/users). Only from
    the local network, so a dashboard put online before its account was made
    cannot be claimed by whoever finds it first."""
    if not main.is_local_address(main.client_ip(request)):
        raise HTTPException(status_code=403, detail="Create the admin account from your local network, "
                                                    "not over the internet.")
    username, password = _credentials(payload)
    problem = auth.username_problem(username) or auth.password_problem(password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    def user_count() -> int:
        conn = sqlite3.connect(main.DB_PATH)
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        conn.close()
        return count

    def create() -> bool:
        pw_hash, salt = auth.hash_password(password)
        conn = sqlite3.connect(main.DB_PATH, isolation_level=None)
        try:
            # IMMEDIATE takes the write lock first, so two first-run
            # registrations cannot both see an empty table.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
                conn.execute("ROLLBACK")
                return False
            conn.execute("INSERT INTO users (username, password_hash, salt, created_at, role) "
                         "VALUES (?, ?, ?, ?, 'admin')", (username, pw_hash, salt, time.time()))
            conn.execute("COMMIT")
            return True
        finally:
            conn.close()

    # Counted before hashing, so callers cannot make the server hash for free.
    if await asyncio.to_thread(user_count) or not await asyncio.to_thread(create):
        raise HTTPException(status_code=403, detail="Registration is disabled. Admin user already exists.")
    session = await asyncio.to_thread(_session_for, username, _client(request))
    # Recorded as a sign-in too, so this address is known and the next sign-in from it is not "new".
    await main.audit_event(request, "register", username=username)
    await main.audit_event(request, "login_ok", username=username)
    return session

@router.post("/api/auth/login")
async def login(payload: dict, request: Request):
    username, password = _credentials(payload)
    ip = main.client_ip(request)
    wait = main.login_limiter.begin(ip, username, time.time())
    if wait:
        await main.audit_lockout(request, username, wait)
        raise main.too_many_attempts(wait)
    stored = await asyncio.to_thread(main._check_password, username, password)
    if stored is None:
        await main.audit_event(request, "login_failed", username=username)
        raise HTTPException(status_code=401, detail="Invalid username or password")
    main.login_limiter.succeeded(ip, username)
    session = await asyncio.to_thread(_session_for, stored, _client(request))
    if await main.audit_event(request, "login_ok", username=stored) and not main.is_local_address(ip):
        place = await asyncio.to_thread(main.locator.label, ip)
        main._in_background(main.deliver(
            "New sign-in address",
            f"{stored} signed in from {ip}{f' ({place})' if place else ''}, an address this account has not used in the last "
            f"{audit.RETENTION_DAYS} days ({main._browser(request.headers.get('user-agent', ''))}). "
            f"If this was not you, change your password and check the Security page.",
            "warn"))
    return session

@router.get("/api/auth/me")
async def who_am_i(current_user: str = Depends(main.get_current_user), navigation: bool = False):
    role = await asyncio.to_thread(main.user_role, current_user)
    result = {"username": current_user, "role": role}
    if navigation:
        pages = await asyncio.to_thread(capabilities.pages, main.DB_PATH, role == "admin",
                                        main.services_list, main.locator)
        capabilities.add_reports(pages, main.devices, main.drive_health.any())
        result["pages"] = pages
    return result

@router.put("/api/auth/account")
async def change_account(payload: dict, request: Request, current_user: str = Depends(main.get_current_user)):
    """Change the username and/or password: {"current_password": "...",
    "username": "new name", "new_password": "..."}; leave out what stays.
    Every session is signed out, this one included; the answer carries a
    fresh session for the browser that made the change."""
    current_password = payload.get("current_password")
    if not isinstance(current_password, str) or not current_password:
        raise HTTPException(status_code=400, detail="Enter your current password")

    new_username = payload.get("username")
    if new_username is not None:
        problem = auth.username_problem(new_username)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        new_username = new_username.strip()
    target = new_username or current_user

    new_password = payload.get("new_password") or None
    if new_password is not None:
        problem = auth.password_problem(new_password, target)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    if target == current_user and new_password is None:
        raise HTTPException(status_code=400, detail="Nothing to change")

    ip = main.client_ip(request)
    client = _client(request)
    wait = main.login_limiter.begin(ip, current_user, time.time())
    if wait:
        await main.audit_lockout(request, current_user, wait, "change account")
        raise main.too_many_attempts(wait)

    def apply():
        conn = sqlite3.connect(main.DB_PATH)
        try:
            row = conn.execute("SELECT password_hash, salt FROM users WHERE username = ?",
                               (current_user,)).fetchone()
            if row is None or not auth.verify_password(current_password, *row):
                return "wrong"
            if target != current_user and conn.execute(
                    "SELECT 1 FROM users WHERE username = ?", (target,)).fetchone():
                return "taken"
            pw_hash, salt = auth.hash_password(new_password) if new_password is not None else row
            with conn:
                conn.execute("UPDATE users SET username = ?, password_hash = ?, salt = ? WHERE username = ?",
                             (target, pw_hash, salt, current_user))
                conn.execute("DELETE FROM sessions WHERE username = ?", (current_user,))
                session = _open_session(conn, target, client)
            return session
        finally:
            conn.close()

    outcome = await asyncio.to_thread(apply)
    if outcome == "wrong":
        await main.audit_event(request, "password_check_failed", username=current_user, detail="change account")
        # 403, not 401: the session is fine, and 401 would bounce the page to sign-in.
        raise HTTPException(status_code=403, detail="Your current password is wrong")
    main.login_limiter.succeeded(ip, current_user)
    if outcome == "taken":
        raise HTTPException(status_code=409, detail="That username is taken")
    changes = []
    if target != current_user:
        await asyncio.to_thread(audit.rename_user, main.DB_PATH, current_user, target)
        changes.append(f"renamed from {current_user}")
    if new_password is not None:
        changes.append("new password")
    await main.audit_event(request, "account_changed", username=target, actor=target, detail=", ".join(changes))
    return outcome

@router.post("/api/auth/logout")
async def logout(payload: dict, request: Request):
    token = payload.get("token")
    if isinstance(token, str) and token:
        username = await asyncio.to_thread(main.verify_session_token, token)
        try:
            conn = sqlite3.connect(main.DB_PATH)
            with conn:
                conn.execute("DELETE FROM sessions WHERE token = ?", (auth.session_key(token),))
            conn.close()
        except Exception:
            pass
        if username:
            await main.audit_event(request, "logout", username=username)
    return {"status": "ok"}

# --- Audit log (admins only) ------------------------------------------------------

@router.get("/api/audit")
async def get_audit(limit: int = Query(100, ge=1, le=audit.PAGE_MAX), before: Optional[int] = None,
                    failures: bool = False, user: Optional[str] = None,
                    current_user: str = Depends(main.require_admin)):
    """Newest first. Page with ?before=<id of the last row you have>."""
    rows = await asyncio.to_thread(audit.entries, main.DB_PATH, limit=limit, before=before,
                                   failures_only=failures, username=(user or "").strip() or None)
    return await asyncio.to_thread(main.with_locations, rows)

@router.get("/api/audit/summary")
async def get_audit_summary(current_user: str = Depends(main.require_admin)):
    return {**await asyncio.to_thread(audit.summary, main.DB_PATH, time.time()),
            "retention_days": audit.RETENTION_DAYS}

# --- Signed-in sessions (sessions.py) ---------------------------------------------
# Everyone sees and signs out their own; admins see everyone's and can sign
# out any of them. No password is asked: signing out only ever takes access away.

@router.get("/api/sessions")
async def list_sessions(all: bool = False, authorization: str = Header(None),
                        current_user: str = Depends(main.get_current_user)):
    """Your live sessions; ?all=true lists every account's (admins only)."""
    if all and await asyncio.to_thread(main.user_role, current_user) != "admin":
        raise HTTPException(status_code=403, detail="This account is read-only")
    rows = await asyncio.to_thread(session_store.listing, main.DB_PATH, time.time(),
                                   auth.session_key(main.bearer_token(authorization)),
                                   None if all else current_user)
    return await asyncio.to_thread(main.with_locations, rows)

@router.delete("/api/sessions/{sid}")
async def revoke_session(sid: str, request: Request, current_user: str = Depends(main.get_current_user)):
    """Sign out one session: your own, or anyone's for an admin. Revoking the
    session making the call signs this browser out."""
    owner = None if await asyncio.to_thread(main.user_role, current_user) == "admin" else current_user
    gone = await asyncio.to_thread(session_store.revoke, main.DB_PATH, sid, time.time(), owner)
    if gone is None:
        raise HTTPException(status_code=404, detail="No such session (it may have ended already)")
    main.stream_tickets.forget(gone["key"])
    await main.audit_event(request, "session_revoked", username=gone["username"], actor=current_user,
                      detail=f"session from {gone['ip'] or 'an unknown address'}")
    return {"status": "ok"}

@router.post("/api/sessions/revoke-others")
async def revoke_other_sessions(request: Request, authorization: str = Header(None),
                                current_user: str = Depends(main.get_current_user)):
    """Sign your account out everywhere except this browser."""
    count = await asyncio.to_thread(session_store.revoke_others, main.DB_PATH, current_user,
                                    auth.session_key(main.bearer_token(authorization)))
    if count:
        await main.audit_event(request, "sessions_revoked", username=current_user, actor=current_user,
                          detail=f"{count} other session{'s' if count != 1 else ''}")
    return {"revoked": count}

@router.delete("/api/users/{username}/sessions")
async def revoke_user_sessions(username: str, request: Request, current_user: str = Depends(main.require_admin)):
    """Sign an account out everywhere (admins). For your own account, use
    revoke-others, which keeps you signed in here."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="Use \"Sign out other sessions\" for your own account")
    count = await asyncio.to_thread(session_store.revoke_all, main.DB_PATH, username)
    if count:
        await main.audit_event(request, "sessions_revoked", username=username, actor=current_user,
                          detail=f"all {count} session{'s' if count != 1 else ''}")
    return {"revoked": count}

# --- Users ----------------------------------------------------------------------
# Managed by admins. Each change asks for the admin's own password again, and
# signs the account it touches out everywhere.

def _list_users(current_user: str) -> list:
    conn = sqlite3.connect(main.DB_PATH)
    try:
        rows = conn.execute("""
            SELECT u.username, u.role, u.created_at,
                   (SELECT COUNT(*) FROM sessions s WHERE s.username = u.username AND s.expires_at > ?)
            FROM users u ORDER BY u.created_at, u.username
        """, (time.time(),)).fetchall()
    finally:
        conn.close()
    return [{"username": name, "role": role, "created_at": created, "sessions": sessions,
             "you": name == current_user} for name, role, created, sessions in rows]

def _new_user_fields(payload: dict):
    username, password = payload.get("username"), payload.get("password")
    role = payload.get("role", "viewer")
    if role not in main.ROLES:
        raise HTTPException(status_code=400, detail='role must be "admin" or "viewer"')
    problem = auth.username_problem(username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    username = username.strip()
    problem = auth.password_problem(password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return username, password, role

@router.get("/api/users")
async def list_users(current_user: str = Depends(main.require_admin)):
    return await asyncio.to_thread(_list_users, current_user)

@router.post("/api/users")
async def add_user(payload: dict, request: Request, current_user: str = Depends(main.require_admin)):
    """{"username": "hermes", "password": "...", "role": "viewer" | "admin",
    "current_password": "..."}; role defaults to viewer."""
    username, password, role = _new_user_fields(payload)
    await main.confirm_password(request, current_user, payload.get("current_password"), "add a user")

    def create() -> bool:
        pw_hash, salt = auth.hash_password(password)
        conn = sqlite3.connect(main.DB_PATH)
        try:
            with conn:
                conn.execute("INSERT INTO users (username, password_hash, salt, created_at, role) "
                             "VALUES (?, ?, ?, ?, ?)", (username, pw_hash, salt, time.time(), role))
            return True
        except sqlite3.IntegrityError:
            return False
        finally:
            conn.close()

    if not await asyncio.to_thread(create):
        raise HTTPException(status_code=409, detail="That username is taken")
    await main.audit_event(request, "user_added", username=username, actor=current_user, detail=role)
    return await asyncio.to_thread(_list_users, current_user)

@router.put("/api/users/{username}/password")
async def reset_user_password(username: str, payload: dict, request: Request,
                              current_user: str = Depends(main.require_admin)):
    """Set another account's password: {"new_password": "...", "current_password": "..."}."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="Change your own password from Account")
    new_password = payload.get("new_password")
    problem = auth.password_problem(new_password, username)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    await main.confirm_password(request, current_user, payload.get("current_password"), "reset a password")

    def apply() -> bool:
        pw_hash, salt = auth.hash_password(new_password)
        conn = sqlite3.connect(main.DB_PATH)
        try:
            with conn:
                found = conn.execute("UPDATE users SET password_hash = ?, salt = ? WHERE username = ?",
                                     (pw_hash, salt, username)).rowcount
                conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
            return bool(found)
        finally:
            conn.close()

    if not await asyncio.to_thread(apply):
        raise HTTPException(status_code=404, detail="No such user")
    await main.audit_event(request, "user_password_reset", username=username, actor=current_user)
    return await asyncio.to_thread(_list_users, current_user)

@router.delete("/api/users/{username}")
async def remove_user(username: str, payload: dict, request: Request,
                      current_user: str = Depends(main.require_admin)):
    """{"current_password": "..."}. Your own account cannot be removed, so an
    admin always remains."""
    if username == current_user:
        raise HTTPException(status_code=400, detail="You cannot remove your own account")
    await main.confirm_password(request, current_user, payload.get("current_password"), "remove a user")

    def remove() -> bool:
        conn = sqlite3.connect(main.DB_PATH)
        try:
            with conn:
                found = conn.execute("DELETE FROM users WHERE username = ?", (username,)).rowcount
                conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
            return bool(found)
        finally:
            conn.close()

    if not await asyncio.to_thread(remove):
        raise HTTPException(status_code=404, detail="No such user")
    await main.audit_event(request, "user_removed", username=username, actor=current_user)
    return await asyncio.to_thread(_list_users, current_user)
