"""Private HTTP enrollment is local to the dashboard host. Never expose keys via HTTP."""
import argparse
import hashlib
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import time
from envvars import env

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

import report_shape

sys.path.append(str(Path(__file__).resolve().parents[1] / "agent"))
import update_auth as wire  # noqa: E402


def key_file(name):
    directory = Path(env("LAN_KEYS") or Path.home() / ".config/wyrmwatch/lan-keys")
    return directory / (hashlib.sha256(name.encode()).hexdigest() + ".key")


def provision(name, rotate=False):
    if not report_shape.valid_hostname(name):
        raise ValueError("Use the exact hostname from Devices")
    path = key_file(name)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() and not rotate:
        return path.read_text(encoding="ascii").strip()
    key = wire.PREFIX + secrets.token_urlsafe(32)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(key.encode("ascii"))
    os.replace(tmp.name, path)
    return key


def allowed(request):
    peer = request.client.host if request.client else ""
    return request.url.scheme == "https" or peer in ("127.0.0.1", "::1") or wire.private_ip(peer)


def authenticate(db, request, key, path, payload):
    proof = request.headers.get(wire.HEADER, "")
    if not key or not allowed(request) or not wire.validate(key, path, payload, proof):
        raise HTTPException(401, "Authentication failed")
    now = int(time.time())
    db.execute("CREATE TABLE IF NOT EXISTS used_proofs(proof TEXT PRIMARY KEY, expires INTEGER)")
    db.execute("DELETE FROM used_proofs WHERE expires < ?", (now,))
    try:
        db.execute("INSERT INTO used_proofs VALUES(?,?)", (proof, int(proof[:10]) + wire.SKEW))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Duplicate signed request") from None
    return proof


def answer(data, key, proof):
    result = JSONResponse(data)
    result.headers[wire.HEADER] = wire.reply_signature(key, proof, result.body)
    return result


async def raw_body(request: Request):
    return await request.body()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run locally as the dashboard account. Output is secret.")
    parser.add_argument("hostname")
    parser.add_argument("--rotate", action="store_true")
    args = parser.parse_args()
    print(provision(args.hostname, args.rotate))
