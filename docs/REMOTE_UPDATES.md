# Dashboard and agent releases

The **Settings → Software updates** page controls opt-in workers. Existing OS and Docker checks remain separate. A worker polls the dashboard every ten seconds. It needs outbound access to the dashboard and the checkout's Git origin. The browser can request a check or approve a particular release. It cannot supply commands, repositories, paths or service names.

## Before enabling updates

1. Merge the updater into the main branch you deploy. Bootstrap the dashboard and each participating checkout once using your normal manual installation process. Back up the database and reconcile any tracked changes on the host first. Keep the previous manual update method available.
2. Use a clean checkout on local `main` with the intended `origin`, Git with SSH signing support, OpenSSH with `ssh-keygen -Y`, and Python 3.10 or later. Run Git as the checkout owner. Private repositories need noninteractive read access. Protect the checkout and service definitions against writes by other accounts.
3. Select a trusted release publisher. Place their **public** SSH signing key in a protected allowed-signers file outside each checkout. Verify the key with the publisher independently. An example line is `publisher namespaces="git" ssh-ed25519 AAAA...`. Use a dedicated release key. Keep the private key off the managed machines.
4. From the trusted publishing machine, review the intended main commit and create a signed annotated tag. Choose an unused version. For example, with the signing key configured locally, run

```sh
git -c gpg.format=ssh -c user.signingkey="$HOME/.ssh/release" tag -s v1.0.0 -m "Dashboard release 1.0.0" HEAD
git push origin refs/tags/v1.0.0
```

The worker takes the highest numeric `vMAJOR.MINOR.PATCH` tag from origin, verifies its name and SSH signature and requires a fast-forward from HEAD. An invalid highest tag blocks installation. A branch push alone does not publish a release. Only publish tags on approved main commits with compatible dependencies and reversible database changes.

## Register each checkout

Sign in as an administrator over HTTPS or loopback. Choose **Register a worker**. Use the agent's exact hostname from Devices. Use **Both** for a machine like apu where the server and agent share one checkout. One worker manages both services together. Windows supports the agent role only.

Copy the one-time token into a protected JSON file outside the repository. Each worker has its own token. Keep this separate from the metrics agent key. Example server configuration for `/etc/wyrmwatch/worker.json`

```json
{
  "url": "http://127.0.0.1:8000",
  "name": "apu",
  "role": "both",
  "token": "replace-with-one-time-token",
  "signers": "/etc/wyrmwatch/allowed_signers"
}
```

For remote agents, use `"role": "agent"` and a trusted HTTPS dashboard URL without `/api/report`. Plain HTTP works only on 127.0.0.1 or ::1. Allow the worker to POST to `/api/updater/poll`. A report-only network policy that only allows `/api/report` prevents updates. Leave such nodes unmanaged until a permitted management route exists. The worker refuses redirects.

Run `python scripts/update_worker.py PATH_TO_JSON` as the checkout owner to confirm the worker comes online. Stop the foreground copy before enabling the background service.

### Linux with systemd

Make the JSON readable only by the worker account and protect the signer file against modification by the worker. The worker uses noninteractive sudo for exact service restart commands. With visudo grant only the installed services for that machine to the checkout owner. For example, on a combined host replace USERNAME in

```text
USERNAME ALL=(root) NOPASSWD: /usr/bin/systemctl restart homelab-dashboard.service, /usr/bin/systemctl restart homelab-agent.service
```

Copy `scripts/homelab-updater.service` to `/etc/systemd/system/` and edit the installed copy. Set User to the checkout owner, confirm the Python and repository paths, then enable it.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now homelab-updater.service
journalctl -u homelab-updater.service -n 30
```

### Windows with Task Scheduler

Use the existing **HomeLab Dashboard Agent** scheduled task installed by `scripts/install-agent.ps1`. Store the JSON and allowed signers under a protected directory such as `C:/ProgramData/Wyrmwatch/`. Use forward slashes in JSON. Restrict the token to the worker identity and administrators. Ensure the same identity can run Git, read origin, and end and start the existing agent task.

Create a separate **Wyrmwatch Updater** task at startup under the checkout owner. Select a machine-wide Python executable, set the arguments to `"C:/path/to/monitoringDashboard/scripts/update_worker.py" "C:/ProgramData/Wyrmwatch/worker.json"`, and set the working directory to the checkout. Allow running without an interactive login, disable the execution time limit and prevent parallel instances. Start the task. Leave the metrics task unchanged.

## Operate and recover

- **Check all** checks connected workers. Review the tag and commit. Use **Update** on one test node first. An installation requires a check within the last hour and rechecks the signature and commit before changing files.
- **Update selected** and **Update all agents** cover eligible agent-only machines. The dashboard and combined host have their own confirmation. Installations run one at a time. A failed installation cancels queued installs. Offline workers cannot receive new jobs. Queued jobs expire after an hour and active jobs after 15 minutes without progress.
- The dashboard can briefly disconnect during restart. The worker looks for the running server commit and a fresh agent report as applicable. Failed restarts or missing health confirmation trigger an attempt to restore the previous Git commit and restart again. This restores tracked code only. It cannot undo database migrations, recover a powered-off machine or guarantee recovery after the worker itself crashes. Inspect the host if recovery is unconfirmed. Do not issue another update until health is confirmed.
- Updates that change the relevant Python requirements need a manual update. Restart the independent worker manually after changes to its own code. Keep one instance per checkout.
- Registration hashes and job history live next to the configured history database in a separate `.updates` SQLite file. The page shows active jobs and the latest 40 entries. Revoking a worker invalidates its token. Register again to rotate it. Stop its local service to disable polling.

