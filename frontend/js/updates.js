import { ensureAuthenticated } from './auth.js';
import { mountShell, setLinkState } from './shell.js';
import { isAdmin } from './role.js';
import { api, getJson } from './api.js';
import { esc } from './format.js';

const $ = id => document.getElementById(id);
const base = '/api/updater';
const selected = new Set();
const active = job => !['done', 'failed', 'cancelled'].includes(job.state);
const short = hash => hash?.slice(0, 8) || 'Unknown';
let devices = [];
let busy = false;

function row(w) {
    const status = w.job?.detail === 'Waiting for signed release check' ? 'Checking before update'
        : w.job?.state || w.reason || (!w.online ? 'Offline' : w.available ? 'Update available'
        : w.fresh ? 'Current' : 'Awaiting check');
    return `<article class="worker" data-name="${esc(w.name)}">
        <div class="identity">
            ${w.role === 'agent' ? `<input type="checkbox" aria-label="Select ${esc(w.name)}"
                ${selected.has(w.name) ? 'checked' : ''} ${w.ready ? '' : 'disabled'}>` : ''}
            <div><strong>${esc(w.name)}</strong><small>${esc(w.platform || 'Awaiting connection')}${w.role === 'both' ? ' · Server + agent' : ''}${w.authenticated ? ' / Signed requests' : ''}</small></div>
        </div>
        <div><small>Installed</small><code>${esc(short(w.revision))}</code></div>
        <div><small>Release</small>${esc(w.tag || '—')} <small>${w.candidate ? esc(short(w.candidate)) : ''}</small>
            ${w.checked ? '<small>Checked ' + esc(new Date(w.checked * 1000).toLocaleTimeString()) + '</small>' : ''}</div>
        <span class="update-state" data-state="${esc(status)}">${esc(status)}</span>
        <div class="update-actions">
            <button class="btn btn--quiet" data-action="check" ${w.online && !w.job && !w.reason ? '' : 'disabled'}>Check</button>
            <button class="btn" data-action="install" ${w.ready ? '' : 'disabled'}>Update</button>
        </div></article>`;
}

function render(data) {
    devices = data.targets;
    for (const w of devices) {
        w.job = data.jobs.find(j => active(j) && j.name === w.name);
        w.eligible = w.role === 'agent' && w.online && !w.reason && (!w.job || w.job.action === 'check');
        w.ready = w.role === 'agent' ? w.eligible && (!w.fresh || w.available || !!w.job)
            : w.online && !w.reason && w.available && !w.job;
    }
    for (const name of selected) {
        if (!devices.some(w => w.ready && w.name === name)) selected.delete(name);
    }
    const agents = devices.filter(w => w.role === 'agent');
    const server = devices.find(w => w.role !== 'agent');
    $('management').hidden = false;
    $('running').textContent = 'Running commit ' + short(data.server);
    const paint = (id, html) => {
        const el = $(id);
        if (el.dataset.rendered === html) return;
        el.innerHTML = html;
        el.dataset.rendered = html;
    };
    paint('server', row(server));
    paint('agents', agents.map(row).join('') || '<p>No other devices have reported yet.</p>');
    $('lan-help').hidden = !agents.some(w => w.reason === 'Update connection required');
    $('upgrade-help').hidden = !agents.some(w => w.reason === 'Upgrade agent once');
    $('check-all').disabled = !devices.some(w => w.online && !w.job && !w.reason);
    $('selected').disabled = !selected.size;
    $('install-all').disabled = !agents.some(w => w.eligible);
    paint('activity', data.jobs.map(j => `<div class="update-log">
        <time>${esc(new Date(j.created * 1000).toLocaleString())}</time>
        <span><b>${esc(j.name)}</b> · ${esc(j.action)} ${esc(j.tag)} · ${esc(j.actor)}</span>
        <span class="update-state" data-state="${esc(j.state)}">${esc(j.state)}</span>
        <span>${esc(j.detail)}</span></div>`).join('') || '<p>No checks or installations yet.</p>');
}

async function refresh() {
    if (busy) return;
    busy = true;
    try {
        render(await getJson(base));
        setLinkState('live');
        $('feedback').textContent = '';
    } catch {
        setLinkState('down');
        $('feedback').textContent = 'Cannot reach the updater. Retrying automatically…';
    } finally {
        busy = false;
    }
}

async function change(path, body, method = 'POST') {
    const response = await api(base + path, {
        method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Check the request and try again.');
    return result;
}

async function submit(action, list) {
    if (!list.length) return;
    if (action === 'install') {
        const releases = list.map(w => w.name + ' → ' + (w.available && !w.job
            ? w.tag + ' (' + short(w.candidate) + ')' : 'Latest signed release if available'));
        if (!confirm('Install updates and restart updated services?\n\n' + releases.join('\n') +
            (list.some(w => w.role !== 'agent') ? '\n\nThe dashboard will briefly disconnect.' : ''))) return;
        if (list.every(w => w.role === 'agent')) action = 'latest';
    }
    await change('/jobs', { action, targets: Object.fromEntries(
        list.map(w => [w.name, action !== 'check' && w.available && !w.job ? w.candidate : ''])) });
}

async function perform(fn) {
    try {
        await fn();
        await refresh();
    } catch (error) {
        window.alert(error.message);
    }
}

async function start() {
    if (!await ensureAuthenticated()) return;
    if (!isAdmin()) return location.replace('index.html');
    mountShell();
    const locationLabel = document.querySelector('.side-location');
    if (locationLabel) locationLabel.textContent = 'Settings / Software updates';
    document.querySelector('.sidebar a[href="settings.html"]')?.setAttribute('aria-current', 'location');
    $('agents').onchange = event => {
        const name = event.target.closest('.worker').dataset.name;
        if (event.target.checked) selected.add(name);
        else selected.delete(name);
        $('agents').dataset.rendered = '';
        $('selected').disabled = !selected.size;
    };
    $('management').onclick = event => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        if (!action) return;
        const name = event.target.closest('.worker').dataset.name;
        perform(() => submit(action, devices.filter(w => w.name === name)));
    };
    $('check-all').onclick = () => perform(() => submit('check', devices.filter(w => w.online && !w.job && !w.reason)));
    $('selected').onclick = () => perform(() => submit('install', devices.filter(w => selected.has(w.name))));
    $('install-all').onclick = () => perform(() => submit('install', devices.filter(w => w.eligible)));
    await refresh();
    setInterval(refresh, 5000);
}
start();
