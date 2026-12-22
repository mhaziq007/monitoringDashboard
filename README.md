# 🐉 Wyrmwatch

Keeps watch over a homelab fleet: telemetry, services, alerts and security in one place.

A lightweight, real-time homelab monitoring suite designed specifically for resource-constrained microservers, low-power appliances (such as PC Engines APU2, Intel NUCs, Raspberry Pis), NAS systems, and workstations.

It combines an outbound **push-based telemetry model** with real-time **Server-Sent Events (SSE)**, eliminating complex network scraping and firewall configuration while delivering sub-second updates to a zero-build vanilla web UI.

---

## 📚 Documentation Index

For exhaustive technical guides, please refer to the dedicated documentation suite:

| Document | Description |
| :--- | :--- |
| **[Architecture & Design](docs/ARCHITECTURE.md)** | Telemetry data flow, SQLite persistence, downsampling strategy, and background worker concurrency. |
| **[API Reference](docs/API_REFERENCE.md)** | Full specification of all REST endpoints, authentication headers, JSON payloads, and SSE stream protocols. |
| **[Agent Guide & Telemetry](docs/AGENT_GUIDE.md)** | Multi-platform metric collection, Intel/AMD RAPL, WMI, NVIDIA GPU queries, update detection, and TDP estimation models. |
| **[Services Monitoring](docs/SERVICES_MONITORING.md)** | Probing self-hosted web applications, `services.json` schema, categories, and backend network isolation. |
| **[Frontend System & UI](docs/FRONTEND_SYSTEM.md)** | Design tokens, HTML5 Canvas charts & sparklines, Web Audio API sci-fi alarm chime, and hysteresis alerting. |
| **[Production Deployment](docs/DEPLOYMENT_GUIDE.md)** | Production setup on Linux/Windows, systemd services, Nginx reverse proxy with SSE buffering, and security hardening. |
| **[Troubleshooting & Diagnostics](docs/TROUBLESHOOTING.md)** | Step-by-step diagnostic guide for connection issues, authentication resets, sensor permissions, and audio policies. |

---

## ✨ Key Features

- **🌐 Push-Based Telemetry**: Client nodes push telemetry outbound every 5 seconds. Seamlessly operates through NATs, firewalls, and VPN tunnels without requiring open inbound ports on monitored hosts.
- **⚡ Real-Time SSE Streaming**: Live updates stream directly into your browser over an efficient persistent HTTP Server-Sent Events connection.
- **Automatic navigation** — Media, Music, AI, Health and Network appear when they have configured integrations or relevant agent reports. Disabled panels skip their requests and polling. A configured service stays visible during an outage. Security includes your signed-in sessions. Admins can connect integrations in Settings. Navigation refreshes after saving settings, when returning to a tab and once a minute while visible.
- **🎨 Zero-Build Modern UI**: Built with vanilla ES6 JavaScript modules, HTML5 Canvas, and a token-driven CSS architecture. Zero `npm build`, Webpack, or framework bloat required.
- **🔒 Multi-Layer Security**:
  - Administrative access secured with **PBKDF2-HMAC-SHA256** password hashing and 14-day bearer session tokens.
  - First-run setup overlay creates the first admin account (from the local network only) and locks registration; admins add more accounts under **Account → Users**, including **read-only** ones for scripts and agents.
  - Sign-ins, and every re-check of the password, are rate limited; the database download asks for the password.
  - A **Security** page listing every signed-in browser and script (address, device, last active) with one-click sign-out, and an audit log of sign-ins, failed attempts, lockouts and changes to accounts and keys (90 days), plus a notification on a sign-in from a new public address or a lockout.
  - A **CrowdSec** panel on the Security page: active bans, new bans per hour, top scenarios, banned addresses that also tried to sign in here, and alerts when CrowdSec stops answering or bans surge. Read-only, with a bouncer key.
  - A **world map** of where bans, failed sign-ins and sign-ins come from, with places beside every address. Located with a database on the server (DB-IP or CrowdSec's GeoLite2): no address is sent anywhere.
  - A strict Content-Security-Policy: scripts only from the dashboard's own files.
  - Ingestion secured via a unique, cryptographically generated `X-Agent-Key` header.
- **📊 30-Day SQLite History & Downsampling**: Lab-wide power consumption is logged every minute with automatic 30-day retention pruning. Features fast mathematical integer-bucketing downsampling (`6H`, `24H`, `7D`, `30D`).
- **🖥️ Deep Hardware Instrumentation**:
  - **CPU & RAM**: Marketing model retrieval, core count breakdown, and live utilization bars with real-time Canvas sparklines.
  - **Power Draw (Watts)**: Real-time CPU and GPU wattage tracking (via Linux RAPL / hwmon, Windows Performance Counters, or TDP load interpolation) with the monthly running cost: the headline is the last 24 hours' average, with what the lab draws right now beside it.
  - **Storage & I/O**: Multi-disk partition scanning with individual utilization meters and live read/write throughput speeds ($\text{MB/s}$).
  - **Watched hardware**: each machine's memory, CPU threads, GPU and mounts are learned from its reports, with an alert when one goes missing (a dead memory stick, a disk that did not mount, a GPU gone after a driver update). Also an alert when a machine's clock drifts, and a note when one restarts.
  - **Restart needed**: a machine waiting for a restart to finish an update (a new kernel, libc) shows it on its card, with the packages, and in the weekly report.
  - **Containers**: each one's CPU and memory in the node's details, sortable, with an alert when one nears its memory limit and a note when one is killed for running out of memory; Docker's disk use (images, volumes, build cache) and what could be freed; and a **Logs** link to [Dozzle](https://dozzle.dev) for each.
  - **Tailscale map** (Network page): the tailnet drawn from the dashboard's own machine, whose agent pings every other machine every 5 minutes: each line says direct on the LAN, direct over the internet, relayed (and where), or not answering, with the round trip. Alerts 14 days before a key expires (and when it has), when a node is logged out, and when a machine that was reached directly goes through a relay.
  - **Failed systemd services**: each Linux agent reports units in the failed state; one failed for a minute alerts ("griffin: restic-backup.service failed") and shows in the node's details, where a unit that is expected to fail can be ignored.
  - **Check for updates now**: one button on the Devices page asks every machine to check its OS packages and container images at once, and shows when each has answered.
  - **Disk-full forecast**: each disk is sampled hourly; from a week's trend it says "full in about 16 days (+3 GB/day)", and alerts a week ahead.
  - **Drive health**: each Linux agent reads its drives' SMART counters every 6 hours, without waking a sleeping one. Verdicts show under the node and on the Health page, with an alert when a drive fails or shows wear or errors. **Accept** a known problem to hear only if it gets worse. [Scrutiny](https://github.com/AnalogJ/scrutiny) can supply the verdicts instead.
  - **Immich** (Media page): a frame of random photos from your timeline, a new one every 30 seconds with where and when it was taken, in three sizes (S, M, L), beside the library's size, its storage and what its job queues are working on, and **On this day**: Immich's own memories for today's date, a row of photos per year, any of which can be shown in the frame. Connect it under Settings with an API key; the address and key stay in the dashboard's database, never in a file. Alerts when Immich refuses the key, or a queue has jobs waiting and none running for half an hour.
  - **Downloads** (Media page): each Arr app's health checks and the queue items that need attention (Sonarr, Radarr, Lidarr, Readarr, Whisparr, Prowlarr, Bazarr), and qBittorrent's speeds, connection and downloads. Alerts on a health warning that lasts, an import stuck for an hour, a download stalled for hours (6 by default), or qBittorrent losing its connection.
  - **Jellyfin** (Media page, in its own box after Immich): who is playing what, whether it plays directly or transcodes (with or without hardware, and why), and what was added recently.
  - **Backups from [Backrest](https://github.com/garethgeorge/backrest)** (Health page): each plan's last backup, last good one, next run and the last 30 days, alerting on a failed backup or a plan with no good backup for 36 hours.
  - **Requests from Seerr** (Media page): requests waiting for approval, approved ones that have not arrived after a few days (3 by default), and failed ones, each one alert that can be quiet or off.
  - **Transcodes from Tdarr** (Media page): the transcode and health-check queues, the workers running, files that failed and the space saved. Alerts when files wait half an hour with no worker running (a paused node does not count); a note when more files fail.
  - **The router** (Network page, OpenWrt): whether the internet connection is up, the public address, traffic, load, memory and uptime, through a read-only login. Alerts when the WAN is down for 2 minutes; notes when the public address changes or the router restarts.
  - **Devices on the network from [NetAlertX](https://github.com/jokob-sk/NetAlertX)** (Network page): every device, online ones first, which joined this week and which are down. A device joining for the first time is a note; a device set to "Alert Down" in NetAlertX alerts after 5 minutes away. Names and addresses are shown to admins unless Settings shares them.
  - **Network & Bandwidth**: Live download/upload transfer rates.
  - **Network checks** (Health page):
    - **DNS health**: every 5 minutes each DNS server is asked for a name and its answer compared with the address you expect, alerting after two bad checks. For AdGuard Home it also shows queries, % blocked, top clients and blocked domains, and alerts when protection stays off.
    - **Certificate expiry**: every https:// service URL plus extra hosts, every 6 hours. Hosts sharing a certificate are grouped; alerts 14 days ahead (configurable), critical in the last 3, and at once for an expired or wrong-name certificate. Self-signed ones are listed, never alerted.
    - **VPN leak check**: agents compare the public address seen inside each gluetun container (or those named in `WYRMWATCH_VPN_CONTAINERS`) with the machine's own every 5 minutes and list the containers it carries. A match is a leak and alerts at once; no tunnel alerts after 10 minutes.
  - **NVIDIA GPU Monitoring**: Auto-detects NVIDIA cards with utilization, VRAM usage, temperature and wattage, and (from `nvidia-smi`) power against its limit, fan, clocks, the video encoder and decoder, the power state, driver and CUDA versions, whether it is slowing itself down and why, and each process on it with the container it runs in. Its load, VRAM and temperature are kept in the node's history, charted beside CPU, memory and network. A GPU slowing down from heat or a hardware brake for 10 minutes alerts; hitting its power limit under load does not.
  - **AI page**:
    - **[OmniRoute](https://github.com/diegosouzapw/OmniRoute)**: the providers your AI gateway routes to, drawn round it and coloured active, recent, failing or idle, and its latest requests (model, tokens in / cached / out, cache hit, tokens per second); tokens per day for two weeks, split by model, with the cost; and each provider's quotas, with how much is left and when it resets (a quota nearly used is an alert, on the Alerts page only unless Settings says otherwise). Read with a read-only access token every 30 seconds. A provider failing for 15 minutes alerts. Requests are shown to admins unless Settings shares them.
    - **Chat through [Open WebUI](https://github.com/open-webui/open-webui)** (admins only): pick any model Open WebUI offers from a searchable list and talk to it, the answer streaming in, with code blocks you can copy. Nothing is saved, in the dashboard or in Open WebUI; a chat lasts as long as the tab.
    - **[Ollama](https://ollama.com)**: the models loaded now, how much of each is in the GPU's memory (and whether some spilled to the CPU), and when each unloads, beside each machine's GPU.
  - **Music page**:
    - **[Navidrome](https://www.navidrome.org)**: what is playing and on which player, the library's size and its scans, and the albums added, played lately and played most, with their covers. A failed scan alerts. What people play is shown to admins unless Settings shares it.
    - **[Explo](https://github.com/LumePart/Explo)**: the discovery playlists it builds from ListenBrainz (Weekly Exploration, Daily Jams…) and those it imported, track by track, with which ones made it into the library.
  - **Internet speed from [Speedtest Tracker](https://github.com/alexjustesen/speedtest-tracker)** (Network page): the latest test, the month's usual, and every test of the last 30 days charted, failed ones marked. A failed test, or one well under the usual, alerts.
  - **Sign-ins at [Authelia](https://www.authelia.com)** (Security page): successes, failures and bans per hour, day or 6 hours, and second factors and passkeys, from Authelia's metrics (counts only, no names or addresses). A burst of failed sign-ins alerts.
  - **A status page for family and friends**: a secret link, no sign-in, showing only the services you pick, up or down, and how each did this week. A new link ends the old one.
  - **VPN & Docker**: Live state detection for Tailscale, OpenVPN, and running Docker containers.
- **⏰ Acknowledge and remind**: acknowledge an open alert on the Alerts page; a critical one nobody has acknowledged is sent again after an hour, then 2 h, 4 h… so one you slept through is not lost.
- **📅 Weekly report**: every Sunday evening (configurable), one message with each machine's downtime and restarts, services that missed checks, the week's alerts, disks filling up, power used and its cost, and the updates and restarts waiting.
- **💓 Heartbeat**: the dashboard pings a healthchecks.io (or similar) URL every minute after its alert checks run, so you hear from outside your network if the dashboard itself, or its alerting, stops.
- **🔄 Asynchronous OS Update Detection**: Runs in a non-blocking background thread once every 4 hours to check for pending packages on Linux (Ubuntu/Debian) and Windows without stalling telemetry.
- **🔔 Alarm Chimes & Hysteresis**:
  - Synthesizes sci-fi alarm tones using the browser's native **Web Audio API** (zero external audio assets).
  - Dual-threshold **hysteresis** (e.g. triggers at 85%, clears at 75%) to eliminate notification flapping.
- **📌 Customization & Device Pinning**: Pin your most critical servers to the top of the grid with zero-overhead `localStorage` persistence.

---

## 📐 System Architecture

```mermaid
sequenceDiagram
    participant Agent as Target Machine (agent.py)
    participant Backend as Dashboard Server (FastAPI)
    participant Browser as Web Browser Dashboard

    Browser->>Backend: Connect to SSE (GET /api/stream?ticket=...)
    Backend-->>Browser: Stream initial state (init, services_init)

    loop Every 5 seconds
        Agent->>Agent: Query CPU, RAM, Disks, GPU, Speeds, Power
        Agent->>Backend: Push telemetry (POST /api/report) [Header: X-Agent-Key]
        Backend->>Backend: Update in-memory state & enrich latency
        Backend-->>Browser: Stream live update (metrics)
        Browser->>Browser: Update DOM / Canvas sparklines / Alert checks
    end

    loop Every 30 seconds
        Backend->>Backend: Probe self-hosted HTTP services
        Backend-->>Browser: Stream updated reachability (services)
    end
```

---

## 📂 Project Structure

```text
├── agent/
│   ├── agent.py                  # Portable metric collection script
│   ├── wyrmwatch-agent.service     # Systemd service unit template for Linux
│   └── requirements.txt          # Agent dependencies (psutil)
├── backend/
│   ├── main.py                   # FastAPI app, shared state, background workers & static file server
│   ├── api_*.py                  # The HTTP endpoints by area: accounts, ai, alerts, checks, backups, downloads, integrations, media, more, nodes
│   ├── immich.py                 # Reads Immich: library, storage, queues, the photo frame's picks
│   ├── apiclient.py              # Shared HTTP calls to the apps the dashboard reads (no redirects, no proxy)
│   ├── downloads.py              # Reads the Arr apps and qBittorrent: health, queues, stalled downloads
│   ├── jellyfin.py               # Reads Jellyfin: now playing, transcodes, recently added
│   ├── backrest.py               # Reads Backrest: each plan's backups
│   ├── seerr.py                  # Reads Seerr: requests waiting, not arrived, failed
│   ├── tdarr.py                  # Reads Tdarr: queues, workers, failed files
│   ├── router.py                 # Reads an OpenWrt router over ubus: WAN, address, load, memory
│   ├── netalertx.py              # Reads NetAlertX: the devices on the network
│   ├── omniroute.py              # Reads OmniRoute: each provider's state, the latest requests
│   ├── openwebui.py              # Reads Open WebUI's models; streams the AI page's chat
│   ├── ollama.py                 # Reads Ollama: the models loaded and how much is on the GPU
│   ├── speedtest.py              # Reads Speedtest Tracker: the internet's speed, 30 days of tests
│   ├── navidrome.py              # Reads Navidrome (Subsonic API): playing, library, albums
│   ├── explo.py                  # Reads Explo: its discovery playlists and what reached the library
│   ├── authelia.py               # Reads Authelia's metrics: sign-ins per minute, kept 30 days
│   ├── statuspage.py             # The public status page: the services picked, behind a secret link
│   ├── report_shape.py           # Checks each agent report's fields on arrival
│   ├── history.db                # SQLite database (auto-created on startup)
│   ├── services.json             # Monitored self-hosted web applications
│   ├── wyrmwatch.service # Systemd service unit template for central server
│   └── requirements.txt          # Server dependencies (fastapi, uvicorn)
├── frontend/
│   ├── index.html                # Devices and hardware monitoring view
│   ├── services.html             # Self-hosted services health view
│   ├── alerts.html               # Open alerts and their history
│   ├── health.html               # Drive health, backups, DNS, certificates, VPN
│   ├── network.html              # Tailscale map, the router, the devices on the network
│   ├── ai.html                   # OmniRoute's providers and requests, the chat, the GPU and Ollama
│   ├── music.html                # Navidrome and Explo
│   ├── status.html               # The public status page (no sign-in; css/status.css)
│   ├── media.html                # Immich, Jellyfin, the Arr apps and qBittorrent
│   ├── security.html             # Sessions, sign-ins, CrowdSec bans, audit log
│   ├── settings.html             # Notifications, check-ins, integrations, keys, backup (admins)
│   ├── manifest.webmanifest      # Add to home screen on a phone (icons: icon-*.png)
│   ├── css/
│   │   ├── tokens.css            # Central design tokens: colours, typography, motion
│   │   ├── base.css              # Reset, typography, utilities
│   │   ├── layout.css            # Page layout, topbar, fleet summary, grids
│   │   └── components.css        # Cards, meters, drawer, toasts, auth modal
│   └── js/
│       ├── config.js             # Thresholds, electricity tariff, timeouts
│       ├── format.js             # Value formatting, XSS escaping, tone helpers
│       ├── api.js                # Token management & authenticated fetch
│       ├── auth.js               # Registration & sign-in overlay controller
│       ├── shell.js              # Shared topbar header & link status indicator
│       ├── stream.js             # Resilient SSE client with exponential backoff
│       ├── charts.js             # Canvas sparklines & interactive power trend chart
│       ├── toast.js              # Toast notifications & Web Audio alarm synthesizer
│       ├── devices.js            # Devices page controller & alert hysteresis
│       ├── services-page.js      # Services page controller & latency calculator
│       ├── alerts-page.js        # Alerts page: active and history lists
│       ├── health-page.js        # Health page: drives, backups, DNS, certificates, VPN
│       ├── network-page.js       # Network page: the tailnet map, the router, NetAlertX
│       ├── ai-page.js            # AI page: OmniRoute's provider map and requests, the GPU, Ollama
│       ├── chat.js               # AI page: the chat through Open WebUI (admins only, kept in the tab)
│       ├── gpu.js                # A GPU's details, for the node drawer and the AI page
│       ├── music-page.js         # Music page: Navidrome and Explo
│       ├── speed-panel.js        # Network page: internet speed from Speedtest Tracker
│       ├── authelia-panel.js     # Security page: sign-ins at Authelia
│       ├── status-page.js        # The public status page
│       ├── statuspage-settings.js # Settings → Status page: the services, the link
│       ├── tailnet-graph.js      # The tailnet map: the hub in the middle, a line to each machine
│       ├── media-page.js         # Media page: the photo frame, Immich's library and queues, and the panels below
│       ├── immich-settings.js    # Settings → Immich: address, API key, who sees the photos
│       ├── jellyfin-panel.js     # Media page: what is playing and recently added
│       ├── downloads-panel.js    # Media page: qBittorrent and the Arr apps
│       ├── backrest-panel.js     # Health page: Backrest's plans
│       ├── network-panel.js      # Network page: the router and NetAlertX's devices
│       ├── library-panel.js      # Media page: Seerr's requests and Tdarr's transcodes
│       ├── blob-images.js        # Images fetched with the sign-in token and shown as blob: URLs
│       ├── settings-form.js      # Shared helpers for the Settings forms
│       ├── jellyfin-settings.js  # Settings → Jellyfin
│       ├── downloads-settings.js # Settings → Downloads: the Arr apps and qBittorrent
│       ├── backrest-settings.js  # Settings → Backrest
│       ├── integration-settings.js # Settings → Seerr, Tdarr, NetAlertX, Router, OmniRoute, Open WebUI, Ollama, Speedtest Tracker, Navidrome, Explo, Authelia
│       └── settings-page.js      # Settings page: starts each section's form
├── docs/
│   ├── ARCHITECTURE.md           # Deep architectural specification
│   ├── API_REFERENCE.md          # REST API & SSE protocol specification
│   ├── AGENT_GUIDE.md            # Hardware sensors & agent deployment guide
│   ├── SERVICES_MONITORING.md    # Services probing subsystem documentation
│   ├── FRONTEND_SYSTEM.md        # Design system & frontend mechanics
│   ├── DEPLOYMENT_GUIDE.md       # Production deployment, Nginx & systemd guide
│   └── TROUBLESHOOTING.md        # Comprehensive diagnostic resolutions
└── README.md                     # Project overview and index
```

---

## 🚀 Quick Start

### 1. Start the Central Dashboard Server

On your central Linux or Windows server:

```bash
# 1. Navigate to backend directory
cd backend

# 2. Create and activate a Python virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Start the server
uvicorn main:app --host 0.0.0.0 --port 8000
```

Open your browser at `http://<SERVER-IP>:8000`. On the first load, create your administrator account. Once logged in, open **Settings → Agent key** and click **Copy the agent key**.

---

### 2. Deploy Client Agents

On each server, NAS, or workstation you want to monitor:

```bash
# 1. Navigate to agent directory
cd agent

# 2. Create virtual environment & install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Edit `agent.py` to set your dashboard server IP and master Agent Key:
```python
SERVER_URL = "http://<SERVER-IP>:8000/api/report"
AGENT_KEY = "<YOUR_COPIED_AGENT_KEY>"
```

Run the agent:
```bash
python agent.py
```
Within 5 seconds, the node will appear dynamically on your dashboard grid.

### 3. Updating

After changes are merged, run this on each node (the dashboard server and every agent):
```bash
sudo ./scripts/update.sh
```
It pulls, updates Python packages, and restarts whichever of `wyrmwatch` and `wyrmwatch-agent` runs there, even when there was nothing new to pull, so a service never keeps running old code after an earlier `git pull`. `--branch <name>` tries a branch before it is merged. If the server is running older code than its checkout, the dashboard shows a banner saying so.

---

## 🔔 Alerts & Notifications

The dashboard server checks every node and service itself, so alerts fire with no browser open, and sends them to your phone through [ntfy](https://ntfy.sh), Telegram, or both. Set them up on the **Alerts** page; each channel has its own **Send a test** button.

- **ntfy**: tick *Send alerts to ntfy*, enter your topic URL (e.g. `http://192.168.0.105:7070/homelab`) and, if the topic needs one, an access token. Subscribe to the same topic in the ntfy app.
- **Telegram**: message [@BotFather](https://t.me/BotFather), send `/newbot` and copy the token it gives you. Paste it into *Bot token*, send your new bot any message, then click **Find my chat** and pick your chat. Tick *Send alerts to Telegram* and save. Resolutions and the daily summary arrive silently; new alerts notify.

| Alert | Fires when | Resolves when |
|---|---|---|
| Node offline | No report for 3 minutes | The node reports again |
| High CPU | Above 85% for 5 minutes | Below 75% |
| High RAM | Above 90% for 5 minutes (ZFS cache counts as free) | Below 80% |
| CPU / GPU temperature | Above 80°C for 5 minutes | Below 72°C |
| Disk | Over its threshold (90% unless set per disk) | 5 points below it, or its alert is switched off |
| Container | A container that was running stops, keeps restarting or fails its health check, for 2 minutes | It stays up (and healthy) for a minute, or is removed |
| Service down | Two failed probes in a row (about a minute) | It answers again |
| Updates (daily) | Pending OS packages or container images, once a day at the chosen hour | — |
| Check-in | A backup or scheduled job is late to report in, or reports a failure | Its next successful check-in |

Every alert and its resolution goes to each channel switched on, and into the history on the Alerts page. If one channel fails, the others still deliver, and **Settings → Notifications** shows which one failed and why. Channels, the daily summary, reminders and the weekly report are set up there. The settings, including the tokens, are stored on the dashboard server; tokens are never sent back to a browser.

### Check-ins for backups and scheduled jobs

A job that silently stops running (a backup to `haziq-backupoci`, say) never shows up as down anywhere. Under **Settings → Check-ins**, add one with how often the job runs and how late it may be; it gets its own ping URL. Have the job call that URL when it finishes, and the same URL with `/fail` on the end when it fails:
```bash
backup.sh && curl -fsS -m 10 --retry 3 http://192.168.0.107:8000/ping/<token> \
          || curl -fsS -m 10 --data-raw "$(tail -5 backup.log)" http://192.168.0.107:8000/ping/<token>/fail
```
If no ping arrives in time you get "<name> is late"; a `/fail` ping alerts at once, with whatever the job sent in the request body (the end of its log, above). The next successful ping resolves it. The URL's token is its only key, so treat it like a password.

### Backing up the dashboard

Everything the dashboard knows (history, settings, notification tokens, logins) is one SQLite file, `backend/history.db`. Another node's agent can keep nightly copies of it, so losing the dashboard's disk loses nothing. On the node that keeps them (e.g. `haziq-apu2`), after `sudo ./scripts/update.sh`:
```bash
sudo ./scripts/install-agent.sh --backup-dir /var/backups/wyrmwatch --backup-key <key>
```
The command, with the backup key filled in, is under **Settings → Backup**. Each night after 03:00 (and straight away if today's copy is missing) the agent downloads a snapshot, checks its checksum and that it is a readable database, keeps the newest 14 as `wyrmwatch-YYYY-MM-DD.db.gz`, and reports back. The reports feed a built-in check-in, *Dashboard backup to <node>*, so a failed backup alerts at once and a missing one after 26 hours. The backup key only reads snapshots; the shared agent key cannot. `--backup-dir none` turns it off, and **Download a backup now** saves a copy from the browser after asking for your password.

To restore, copy a backup to the dashboard server and, from its checkout:
```bash
./scripts/restore.sh --check wyrmwatch-2026-10-24.db.gz   # the drill: proves it restores, changes nothing
sudo ./scripts/restore.sh wyrmwatch-2026-10-24.db.gz
```
Both unpack it, run SQLite's integrity check and open it with the dashboard's own code before anything is touched. The restore then stops the dashboard, keeps the current database as `history.db.before-restore-<time>`, swaps the backup in and starts it again, going back to the kept one if it does not start. See the deployment guide, 5.1.

---

## 🛠️ Configuration & Tunables

- **Alert Thresholds & Electricity Tariff**: Edit `frontend/js/config.js` to customize CPU/GPU trip points and recovery points, and `TARIFF` for your time-of-use electricity prices (peak and off-peak $/kWh as printed on the bill, peak hours and months, and GST). The running cost uses this month's peak/off-peak blend.
- **Virtual Machines**: VMs are detected automatically and left out of the lab power and running cost, since their power is either already in the host's reading or (for cloud instances) not on your bill. Override with `WYRMWATCH_IS_VM=yes|no` in the agent environment, or `--vm yes|no` / `-Vm yes|no` on the install scripts.
- **Arranging Cards**: Drag a node card by its grip handle to rearrange the board (or focus the grip and use the arrow keys). The order is remembered per browser; new nodes join at the end. Cards pack into the space beside taller ones instead of leaving gaps.
- **Card Sizes**: The size button on each node card opens a menu of four sizes: **compact** (meters only), **normal** (meters and tiles), **with charts** (one column, plus the node's history charts) and **large** (two columns, with the charts, disks, network, GPU and containers inline). Sizes are remembered per browser. **Details** opens the drawer, at least half the window wide, with its sections side by side.
- **Muting a Node**: Before working on a node, open it and pick **1 hour**, **4 hours** or **Until back online** at the top of its details. While it is muted, nothing new is sent for that node or for the services on it (matched by the address in their URL), and its card shows a muted badge; alerts already open can still resolve. *Until back online* lasts until the node has gone down and reported again, plus 10 minutes for its containers and services to start (24 hours at most). When a mute ends, anything still wrong alerts as usual.
- **Disk Alerts**: Each disk alerts at 90% by default. In a node's Storage section (drawer or large card), the **Alert at** selector sets that disk to 80%, 95%, 98% or Off, e.g. for a media drive that is meant to fill up. The setting is stored on the server and applies in every browser, and each disk's meter colours against its own threshold.
- **Monitored Services**: Edit `backend/services.json` to add or remove self-hosted web applications. To keep your own URLs (domain names, tailnet hosts) out of git, put the list in `backend/services.local.json` instead: it is git-ignored and, when present, used in place of `services.json`.
- **Hostname Icons**: Extend the heuristic table in `frontend/js/format.js` (`deviceIcon()`) to assign custom icons based on hostname regex patterns.
- **Theme & Colors**: The topbar button cycles **Auto → Light → Dark** (Auto follows your system; the choice is remembered per browser). Both themes are CSS custom properties in `frontend/css/tokens.css`: the dark values on `:root`, the light ones under `:root[data-theme='light']`.

---

## 🧪 Development

Run the tests from the repository root:
```bash
pip install -r backend/requirements.txt -r agent/requirements.txt -r requirements-dev.txt
pytest
```
They cover the server's API (reports, devices, history, disk alert settings, service uptime) and the agent's Docker update checks and VM detection, without touching the network. GitHub Actions runs them on every pull request and push to `main`, along with a parse check of the frontend modules and shell scripts.

---

## 📝 License

Distributed under the **MIT License**. See LICENSE file for details.
