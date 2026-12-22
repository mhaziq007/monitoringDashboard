"""One release job started by an agent or the dashboard. See docs/REMOTE_UPDATES.md."""
import sys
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
sys.path.append(str(ROOT / "agent"))
import update_auth  # noqa: E402
from envvars import env  # noqa: E402
import software_updates  # noqa: E402
TAG = re.compile(r"v([0-9]{1,8})\.([0-9]{1,8})\.([0-9]{1,8})")
SHA = re.compile("[0-9a-f]{40}")
# The first name is current; the second is what installs made before the
# project was renamed still use until install-*.sh runs again.
SERVICES = {"server": ("wyrmwatch", "homelab-dashboard"), "agent": ("wyrmwatch-agent", "homelab-agent")}
TASKS = ("Wyrmwatch Agent", "HomeLab Dashboard Agent")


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
    try:
        if os.name == "posix" and os.getuid() == 0 and ROOT.stat().st_uid != 0:
            return run("sudo", "-n", "-u", "#" + str(ROOT.stat().st_uid), "--", "git", *args)
        return run("git", *args)
    except subprocess.CalledProcessError as exc:
        if "dubious ownership" in (exc.stderr or "").lower():
            raise Blocked("Git rejected checkout ownership. Run the agent as the checkout owner.") from None
        if args[0] in ("ls-remote", "fetch"):
            raise Blocked("Git origin unavailable. Check noninteractive access for the service account.") from None
        raise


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


def installed(names, probe):
    """The first of `names` this machine has, or the current one if none."""
    for name in names:
        try:
            run(*probe(name))
            return name
        except (OSError, subprocess.CalledProcessError):
            pass
    return names[0]


def services(role):
    roles = {"server": ["server"], "agent": ["agent"], "both": ["server", "agent"]}[role]
    return [installed(SERVICES[r], lambda n: ("/usr/bin/systemctl", "cat", n + ".service")) for r in roles]


def restart(role):
    if platform.system() == "Windows":
        if role != "agent":
            raise Blocked("Windows supports the scheduled agent only")
        task = installed(TASKS, lambda n: ("schtasks.exe", "/Query", "/TN", n))
        run("schtasks.exe", "/End", "/TN", task)
        run("schtasks.exe", "/Run", "/TN", task)
        return
    for service in services(role):
        prefix = () if os.name == "posix" and os.getuid() == 0 else ("sudo", "-n")
        run(*prefix, "/usr/bin/systemctl", "restart", service + ".service")
        run("/usr/bin/systemctl", "is-active", "--quiet", service + ".service")


def check_permission(role):
    if platform.system() == "Linux" and os.getuid() != 0:
        for service in services(role):
            try:
                run("sudo", "-n", "-l", "/usr/bin/systemctl", "restart", service + ".service")
            except (OSError, subprocess.CalledProcessError):
                raise Blocked("Grant service restart permission before installing") from None


class Worker:
    def __init__(self, config):
        self.url = config["url"].rstrip("/")
        self.authenticated = config.get("authenticated") is True
        url = urlsplit(self.url)
        if not url.hostname or url.username or url.query or url.fragment or not (
            url.scheme == "https" or (self.authenticated and update_auth.private_http(self.url))
            or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))
        ):
            raise Blocked("Use HTTPS, loopback, or authenticated private HTTP")
        self.name = config["name"]
        self.role = config["role"]
        if self.role not in ("server", "agent", "both") or (
            platform.system() == "Windows" and self.role != "agent"
        ):
            raise Blocked("Unsupported service role")
        self.token = config["token"]
        self.running_revision = config.get("revision")
        self.signers = Path(config["signers"]).resolve()
        if ROOT in self.signers.parents and self.signers != ROOT / "scripts/release_signers":
            raise Blocked("Keep trusted signers outside the checkout")
        self.http = build_opener(NoRedirect)

    def poll(self, **fields):
        if fields.get("state") == "failed":
            # A Git failure must not require another successful Git invocation to report.
            revision = self.running_revision or software_updates.revision()
        else:
            revision = git("rev-parse", "HEAD")
        data = dict(name=self.name, role=self.role, platform=platform.system(),
                    revision=revision, **fields)
        payload = json.dumps(data).encode()
        if self.authenticated:
            body, _ = update_auth.post(self.url + update_auth.PROGRESS, update_auth.PROGRESS,
                                       update_auth.progress_key(self.token), payload, 8)
            return json.loads(body)
        request = Request(self.url + update_auth.PROGRESS, data=payload,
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
            agent = self.role == "server" or (0 <= age < min(15, time.monotonic() - start)
                    and result.get("agent_revision") == revision)
            if server and agent and time.monotonic() - start >= 8:
                return True
        return False

    def execute(self, command):
        job = command["job"]
        clean()
        before = git("rev-parse", "HEAD")
        if not self.signers.is_file():
            raise Blocked("Release signer missing. Check the configured path or upgrade the agent once.")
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
        check_permission(self.role)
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


def system_signers():
    if os.name == "nt":
        return Path(os.environ["ProgramData"]) / "Wyrmwatch/allowed_signers"
    return Path("/etc/wyrmwatch/allowed_signers")


def trusted_signers():
    explicit = env("UPDATE_SIGNERS")
    if explicit:
        return explicit
    default = Path.home() / ".config/wyrmwatch/allowed_signers"
    if default.exists():
        return default
    system = system_signers()
    if system.exists():
        return system
    # Verify with the already installed release's key, never one from the candidate.
    return ROOT / "scripts/release_signers"


def transient(command):
    """An install must outlive systemctl restarting the calling service."""
    environment = dict(os.environ)
    args = ["systemd-run", "--quiet", "--collect", "--pipe", "--wait"]
    if os.getuid() != 0:
        args.append("--user")
        environment.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    signers = env("UPDATE_SIGNERS")
    if signers:
        args.append("--setenv=WYRMWATCH_UPDATE_SIGNERS=" + signers)
    subprocess.run([*args, sys.executable, str(Path(__file__).resolve()), "--once"],
                   input=json.dumps(command), text=True, env=environment, check=True)


def once(command):
    helper = Worker(dict(command, signers=trusted_signers()))
    try:
        if command["action"] == "install" and platform.system() == "Linux" and "--once" not in sys.argv:
            transient(command)
            return
        result = helper.execute(command)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, Blocked) else (
            "Update error: " + type(exc).__name__ + ". Check Git access and restart permissions.")
        result = dict(job=command["job"], state="failed", detail=detail)
    for attempt in range(6):
        try:
            helper.poll(**result)
            return
        except (ValueError, OSError):
            if attempt == 5:
                raise
            time.sleep(5)


if __name__ == "__main__":
    once(json.load(sys.stdin))
