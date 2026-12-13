"""The restore drill: scripts/restore.sh on a real snapshot made by backups.snapshot."""

import gzip
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

import backups
import main

ROOT = pathlib.Path(__file__).resolve().parent.parent
PASSWORD = "first-password"
as_root = pytest.mark.skipif(os.geteuid() != 0, reason="a restore needs root")


def checkout(tmp_path):
    """A stand-in checkout: this script, and the backend's code linked in, so a
    restore replaces tmp_path/backend/history.db and nothing real."""
    (tmp_path / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "restore.sh", tmp_path / "scripts")
    backend = tmp_path / "backend"
    backend.mkdir()
    for item in (ROOT / "backend").iterdir():
        if item.suffix == ".py" or item.name in ("geoip", "services.json"):
            (backend / item.name).symlink_to(item)
    # The script runs the backend's venv python: here, the one running the tests.
    (backend / ".venv" / "bin").mkdir(parents=True)
    (backend / ".venv" / "bin" / "python").symlink_to(sys.executable)
    return tmp_path


def run(repo, *args):
    env = {k: v for k, v in os.environ.items() if k != "HOMELAB_DB_PATH"}
    return subprocess.run(["bash", str(repo / "scripts" / "restore.sh"), *args],
                          capture_output=True, text=True, env=env, timeout=120)


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    """A dashboard database with an account, a node and a setting, backed up
    the way the nightly backup does it. Returns (path, sha256)."""
    db = tmp_path / "live-source.db"
    monkeypatch.setattr(main, "DB_PATH", str(db))
    main.init_db()
    main.devices.clear()
    c = TestClient(main.app)
    c.post("/api/auth/register", json={"username": "admin", "password": PASSWORD})
    c.post("/api/report", json={"hostname": "griffin", "cpu_usage": 3, "disks": []},
           headers={"X-Agent-Key": main.get_agent_auth_key()})
    main.save_devices_to_db(main.device_rows())
    main.devices.clear()
    path, sha, _ = backups.snapshot(str(db), str(tmp_path / "snapshots"))
    final = tmp_path / "homelab-dashboard-2026-12-13.db.gz"
    shutil.move(path, final)
    return final, sha


def test_the_script_parses():
    subprocess.run(["bash", "-n", str(ROOT / "scripts" / "restore.sh")], check=True)


def test_a_good_backup_passes_the_check_and_nothing_changes(tmp_path, snapshot):
    repo = checkout(tmp_path / "repo")
    path, sha = snapshot
    r = run(repo, "--check", "--sha256", sha, str(path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Checksum matches" in r.stdout and "Integrity check passed" in r.stdout
    assert "Accounts: admin (admin)" in r.stdout and "Nodes: 1" in r.stdout
    assert "Nothing was changed" in r.stdout
    assert not (repo / "backend" / "history.db").exists()
    assert not list((repo / "backend").glob(".restore-*"))


def test_a_plain_database_works_too(tmp_path, snapshot):
    repo = checkout(tmp_path / "repo")
    plain = tmp_path / "plain.db"
    with gzip.open(snapshot[0]) as g, open(plain, "wb") as f:
        shutil.copyfileobj(g, f)
    assert run(repo, "--check", str(plain)).returncode == 0


@pytest.mark.parametrize("damage, message", [
    ("checksum", "Checksum mismatch"),
    ("truncated", "Could not unpack it"),
    ("not sqlite", "not an SQLite database"),
    ("corrupt", "integrity check failed"),
    ("no accounts", "no accounts"),
])
def test_a_bad_backup_is_refused(tmp_path, snapshot, damage, message):
    repo = checkout(tmp_path / "repo")
    path, sha = snapshot
    args = ["--check"]
    if damage == "checksum":
        args += ["--sha256", "0" * 64]
    elif damage == "truncated":
        path.write_bytes(path.read_bytes()[:400])
    elif damage == "not sqlite":
        path.write_bytes(gzip.compress(b"just some text, not a database"))
    elif damage in ("corrupt", "no accounts"):
        raw = tmp_path / "raw.db"
        raw.write_bytes(gzip.decompress(path.read_bytes()))
        if damage == "no accounts":
            conn = sqlite3.connect(raw)
            with conn:
                conn.execute("DELETE FROM users")
            conn.close()
        else:
            data = bytearray(raw.read_bytes())
            page = int.from_bytes(data[16:18], "big")
            # Every page but the first (the file header) overwritten: tables and indexes alike.
            for start in range(page, len(data), page):
                data[start:start + page] = os.urandom(page)
            raw.write_bytes(bytes(data))
        path = raw
    r = run(repo, *args, str(path))
    assert r.returncode != 0
    assert message in r.stdout + r.stderr, r.stdout + r.stderr


def test_a_restore_needs_root_unless_only_checking(tmp_path, snapshot):
    if os.geteuid() == 0:
        pytest.skip("running as root")
    r = run(checkout(tmp_path / "repo"), str(snapshot[0]))
    assert r.returncode != 0 and "needs root" in r.stderr


@as_root
def test_a_restore_swaps_the_database_in_and_keeps_the_old_one(tmp_path, snapshot):
    repo = checkout(tmp_path / "repo")
    live = repo / "backend" / "history.db"
    live.write_bytes(b"the database it replaces")
    (repo / "backend" / "history.db-journal").write_bytes(b"its journal")

    r = run(repo, "--yes", str(snapshot[0]))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Restored" in r.stdout

    # The backup is the live database now, as the server will read it...
    assert live.stat().st_mode & 0o777 == 0o600
    conn = sqlite3.connect(live)
    assert conn.execute("SELECT username FROM users").fetchall() == [("admin",)]
    conn.close()
    # ...the one it replaced is kept, journal and all, and nothing stale is left beside it.
    kept = sorted((repo / "backend").glob("history.db.before-restore-*"))
    assert len(kept) == 2 and kept[1].name == kept[0].name + "-journal"
    assert kept[0].read_bytes() == b"the database it replaces" and kept[1].read_bytes() == b"its journal"
    assert not (repo / "backend" / "history.db-journal").exists()
    assert not list((repo / "backend").glob(".restore-*"))


@as_root
def test_the_restored_database_serves_the_dashboard(tmp_path, snapshot, monkeypatch):
    repo = checkout(tmp_path / "repo")
    assert run(repo, "--yes", str(snapshot[0])).returncode == 0
    monkeypatch.setattr(main, "DB_PATH", str(repo / "backend" / "history.db"))
    main.devices.clear()
    main.init_db()
    main.load_devices_from_db()
    assert list(main.devices) == ["griffin"]
    c = TestClient(main.app)
    token = c.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).json()["token"]
    r = c.get("/api/devices", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200 and list(r.json()) == ["griffin"]
    main.devices.clear()


def test_a_declined_restore_changes_nothing(tmp_path, snapshot):
    if os.geteuid() != 0:
        pytest.skip("a restore needs root")
    repo = checkout(tmp_path / "repo")
    live = repo / "backend" / "history.db"
    live.write_bytes(b"keep me")
    r = subprocess.run(["bash", str(repo / "scripts" / "restore.sh"), str(snapshot[0])],
                       input="n\n", capture_output=True, text=True, timeout=120)
    assert r.returncode != 0 and "Nothing changed" in r.stdout
    assert live.read_bytes() == b"keep me"
