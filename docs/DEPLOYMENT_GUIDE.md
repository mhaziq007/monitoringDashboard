# 🚀 Production Deployment & Hardening Guide

This guide covers complete deployment instructions for running the **Wyrmwatch** in production on bare-metal servers, microservers (e.g. PC Engines APU2, Intel NUC), virtual machines, or Raspberry Pis.

---

## 1. System Requirements & Architecture

- **Dashboard Server**:
  - Linux (Ubuntu 20.04+, Debian 11+, Arch Linux, Alpine) or Windows Server.
  - Python 3.9 or higher.
  - 100 MB RAM, 100 MB disk space.
- **Client Agents**:
  - Any machine running Linux, Windows 10/11, or macOS.
  - Python 3.8 or higher.
  - `psutil` dependency.

---

## 2. Server Installation (FastAPI Dashboard)

### Scripted install (recommended)
`scripts/install-server.sh` does everything in this section: it builds the
virtualenv, generates the systemd unit with the real absolute paths of your
checkout, starts the service, and prints the agent key the nodes will need.

```bash
sudo mkdir -p /opt/wyrmwatch
sudo chown -R $USER:$USER /opt/wyrmwatch
git clone https://github.com/mhaziq007/wyrmwatch.git /opt/wyrmwatch
sudo /opt/wyrmwatch/scripts/install-server.sh
```

Options: `--user <name>` to pick the service account, `--port <port>` to change
the listen port. Re-running it is safe and picks up code changes after a pull.

Clone the whole repository, not just `backend/`: `main.py` serves the UI from
`../frontend`, so the two directories must stay siblings.

The manual steps below are the same thing by hand.

### Step 1: Clone Repository & Create Virtual Environment
```bash
sudo mkdir -p /opt/wyrmwatch
sudo chown -R $USER:$USER /opt/wyrmwatch
cd /opt/wyrmwatch

git clone https://github.com/mhaziq007/wyrmwatch.git .
cd backend

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### Step 2: Configure Systemd Service
Create `/etc/systemd/system/wyrmwatch.service`:

```ini
[Unit]
Description=Wyrmwatch Dashboard
After=network.target

[Service]
Type=simple
User=www-data
Group=www-data
WorkingDirectory=/opt/wyrmwatch/backend
ExecStart=/opt/wyrmwatch/backend/.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000 --timeout-graceful-shutdown 1
Restart=always
RestartSec=5

# Security Sandbox Options
ProtectSystem=full
ProtectHome=true
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

Ensure permissions are assigned:
```bash
sudo chown -R www-data:www-data /opt/wyrmwatch
sudo systemctl daemon-reload
sudo systemctl enable --now wyrmwatch.service
```

Check service status:
```bash
sudo systemctl status wyrmwatch.service
```

---

## 3. Reverse Proxy Configuration (Nginx / Caddy)

Because the dashboard uses **Server-Sent Events (SSE)**, reverse proxies must be explicitly configured to **disable proxy buffering**. If buffering is enabled, SSE chunks will be delayed or stalled until a buffer fills.

### 3.1 Nginx Configuration
Create `/etc/nginx/sites-available/wyrmwatch`:

```nginx
server {
    listen 80;
    server_name dashboard.homelab.local;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name dashboard.homelab.local;

    ssl_certificate     /etc/ssl/certs/dashboard.crt;
    ssl_certificate_key /etc/ssl/private/dashboard.key;

    # SSL Security Parameters
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # Critical SSE Stream Buffering Directives
        proxy_http_version 1.1;
        proxy_set_header Connection '';
        proxy_buffering off;
        proxy_cache off;
        chunked_transfer_encoding off;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }
}
```

Enable the configuration and reload Nginx:
```bash
sudo ln -s /etc/nginx/sites-available/wyrmwatch /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

---

### 3.2 Caddy Configuration
Caddy handles SSE natively without buffering adjustments:

```caddyfile
dashboard.homelab.local {
    reverse_proxy 127.0.0.1:8000
}
```

---

## 4. Agent Installation Across Monitored Nodes

Install an agent on **every** machine you want on the dashboard, including the
server box itself — the server does not collect its own metrics.

### Scripted install (recommended)
```bash
git clone https://github.com/mhaziq007/wyrmwatch.git /opt/wyrmwatch-agent
sudo /opt/wyrmwatch-agent/scripts/install-agent.sh --server http://<server-ip>:8000 --key <agent-key>
```

On Windows nodes, from an elevated PowerShell prompt:
```powershell
git clone https://github.com/mhaziq007/wyrmwatch.git C:\Tools\wyrmwatch-agent
C:\Tools\wyrmwatch-agent\scripts\install-agent.ps1 -Server http://<server-ip>:8000 -Key <agent-key>
```

Both write the configuration outside `agent.py` (`/etc/wyrmwatch-agent.env` on
Linux, a generated `run-agent.cmd` on Windows), so the checkout stays clean.
Re-running either install script restarts a service that is already running,
so new settings always take effect.

### Updating a node

On Linux nodes, `sudo ./scripts/update.sh` pulls the latest code, updates the
virtualenv's packages and restarts whichever of `wyrmwatch` and
`wyrmwatch-agent` is installed there. It restarts even when there was nothing
new, and refuses to run over local changes to tracked files. `--branch <name>`
switches to a branch first. On Windows, `git pull` and re-run
`install-agent.ps1`.

A `git pull` without a restart leaves the server running older code than the
pages it serves; the dashboard detects that (`GET /api/version`) and shows a
banner with the command to run.

The manual steps below are the same thing by hand.

### Moving an install from the old names

Before the rename, the services were `homelab-dashboard` and
`homelab-agent`, the agent's settings lived in `/etc/homelab-agent.env` as
`HOMELAB_*` variables, and the Windows task was *HomeLab Dashboard Agent*.
Such an install keeps working after an update: `HOMELAB_*` variables are still
read, `update.sh`, `restore.sh` and dashboard updates restart the old service
names, and old `homelab-dashboard-*.db.gz` backups are pruned with the new
`wyrmwatch-*` ones.

To move a node to the new names, pull and re-run its install script once:

```bash
sudo ./scripts/install-server.sh   # on the server: keeps its port, proxy and user
sudo ./scripts/install-agent.sh    # on each Linux node: keeps its settings
```

Each stops and removes the old service, writes the new one, and moves the
agent's settings to `/etc/wyrmwatch-agent.env`. On Windows, re-run
`install-agent.ps1`; it replaces the old task. If a sudoers rule lets a
non-root service restart itself for dashboard updates, change
`homelab-*.service` in it to `wyrmwatch.service` / `wyrmwatch-agent.service`.
If the repository was cloned from the old URL, point it at the new one:

```bash
git remote set-url origin https://github.com/mhaziq007/wyrmwatch.git
```

### 4.1 Linux Nodes (Ubuntu / Debian / Arch)
1. Copy the `agent/` folder to `/opt/wyrmwatch-agent`:
   ```bash
   sudo mkdir -p /opt/wyrmwatch-agent
   sudo cp -r agent/* /opt/wyrmwatch-agent/
   cd /opt/wyrmwatch-agent
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. Write the config to `/etc/wyrmwatch-agent.env` (the agent reads it from the
   environment; do not edit `agent.py`):
   ```bash
   sudo tee /etc/wyrmwatch-agent.env >/dev/null <<'ENV'
   WYRMWATCH_SERVER_URL=https://dashboard.homelab.local/api/report
   WYRMWATCH_AGENT_KEY=<YOUR_SERVER_AGENT_KEY>
   WYRMWATCH_INTERVAL=5
   # yes / no / auto: VMs are left out of the power and cost totals
   WYRMWATCH_IS_VM=auto
   ENV
   sudo chmod 600 /etc/wyrmwatch-agent.env
   ```
3. Set up the systemd unit `/etc/systemd/system/wyrmwatch-agent.service`:
   ```ini
   [Unit]
   Description=Wyrmwatch Agent
   After=network.target

   [Service]
   Type=simple
   User=root
   WorkingDirectory=/opt/wyrmwatch-agent
   EnvironmentFile=/etc/wyrmwatch-agent.env
   ExecStart=/opt/wyrmwatch-agent/.venv/bin/python agent.py
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```
4. Enable and start the agent:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now wyrmwatch-agent.service
   ```

---

### 4.2 Windows Nodes (Gaming Rig / Workstation)
1. Install Python 3.10+ on Windows.
2. Clone or copy `agent/` to `C:\Tools\wyrmwatch-agent`.
3. Open PowerShell:
   ```powershell
   cd C:\Tools\wyrmwatch-agent
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```
4. Set `WYRMWATCH_SERVER_URL` and `WYRMWATCH_AGENT_KEY` in the environment the task
   runs under (the PowerShell installer generates a `run-agent.cmd` that does
   this). Do not edit `agent.py`.
5. Add to **Windows Task Scheduler**:
   - Action: `Start a Program`
   - Program/script: `C:\Tools\wyrmwatch-agent\.venv\Scripts\pythonw.exe` (executes silently without console).
   - Add arguments: `agent.py`
   - Start in: `C:\Tools\wyrmwatch-agent`
   - Trigger: `At log on` of user.

---

## 5. Security & Maintenance

### 5.1 Database Permissions & Backup
The SQLite database stores user password hashes, active sessions, and power history in `backend/history.db`.
- Restrict file permissions:
  ```bash
  chmod 600 /opt/wyrmwatch/backend/history.db
  ```
- Backup SQLite safely online using `.backup`:
  ```bash
  sqlite3 /opt/wyrmwatch/backend/history.db ".backup '/backup/history-$(date +%F).db'"
  ```
  Or let another node's agent keep nightly copies (README, *Backing up the
  dashboard*): no cron job, and a failed or missing copy alerts.

#### Restoring, and the restore drill
A backup is only as good as the last time it was restored. `scripts/restore.sh`
does both, on the dashboard server, from its checkout. Copy a backup over
first (the agent's `wyrmwatch-YYYY-MM-DD.db.gz`, or a plain `.db`):
```bash
scp nas:/var/backups/wyrmwatch/wyrmwatch-2026-12-13.db.gz /tmp/
```
**The drill** (changes nothing, needs no root; do it after setting up backups
and now and then, e.g. monthly):
```bash
./scripts/restore.sh --check /tmp/wyrmwatch-2026-12-13.db.gz
```
It unpacks the copy, runs SQLite's full integrity check, opens a scratch copy
with this checkout's code the way the server does at startup (upgrading it
to the current schema), and lists the accounts, nodes and settings it holds.
A copy that is damaged, truncated, not a database, has no accounts or cannot
be read by this version is refused. `--sha256 <hex>` also compares the file
against a checksum.

**A real restore** runs the same checks, asks before going on (`--yes` skips
the question), then:
1. stops `wyrmwatch`,
2. keeps the current database (and any journal file) as
   `backend/history.db.before-restore-<time>`,
3. moves the backup into place, owned by the service user, mode 600,
4. starts the dashboard; if it does not come back, puts the kept database
   back and starts that instead.
```bash
sudo ./scripts/restore.sh /tmp/wyrmwatch-2026-12-13.db.gz
```
Everything since the backup was made is lost: history, alerts, and accounts or
settings changed since. Browsers signed in after the backup must sign in
again. Agents keep reporting unless the agent key was rotated since; if it
was, copy the key again from **Settings → Agent key**. Delete the kept
`history.db.before-restore-*` file once you are happy.

### 5.2 Exposing the Dashboard on the Internet

The sign-in page is the only thing between the internet and your lab's
details, so before pointing a domain at it:

1. **Create the admin account first, from your LAN.** First-run registration
   is only accepted from local addresses (LAN, loopback, Tailscale), so a
   stranger cannot claim a fresh install, but only if the server sees real
   client addresses (point 4). On a VPS with no LAN, register through an SSH
   tunnel: `ssh -L 8000:127.0.0.1:8000 <server>`, then open
   `http://localhost:8000`.
2. **Serve it over HTTPS only**, through Caddy, Nginx (section 3) or a
   Cloudflare Tunnel. Never port-forward 8000 itself: that is plain HTTP, so
   your password and session would cross the internet readable.
3. **Use a long password** (the dashboard asks for 10 characters at least; a
   passphrase is better). Change it from the account button (the user icon in
   the top bar), which also signs out every other browser.
4. **Let the server see real client addresses.** Failed sign-ins are limited
   per client address (5 in 15 minutes) and per username (20 in 15 minutes).
   Behind a proxy, uvicorn only believes the proxy's `X-Forwarded-For` when the
   proxy connects from an address it trusts, `127.0.0.1` by default. If the
   proxy (or `cloudflared`) runs on another machine or in a container, every
   visitor looks like that one address and shares one limit: five wrong
   guesses by anyone locks everyone out for 15 minutes. Install with
   `--trusted-proxy`, naming the proxy's address:
   ```bash
   sudo ./scripts/install-server.sh --trusted-proxy 192.168.0.20
   ```
   Never trust `*` when the port can be reached by anything but the proxy:
   anyone could then send a made-up `X-Forwarded-For` and get a fresh limit
   with every request (the per-username limit still applies).
5. **Give scripts and agents a read-only account.** Anything that signs in
   automatically (a reporting script, an AI agent) should not hold the admin
   password: in **Account → Users**, add a user with **Read-only** access. It
   sees the dashboard but changes nothing, and is never shown a key, token,
   notification setting or the database. Have it use the LAN address, not
   the public one.
6. **Optionally keep agent traffic off the public side.** If every agent
   reports over the LAN or a VPN, have the proxy refuse `/api/report` and
   `/api/backup/` from outside, so only the browser endpoints are public.
   Check-in pings (`/ping/...`) must stay reachable for jobs that call in
   from outside.

### 5.2a CrowdSec
If CrowdSec runs on the dashboard's server (or one it can reach), the Security
page can show its bans:

1. On the CrowdSec host, make a read-only bouncer key:
   ```bash
   sudo cscli bouncers add wyrmwatch
   ```
2. Open **Settings → CrowdSec**, enter the local API URL
   and the key, **Test the connection**, tick **Read bans from CrowdSec** and
   save. On the same machine the URL is usually `http://127.0.0.1:8080`
   (`sudo cscli config show --key Config.API.Server.ListenURI` shows the port).
   When the dashboard runs elsewhere (for instance at home, behind a VPS's
   nginx), use the CrowdSec host's Tailscale or LAN address, e.g.
   `http://100.101.102.103:8080`: "connection refused" on `127.0.0.1` means
   the dashboard is not on the CrowdSec machine.
3. If `ListenURI` is `0.0.0.0:8080`, the API listens on every address,
   the public one included. Let only the VPN reach it:
   ```bash
   sudo ufw allow in on tailscale0 to any port 8080 proto tcp
   sudo ufw deny 8080/tcp
   ```
   (and close it in the cloud provider's firewall too).

The key can only read decisions. If CrowdSec stops answering for 3 minutes you
get a *CrowdSec is not answering* alert, because nothing new is blocked then.
If the LAPI is on another machine, keep it on the LAN or a VPN: the key travels
in a header, so use `https://` for anything that crosses an untrusted network.

### 5.2b IP Locations (the map)
The Security page's map, and the places shown beside addresses, need an IP
location database on the dashboard server. Lookups happen locally; no address
is sent anywhere. If CrowdSec's GeoLite2 City database is installed
(`/var/lib/crowdsec/data/GeoLite2-City.mmdb`, part of its usual Linux
collection) and readable by the dashboard's user, it is used as it is.
Otherwise download DB-IP's free database:

```bash
./scripts/update-geoip.sh
```

and refresh it monthly from cron (DB-IP publishes at the start of each month):

```bash
17 4 3 * * /path/to/wyrmwatch/scripts/update-geoip.sh --quiet
```

The city file is about 130 MB; `--country` fetches a small country-only file
instead (countries are shaded, with no city dots). Set `WYRMWATCH_GEOIP` in the
service's environment to use a database somewhere else.

### 5.2c Drive Health
Each Linux agent reads its drives' SMART counters with `smartctl`, at startup
and every 6 hours (`WYRMWATCH_SMART_HOURS` in `/etc/wyrmwatch-agent.env`).
Reading them does not touch the data on a drive, and a drive that is spun down
is left asleep. `install-agent.sh` installs `smartmontools` where it is missing
(with apt, and not on virtual machines); `--no-smart` turns drive checks off.

A node installed before this needs the package once, then a restart of the
agent, since updating only pulls code:

```bash
sudo apt install --no-install-recommends smartmontools
sudo systemctl restart wyrmwatch-agent
```

The agent must run as root to read drives. The Health page names the nodes that
could not. When a drive has a problem you know about, **Accept** it there: it
then alerts only if it gets worse. Windows agents do not check drives yet.

#### Using Scrutiny instead, or moving off it
[Scrutiny](https://github.com/AnalogJ/scrutiny) is used for as long as it is
connected. To move off it, update the agents and let both run for a while: the
Health page lists where they differ. Then choose **The agents** under
**Settings → Drive health**, accept what you already know about, and turn
Scrutiny off. If Scrutiny is one of your monitored services, remove it there
first, or stopping it raises an alert.

To connect it, under
**Settings → Scrutiny**, enter the address of Scrutiny's web page
(e.g. `http://192.168.0.105:8080`), test, and save. Scrutiny's API has no login
of its own, so keep it on the LAN or tailnet, not behind Authelia: the
dashboard would get the login page instead (the test says so).

For each drive to show under its node, start every collector with that node's
hostname as its host ID:

```bash
scrutiny-collector-metrics run --api-endpoint http://192.168.0.105:8080 --host-id "$(hostname)"
```

In Docker, set `COLLECTOR_HOST_ID=<hostname>` on the collector (or the omnibus
image). Drives without a host ID are still listed on the Health page and still
alert, just not under a node.

### 5.2c-2 Immich (the Media page)
In Immich, open **Account settings → API keys** and make a key. An admin's key
shows the whole library and the job queues; give it at least
`server.storage`, `server.statistics`, `queue.read`, `asset.read`,
`asset.view`, `asset.statistics` and `memory.read` (or all permissions).
`memory.read` is only for "On this day": Immich's memories of that key's
owner for today's date. Without it the rest works and the page says so. Then, under
**Settings → Immich**, enter the address you open Immich at (e.g.
`http://192.168.0.10:2283`), paste the key, test and save.

The address and key are kept in the dashboard's database (`history.db`), not in
any file in the repository, and the key is never sent to a browser. Point it at
Immich directly over the LAN or tailnet, not through Authelia: the dashboard
would be sent to the login page (the test says so).

**Photo frame shows to** decides who sees photos: admins only (the default),
everyone signed in, or no one. Viewers always see the library figures and the
queues. Photos are fetched through the dashboard, which serves only the ones it
picked, so the Media page cannot be used to browse the library.

### 5.2c-3 Downloads: the Arr apps and qBittorrent (the Media page)
Under **Settings → Downloads**, pick an app, **Add** it, and fill in its address
and API key:

- **Sonarr, Radarr, Lidarr, Readarr, Whisparr, Prowlarr**: the key is under
  **Settings → General → Security → API Key** in each app.
- **Bazarr**: **Settings → General → Security → API Key**.

The plug button tests a row before you save. For **qBittorrent**, enter the
Web UI address and its user name and password, or, on 5.2 and later, an API
key from **Options → Web UI** instead. Leave both blank if qBittorrent skips
the login for the dashboard's address ("Bypass authentication for clients in
whitelisted IP subnets").

**Health and queue alerts from the Arr apps** decides what an app's health
warnings and stuck queue items do: alert and notify you (the default), show on
the Alerts page only with no notification, or nothing. Each app has one health
alert however many warnings it has, and it ends once the app has had none for
half an hour, so an indexer that fails now and then does not alert every time.
A refused API key always alerts.

**Stalled downloads** decides what a download with no progress does: alert and
notify you (the default), show on the Alerts page only with no notification,
or nothing. **Stalled means no progress for** sets when (6 hours by default);
it counts downloads stuck fetching metadata too. All stalled downloads share
one alert, which ends once nothing has been stalled for half an hour. **Download names show to**
decides who sees torrent and queue item names: admins only (the default) or
everyone signed in. Viewers always see the counts, speeds and each app's health.

### 5.2c-4 Jellyfin (the Media page)
In Jellyfin, open **Dashboard → API Keys** and add a key named after the
dashboard. Under **Settings → Jellyfin**, enter the address you open Jellyfin
at (e.g. `http://192.168.0.10:8096`), paste the key, test and save. Once saved,
you can leave libraries out of Recently added (a private one, say).

**What is playing and what was added shows to** is admins only by default;
viewers then see the library counts only. Posters are fetched through the
dashboard, which serves only the items it is showing.

### 5.2c-5 Backrest (the Health page)
Under **Settings → Backrest**, enter the address you open Backrest at (e.g.
`http://192.168.0.10:9898`). If Backrest asks for a login, add a user name and
password (a Backrest user of its own for the dashboard is best). **Alert when a
scheduled plan has no good backup for** sets the age alert (36 hours by default, for a
daily backup); plans without a schedule are not checked for age. A failed
backup alerts at once.

The other way is a check-in (see the README's *Check-ins for backups and
scheduled jobs*): in the plan, add a **Command** hook on *Snapshot success*
that calls the check-in's ping URL, and one on *Snapshot error* that calls it
with `/fail`. That needs no address or login in the dashboard, but tells you
nothing beyond "on time or not" and works plan by plan.

All three keep their addresses, keys and passwords in the dashboard's
database (`history.db`), never in a file in the repository, and never send a
key or password to a browser. As with Immich, point each at the app directly
over the LAN or tailnet, not through Authelia or another login page in front of
it: the dashboard would get the login page (the test says so).

### 5.2c-6 Seerr (the Media page)
In Seerr, open **Settings → General** and copy the **API Key**. Under
**Settings → Seerr**, enter the address you open Seerr at (e.g.
`http://192.168.0.10:5055`) and the key, then **Test the connection**.
Overseerr and Jellyseerr work the same way. **An approved request counts as
stuck when it has not arrived after** sets the stuck alert (3 days by default);
**Request alerts** can be made quiet (Alerts page only) or off. Titles and who
asked are shown to admins unless you share them with everyone.

### 5.2c-7 Tdarr (the Media page)
Under **Settings → Tdarr**, enter the address of Tdarr's **server** (port
8265 by default, e.g. `http://192.168.0.10:8265`), not a node's. An API key is
needed only when Tdarr's authentication is turned on: make one in Tdarr and
enter it. The test says how many nodes are connected and how many files wait.

### 5.2c-8 OpenWrt router (the Network page)
The dashboard reads the router through ubus over HTTP, the same way LuCI does
(`rpcd` and `uhttpd-mod-ubus` come with LuCI). Give it a login of its own that
can only read; don't use root. On the router, over SSH:

1. Create the read-only access list `/usr/share/rpcd/acl.d/dashboard.json`:
   ```json
   {
     "dashboard": {
       "description": "Wyrmwatch: read-only status",
       "read": {
         "ubus": {
           "system": ["board", "info"],
           "network.interface": ["dump"],
           "network.device": ["status"]
         }
       }
     }
   }
   ```
   `network.device status` gives the traffic figures; leave it out and the rest
   still shows.
2. Add the login, with its password stored as a hash:
   ```bash
   uci add rpcd login
   ```
   ```bash
   uci set rpcd.@login[-1].username='dashboard'
   ```
   ```bash
   uci set rpcd.@login[-1].password="$(uhttpd -m 'a long random password')"
   ```
   ```bash
   uci add_list rpcd.@login[-1].read='dashboard'
   ```
   ```bash
   uci commit rpcd && /etc/init.d/rpcd restart
   ```
3. Under **Settings → Router**, enter the router's address (e.g.
   `http://192.168.1.1`), the login `dashboard` and that password. **WAN
   interface** is the interface's name under *Network → Interfaces* (`wan` on
   most routers, `wwan` for a Wi-Fi uplink); a wrong name makes the test list
   the names there are.

Use the router's `http://` address on the LAN: the dashboard checks HTTPS
certificates, and the router's own one is self-signed. The WAN down for 2
minutes alerts; a new public address and a restart are notes (**Public
address changes and restarts** makes them quiet or off). The public address is
shown to admins only.

### 5.2c-9 NetAlertX (the Network page)
The dashboard reads NetAlertX's API server, which NetAlertX 25 and later run
beside the web pages: same host, port **20212** by default (`GRAPHQL_PORT`).
In NetAlertX, open **Settings → System** and copy **API_TOKEN**. Under
**Settings → NetAlertX**, enter `http://<host>:20212` and the token. If the
test says "no /devices here", the address is the web page's port (20211) or
NetAlertX is older than 25.

The first read learns every device already there and tells you nothing; from
then on a device joining for the first time is a note. Phones and laptops make
up a MAC address for each network, so those are skipped unless you untick
**Skip devices with a made-up MAC address**. To hear when an important device
drops off (the NAS, a camera, the printer), turn on **Alert Down** for it in
NetAlertX: after 5 minutes away the dashboard alerts, and it ends once the
device has been back for 10. Device names and addresses are shown to admins
unless you share them with everyone.

### 5.2c-10 OmniRoute, Open WebUI and Ollama (the AI page)
**OmniRoute:** in OmniRoute open **Settings → Access Tokens** and make a token
with the **read** scope (it starts `oma_live_`). An inference key from API Keys
is refused: it cannot read the management API. Under **Settings → OmniRoute**
enter the address OmniRoute listens on (port **20128** by default) and the
token.

**Open WebUI:** as an admin open **Admin Panel → Settings → General** and turn
on **Enable API Keys**; then under your own **Settings → Account** make an API
key. Under **Settings → Open WebUI** enter the address you open it at and the
key. The chat on the AI page is for admins only and uses the models that
account may use. Behind nginx the chat streams; if an answer arrives all at
once, the dashboard's location needs `proxy_buffering off;` (the server also
sends `X-Accel-Buffering: no`).

**Ollama:** under **Settings → Ollama** enter its address, port **11434** by
default. It takes no key, so it must listen where the dashboard can reach it:
`OLLAMA_HOST=0.0.0.0` for a native install, or the container's published port.
Keep that port off the internet: anyone who can reach it can use it.

The GPU box needs nothing: the agent on a machine with an NVIDIA card reads
`nvidia-smi` on its own.

### 5.2c-11 Speedtest Tracker, Navidrome and Explo
**Speedtest Tracker** (Network page): in Speedtest Tracker, open **API Tokens**
and make a token with **results:read**; under **Settings → Speedtest Tracker**
enter its address and the token. The tests run on Speedtest Tracker's own
schedule. If its clock is set (`APP_TIMEZONE` or `TZ`), the times still come
out right: the dashboard uses the UTC time in each result.

**Navidrome** (Music page): make a Navidrome user for the dashboard, or an
API key in your profile, and enter it with Navidrome's address. An admin
user sees what everyone is playing; a normal one only their own.

**Explo** (Music page): enter the address of Explo's web UI, and its login if
it has one. The dashboard never reads Explo's settings page, which holds
Explo's own keys.

### 5.2c-12 Authelia's sign-ins (the Security page)
Turn on Authelia's metrics, on its Tailscale address so they never reach the
internet (they have no login), in Authelia's `configuration.yml`:
```yaml
telemetry:
  metrics:
    enabled: true
    address: 'tcp://100.64.0.1:9959'   # phoenix's Tailscale address
```
Restart Authelia, then under **Settings → Authelia** enter
`http://100.64.0.1:9959`. The metrics are counts only: no user names or
addresses.

### 5.2c-13 The status page for family and friends
Under **Settings → Status page**, tick the services to show, turn it on and
copy the link. Behind Authelia, let the page through without signing in,
above the rule for the rest of the domain:
```yaml
- domain: dash.example.com
  resources:
    - '^/status\.html$'
    - '^/css/(tokens|base|status)\.css$'
    - '^/js/(status-page|theme-boot)\.js$'
    - '^/favicon\.svg$'
    - '^/api/public/status$'
  policy: bypass
```
Without the secret link the page shows nothing; **Make a new link** ends the
old one.

These keep their addresses, keys and passwords in the dashboard's
database like the others, and are never sent to a browser.

### 5.2d Heartbeat (who watches the dashboard)
The dashboard cannot tell you it is down, so let an outside service do it.
On [healthchecks.io](https://healthchecks.io) (the free plan is enough), add a
check with a **period of 1 minute** and a **grace time of 5 minutes**, and give
it an email or phone integration that does not go through this dashboard. Under
**Settings → Heartbeat**, paste the
check's ping URL, send a test ping, tick **Send the heartbeat** and save.

The ping only goes out after a full round of alert checks, so the check also
alerts when the dashboard is up but its alerting has stopped. It is separate
from any check you already run from another machine (for example a cron job on
the NAS pinging every 5 minutes): that one watches the NAS, this one the
dashboard. The server needs to reach `hc-ping.com` (or your service) over
HTTPS; nothing but the GET is sent.

### 5.2e On Your Phone (Home Screen)
Below 560 px wide the pages switch to a phone layout: the four sections move
to a tab bar along the bottom and the top-bar buttons grow to finger size.
The dashboard can also be added to the home screen, where it opens full screen
with its own icon:

- **iPhone (Safari):** Share → **Add to Home Screen**.
- **Android (Chrome):** menu → **Add to Home screen** (or **Install app**).

It must be opened over HTTPS for Android to offer *Install*. Sign in once in
the installed app: on iPhone it keeps its own storage, apart from Safari's.
Nothing is cached for offline use, so it always shows live data and needs the
server to be reachable, as the browser does.

Behind Authelia the manifest is fetched with Authelia's cookie, as the pages
are. If the install option is missing or the icon comes out blank, let these
files through without signing in (they hold nothing private), in Authelia's
`access_control`:
```yaml
- domain: dash.example.com
  resources:
    - '^/manifest\.webmanifest$'
    - '^/(icon-.*|apple-touch-icon|favicon.*)\.(png|svg)$'
  policy: bypass
```
List it above the rule that covers the rest of the domain.

### 5.3 Firewall Rules (`ufw`)
Only port 80/443 should be exposed externally. Port 8000 remains bound to `127.0.0.1`:
```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow ssh
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
```
