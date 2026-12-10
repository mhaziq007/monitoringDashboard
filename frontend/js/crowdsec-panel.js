/* CrowdSec section of the Security page: the bans CrowdSec holds, new bans per
   hour, and the settings that connect the dashboard to its local API.
   Admins only (the server refuses everyone else). */

import { api, getJson } from './api.js';
import { esc, ago } from './format.js';
import { toast } from './toast.js';

const $ = (id) => document.getElementById(id);
const FIRST_ROWS = 20;   // rows drawn in the bans table at first; the filter searches all the server sent

let data = null;
let formOpen = false;
let shown = FIRST_ROWS;

function left(until) {
    if (!until) return '—';
    const s = Math.max(0, until - Date.now() / 1000);
    if (s < 3600) return `${Math.ceil(s / 60)} min`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
    return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
}

/** "crowdsecurity/ssh-bf" -> "ssh-bf", full name in the tooltip. */
const shortScenario = (name) => (name || 'unknown').split('/').pop();

const hourLabel = (seconds) => new Date(seconds * 1000)
    .toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

function renderState() {
    const status = data.status;
    const el = $('cs-state');
    const label = el.querySelector('span');
    if (!status.configured) {
        el.dataset.state = 'offline';
        label.textContent = 'Not set up';
    } else if (status.ok) {
        el.dataset.state = 'online';
        label.textContent = 'Connected';
    } else if (status.ok === false) {
        el.dataset.state = 'alert';
        label.textContent = 'Not answering';
    } else {
        el.dataset.state = 'offline';
        label.textContent = 'Checking';
    }
    el.title = status.error || (status.checked ? `Checked ${ago(Date.now() / 1000 - status.checked)}` : '');
    $('cs-sub').textContent = status.configured && status.ok === false
        ? `Could not read bans: ${status.error}`
        : 'Bans CrowdSec has made on this server';
}

/** New bans per hour: one accent bar per hour, a tooltip on each. */
function renderBars() {
    const { hours, hour_start: start } = data.history;
    const peak = Math.max(1, ...hours);
    $('cs-bars').innerHTML = hours.map((n, i) => {
        const from = start + i * 3600;
        const tip = `<b>${n} new ban${n === 1 ? '' : 's'}</b><br><span>${hourLabel(from)} – ${hourLabel(from + 3600)}</span>`;
        return `<div class="cs-bars__slot" data-tip="${esc(tip)}">
                    <i style="height: ${n ? Math.max(4, (n / peak) * 100) : 0}%"></i>
                </div>`;
    }).join('') + '<div class="trend__tip" id="cs-tip"></div>';
    $('cs-bars').setAttribute('aria-label',
        `New bans per hour over the last 24 hours: ${data.history.new_24h} in all, at most ${peak} in one hour`);
    $('cs-axis-start').textContent = hourLabel(start);
}

function mountBarTips() {
    const bars = $('cs-bars');
    bars.addEventListener('mouseover', (event) => {
        const slot = event.target.closest('.cs-bars__slot');
        const tip = $('cs-tip');
        if (!slot || !tip) return;
        tip.innerHTML = slot.dataset.tip;
        tip.style.left = `${slot.offsetLeft + slot.offsetWidth / 2}px`;
        tip.style.top = `${slot.offsetTop + slot.offsetHeight - slot.firstElementChild.offsetHeight - 6}px`;
        tip.classList.add('is-visible');
        bars.querySelectorAll('.cs-bars__slot.is-hover').forEach((s) => s.classList.remove('is-hover'));
        slot.classList.add('is-hover');
    });
    bars.addEventListener('mouseleave', () => {
        $('cs-tip')?.classList.remove('is-visible');
        bars.querySelectorAll('.cs-bars__slot.is-hover').forEach((s) => s.classList.remove('is-hover'));
    });
}

function renderBans() {
    const query = $('cs-search').value.trim().toLowerCase();
    const matching = data.bans.filter((b) => !query
        || b.value.toLowerCase().includes(query) || b.scenario.toLowerCase().includes(query)
        || (b.location || '').toLowerCase().includes(query));
    const rows = matching.slice(0, shown);
    $('cs-bans').innerHTML = rows.length ? rows.map((b) => `
        <tr>
            <td><code>${esc(b.value)}</code>${b.scope && b.scope.toLowerCase() !== 'ip' ? ` <span class="cs-muted">${esc(b.scope)}</span>` : ''}${
                b.tried_dashboard ? ' <span class="badge" title="Also failed to sign in to this dashboard in the last 7 days"><i class="fa-solid fa-user-secret"></i>Tried the dashboard</span>' : ''}</td>
            <td>${esc(b.location || '—')}</td>
            <td title="${esc(b.scenario)}">${esc(shortScenario(b.scenario))}</td>
            <td>${esc(b.origin === 'cscli' ? 'manual' : b.origin)}</td>
            <td class="cs-num">${esc(left(b.until))}</td>
        </tr>`).join('')
        : `<tr><td colspan="5" class="cs-empty">${query ? 'No ban matches that filter' : 'No active bans'}</td></tr>`;

    const total = data.active;
    const parts = [`${total} active`];
    if (query) parts.push(`${matching.length} matching`);
    if (rows.length < matching.length) parts.push(`showing ${rows.length}`);
    if (data.bans.length < total) parts.push(`the ${data.bans.length} longest-lasting sent`);
    $('cs-bans-sub').textContent = `Longest remaining first · ${parts.join(' · ')}`;
    const more = $('cs-more');
    more.hidden = rows.length >= matching.length;
    more.textContent = `Show ${Math.min(50, matching.length - rows.length)} more`;
}

function renderScenarios() {
    const list = data.history.scenarios;
    $('cs-scenarios').innerHTML = list.length
        ? `<div class="alert-list" style="padding-bottom: 0">${list.map((s) => `
            <div class="alert-row" data-severity="info" data-open="false">
                <span class="alert-row__icon"><i class="fa-solid fa-crosshairs"></i></span>
                <div class="alert-row__body">
                    <div class="alert-row__title" title="${esc(s.scenario)}">${esc(shortScenario(s.scenario))}</div>
                    <div class="alert-row__meta">${s.count} ban${s.count === 1 ? '' : 's'}</div>
                </div>
            </div>`).join('')}</div>`
        : '<div class="alert-empty"><i class="fa-solid fa-circle-check"></i>No bans in the last 24 hours</div>';
}

function render() {
    renderState();
    const live = data.status.configured && data.status.checked;
    $('cs-stats').hidden = !live;
    $('cs-main').hidden = !live;
    $('cs-scenarios-panel').hidden = !live;
    // Not set up yet: the settings are the whole section.
    $('cs-form').hidden = !(formOpen || !data.status.configured);
    if (!live) return;

    $('cs-active').textContent = String(data.active);
    $('cs-day').textContent = String(data.history.new_24h);
    $('cs-week').textContent = String(data.history.new_7d);
    $('cs-tried').textContent = String(data.tried_dashboard.length);
    $('cs-tried-card').dataset.tone = data.tried_dashboard.length ? 'warn' : '';
    renderBars();
    renderBans();
    renderScenarios();
}

function fillForm() {
    const s = data.settings;
    $('cs-enabled').checked = s.enabled;
    $('cs-url').value = s.url;
    $('cs-key').value = '';
    $('cs-key-hint').hidden = !s.has_key;
    const spike = $('cs-spike');
    if (![...spike.options].some((o) => Number(o.value) === s.spike)) {
        spike.add(new Option(`${s.spike} new bans in 10 minutes`, String(s.spike)));
    }
    spike.value = String(s.spike);
}

function formStatus(message, ok = false) {
    const el = $('cs-form-status');
    el.hidden = !message;
    el.textContent = message || '';
    el.style.color = ok ? 'var(--ok)' : '';
}

async function load() {
    try {
        const first = data === null;
        data = await getJson('/api/crowdsec');
        if (first) fillForm();
        render();
    } catch (err) {
        console.error('CrowdSec request failed:', err);
    }
}

async function send(path, method, body) {
    const response = await api(path, {
        method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(json.detail || `Failed (${response.status})`);
    return json;
}

function mountForm() {
    $('cs-settings-btn').addEventListener('click', () => {
        formOpen = !formOpen || !data?.status.configured;
        formStatus('');
        if (data) {
            fillForm();
            render();
        }
    });

    $('cs-test').addEventListener('click', async () => {
        formStatus('Testing…', true);
        try {
            const result = await send('/api/crowdsec/test', 'POST', { url: $('cs-url').value.trim(), key: $('cs-key').value.trim() });
            formStatus(`Connected. CrowdSec holds ${result.active} active ban${result.active === 1 ? '' : 's'} of its own.`, true);
        } catch (err) {
            formStatus(err.message);
        }
    });

    $('cs-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        const body = { enabled: $('cs-enabled').checked, url: $('cs-url').value.trim(), spike: Number($('cs-spike').value) };
        if ($('cs-key').value.trim()) body.key = $('cs-key').value.trim();
        try {
            await send('/api/settings/crowdsec', 'PUT', body);
        } catch (err) {
            formStatus(err.message);
            return;
        }
        formOpen = false;
        formStatus('');
        toast('CrowdSec settings saved', { tone: 'ok' });
        data = null;   // refill the form from what was saved
        await load();
    });
}

export function startCrowdsec() {
    mountForm();
    mountBarTips();
    $('cs-search').addEventListener('input', () => {
        shown = FIRST_ROWS;
        if (data) renderBans();
    });
    $('cs-more').addEventListener('click', () => {
        shown += 50;
        renderBans();
    });
    load();
    setInterval(load, 60000);
}
