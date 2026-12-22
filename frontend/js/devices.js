/* Devices page: fleet summary, node grid, detail drawer, threshold alerts. */

import { hasPanel } from './capabilities.js';
import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { api, getJson } from './api.js';
import { toast, chime, unlockAudioOnInteraction } from './toast.js';
import { drawSparkline, createTrendChart } from './charts.js';
import { isMuted, muteBadge, muteTitle, renderMuteBar, wireMuteBar, applyMutes, onMutesChange } from './mutes.js';
import {
    OFFLINE_AFTER, TARIFF, THRESHOLDS, HISTORY_POINTS,
    effectiveRate, monthlyCost,
} from './config.js';
import {
    esc, bytes, bytesShort, speed, speedShort, uptime, uptimeShort, ago, watts, money, MIN_WATTS,
    loadTone, tempTone, latencyTone, deviceIcon,
} from './format.js';
import { forecastLine, driveRow } from './drives.js';
import { GPU_CHART, GPU_LEGEND, gpuBody, gpuVersions, refreshDetails } from './gpu.js';
import { isAdmin } from './role.js';

/* --- State -------------------------------------------------------------- */

const nodes = new Map();   // hostname -> latest device payload (+ history, alerts)
const cards = new Map();   // hostname -> { el, ref }
let order = readOrder();     // hostnames in the order the user arranged them
let dragging = null;         // the card being dragged, while a drag is in progress
let sizes = readSizes();     // hostname -> 'compact' | 'charts' | 'large'; absent means normal
let openHost = null;
let drawerCharts = [];
const nodeHistory = new Map();   // hostname -> that node's samples for the selected range
let charts = [];     // power, CPU, memory and network, all fed from `samples`
let samples = [];    // history for the selected range, oldest first
let labPower = null;   // trailing fleet-draw averages, from /api/lab-power
let range = '6h';
let diskForecasts = {};   // hostname -> mount -> forecast, from /api/disks/forecast
let drives = [];          // every drive's health, each with its node (or null)
let driveSource = '';     // 'agents' or 'scrutiny'
let hardwareWatch = {};   // hostname -> what it is watched for, from /api/inventory
let ignoredUnits = {};    // hostname -> [systemd units that do not alert], from /api/settings/ignored-units
let dozzle = { url: '', match_host: true };   // where the containers' "Logs" links go, from /api/settings/dozzle
let ctrSort = localStorage.getItem('containerSort') || 'mem';   // 'mem' | 'cpu' | 'name'
let updateCheck = null;   // the latest "check now" request: { id, by, nodes }
let checkRunning = false; // whether this tab last saw that request still running

const grid = document.getElementById('node-grid');
const empty = document.getElementById('node-empty');

function readOrder() {
    try {
        const saved = localStorage.getItem('nodeOrder');
        // Dragging replaced "pin to top"; nodes pinned before start the order.
        return JSON.parse(saved || localStorage.getItem('pinnedDevices') || '[]');
    } catch {
        return [];
    }
}

function saveOrder() {
    order = [...grid.querySelectorAll('.node')].map((el) => el.dataset.host);
    try {
        localStorage.setItem('nodeOrder', JSON.stringify(order));
        localStorage.removeItem('pinnedDevices');
    } catch {
        // Storage blocked: the arrangement lasts until the page reloads.
    }
}

function readSizes() {
    try {
        return JSON.parse(localStorage.getItem('nodeSizes') || '{}');
    } catch {
        return {};
    }
}

// The size button opens a menu of these, smallest first. "With charts" adds
// the node's CPU, memory and network history in its own column; a large card
// spans two columns and shows what the drawer would, so a node you watch
// closely needs no clicking; a compact one keeps just its meters.
const SIZES = {
    compact: { icon: 'fa-compress', label: 'Compact', hint: 'Meters only' },
    normal:  { icon: 'fa-expand', label: 'Normal', hint: 'Meters and tiles' },
    charts:  { icon: 'fa-chart-line', label: 'With charts', hint: 'Adds the history charts' },
    large:   { icon: 'fa-maximize', label: 'Large', hint: 'Two columns, everything' },
};
/** Sizes whose card draws the node's own history charts. */
const withHistory = (size) => size === 'charts' || size === 'large';

const PERCENT_CHART = { axis: (v) => `${Math.round(v)}%`, readout: (v) => `${v.toFixed(0)}%`, minPeak: 10, max: 100 };
const LOAD_CHARTS = {
    cpu: { series: [{ key: 'cpu', label: 'CPU', color: '--m-cpu' }], ...PERCENT_CHART },
    mem: { series: [{ key: 'mem', label: 'Memory', color: '--m-ram' }], ...PERCENT_CHART },
    net: {
        series: [
            { key: 'net_down', label: 'Down', color: '--m-down' },
            { key: 'net_up', label: 'Up', color: '--m-up' },
        ],
        axis: speedShort,
        readout: speed,
        minPeak: 1024,
    },
    gpu: GPU_CHART,
};

/** Charts for one node's own history, on the given canvas/tooltip pairs. */
const nodeCharts = (cpu, mem, net, gpu) => [
    createTrendChart(cpu[0], cpu[1], LOAD_CHARTS.cpu),
    createTrendChart(mem[0], mem[1], LOAD_CHARTS.mem),
    createTrendChart(net[0], net[1], LOAD_CHARTS.net),
    createTrendChart(gpu[0], gpu[1], LOAD_CHARTS.gpu),
];


// last_seen is stamped by the server's clock, so comparing it with this
// browser's clock shifted the offline window by however far the two disagreed.
// ingest() re-anchors the server-reported age to the local clock instead.
const isOnline = (device) => (Date.now() / 1000 - device.seen_at) < OFFLINE_AFTER;
// A VM's draw is either already in its host's reading or, for a cloud
// instance, not on this lab's bill, so it counts as nothing everywhere.
const nodePower = (d) => (d.is_vm ? 0 : (d.cpu_power || 0) + (d.gpu?.power || 0));
const imageUpdates = (d) => (d.docker_containers || []).filter((c) => c.update === 'available').length;
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/**
 * Average CPU, share of memory in use and total network throughput, worked
 * out exactly as the server's fleet_load() records them. VMs count here:
 * unlike power, their load is their own.
 */
function fleetLoad(list) {
    const total = (items, pick) => items.reduce((sum, item) => sum + (pick(item) || 0), 0);
    const cpus = list.filter((d) => typeof d.cpu_usage === 'number');
    const mems = list.map((d) => d.memory).filter((m) => m?.total);
    const nets = list.map((d) => d.network).filter(Boolean);
    const memUsed = total(mems, (m) => m.used);
    const memTotal = total(mems, (m) => m.total);
    return {
        cpu: cpus.length ? total(cpus, (d) => d.cpu_usage) / cpus.length : null,
        mem: mems.length ? (100 * memUsed) / memTotal : null,
        net_down: nets.length ? total(nets, (n) => n.down_speed) : null,
        net_up: nets.length ? total(nets, (n) => n.up_speed) : null,
        memUsed,
        memTotal,
    };
}

/* --- Node card ---------------------------------------------------------- */

const CARD_TEMPLATE = `
    <div class="node__head">
        <span class="node__icon"><i class="fa-solid" data-r="icon"></i></span>
        <div class="node__id">
            <div class="node__name" data-r="name"></div>
            <div class="node__addr"><span data-r="ip"></span><span class="node__latency" data-r="latency"></span></div>
        </div>
        <div class="node__actions">
            <span class="status" data-r="status" data-state="offline">
                <i class="status__dot"></i><span data-r="statusText">Offline</span>
            </span>
            <button class="icon-btn" data-r="size"><i class="fa-solid"></i></button>
            <button class="icon-btn node__grip" data-r="grip"
                    title="Drag to move, Esc to cancel. Use arrows, Home or End to reorder." aria-label="Move card">
                <i class="fa-solid fa-grip-vertical"></i>
            </button>
        </div>
    </div>

    <div class="node__meta"><i class="fa-solid fa-layer-group"></i><span data-r="meta"></span></div>

    <div class="node__badges">
        <span class="badge badge--muted" data-r="muted" hidden>
            <i class="fa-solid fa-bell-slash"></i><span data-r="mutedText"></span>
        </span>
        <span class="badge" data-r="updates" hidden>
            <i class="fa-solid fa-circle-arrow-up"></i><span data-r="updatesCount"></span>
        </span>
        <span class="badge badge--reboot" data-r="reboot" hidden>
            <i class="fa-solid fa-rotate-right"></i><span>Restart</span>
        </span>
    </div>

    <div class="node__metrics">
        <div class="metric" data-metric="cpu" data-r="cpuMetric">
            <div class="metric__head">
                <span class="metric__label"><i class="fa-solid fa-microchip"></i>CPU</span>
                <canvas class="metric__spark" data-r="cpuSpark"></canvas>
                <span class="metric__value" data-r="cpuValue">—</span>
            </div>
            <div class="meter"><i class="meter__fill" data-r="cpuBar"></i></div>
        </div>
        <div class="metric" data-metric="ram" data-r="ramMetric">
            <div class="metric__head">
                <span class="metric__label"><i class="fa-solid fa-memory"></i>Memory</span>
                <span class="metric__note" data-r="ramNote"></span>
                <span class="metric__value" data-r="ramValue">—</span>
            </div>
            <div class="meter"><i class="meter__fill" data-r="ramBar"></i></div>
        </div>
        <div class="metric" data-metric="disk" data-r="diskMetric" hidden>
            <div class="metric__head">
                <span class="metric__label"><i class="fa-solid fa-hard-drive"></i>Disk</span>
                <span class="metric__note" data-r="diskNote"></span>
                <span class="metric__value" data-r="diskValue">—</span>
            </div>
            <div class="meter"><i class="meter__fill" data-r="diskBar"></i></div>
        </div>
    </div>

    <div class="node__tiles">
        <div class="tile" data-r="tempTile">
            <span class="tile__label">Temp</span><span class="tile__value" data-r="tempValue">—</span>
        </div>
        <div class="tile" data-tone="power">
            <span class="tile__label">Power</span><span class="tile__value" data-r="powerValue">—</span>
        </div>
        <div class="tile">
            <span class="tile__label">Uptime</span><span class="tile__value" data-r="uptimeValue">—</span>
        </div>
        <div class="tile">
            <span class="tile__label">Down</span><span class="tile__value" data-r="netValue">—</span>
        </div>
    </div>

    <div class="node__foot">
        <div class="node__chips" data-r="chips"></div>
        <span class="node__more">Details <i class="fa-solid fa-arrow-right"></i></span>
    </div>

    <div class="node__extra" data-r="extra">
        <div class="node__history">
            <div class="mini">
                <div class="mini__label">CPU</div>
                <div class="trend__body mini__body">
                    <canvas class="trend__canvas" data-r="histCpu"></canvas><div class="trend__tip" data-r="histCpuTip"></div>
                </div>
            </div>
            <div class="mini">
                <div class="mini__label">Memory</div>
                <div class="trend__body mini__body">
                    <canvas class="trend__canvas" data-r="histMem"></canvas><div class="trend__tip" data-r="histMemTip"></div>
                </div>
            </div>
            <div class="mini">
                <div class="mini__label">Network <span class="legend__item"><i style="background: var(--m-down)"></i>Down</span><span class="legend__item"><i style="background: var(--m-up)"></i>Up</span></div>
                <div class="trend__body mini__body">
                    <canvas class="trend__canvas" data-r="histNet"></canvas><div class="trend__tip" data-r="histNetTip"></div>
                </div>
            </div>
            <div class="mini" data-r="histGpuBox" hidden>
                <div class="mini__label">GPU ${GPU_LEGEND}</div>
                <div class="trend__body mini__body">
                    <canvas class="trend__canvas" data-r="histGpu"></canvas><div class="trend__tip" data-r="histGpuTip"></div>
                </div>
            </div>
            <div class="node__network" data-r="network"></div>
        </div>
        <div class="node__details" data-r="details"></div>
    </div>`;

function buildCard(device) {
    const el = document.createElement('article');
    el.className = 'node';
    el.tabIndex = 0;
    el.setAttribute('role', 'button');
    el.dataset.host = device.hostname;
    el.innerHTML = CARD_TEMPLATE;

    // Cache every hook once; updates then touch nodes directly instead of
    // rebuilding the card, which is what kept the meters from animating.
    const ref = {};
    el.querySelectorAll('[data-r]').forEach((node) => { ref[node.dataset.r] = node; });

    ref.icon.classList.add(deviceIcon(device.hostname));
    ref.name.textContent = device.hostname;
    ref.name.title = device.hostname;
    ref.grip.setAttribute('aria-label', `Move ${device.hostname}. Use arrows, Home or End to reorder.`);
    el.setAttribute('aria-haspopup', 'dialog');
    el.setAttribute('aria-controls', 'drawer');

    ref.grip.addEventListener('pointerdown', (event) => startDrag(event, el));
    ref.grip.addEventListener('click', (event) => event.stopPropagation());
    ref.grip.addEventListener('keydown', (event) => nudgeCard(event, el));
    ref.size.addEventListener('click', (event) => {
        event.stopPropagation();
        openSizeMenu(device.hostname, ref.size);
    });
    ref.size.addEventListener('keydown', (event) => event.stopPropagation());
    // A large card already shows the drawer's content; reading or hovering
    // its charts should not open the drawer on top of it.
    ref.extra.addEventListener('click', (event) => event.stopPropagation());

    el.addEventListener('click', () => openDrawer(device.hostname));
    el.addEventListener('keydown', (event) => {
        // Enter on the pin or size button bubbles up here too.
        if (event.target !== el) return;
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            openDrawer(device.hostname);
        }
    });

    const entry = { el, ref, chipKey: '' };
    cards.set(device.hostname, entry);
    grid.appendChild(el);
    cardSizer.observe(el);
    return entry;
}

function updateCard(device) {
    const entry = cards.get(device.hostname) || buildCard(device);
    const { el, ref } = entry;
    const online = isOnline(device);

    el.dataset.state = online ? 'online' : 'offline';

    const size = sizes[device.hostname] || 'normal';
    el.dataset.size = size;
    ref.size.firstElementChild.className = `fa-solid ${SIZES[size].icon}`;
    ref.size.title = `Card size: ${SIZES[size].label}`;
    ref.size.setAttribute('aria-label', ref.size.title);
    ref.size.setAttribute('aria-haspopup', 'menu');

    ref.status.dataset.state = online ? 'online' : 'offline';
    ref.statusText.textContent = online ? 'Online' : 'Offline';

    const muted = muteBadge(device.hostname);
    ref.muted.hidden = !muted;
    ref.mutedText.textContent = muted;
    ref.muted.title = muted ? muteTitle(device.hostname) : '';

    ref.ip.textContent = device.ip || 'Unknown address';
    if (device.latency !== undefined && device.latency !== null && online) {
        ref.latency.textContent = ` · ${device.latency.toFixed(0)} ms`;
        ref.latency.dataset.tone = latencyTone(device.latency);
    } else if (!online && device.seen_at) {
        ref.latency.textContent = ` · last seen ${ago(Date.now() / 1000 - device.seen_at)}`;
        ref.latency.removeAttribute('data-tone');
    } else {
        ref.latency.textContent = '';
        ref.latency.removeAttribute('data-tone');
    }

    ref.ip.parentElement.title = ref.ip.parentElement.textContent;
    const cores = device.cpu_cores
        ? ` · ${device.cpu_cores.physical}P / ${device.cpu_cores.logical}L` : '';
    ref.meta.textContent = `${device.os_info || 'Unknown OS'} · ${device.cpu_model || 'Unknown CPU'}${cores}`;
    ref.meta.title = ref.meta.textContent;

    const cpu = device.cpu_usage ?? 0;
    ref.cpuValue.textContent = `${cpu.toFixed(0)}%`;
    ref.cpuBar.style.width = `${Math.min(100, cpu)}%`;
    setTone(ref.cpuMetric, 'load', loadTone(cpu));

    const ram = device.memory ? (device.memory.used / device.memory.total) * 100 : 0;
    ref.ramValue.textContent = `${ram.toFixed(0)}%`;
    ref.ramBar.style.width = `${Math.min(100, ram)}%`;
    ref.ramNote.textContent = device.memory
        ? `${bytesShort(device.memory.used)} / ${bytesShort(device.memory.total)}` : '';
    setTone(ref.ramMetric, 'load', loadTone(ram));

    const temp = device.temp;
    ref.tempValue.textContent = (temp === undefined || temp === null) ? '—' : `${temp.toFixed(0)}°C`;
    setTone(ref.tempTile, 'tone', tempTone(temp));

    const power = nodePower(device);
    ref.powerValue.textContent = watts(power);
    // The tile fits six characters; the full figure is in the drawer and tooltip.
    ref.uptimeValue.textContent = uptimeShort(device.uptime);
    ref.uptimeValue.title = uptime(device.uptime);
    ref.netValue.textContent = device.network ? speedShort(device.network.down_speed) : '—';

    const packages = device.pending_updates || 0;
    const images = imageUpdates(device);
    ref.updates.hidden = !(packages + images);
    ref.updatesCount.textContent = packages + images;
    ref.updates.title = [
        packages && plural(packages, 'OS package update'),
        images && plural(images, 'container image update'),
    ].filter(Boolean).join(', ');

    const reboot = device.reboot_required;
    ref.reboot.hidden = !reboot;
    if (reboot) ref.reboot.title = rebootText(reboot);

    // Chips describe what the drawer holds; only rebuild when that changes.
    const chips = [];
    // First, so the chip row's fade-out never hides it.
    if (device.is_vm) chips.push(['vm', 'fa-cloud', 'VM']);
    if (device.gpu) chips.push(['gpu', 'fa-microchip', 'GPU']);
    const diskCount = device.disks?.length || (device.disk ? 1 : 0);
    if (diskCount) chips.push(['disk', 'fa-hard-drive', `${diskCount} disk${diskCount > 1 ? 's' : ''}`]);
    if (device.docker_containers?.length) {
        const running = device.docker_containers.filter((c) => c.state?.toLowerCase() === 'running').length;
        chips.push(['docker', 'fa-cube', `${running}/${device.docker_containers.length}`]);
    }
    if (device.vpns?.tailscale) chips.push(['vpn', 'fa-circle-nodes', 'Tailscale']);
    if (device.vpns?.openvpn) chips.push(['vpn', 'fa-lock', 'OpenVPN']);

    const chipKey = chips.map((c) => c.join()).join('|');
    if (chipKey !== entry.chipKey) {
        entry.chipKey = chipKey;
        ref.chips.innerHTML = chips
            .map(([kind, icon, label]) =>
                `<span class="chip" data-kind="${kind}"><i class="fa-solid ${icon}"></i>${esc(label)}</span>`)
            .join('');
    }

    const disk = urgentDisk(device);
    ref.diskMetric.hidden = !disk;
    if (disk) {
        ref.diskValue.textContent = `${disk.percent.toFixed(0)}%`;
        ref.diskBar.style.width = `${Math.min(100, disk.percent)}%`;
        ref.diskNote.textContent = `${disk.mount} · ${bytesShort(disk.used)} / ${bytesShort(disk.total)}`;
        ref.diskNote.title = `Disk nearest its alert threshold: ${ref.diskNote.textContent}`;
        setTone(ref.diskMetric, 'load', diskTone(disk.percent, diskTrip(device.hostname, disk.mount)));
    }

    if (size === 'large') {
        const network = networkSection(device);
        if (entry.networkHtml !== network) {
            ref.network.innerHTML = network;
            entry.networkHtml = network;
        }
        const html = [storageAndHealth(device), gpuSection(device),
            device.docker_containers?.length ? containersSection(device) : ''].join('');
        // Rebuilt only when something shown changed, so a hover tooltip on a
        // container is not wiped every few seconds.
        // Nor while a disk's alert dropdown in it has focus, which would close it.
        if (html !== entry.detailsHtml && !ref.details.querySelector(':focus:not(.gpu-procs), .gpu-procs:active')) {
            refreshDetails(ref.details, html);
            entry.detailsHtml = html;
        }
    }

    el.classList.toggle('is-alerting', online && hasAlert(device));

    if (device.cpuHistory?.length > 1) {
        requestAnimationFrame(() => drawSparkline(ref.cpuSpark, device.cpuHistory, '--m-cpu'));
    }
}

/** The size menu under a card's size button; one open at a time. */
let sizeMenu = null;

function closeSizeMenu(focusButton = false) {
    if (!sizeMenu) return;
    const { menu, button } = sizeMenu;
    sizeMenu = null;
    menu.remove();
    button.setAttribute('aria-expanded', 'false');
    if (focusButton) button.focus();
}

function openSizeMenu(hostname, button) {
    const again = sizeMenu?.button === button;
    closeSizeMenu();
    if (again) return;
    const current = sizes[hostname] || 'normal';
    const menu = document.createElement('div');
    menu.className = 'size-menu';
    menu.setAttribute('role', 'menu');
    menu.innerHTML = Object.entries(SIZES).map(([key, s]) => `
        <button type="button" role="menuitemradio" aria-checked="${key === current}" data-size="${key}">
            <i class="fa-solid ${s.icon}"></i><span><b>${s.label}</b><small>${s.hint}</small></span>
        </button>`).join('');
    menu.addEventListener('click', (event) => {
        event.stopPropagation();
        const choice = event.target.closest('button[data-size]');
        if (!choice) return;
        closeSizeMenu(true);
        resizeCard(hostname, choice.dataset.size);
    });
    menu.addEventListener('keydown', (event) => {
        event.stopPropagation();
        const items = [...menu.querySelectorAll('button')];
        const at = items.indexOf(document.activeElement);
        if (event.key === 'Escape') closeSizeMenu(true);
        else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            items[(at + (event.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus();
        }
    });
    // Fixed to the window, so the card's overflow cannot clip it.
    const box = button.getBoundingClientRect();
    menu.style.top = `${box.bottom + 6}px`;
    menu.style.right = `${Math.max(8, window.innerWidth - box.right)}px`;
    document.body.append(menu);
    button.setAttribute('aria-expanded', 'true');
    sizeMenu = { menu, button };
    (menu.querySelector('[aria-checked="true"]') || menu.querySelector('button')).focus();
}

document.addEventListener('click', () => closeSizeMenu());
window.addEventListener('resize', () => closeSizeMenu());
window.addEventListener('scroll', () => closeSizeMenu(), { passive: true });

function resizeCard(hostname, next) {
    if ((sizes[hostname] || 'normal') === next) return;
    if (next === 'normal') delete sizes[hostname];
    else sizes[hostname] = next;
    localStorage.setItem('nodeSizes', JSON.stringify(sizes));

    const entry = cards.get(hostname);
    entry.detailsHtml = '';
    updateCard(nodes.get(hostname));
    if (withHistory(next)) {
        // After layout, so the charts measure the card's new width.
        requestAnimationFrame(() => showNodeHistory(hostname));
    }
    // The sparkline canvas changes width with the card.
    const device = nodes.get(hostname);
    if (device.cpuHistory?.length > 1) drawSparkline(entry.ref.cpuSpark, device.cpuHistory, '--m-cpu');
}

/* --- Board layout: packing and drag to rearrange ------------------------- */

// The grid's rows are this many pixels tall (layout.css); each card spans
// as many as its height needs, so short cards stack beside a tall large one
// instead of leaving a hole under themselves.
const ROW_UNIT = 4;

const cardSizer = new ResizeObserver((entries) => {
    for (const { target } of entries) {
        const gap = parseFloat(getComputedStyle(target).marginBottom) || 0;
        target.style.gridRowEnd = `span ${Math.ceil((target.offsetHeight + gap) / ROW_UNIT)}`;
    }
});

// Keep the packed grid still under the pointer. Commit only on a valid drop.
function startDrag(event, el) {
    if (dragging || !event.isPrimary || event.button !== 0) return;
    event.preventDefault();
    const grip = event.currentTarget;
    const id = event.pointerId;
    const bar = document.querySelector('.topbar');
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const preview = document.createElement('div');
    preview.className = 'drag-preview';
    preview.setAttribute('aria-hidden', 'true');
    const originX = event.clientX, originY = event.clientY;
    let x = originX, y = originY, frame, target, before, active = false;
    dragging = { el, cancel: () => finish(false) };
    grip.setPointerCapture(id);

    function indicate(next, first, vertical) {
        if (target !== next) target?.removeAttribute('data-drop');
        target = next;
        before = first;
        const side = vertical ? (first ? 'top' : 'bottom') : (first ? 'left' : 'right');
        if (target && target.dataset.drop !== side) target.dataset.drop = side;
        const label = target ? `${first ? 'Before' : 'After'} ${target.dataset.host}` : 'Move device';
        const text = `${el.dataset.host} · ${label}`;
        if (text !== preview.textContent) preview.textContent = text;
    }

    function locate() {
        const bounds = grid.getBoundingClientRect();
        const top = bar.getBoundingClientRect().bottom;
        if (x < bounds.left - 12 || x > bounds.right + 12 || y < Math.max(top, bounds.top - 12)
            || y > bounds.bottom || y > innerHeight || el.hidden) {
            indicate(null);
            return;
        }
        // Include gutters and empty space under short cards in the hit area.
        let closest, rect, distance = Infinity;
        for (const card of grid.querySelectorAll('.node:not([hidden])')) {
            const box = card.getBoundingClientRect();
            const dx = Math.max(box.left - x, 0, x - box.right);
            const dy = Math.max(box.top - y, 0, y - box.bottom);
            const score = dx * dx + dy * dy;
            if (score < distance) {
                closest = card;
                rect = box;
                distance = score;
            }
        }
        if (!closest || closest === el) return indicate(null);
        const vertical = rect.width >= bounds.width - 1 || y < rect.top || y > rect.bottom;
        // In the centre, take the target's position even when moving backwards.
        const fraction = vertical ? (y - rect.top) / rect.height : (x - rect.left) / rect.width;
        const first = Math.abs(fraction - 0.5) < 0.1
            ? Boolean(closest.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)
            : fraction < 0.5;
        indicate(closest, first, vertical);
    }

    function update() {
        if (el.hidden || !el.isConnected) return finish(false);
        const edge = 80;
        const top = bar.offsetHeight;
        const delta = Math.max(-1, Math.min(1,
            Math.min(0, y - top - edge) / edge + Math.max(0, y - innerHeight + edge) / edge));
        if (delta) window.scrollBy(0, Math.sign(delta) * Math.ceil(18 * delta * delta));
        locate();
        const left = Math.min(x + 14, innerWidth - preview.offsetWidth - 8);
        preview.style.transform = `translate3d(${Math.max(8, left)}px, ${y < 64 ? y + 16 : y - 52}px, 0)`;
        frame = requestAnimationFrame(update);
    }

    function finish(commit) {
        controller.abort();
        cancelAnimationFrame(frame);
        if (grip.hasPointerCapture(id)) grip.releasePointerCapture(id);
        dragging = null;
        preview.remove();
        el.classList.remove('is-dragging');
        document.body.classList.remove('is-arranging');
        target?.removeAttribute('data-drop');
        if (active && commit && target?.parentElement === grid && !target.hidden && !el.hidden) {
            placeCard(el, target, before);
        }
    }

    grip.addEventListener('pointermove', (e) => {
        if (e.pointerId !== id) return;
        x = e.clientX;
        y = e.clientY;
        if (active || Math.hypot(x - originX, y - originY) < 6) return;
        active = true;
        el.classList.add('is-dragging');
        document.body.classList.add('is-arranging');
        document.body.append(preview);
        update();
    }, options);
    grip.addEventListener('pointerup', (e) => {
        if (e.pointerId !== id) return;
        x = e.clientX;
        y = e.clientY;
        if (active) locate();
        finish(true);
    }, options);
    for (const type of ['pointercancel', 'lostpointercapture']) {
        grip.addEventListener(type, (e) => { if (e.pointerId === id) finish(false); }, options);
    }
    window.addEventListener('blur', dragging.cancel, options);
    window.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') finish(false);
    }, options);
}

function placeCard(el, target, before) {
    const reference = before ? target : target.nextSibling;
    if (reference === el || reference === el.nextSibling) return;
    grid.insertBefore(el, reference);
    saveOrder();
    const visible = [...grid.querySelectorAll('.node:not([hidden])')];
    document.getElementById('move-status').textContent =
        `${el.dataset.host} moved to position ${visible.indexOf(el) + 1} of ${visible.length}`;
}

function nudgeCard(event, el) {
    if (dragging) return;
    const back = ['ArrowLeft', 'ArrowUp', 'Home'].includes(event.key);
    if (!back && !['ArrowRight', 'ArrowDown', 'End'].includes(event.key)) return;
    event.preventDefault();
    const visible = [...grid.querySelectorAll('.node:not([hidden])')];
    const index = visible.indexOf(el);
    const destination = event.key === 'Home' ? 0 : event.key === 'End' ? visible.length - 1
        : index + (back ? -1 : 1);
    if (!visible[destination] || destination === index) return;
    placeCard(el, visible[destination], back);
    event.currentTarget.focus({ preventScroll: true });
    event.currentTarget.scrollIntoView({ block: 'nearest' });
}

/** Disks as reported, falling back to the single "disk" older agents send. */
function diskList(device) {
    if (device.disks?.length) return device.disks;
    if (!device.disk) return [];
    return [{ mount: '/', device: '', used: device.disk.used, total: device.disk.total,
              percent: (device.disk.used / device.disk.total) * 100 }];
}


/** Set a data attribute only when it changes, and remove it when empty. */
function setTone(el, attribute, value) {
    if (value) el.setAttribute(`data-${attribute}`, value);
    else el.removeAttribute(`data-${attribute}`);
}

/**
 * The user's arrangement first; nodes never placed by hand follow, online
 * before offline, then by name. Safe to call on every tick: it compares
 * against the current DOM order and only moves nodes when it changed.
 */
function reorder() {
    if (dragging) return;   // the pointer owns the order mid-drag
    const rank = new Map(order.map((host, i) => [host, i]));
    const desired = [...nodes.values()]
        .sort((a, b) => {
            const ra = rank.get(a.hostname) ?? Infinity;
            const rb = rank.get(b.hostname) ?? Infinity;
            if (ra !== rb) return ra < rb ? -1 : 1;
            const live = Number(isOnline(b)) - Number(isOnline(a));
            if (live) return live;
            return a.hostname.localeCompare(b.hostname);
        })
        .map((device) => device.hostname);

    const current = [...grid.querySelectorAll('.node')].map((el) => el.dataset.host);
    if (current.length === desired.length && current.every((h, i) => h === desired[i])) return;

    desired.forEach((hostname) => {
        const entry = cards.get(hostname);
        if (entry) grid.appendChild(entry.el);
    });
}

/* --- Alerts (dual threshold, so a metric on the line cannot flap) -------- */

function hasAlert(device) {
    return Object.values(device.alerts || {}).some(Boolean);
}

function evaluateAlerts(device) {
    const previous = device.alerts || {};
    const alerts = { ...previous };
    const tripped = [];
    const cleared = [];

    const check = (key, value, unit = '', limits = THRESHOLDS[key]) => {
        if (value === undefined || value === null) {
            alerts[key] = false;
            return;
        }
        const { trip, clear, label } = limits;
        if (!alerts[key] && value > trip) {
            alerts[key] = true;
            tripped.push(`${label} critical at ${value.toFixed(0)}${unit}`);
        } else if (alerts[key] && value < clear) {
            alerts[key] = false;
            cleared.push(`${label} back to ${value.toFixed(0)}${unit}`);
        }
    };

    check('cpu', device.cpu_usage, '%');
    check('ram', device.memory?.total ? (device.memory.used / device.memory.total) * 100 : null, '%');
    check('temp', device.temp, '°C');
    check('gpuUtil', device.gpu?.utilization, '%');
    check('gpuTemp', device.gpu?.temp, '°C');

    // Every disk against its own threshold. A disk switched off, or no longer
    // reported, has its alert cleared.
    const diskKeys = new Set();
    diskList(device).forEach((disk) => {
        const key = `disk:${disk.mount}`;
        const trip = diskTrip(device.hostname, disk.mount);
        diskKeys.add(key);
        if (trip === null) alerts[key] = false;
        else check(key, disk.percent, '%', { trip, clear: trip - 5, label: `Disk ${disk.mount}` });
    });
    Object.keys(alerts)
        .filter((key) => key.startsWith('disk:') && !diskKeys.has(key))
        .forEach((key) => { alerts[key] = false; });

    device.alerts = alerts;

    // A muted node is being worked on: the card still shows it, quietly.
    if (isMuted(device.hostname)) return;
    if (tripped.length) chime();
    tripped.forEach((message) => toast(message, { host: device.hostname, tone: 'crit' }));
    cleared.forEach((message) => toast(message, { host: device.hostname, tone: 'ok' }));
}

/* --- Per-disk alert thresholds ------------------------------------------ */

// hostname -> mount -> percent or 'off', kept on the server so every browser
// (and later the server's own alerts) uses the same settings.
let diskAlerts = {};
const DISK_CHOICES = [null, 80, 95, 98, 'off'];   // null is the default

/** The percent this disk alerts at, or null when its alert is off. */
function diskTrip(hostname, mount) {
    const set = diskAlerts[hostname]?.[mount];
    if (set === 'off') return null;
    return typeof set === 'number' ? set : THRESHOLDS.disk.trip;
}

/** Meter tone against the disk's own threshold: amber from 15 points short. */
function diskTone(percent, trip) {
    if (trip === null) return '';
    if (percent >= trip) return 'crit';
    return percent >= trip - 15 ? 'warn' : '';
}

/** The disk nearest its threshold, or the fullest when every alert is off. */
function urgentDisk(device) {
    const disks = diskList(device);
    const watched = disks.filter((d) => diskTrip(device.hostname, d.mount) !== null);
    const score = (d) => d.percent / (diskTrip(device.hostname, d.mount) ?? 100);
    return (watched.length ? watched : disks).reduce((top, d) => (!top || score(d) > score(top) ? d : top), null);
}

function diskAlertSelect(hostname, mount) {
    const set = diskAlerts[hostname]?.[mount] ?? null;
    const choices = DISK_CHOICES.includes(set) ? DISK_CHOICES : [...DISK_CHOICES, set];
    const options = choices.map((value) => {
        const label = value === null ? `${THRESHOLDS.disk.trip}% (default)` : value === 'off' ? 'Off' : `${value}%`;
        return `<option value="${value ?? ''}"${value === set ? ' selected' : ''}>${label}</option>`;
    }).join('');
    return `
        <label class="disk__alert" data-admin title="Alert when this disk is fuller than this">
            Alert at
            <select data-disk-alert data-host="${esc(hostname)}" data-mount="${esc(mount)}">${options}</select>
        </label>`;
}

function applyDiskAlerts(map) {
    diskAlerts = map || {};
    // Re-check now, so switching a disk off clears its alert straight away.
    // Offline nodes only hold stale figures, which must not raise alerts.
    nodes.forEach((device) => {
        if (isOnline(device)) evaluateAlerts(device);
        updateCard(device);
    });
    updateFleet();
    renderDrawer();
}

async function loadDiskAlerts() {
    try {
        applyDiskAlerts(await getJson('/api/settings/disk-alerts'));
    } catch (err) {
        console.error('Disk alert settings request failed:', err);
    }
}

async function saveDiskAlert(select) {
    const { host, mount } = select.dataset;
    const trip = select.value === '' ? null : select.value === 'off' ? 'off' : Number(select.value);
    select.blur();   // lets the section refresh again
    try {
        const response = await api('/api/settings/disk-alerts', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ hostname: host, mount, trip }),
        });
        if (!response.ok) {
            // A server not restarted since the update has no such endpoint:
            // the request falls through to the static files, which answer
            // 405 to a PUT. The page itself is new, so this is easy to hit.
            throw new Error(response.status === 404 || response.status === 405
                ? 'the dashboard server is running older code. Restart it: sudo systemctl restart wyrmwatch'
                : `the server answered ${response.status}`);
        }
        applyDiskAlerts(await response.json());
    } catch (err) {
        console.error('Saving the disk alert failed:', err);
        toast(`Could not save the disk alert: ${err.message}`, { host, tone: 'crit' });
    }
}

/* --- Fleet summary ------------------------------------------------------ */

let serverAlerts = [];   // active alerts raised by the server, sent on the stream

async function loadLabPower() {
    try {
        labPower = await getJson('/api/lab-power');
    } catch (err) {
        // A server restarted before this update has no such endpoint. The
        // snapshot figure still stands; the average just stays blank.
        console.error('Lab power average request failed:', err);
    }
}

let receivedNodes = false;
let receivedAlerts = false;
const search = document.getElementById('device-search');
const filter = document.getElementById('device-filter');

function filterDevices() {
    const query = search.value.trim().toLowerCase();
    let visible = 0;
    cards.forEach(({ el }, host) => {
        const ip = nodes.get(host)?.ip || '';
        el.hidden = !(host.toLowerCase().includes(query) || ip.toLowerCase().includes(query))
            || (filter.value !== 'all' && el.dataset.state !== filter.value);
        if (!el.hidden) visible++;
    });
    document.getElementById('device-count').textContent = visible === cards.size
        ? String(visible) : `${visible} of ${cards.size}`;
    document.getElementById('device-none').hidden = visible > 0 || !cards.size;
}

search.addEventListener('input', filterDevices);
filter.addEventListener('change', filterDevices);

function updateFleet() {
    if (!receivedNodes) return;
    filterDevices();
    const all = [...nodes.values()];
    const live = all.filter(isOnline);
    const power = live.reduce((sum, d) => sum + nodePower(d), 0);
    const drawing = live.filter((d) => !d.is_vm).length;
    const vms = live.length - drawing;
    const packages = live.reduce((sum, d) => sum + (d.pending_updates || 0), 0);
    const images = live.reduce((sum, d) => sum + imageUpdates(d), 0);

    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = value;
    };
    const tone = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.dataset.tone = value;
    };

    set('stat-nodes', `${live.length}<small> / ${all.length}</small>`);
    set('stat-nodes-foot', all.length - live.length
        ? `${all.length - live.length} offline` : all.length ? 'All reporting' : 'No agents connected');
    tone('stat-nodes-card', all.length && live.length === all.length ? 'ok' : '');

    // The server's alerts, the ones that reach your phone: they include
    // offline nodes and down services, which cards alone cannot show.
    if (receivedAlerts) {
        document.getElementById('stat-alerts-card').title = serverAlerts.map((a) => a.title).join('\n');
        set('stat-alerts', String(serverAlerts.length));
        set('stat-alerts-foot', serverAlerts.length
            ? esc(serverAlerts[0].title) + (serverAlerts.length > 1 ? ` and ${serverAlerts.length - 1} more` : '')
            : 'All clear');
        tone('stat-alerts-card', !serverAlerts.length ? ''
            : serverAlerts.some((a) => a.severity === 'crit') ? 'crit' : 'warn');
    }

    set('stat-power', `${power.toFixed(0)}<small> W</small>`);
    set('stat-power-foot', `${drawing} node${drawing === 1 ? '' : 's'} drawing`
        + (vms ? ` · ${vms} VM${vms === 1 ? '' : 's'} excluded` : ''));

    // All three estimates use the same tariff and 30-day billing period.
    const peakMonth = TARIFF.peakMonths.includes(new Date().getMonth() + 1);
    const rate = `$${effectiveRate().toFixed(2)}/kWh ${peakMonth ? 'peak/off-peak blend' : 'off-peak'}`;
    const month = labPower?.avg_30d;
    const day = labPower?.avg_24h;
    const basis = month != null ? '30d avg' : day != null ? '24h avg' : 'current';
    const estimate = month ?? day ?? (drawing ? power : null);
    const projected = (watts) => watts == null ? '—' : `${money(monthlyCost(watts))}/mo`;
    set('stat-cost', estimate == null ? '—' : `${money(monthlyCost(estimate))} <small>${basis}</small>`);
    document.getElementById('stat-cost').title = estimate == null ? 'Waiting for power readings'
        : `Estimated monthly cost at ${estimate.toFixed(1)} W (${basis})`;
    set('stat-cost-now', projected(drawing ? power : null));
    set('stat-cost-foot', projected(day));
    set('stat-cost-avg', estimate == null ? rate : `${rate} · Monthly estimate based on ${basis}`
        + (month != null && labPower.samples_30d ? ` · ${labPower.samples_30d} readings` : ''));

    const load = fleetLoad(live);
    const pct = (value) => (value === null ? '—' : `${value.toFixed(0)}<small>%</small>`);
    set('load-cpu', pct(load.cpu));
    set('load-cpu-sub', `Average across ${live.length} online node${live.length === 1 ? '' : 's'}`);
    set('load-mem', pct(load.mem));
    set('load-mem-sub', load.mem === null ? 'In use across online nodes'
        : `${bytes(load.memUsed)} of ${bytes(load.memTotal)} in use`);
    set('load-down', load.net_down === null ? '—' : speed(load.net_down));
    set('load-up', load.net_up === null ? '—' : speed(load.net_up));

    set('stat-updates', live.length ? String(packages + images) : '—');
    set('stat-updates-foot', packages + images
        ? [packages && plural(packages, 'package'), images && plural(images, 'image')].filter(Boolean).join(' · ')
        : live.length ? 'Everything current' : 'No online nodes');
    tone('stat-updates-card', packages + images ? 'warn' : '');
    renderUpdateCheck(packages, images);

    empty.hidden = all.length > 0;
}

/* --- "Check for updates now" ---------------------------------------------- */

const CHECK_GIVE_UP = 15 * 60;    // seconds: a node not done by then did not answer
const CHECK_SHOWN_FOR = 3600;     // the result line stays this long

/** Where the latest request stands, from what each node it went to reports. */
function updateCheckProgress() {
    if (!updateCheck?.id) return null;
    // The id is the server's clock; agents' and browsers' are close enough here.
    const age = Math.max(0, Date.now() / 1000 - updateCheck.id);
    const asked = updateCheck.nodes.map((host) => nodes.get(host)).filter(Boolean);
    const done = [], old = [], offline = [], waiting = [];
    asked.forEach((d) => {
        if (d.update_check?.done === updateCheck.id) done.push(d);
        else if (!d.update_check) old.push(d);   // an agent from before this feature
        else if (!isOnline(d)) offline.push(d);
        else waiting.push(d);
    });
    return { age, done, old, offline, waiting, running: waiting.length > 0 && age < CHECK_GIVE_UP };
}

function renderUpdateCheck(packages, images) {
    const button = document.getElementById('updates-check');
    const note = document.getElementById('updates-check-note');
    if (!button || !note) return;
    const p = updateCheckProgress();
    button.disabled = Boolean(p?.running);
    button.classList.toggle('is-busy', Boolean(p?.running));
    // The first line says where it stands; one line each names the machines
    // that need something (all of them in the tooltip if the list is long).
    const lines = [];
    const named = (label, list, tone) => {
        if (!list.length) return;
        const hosts = list.map((d) => d.hostname);
        const shown = hosts.length > 3 ? `${hosts.slice(0, 3).join(', ')} +${hosts.length - 3} more` : hosts.join(', ');
        lines.push({ text: `${label}: ${shown}`, title: hosts.join(', '), tone });
    };
    if (p?.running) {
        const counted = p.done.length + p.waiting.length;
        lines.push({ text: `Checking… ${p.done.length} of ${plural(counted, 'machine')} done` });
        named('Waiting for', p.waiting);
    } else if (p && p.age < CHECK_SHOWN_FOR) {
        lines.push({ text: p.done.length ? `Checked ${ago(p.age)}` : 'No machine could check' });
        named(p.old.length === 1 ? 'Agent to update' : 'Agents to update', p.old, 'warn');
        named("Didn't answer", p.waiting, 'warn');
        named('Offline', p.offline);
    }
    note.innerHTML = lines.map((line) => `<span class="stat__check-line"${line.tone ? ` data-tone="${line.tone}"` : ''}
        ${line.title ? ` title="${esc(line.title)}"` : ''}>${esc(line.text)}</span>`).join('');
    note.title = p?.old.length
        ? 'Update an agent with sudo ./scripts/update.sh on Linux, or git pull and install-agent.ps1 on Windows' : '';
    // Tell the person who is watching once it is over.
    if (checkRunning && p && !p.running) {
        toast(packages + images
            ? `Update check done: ${[packages && plural(packages, 'package'), images && plural(images, 'image')].filter(Boolean).join(' and ')} to update`
            : 'Update check done: everything is current', { tone: packages + images ? 'warn' : 'ok' });
    }
    checkRunning = Boolean(p?.running);
}

async function loadUpdateCheck() {
    try {
        updateCheck = await getJson('/api/updates/check');
        checkRunning = false;   // a check already over when the page opened is not news
        updateFleet();
    } catch (err) {
        console.error('Update check request failed:', err);
    }
}

async function requestUpdateCheck() {
    const button = document.getElementById('updates-check');
    button.disabled = true;
    try {
        const response = await api('/api/updates/check', { method: 'POST' });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw new Error(response.status === 404 || response.status === 405
                ? 'the dashboard server is running older code. Restart it: sudo systemctl restart wyrmwatch'
                : data.detail || `the server answered ${response.status}`);
        }
        updateCheck = data;
        updateFleet();
    } catch (err) {
        toast(`Could not start an update check: ${err.message}`, { tone: 'crit' });
    } finally {
        updateFleet();
    }
}

/* --- Detail drawer ------------------------------------------------------ */

const drawer = document.getElementById('drawer');
const jump = document.getElementById('drawer-jump');
const drawerBody = document.getElementById('drawer-body');
const drawerSections = document.getElementById('drawer-sections');
const drawerOverview = document.getElementById('drawer-overview');

// Only offer sections present for this host. Leave an open picker alone on live ticks.
function syncDrawerLinks() {
    const titles = [...drawerBody.querySelectorAll('.section__title')]
        .map((title) => title.textContent);
    const key = JSON.stringify(titles);
    if (jump.dataset.titles === key) return;
    jump.dataset.titles = key;
    jump.replaceChildren(new Option('Jump to…', ''), ...titles.map((title) => new Option(title, title)));
}

jump.addEventListener('change', () => {
    const target = [...drawerBody.querySelectorAll('.section__title')]
        .find((title) => title.textContent === jump.value);
    target?.closest('section').scrollIntoView({ block: 'start' });
    jump.value = '';
});

function openDrawer(hostname) {
    openHost = hostname;
    drawerSections.replaceChildren();
    drawer.classList.add('is-open');
    drawer.setAttribute('aria-hidden', 'false');
    document.getElementById('drawer-icon').className = `fa-solid ${deviceIcon(hostname)}`;
    document.getElementById('drawer-close').focus({ preventScroll: true });
    document.querySelectorAll('body > :is(main, .topbar, .sidebar, footer)').forEach((el) => { el.inert = true; });
    document.body.style.overflow = 'hidden';
    cards.forEach((entry, host) => entry.el.classList.toggle('is-selected', host === hostname));
    renderDrawer();
    loadHardware();   // fresh for the node just opened
    showNodeHistory(hostname);
    // A fresh node starts at the top; only the live refresh keeps its place.
    drawerBody.scrollTop = 0;
}

function closeDrawer() {
    const previous = cards.get(openHost)?.el;
    openHost = null;
    document.querySelectorAll('body > :is(main, .topbar, .sidebar, footer)').forEach((el) => { el.inert = false; });
    (previous && !previous.hidden ? previous : search).focus({ preventScroll: true });
    drawer.classList.remove('is-open');
    drawer.setAttribute('aria-hidden', 'true');
    document.body.style.overflow = '';
    cards.forEach((entry) => entry.el.classList.remove('is-selected'));
}

function section(title, icon, body, note = '') {
    return `
        <section>
            <div class="section__head">
                <i class="fa-solid ${icon}"></i>
                <span class="section__title">${esc(title)}</span>
                ${note ? `<span class="section__note">${note}</span>` : ''}
            </div>
            <div class="section__body">${body}</div>
        </section>`;
}

function kvItem(key, value, tone = '') {
    return `<div class="kv__item"${tone ? ` data-tone="${tone}"` : ''}>
        <span class="kv__key">${esc(key)}</span>
        <span class="kv__val">${esc(value)}</span>
    </div>`;
}

function meterRow(label, pct, note, metric) {
    return `
        <div class="metric" data-metric="${metric}"${loadTone(pct) ? ` data-load="${loadTone(pct)}"` : ''}>
            <div class="metric__head">
                <span class="metric__label">${esc(label)}</span>
                <span class="metric__value">${pct.toFixed(0)}%</span>
            </div>
            <div class="meter meter--lg"><i class="meter__fill" style="width:${Math.min(100, pct)}%"></i></div>
            ${note ? `<div class="disk__foot">${esc(note)}</div>` : ''}
        </div>`;
}

/**
 * Container list, outdated images first. The agent checks registries every
 * few hours; until its first check finishes a container has no update field.
 */
const CTR_SORTS = {
    mem: (a, b) => (b.mem ?? -1) - (a.mem ?? -1),
    cpu: (a, b) => (b.cpu ?? -1) - (a.cpu ?? -1),
    name: (a, b) => a.name.localeCompare(b.name),
};

function dozzleLink(device, name) {
    if (!dozzle.url) return '';
    const query = `name=${encodeURIComponent(name)}${dozzle.match_host ? `&hostname=${encodeURIComponent(device.hostname)}` : ''}`;
    return `<a class="ctr__logs" href="${esc(`${dozzle.url}/show?${query}`)}" target="_blank" rel="noopener noreferrer"
               title="Open ${esc(name)}'s logs in Dozzle">Logs</a>`;
}

/** "12% · 1.2 GB" (CPU in percent of one core), with the limit when one is set. */
function usageText(c) {
    const parts = [];
    if (typeof c.cpu === 'number') parts.push(`${c.cpu < 10 ? c.cpu.toFixed(1) : c.cpu.toFixed(0)}%`);
    if (typeof c.mem === 'number') {
        parts.push(c.mem_limit ? `${bytesShort(c.mem)} / ${bytesShort(c.mem_limit)}` : bytesShort(c.mem));
    }
    return parts.join(' · ');
}

function containersSection(device) {
    const list = [...device.docker_containers].sort(CTR_SORTS[ctrSort] || CTR_SORTS.mem);
    const running = list.filter((c) => c.state?.toLowerCase() === 'running').length;
    const images = imageUpdates(device);
    const measured = list.some((c) => typeof c.mem === 'number');
    const rows = list.map((c) => {
        const outdated = c.update === 'available';
        // An outdated image says what to do; otherwise the note (why it could
        // not be checked) waits in the tooltip.
        const sub = outdated ? `${c.image} · ${c.update_note}` : c.image;
        const nearLimit = c.mem_limit && c.mem / c.mem_limit >= 0.9;
        const usage = usageText(c);
        // Running and not unhealthy: the green dot says it, and the name gets the room.
        const plain = c.state?.toLowerCase() === 'running' && c.health !== 'unhealthy';
        return `
            <div class="ctr" data-state="${esc((c.state || '').toLowerCase())}" data-health="${esc(c.health || '')}"
                title="${esc([c.status, c.update_note].filter(Boolean).join(' · '))}">
                <span class="ctr__dot"></span>
                <span class="ctr__main">
                    <span class="ctr__top">
                        <span class="ctr__name">${esc(c.name)}</span>
                        ${outdated ? '<span class="ctr__update"><i class="fa-solid fa-circle-arrow-up"></i>Update</span>' : ''}
                        ${plain ? '' : `<span class="ctr__state">${esc(c.state)}${c.health === 'unhealthy' ? ' · unhealthy' : ''}</span>`}
                    </span>
                    <span class="ctr__sub">
                        <span class="ctr__image">${esc(sub || '')}</span>
                        ${usage ? `<span class="ctr__usage"${nearLimit ? ' data-tone="warn"' : ''}
                            title="CPU in % of one core · memory${c.mem_limit ? ' / its limit' : ''}">${esc(usage)}</span>` : ''}
                        ${dozzleLink(device, c.name)}
                    </span>
                </span>
            </div>`;
    }).join('');
    const sorter = measured ? `<div class="ctr-sort" role="group" aria-label="Sort containers">${
        [['mem', 'Memory'], ['cpu', 'CPU'], ['name', 'Name']].map(([key, label]) =>
            `<button type="button" class="ctr-sort__btn" data-ctr-sort="${key}" aria-pressed="${ctrSort === key}">${label}</button>`).join('')
    }</div>` : '';
    const totals = measured ? ` · ${bytesShort(list.reduce((sum, c) => sum + (c.mem || 0), 0))} in use` : '';
    return section('Containers', 'fa-cube', `${sorter}<div class="ctr-list">${rows}</div>`,
        `${running} of ${list.length} up${totals}${images ? ` · ${plural(images, 'update')}` : ''}`);
}

/** docker system df: what images, containers, volumes and build cache take, and what could go. */
function dockerDiskSection(device) {
    const disk = device.docker_disk;
    if (!disk) return '';
    const kinds = [['images', 'Images'], ['containers', 'Containers'], ['volumes', 'Volumes'], ['build_cache', 'Build cache']];
    const rows = kinds.filter(([key]) => disk[key]).map(([key, label]) => {
        const k = disk[key];
        const count = k.count != null ? `${k.count}${k.active != null && key !== 'build_cache' ? `, ${k.active} in use` : ''}` : '';
        const spare = k.reclaimable ? `${bytesShort(k.reclaimable)} unused` : '';
        return `
            <div class="hw-row">
                <span class="hw-row__label">${label}</span>
                <span class="hw-row__value">${k.size != null ? esc(bytesShort(k.size)) : '—'}</span>
                <span class="hw-row__note">${esc([count, spare].filter(Boolean).join(' · '))}</span>
            </div>`;
    });
    // Unused volumes are left out of "could free": they can hold data someone wants.
    const spare = ['images', 'build_cache'].reduce((sum, key) => sum + (disk[key]?.reclaimable || 0), 0);
    const hint = spare > 1e9
        ? `<p class="reboot__text docker-disk__hint">To free the ${esc(bytesShort(spare))} of unused images and build cache: `
            + '<code>docker image prune -a</code> and <code>docker builder prune</code>. Unused volumes are not counted: they can hold data.</p>' : '';
    return section('Docker disk', 'fa-box-archive', `<div class="hw-list">${rows.join('')}</div>${hint}`,
        esc([disk.root, disk.at ? `checked ${ago(Date.now() / 1000 - disk.at)}` : ''].filter(Boolean).join(' · ')));
}

const TS_STATES = {
    Running: ['ok', 'Connected'], NeedsLogin: ['crit', 'Logged out'], Stopped: ['warn', 'Switched off'],
    NeedsMachineAuth: ['warn', 'Waiting for approval'], Starting: ['', 'Starting'], NoState: ['crit', 'Not running'],
};

/** This node on the tailnet: connected or not, its key, and its links to the other nodes. */
function tailscaleSection(device) {
    const ts = device.tailscale;
    if (!ts) return '';
    const [tone, stateText] = TS_STATES[ts.state] || ['warn', ts.state || 'Unknown'];
    const me = ts.self || {};
    const now = Date.now() / 1000;
    const rows = [];
    const hwRow = (label, value, note = '', rowTone = '') => `
        <div class="hw-row"${rowTone ? ` data-tone="${rowTone}"` : ''}>
            <span class="hw-row__label">${esc(label)}</span>
            <span class="hw-row__value">${esc(value)}</span>
            <span class="hw-row__note">${esc(note)}</span>
        </div>`;
    rows.push(hwRow('State', stateText, me.dns || '', tone === 'ok' ? '' : tone));
    if (me.ips?.length) rows.push(hwRow('Address', me.ips[0], me.ips[1] || ''));
    if (me.expired || (me.key_expiry && me.key_expiry <= now)) {
        rows.push(hwRow('Key', 'expired', 'sudo tailscale up --force-reauth', 'crit'));
    } else if (me.key_expiry) {
        const d = (me.key_expiry - now) / 86400;
        rows.push(hwRow('Key', d < 1.5 ? 'expires within a day' : `expires in ${Math.round(d)} days`,
            new Date(me.key_expiry * 1000).toLocaleDateString([], { dateStyle: 'medium' }), d < 14 ? 'warn' : ''));
    } else if (ts.self) {
        rows.push(hwRow('Key', 'never expires'));
    }
    const names = new Map([...nodes.keys()].map((h) => [h.toLowerCase(), h]));
    (ts.peers || []).forEach((p) => {
        const other = names.get((p.name || '').toLowerCase()) || names.get((p.dns || '').split('.')[0].toLowerCase());
        if (!other || other === device.hostname) return;
        const state = !p.online ? 'offline' : !p.active ? 'idle' : p.direct ? 'direct' : `relayed${p.relay ? ` (${p.relay})` : ''}`;
        rows.push(hwRow(`↔ ${other}`, state, !p.online ? '' : !p.active ? 'no traffic right now' : '',
            p.online && p.active && !p.direct ? 'warn' : ''));
    });
    return section('Tailscale', 'fa-network-wired', `<div class="hw-list">${rows.join('')}</div>`,
        `${(ts.peers || []).filter((p) => p.online).length} of ${plural((ts.peers || []).length, 'peer')} online`);
}

function renderDrawer() {
    if (!openHost) return;
    const device = nodes.get(openHost);
    if (!device) return closeDrawer();

    const online = isOnline(device);
    document.getElementById('drawer-name').textContent = device.hostname;
    document.getElementById('drawer-sub').textContent =
        `${device.ip || 'Unknown address'} · ${device.os_info || 'Unknown OS'}${device.is_vm ? ' · VM' : ''}`;
    const status = document.getElementById('drawer-status');
    document.getElementById('drawer-seen').textContent = online ? '' : `Last seen ${ago(Date.now() / 1000 - device.seen_at)}`;
    status.dataset.state = online ? 'online' : 'offline';
    status.querySelector('span').textContent = online ? 'Online' : 'Offline';
    // An online node would be back with its next report, seconds later.
    document.getElementById('drawer-forget').hidden = online;
    renderMuteBar(document.getElementById('drawer-mute'), device.hostname);

    const power = nodePower(device);
    const parts = [];

    drawerOverview.innerHTML = section(online ? 'Overview' : 'Last reported readings', 'fa-gauge-high', `<div class="kv">
        ${kvItem('CPU', `${(device.cpu_usage ?? 0).toFixed(0)}%`, loadTone(device.cpu_usage ?? 0))}
        ${kvItem('Temp', device.temp != null ? `${device.temp.toFixed(1)}°C` : '—', tempTone(device.temp))}
        ${kvItem('Power', watts(power), 'power')}
        ${kvItem('Uptime', uptime(device.uptime))}
        ${kvItem('Latency', device.latency != null ? `${device.latency.toFixed(0)} ms` : '—', latencyTone(device.latency))}
        ${kvItem('OS updates', device.pending_updates ?? 0, device.pending_updates ? 'warn' : '')}
    </div>`, device.is_vm ? 'VM, not in lab power'
        : power >= MIN_WATTS ? `${money(monthlyCost(power))}/mo` : '');

    parts.push(rebootSection(device));

    const ramPct = device.memory ? (device.memory.used / device.memory.total) * 100 : 0;
    parts.push(section('Compute', 'fa-microchip', `
        ${meterRow('CPU load', device.cpu_usage ?? 0,
            `${device.cpu_model || 'Unknown CPU'}${device.cpu_cores ? ` · ${device.cpu_cores.physical}P / ${device.cpu_cores.logical}L` : ''}`, 'cpu')}
        ${meterRow('Memory', ramPct,
            device.memory ? `${bytes(device.memory.used)} of ${bytes(device.memory.total)}` : '', 'ram')}`));

    parts.push(gpuSection(device), storageAndHealth(device), hardwareSection(device),
        unitsSection(device), networkSection(device));
    if (device.docker_containers?.length) {
        parts.push(containersSection(device));
    }
    parts.push(dockerDiskSection(device), tailscaleSection(device));

    // Content height is stable between ticks, so keeping scrollTop is enough
    // to make the live refresh invisible to someone reading mid-list.
    // The history charts above these sections stay put; only they refresh.
    if (drawerSections.querySelector(':focus:not(.gpu-procs), .gpu-procs:active')) return;
    const scroll = drawerBody.scrollTop;
    refreshDetails(drawerSections, parts.join(''));
    syncDrawerLinks();
    drawerBody.scrollTop = scroll;
}

/* Detail sections shared by the drawer and large cards. */

function gpuSection(device) {
    const gpu = device.gpu;
    if (!gpu) return '';
    return section('Graphics', 'fa-display', gpuBody(gpu),
        esc([gpu.name, gpuVersions(gpu)].filter(Boolean).join(' · ')));
}

function storageAndHealth(device) {
    const storage = storageSection(device);
    const health = drivesSection(device);
    if (!storage && !health) return '';
    return `<div class="storage-pair">${storage}${health}</div>`;
}

function storageSection(device) {
    const disks = diskList(device);
    if (!disks.length) return '';
    const io = device.disk_speeds
        ? `R ${speed(device.disk_speeds.read_speed)} · W ${speed(device.disk_speeds.write_speed)}` : '';
    return section('Storage', 'fa-hard-drive', disks.map((disk) => {
        const tone = diskTone(disk.percent, diskTrip(device.hostname, disk.mount));
        return `
        <div class="disk"${tone ? ` data-tone="${tone}"` : ''}>
            <div class="disk__head">
                <span class="disk__mount">${esc(disk.mount)}</span>
                ${disk.device && disk.device !== disk.mount ? `<span class="disk__dev">${esc(disk.device)}</span>` : ''}
                <span class="disk__pct">${disk.percent.toFixed(0)}%</span>
            </div>
            <div class="meter meter--lg"><i class="meter__fill" style="width:${Math.min(100, disk.percent)}%"></i></div>
            <div class="disk__foot">
                <span>${bytes(disk.used)} of ${bytes(disk.total)}</span>
                ${diskAlertSelect(device.hostname, disk.mount)}
            </div>
            ${forecastLine(diskForecasts[device.hostname]?.[disk.mount])}
        </div>`;
    }).join(''), io);
}

/** This node's drives and their SMART verdicts; none when nothing reads them. */
function drivesSection(device) {
    const mine = drives.filter((d) => d.node === device.hostname);
    if (!mine.length) return '';
    const failing = mine.filter((d) => d.failing).length;
    const warned = mine.filter((d) => d.status === 'warning').length;
    return section('Drive health', 'fa-heart-pulse', `<div class="ctr-list">${mine.map((d) => driveRow(d)).join('')}</div>`,
        failing ? `<span class="drive__count">${failing} failing</span>` : warned ? plural(warned, 'warning') : driveSource === 'agents' ? 'SMART' : 'SMART, from Scrutiny');
}

/**
 * What the server watches this node for (backend/inventory.py): the memory,
 * threads, GPU and mounts it has had, its clock and its last boot. Admins can
 * accept a change or set the memory it should have.
 */
function hardwareSection(device) {
    const hw = hardwareWatch[device.hostname];
    if (!hw) return '';
    const problems = new Set(hw.problems);
    const admin = isAdmin();
    const action = (item, label) => (admin
        ? `<button type="button" class="link-btn link-btn--quiet" data-hw-accept="${esc(item)}">${label}</button>` : '');
    const row = (label, value, note, item, actionLabel) => {
        const wrong = item && problems.has(item);
        return `
            <div class="hw-row"${wrong ? ' data-tone="crit"' : ''}>
                <span class="hw-row__label">${esc(label)}</span>
                <span class="hw-row__value">${value}</span>
                <span class="hw-row__note">${note}</span>
                ${wrong ? action(item, actionLabel) : ''}
            </div>`;
    };
    const rows = [];

    const m = hw.memory;
    let memNote = m.expected ? `should be ${bytes(m.expected)}`
        : m.vm ? 'not watched on a VM' : m.learned ? `most seen ${bytes(m.learned)}` : '';
    if (admin) {
        memNote += ` <button type="button" class="link-btn link-btn--quiet" data-hw-memory="${esc(device.hostname)}">`
            + `${m.expected ? 'Change' : 'Set size'}</button>`;
    }
    rows.push(row('Memory', m.current ? esc(bytes(m.current)) : '—', memNote, 'mem', 'Accept'));

    if (hw.threads.learned) {
        rows.push(row('CPU threads', esc(hw.threads.current ?? '—'),
            hw.threads.current < hw.threads.learned ? `had ${hw.threads.learned}` : '', 'cores', 'Accept'));
    }
    if (hw.gpu) {
        rows.push(row('GPU', esc(hw.gpu.name), hw.gpu.present ? (hw.gpu.watched ? 'watched' : 'watched after an hour')
            : 'missing', 'gpu', 'Stop watching'));
    }
    hw.mounts.forEach((d) => {
        const note = !d.present ? `missing${d.device ? ` (${esc(d.device)})` : ''}`
            : d.watched ? 'watched' : 'watched after a day';
        rows.push(row(d.mount, d.size ? esc(bytes(d.size)) : '', note, `mount:${d.mount}`, 'Stop watching'));
    });

    const offset = hw.clock_offset;
    rows.push(`
        <div class="hw-row"${typeof offset === 'number' && Math.abs(offset) > 30 ? ' data-tone="warn"' : ''}>
            <span class="hw-row__label">Clock</span>
            <span class="hw-row__value">${typeof offset !== 'number' ? '—'
                : Math.abs(offset) < 1 ? 'in sync' : `${Math.abs(offset).toFixed(1)} s ${offset > 0 ? 'ahead' : 'behind'}`}</span>
            <span class="hw-row__note">${typeof offset === 'number' ? 'against the dashboard server' : 'needs the latest agent'}</span>
        </div>`);
    if (hw.booted) {
        rows.push(`
            <div class="hw-row">
                <span class="hw-row__label">Booted</span>
                <span class="hw-row__value">${esc(ago(Date.now() / 1000 - hw.booted))}</span>
                <span class="hw-row__note">${esc(new Date(hw.booted * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }))}</span>
            </div>`);
    }
    return section('Watched hardware', 'fa-microchip', `<div class="hw-list">${rows.join('')}</div>`,
        problems.size ? `<span class="drive__count">${plural(problems.size, 'problem')}</span>` : 'learned from its reports');
}

/** "Needs a restart to finish installing linux-image-…, libc6 (waiting 3d 1h)". */
function rebootText(reboot) {
    const what = reboot.packages?.length ? reboot.packages.slice(0, 3).join(', ')
        + (reboot.packages.length > 3 ? ` and ${reboot.packages.length - 3} more` : '') : 'an update';
    const waiting = typeof reboot.since === 'number'
        ? ` (waiting ${uptime(Math.max(60, Date.now() / 1000 - reboot.since))})` : '';
    return `Needs a restart to finish installing ${what}${waiting}`;
}

function rebootSection(device) {
    const reboot = device.reboot_required;
    if (!reboot) return '';
    const when = typeof reboot.since === 'number'
        ? new Date(reboot.since * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }) : '';
    const list = reboot.packages?.length
        ? `<div class="reboot__packages">${reboot.packages.map((p) => `<code>${esc(p)}</code>`).join(' ')}</div>` : '';
    const waiting = typeof reboot.since === 'number'
        ? ` It has been waiting ${uptime(Math.max(60, Date.now() / 1000 - reboot.since))}.` : '';
    const text = reboot.packages?.length ? `Updates to these finish installing when it restarts.${waiting}`
        : `An update finishes installing when it restarts.${waiting}`;
    return section('Restart needed', 'fa-rotate-right',
        `<p class="reboot__text">${esc(text)}</p>${list}`,
        when ? esc(`since ${when}`) : '');
}

/**
 * systemd units in the "failed" state, as the agent reports them (Linux only).
 * Each one alerts after a minute; admins can ignore a unit that is expected to fail.
 */
function unitsSection(device) {
    const failed = Array.isArray(device.failed_units) ? device.failed_units : null;
    const ignored = new Set(ignoredUnits[device.hostname] || []);
    if (!failed || (!failed.length && !ignored.size)) return '';
    const admin = isAdmin();
    const button = (unit, ignore) => (admin
        ? `<button type="button" class="link-btn link-btn--quiet" data-unit="${esc(unit)}" data-unit-ignore="${ignore}">`
            + `${ignore ? 'Ignore' : 'Alert again'}</button>` : '');
    const failedNames = new Set(failed.map((u) => u.unit));
    const rows = failed.map((u) => {
        const quiet = ignored.has(u.unit);
        return `
            <div class="hw-row unit-row"${quiet ? '' : ' data-tone="crit"'}>
                <span class="hw-row__label" title="${esc(u.unit)}">${esc(u.unit)}</span>
                <span class="hw-row__value">${quiet ? 'ignored' : 'failed'}</span>
                <span class="hw-row__note">${esc(u.description || '')}</span>
                ${button(u.unit, !quiet)}
            </div>`;
    });
    [...ignored].filter((name) => !failedNames.has(name)).sort().forEach((name) => rows.push(`
        <div class="hw-row unit-row">
            <span class="hw-row__label" title="${esc(name)}">${esc(name)}</span>
            <span class="hw-row__value">ignored</span>
            <span class="hw-row__note">not failed now</span>
            ${button(name, false)}
        </div>`));
    const alerting = failed.filter((u) => !ignored.has(u.unit)).length;
    return section('Failed services', 'fa-gears', `<div class="hw-list">${rows.join('')}</div>`,
        alerting ? `<span class="drive__count">${alerting} failed</span>` : 'systemd');
}

async function loadDozzle() {
    try {
        dozzle = await getJson('/api/settings/dozzle');
        renderDrawer();
    } catch (err) {
        console.error('Dozzle settings request failed:', err);
    }
}

async function loadIgnoredUnits() {
    try {
        ignoredUnits = await getJson('/api/settings/ignored-units');
        renderDrawer();
    } catch (err) {
        console.error('Ignored services request failed:', err);
    }
}

async function loadHardware() {
    try {
        hardwareWatch = await getJson('/api/inventory');
        renderDrawer();
    } catch (err) {
        console.error('Hardware watch request failed:', err);
    }
}

async function changeHardware(path, method, body, failure) {
    try {
        const response = await api(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || `the server answered ${response.status}`);
        await loadHardware();
    } catch (err) {
        toast(`${failure}: ${err.message}`, { tone: 'crit' });
    }
}

async function setUnitIgnored(hostname, unit, ignored) {
    try {
        const response = await api('/api/settings/ignored-units', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ hostname, unit, ignored }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || `the server answered ${response.status}`);
        ignoredUnits = data;
        renderDrawer();
    } catch (err) {
        toast(`Could not change ${unit}: ${err.message}`, { tone: 'crit' });
    }
}

function wireHardwareActions() {
    drawerSections.addEventListener('click', (event) => {
        // Let go of focus: the drawer does not redraw under a focused control.
        event.target.closest('button')?.blur();
        const sort = event.target.closest('[data-ctr-sort]');
        if (sort) {
            ctrSort = sort.dataset.ctrSort;
            localStorage.setItem('containerSort', ctrSort);
            renderDrawer();
            return;
        }
        const accept = event.target.closest('[data-hw-accept]');
        if (accept && openHost) {
            const item = accept.dataset.hwAccept;
            const what = item === 'mem' ? 'its memory as it is now' : item === 'cores' ? 'its CPU threads as they are now'
                : item === 'gpu' ? 'no GPU' : `no ${item.slice('mount:'.length)}`;
            if (window.confirm(`Accept ${openHost} with ${what}? It is then no longer alerted on.`)) {
                changeHardware(`/api/inventory/${encodeURIComponent(openHost)}/accept`, 'POST', { item }, 'Could not accept the change');
            }
            return;
        }
        const unit = event.target.closest('[data-unit]');
        if (unit && openHost) {
            const ignore = unit.dataset.unitIgnore === 'true';
            if (ignore && !window.confirm(`Stop alerting when ${unit.dataset.unit} fails on ${openHost}?`)) return;
            setUnitIgnored(openHost, unit.dataset.unit, ignore);
            return;
        }
        const memory = event.target.closest('[data-hw-memory]');
        if (memory && openHost) {
            const answer = window.prompt(`How much memory should ${openHost} have, in GB? Leave it empty to go back to `
                + 'the most it has reported.', '');
            if (answer === null) return;
            const gb = answer.trim() === '' ? null : Number(answer.replace(',', '.'));
            if (gb !== null && !(gb > 0)) {
                toast('Enter a size in GB, such as 16', { tone: 'crit' });
                return;
            }
            changeHardware(`/api/inventory/${encodeURIComponent(openHost)}/memory`, 'PUT', { expected_gb: gb },
                'Could not set the memory size');
        }
    });
}

/* --- Disk forecasts and drive health -------------------------------------- */

function redrawDetails() {
    nodes.forEach(updateCard);
    renderDrawer();
}

async function loadDiskForecasts() {
    try {
        diskForecasts = await getJson('/api/disks/forecast');
        redrawDetails();
    } catch (err) {
        // A server from before this update has neither endpoint.
        console.error('Disk forecast request failed:', err);
    }
}

async function loadDrives() {
    if (!hasPanel('scrutiny', 'health') && !hasPanel('drives', 'health')) {
        if (drives.length) {
            drives = [];
            redrawDetails();
        }
        return;
    }
    try {
        const data = await getJson('/api/drives');
        drives = data.drives || [];
        driveSource = data.source || 'scrutiny';
        redrawDetails();
    } catch (err) {
        console.error('Drive health request failed:', err);
    }
}

function networkSection(device) {
    const vpnRow = device.vpns ? `
        <div class="vpn-row">
            <span class="vpn" data-active="${Boolean(device.vpns.tailscale)}"><i class="fa-solid fa-circle-nodes"></i>Tailscale</span>
            <span class="vpn" data-active="${Boolean(device.vpns.openvpn)}"><i class="fa-solid fa-lock"></i>OpenVPN</span>
        </div>` : '';
    return section('Network', 'fa-arrows-up-down', `
        <div class="kv">
            ${kvItem('Download', device.network ? speed(device.network.down_speed) : '—')}
            ${kvItem('Upload', device.network ? speed(device.network.up_speed) : '—')}
        </div>
        ${vpnRow}`);
}

/* --- One node's own history (large cards and the drawer) ----------------- */

/** Hosts whose history is on screen: large cards and the open drawer. */
const historyHosts = () => new Set([
    ...[...nodes.keys()].filter((host) => withHistory(sizes[host])),
    ...(openHost ? [openHost] : []),
]);

async function loadNodeHistory(hostname) {
    const asked = range;
    try {
        const data = await getJson(`/api/devices/${encodeURIComponent(hostname)}/history?range=${asked}`);
        if (asked !== range) return;   // the range changed while this was in flight
        nodeHistory.set(hostname, data);
    } catch (err) {
        console.error(`History for ${hostname} failed:`, err);
        return;
    }
    drawNodeHistory(hostname);
}

function drawNodeHistory(hostname) {
    const data = nodeHistory.get(hostname) || [];
    const entry = cards.get(hostname);
    // The GPU chart, for a node with a GPU now or one in the range shown.
    const gpu = Boolean(nodes.get(hostname)?.gpu) || data.some((p) => typeof p.gpu === 'number');
    if (entry && withHistory(sizes[hostname])) {
        entry.ref.histGpuBox.hidden = !gpu;
        entry.charts ||= nodeCharts(
            [entry.ref.histCpu, entry.ref.histCpuTip],
            [entry.ref.histMem, entry.ref.histMemTip],
            [entry.ref.histNet, entry.ref.histNetTip],
            [entry.ref.histGpu, entry.ref.histGpuTip]);
        entry.charts.forEach((chart) => chart.setData(data, range));
    }
    if (openHost === hostname) {
        document.getElementById('drawer-gpu-box').hidden = !gpu;
        drawerCharts.forEach((chart) => chart.setData(data, range));
    }
}

/** Draw what is cached straight away, then fetch the latest. */
function showNodeHistory(hostname) {
    drawNodeHistory(hostname);
    loadNodeHistory(hostname);
}

/* --- History: lab power and fleet load ----------------------------------- */

const drawCharts = () => charts.forEach((chart) => chart.setData(samples, range));

async function loadHistory(nextRange) {
    range = nextRange;
    document.querySelectorAll('#range-selector button').forEach((btn) => {
        btn.classList.toggle('is-active', btn.dataset.range === range);
        btn.setAttribute('aria-pressed', String(btn.dataset.range === range));
    });
    document.getElementById('trend-sub').textContent = {
        '6h': 'Last 6 hours', '24h': 'Last 24 hours',
        '7d': 'Last 7 days', '30d': 'Last 30 days',
    }[range];

    try {
        const history = await getJson(`/api/power-history?range=${nextRange}`);
        if (nextRange !== range) return;
        samples = history;
        drawCharts();
        document.getElementById('drawer-history-note').textContent =
            document.getElementById('trend-sub').textContent;
        historyHosts().forEach(loadNodeHistory);
    } catch (err) {
        console.error('History request failed:', err);
    }
}

/** Fold the live values into the tail of the 6h series between DB writes. */
function appendLive() {
    if (range !== '6h' || !charts.length) return;
    // The chart places points by time, and the server stamps its own points,
    // so take "now" from the newest report rather than this browser's clock:
    // a few minutes of skew would otherwise open a fake gap at the right edge.
    const now = Math.max(...[...nodes.values()].map((d) => d.last_seen || 0));
    const live = [...nodes.values()].filter(isOnline);
    const { cpu, mem, net_down, net_up } = fleetLoad(live);
    const sample = { power: live.reduce((sum, d) => sum + nodePower(d), 0), cpu, mem, net_down, net_up };
    const last = samples[samples.length - 1];

    if (!last || now - last.time >= 60) {
        samples.push({ time: now, ...sample });
        if (samples.length > 400) samples.shift();
    } else {
        Object.assign(last, sample);
    }
    drawCharts();
}

/* --- Wiring ------------------------------------------------------------- */

function ingest(device) {
    const previous = nodes.get(device.hostname);
    // Older servers send no age; fall back to the cross-clock comparison.
    device.seen_at = device.age === undefined
        ? device.last_seen
        : Date.now() / 1000 - device.age;

    // The server re-broadcasts each node every 10 s with its ping latency,
    // and replays its stored registry on reconnect. Only a genuinely newer
    // report should add a point to the sparkline.
    const history = previous?.cpuHistory || [];
    device.cpuHistory = device.last_seen > (previous?.last_seen ?? -Infinity)
        ? [...history, device.cpu_usage ?? 0].slice(-HISTORY_POINTS)
        : history;
    device.alerts = previous?.alerts;
    nodes.set(device.hostname, device);
}

function dropNode(hostname) {
    if (dragging?.el.dataset.host === hostname) dragging.cancel();
    nodes.delete(hostname);
    nodeHistory.delete(hostname);
    if (cards.has(hostname)) cardSizer.unobserve(cards.get(hostname).el);
    cards.get(hostname)?.el.remove();
    cards.delete(hostname);
    if (openHost === hostname) closeDrawer();
    updateFleet();
}

async function forgetOpenNode() {
    const hostname = openHost;
    if (!hostname || !confirm(`Remove ${hostname} from the dashboard? `
        + 'It comes back if its agent reports again.')) return;
    try {
        const response = await api(`/api/devices/${encodeURIComponent(hostname)}`, { method: 'DELETE' });
        if (!response.ok && response.status !== 404) throw new Error(`responded ${response.status}`);
        dropNode(hostname);
    } catch (err) {
        console.error('Removing node failed:', err);
        toast('Could not remove node', { host: hostname, tone: 'crit' });
    }
}

async function start() {
    if (!await ensureAuthenticated()) return;

    mountShell();
    unlockAudioOnInteraction();

    const chart = (id, opts) => createTrendChart(
        document.getElementById(`${id}-canvas`), document.getElementById(`${id}-tip`), opts);
    drawerCharts = nodeCharts(
        ['drawer-cpu-canvas', 'drawer-cpu-tip'].map((id) => document.getElementById(id)),
        ['drawer-mem-canvas', 'drawer-mem-tip'].map((id) => document.getElementById(id)),
        ['drawer-net-canvas', 'drawer-net-tip'].map((id) => document.getElementById(id)),
        ['drawer-gpu-canvas', 'drawer-gpu-tip'].map((id) => document.getElementById(id)));
    charts = [
        chart('trend', {
            series: [{ key: 'power', label: 'Power', color: '--m-power' }],
            axis: (v) => `${Math.round(v)}W`,
            readout: (v) => `${v.toFixed(0)} W`,
            minPeak: 50,
        }),
        chart('cpu', LOAD_CHARTS.cpu),
        chart('mem', LOAD_CHARTS.mem),
        chart('net', LOAD_CHARTS.net),
    ];

    document.getElementById('range-selector').addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (btn) loadHistory(btn.dataset.range);
    });

    document.getElementById('drawer-close').addEventListener('click', closeDrawer);
    document.getElementById('drawer-forget').addEventListener('click', forgetOpenNode);
    wireMuteBar(document.getElementById('drawer-mute'));
    onMutesChange(() => {
        nodes.forEach(updateCard);
        renderDrawer();
    });
    drawer.querySelector('.drawer__scrim').addEventListener('click', closeDrawer);
    window.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && openHost) closeDrawer();
    });

    loadHistory('6h');
    loadLabPower();
    loadDiskForecasts();
    loadDrives();
    window.addEventListener('navigation-change', loadDrives);
    loadUpdateCheck();
    loadHardware();
    loadIgnoredUnits();
    loadDozzle();
    wireHardwareActions();
    document.getElementById('updates-check').addEventListener('click', requestUpdateCheck);
    // Before the first reports arrive, so a disk set to "off" never alerts.
    await loadDiskAlerts();
    document.addEventListener('change', (event) => {
        const select = event.target.closest('select[data-disk-alert]');
        if (select) saveDiskAlert(select);
    });
    let reconnected = false;

    connectStream({
        // Also sent on every reconnect, e.g. after a server restart. Merge it
        // rather than starting over, which threw away every sparkline.
        init: (payload) => {
            receivedNodes = true;
            const known = new Set(payload.map((device) => device.hostname));
            [...nodes.keys()].filter((host) => !known.has(host)).forEach(dropNode);
            payload.forEach(ingest);
            nodes.forEach(updateCard);
            reorder();
            updateFleet();
            // Points appended locally while the server was away are guesses.
            if (reconnected) {
                loadHistory(range);
                loadDiskAlerts();   // changes made while the stream was down
                loadLabPower();
                loadDiskForecasts();
                loadDrives();
                loadUpdateCheck();
                loadHardware();
            } else {
                historyHosts().forEach(loadNodeHistory);
            }
            reconnected = true;
        },
        removed: ({ hostname }) => dropNode(hostname),
        alerts: (list) => {
            receivedAlerts = true;
            serverAlerts = list || [];
            updateFleet();
        },
        disk_alerts: applyDiskAlerts,
        update_check: (data) => {
            updateCheck = data;
            updateFleet();
        },
        mutes: applyMutes,
        metrics: (device) => {
            ingest(device);
            const stored = nodes.get(device.hostname);
            // The ping sweep re-broadcasts offline nodes too; their last
            // figures are stale and must not raise alerts.
            if (isOnline(stored)) evaluateAlerts(stored);
            updateCard(stored);
            reorder();
            if (openHost === device.hostname) renderDrawer();
            updateFleet();
            appendLive();
        },
    });

    // The server records each node once a minute.
    setInterval(() => { loadLabPower(); historyHosts().forEach(loadNodeHistory); }, 60000);

    // Forecasts are worked out hourly and Scrutiny is read every 10 minutes.
    setInterval(() => { loadDiskForecasts(); loadDrives(); }, 5 * 60000);
    setInterval(loadHardware, 60000);

    // Nothing pushes an "went offline" event, so re-evaluate staleness locally.
    setInterval(() => {
        nodes.forEach(updateCard);
        reorder();
        updateFleet();
        if (openHost) renderDrawer();
    }, 5000);

    const redrawSparklines = () => {
        nodes.forEach((device) => {
            const entry = cards.get(device.hostname);
            if (entry && device.cpuHistory?.length > 1) {
                drawSparkline(entry.ref.cpuSpark, device.cpuHistory, '--m-cpu');
            }
        });
    };
    window.addEventListener('resize', redrawSparklines);
    window.addEventListener('themechange', redrawSparklines);
}

start();
