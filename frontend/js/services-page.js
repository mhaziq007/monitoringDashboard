/* Services page: reachability of the self-hosted apps the dashboard server
   probes, as a board of categories, and how each check-in is doing. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { getJson } from './api.js';
import { esc, slug, latencyTone } from './format.js';
import { summaryRow } from './checkins.js';

const search = document.getElementById('service-search');
let services = [];
let uptime = {};       // name -> { uptime, slots, slot_seconds } for the selected range
let range = '24h';
let checkins = [];

const root = document.getElementById('service-groups');
const empty = document.getElementById('service-empty');

function updateSummary() {
    const online = services.filter((s) => s.online);
    const latencies = online.map((s) => s.latency).filter((v) => v > 0);
    const average = latencies.length
        ? latencies.reduce((a, b) => a + b, 0) / latencies.length : 0;

    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.innerHTML = value;
    };
    const tone = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.dataset.tone = value;
    };
    const down = services.length - online.length;

    set('stat-total', String(services.length));
    set('stat-total-foot', `${new Set(services.map((s) => s.category || 'General')).size} categories`);

    set('stat-up', `${online.length}<small> / ${services.length}</small>`);
    set('stat-up-foot', down ? `${down} unreachable` : 'All reachable');
    tone('stat-up-card', services.length && !down ? 'ok' : '');

    set('stat-down', String(down));
    set('stat-down-foot', down ? 'Not responding' : 'Nothing down');
    tone('stat-down-card', down ? 'crit' : '');

    set('stat-latency', average ? `${average.toFixed(0)}<small> ms</small>` : '—');
    set('stat-latency-foot', 'Mean response time');
}

/** One line per service: its icon (quiet when up, red when down), name,
    response time and uptime, and the uptime strip for the selected range. */
function serviceRow(service) {
    const history = uptime[service.name];
    const meta = (service.online
        ? `<span data-tone="${latencyTone(service.latency)}">${service.latency.toFixed(0)} ms</span>`
        : '<span data-tone="crit">No response</span>')
        + (history ? ` · <span data-tone="${uptimeTone(history.uptime)}">${uptimePct(history.uptime)}</span>` : '');
    return `
        <div class="svc" data-state="${service.online ? 'up' : 'down'}" id="svc-${slug(service.name)}">
            <i class="svc__icon fa-solid ${esc(service.icon || 'fa-globe')}" aria-hidden="true"></i>
            <span class="svc__name">${esc(service.name)}<span class="sr-only">${service.online ? ', up' : ', down'}</span></span>
            <span class="svc__meta">${meta}</span>
            ${history ? uptimeBar(history) : ''}
        </div>`;
}

function group(title, count, rows, tone = '') {
    return `
        <section class="board__group">
            <header class="board__head"${tone ? ` data-tone="${tone}"` : ''}>
                <h2 class="board__title">${esc(title)}</h2>
                <span class="board__count">${count}</span>
            </header>
            <div class="board__rows">${rows}</div>
        </section>`;
}

/** Categories in alphabetical order, packed into as many columns as fit; check-ins last. */
function render() {
    empty.hidden = services.length > 0 || checkins.length > 0;

    const query = search.value.trim().toLowerCase();
    const matches = (name) => name.toLowerCase().includes(query);
    const groups = new Map();
    services.forEach((service) => {
        const category = service.category || 'General';
        if (!matches(category) && !matches(service.name)) return;
        if (!groups.has(category)) groups.set(category, []);
        groups.get(category).push(service);
    });

    const blocks = [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([category, items]) => {
        const up = items.filter((s) => s.online).length;
        const rows = items.slice().sort((a, b) => a.name.localeCompare(b.name)).map(serviceRow).join('');
        return group(category, `${up}/${items.length}`, rows, up < items.length ? 'crit' : '');
    });
    const visible = checkins.filter((c) => matches('Check-ins') || matches(c.name || ''));
    if (visible.length) {
        const fine = visible.filter((c) => c.state === 'ok' || c.state === 'new').length;
        blocks.push(group('Check-ins', `${fine}/${visible.length}`, visible.map(summaryRow).join(''),
            fine < visible.length ? 'crit' : ''));
    }
    document.getElementById('service-none').hidden = !empty.hidden || blocks.length > 0;
    root.innerHTML = blocks.join('');
}

const uptimePct = (pct) => (pct >= 99.995 ? '100%' : `${pct.toFixed(pct >= 99 ? 2 : 1)}%`);
const uptimeTone = (pct) => (pct < 95 ? 'crit' : pct < 99 ? 'warn' : '');

function slotTime(seconds) {
    const d = new Date(seconds * 1000);
    const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    return range === '24h' ? time : `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${time}`;
}

/** One block per slot, oldest first: answered every probe, some, or none. */
function uptimeBar(history) {
    const blocks = history.slots.map((slot) => {
        if (!slot) return '<i data-state="none" title="No data"></i>';
        const state = slot.up >= 0.999 ? 'up' : slot.up >= 0.9 ? 'partial' : 'down';
        const title = `${slotTime(slot.start)} – ${slotTime(slot.start + history.slot_seconds)} · `
            + `${Math.round(slot.up * 100)}% up${slot.latency != null ? ` · ${slot.latency.toFixed(0)} ms` : ''}`;
        return `<i data-state="${state}" title="${esc(title)}"></i>`;
    });
    return `<div class="svc__bar" role="img" aria-label="Uptime, oldest first">${blocks.join('')}</div>`;
}

async function loadUptime(nextRange = range) {
    range = nextRange;
    document.querySelectorAll('#uptime-range button').forEach((btn) => {
        btn.classList.toggle('is-active', btn.dataset.range === range);
        btn.setAttribute('aria-pressed', String(btn.dataset.range === range));
    });
    document.getElementById('uptime-sub').textContent =
        { '24h': 'Last 24 hours', '7d': 'Last 7 days', '30d': 'Last 30 days' }[range];
    try {
        const history = await getJson(`/api/services/history?range=${nextRange}`);
        if (nextRange !== range) return;
        uptime = history;
        render();
    } catch (err) {
        console.error('Uptime request failed:', err);
    }
}

async function loadCheckins() {
    try {
        checkins = await getJson('/api/checkins');
        render();
    } catch (err) {
        console.error('Check-ins request failed:', err);
    }
}

function apply(payload) {
    services = payload || [];
    render();
    updateSummary();
}

async function start() {
    if (!await ensureAuthenticated()) return;

    mountShell();
    search.addEventListener('input', render);

    try {
        apply(await getJson('/api/services'));
    } catch (err) {
        console.error('Initial services request failed:', err);
    }

    document.getElementById('uptime-range').addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (btn) loadUptime(btn.dataset.range);
    });
    loadUptime();
    setInterval(loadUptime, 60000);
    loadCheckins();
    setInterval(loadCheckins, 30000);

    connectStream({
        services_init: apply,
        services: apply,
    });
}

start();
