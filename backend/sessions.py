"""Signed-in sessions: where each one is, and signing them out.

The sessions table keys each session by a hash of its token
(auth.session_key). Each row also keeps when it started, when it was last
used, and the address and browser it was last used from, so an account's
owner (and an admin) can see every signed-in browser and sign out any of
them.

A session is named to the page by the first ID_LENGTH characters of its
key: enough to pick one out, and of no use as a credential (the server
hashes the tokens it is given, so not even the whole key signs anyone in).
"""

import sqlite3
from typing import List, Optional

ID_LENGTH = 16
TOUCH_EVERY = 60   # seconds; a busy page must not mean a database write per request
AGENT_MAX = 256

COLUMNS = (("created_at", "REAL"), ("last_seen", "REAL"), ("ip", "TEXT"), ("user_agent", "TEXT"))


def migrate(cursor):
    """Sessions from before this was tracked gain the columns, left empty."""
    existing = {row[1] for row in cursor.execute("PRAGMA table_info(sessions)")}
    for name, kind in COLUMNS:
        if name not in existing:
            cursor.execute(f"ALTER TABLE sessions ADD COLUMN {name} {kind}")


def session_id(key: str) -> str:
    return key[:ID_LENGTH]


def _clip(text: Optional[str]) -> str:
    return "".join(ch if ch.isprintable() else "?" for ch in (text or ""))[:AGENT_MAX]


def touch(db_path: str, key: str, ip: str, user_agent: str, now: float):
    """Note that a session was used just now, from here. Written at most once
    every TOUCH_EVERY seconds per session."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                "UPDATE sessions SET last_seen = ?, ip = ?, user_agent = ? "
                "WHERE token = ? AND (last_seen IS NULL OR last_seen < ? OR ip IS NOT ?)",
                (now, ip or "", _clip(user_agent), key, now - TOUCH_EVERY, ip or ""))
    finally:
        conn.close()


def listing(db_path: str, now: float, current_key: str, username: Optional[str] = None) -> List[dict]:
    """Live sessions, most recently used first: one account's, or everyone's
    when username is None."""
    sql = ("SELECT token, username, created_at, last_seen, ip, user_agent, expires_at "
           "FROM sessions WHERE expires_at > ?")
    args = [now]
    if username is not None:
        sql += " AND username = ?"
        args.append(username)
    sql += " ORDER BY COALESCE(last_seen, created_at, 0) DESC"
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(sql, args).fetchall()
    finally:
        conn.close()
    return [{"id": session_id(key), "username": user, "created_at": created, "last_seen": seen,
             "ip": ip or "", "user_agent": agent or "", "expires_at": expires, "current": key == current_key}
            for key, user, created, seen, ip, agent, expires in rows]


def revoke(db_path: str, sid: str, now: float, owner: Optional[str] = None) -> Optional[dict]:
    """Sign out the live session with this id (only if it is `owner`'s, when
    given). Returns what it was, or None when there is no such session."""
    if not isinstance(sid, str) or len(sid) != ID_LENGTH or any(c not in "0123456789abcdef" for c in sid):
        return None
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            sql = ("SELECT token, username, ip, user_agent FROM sessions "
                   "WHERE substr(token, 1, ?) = ? AND expires_at > ?")
            args = [ID_LENGTH, sid, now]
            if owner is not None:
                sql += " AND username = ?"
                args.append(owner)
            rows = conn.execute(sql, args).fetchall()
            if len(rows) != 1:   # a clash of 64-bit prefixes is not worth guessing about
                return None
            key, user, ip, agent = rows[0]
            conn.execute("DELETE FROM sessions WHERE token = ?", (key,))
        return {"key": key, "username": user, "ip": ip or "", "user_agent": agent or ""}
    finally:
        conn.close()


def revoke_others(db_path: str, username: str, keep_key: str) -> int:
    """Sign the account out everywhere but the session `keep_key`."""
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            return conn.execute("DELETE FROM sessions WHERE username = ? AND token != ?",
                                (username, keep_key)).rowcount
    finally:
        conn.close()


def revoke_all(db_path: str, username: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            return conn.execute("DELETE FROM sessions WHERE username = ?", (username,)).rowcount
    finally:
        conn.close()
