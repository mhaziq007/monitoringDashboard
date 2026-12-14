"""Explo: the discovery playlists it builds from ListenBrainz (Weekly
Exploration, Weekly Jams, Daily Jams, On Repeat, Fresh Releases) and its own
imported ones, which tracks made it into the library, and whether a run is
going, read every 10 minutes and shown on the Music page.

Explo's web UI API (src/web/backend/routes.go) sits behind a session: GET
/api/ui/auth/status says whether a login is configured at all
({"auth_disabled": true} leaves every route open); otherwise GET
/api/ui/csrf gives a session cookie and its CSRF token, and POST
/api/ui/login with the form fields username, password and csrf_token signs
that session in (the cookie changes then). Read: GET /api/ui/playlists?type=
<id> ({"tracks": [{rank, title, artist, release, coverPath, inLibrary}]}),
GET /api/ui/custom-playlists ([{id, name, source, track_count, last_fetched}])
and GET /api/ui/run/status ({"running", "exit_code"}). Covers are served by
Explo at /api/covers/<file>; they come through this server, and only those
it has just listed.

Explo's /api/ui/config is never read: it returns Explo's stored passwords
and API keys in plain text.

Told: nothing. A run that fails shows on the page; Explo down is its
service probe's job.
"""

import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import List, Optional

from apiclient import ApiError, Reading, as_int, load_settings, save_settings  # noqa: F401

POLL_EVERY = 600
TIMEOUT = 15
JSON_LIMIT = 4 * 1024 * 1024
COVER_MAX = 4 * 1024 * 1024
TRACKS = 50
SETTINGS_KEY = "explo"
DEFAULT_SETTINGS = {"enabled": False, "url": "", "username": "", "password": "", "names": "admins"}
PLAYLISTS = [("weekly-exploration", "Weekly Exploration"), ("weekly-jams", "Weekly Jams"),
             ("daily-jams", "Daily Jams"), ("on-repeat", "On Repeat"), ("fresh-releases", "Fresh Releases")]
CUSTOM_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
COVER = re.compile(r"^/api/covers/([A-Za-z0-9._-]{1,120})$")


def read_settings(db_path: str) -> dict:
    return load_settings(db_path, SETTINGS_KEY, DEFAULT_SETTINGS)


def write_settings(db_path: str, settings: dict):
    save_settings(db_path, SETTINGS_KEY, settings)


def public_settings(settings: dict) -> dict:
    return {"enabled": settings["enabled"], "url": settings["url"], "username": settings["username"],
            "has_password": bool(settings["password"]), "names": settings["names"]}


def ready(settings: dict) -> bool:
    return bool(settings["enabled"] and settings["url"])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Session:
    """A cookie jar kept between reads, so Explo is signed in once."""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect,
                                                  urllib.request.HTTPCookieProcessor(self.jar))
        self.signed_in = False

    def request(self, base: str, path: str, form: Optional[dict] = None, csrf: str = "", binary: bool = False):
        headers = {"User-Agent": "homelab-dashboard", "Accept": "*/*" if binary else "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if csrf:
            headers["X-CSRF-Token"] = csrf
        req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        shown = path.split("?")[0]
        try:
            with self.opener.open(req, timeout=TIMEOUT) as response:
                payload = response.read((COVER_MAX if binary else JSON_LIMIT) + 1)
                kind = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self.signed_in = False
                raise ApiError("Explo refused the dashboard's login (401)", refused=True, status=401)
            if 300 <= e.code < 400:
                raise ApiError(f"Explo answered with a redirect ({e.code}): use the address Explo itself listens on",
                               refused=True, status=e.code)
            raise ApiError(f"Explo answered {e.code} to {shown}", refused=e.code == 403, status=e.code)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ApiError(f"could not reach Explo: {getattr(e, 'reason', e)}")
        if binary:
            return payload, kind
        try:
            return json.loads(payload) if payload.strip() else None
        except ValueError:
            raise ApiError("Explo's answer was not JSON: is this the right URL?", refused=True)

    def sign_in(self, settings: dict):
        status = None
        try:
            status = self.request(settings["url"], "/api/ui/auth/status")
        except ApiError as e:
            if e.status != 401:
                raise
        if isinstance(status, dict) and status.get("auth_disabled"):
            self.signed_in = True
            return
        if isinstance(status, dict) and status.get("authenticated"):
            self.signed_in = True
            return
        if not settings["username"] or not settings["password"]:
            raise ApiError("Explo asks for a login: enter its user name and password", refused=True)
        csrf = self.request(settings["url"], "/api/ui/csrf")
        token = csrf.get("csrf_token") if isinstance(csrf, dict) else ""
        self.request(settings["url"], "/api/ui/login",
                     form={"username": settings["username"], "password": settings["password"], "csrf_token": token},
                     csrf=token)
        self.signed_in = True

    def get(self, settings: dict, path: str):
        if not self.signed_in:
            self.sign_in(settings)
        try:
            return self.request(settings["url"], path)
        except ApiError as e:
            if e.status != 401:
                raise
            self.sign_in(settings)            # the session ran out: once more
            return self.request(settings["url"], path)


def _when(value) -> Optional[float]:
    if not isinstance(value, str) or not value or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value.replace("Z", "+00:00"))).timestamp()
    except ValueError:
        return None


def parse_tracks(data) -> List[dict]:
    tracks = data.get("tracks") if isinstance(data, dict) else None
    out = []
    for t in tracks or []:
        if not isinstance(t, dict):
            continue
        cover = COVER.match(str(t.get("coverPath") or ""))
        out.append({"rank": as_int(t.get("rank")), "title": str(t.get("title") or t.get("Title") or "")[:200],
                    "artist": str(t.get("artist") or t.get("Artist") or "")[:200],
                    "album": str(t.get("release") or t.get("Album") or "")[:200],
                    "cover": cover.group(1) if cover else "",
                    "in_library": t.get("inLibrary") if isinstance(t.get("inLibrary"), bool) else None})
    return out[:TRACKS]


def fetch(settings: dict, session: Session) -> dict:
    playlists = []
    for pid, name in PLAYLISTS:
        try:
            tracks = parse_tracks(session.get(settings, f"/api/ui/playlists?type={pid}"))
        except ApiError as e:
            if e.status not in (400, 404):
                raise
            continue                          # an Explo too old for this playlist: "unknown playlist type"
        if tracks:
            playlists.append({"id": pid, "name": name, "custom": False, "tracks": tracks})
    custom = session.get(settings, "/api/ui/custom-playlists")
    for c in custom if isinstance(custom, list) else []:
        if not isinstance(c, dict) or not CUSTOM_ID.match(str(c.get("id") or "")):
            continue
        tracks = parse_tracks(session.get(settings, f"/api/ui/playlists?type={c['id']}"))
        playlists.append({"id": c["id"], "name": str(c.get("name") or c["id"])[:80], "custom": True,
                          "source": str(c.get("source") or "")[:20], "fetched": _when(c.get("last_fetched")),
                          "tracks": tracks})
    run = session.get(settings, "/api/ui/run/status")
    run = run if isinstance(run, dict) else {}
    return {"playlists": playlists,
            "run": {"running": bool(run.get("running")), "exit_code": as_int(run.get("exit_code"))}}


def fetch_cover(settings: dict, session: Session, name: str):
    data, kind = session.request(settings["url"], f"/api/covers/{urllib.parse.quote(name)}", binary=True)
    kind = kind.split(";")[0].strip().lower()
    if not kind.startswith("image/"):
        raise ApiError("Explo sent something other than a picture")
    return data, kind


class Status:
    def __init__(self):
        self.reset()

    def reset(self):
        self.configured = False
        self.reading = Reading()
        self.session = Session()

    @property
    def data(self) -> Optional[dict]:
        return self.reading.data if self.configured else None

    def shown_covers(self) -> set:
        return {t["cover"] for p in (self.data or {}).get("playlists", []) for t in p["tracks"] if t["cover"]}

    def public(self) -> dict:
        return {"configured": self.configured, **self.reading.public()}
