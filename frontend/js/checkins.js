/* Check-ins: backups and scheduled jobs that call a ping URL when they
   finish. The server alerts when one is late or reports a failure
   (backend/checkins.py). Managed on the Settings page; the Services page
   shows how each is doing (summaryRow). */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { esc, ago } from './format.js';
import { copy } from './clipboard.js';
import { isAdmin } from './role.js';

const EVERY = [[3600, '1 hour'], [21600, '6 hours'], [43200, '12 hours'], [86400, '1 day'], [604800, '1 week']];
const GRACE = [[900, '15 minutes'], [3600, '1 hour'], [21600, '6 hours'], [86400, '1 day']];
const STATES = {
    new: ['Waiting', 'No check-in yet'],
    ok: ['OK', ''],
    late: ['Late', ''],
    failed: ['Failed', ''],
};

const $ = (id) => document.getElementById(id);
let checks = [];

function period(seconds) {
    const known = [...EVERY, ...GRACE].find(([value]) => value === seconds);
    if (known) return known[1];
    const units = [[604800, 'week'], [86400, 'day'], [3600, 'hour'], [60, 'minute']];
    const [size, unit] = units.find(([s]) => seconds % s === 0) || [1, 'second'];
    const n = seconds / size;
    return `${n} ${unit}${n === 1 ? '' : 's'}`;
}

function options(choices, selected) {
    const all = choices.some(([value]) => value === selected) ? choices : [...choices, [selected, period(selected)]];
    return all.map(([value, label]) =>
        `<option value="${value}"${value === selected ? ' selected' : ''}>${esc(label)}</option>`).join('');
}

const pingUrl = (check) => `${window.location.origin}/ping/${check.token}`;

function row(check) {
    const admin = isAdmin();
    const now = Date.now() / 1000;
    const [label] = STATES[check.state] || [check.state];
    const last = check.last_ping == null ? 'No check-in yet'
        : `Last ${check.last_status === 'fail' ? 'reported a failure' : 'checked in'} ${ago(now - check.last_ping)}`;
    return `
        <article class="checkin" data-state="${esc(check.state)}" data-id="${check.id}">
            <span class="status checkin__status"><i class="status__dot"></i><span>${esc(label)}</span></span>
            <div class="checkin__body">
                <div class="checkin__name">${esc(check.name)}</div>
                <div class="checkin__meta">
                    ${admin ? `${esc(last)} · runs every
                    <select data-field="every" aria-label="Runs every">${options(EVERY, check.every)}</select>
                    · alerts when
                    <select data-field="grace" aria-label="Alert when this late">${options(GRACE, check.grace)}</select> late`
                    : `${esc(last)} · runs every ${esc(period(check.every))} · alerts when ${esc(period(check.grace))} late`}
                </div>
                ${check.state === 'failed' && check.last_note ? `<pre class="checkin__note">${esc(check.last_note)}</pre>` : ''}
                ${admin ? `<div class="checkin__url">
                    <code>${esc(pingUrl(check))}</code>
                    <button type="button" class="checkin__copy" data-copy>Copy</button>
                </div>` : ''}
            </div>
            ${admin ? `<button type="button" class="icon-btn icon-btn--danger" data-delete
                    title="Delete this check-in" aria-label="Delete ${esc(check.name)}">
                <i class="fa-solid fa-trash-can"></i>
            </button>` : ''}
        </article>`;
}

/** One line for the Services page, laid out like a service: state, name, last report. */
export function summaryRow(check) {
    const now = Date.now() / 1000;
    const [label] = STATES[check.state] || [check.state];
    const last = check.last_ping == null ? 'no check-in yet'
        : `${check.last_status === 'fail' ? 'failed' : 'in'} ${ago(now - check.last_ping)}`;
    const bad = check.state === 'late' || check.state === 'failed';
    return `
        <div class="svc" data-state="${bad ? 'down' : 'up'}"
             title="Runs every ${esc(period(check.every))}; alerts when ${esc(period(check.grace))} late">
            <i class="svc__icon fa-solid fa-clock-rotate-left" aria-hidden="true"></i>
            <span class="svc__name">${esc(check.name)}</span>
            <span class="svc__meta">${bad ? `<span data-tone="crit">${esc(label)}</span> · ` : ''}${esc(last)}</span>
        </div>`;
}

function render() {
    const list = $('checkin-list');
    $('checkin-empty').hidden = checks.length > 0;
    // Leave the list alone while one of its selects is open or focused.
    if (list.contains(document.activeElement) && document.activeElement.tagName === 'SELECT') return;
    const html = checks.map(row).join('');
    if (list.dataset.html !== html) {
        list.innerHTML = html;
        list.dataset.html = html;
    }
}

async function load() {
    try {
        checks = await getJson('/api/checkins');
        render();
    } catch (err) {
        console.error('Check-ins request failed:', err);
    }
}

async function send(path, method, body) {
    const response = await api(path, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        throw new Error(data.detail || (response.status === 405
            ? 'the dashboard server is running older code; run scripts/update.sh on it'
            : `the server answered ${response.status}`));
    }
    return data;
}

async function add(event) {
    event.preventDefault();
    const name = $('checkin-name').value.trim();
    try {
        const check = await send('/api/checkins', 'POST', {
            name,
            every: Number($('checkin-every').value),
            grace: Number($('checkin-grace').value),
        });
        $('checkin-form').reset();
        await load();
        const copied = await copy(pingUrl(check));
        toast(copied ? `Added ${check.name}. Its ping URL is copied; call it from the job when it finishes.`
            : `Added ${check.name}. Call its ping URL from the job when it finishes.`, { tone: 'ok' });
    } catch (err) {
        toast(`Could not add the check-in: ${err.message}`, { tone: 'crit' });
    }
}

async function onClick(event) {
    const item = event.target.closest('.checkin');
    const check = item && checks.find((c) => String(c.id) === item.dataset.id);
    if (!check) return;
    if (event.target.closest('[data-copy]')) {
        toast(await copy(pingUrl(check)) ? 'Ping URL copied' : 'Could not copy; select the URL instead',
            { tone: 'ok' });
    } else if (event.target.closest('[data-delete]')) {
        if (!window.confirm(`Delete ${check.name}? Its ping URL stops working.`)) return;
        try {
            await send(`/api/checkins/${check.id}`, 'DELETE');
            await load();
        } catch (err) {
            toast(`Could not delete: ${err.message}`, { tone: 'crit' });
        }
    }
}

async function onChange(event) {
    const select = event.target.closest('select[data-field]');
    const item = select?.closest('.checkin');
    if (!item) return;
    select.blur();   // lets the list refresh again
    try {
        await send(`/api/checkins/${item.dataset.id}`, 'PUT', { [select.dataset.field]: Number(select.value) });
        await load();
    } catch (err) {
        toast(`Could not save: ${err.message}`, { tone: 'crit' });
    }
}

/** The Settings page: add, change and delete check-ins, and copy their ping URLs. */
export function startCheckins() {
    $('checkin-every').innerHTML = options(EVERY, 86400);
    $('checkin-grace').innerHTML = options(GRACE, 3600);
    $('checkin-form').addEventListener('submit', add);
    $('checkin-list').addEventListener('click', onClick);
    $('checkin-list').addEventListener('change', onChange);
    load();
    setInterval(load, 30000);
}
