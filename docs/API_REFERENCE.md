# 📡 API Reference

This document provides a comprehensive specification for the **Wyrmwatch API**, including endpoint definitions, authentication mechanisms, request/response formats, error codes, and real-time Server-Sent Events (SSE) data streams.

---

## 1. Authentication & Security

The API implements two layers of authentication:
1. **User Session Authentication**: Employs HTTP Bearer tokens issued after a PBKDF2-HMAC-SHA256 password check (600,000 iterations). Valid for 14 days. The database stores only a SHA-256 hash of each token.
2. **Agent Verification**: Validates telemetry submissions using a unique shared `X-Agent-Key` header generated on the server.

### Headers

| Header | Format / Example | Description |
| :--- | :--- | :--- |
| `Authorization` | `Bearer <session_token_hex>` | Required for authenticated browser API requests. |
| `X-Agent-Key` | `3e809ca82bd1b490df35696e25314821` | Required for metric ingestion requests from `agent.py`. |

### Roles

Each account is an **admin** or a **viewer** (read-only). A viewer can read
everything the dashboard shows (devices, services, alerts, history, mutes,
disk thresholds, check-ins without their tokens) and open the event stream,
and can change its own password. Everything else answers a viewer with
`403 {"detail": "This account is read-only"}`: every change (mutes, disk
thresholds, notification settings and tests, check-ins, forgetting a device,
users) and every secret (the agent key and its status, the backup key and
status, notification settings, the database download). Accounts made before
roles existed are admins.

### Sign-in rate limit

Sign-ins (`/api/auth/login`) and every check of the current password (account
changes, agent key rotation, user management, the database download) are limited to **5 failed attempts per client address** and **20 per username**
in any 15 minutes. Past that the server answers `429 Too Many Requests` with a
`Retry-After` header (seconds), even for the right password, until the oldest
failure is 15 minutes old. A successful sign-in clears that address's and
username's record. The record is kept in memory, so a restart clears it too.

### Other limits

- Request bodies over 2 MB are refused with `413`.
- There are no `/docs`, `/redoc` or `/openapi.json` pages, and no CORS headers.
- Every response carries `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: same-origin` and a `Content-Security-Policy` that allows scripts
  only from the server's own files (`script-src 'self'`: no inline scripts, `on…=`
  attributes or `eval`), styles and fonts from the server plus Google Fonts and cdnjs,
  connections only to the server, and no framing (`frame-ancestors 'none'`).

---

## 2. Authentication Endpoints

### 2.0 Server Version
- **Endpoint**: `GET /api/version` (no auth)
- **Response**: `{ "running": "879888c", "installed": "194dd94", "stale": true }`: the commit the server started with and the one its checkout is on now. `stale` means it needs a restart; both are `""` when the server does not run from a git checkout.

### 2.1 Check Registration Status
Returns whether any account exists yet.

- **Endpoint**: `GET /api/auth/status`
- **Auth Required**: No
- **Response**: `200 OK`
```json
{
  "users_exist": true
}
```

---

### 2.2 First Admin Registration
Creates the first account, an admin. Once any account exists this endpoint is locked; admins add more from `/api/users` (2.8).

- **Endpoint**: `POST /api/auth/register`
- **Auth Required**: No, but only from the local network: loopback, private (LAN),
  CGNAT/Tailscale and link-local addresses. A request from a public address gets
  `403`, so a dashboard put online before its account exists cannot be claimed by
  a stranger. Behind a proxy this relies on the proxy being trusted (see
  `--trusted-proxy` in DEPLOYMENT_GUIDE.md).
- **Request Body**:
```json
{
  "username": "admin",
  "password": "SecurePassword123"
}
```
- **Constraints**:
  - `username`: 3 to 64 characters.
  - `password`: 10 to 256 characters, and not the username.
- **Success Response**: `200 OK` (Automatically logs the user in)
```json
{
  "token": "4f9b8c2a1d0e...",
  "username": "admin",
  "expires_at": 1725184800.0
}
```
- **Error Responses**:
  - `400 Bad Request`: Validation failure (missing fields, username/password too short).
  - `403 Forbidden`: An account already exists, or the request came from a public address.

---

### 2.3 User Login
Checks a username and password and creates a new 14-day session.

- **Endpoint**: `POST /api/auth/login`
- **Auth Required**: No
- **Request Body**:
```json
{
  "username": "admin",
  "password": "SecurePassword123"
}
```
- **Success Response**: `200 OK`
```json
{
  "token": "7a3b4c5d6e7f8a9b...",
  "username": "admin",
  "expires_at": 1726394400.0
}
```
- **Error Responses**:
  - `401 Unauthorized`: Invalid username or password.
  - `429 Too Many Requests`: Too many failed attempts (see the rate limit above); `Retry-After` says how long to wait.

---

### 2.4 User Logout
Destroys the active session token in the database.

- **Endpoint**: `POST /api/auth/logout`
- **Auth Required**: No
- **Request Body**:
```json
{
  "token": "7a3b4c5d6e7f8a9b..."
}
```
- **Success Response**: `200 OK`
```json
{
  "status": "ok"
}
```

---

### 2.4a Current User
- **Endpoint**: `GET /api/auth/me`
- **Auth Required**: Yes
- **Response**: `{ "username": "admin", "role": "admin" }` (`role` is `admin` or `viewer`)

---

### 2.4b Change Username or Password
- **Endpoint**: `PUT /api/auth/account`
- **Auth Required**: Yes
- **Request Body**: the current password, plus whichever of the two changes:
```json
{
  "current_password": "SecurePassword123",
  "username": "haziq",
  "new_password": "a-longer-passphrase"
}
```
- **Success Response**: `200 OK`, the same shape as a login. Every session of the
  account is signed out, the caller's included; the response carries a fresh
  session for the browser that made the change.
- **Error Responses**:
  - `400 Bad Request`: No current password, nothing to change, or a username/password outside the limits above.
  - `403 Forbidden`: The current password is wrong (not `401`: the session itself is fine).
  - `409 Conflict`: The username is taken.
  - `429 Too Many Requests`: Too many wrong current passwords.

---

### 2.5 Retrieve Agent Master Key
Returns the master `agent_auth_key` needed to configure client agents. Sign-in
responses do not include it; the dashboard fetches it only when **Copy the agent key**
(Settings) is clicked, and never stores it in the browser.

- **Endpoint**: `GET /api/auth/agent-key`
- **Auth Required**: Admin
- **Success Response**: `200 OK`
```json
{
  "agent_auth_key": "3e809ca82bd1b490df35696e25314821"
}
```

---

### 2.6 Rotate the Agent Key
- **Endpoint**: `POST /api/agent-key/rotate`
- **Auth Required**: Admin, plus the current password (it counts toward the sign-in rate limit).
- **Request Body**: `{ "current_password": "...", "keep_old_hours": 24 }`. `keep_old_hours`
  is `24` (the old key keeps working for a day while nodes are updated) or `0`
  (it stops at once, for a key that may have leaked).
- **Success Response**: `{ "agent_auth_key": "<new key>", "previous_valid_until": 1765400000.0, "on_old_key": ["nas", "pi"] }`
- **Error Responses**: `400` (no password or another grace), `403` (wrong password), `429` (rate limited).
- Update a Linux node with `sudo ./scripts/install-agent.sh --key <new key>` from its
  agent folder (its other settings are kept); a Windows node by re-running
  `install-agent.ps1 -Server <url> -Key <new key>`.

### 2.7 Agent Key Status
- **Endpoint**: `GET /api/agent-key/status`
- **Auth Required**: Admin
- **Response**: `{ "previous_valid_until": 1765400000.0, "on_old_key": ["nas"] }` while an
  old key is still accepted (`on_old_key` lists the nodes whose latest report used it),
  else `{ "previous_valid_until": null, "on_old_key": [] }`.

### 2.8 Users
Admin only. Every change below takes the admin's own password as
`current_password` (`403` when wrong, `429` past the rate limit) and answers
with the updated list.

- **`GET /api/users`**: `[{ "username": "haziq", "role": "admin", "created_at": 1765300000.0, "sessions": 2, "you": true }, ...]`. `sessions` counts live sign-ins.
- **`POST /api/users`**: `{ "username": "hermes", "password": "...", "role": "viewer", "current_password": "..." }`. `role` is `viewer` (the default) or `admin`; the same username and password limits as registration. `409` if the name is taken.
- **`PUT /api/users/{username}/password`**: `{ "new_password": "...", "current_password": "..." }`. Signs that account out everywhere. Not for your own account (`400`: use 2.4b); `404` for an unknown name.
- **`DELETE /api/users/{username}`**: body `{ "current_password": "..." }`. Removes the account and signs it out everywhere. Your own account cannot be removed (`400`), so an admin always remains; `404` for an unknown name.

### 2.8a Signed-in Sessions
Every account sees and signs out its own sessions; admins see everyone's and
can sign out any of them. No password is asked: signing out only takes access
away. Each session keeps when it started, when it was last used (noted at most
once a minute, and while a dashboard stream is open) and the address and
browser it was last used from. A signed-out session's open streams end within
30 seconds.

- **`GET /api/sessions`** (`?all=true` for every account, admins only): most recently used first.
  ```json
  [{ "id": "3f9c2a7e1b4d8c60", "username": "haziq", "created_at": 1765300000.0, "last_seen": 1765303600.0,
     "ip": "81.2.69.160", "user_agent": "Mozilla/5.0 ...", "expires_at": 1766509600.0, "current": true }]
  ```
  `id` is the start of the stored hash of the token: it names the session and is no credential. Sessions from before this was added show `null` for `created_at` and `last_seen` until they are next used.
- **`DELETE /api/sessions/{id}`**: sign out one session, your own (or anyone's, for an admin). `404` when there is no such live session.
- **`POST /api/sessions/revoke-others`**: sign your account out everywhere but the browser making the call: `{ "revoked": 2 }`.
- **`DELETE /api/users/{username}/sessions`**: admins: sign another account out everywhere: `{ "revoked": 1 }`. Not for your own account (`400`).

Each of these is recorded in the audit log (2.9).

### 2.9 Security Audit Log
Admin only (`403` for viewers). Every sign-in and failed attempt, lockouts,
sign-outs, wrong passwords before a sensitive step, and changes to accounts,
the agent and backup keys, the database download and notification settings.
Kept 90 days and at most 50,000 rows. A successful sign-in from a public
address the account has not used in those 90 days, and a lockout (at most one
every 15 minutes), also send a notification to the channels in 3.7.

- **`GET /api/audit?limit=100&before=<id>&failures=true&user=<name>`**: newest first. `limit` is 1–200; page with `before` set to the `id` of the last row you have. `failures=true` keeps only failed sign-ins, lockouts and wrong passwords; `user` keeps rows where that account is the subject or the actor.
  ```json
  [{ "id": 42, "timestamp": 1765300000.0, "event": "login_failed", "label": "Failed sign-in",
     "severity": "warn", "username": "admin", "actor": null, "ip": "81.2.69.160",
     "user_agent": "python-requests/2.31", "detail": "" }]
  ```
  `event` is one of `login_ok`, `login_failed`, `login_locked`, `register`, `logout`, `session_revoked`, `sessions_revoked`, `password_check_failed`, `account_changed`, `user_added`, `user_password_reset`, `user_removed`, `agent_key_rotated`, `backup_key_rotated`, `backup_downloaded`, `notifications_changed`, `crowdsec_changed`, `scrutiny_changed`, `hardware_changed`, `units_changed`, `heartbeat_changed`, `dozzle_changed`. `username` is whatever was typed for a failed sign-in. `detail` never holds a secret: for notification changes it names the fields only.
- **`GET /api/audit/summary`**: the last 24 hours: `{ "logins": 3, "failures": 12, "lockouts": 1, "failing_ips": 2, "top_failing": [{ "ip": "...", "count": 9 }], "retention_days": 90 }`.

The addresses are only real behind nginx when uvicorn runs with `--proxy-headers --forwarded-allow-ips` set to the proxy (see the deployment guide); otherwise every row shows the proxy's own address.

---

## 3. Telemetry & Device Endpoints

### 3.1 Report Metrics (Agent Ingestion)
Endpoint for client nodes to push system metrics every 5 seconds.

- **Endpoint**: `POST /api/report`
- **Auth Required**: Yes (`X-Agent-Key` header)
- **Request Payload**:
```json
{
  "hostname": "falcon-nas",
  "ip": "192.168.1.105",
  "os_info": "Ubuntu 22.04.4 LTS",
  "cpu_model": "AMD R-Series RX-421BD Radeon R7",
  "cpu_cores": {
    "physical": 4,
    "logical": 4
  },
  "cpu_usage": 14.5,
  "memory": {
    "total": 16428384256,
    "used": 4294967296,
    "free": 12133416960
  },
  "disks": [
    {
      "device": "/dev/sda1",
      "mount": "/",
      "total": 245000000000,
      "used": 45000000000,
      "free": 200000000000,
      "percent": 18.3
    },
    {
      "device": "/dev/sdb1",
      "mount": "/mnt/storage",
      "total": 4000000000000,
      "used": 2800000000000,
      "free": 1200000000000,
      "percent": 70.0
    }
  ],
  "disk_speeds": {
    "read_speed": 1048576.0,
    "write_speed": 524288.0
  },
  "network": {
    "down_speed": 2457600.0,
    "up_speed": 128000.0
  },
  "uptime": 1209600.0,
  "temp": 48.5,
  "cpu_power": 9.4,
  "gpu": {
    "name": "NVIDIA GeForce RTX 3080",
    "utilization": 22.0,
    "mem_utilization": 15.0,
    "mem_total": 10737418240,
    "mem_used": 1610612736,
    "temp": 52.0,
    "power": 85.3,
    "power_limit": 320.0, "fan": 45.0, "clock_sm": 1830.0, "clock_sm_max": 2100.0, "clock_mem": 9501.0,
    "pstate": "P2", "enc": 18.0, "dec": 9.0, "driver": "560.35.03", "cuda": "12.6", "slowdown": ["power cap"],
    "processes": [{ "pid": 4242, "name": "ollama_llama_server", "container": "ollama", "mem": 5368709120 }]
  },
  "vpns": {
    "tailscale": true,
    "openvpn": false
  },
  "docker_containers": [
    { "name": "immich_server", "state": "Running", "image": "ghcr.io/immich-app/immich-server:release",
      "status": "Up 3 days (healthy)", "health": "healthy", "uptime": 259200,
      "update": "available", "update_note": "Newer image on the registry" },
    { "name": "jellyfin", "state": "Running", "image": "jellyfin/jellyfin:latest",
      "status": "Up 3 days", "health": null, "uptime": 259200, "update": "current", "update_note": "",
      "cpu": 7.6, "mem": 848297164 },
    { "name": "gluetun", "state": "Running", "image": "qmcgaw/gluetun",
      "status": "Up 2 hours (unhealthy)", "health": "unhealthy", "uptime": 7200, "update": null,
      "update_note": "Could not check: registry unreachable (timed out)" }
  ],
  "pending_updates": 3,
  "update_check": { "done": 1796897022.123, "running": false },
  "is_vm": false
}
```
Each container's `status` is docker's own Status column; `health` (`healthy`, `unhealthy`, `starting` or `null` without a health check) and `uptime` (seconds up, roughly, or `null` when not running) are read from it, and drive the container alerts. `update` is `available`, `current`, or `null` when it cannot be checked (see the agent guide); `update_note` explains. Both are absent until the agent's first check finishes, a few seconds after it starts.

Containers also carry `cpu` (percent of one core), `mem` (bytes) and, when a limit is set, `mem_limit`, from `docker stats` once a minute. `oom_kills` lists `{ "name", "at" }` for containers in which the kernel killed a process for memory in the last 15 minutes; each is logged once as an `oom` note and sent as a warning. `docker_disk` is `docker system df` every 30 minutes: `{ "images": { "count", "active", "size", "reclaimable" }, "containers": {...}, "volumes": {...}, "build_cache": {...}, "root": "/var/lib/docker", "at": 1797122483.5 }`, sizes in bytes. `tailscale` is described in 3.3i.

`reboot_required` is `{ "since": 1797000000.0, "packages": ["linux-image-6.8.0-51-generic", "libc6"] }` while the machine waits for a restart to finish installing updates (Debian and Ubuntu's `/run/reboot-required` and its `.pkgs` list; on Windows, Windows Update's pending-restart registry keys, without a time or packages), `false` when it does not, and `null` where the agent cannot tell (other Linux distributions, older agents). The server moves `since` onto its own clock. It shows on the node's card and in the weekly report; it never alerts.

`drives` is the last SMART reading of each drive, `null` until the first check is done: `[{ "name": "sda", "model": "WDC WD40EFRX", "serial": "WD-1", "wwn": "0x50014ee2b5d1c3f0", "protocol": "ATA", "capacity": 4000787030016, "temp": 36, "power_on_hours": 41210, "passed": true, "checked": 1796897022.1, "counts": { "reallocated": 0, "pending": 0, "uncorrectable": 0, "reported_uncorrectable": 0, "crc": 0 } }]`. NVMe drives count `media_errors`, `critical_warning`, `spare` and `spare_min`; `wear` is the percent of an SSD's rated life used. Leave out a counter the drive does not have. `drive_check` goes with it: `{ "at": 1796897022.1, "error": "", "asleep": ["sdb"] }`, or `{ "off": true }`. The server reads `drives` again only when `drive_check` changes, so a new reading needs a new `at`. Both are optional (3.3e).

`failed_units` lists systemd units in the failed state, `[{ "unit": "restic-backup.service", "description": "Restic backup" }]` (empty when none), asked for once a minute; `null` from Windows and from Linux without systemd (3.3h).

`sent_at` is the agent's clock when it sent the report; the server keeps `clock_offset` (seconds the agent is ahead, negative when behind) in its place (3.3g).

`update_check` answers *Check for updates now* (3.3f): `done` is the request's id once the agent has checked OS packages and (with containers) images since it, else `null`; `running` is whether a check is running. Agents check packages every 4 hours and images every 6 on their own.

`is_vm: true` marks a virtual machine. Its `cpu_power` and `gpu.power` are left out of the power history and the dashboard's power and cost totals.

`memory.used` and `memory.free` (bytes available) count reclaimable ZFS cache (the ARC above its minimum size) as free, so a ZFS NAS does not read as full. The RAM meter and the RAM alert (above 90% for 5 minutes) use `used / total`.

- **Success Response**: `200 OK`
```json
{
  "status": "ok",
  "check_updates": 1796897022.123
}
```
  `check_updates` is the latest *check now* request's id (3.3f), absent when there has been none since the server started. An agent that sees a new one runs both update checks on its next report.
- **Error Responses**:
  - `401 Unauthorized`: Missing or invalid `X-Agent-Key` header.
  - `200 OK` with `{"status": "error", "message": "Missing hostname"}` if hostname is null.
  - `400 Bad Request` if the hostname is not 1-63 letters, digits, dots, dashes or underscores (starting with a letter or digit).
  - `429 Too Many Requests` for a new hostname once 200 nodes are known; remove one first.
- **Checked on arrival** (`report_shape.py`): a known field of the wrong type is dropped, as if an older agent had not sent it; a list item missing what it cannot do without (a disk's mount and sizes, a container's name) is dropped; NaN and infinity are dropped anywhere; strings are cut at 500 characters and lists at 500 items. Unknown fields are kept, so a newer agent's additions still reach the browser. One malformed report therefore cannot stop the alert loop, the hardware checks or the weekly report for the other nodes.

---

### 3.2 List All Monitored Devices
Returns current state of all known hosts, enriched with online/offline calculation.

- **Endpoint**: `GET /api/devices`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK`
```json
{
  "falcon-nas": {
    "hostname": "falcon-nas",
    "ip": "192.168.1.105",
    "online": true,
    "latency": 0.8,
    "last_seen": 1725184850.2,
    "cpu_usage": 14.5,
    "cpu_power": 9.4,
    "memory": { ... },
    "disks": [ ... ],
    "docker_containers": [ ... ],
    "pending_updates": 3
  }
}
```

---

### 3.3 Remove a Device
Drops a retired or renamed node from the dashboard and from the stored registry. A node whose agent is still running reappears with its next report.

- **Endpoint**: `DELETE /api/devices/{hostname}`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK` with `{"status": "ok"}`, and a `removed` event on the stream.
- **Error Responses**: `404 Not Found` if no node has that hostname.

---

### 3.3a Device History
One node's own CPU %, memory % and network throughput over a range, from the `node_log` table, and its GPU's load %, VRAM in use % and temperature where it has one. Buckets match `/api/power-history` for the same range (1 minute for `6h`).

- **Endpoint**: `GET /api/devices/{hostname}/history?range=6h|24h|7d|30d`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK`, an array of `{ "time", "cpu", "mem", "net_down", "net_up" }` oldest first, with `"gpu"`, `"vram"` and `"gpu_temp"` in the buckets that have them; empty for a node with no recorded history. Removing a node also deletes its history.

---

### 3.3b Disk Alert Thresholds
Each disk alerts at 90% unless set otherwise; a media drive meant to fill up can be raised or switched off. Stored in the `settings` table, so every browser (and later the server's own alerts) uses the same values.

- **Endpoints**: `GET /api/settings/disk-alerts` and `PUT /api/settings/disk-alerts`
- **Auth Required**: Yes (`Bearer <token>`)
- **PUT body**: `{ "hostname": "haziq-nas", "mount": "/mnt/jellyfin-media", "trip": 95 }`, where `trip` is a percent from 50 to 99, `"off"`, or `null` to go back to the default. Anything else is `400`.
- **Response** (both): every override, `{ "haziq-nas": { "/mnt/jellyfin-media": "off", "/mnt/restic-extra": 95 } }`. A PUT also broadcasts it as a `disk_alerts` stream event.

---

### 3.3c Mute a Node
While a node is muted, the server raises no new alerts for it or for the services whose URL points at its IP address or hostname. Alerts already open can still resolve. Mutes survive a server restart.

- **Endpoints**: `GET /api/mutes`, `PUT /api/mutes/{hostname}` and `DELETE /api/mutes/{hostname}`
- **Auth Required**: Yes (`Bearer <token>`)
- **PUT body**: `{ "minutes": 60 }` (1 to 10080), or `{ "until_back": true }` for until the node has gone quiet for 30 seconds and reported again, plus 10 minutes (24 hours at most). `404` for an unknown node, `400` for anything else.
- **Response** (all three): every mute,
```json
{ "mhaziq-server": { "since": 1792832400.0, "until": 1792836000.0, "until_back": false, "back": false } }
```
`until` is when the mute ends; for an `until_back` mute that has not seen the node come back yet (`back` false), it is the 24-hour limit. Changes are also broadcast as a `mutes` stream event.

---

### 3.3d Disk-Full Forecasts
Every disk of every online node is sampled hourly (`disk_log`, kept 30 days).
A straight line through the last 7 days, at the disk's current size (a grown
disk starts over), gives how fast it fills. It needs 24 hours and 6 samples
first. A disk forecast to be full within **7 days** raises a warning, *full in
about …*, which clears past 10 days or once it stops filling; a disk whose alert
is switched off (3.3b) gets none.

- **Endpoint**: `GET /api/disks/forecast`
- **Auth Required**: Yes (any account)
- **Response**:
  ```json
  { "haziq-apu2": {
      "/": { "status": "filling", "days_left": 15.7, "full_at": 1798254213.2,
             "rate_per_day": 3221225472.0, "based_on_hours": 71.0 },
      "/mnt/tank": { "status": "stable", "days_left": null, "full_at": null,
                     "rate_per_day": 0.0, "based_on_hours": 71.0 } } }
  ```
  `status` is `learning` (not enough samples yet; only `based_on_hours` is set), `stable` (not filling, or more than a year away) or `filling`. `rate_per_day` is in bytes.

### 3.3e Drive Health
Verdicts come from the agents' own readings (`drives` in the report, 3.1) or
from Scrutiny. Scrutiny is used while it is connected, unless the agents are
chosen under **Settings → Drive health**.

**From the agents**, a drive is

| `status` | when | alert |
|---|---|---|
| `failed` | it fails its own test, has pending or uncorrectable sectors, raises an NVMe critical warning, or has less spare than its limit | crit |
| `warning` | it has reallocated sectors, reported uncorrectable errors or media errors, has used 90% of its rated life, or its cable (CRC) errors rose | warn |
| `passed` | none of these, or only what was accepted | |

A drive no longer reported keeps its verdict and its alert. Readings are kept
for a year.

**From Scrutiny**, the server reads [Scrutiny](https://github.com/AnalogJ/scrutiny)'s
`/api/summary` every 10 minutes.
A drive is shown under the node its Scrutiny **host ID** names (exactly,
ignoring case, or by short name). A failing drive raises a crit alert, *<node>
<drive> is failing*, through the usual channels; Scrutiny not answering for 30
minutes raises a warning, and drive alerts stay as they were meanwhile.
Archived drives are left out.

- **`GET /api/drives`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "url": "http://192.168.0.105:8080",
    "drives": [{ "id": "0x50014ee2b5d1c3f0", "name": "sda", "label": "tank-1",
                 "model": "WDC WD40EFRX-68N32N0", "serial": "WD-WCC7K1234567", "wwn": "0x50014ee2b5d1c3f0",
                 "host": "haziq-apu2", "node": "haziq-apu2", "protocol": "ATA", "capacity": 4000787030016,
                 "status": "failed_scrutiny", "status_text": "Failed Scrutiny's checks (attributes past observed failure rates)",
                 "failing": true, "temp": 36, "power_on_hours": 41210, "collected": "2026-12-10T09:00:00Z" }] }
  ```
  `status` is `passed`, `failed_smart` (the drive's own verdict), `failed_scrutiny` (attributes past Backblaze's observed failure rates) or `failed` (both). `node` is `null` when the host ID matches no node. Failing drives come first.

  Beside these: `source` (`agents` or `scrutiny`), `problems` (`[{ "node", "error" }]`, agents that could not check their drives) and `compare` (`[{ "node", "name", "scrutiny", "agent" }]`, where the two differ while both run; else `null`). From the agents, each drive also has `counts`, `accepted`, `rose` (counters that went up in the last 30 days), `missing` and `last_seen`.
- **`POST /api/drives/accept`** (admin): `{ "node": "griffin", "id": "0x5000...", "accepted": true }` takes the counters as they are, so the drive alerts again only when one goes past them; `false` undoes it.
- **`POST /api/drives/remove`** (admin): `{ "node", "id" }` stops watching a drive that is gone; `409` while it is still reported.
- **`GET`/`PUT /api/settings/drives`** (admin): `{ "source": "agents" }`. `GET` adds `scrutiny`: whether it is connected.
- **`GET /api/settings/scrutiny`** (admin): `{ "enabled": true, "url": "http://192.168.0.105:8080" }`.
- **`PUT /api/settings/scrutiny`** (admin): the fields present change. Reads Scrutiny at once and records the change in the audit log.
- **`POST /api/scrutiny/test`** (admin): `{ "url": "..." }`, blank for the saved one: `{ "ok": true, "drives": 4, "failing": 0 }`, or `502` with the reason (unreachable, a redirect, behind a login, not Scrutiny's API).

### 3.3e-2 Immich
The server reads [Immich](https://immich.app) (3.x) every 2 minutes with an API
key saved under Settings: its version, storage (`/api/server/storage`), library
totals (`/api/server/statistics`, or the key owner's own from
`/api/assets/statistics` when the key is not an admin's) and job queues
(`/api/queues`, or `/api/jobs` on older servers). The address and key live in the
database; the key is never sent to a browser.

Alerts (`kind: "immich"`, warn): Immich refusing the key for 10 minutes, and a
queue with jobs waiting and none running for 30 (a paused queue does not
count). Immich being down is left to its entry in `services.json`.

- **`GET /api/immich`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "version": "3.4.2",
    "storage": { "size": 7800000000000, "used": 5210000000000, "free": 2590000000000, "percent": 66.8 },
    "library": { "photos": 48213, "videos": 2917, "size": 1930000000000, "users": 3, "everyone": true },
    "queues": [{ "name": "thumbnailGeneration", "label": "Thumbnails", "active": 3, "waiting": 412,
                 "delayed": 0, "failed": 0, "paused": false }],
    "stuck": [], "notes": [], "photos": true, "url": "http://192.168.0.10:2283",
    "memories": [{ "year": 2023, "count": 3, "photos": [{ "id": "…", "taken": "2023-12-14T09:30:00+05:00",
                   "place": "Lahore, Pakistan", "video": false, "width": 4032, "height": 3024 }] }],
    "memories_note": "" }
  ```
  `memories` is "On this day": Immich's own on-this-day memories for today (`GET /memories?for=<today>&type=on_this_day`, read hourly), newest year first, 6 years and 8 photos each at most; null for accounts not shown the frame. `memories_note` (admins) says why there are none when the key lacks `memory.read`.
  `library.everyone` is false (and `size` null) when the key only sees its owner's library; `queues` is null without an admin's key, and `notes` says why. `stuck` names the queues the alert is about. `photos` says whether this account is shown the frame; `url` is given to admins only.
- **`GET /api/immich/photos?count=6`** (1–12; `404` unless this account is shown the frame): random photos on the timeline (never archived, hidden, locked or trashed), drawn from a pool of 30 refreshed every 30 minutes: `[{ "id": "…", "taken": "2024-03-14T10:00:00+05:00", "place": "Lahore, Pakistan", "width": 4032, "height": 3024 }]`.
- **`GET /api/immich/photos/{id}?size=preview|thumbnail`**: the photo, at Immich's screen size (`preview`, the default) or its small `thumbnail`, JPEG, WebP, PNG or AVIF. Only ids handed out by the call above (the last 200) or in today's memories are served, so it cannot be used to browse the library; anything else is `404`. The page fetches it with its token and shows it as a `blob:` URL.
- **`GET /api/settings/immich`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:2283", "photos": "admins", "has_key": true }`. `photos` is `admins`, `everyone` or `off`.
- **`PUT /api/settings/immich`** (admin): the fields present change; a `key` left out is kept. A trailing `/api` on the address is dropped. Reads Immich at once and records the change in the audit log (`immich_changed`).
- **`POST /api/immich/test`** (admin): `{ "url": "...", "key": "..." }`, either blank for the saved one: `{ "ok": true, "version": "3.4.2", "notes": [], "photos": true }`, or `502` with the reason (the key refused, unreachable, a redirect to a login page).


### 3.3e-3 Downloads: the Arr apps and qBittorrent
Every minute the server reads each Arr app saved under Settings (Sonarr, Radarr
and Whisparr on `/api/v3`; Lidarr, Readarr and Prowlarr on `/api/v1`; Bazarr on
`/api/system`) with its API key: its version (`/system/status`), its health
checks (`/health`) and, except Prowlarr and Bazarr, its queue (`/queue`, up to
200 items). It reads qBittorrent's Web API (`/api/v2`) with its login, or an API
key on 5.2 and later: the version, transfer speeds, connection state and torrents.
Addresses, keys and passwords live in the database and never reach a browser.

Alerts (`kind: "downloads"`):
- an app's health warnings, once one has lasted 15 minutes: one alert per app
  (`arr:<id>:health`), `crit` if any is an error, else `warn`; notices and "an
  update is available" are only shown;
- queue items held for over an hour that need attention (a warning or error
  from the app, such as an import that is blocked), one alert per app;
- both end only once the app has had no warning (or no such item) for 30
  minutes, so a warning that comes and goes sends nothing more. `arr_alert`
  makes both `quiet` (on the Alerts page, sent to no channel) or `off`;
- downloads stalled, or fetching metadata, with no progress for longer than the
  setting (6 hours by default), one alert for all of them. A torrent's time
  runs while its progress stays the same, so one that flips to downloading for
  a moment keeps it. The alert ends once nothing has been stalled for 30
  minutes. `stalled_alert` makes it `quiet` (on the Alerts page, sent to no
  channel) or `off`;
- torrents in the error or missing-files state for 10 minutes;
- qBittorrent with no connection (`disconnected`) for 10 minutes;
- an app or qBittorrent refusing the dashboard (a wrong key or login, or a
  redirect to a login page) for 10 minutes.

An app or qBittorrent being down is left to its entry in `services.json`.

- **`GET /api/downloads`** (any account):
  ```json
  { "apps": [{ "id": "sonarr", "kind": "sonarr", "name": "Sonarr",
               "status": { "ok": true, "error": "", "checked": 1796897022.1 }, "version": "4.0.15.2941",
               "health": [{ "source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable …",
                            "wiki": "https://wiki.servarr.com/…" }],
               "queue": { "total": 2, "problem_count": 1,
                          "problems": [{ "id": "1", "title": "Show.S02E01.720p", "state": "importBlocked",
                                         "message": "No files found are eligible for import …" }] } }],
    "qbit": { "status": { "ok": true, "error": "", "checked": 1796897022.1 }, "version": "v5.3.1",
              "connection": "connected", "dl_speed": 5000000, "up_speed": 420000,
              "counts": { "downloading": 2, "metadata": 1, "stalled": 1, "queued": 1, "paused": 0,
                          "seeding": 23, "done": 0, "checking": 0, "errored": 0 },
              "listed_total": 5,
              "torrents": [{ "hash": "…", "name": "…", "state": "stalledDL", "group": "stalled", "category": "movies",
                             "progress": 0.37, "size": 0, "dlspeed": 0, "eta": 8640000, "stalled_for": 112039 }] },
    "titles": true, "stalled_hours": 6, "now": 1796897030.2 }
  ```
  `torrents` lists what is in error, stalled, fetching metadata, downloading, checking, queued or paused, in that order (at most 50); seeding and finished torrents are only counted. `problems` and `torrents` are `null` when download names are not shown to this account (`titles` false; admins only by default). `qbit` is `null` when qBittorrent is not set up.
- **`GET /api/settings/downloads`** (admin): `{ "apps": [{ "id": "sonarr", "kind": "sonarr", "name": "Sonarr", "url": "http://192.168.0.10:8989", "enabled": true, "has_key": true }], "qbit": { "enabled": true, "url": "http://192.168.0.10:8080", "username": "admin", "has_password": true, "has_key": false }, "titles": "admins", "stalled_hours": 6, "stalled_alert": "notify", "arr_alert": "notify" }`. `stalled_alert` and `arr_alert` are `notify`, `quiet` or `off`. `kind` is `sonarr`, `radarr`, `lidarr`, `readarr`, `whisparr`, `prowlarr` or `bazarr`; `titles` is `admins` or `everyone`.
- **`PUT /api/settings/downloads`** (admin): `apps`, when present, replaces the whole list (at most 20); an app's `key` left out is kept while its kind stays the same. In `qbit`, a `password` or `key` left out is kept. Reads everything at once and records the change in the audit log (`downloads_changed`).
- **`POST /api/downloads/test`** (admin): `{ "app": { "kind": "sonarr", "url": "...", "key": "...", "id": "sonarr" } }` (a blank key uses the saved one for that `id`) gives `{ "ok": true, "version": "4.0.15.2941", "warnings": 1, "queue": 2 }`; `{ "qbit": { "url": "...", "username": "...", "password": "...", "key": "..." } }` gives `{ "ok": true, "version": "v5.3.1", "connection": "connected", "torrents": 28 }`. `502` with the reason otherwise.

### 3.3e-4 Jellyfin
The server reads [Jellyfin](https://jellyfin.org) (10.x) with an API key: who is
playing what every 30 seconds (`/Sessions`, sessions active in the last 16
minutes that have something playing), and every 10 minutes the library counts
(`/Items/Counts`), its libraries (`/Library/VirtualFolders`) and the 12 most
recently added items (episodes of one show grouped). Alerts (`kind: "jellyfin"`,
warn): Jellyfin refusing the key for 10 minutes. Jellyfin being down is left to
its entry in `services.json`.

- **`GET /api/jellyfin`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "version": "10.11.4", "server": "media-box",
    "counts": { "movies": 812, "series": 141, "episodes": 9321, "albums": null, "songs": null, "books": null },
    "shown": true,
    "playing": [{ "session": "…", "user": "alex", "client": "Jellyfin Web", "device": "Firefox",
                  "item": { "id": "…", "type": "Episode", "title": "Show", "subtitle": "S02E02 · Name",
                            "poster": "…", "runtime": 2820.0 },
                  "position": 1310.0, "paused": false, "method": "Transcode",
                  "transcode": { "video_direct": false, "audio_direct": true, "video_codec": "h264",
                                 "audio_codec": "aac", "height": 1080, "bitrate": null, "hardware": "vaapi",
                                 "reasons": ["video codec not supported"], "progress": null } }],
    "recent": [{ "id": "…", "type": "Episode", "title": "Show", "subtitle": "3 new episodes",
                 "poster": "…", "added": "2026-12-13T05:45:09Z", "count": 3 }],
    "playing_at": 1796897020.4, "now": 1796897030.2,
    "url": "http://192.168.0.10:8096" }
  ```
  `position` is `null` when the player has not reported where it is. `playing_at` is when the server read the sessions and `now` its clock when it answered, so the page moves positions on between reads. `method` is `Direct play`, `Direct stream` or `Transcode`; `transcode` is `null` unless transcoding, and its `hardware` is `""` when the server transcodes in software. Times are in seconds. `playing` and `recent` are `null` when this account is not shown them (`shown` false); `url` is given to admins only.
- **`GET /api/jellyfin/posters/{id}`**: an item's poster (`/Items/{id}/Images/Primary`, 360 px high). Only posters of items the call above handed out to an account that may see them are served; anything else is `404`.
- **`GET /api/settings/jellyfin`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:8096", "show": "admins", "hidden_libraries": ["…"], "has_key": true, "libraries": [{ "id": "…", "name": "Movies", "type": "movies" }] }`. `show` is `admins`, `everyone` or `off`; `hidden_libraries` are left out of Recently added.
- **`PUT /api/settings/jellyfin`** (admin): the fields present change; a `key` left out is kept. Reads Jellyfin at once and records the change in the audit log (`jellyfin_changed`).
- **`POST /api/jellyfin/test`** (admin): `{ "url": "...", "key": "..." }`, either blank for the saved one: `{ "ok": true, "version": "10.11.4", "server": "media-box", "playing": 1, "libraries": [{ "id": "…", "name": "Movies", "type": "movies" }] }`, or `502` with the reason.

### 3.3e-5 Backrest
Every 5 minutes the server asks [Backrest](https://github.com/garethgeorge/backrest)
(1.x) for its summary dashboard (`POST /v1.Backrest/GetSummaryDashboard`), with
HTTP basic auth when a user name is saved. For each plan it shows the last
backup, the last good one, the next, and the last 30 days.

Alerts (`kind: "backup"`): a plan whose last finished backup failed (`crit`,
one per plan); a scheduled plan with no good backup for longer than the setting
(36 hours by default, `warn`); Backrest refusing the login for 10 minutes
(`warn`). Plans with no schedule are not checked for age.

- **`GET /api/backrest`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "plans": [{ "id": "docker-volumes",
                "last": { "time": 1796366709.0, "duration": 90.0, "status": "success", "bytes_added": 1048576 },
                "last_finished": { "…": "as last, the latest backup that has finished" },
                "last_good": 1796366709.0, "next": 1796900000.0,
                "ok_30d": 29, "warning_30d": 1, "failed_30d": 0, "snapshots": 90,
                "bytes_added_avg": 524288, "protected": 48000000000,
                "history": [{ "day": 1794268800.0, "state": "ok", "overdue": false }] }],
    "stale_hours": 36, "now": 1796897030.2, "url": "http://192.168.0.10:9898" }
  ```
  `status` is `success`, `warning`, `error`, `running`, `pending`, `cancelled` or `unknown`; `history[].state` is `ok`, `warning`, `failed` or `none`. `url` is given to admins only.
- **`GET /api/settings/backrest`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:9898", "username": "", "has_password": false, "stale_hours": 36 }`.
- **`PUT /api/settings/backrest`** (admin): the fields present change; a `password` left out is kept. `stale_hours` is 2 to 744. Reads Backrest at once and records the change in the audit log (`backrest_changed`).
- **`POST /api/backrest/test`** (admin): `{ "url": "...", "username": "...", "password": "..." }`, blank for the saved ones: `{ "ok": true, "plans": 4, "failing": 1 }`, or `502` with the reason.


### 3.3e-6 Seerr
Every 5 minutes the server asks Seerr (or Overseerr/Jellyseerr, the same API)
with the `X-Api-Key` header for `/api/v1/status`, `/api/v1/request/count` and
the pending, processing and failed requests (`/api/v1/request?filter=…`),
and looks up each title once (`/api/v1/movie/{tmdbId}`, `/api/v1/tv/{tmdbId}`).

Alerts (`kind: "requests"`, `warn`), each ending once clear for half an hour:
`seerr:pending` (requests waiting for approval over an hour), `seerr:stuck`
(approved, media not arrived after `stuck_days`), `seerr:failed`. `alerts`
makes them `notify`, `quiet` (Alerts page only) or `off`. Seerr refusing the
key for 10 minutes always alerts (`seerr:refused`).

- **`GET /api/seerr`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "names": true, "now": 1796897030.2, "stuck_days": 3, "version": "2.7.3", "url": "http://192.168.0.10:5055",
    "counts": { "total": 9, "movie": 6, "tv": 3, "pending": 1, "approved": 2, "declined": 0, "processing": 2, "available": 6, "completed": 6 },
    "waiting_total": 2, "failed_total": 0, "stuck_count": 1,
    "pending": [{ "id": 1, "type": "movie", "tmdb": 603, "is4k": false, "title": "The Matrix (1999)", "status": "pending",
                  "media_status": "pending", "requested_by": "dana", "created": 1796889822.0, "updated": 1796889822.0, "seasons": [] }],
    "stuck": [], "failed": [], "waiting": [] }
  ```
  `pending`, `stuck`, `failed` and `waiting` (approved, not arrived; oldest first) are given only when `names` is true: to admins, or to everyone when the setting `names` is `everyone`. `url` is given to admins only.
- **`GET /api/settings/seerr`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:5055", "has_key": true, "stuck_days": 3, "alerts": "notify", "names": "admins" }`.
- **`PUT /api/settings/seerr`** (admin): the fields present change; a `key` left out, `null` or blank is kept. `stuck_days` is 1 to 60. Reads Seerr at once; audit event `seerr_changed`.
- **`POST /api/seerr/test`** (admin): `{ "url": "...", "key": "..." }`, blank for the saved ones: `{ "ok": true, "version": "2.7.3", "pending": 1 }`, or `502` with the reason.

### 3.3e-7 Tdarr
Every 2 minutes the server asks Tdarr's server (port 8265; the `X-Api-Key`
header only when a key is saved) for its statistics (`POST /api/v2/cruddb`,
`StatisticsJSONDB`), its nodes and workers (`GET /api/v2/get-nodes`) and the
latest failed transcodes (`POST /api/v2/client/status-tables`, `table3`).

Alerts (`kind: "transcode"`, `warn`): `tdarr:idle`, files waiting for half an
hour with no worker running and no node paused (or no node connected), ending
10 minutes after work resumes; Tdarr refusing for 10 minutes (`tdarr:refused`).
More failed files than at the last read is a note, "Tdarr: 3 more files failed".
`alerts` (`notify`, `quiet`, `off`) covers both.

- **`GET /api/tdarr`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "names": true, "now": 1796897030.2, "idle_since": null, "url": "http://192.168.0.10:8265",
    "data": { "files": 400, "transcode_queue": 12, "transcoded": 300, "transcode_failed": 2,
              "health_queue": 0, "healthy": 280, "health_failed": 0, "saved": 42500000000,
              "nodes": [{ "name": "norbert1", "paused": false, "workers": [
                  { "type": "transcodegpu", "file": "Show.S01E01.mkv", "percent": 41.2, "eta": "0:12:00", "fps": 88, "status": "Processing" }] }],
              "failed_files": ["Broken.mkv"] } }
  ```
  `saved` is in bytes (Tdarr's `sizeDiff`, which it keeps in GB). File names (without their folders) are blank and `failed_files` empty unless `names` is true.
- **`GET /api/settings/tdarr`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:8265", "has_key": false, "alerts": "notify", "names": "admins" }`.
- **`PUT /api/settings/tdarr`** (admin): the fields present change; a `key` left out or `null` is kept, `""` removes it. Audit event `tdarr_changed`.
- **`POST /api/tdarr/test`** (admin): `{ "ok": true, "nodes": 2, "queued": 12 }`, or `502` with the reason.

### 3.3e-8 The Router (OpenWrt)
Every minute the server signs in to the router's ubus over HTTP (`POST /ubus`,
JSON-RPC, `session login`) with a login made for it, keeps the session and
signs in again when it expires. It calls `system board`, `system info`,
`network.interface dump` and, for traffic, `network.device status` on the WAN
device; the login's ACL must allow these (see the deployment guide). Without
`network.device` the rest still shows.

Alerts (`kind: "router"`): `router:wan`, the WAN interface down for 2 minutes
(`crit`), until it is up; the router refusing the login or a call for 10
minutes (`router:refused`, `warn`). Notes, with `notes` set to `notify`,
`quiet` or `off`: "Public IP address changed" (with the old and new address)
and "<hostname> restarted" (its uptime went down). The last address and uptime
are kept in the database, so a restart of the dashboard is not news.

- **`GET /api/router`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 }, "now": 1796897030.2,
    "url": "http://192.168.1.1",
    "data": { "model": "GL.iNet GL-MT6000", "hostname": "gate", "release": "OpenWrt 24.10.0", "uptime": 86400,
              "load": [0.5, 0.25, 0.12], "memory": { "total": 1000000000, "available": 700000000 },
              "wan": { "name": "wan", "up": true, "uptime": 3600, "proto": "dhcp", "down_since": null,
                       "ipv4": ["81.2.69.142"], "ipv6": [], "public": "81.2.69.142", "behind_nat": false },
              "rates": { "rx": 51200.0, "tx": 8000.0 } } }
  ```
  `ipv4`, `ipv6`, `public`, `behind_nat` and `url` are given to admins only. `rates` (bytes a second) is `null` until two reads. `behind_nat` means the WAN address is private or carrier-grade NAT (100.64.0.0/10).
- **`GET /api/settings/router`** (admin): `{ "enabled": true, "url": "http://192.168.1.1", "username": "dashboard", "has_password": true, "wan": "wan", "notes": "notify" }`.
- **`PUT /api/settings/router`** (admin): the fields present change; a `password` left out is kept. `wan` is the interface's name (letters, digits, `_ - .`). A change signs in afresh. Audit event `router_changed`.
- **`POST /api/router/test`** (admin): `{ "url", "username", "password", "wan" }`, blank for the saved ones: `{ "ok": true, "model": "…", "release": "…", "wan_up": true, "traffic": true }`, or `502` with the reason (a wrong password, a call the ACL does not allow, or no interface of that name, listing the ones there are).

### 3.3e-9 NetAlertX
Every 2 minutes the server asks NetAlertX's API server (NetAlertX 25 or later;
port 20212 by default, `GRAPHQL_PORT`) for `GET /devices` with
`Authorization: Bearer <API_TOKEN>`.

- A device whose MAC address the dashboard has not seen before is a note
  (`kind: "network"`), one per device or one for several at once. The first
  read learns what is there and tells nothing; the MACs seen are kept in the
  database. Made-up (locally administered) MACs are skipped unless
  `skip_random` is false. `new_devices` is `notify`, `quiet` or `off`.
- A device NetAlertX itself counts as down (its "Alert Down" on, not seen in
  the last scan, not sleeping or archived) for 5 minutes alerts
  (`netalertx:down:<mac>`, `warn`), ending once it has been back 10 minutes.
  `down` is `notify`, `quiet` or `off`. NetAlertX refusing the token for 10
  minutes always alerts (`netalertx:refused`).

- **`GET /api/netalertx`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "names": true, "now": 1796897030.2, "url": "http://192.168.0.10:20212",
    "counts": { "total": 31, "online": 24, "offline": 7, "new": 2, "favorites": 3, "archived": 4, "down": 1, "recent": 2 },
    "down": [{ "mac": "00:11:22:00:00:09", "name": "Living room speaker", "label": "Living room speaker", "vendor": "Sonos",
               "ip": "192.168.1.55", "type": "Speaker", "first_seen": "2026-12-01 10:00:00", "last_seen": "2026-12-14 09:00:00",
               "online": false, "favorite": false, "random": false, "first_at": 1796032800.0, "last_at": 1796889600.0,
               "since": 1796896722.0 }],
    "new": [], "devices": [] }
  ```
  `down`, `new` (devices first seen in the last 7 days, newest first, 12 at most; `counts.recent` counts them all) and `devices` (every device that is not archived, online ones first, then by name; 300 at most; each with `recent`) are given only when `names` is true. `counts.new` is NetAlertX's own count of devices not yet confirmed. NetAlertX's times are in its own time zone, as it writes them; `first_at` and `last_at` are the same times as Unix seconds, read in the server's time zone.
- **`GET /api/settings/netalertx`** (admin): `{ "enabled": true, "url": "http://192.168.0.10:20212", "has_token": true, "new_devices": "notify", "skip_random": true, "down": "notify", "names": "admins" }`.
- **`PUT /api/settings/netalertx`** (admin): the fields present change; a `token` left out is kept. Audit event `netalertx_changed`.
- **`POST /api/netalertx/test`** (admin): `{ "ok": true, "devices": 31, "online": 24 }`, or `502` with the reason (a `404` says to use the API server's port).

### 3.3e-10 OmniRoute
Every 30 seconds the server reads OmniRoute's management API with a read-only
access token (`Authorization: Bearer oma_live_…`, made under OmniRoute's
Settings, Access Tokens with the `read` scope): `GET /api/providers` (each
connection's `testStatus`), `GET /api/provider-metrics` (each provider's last
request and status) and `GET /api/usage/call-logs?limit=60&excludeTests=1`.

A provider is `error` when its connections are all failing or its last request
failed, `active` with a request in flight or one in the last 2 minutes,
`recent` within the hour, else `idle`. Providers with a connection switched on
are drawn, and keyless ones seen in traffic this week.

- One in `error` for 15 minutes alerts (`omniroute:failing:<provider>`,
  `kind: "ai"`, `warn`), ending once it has worked for 10. `alerts` is
  `notify`, `quiet` or `off`. OmniRoute refusing the token for 10 minutes
  always alerts (`omniroute:refused`).
- **`GET /api/omniroute`** (any account):
  ```json
  { "status": { "configured": true, "ok": true, "error": "", "checked": 1796897022.1 },
    "names": true, "now": 1796897030.2, "url": "http://192.168.0.10:20128",
    "providers": [{ "id": "openrouter", "label": "OpenRouter", "state": "active", "connections": 1, "keyless": false,
                    "last_at": 1796897010.0, "total": 1820, "success_rate": 99, "latency_ms": 1400,
                    "last_error_status": null, "last_error_at": null }],
    "requests": [{ "at": 1796897010.0, "model": "meta/muse-ember-1.5", "provider": "openrouter",
                   "provider_label": "OpenRouter", "state": "ok", "status": 200, "in": 42300, "out": 1400,
                   "cache": 41600, "cache_pct": 98, "tps": 821.0, "error": "" }] }
  ```
  `requests` (the latest 20, in flight first) is given only when `names` is
  true (`"admins"` by default); `error` is blank for viewers. `tps` is output
  tokens per second of generation, as OmniRoute works it out.
- **`GET /api/settings/omniroute`** (admin): `{ "enabled": true, "url": "…", "has_token": true, "alerts": "notify", "names": "admins", "quota_alerts": "quiet" }`.
- **`PUT /api/settings/omniroute`** (admin): the fields present change; a `token` left out is kept. Audit event `omniroute_changed`.
  Every 10 minutes the server also reads `GET /api/usage/analytics?range=30d` and
  `GET /api/usage/provider-limits`, and adds:
  ```json
  "usage": { "models": ["meta/muse-ember", "llama3.2:3b"],
             "days": [{ "date": "2026-12-14", "requests": 41, "tokens": 120000, "in": 108000, "out": 12000,
                        "cost": 0.41, "models": { "meta/muse-ember": 90000, "llama3.2:3b": 20000 }, "other": 10000 }] },
  "quotas": [{ "id": "c1", "provider": "openrouter", "label": "OpenRouter", "account": null, "plan": "free",
               "fetched_at": 1796897000.0,
               "windows": [{ "name": "daily", "key": "daily", "left": 8.0, "unlimited": false, "used": 46,
                             "total": 50, "remaining": null, "credits": false, "reset_at": 1796900600.0 }] }],
  "slow_at": 1796897000.0, "slow_errors": []
  ```
  `usage.days` holds the last 14 days, each split over the 5 busiest models
  and `other`; without `names` the split is left out (`models` empty, all in
  `other`). `quotas` are per connection, lowest share left first; the account
  is a number (`account`) only when a provider has several, never its name.
  `left` is the percent left (null for credits, which give `remaining`).
  A window under 10% left alerts (`omniroute:quota:<connection>:<window>`,
  `kind: "ai"`) until it is back over 20% or resets; `quota_alerts` is
  `notify`, `quiet` (the default: the Alerts page only) or `off`.
- **`POST /api/omniroute/test`** (admin): `{ "ok": true, "providers": 6, "failing": 1 }`, or `502` with the reason.

### 3.3e-11 Open WebUI and the chat
Every 5 minutes the server reads `GET /api/version` and, with the API key,
`GET /api/models`. Open WebUI refusing the key for 10 minutes alerts
(`openwebui:refused`, `kind: "ai"`) unless `alerts` is `off`.

- **`GET /api/openwebui`** (any account): `{ "status": {…}, "now": …, "version": "0.9.1", "count": 14, "models": [{ "id": "llama3.2:3b", "name": "Llama 3.2", "owned_by": "ollama" }], "chat": true, "url": "…" }`. `models`, `chat: true` and `url` only for admins.
- **`POST /api/openwebui/chat`** (admin): `{ "model": "llama3.2:3b", "messages": [{ "role": "user", "content": "…" }] }`.
  Roles are `system`, `user` and `assistant`, the last one the user's; at most
  40 messages, 20,000 characters each and 100,000 in all. Sent on to Open
  WebUI's `POST /api/chat/completions` with `stream: true` and no `chat_id`,
  so Open WebUI saves nothing; the dashboard neither stores nor logs it.
  The answer comes back as `application/x-ndjson`, one JSON object a line:
  `{"delta": "text"}` as it arrives, then `{"done": true}`, or
  `{"error": "why"}`. `X-Accel-Buffering: no` keeps nginx from holding it
  back. `429` when 3 answers are already on their way.
- **`GET/PUT /api/settings/openwebui`**, **`POST /api/openwebui/test`** (admin): as the others; `{ "enabled", "url", "has_key", "alerts" }`; the test answers `{ "ok": true, "version": "0.9.1", "models": 14 }`. Audit event `openwebui_changed`.

### 3.3e-12 Ollama
Every 30 seconds: `GET /api/version`, `GET /api/ps` and `GET /api/tags` (no key).

- **`GET /api/ollama`** (any account):
  `{ "status": {…}, "now": …, "url": "…", "data": { "version": "0.13.0", "installed": 9, "installed_bytes": 61000000000, "loaded": [{ "name": "qwen3:32b", "size": 22000000000, "vram": 11000000000, "gpu_pct": 50, "context": 8192, "until": 1796897330.0, "family": "qwen3", "params": "32.8B", "quant": "Q4_K_M" }] } }`.
  `gpu_pct` below 100 means part of the model runs on the CPU.
- **`GET/PUT /api/settings/ollama`**, **`POST /api/ollama/test`** (admin): `{ "enabled", "url" }`; the test answers `{ "ok": true, "version": "0.13.0", "loaded": 1, "installed": 9 }`. Audit event `ollama_changed`.

### 3.3e-13 Speedtest Tracker
Every 10 minutes: `GET /api/v1/results?sort=-created_at&page[size]=500&filter[start_at]=>=<30 days ago>`
with a token that has `results:read`. Times come from each result's Ookla
`data.timestamp` (UTC), falling back to `created_at`. Of Ookla's data only the
server and ISP are kept, never the external address.

- **`GET /api/speedtest`** (any account): `{ "status", "now", "results": [{ "id", "at", "ok", "down", "up" (bits per second), "ping" (ms), "healthy", "server", "isp", "error" }], "summary": { "tests", "failed", "down", "up", "ping" (medians) }, "problem": null | "slow" | "failed", "slow_pct", "url" }`, oldest first.
- Alerts: the latest test failed, or under `slow_pct`% of the earlier tests' median download (`speedtest:latest`, `kind: "internet"`), until a test is fine; a refused token (`speedtest:refused`).
- **`GET/PUT /api/settings/speedtest`**, **`POST /api/speedtest/test`** (admin): `{ "enabled", "url", "has_token", "slow_pct" (25, 40, 50, 60 or 75), "alerts" }`. Audit event `speedtest_changed`.

### 3.3e-14 Navidrome
Every 30 seconds (Subsonic API, `f=json`): `ping`, `getNowPlaying`,
`getScanStatus`; every 10 minutes `getAlbumList2` with `type` `newest`,
`recent` and `frequent`. Signed in with `apiKey` when one is saved, else `u`
with `t` = md5(password + `s`) and a fresh salt `s` each call.

- **`GET /api/navidrome`** (any account): `{ "status", "names", "now", "scan": { "scanning", "songs", "folders", "last", "error" }, "playing_count", "playing": [{ "user", "player", "title", "artist", "album", "cover", "duration", "position", "state", "suffix", "bitrate" }], "lists": { "newest": [...], "recent": [...], "frequent": [{ "id", "name", "artist", "cover", "songs", "year", "plays", "added", "played" }] }, "url" }`. `playing` and `lists` only when `names` is true.
- **`GET /api/navidrome/covers/{cover}`**: a cover in `playing` or `lists`, through the server; any other is `404`.
- Alerts: a scan that ended with an error (`navidrome:scan`, `kind: "music"`); a refused login (`navidrome:refused`).
- **`GET/PUT /api/settings/navidrome`**, **`POST /api/navidrome/test`** (admin): `{ "enabled", "url", "username", "has_password", "has_api_key", "alerts", "names" }`; an `api_key` of `""` removes it. Audit event `navidrome_changed`.

### 3.3e-15 Explo
Every 10 minutes, through Explo's web UI API with a kept session (`/api/ui/auth/status`;
when a login is set, `/api/ui/csrf` then a form `POST /api/ui/login` with the
CSRF token): `/api/ui/playlists?type=<id>` for each ListenBrainz playlist and
each imported one (`/api/ui/custom-playlists`), and `/api/ui/run/status`.
`/api/ui/config` is never read: it returns Explo's own passwords and keys.

- **`GET /api/explo`** (any account): `{ "status", "names", "now", "run": { "running", "exit_code" }, "counts": [{ "name", "tracks", "in_library" }], "playlists": [{ "id", "name", "custom", "source", "fetched", "tracks": [{ "rank", "title", "artist", "album", "cover", "in_library" }] }], "url" }`. `playlists` only when `names` is true.
- **`GET /api/explo/covers/{name}`**: a cover in `playlists`, through the server.
- **`GET/PUT /api/settings/explo`**, **`POST /api/explo/test`** (admin): `{ "enabled", "url", "username", "has_password", "names" }`. Audit event `explo_changed`.

### 3.3e-16 Authelia
Every minute: Authelia's Prometheus metrics (`telemetry.metrics`), the counters
`authelia_authn{success,banned}`, `authelia_authn_second_factor{success,banned,type}`
and `authelia_authn_passkey{success}`. Each minute's rise is kept in
`authelia_log` (30 days); when any counter falls (Authelia restarted) the new
counts are all new.

- **`GET /api/authelia?range=24h|7d|30d`** (admin): `{ "status", "now", "range", "bucket" (3600, 21600 or 86400), "history": [{ "time", "ok", "failed", "banned", "ok_2fa", "failed_2fa", "ok_passkey", "failed_passkey" }], "totals": {...}, "burst", "recent_failed", "url" }`.
- Alerts: `burst` (5, 10, 20 or 50) failed first-factor sign-ins within 15 minutes (`authelia:burst`, `kind: "signin"`), until fewer for 30; the metrics unreadable for 10 minutes once they were (`authelia:unread`).
- **`GET/PUT /api/settings/authelia`**, **`POST /api/authelia/test`** (admin): `{ "enabled", "url", "burst", "alerts" }`. Audit event `authelia_changed`.

### 3.3e-17 The Public Status Page
- **`GET /api/public/status`** (no sign-in): with the header `X-Status-Token: <token>`, `{ "title", "checked", "all_up", "services": [{ "name", "up", "pct" (7 days), "days": [7 shares, oldest first] }] }`. Off, or a wrong or missing token: `404`. Kept 15 seconds. Only the names picked: no URLs, addresses, latencies or alerts.
- **`GET/PUT /api/settings/statuspage`** (admin): `{ "enabled", "title", "token", "services": [names], "available": [every service's name] }`; turning it on the first time makes the token. **`POST /api/settings/statuspage/new-link`** makes a new token, ending the old. Audit event `statuspage_changed` (warning: it changes what is public).
- The page is `status.html#<token>`: the token after the `#` never reaches a server or its logs.

### 3.3f Check for Updates Now
Asks every node to check its OS packages and container images at once, rather
than waiting for its next scheduled check. The request goes back to each agent
in the reply to its next report (within 5 seconds); registries are asked with
`HEAD` requests, which Docker Hub does not count against its pull limit.
Kept in memory: a server restart forgets it.

- **`POST /api/updates/check`** (admin): `{ "id": 1796897022.123, "by": "haziq", "nodes": ["haziq-apu2", "haziq-nas"] }`, where `nodes` are those online now. `429` within 60 seconds of the last request.
- **`GET /api/updates/check`** (any account): the same; `id` is `null` when there has been none. Also sent as an `update_check` stream event.

Progress is each node's `update_check.done` (3.1): a node is done once it equals the request's `id`. Nodes without `update_check` run an older agent; update them with `scripts/update.sh`.

### 3.3g Watched Hardware, Clocks and Reboots
The server learns what each node has from its reports (`backend/inventory.py`)
and alerts when one of those goes missing for 2 minutes: less memory than the
most it has reported (more than 5% less; virtual machines only against a size
set for them, since a balloon driver changes theirs), fewer CPU threads, its
GPU (once reported for an hour) or a mount (once reported for a day). A missing
mount is `crit`, the others `warn`. Alert keys are `hw:<host>:<item>`, where
`item` is `mem`, `cores`, `gpu` or `mount:<path>`.

A node whose clock is more than 30 seconds off the server's for 5 minutes
raises `clock:<host>` (`warn`); it resolves under 10 seconds. A report whose
boot time (worked out on the server's clock) is 2 minutes or more later than
the last one sends a *restarted* note, except for a muted node.

- **`GET /api/inventory`** (any account):
  ```json
  { "griffin": {
      "memory": { "current": 8267825152, "learned": 17179869184, "expected": null,
                  "reference": 17179869184, "vm": false },
      "threads": { "current": 16, "learned": 16 },
      "gpu": { "name": "NVIDIA GeForce RTX 3060", "present": true, "watched": true },
      "mounts": [{ "mount": "/mnt/media", "device": "/dev/sdb1", "size": 3972844748800,
                   "watched": true, "present": false }],
      "problems": ["mem", "mount:/mnt/media"],
      "clock_offset": -95.0, "booted": 1797122483.5 } }
  ```
- **`POST /api/inventory/{hostname}/accept`** (admin): `{ "item": "mem" }`: takes the node as it is now (memory or threads become what it reports; a GPU or mount stops being watched until it is seen again). Its alert closes without a notification. `404` when nothing like that is watched.
- **`PUT /api/inventory/{hostname}/memory`** (admin): `{ "expected_gb": 16 }`, or `null` to go back to the most it has reported. For a machine already short when first seen, and for virtual machines.

Both changes are recorded in the audit log (`hardware_changed`).

### 3.3h Failed systemd Services
A unit the agent reports as failed (`failed_units`, 3.1) for a minute raises
`unit:<host>:<unit>` (`warn`), titled *griffin: restic-backup.service failed*,
with the unit's description and the `journalctl` command to see why. It
resolves when the unit is no longer failed (restarted, or `systemctl
reset-failed`). A report with `failed_units: null` changes nothing.

- **`GET /api/settings/ignored-units`** (any account): `{ "griffin": ["foo.service"] }`, the units that do not alert, per node.
- **`PUT /api/settings/ignored-units`** (admin): `{ "hostname": "griffin", "unit": "foo.service", "ignored": true }`, or `false` to alert on it again. Answers with the whole list as above. Ignoring closes the unit's open alert without a notification. `400` for a unit name with characters systemd does not use. Recorded in the audit log (`units_changed`).

---

### 3.3i Tailscale
Agents report `tailscale` (`null` without it):
```json
{ "state": "Running",
  "self": { "name": "apu2", "dns": "apu2.tail1234.ts.net", "os": "linux", "ips": ["100.64.0.2"],
            "online": true, "key_expiry": 1809165600.0, "expired": false },
  "peers": [{ "name": "phoenix", "dns": "phoenix.tail1234.ts.net", "os": "linux", "ips": ["100.64.0.1"],
              "online": true, "key_expiry": null, "expired": false,
              "active": true, "direct": false, "relay": "syd", "last_seen": null }],
  "hub": true,
  "pings": [{ "dns": "phoenix.tail1234.ts.net", "via": "direct", "lan": false, "ms": 31.0, "at": 1797139702.7 },
            { "dns": "pixel-8.tail1234.ts.net", "via": "relay", "relay": "syd", "ms": 74.0, "at": 1797139702.9 },
            { "dns": "mac-mini.tail1234.ts.net", "error": "ping \"100.64.0.13\" timed out", "at": 1797139705.1 }] }
```
`key_expiry` is `null` for a key that does not expire. `active` means traffic is flowing; `direct` whether it goes straight to the machine rather than through Tailscale's relay (`relay`, its region).

`hub` and `pings` come only from the agent on the dashboard's own machine (agent guide, 2.7a): every 5 minutes it runs `tailscale ping` to each online machine and reports the last answer, `via` `direct` (with `lan`: a private address) or `relay`, and the round trip in `ms`; `error` when nothing answered. That node is the **hub** the tailnet is measured from. Without a pinging agent, the node named like the server's own machine (its hostname) is the hub, with paths from its `tailscale status` alone.

Alerts, all `kind: "tailscale"`:
- `tailscale:<host>` (`warn`): a node whose `state` is not `Running` (logged out, stopped, waiting for approval) for 2 minutes.
- `tskey:<dns name>` (`warn`): a machine's key expires within 14 days, as its own agent or any other reports it. Phones (`os` android or iOS) are left out. Resolves when it is renewed or its expiry turned off.
- `tsexpired:<dns name>` (`crit`): it has expired.
- `tsrelay:<dns name>` (`warn`): a machine the hub reached directly since the server started, reached through a relay for 15 minutes. Phones are left out (on mobile data they are relayed as a matter of course). No hub, no path alerts.

- **`GET /api/tailscale`** (any account):
  ```json
  { "reporting": ["apu2", "phoenix"], "hub": "apu2", "measured_at": 1797139705.1,
    "machines": [{ "dns": "phoenix.tail1234.ts.net", "name": "phoenix", "os": "linux", "ips": ["100.64.0.1"],
                   "online": true, "key_expiry": null, "expired": false, "node": "phoenix", "seen_by": ["apu2"],
                   "hub": false,
                   "link": { "state": "direct", "lan": false, "ms": 31.0, "relay": "", "measured": true } }] }
  ```
  Every machine on the tailnet, merged from the reports (a machine's own report wins; `node` is the dashboard node it is). `link` is the path from the hub (`hub: true` marks its own machine, which has none): `direct`, `relayed`, `unreachable` (a ping went unanswered), `idle` (no ping yet and no traffic) or `offline`. `measured` says it came from a ping no older than 15 minutes rather than from `tailscale status`. `hub` is `null` when no node qualifies, and then no machine has a `link`.

### 3.3j Container Logs (Dozzle)
- **`GET /api/settings/dozzle`** (any account): `{ "url": "http://192.168.0.108:8888", "match_host": true }`.
- **`PUT /api/settings/dozzle`** (admin): the same fields; `""` turns the links off. Recorded in the audit log (`dozzle_changed`).

Each container in a node's details links to `<url>/show?name=<container>&hostname=<node>` (without `hostname` when `match_host` is false), Dozzle's own page that finds a container by name.

### 3.4 Power Draw & Fleet Load History
Returns time-series lab power and fleet load, downsampled based on the requested window. Each point carries:
- `power`: watts drawn by online physical nodes (VMs excluded).
- `cpu`: average CPU % across online nodes.
- `mem`: memory in use across online nodes, as a % of their combined total.
- `net_down` / `net_up`: combined network throughput of online nodes, bytes/s.

The load fields are `null` where nothing was recorded, including every sample taken before the server first recorded them.

- **Endpoint**: `GET /api/power-history`
- **Auth Required**: Yes (`Bearer <token>`)
- **Query Parameters**:
  - `range` (string, optional): One of `6h` (default), `24h`, `7d`, `30d`.
- **Downsampling Behavior**:
  - `6h`: Returns raw in-memory 1-minute buffer.
  - `24h`: SQL 5-minute averaged buckets.
  - `7d`: SQL 30-minute averaged buckets.
  - `30d`: SQL 2-hour averaged buckets.
- **Success Response**: `200 OK`
```json
[
  { "time": 1725163200.0, "power": 38.2, "cpu": 14.1, "mem": 36.2, "net_down": 2457600.0, "net_up": 128000.0 },
  { "time": 1725163500.0, "power": 41.5, "cpu": 18.9, "mem": 36.4, "net_down": 1310720.0, "net_up": 96000.0 },
  { "time": 1725163800.0, "power": 39.0, "cpu": null, "mem": null, "net_down": null, "net_up": null }
]
```

---

### 3.5a Services Uptime History
Uptime per service over a range, from the `service_log` table (one row per probe, every 30 seconds).

- **Endpoint**: `GET /api/services/history?range=24h|7d|30d`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK`, keyed by service name:
```json
{
  "Jellyfin": {
    "uptime": 99.93,
    "slot_seconds": 1800,
    "slots": [
      { "start": 1792735622.6, "up": 1.0, "latency": 6.2 },
      null,
      { "start": 1792739222.6, "up": 0.95, "latency": 7.9 }
    ]
  }
}
```
`slots` always has 48 entries, oldest first; `up` is the share of probes answered and `latency` the mean of the answered ones. A slot with no probes is `null`.

---

### 3.5 Services Status
Returns the list of monitored self-hosted web applications with reachability and latency. Internal URLs are sanitized and never exposed.

- **Endpoint**: `GET /api/services`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK`
```json
[
  {
    "name": "Jellyfin",
    "icon": "fa-play",
    "category": "Media",
    "online": true,
    "latency": 4.2
  },
  {
    "name": "Immich",
    "icon": "fa-images",
    "category": "Photos",
    "online": true,
    "latency": 12.8
  },
  {
    "name": "Uptime Kuma",
    "icon": "fa-chart-line",
    "category": "Monitoring",
    "online": true,
    "latency": 2.1
  }
]
```

---

### 3.6 Alerts
Active alerts (raised by the server and not yet resolved) and the last 100 entries of the alert log, newest first.

- **Endpoint**: `GET /api/alerts`
- **Auth Required**: Yes (`Bearer <token>`)
- **Success Response**: `200 OK`
```json
{
  "active": [
    { "key": "offline:haziq-backupoci", "kind": "offline", "host": "haziq-backupoci", "severity": "crit",
      "title": "haziq-backupoci is offline", "message": "No report for 3 min.", "started": 1792820000.0, "id": 12 }
  ],
  "history": [
    { "id": 11, "key": "service:Homarr", "kind": "service", "host": null, "severity": "crit",
      "title": "Homarr is down", "message": "No response to 2 probes in a row from the dashboard server.",
      "started": 1792810000.0, "resolved": 1792810600.0,
      "resolved_title": "Homarr is back up", "resolved_message": "Down for 10 min." }
  ]
}
```
`kind` is one of `offline`, `cpu`, `mem`, `temp`, `gputemp` (a GPU too hot, or slowing itself down from heat), `disk`, `diskfill`, `container`, `service`, `checkin`, `crowdsec`, `drive`, `dns`, `cert`, `vpn`, `hardware`, `clock`, `unit`, `tailscale`, `immich`, `downloads` (Arr apps and qBittorrent), `jellyfin`, `backup` (Backrest), `requests` (Seerr), `transcode` (Tdarr), `router`, `network` (NetAlertX), `ai` (OmniRoute and Open WebUI), `internet` (Speedtest Tracker), `music` (Navidrome), `signin` (Authelia), `ctrmem` (a container near its memory limit), or a note: `digest` (the daily update summary), `weekly` (the weekly report, 3.7a), `reboot` (a machine restarted), `oom` (a container ran out of memory) and the notes of `network`, `router` and `transcode` (a new device, a new public address or a router restart, more failed files), which are logged with severity `info` and never stay open.

Every alert also carries `acked_at` and `acked_by` (who acknowledged it, else `null`) and `reminders` and `reminded_at` (how many reminders went out, and the last).

#### Acknowledging and reminders
A critical alert nobody has acknowledged is sent again (*Still: nas is offline*) once it has been open for `remind_every` (3.7; an hour by default), then after twice as long each time: 1 h, 2 h, 4 h, 8 h… An alert that was open before the server started counts from the start. More than three due at once go out as one message (*Still open: 12 critical alerts*). Muted nodes and services get none.

- **`POST /api/alerts/{id}/ack`** (admin): marks an open alert as seen, which stops its reminders. It still resolves, with its notification, as usual. Answers with the alert; `404` when no open alert has that id.
- **`DELETE /api/alerts/{id}/ack`** (admin): takes that back.

### 3.7 Notification Settings
- **Endpoints**: `GET /api/settings/notifications` and `PUT /api/settings/notifications`
- **Auth Required**: Yes (`Bearer <token>`)
- **PUT body** (any subset):
```json
{
  "ntfy": { "enabled": true, "url": "http://192.168.0.105:7070/homelab", "token": "tk_..." },
  "telegram": { "enabled": true, "token": "123456789:AA...", "chat_id": "123456789" },
  "click_url": "http://192.168.0.107:8000/alerts.html",
  "digest_hour": 9,
  "remind_every": 3600,
  "weekly_day": 6,
  "weekly_hour": 18
}
```
`url` is the ntfy topic URL. For either channel, an absent or `null` `token` keeps the stored one and `""` removes it. A Telegram `token` must look like one from @BotFather (`<digits>:<letters>`), and `chat_id` is a number (negative for groups), an `@channelname`, or `""`. `digest_hour` is 0-23, or `null` for no daily summary. `remind_every` is `1800`, `3600`, `7200`, `14400` or `null` for no reminders (3.6). `weekly_day` is 0 (Monday) to 6 (Sunday), or `null` for no weekly report, and `weekly_hour` 0-23 (server time). Invalid values get `400`.
- **Response** (both): the settings without the tokens:
```json
{
  "ntfy": { "url": "...", "enabled": true, "has_token": false },
  "telegram": { "chat_id": "123456789", "enabled": true, "has_token": true },
  "click_url": "...",
  "digest_hour": 9,
  "remind_every": 3600, "weekly_day": 6, "weekly_hour": 18,
  "status": {
    "ntfy": { "ok": false, "at": 1792832764.5, "error": "ntfy is unreachable (...)" },
    "telegram": { "ok": true, "at": 1792832764.6, "error": "" }
  }
}
```
`status` holds the outcome of each channel's last delivery; a channel that has not sent anything yet is missing from it.

### 3.7a Weekly Report
Sent to every channel on `weekly_day` after `weekly_hour` (3.7), and kept in the alert log as a `weekly` note. It covers the seven days up to then: time each machine was offline (from its offline alerts, plus the 3 quiet minutes before one fires) and its restarts, services that missed probes, the alerts raised and the most frequent ones, disks filling up (3.3d), the lab's mean draw with its energy and cost at the tariff in `frontend/js/config.js` (peak and off-peak by the hour; `backend/weekly.py` holds the same figures and a test keeps them equal), and what is waiting: OS packages, images and restarts.

- **`GET /api/weekly-report`** (admin): `{ "title": "Weekly report: 6 Dec to 13 Dec", "message": "Machines\n• nas: offline 1 h 3 min (once)\n..." }`, the report as it would go out now.
- **`POST /api/weekly-report/send`** (admin): sends it now. The scheduled one still goes out on its day.

### 3.8 Send a Test Notification
- **Endpoint**: `POST /api/notifications/test`
- **Auth Required**: Yes (`Bearer <token>`)
- **Body**: `{ "channel": "ntfy", "url": "...", "token": "..." }` or `{ "channel": "telegram", "token": "...", "chat_id": "..." }`. `channel` defaults to `"ntfy"`; the other fields are optional, and missing ones fall back to the saved settings, so a channel can be tried before saving.
- **Response**: `{ "ok": true }`, or `{ "ok": false, "error": "Telegram rejected the bot token" }`. `400` if the channel is unknown or not set up enough to try.

### 3.9 Find Telegram Chats
Lists the chats that recently messaged the bot, so the chat ID can be picked instead of looked up.
- **Endpoint**: `POST /api/notifications/telegram/chats`
- **Auth Required**: Yes (`Bearer <token>`)
- **Body**: `{ "token": "..." }`, optional; falls back to the saved bot token (`400` if there is none).
- **Response**: newest first,
```json
{ "chats": [ { "id": "123456789", "name": "Alex", "type": "private" }, { "id": "-1001234", "name": "Homelab", "type": "group" } ] }
```
or `{ "chats": [], "error": "Telegram rejected the bot token" }`. An empty list means nobody has messaged the bot recently (Telegram keeps these for about a day).

### 3.10 Check-ins
Backups and scheduled jobs that report in. Each has a secret ping URL; the server alerts when a check-in is late (no ping for `every` + `grace` seconds, counting from when it was added until its first ping) or when a job reports a failure.

- **Endpoints**: `GET /api/checkins`, `POST /api/checkins`, `PUT /api/checkins/{id}` and `DELETE /api/checkins/{id}`
- **Auth Required**: Yes (`Bearer <token>`)
- **POST body**: `{ "name": "Backup to OCI", "every": 86400, "grace": 3600 }`. `name` is 1-60 characters, `every` 60 seconds to 31 days, `grace` 60 seconds to 7 days. A PUT takes any of the three. Invalid values get `400`, an unknown id `404`.
- **Response**: the check-in (a list of them for GET):
```json
{ "id": 1, "name": "Backup to OCI", "token": "k3Jx9...", "every": 86400, "grace": 3600, "created": 1792832400.0,
  "last_ping": 1792900000.0, "last_status": "ok", "last_note": "", "state": "ok" }
```
`state` is `new` (no ping yet, not due), `ok`, `late` or `failed`; `last_note` holds a failure's message.

#### Ping
- **Endpoints**: `GET`, `POST` or `HEAD` on `/ping/{token}` for success, `/ping/{token}/fail` for a failure
- **Auth Required**: No; the token is the key.
- **Body** (`/fail` only, optional): plain text, up to 500 characters kept, shown in the alert.
- **Response**: `OK`, or `404` for an unknown token.

### 3.10a Heartbeat
The other way round from a check-in: the dashboard pings an outside check
(healthchecks.io, an Uptime Kuma push monitor, any URL that takes a GET) once a
minute, as the last step of a round of alert checks. If the machine goes down,
or the alert loop fails or hangs, the pings stop and that service alerts.
Admin only. The URL works as a password for that check, so it is never sent
back: responses carry its host only.

- **`GET /api/settings/heartbeat`**:
  ```json
  { "enabled": true, "has_url": true, "host": "hc-ping.com",
    "status": { "at": 1797122483.5, "ok": true, "error": "", "last_ok": 1797122483.5 } }
  ```
  `status.ok` is `null` until the first ping since the server started, or since the settings changed.
- **`PUT /api/settings/heartbeat`**: `{ "enabled": true, "url": "https://hc-ping.com/<uuid>" }`. Only the fields given change; a `url` of `null` keeps the saved one and `""` removes it. `400` for a URL that is not http(s), or to turn it on with no URL. Answers as GET. Recorded in the audit log (`heartbeat_changed`, naming the fields that changed, never the URL).
- **`POST /api/heartbeat/test`**: `{ "url": "..." }` pings that URL once, or the saved one when it is empty: `{ "ok": true, "host": "hc-ping.com" }`, or `502` with the reason (`it answered 404: the check does not exist`, `could not reach it (...)`).

### 3.11 Dashboard Backups
Copies of this dashboard's own database. A node's agent (see the agent guide, 2.10) downloads one each night with the **backup key**, which can do nothing else; the shared agent key cannot read the database.

- **`GET /api/backup`** (admin): `{ "key": "...", "last": { "ok": true, "at": 1792838942.3, "detail": "wyrmwatch-2026-10-24.db.gz, 48.6 MB, 14 kept in /var/backups/wyrmwatch", "host": "haziq-apu2" }, "checkin_id": 3 }`. The key is made on first use; `last` is `null` until a node reports.
- **`POST /api/backup/key`** (admin): makes a new key and answers as above. The old key stops working at once.
- **`GET /api/backup/snapshot`** (header `X-Backup-Key: <key>`): a consistent, integrity-checked, gzipped copy of the database (`application/gzip`, named `wyrmwatch-YYYY-MM-DD.db.gz`), with its SHA-256 in the `X-Backup-SHA256` header. `401` without a valid key; a session is not enough.
- **`POST /api/backup/download`** (admin): `{ "current_password": "..." }`, the same copy for a browser. The database holds every secret the dashboard has (password hashes, notification tokens, the agent and backup keys), so a session alone cannot take it: `400` without the password, `403` when it is wrong, `429` past the rate limit.
- **`POST /api/backup/report`** (header `X-Backup-Key`): `{ "ok": true, "detail": "...", "host": "haziq-apu2" }`. Kept as `last`, and pinged into a built-in check-in, *Dashboard backup to <host>* (every day, 2 hours' grace), made on the first report: a failure alerts at once, and no successful report for 26 hours alerts as late.

### 3.12 CrowdSec
Admin only (`403` for viewers). The server reads CrowdSec's own bans (origins
`crowdsec` and `cscli`, not the community blocklist) from its local API every
minute with a **bouncer key**, which can only read decisions: the dashboard can
neither ban nor unban. Each ban is recorded the first time it is seen, for 30
days, so new bans can be charted after they expire. Two alerts: **CrowdSec is
not answering** (crit) after 3 minutes of failed reads, and **Surge of CrowdSec
bans** (warn) when `spike` or more new bans arrive within 10 minutes; it
resolves under half that.

Make the key on the CrowdSec host with `sudo cscli bouncers add wyrmwatch`.

- **`GET /api/crowdsec?limit=200`**: `limit` is 1–1000.
  ```json
  { "settings": { "enabled": true, "url": "http://127.0.0.1:8080", "spike": 20, "has_key": true },
    "status": { "configured": true, "ok": true, "error": "", "checked": 1765300000.0, "failing_since": null },
    "active": 63,
    "bans": [{ "id": 4120, "value": "81.2.69.160", "scope": "Ip", "type": "ban", "origin": "crowdsec",
               "scenario": "crowdsecurity/ssh-bf", "until": 1765450000.0, "tried_dashboard": true }],
    "tried_dashboard": ["81.2.69.160"],
    "history": { "hours": [0, 2, 1, "... 24 in all, oldest first"], "hour_start": 1765220400.0,
                 "new_24h": 63, "new_7d": 63, "new_recent": 0,
                 "scenarios": [{ "scenario": "crowdsecurity/ssh-bf", "count": 25 }] } }
  ```
  `bans` are latest-expiring first. `tried_dashboard` marks banned addresses that also failed a sign-in here (audit log, last 7 days). Simulated decisions are left out.
- **`GET /api/settings/crowdsec`**: the `settings` object above. The key is never returned.
- **`PUT /api/settings/crowdsec`**: `{ "enabled": true, "url": "http://127.0.0.1:8080", "key": "...", "spike": 20 }`; the fields present change. A `key` of `null` (or absent) keeps the saved one. `spike` is 5–1000. Polls at once, and records the change in the audit log (field names only).
- **`POST /api/crowdsec/test`**: `{ "url": "...", "key": "..." }`, either left blank to use the saved one: `{ "ok": true, "active": 63 }`, or `502` with the reason (unreachable, key refused, not JSON, a redirect).

### 3.13 Where Addresses Come From (the map)
Admin only. Addresses are located in a MaxMind-format database **on this
server** (`backend/geo.py`): nothing is sent to an outside service. The first of
these found is used: `$WYRMWATCH_GEOIP`; the newest `.mmdb` in `backend/geoip/`
(`scripts/update-geoip.sh` downloads DB-IP's free City Lite there);
CrowdSec's `/var/lib/crowdsec/data/GeoLite2-City.mmdb`; a GeoLite2 City or
Country file in `/usr/share/GeoIP` or `/var/lib/GeoIP`. A replaced file is
picked up without a restart. Private, CGNAT and loopback addresses are never placed.

- **`GET /api/geo?layer=bans`**: `layer` is `bans` (active CrowdSec bans), `bans_30d`, `failures` (failed sign-ins, lockouts and wrong passwords, 30 days) or `signins` (30 days).
  ```json
  { "layer": "bans", "label": "Active CrowdSec bans",
    "database": { "path": "/.../backend/geoip/dbip-city-lite-2026-12.mmdb", "type": "DBIP-City-Lite",
                  "built": 1764547200, "attribution": "IP geolocation by DB-IP (db-ip.com), CC BY 4.0" },
    "countries": { "CN": { "name": "China", "count": 10, "ips": 10 } },
    "points": [{ "lat": 39.9, "lon": 116.4, "city": "Beijing", "country": "CN", "count": 6, "top": ["1.2.3.4", "..."] }],
    "unlocated": 4, "total": 63 }
  ```
  `points` group addresses to about 10 km and list up to five of them; a country-only database gives no points. `database` is `null` when none is found (everything is then `unlocated`).

Rows from `/api/audit`, `/api/sessions` and the bans in `/api/crowdsec` carry `"location": "London, GB"` (`""` when unknown), and the *New sign-in address* notification names the place.

The map's outlines (`frontend/data/world-map.json`) are Natural Earth 1:110m (public domain) via world-atlas, projected with Equal Earth by `scripts/build-world-map.py`.

---

## 4. Real-Time Streaming (SSE)

### 4.1 Server-Sent Events Stream
Establishes a persistent, unidirectionally streamed HTTP connection.

- **Endpoint**: `GET /api/stream?ticket=<ticket>`
- **Auth Required**: A stream ticket. `EventSource` cannot send headers, so rather
  than putting the 14-day session token in the URL (where proxy access logs keep
  it), get a ticket first:
  - `POST /api/stream/ticket` with `Authorization: Bearer <token>` →
    `{ "ticket": "…", "expires_in": 30 }`
  - A ticket opens one stream, within 30 seconds; get a new one for each
    reconnect. A used, expired or made-up ticket gets `401`, and so does the
    session token itself in the URL (`?token=`, accepted for a while by older pages).
- **Session checks**: the stream ends within 30 seconds of its session being
  signed out, expiring or being replaced by a password change.
- **Content-Type**: `text/event-stream`
- **Keep-Alive Ping**: `: ping\n\n` sent every 10 seconds if no events occur.

#### Event Types

##### `init`
Sent immediately upon SSE connection, including every reconnect. Contains an array of all known device records, including offline nodes restored from the database after a server restart.
```text
event: init
data: [{"hostname": "falcon-nas", "ip": "192.168.1.105", "online": true, ...}, {"hostname": "gaming-rig", ...}]
```

##### `metrics`
Broadcast whenever a client node posts new metrics or whenever the latency sweeper updates ping times.
```text
event: metrics
data: {"hostname": "falcon-nas", "cpu_usage": 15.2, "temp": 49.0, "online": true, "latency": 1.1, ...}
```

##### `removed`
Broadcast when a node is removed with `DELETE /api/devices/{hostname}`.
```text
event: removed
data: {"hostname": "old-nas"}
```

##### `disk_alerts`
Broadcast after a disk's alert threshold changes, with every override (same shape as `GET /api/settings/disk-alerts`).

##### `mutes`
Sent on connection and whenever a mute starts, changes or ends: every mute (same shape as `GET /api/mutes`).

##### `services_init`
Sent upon initial connection containing the full list of monitored services.
```text
event: services_init
data: [{"name": "Jellyfin", "category": "Media", "online": true, "latency": 3.4}, ...]
```

##### `alerts`
Sent on connection and whenever an alert fires or resolves: the full list of active alerts (same shape as `active` in `GET /api/alerts`).

##### `services`
Broadcast every 30 seconds after the background service probe completes.
```text
event: services
data: [{"name": "Jellyfin", "category": "Media", "online": true, "latency": 3.4}, ...]
```
