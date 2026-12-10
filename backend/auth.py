"""Passwords, session tokens and the sign-in rate limit.

Kept apart from main.py so the pieces that guard the dashboard once it is
reachable from the internet are small and easy to test.
"""

import functools
import hashlib
import hmac
import math
import secrets
from collections import deque
from typing import Deque, Dict, Optional, Tuple

# PBKDF2-HMAC-SHA256 work factor (OWASP's figure for 2023 onwards). Hashes
# made before this was stored with the hash used LEGACY_ITERATIONS; they still
# verify and are upgraded at the next successful sign-in.
ITERATIONS = 600_000
LEGACY_ITERATIONS = 100_000
_PREFIX = "pbkdf2_sha256$"

USERNAME_LENGTH = (3, 64)
PASSWORD_LENGTH = (10, 256)   # new passwords; existing shorter ones still sign in

SESSION_DAYS = 14


def _derive(password: str, salt: bytes, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()


def hash_password(password: str, iterations: Optional[int] = None) -> Tuple[str, str]:
    """(stored hash, salt hex). The hash carries its own iteration count."""
    iterations = iterations or ITERATIONS
    salt = secrets.token_bytes(16)
    return f"{_PREFIX}{iterations}${_derive(password, salt, iterations)}", salt.hex()


def _iterations(stored_hash: str) -> Tuple[int, str]:
    if stored_hash.startswith(_PREFIX):
        count, _, digest = stored_hash[len(_PREFIX):].partition("$")
        return int(count), digest
    return LEGACY_ITERATIONS, stored_hash


def verify_password(password: str, stored_hash: str, salt_hex: str) -> bool:
    iterations, digest = _iterations(stored_hash)
    return hmac.compare_digest(_derive(password, bytes.fromhex(salt_hex), iterations), digest)


def needs_rehash(stored_hash: str) -> bool:
    return _iterations(stored_hash)[0] < ITERATIONS


@functools.lru_cache(maxsize=1)
def _dummy() -> Tuple[str, str]:
    return hash_password(secrets.token_hex(16))


def burn_time(password: str):
    """Spend as long as a real check, so an unknown username answers no faster
    than a wrong password and usernames cannot be found by timing."""
    verify_password(password, *_dummy())


def password_problem(password, username: str = "") -> Optional[str]:
    """Why a new password is not acceptable, or None."""
    low, high = PASSWORD_LENGTH
    if not isinstance(password, str) or not low <= len(password) <= high:
        return f"The password must be {low} to {high} characters"
    if username and password.strip().lower() == username.strip().lower():
        return "The password must not be the username"
    return None


def username_problem(username) -> Optional[str]:
    low, high = USERNAME_LENGTH
    if not isinstance(username, str) or not low <= len(username.strip()) <= high:
        return f"The username must be {low} to {high} characters"
    return None


def new_session_token() -> str:
    return secrets.token_hex(32)


def session_key(token: str) -> str:
    """What the sessions table stores: a hash of the token, so the database
    (and the nightly backup copied to another node) holds no live sessions."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class LoginLimiter:
    """Failed sign-ins in a sliding window, per client address and per username.

    An attempt counts as a failure from the moment it starts and is forgiven
    when it succeeds, so a burst of parallel guesses cannot all slip in before
    the first one is recorded. The per-username limit stops guessing spread
    over many addresses; it also means someone can keep you out for up to one
    window by failing on purpose, which is the price of not being guessable.
    """

    MAX_KEYS = 10_000   # bounds memory when guesses come from many addresses or names

    def __init__(self, per_ip: int = 5, per_user: int = 20, window: float = 900):
        self.per_ip, self.per_user, self.window = per_ip, per_user, window
        self._hits: Dict[str, Deque[float]] = {}

    def _recent(self, key: str, now: float) -> Deque[float]:
        hits = self._hits.get(key)
        if hits is None:
            return deque()
        while hits and hits[0] <= now - self.window:
            hits.popleft()
        if not hits:
            del self._hits[key]
        return hits

    def _wait(self, key: str, limit: int, now: float) -> float:
        hits = self._recent(key, now)
        return hits[-limit] + self.window - now if len(hits) >= limit else 0.0

    @staticmethod
    def _keys(ip: str, username: str) -> Tuple[str, str]:
        return f"ip:{ip or 'unknown'}", f"user:{(username or '').strip().lower()}"

    def begin(self, ip: str, username: str, now: float) -> int:
        """Seconds to wait before trying again (the attempt is refused), or 0
        (the attempt is counted and may go ahead)."""
        ip_key, user_key = self._keys(ip, username)
        wait = max(self._wait(ip_key, self.per_ip, now), self._wait(user_key, self.per_user, now))
        if wait > 0:
            return max(1, math.ceil(wait))
        if len(self._hits) >= self.MAX_KEYS:
            for key in list(self._hits):
                self._recent(key, now)
            while len(self._hits) > self.MAX_KEYS - 2:   # room for this attempt's two keys
                del self._hits[next(iter(self._hits))]
        for key in (ip_key, user_key):
            self._hits.setdefault(key, deque()).append(now)
        return 0

    def succeeded(self, ip: str, username: str):
        """The right password: this address and name start with a clean slate."""
        for key in self._keys(ip, username):
            self._hits.pop(key, None)

    def clear(self):
        self._hits.clear()


class StreamTickets:
    """Short-lived, single-use tickets for opening the event stream.

    EventSource cannot send headers, so the stream is opened with a ticket
    in its URL rather than the session token: URLs end up in proxy access
    logs, and a used or 30-second-old ticket is worth nothing there.
    """

    LIFETIME = 30   # seconds
    MAX = 1000      # outstanding tickets kept at most

    def __init__(self):
        self._tickets: Dict[str, Tuple[str, float]] = {}   # ticket -> (session key, expires)

    def issue(self, session: str, now: float) -> str:
        for ticket in [t for t, (_, expires) in self._tickets.items() if expires <= now]:
            del self._tickets[ticket]
        while len(self._tickets) >= self.MAX:
            del self._tickets[next(iter(self._tickets))]
        ticket = secrets.token_urlsafe(24)
        self._tickets[ticket] = (session, now + self.LIFETIME)
        return ticket

    def redeem(self, ticket: Optional[str], now: float) -> Optional[str]:
        """The session key the ticket was issued for, once; None otherwise."""
        found = self._tickets.pop(ticket, None) if ticket else None
        if found is None or found[1] <= now:
            return None
        return found[0]

    def forget(self, session: str):
        """Drop the tickets of a session that was just signed out."""
        for ticket in [t for t, (key, _) in self._tickets.items() if key == session]:
            del self._tickets[ticket]

    def clear(self):
        self._tickets.clear()
