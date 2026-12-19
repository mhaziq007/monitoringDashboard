"""Report the running agent version and accept only dashboard release jobs."""
from functools import lru_cache
import json
from pathlib import Path
import platform
import re
import socket
import subprocess
import sys
import threading
from urllib.parse import urlsplit

import update_auth

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts" / "update_worker.py"
_lock = threading.Lock()


@lru_cache(maxsize=1)
def revision():
    # Capture once at startup. A checkout change alone is not a running upgrade.
    try:
        repo = ROOT / ".git"
        head = (repo / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:]
        if (repo / ref).exists():
            return (repo / ref).read_text().strip()
        for line in (repo / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return ""


def capabilities(url, signed=False):
    origin = urlsplit(url)
    secure = origin.scheme == "https" or (signed and update_auth.private_http(url)) or (
        origin.scheme == "http" and origin.hostname in ("127.0.0.1", "::1"))
    return dict(revision=revision(), platform=platform.system(), secure=secure)


def dispatch(url, job, receipt=None):
    if not isinstance(job, dict) or job.get("role") != "agent" or not capabilities(url, bool(receipt))["secure"]:
        return
    if job.get("action") not in ("check", "install") or type(job.get("job")) is not int:
        return
    token = receipt or job.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return
    if not _lock.acquire(blocking=False):
        return
    # The dashboard can select a release. It cannot supply a program, URL or service.
    command = {key: job.get(key) for key in ("action", "job", "target", "tag")}
    command.update(role="agent", name=socket.gethostname(), url=url.removesuffix("/api/report"),
                   token=token, authenticated=bool(receipt), revision=revision())

    def execute():
        try:
            subprocess.run([sys.executable, str(HELPER)], text=True, input=json.dumps(command), check=True)
        except (OSError, subprocess.CalledProcessError) as error:
            print("Could not start update helper:", type(error).__name__)
        finally:
            _lock.release()

    threading.Thread(target=execute, daemon=True, name="software-update").start()
