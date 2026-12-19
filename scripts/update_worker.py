"""Independent, opt-in release worker. See docs/REMOTE_UPDATES.md."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

ROOT = Path(__file__).resolve().parents[1]
TAG = re.compile(r"v([0-9]{1,8})\.([0-9]{1,8})\.([0-9]{1,8})")
SHA = re.compile("[0-9a-f]{40}")
TASK = "HomeLab Dashboard Agent"


class Blocked(Exception):
    """Safe to display to an administrator."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def run(*args):
    result = subprocess.run(args, cwd=ROOT, timeout=90, check=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"})
    return result.stdout.strip()


def git(*args):
    return run("git", *args)


def clean():
    if git("symbolic-ref", "--short", "HEAD") != "main":
        raise Blocked("Only a main checkout can be updated")
    if git("status", "--porcelain", "--untracked-files=no"):
        raise Blocked("Local edits detected. Reconcile the checkout first.")


def release(signers):
    """Resolve a signed version tag against the locally configured origin."""
    refs = git("ls-remote", "--refs", "--tags", "origin", "refs/tags/v*")
    versions = []
    for line in refs.splitlines():
        oid, ref = line.split()
        match = TAG.fullmatch(ref.removeprefix("refs/tags/"))
        if match and SHA.fullmatch(oid):
            versions.append((tuple(map(int, match.groups())), match[0], oid))
    if not versions:
        raise Blocked("No vMAJOR.MINOR.PATCH releases on origin")
    _, tag, oid = max(versions)
    git("fetch", "--no-tags", "origin", "refs/tags/" + tag)
    if git("rev-parse", "FETCH_HEAD") != oid:
        raise Blocked("Release moved during verification")
    try:
        contents = git("cat-file", "tag", oid)
        header, _, message = contents.partition("\n\n")
        if ("tag " + tag not in header.splitlines() or "type commit" not in header.splitlines()
                or "-----BEGIN SSH SIGNATURE-----" not in message):
            raise Blocked("Expected a signed SSH release tag")
        git("-c", "gpg.ssh.allowedSignersFile=" + str(signers),
            "-c", "gpg.program=disabled-pgp", "-c", "gpg.x509.program=disabled-x509",
            "verify-tag", oid)
    except subprocess.CalledProcessError:
        raise Blocked("Release signature is missing or untrusted") from None
    target = git("rev-parse", oid + "^{commit}")
    try:
        git("merge-base", "--is-ancestor", "HEAD", target)
    except subprocess.CalledProcessError:
        raise Blocked("Release is behind this checkout or has diverged") from None
    return tag, target


def restart(role):
    if platform.system() == "Windows":
        if role != "agent":
            raise Blocked("Windows supports the scheduled agent only")
        run("schtasks.exe", "/End", "/TN", TASK)
        run("schtasks.exe", "/Run", "/TN", TASK)
        return
    for service in (["homelab-dashboard"] if role != "agent" else []) + (
            ["homelab-agent"] if role != "server" else []):
        run("sudo", "-n", "/usr/bin/systemctl", "restart", service + ".service")
        run("/usr/bin/systemctl", "is-active", "--quiet", service + ".service")


class Worker:
    def __init__(self, config):
        self.url = config["url"].rstrip("/")
        url = urlsplit(self.url)
        if not url.hostname or url.username or url.query or url.fragment or not (
            url.scheme == "https" or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))
        ):
            raise Blocked("Use HTTPS or a loopback HTTP address")
        self.name = config["name"]
        self.role = config["role"]
        if self.role not in ("server", "agent", "both") or (
            platform.system() == "Windows" and self.role != "agent"
        ):
            raise Blocked("Unsupported service role")
        self.token = config["token"]
        self.signers = Path(config["signers"]).resolve(strict=True)
        if ROOT in self.signers.parents:
            raise Blocked("Keep trusted signers outside the checkout")
        self.http = build_opener(NoRedirect)

    def poll(self, **fields):
        data = dict(name=self.name, role=self.role, platform=platform.system(),
                    revision=git("rev-parse", "HEAD"), **fields)
        request = Request(self.url + "/api/updater/poll", data=json.dumps(data).encode(),
                          headers={"Content-Type": "application/json", "X-Update-Token": self.token})
        with self.http.open(request, timeout=8) as response:
            return json.load(response)

    def healthy(self, job, revision, state):
        start = time.monotonic()
        while time.monotonic() - start < 90:
            time.sleep(4)
            try:
                result = self.poll(job=job, state=state, detail="Waiting for service health")
            except (OSError, ValueError):
                continue
            server = self.role == "agent" or result.get("server") == revision
            age = result.get("agent_age", float("inf"))
            agent = self.role == "server" or 0 <= age < min(15, time.monotonic() - start)
            if server and agent and time.monotonic() - start >= 8:
                return True
        return False

    def execute(self, command):
        job = command["job"]
        clean()
        before = git("rev-parse", "HEAD")
        tag, target = release(self.signers)
        if command["action"] == "check":
            return dict(job=job, state="done", tag=tag, candidate=target,
                        detail=tag + (" installed" if target == before else " available"))
        if (command["action"] != "install" or tag != command["tag"]
                or target != command["target"] or target == before):
            raise Blocked("Release changed. Run a fresh check.")
        paths = []
        if self.role != "agent":
            paths.append("backend/requirements.txt")
        if self.role != "server":
            paths.append("agent/requirements.txt")
        if git("diff", "--name-only", before, target, "--", *paths):
            raise Blocked("Dependencies changed. Update manually on this host.")
        if not self.poll(job=job, state="restarting", detail="Applying " + tag).get("accepted"):
            raise Blocked("Job is no longer active")
        clean()
        if git("rev-parse", "HEAD") != before:
            raise Blocked("Checkout changed during verification")
        try:
            git("merge", "--ff-only", "--no-overwrite-ignore", target)
            restart(self.role)
            if not self.healthy(job, target, "restarting"):
                raise Blocked("Service health check failed")
        except Exception:
            if git("rev-parse", "HEAD") != target:
                raise Blocked("Could not apply release. Check the local checkout.") from None
            try:
                clean()
                git("reset", "--keep", before)
                restart(self.role)
                restored = self.healthy(job, before, "recovering")
            except Exception:
                restored = False
            raise Blocked("Update failed. " + ("Previous version restored." if restored
                          else "Recovery unconfirmed. Inspect this host.")) from None
        return dict(job=job, state="done", detail=tag + " installed and healthy")

    def serve(self):
        pending = None
        while True:
            try:
                if pending:
                    self.poll(**pending)
                    pending = None
                else:
                    command = self.poll()
                    if command.get("job"):
                        try:
                            pending = self.execute(command)
                        except Exception as exc:
                            detail = str(exc) if isinstance(exc, Blocked) else (
                                "Worker error: " + type(exc).__name__ + ". Check Git access and service permissions.")
                            pending = dict(job=command["job"], state="failed", detail=detail)
                        continue
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print("Worker unavailable:", type(exc).__name__, flush=True)
            time.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    config = parser.parse_args().config.resolve(strict=True)
    if ROOT in config.parents:
        parser.error("Keep the worker configuration outside the checkout")
    Worker(json.loads(config.read_text(encoding="utf-8-sig"))).serve()
