# Updating from the dashboard

Open **Settings → Software updates** as an administrator. Devices come from the existing reports. Choose **Check all**, review the proposed versions, then try one agent before using **Update selected** or **Update all agents**. The dashboard has its own confirmation because its restart briefly disconnects the browser.

## One-time upgrade

1. Use your normal manual update procedure once for the server and each older agent. Restart the services. The software updates page marks older agents with **Upgrade agent once**.
2. Use your existing agent key and a trusted HTTPS report URL for remote machines. Loopback HTTP is supported on the dashboard host. The network must permit reports and the short-lived job callback at `POST /api/updater/progress`. A network limited to `/api/report` alone cannot complete updates.
3. Provide the trusted publisher's **public** SSH allowed-signers file during that upgrade. The helper checks `HOMELAB_UPDATE_SIGNERS`, then the service account's `~/.config/wyrmwatch/allowed_signers`, then `/etc/wyrmwatch/allowed_signers` on Linux or `%ProgramData%/Wyrmwatch/allowed_signers` on Windows. A line looks like `publisher namespaces="git" ssh-ed25519 AAAA...`. Verify the key independently and keep the private key off the machines.
4. Ensure the checkout is clean on `main`, with the intended Git origin and noninteractive read access. Use Git with SSH tag verification support and Python 3.10+. The service needs permission to update its checkout and restart its own services.

No worker registration, persistent update service or additional long-lived token is required. If you used the previous pilot, stop and disable its standalone updater service or task when transitioning. Keep the monitoring agent and dashboard running.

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
