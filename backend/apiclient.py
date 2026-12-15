"""One way to ask another app's HTTP API, for the integrations that read
apps on the LAN with a key the admin saved under Settings (downloads.py,
jellyfin.py, backrest.py, netalertx.py, router.py, seerr.py, tdarr.py,
omniroute.py, openwebui.py, ollama.py).

Never through a proxy and never following a redirect: a redirect usually
means a login page (Authelia) in front of the app, and following it could
carry the key somewhere else. Errors say whether the app answered and said
no (`refused`: the key or the address is wrong, which is worth an alert) or
could not be reached (the services probe's job).
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

TIMEOUT = 10
JSON_LIMIT = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class ApiError(Exception):
    def __init__(self, message: str, refused: bool = False, status: Optional[int] = None):
        super().__init__(message)
        self.refused = refused     # the app answered and said no: the key or the URL, not the network
        self.status = status


def call(app: str, base: str, path: str, headers: Optional[dict] = None, body=None, form: Optional[dict] = None,
         method: Optional[str] = None, binary: bool = False, limit: int = JSON_LIMIT, timeout: float = TIMEOUT,
         want_headers: bool = False):
    """Ask `base` + `path`. `body` goes as JSON, `form` as a form; either makes
    it a POST. Returns the JSON (or (bytes, content type) when `binary`), and
    with `want_headers` the response's headers as well."""
    sent = {"User-Agent": "homelab-dashboard", "Accept": "*/*" if binary else "application/json",
            **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        sent["Content-Type"] = "application/x-www-form-urlencoded"
    request = urllib.request.Request(base.rstrip("/") + path, data=data, headers=sent,
                                     method=method or ("POST" if data is not None else "GET"))
    shown = path.split("?")[0]
    try:
        with _opener.open(request, timeout=timeout) as response:
            payload = response.read(limit + 1)
            kind = response.headers.get("Content-Type", "")
            got = response.headers
    except urllib.error.HTTPError as e:
        raise _refusal(app, e, shown, _detail(e))
    except urllib.error.URLError as e:
        raise ApiError(f"could not reach {app}: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise ApiError(f"could not reach {app}: {e}")
    if len(payload) > limit:
        raise ApiError(f"{app}'s answer to {shown} was too large")
    if binary:
        result = (payload, kind)
    else:
        try:
            result = json.loads(payload) if payload.strip() else None
        except ValueError:
            raise ApiError(f"{app}'s answer was not JSON: is this the right URL?", refused=True)
    return (result, got) if want_headers else result


def _detail(e: urllib.error.HTTPError) -> str:
    """What an app said when it refused, from its JSON answer: its message,
    and for a validation error (Laravel's 422) the first problem of each field."""
    try:
        said = json.loads(e.read(65536) or b"null")
    except (ValueError, OSError):
        return ""
    if not isinstance(said, dict):
        return ""
    parts = []
    message = said.get("detail") or said.get("error") or said.get("message") or ""
    if isinstance(message, dict):
        message = message.get("message") or ""
    if isinstance(message, str) and message:
        parts.append(message)
    fields = said.get("errors") or said.get("data")
    if isinstance(fields, dict):
        for field, problems in list(fields.items())[:3]:
            problem = problems[0] if isinstance(problems, list) and problems else problems
            if isinstance(problem, str):
                parts.append(f"{field}: {problem}")
    return " ".join(parts)[:300]


def _refusal(app: str, e: urllib.error.HTTPError, shown: str, detail: str = "") -> ApiError:
    if 300 <= e.code < 400:
        return ApiError(f"{app} answered with a redirect ({e.code}): a login page in front of it? Use the "
                        f"address {app} itself listens on", refused=True, status=e.code)
    said = f": {detail}" if detail else ""
    if e.code == 401:
        return ApiError(f"{app} refused the dashboard's key (401){said}", refused=True, status=401)
    if e.code == 403:
        return ApiError(f"{app} refused {shown} (403): the key may not do this{said}", refused=True, status=403)
    return ApiError(f"{app} answered {e.code} to {shown}" + (f": {detail}" if detail else ""),
                    refused=e.code != 404 and e.code < 500, status=e.code)


def open_stream(app: str, base: str, path: str, headers: Optional[dict] = None, body=None,
                timeout: float = TIMEOUT):
    """POST `body` as JSON like call(), but return the open response, to be
    read as it arrives (line by line) and closed by the caller."""
    sent = {"User-Agent": "homelab-dashboard", "Accept": "text/event-stream, application/json",
            "Content-Type": "application/json", **(headers or {})}
    request = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(), headers=sent,
                                     method="POST")
    shown = path.split("?")[0]
    try:
        return _opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise _refusal(app, e, shown, _detail(e))
    except urllib.error.URLError as e:
        raise ApiError(f"could not reach {app}: {e.reason}")
    except (TimeoutError, OSError) as e:
        raise ApiError(f"could not reach {app}: {e}")


def clean_url(value, app: str) -> str:
    """An app's address as typed: http(s), no user:password@, no trailing slash."""
    url = str(value or "").strip().rstrip("/")
    if not url:
        return ""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{app}'s URL must start with http:// or https://")
    if "@" in parts.netloc:
        raise ValueError(f"leave the user name and password out of {app}'s URL")
    if parts.query or parts.fragment:
        raise ValueError(f"{app}'s URL takes no ?query or #fragment")
    return url


def clean_secret(value, what: str, longest: int = 256) -> str:
    secret = str(value or "").strip()
    if len(secret) > longest or any(c.isspace() for c in secret):
        raise ValueError(f"that does not look like a {what}")
    return secret


def as_int(value) -> Optional[int]:
    """An integer from JSON, or from proto3 JSON's quoted int64."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == value and abs(value) < 2 ** 63:
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


class Reading:
    """One app's last reading, and since when it has been failing."""

    def __init__(self):
        self.ok: Optional[bool] = None
        self.error = ""
        self.refused = False
        self.checked: Optional[float] = None
        self.failing_since: Optional[float] = None
        self.data: Optional[dict] = None

    def succeeded(self, data: dict, now: float):
        self.ok, self.error, self.refused, self.checked, self.failing_since = True, "", False, now, None
        self.data = data

    def failed(self, error: Exception, now: float):
        self.ok, self.error, self.checked = False, str(error), now
        self.refused = bool(getattr(error, "refused", False))
        if self.failing_since is None:
            self.failing_since = now

    def public(self) -> dict:
        return {"ok": self.ok, "error": self.error, "checked": self.checked}


# --- Settings kept as one JSON value in the settings table ---------------------------

# What an integration's alerts do: sent to the notification channels, kept to the
# Alerts page, or not raised at all.
ALERT_MODES = ("notify", "quiet", "off")
SHOWN_TO = ("admins", "everyone")


def load_settings(db_path: str, key: str, defaults: dict) -> dict:
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    finally:
        conn.close()
    return {**defaults, **(json.loads(row[0]) if row else {})}


def save_settings(db_path: str, key: str, value):
    import sqlite3
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    finally:
        conn.close()
