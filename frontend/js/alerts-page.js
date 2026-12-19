/* Alerts page: what the server has raised and its history. What the checks
   find: health.html. Settings: settings.html. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { esc, uptime } from './format.js';
import { CHANNEL_NAMES, when } from './notify-settings.js';
import { isAdmin } from './role.js';

let active = [];
let history = [];
let settings = null;

const ICONS = {
    offline: 'fa-power-off',
    cpu: 'fa-microchip',
    temp: 'fa-temperature-high',
    gputemp: 'fa-temperature-high',
    disk: 'fa-hard-drive',
    service: 'fa-globe',
    digest: 'fa-box-open',
    mem: 'fa-memory',
    container: 'fa-cube',
    checkin: 'fa-clock-rotate-left',
    crowdsec: 'fa-shield-halved',
    diskfill: 'fa-chart-line',
    drive: 'fa-heart-pulse',
    dns: 'fa-signs-post',
    cert: 'fa-certificate',
    vpn: 'fa-user-secret',
    hardware: 'fa-microchip',
    clock: 'fa-clock',
    reboot: 'fa-rotate-right',
    unit: 'fa-gears',
    weekly: 'fa-calendar-week',
    tailscale: 'fa-network-wired',
    ctrmem: 'fa-memory',
    oom: 'fa-memory',
    immich: 'fa-images',
    downloads: 'fa-download',
    jellyfin: 'fa-play',
    backup: 'fa-box-archive',
    network: 'fa-ethernet',
    router: 'fa-route',
    requests: 'fa-inbox',
    transcode: 'fa-film',
    ai: 'fa-brain',
    internet: 'fa-gauge-high',
    music: 'fa-music',
    signin: 'fa-key',
};

const $ = (id) => document.getElementById(id);
const lasted = (seconds) => (seconds < 60 ? 'under a minute' : uptime(seconds));

/** Rows opened to show their whole message, by key; kept across redraws. */
const expanded = new Set();
const keyOf = (alert) => `${alert.id ?? ''}:${alert.started}:${alert.title}`;
let historyShown = 25;
let loaded = false;

/** One alert, open or closed. A note (the daily summary, a reboot) does not resolve. */
function row(alert) {
    const now = Date.now() / 1000;
    const digest = alert.severity === 'info';
    const open = !alert.resolved;
    let meta;
    if (digest) {
        meta = when(alert.started);
    } else if (open) {
        meta = `since ${when(alert.started)} · ${lasted(now - alert.started)}`;
    } else {
        meta = `${when(alert.started)} – ${when(alert.resolved)} · ${lasted(alert.resolved - alert.started)}`;
    }
    let note = '';
    if (!digest && alert.acked_at) {
        note = `seen by ${esc(alert.acked_by || 'someone')} at ${when(alert.acked_at)}`;
    } else if (alert.reminders) {
        note = `reminded ${alert.reminders === 1 ? 'once' : `${alert.reminders} times`}`;
    }
    const outcome = !open && !digest && alert.resolved_title
        ? `<div class="alert-row__outcome"><i class="fa-solid fa-check"></i>${esc(alert.resolved_title)}</div>` : '';
    const ack = open && !digest && isAdmin() && alert.id != null
        ? `<button type="button" class="link-btn link-btn--quiet alert-row__ack" data-ack="${alert.id}"
               data-acked="${alert.acked_at ? 'true' : 'false'}">${alert.acked_at ? 'Undo' : 'Acknowledge'}</button>` : '';
    const key = keyOf(alert);
    return `
        <div class="alert-row" data-severity="${esc(alert.severity)}" data-open="${open && !digest}"
             data-acked="${Boolean(alert.acked_at)}" data-key="${esc(key)}"${expanded.has(key) ? ' data-expanded' : ''}>
            <span class="alert-row__icon"><i class="fa-solid ${ICONS[alert.kind] || 'fa-bell'}"></i></span>
            <div class="alert-row__body">
                <div class="alert-row__title" role="button" tabindex="0" aria-expanded="${expanded.has(key)}">${esc(alert.title)}${note ? `<span class="alert-row__note">${note}</span>` : ''}</div>
                ${alert.message ? `<div class="alert-row__message">${esc(alert.message)}</div>` : ''}
                ${outcome}
            </div>
            <div class="alert-row__aside">
                <span class="alert-row__when">${meta}</span>
                ${ack}
            </div>
        </div>`;
}

/* An outage that takes many services down at once raises one alert each;
   past a handful they read as one row that opens to show them all. */
const GROUPS = {
    service: (n) => `${n} services are down`,
    offline: (n) => `${n} nodes are offline`,
    checkin: (n) => `${n} check-ins are late or failing`,
};
const GROUP_FROM = 4;

function group(kind, alerts) {
    const key = `group:${kind}`;
    const crit = alerts.some((a) => a.severity === 'crit');
    const since = Math.min(...alerts.map((a) => a.started));
    const names = alerts.map((a) => a.title.replace(/ (is down|is offline)$/, '')).join(', ');
    const open = expanded.has(key);
    return `
        <div class="alert-group">
            <div class="alert-row" data-severity="${crit ? 'crit' : 'warn'}" data-open="true" data-acked="false"
                 data-key="${key}"${open ? ' data-expanded' : ''}>
                <span class="alert-row__icon"><i class="fa-solid ${ICONS[kind]}"></i></span>
                <div class="alert-row__body">
                    <div class="alert-row__title" role="button" tabindex="0" aria-expanded="${open}">${GROUPS[kind](alerts.length)}</div>
                    <div class="alert-row__message">${esc(names)}</div>
                </div>
                <div class="alert-row__aside">
                    <span class="alert-row__when">since ${when(since)}</span>
                    <span class="alert-group__toggle" aria-hidden="true"><i class="fa-solid fa-chevron-down"></i></span>
                </div>
            </div>
            <div class="alert-group__rows">${alerts.map(row).join('')}</div>
        </div>`;
}

/** Active alerts in order, with any large same-kind set folded into one row
    where its first member stood. */
function activeRows() {
    const byKind = {};
    for (const a of active) (byKind[a.kind] ||= []).push(a);
    const done = new Set();
    return active.map((a) => {
        const set = byKind[a.kind];
        if (!GROUPS[a.kind] || set.length < GROUP_FROM) return row(a);
        if (done.has(a.kind)) return '';
        done.add(a.kind);
        return group(a.kind, set);
    }).join('');
}

/** A click on a row (not its button) shows or hides the rest of its message. */
function toggleRow(event) {
    if (event.target.closest('button, a')) return;
    const item = event.target.closest('.alert-row');
    if (!item) return;
    const key = item.dataset.key;
    if (expanded.has(key)) expanded.delete(key);
    else expanded.add(key);
    item.toggleAttribute('data-expanded', expanded.has(key));
    item.querySelector('.alert-row__title').setAttribute('aria-expanded', String(expanded.has(key)));
}

function renderHistory() {
    const query = $('history-search').value.trim().toLowerCase();
    const matches = query ? history.filter((alert) =>
        [alert.title, alert.message, alert.resolved_title, alert.kind, alert.severity]
            .some((value) => value?.toLowerCase().includes(query))) : history;
    const empty = query ? 'No matching alerts.' : 'Nothing yet. Alerts appear here once the server raises them.';
    $('history-list').innerHTML = matches.length ? matches.slice(0, historyShown).map(row).join('')
        : `<div class="alert-empty">${empty}</div>`;
    const remaining = Math.max(0, matches.length - historyShown);
    $('history-more').hidden = !remaining;
    $('history-more').textContent = `Show ${Math.min(25, remaining)} more`;
}

function render() {
    if (!loaded) return;
    $('active-list').innerHTML = active.length
        ? activeRows()
        : '<div class="alert-empty"><i class="fa-solid fa-circle-check"></i>All clear</div>';
    renderHistory();

    const crit = active.some((a) => a.severity === 'crit');
    $('stat-active').textContent = String(active.length);
    $('stat-active-foot').textContent = active.length
        ? active[0].title + (active.length > 1 ? ` and ${active.length - 1} more` : '')
        : 'All clear';
    $('stat-active-card').dataset.tone = active.length ? (crit ? 'crit' : 'warn') : 'ok';

    const dayAgo = Date.now() / 1000 - 86400;
    $('stat-day').textContent = String(history.filter((a) => a.severity !== 'info' && a.started >= dayAgo).length);

    renderDelivery();
}

const channelReady = (name) => {
    const c = settings[name];
    return c.enabled && (name === 'ntfy' ? Boolean(c.url) : Boolean(c.has_token && c.chat_id));
};

function renderDelivery() {
    if (!settings) return;
    const ready = Object.keys(CHANNEL_NAMES).filter(channelReady);
    const outcomes = ready.map((name) => settings.status?.[name]).filter(Boolean);
    const failed = ready.filter((name) => settings.status?.[name] && !settings.status[name].ok);
    const latest = Math.max(0, ...outcomes.map((o) => o.at));

    $('stat-delivery').textContent = ready.length ? ready.map((n) => CHANNEL_NAMES[n]).join(' + ') : 'Off';
    $('stat-delivery-card').dataset.tone = !ready.length ? '' : failed.length ? 'crit' : 'ok';
    $('stat-delivery-foot').textContent = !ready.length ? 'Set up a channel in Settings'
        : failed.length ? `${failed.map((n) => CHANNEL_NAMES[n]).join(' and ')} failed last time`
            : latest ? `Last sent ${when(latest)}` : 'Nothing sent yet';
}

async function loadAlerts() {
    try {
        ({ active, history } = await getJson('/api/alerts'));
        loaded = true;
        render();
    } catch (err) {
        if (!loaded) $('stat-active-foot').textContent = 'Unable to load alerts';
        console.error('Alerts request failed:', err);
    }
}

async function loadSettings() {
    if (!isAdmin()) return;   // notification settings are admin-only
    try {
        settings = await getJson('/api/settings/notifications');
        renderDelivery();
    } catch (err) {
        if (!settings) $('stat-delivery-foot').textContent = 'Unable to load channels';
        console.error('Notification settings request failed:', err);
    }
}

async function send(path, method, body) {
    const response = await api(path, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `the server answered ${response.status}`);
    return data;
}

async function toggleAck(event) {
    const button = event.target.closest('[data-ack]');
    if (!button) return;
    button.disabled = true;
    try {
        await send(`/api/alerts/${button.dataset.ack}/ack`, button.dataset.acked === 'true' ? 'DELETE' : 'POST', {});
        await loadAlerts();
    } catch (err) {
        button.disabled = false;
        toast(`Could not change it: ${err.message}`, { tone: 'crit' });
    }
}

async function start() {
    if (!await ensureAuthenticated()) return;

    mountShell();
    $('active-list').addEventListener('click', toggleAck);
    for (const list of ['active-list', 'history-list']) {
        $(list).addEventListener('click', toggleRow);
        $(list).addEventListener('keydown', (event) => {
            if (!event.target.matches('.alert-row__title') || !['Enter', ' '].includes(event.key)) return;
            event.preventDefault();
            toggleRow(event);
        });
    }
    $('history-search').addEventListener('input', () => {
        historyShown = 25;
        if (loaded) renderHistory();
    });
    $('history-more').addEventListener('click', () => {
        historyShown += 25;
        render();
    });

    await Promise.all([loadAlerts(), loadSettings()]);

    connectStream({
        // Active alerts arrive on the stream; history and delivery status
        // change with them, so those are fetched again.
        alerts: (list) => {
            loaded = true;
            active = list;
            render();
            loadAlerts();
            loadSettings();
        },
    });

    // Keeps "since" durations current.
    setInterval(render, 30000);
}

start();
