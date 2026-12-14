# 🎨 Frontend Architecture & Design System

Wyrmwatch frontend is built entirely with **Vanilla JavaScript (ES6 Modules)**, **HTML5 Canvas**, and a **token-driven CSS architecture**. It requires zero build tooling, zero bundlers, and zero external runtime dependencies (except for FontAwesome icons and the Google Inter web font).

---

## 1. Directory & File Organization

```text
frontend/
├── index.html            # Main Devices & Hardware Monitoring Page
├── services.html         # Self-Hosted Web Services Health Page
├── alerts.html           # Open alerts and their history
├── health.html           # Drive health, backups, DNS, certificates, VPN
├── network.html          # Tailscale map, the router, the devices on the network (NetAlertX)
├── ai.html               # OmniRoute's providers and requests, the chat (Open WebUI), the GPU and Ollama
├── music.html            # Navidrome (playing, library, albums) and Explo (discovery playlists)
├── status.html           # The public status page: no sign-in, no shell; its own css/status.css
├── security.html         # Sessions, sign-ins, CrowdSec, audit log
├── settings.html         # Every form that changes a setting, one section each, with a sidebar (admins only)
├── manifest.webmanifest  # Add to home screen: name, start page, icons (icon-*.png)
├── css/
│   ├── tokens.css        # Core design tokens: colors, spacing, typography, motion
│   ├── base.css          # CSS reset, base elements, utility classes
│   ├── layout.css        # Page shell, topbar, fleet summary strips, responsive grid
│   └── components.css    # Node cards, meters, drawers, toasts, modals, buttons
└── js/
    ├── theme-boot.js     # Applies the saved theme before first paint (classic script in <head>)
    ├── config.js         # Central constants: thresholds, hysteresis, tariff, timeouts
    ├── format.js         # String escaping, byte/speed/uptime formatting, icon mapper
    ├── api.js            # Fetch abstraction, token management, SSE stream URL builder
    ├── auth.js           # First-run admin setup overlay & sign-in / sign-out; sets the role
    ├── role.js           # admin or viewer: elements marked data-admin are hidden from viewers
    ├── account.js        # Account dialog: own username/password; Users section for admins
    ├── shell.js          # Shared topbar header, agent key copy button (Settings), SSE link state
    ├── stream.js         # Resilient EventSource client with exponential backoff
    ├── charts.js         # High-DPI Canvas sparklines & interactive power trend chart
    ├── toast.js          # Notification toasts & synthesized Web Audio API alarm chime
    ├── devices.js        # Controller for index.html (grid, drawer, alert triggers)
    ├── services-page.js  # Controller for services.html (category board, uptime strips, check-ins)
    ├── alerts-page.js    # Controller for alerts.html (lists; same-kind sets of 4+ fold into one row)
    ├── health-page.js    # Controller for health.html: starts the drive, backup and network check panels
    ├── network-page.js   # Controller for network.html: the tailnet map, the router and NetAlertX
    ├── ai-page.js        # Controller for ai.html: OmniRoute's provider map (the tailnet graph's star,
                          #   mountStar) and requests, each GPU from the stream, Ollama's loaded models
    ├── chat.js           # The chat: streams lines of JSON from POST /api/openwebui/chat; answers shown as
                          #   escaped text with only code blocks, `code` and **bold** given form
    ├── gpu.js            # A GPU's meters, figures and processes, for the node drawer and the AI page
    ├── music-page.js     # Controller for music.html; covers through the server (blob-images.js)
    ├── speed-panel.js    # Network page: Speedtest Tracker's tests, drawn as an SVG over 30 days
    ├── authelia-panel.js # Security page: Authelia's sign-ins per hour, 6 hours or day
    ├── status-page.js    # status.html: the link's token after the # goes in the X-Status-Token header
    ├── tailnet-graph.js  # The tailnet as a star: HTML boxes in a grid, SVG curves drawn over the gaps
                          #   after layout (ResizeObserver); below 700 px a list with coloured edges
    ├── settings-page.js  # Controller for settings.html: starts each section's settings module
    └── *-panel.js        # One per area (CrowdSec, Scrutiny, DNS and certificates, heartbeat, backup, ...):
                          #   a status start function for its page and a form start function for Settings
```

**No inline scripts.** The server's Content-Security-Policy allows scripts only
from these files (`script-src 'self'`), so pages must not use `<script>` blocks,
`onclick=`-style attributes or `eval`; wire events with `addEventListener`.
Inline `style=` attributes are fine. `tests/test_auth.py` checks the pages.

**Phones.** Below 560 px (`layout.css`, "Phones") the section links become a
tab bar fixed along the bottom, the top-bar buttons grow to 38 px, and section
tools wrap under their titles. The pages use `viewport-fit=cover`, so anything
fixed to an edge pads itself with `env(safe-area-inset-*)`. There is no service
worker: nothing is cached for offline use, which keeps sign-in and the live
stream simple.

**Status here, settings there.** Pages show state; every form that changes a
setting lives on `settings.html`, one `.set` section per area, linked from the
sidebar by anchor (`#crowdsec`, `#scrutiny`, ...). A page that needs one links
to it (`settings.html#dns`) rather than opening a form in place. A new
integration gets its status block on the page where it is read and its section
on Settings.

**Read-only accounts.** After sign-in `auth.js` puts the role on
`<html data-role="admin|viewer">`. Mark anything that changes a setting or shows
a secret with `data-admin` and CSS hides it from viewers; skip the request
behind it with `isAdmin()` from `role.js`. The server enforces the same rule,
so this only keeps the page tidy.

---

## 2. Design System & CSS Tokens (`tokens.css`)

All visual styling is parameterized via CSS custom properties in the `:root` scope. Altering a token in `tokens.css` instantly themes the entire application across both pages.

### Token Palette Highlights

| Category | Token | Value / Purpose |
| :--- | :--- | :--- |
| **Surfaces** | `--bg` | `#0a0a0d` (Deep canvas dark background) |
| | `--surface-1` | `#121217` (Card and panel background) |
| | `--surface-2` | `#1a1a22` (Elevated tiles, drawers, input fields) |
| **Borders** | `--border` | `rgba(255, 255, 255, 0.08)` (Subtle separation lines) |
| | `--border-strong` | `rgba(255, 255, 255, 0.16)` (Hover states & focus rings) |
| **Metric Colors** | `--m-cpu` | `#38bdf8` (Vibrant cyan for CPU load) |
| | `--m-ram` | `#a855f7` (Purple for memory utilization) |
| | `--m-disk` | `#f97316` (Orange for storage capacity and I/O) |
| | `--m-net` | `#06b6d4` (Teal for network throughput) |
| | `--m-temp` | `#fb923c` (Warm amber for temperatures) |
| | `--m-power` | `#eab308` (Electric yellow for wattage) |
| **Status Tones** | `--ok` | `#22c55e` (Normal operation / online) |
| | `--warn` | `#f59e0b` (Approaching capacity or update pending) |
| | `--crit` | `#ef4444` (Critical load or threshold trip) |

---

## 3. Core Frontend Subsystems

### 3.1 DOM Element Caching & Animation Preservation (`devices.js`)
When telemetry arrives every 5 seconds, rebuilding the entire HTML card destroys CSS transition state and disrupts smooth meter animation.
- **Hook Caching**: Cards are created once via `buildCard()`. All interactive DOM hooks marked with `data-r="..."` (e.g. `ref.cpuBar`, `ref.ramValue`, `ref.latency`) are cached in a JavaScript object lookup:
```javascript
const ref = {};
el.querySelectorAll('[data-r]').forEach((node) => { ref[node.dataset.r] = node; });
```
- **Direct Mutators**: In `updateCard()`, properties are updated directly on the existing DOM elements, preserving continuous CSS width transitions.

---

### 3.2 Alert Hysteresis Engine
To prevent notification flapping when a metric rapidly oscillates around an alert boundary (e.g., jumping between 84% and 86%), the engine implements dual-threshold **hysteresis**:

```mermaid
stateDiagram-v2
    [*] --> Normal
    Normal --> Tripped: Metric exceeds trip point (above 85%) - Chime & Red Alert
    Tripped --> Tripped: Metric hovers between 75% and 85% - Alert persists
    Tripped --> Normal: Metric drops below clear point (under 75%) - Green Recovery
```

- **Configured Thresholds (`config.js`)**:
  - `cpu`: Trip at $85\%$, Clear at $75\%$
  - `temp`: Trip at $80^\circ\text{C}$, Clear at $72^\circ\text{C}$
  - `gpuUtil`: Trip at $85\%$, Clear at $75\%$
  - `gpuTemp`: Trip at $80^\circ\text{C}$, Clear at $72^\circ\text{C}$

---

### 3.3 Web Audio API Synthesized Sci-Fi Chime (`toast.js`)
Rather than downloading external `.wav` or `.mp3` audio files, the dashboard synthesizes a sci-fi chime directly using the browser's native `AudioContext`:
- Dual-oscillator architecture:
  - **Carrier Oscillator** (`sine` wave): Sweeps from 880Hz down to 587.33Hz and 440Hz.
  - **Body Oscillator** (`triangle` wave): Drops from 440Hz to 220Hz for low-end punch.
  - **Gain Envelope**: Fast 50ms linear attack with exponential release to 0.001 over 650ms.
- **Audio Unlock Handler**: Modern browsers block unprompted audio until the user clicks on the page. `unlockAudioOnInteraction()` attaches a passive click listener to seamlessly resume the `AudioContext`.
- **Throttling**: Chimes are rate-limited to at most one chime every 20 seconds (`CHIME_THROTTLE_MS = 20000`).

---

### 3.4 High-DPI HTML5 Canvas Charting (`charts.js`)

#### 1. Real-Time Sparklines (`drawSparkline`)
- Renders an inline 40-point historical buffer on each device card.
- Computes `devicePixelRatio` scaling to guarantee crisp rendering on Retina/4K displays.
- Draws an area fill with a dynamic vertical alpha gradient followed by a smoothed stroke.

#### 2. Interactive History Charts (`createTrendChart`)
- One component draws lab power and the three fleet load charts (average CPU, memory in use, network down/up). Each takes its series, axis and readout formatters, and scale limits; a missing value breaks the line like a time gap.
- A single range selector above the charts switches all of them together between `6H`, `24H`, `7D`, and `30D`.
- Places points at their timestamps across the full window, which ends at the newest point. Where consecutive points are more than 2.5× the range's sample spacing apart (60 s for 6H, the SQL bucket size otherwise), nothing was recorded, typically because the server was down, so the line and fill break there instead of bridging the hole.
- The live tail appended between server samples is stamped with the newest report's server time, not the browser clock, so clock skew cannot open a fake gap.
- Computes horizontal watt gridlines with auto-scaling maximum peak headroom ($+12\%$).
- Implements interactive mouse tracking:
  - Draws a vertical hover crosshair on the point nearest in time to the pointer.
  - Renders a positioned tooltip box displaying the exact wattage and formatted local timestamp.

---

### 3.5 Resilient SSE Connection Client (`stream.js`)
- Subscribes to `/api/stream?ticket=<ticket>`, fetching a single-use ticket (`POST /api/stream/ticket`) before every connect; the session token never goes in a URL. A `401` for the ticket means the session ended, so the page returns to sign-in.
- Updates the topbar indicator dot (`Connecting`, `Live`, `Reconnecting`).
- Implements exponential backoff on error: starts at 2,000ms and caps at 30,000ms (`RECONNECT_MAX`) to prevent hammering the server during a restart or network outage.
