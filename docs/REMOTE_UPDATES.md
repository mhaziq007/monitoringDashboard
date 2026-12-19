# Updating from the dashboard

Open **Settings → Software updates** as an administrator. Devices come from the existing reports. Choose **Check all**, review the proposed versions, then try one agent before using **Update selected** or **Update all agents**. The dashboard has its own confirmation because its restart briefly disconnects the browser.

## One-time upgrade

1. Use your normal manual update procedure once for the server and each older agent. Restart the services. The software updates page marks older agents with **Upgrade agent once**.
2. Use the existing key over HTTPS or configure authenticated private HTTP as described below. Loopback HTTP is supported on the dashboard host. The network must permit reports and the short-lived job callback at `POST /api/updater/progress`. A network limited to `/api/report` alone cannot complete updates.
3. Provide the trusted publisher's **public** SSH allowed-signers file during that upgrade. The helper checks `HOMELAB_UPDATE_SIGNERS`, then the service account's `~/.config/wyrmwatch/allowed_signers`, then `/etc/wyrmwatch/allowed_signers` on Linux or `%ProgramData%/Wyrmwatch/allowed_signers` on Windows. A line looks like `publisher namespaces="git" ssh-ed25519 AAAA...`. Verify the key independently and keep the private key off the machines.
4. Ensure the checkout is clean on `main`, with the intended Git origin and noninteractive read access. Use Git with SSH tag verification support and Python 3.10+. The service needs permission to update its checkout and restart its own services.

No worker registration, persistent update service or additional long-lived token is required. If you used the previous pilot, stop and disable its standalone updater service or task when transitioning. Keep the monitoring agent and dashboard running.

## Private LAN and Tailscale HTTP

No domain is required. Use a literal RFC 1918 address, Tailscale IPv4 address (100.64.0.0/10) or IPv6 unique local address (including Tailscale IPv6). Public IPs, ordinary DNS names, MagicDNS names, redirects and proxies are not accepted for signed HTTP. HTTPS still supports hostnames. Use HTTPS or a trusted local connection for browser administration. Signed messages authenticate the agent and dashboard but do not encrypt plain HTTP traffic.

1. Upgrade the server and the target agent code first. Keep the publisher's trusted public signing key configured as above. Older agent versions send their configured key in a header, so never give them a private HTTP key.
2. On the dashboard host, from the repository root as the dashboard service account, run `backend/.venv/bin/python backend/lan_auth.py HOSTNAME` with the exact Devices name. This creates or reads a unique secret in `~/.config/wyrmwatch/lan-keys` (override with `HOMELAB_LAN_KEYS`). Once provisioned, that hostname requires signed reports. Back up the key directory securely. Use `--rotate` to replace a compromised key, then update the agent.
3. Transfer the result privately to that machine as the **replacement** value of `HOMELAB_AGENT_KEY`. Set `HOMELAB_SERVER_URL` to an address such as `http://192.168.0.107:8000/api/report` or `http://100.74.164.111:8000/api/report`. Linux uses `/etc/homelab-agent.env`. Windows uses the protected `agent/run-agent.cmd` launcher. Restart the agent. No separate worker or registration is needed.
4. Verify **Signed requests** under Software updates. Keep device clocks within 90 seconds of the dashboard. Allow the report and progress endpoints through the firewall. The server must see a private, loopback or trusted HTTPS connection.

Each signed request binds its endpoint, body, timestamp and random nonce with HMAC-SHA256. SQLite records accepted proofs through their expiry, including across server restarts. Replies are bound to the exact request. A job-specific credential is derived independently at both ends and never sent over HTTP. The helper also verifies the Git release signature and pinned commit before any installation. Existing shared-key agents on plain remote HTTP can continue monitoring but cannot receive update jobs.

## Service permissions

Linux installs use a transient systemd service to survive the restart. Non-root installations require a running systemd user manager and noninteractive permission to restart the relevant units. Restrict that permission to the required commands, for example `/usr/bin/systemctl restart homelab-agent.service`. On a shared host the dashboard account needs permission to restart both the dashboard and the agent. Protect service files and the checkout against untrusted writers.

The dashboard expects its own agent to share its checkout and hostname. It contacts its own HTTP listener on port 8000 by default. For an existing installation with another port, set `HOMELAB_UPDATE_PORT` on the dashboard service. The Linux server installer sets this from its port option.

Windows agents use the existing **HomeLab Dashboard Agent** scheduled task. The agent account needs access to Git, the checkout and the task. The dashboard server uses Linux systemd.

## Publishing and recovery

Publish an annotated SSH-signed release tag on an approved main commit. For example, on the publishing machine with the correct key and reviewed checkout

```sh
git -c gpg.format=ssh -c user.signingkey="$HOME/.ssh/release" tag -s v1.0.0 -m "Dashboard release 1.0.0" HEAD
git push origin refs/tags/v1.0.0
```

The helper checks the highest numeric vMAJOR.MINOR.PATCH tag, verifies its SSH signature, and requires a fast-forward. A branch push alone does not publish a release. Each installation rechecks the exact approved revision. A changed dependency list requires a manual update.

Agent jobs arrive with the next authenticated report. A random receipt authorizes progress only for that job. Installations run one at a time and a failure stops the queue. The helper checks for a fresh report from the expected revision and, where applicable, the running server commit. Failed restarts or missing health confirmation trigger an attempt to restore the prior Git commit. Back up the database before upgrading. Code rollback cannot undo database migrations or recover a machine that loses power.

History and job state live in a separate SQLite file next to the dashboard database with a `.updates` suffix. Queued jobs expire after an hour. Active jobs time out after 15 minutes without progress.
