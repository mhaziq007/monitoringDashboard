"""Lets tests import the backend (main, alerting) and the agent as top-level modules."""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "agent"))


@pytest.fixture(autouse=True)
def fast_auth(monkeypatch):
    """Real password hashing takes most of a second on purpose; tests that are
    not about it use a cheap work factor. Each test also starts with no
    failed sign-ins on record."""
    import auth
    import main
    monkeypatch.setattr(auth, "ITERATIONS", 1000)
    auth._dummy.cache_clear()
    main.login_limiter.clear()
    main.stream_tickets.clear()
    main.lockouts_logged.clear()
    main.lockout_notice.clear()
    # No geolocation database unless a test brings one: results must not
    # depend on what happens to be installed on the machine running them.
    import geo
    monkeypatch.setattr(main, "locator", geo.Locator(paths=[]))
    yield
    auth._dummy.cache_clear()
    main.login_limiter.clear()
    main.stream_tickets.clear()
    main.lockouts_logged.clear()
    main.lockout_notice.clear()
