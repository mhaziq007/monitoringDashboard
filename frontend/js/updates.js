import { ensureAuthenticated } from './auth.js';
import { mountShell, setLinkState } from './shell.js';
import { isAdmin } from './role.js';
import { api, getJson } from './api.js';
import { esc } from './format.js';

const $ = id => document.getElementById(id);
const base = '/api/updater';
const selected = new Map();
const active = job => !['done', 'failed', 'cancelled'].includes(job.state);
const short = hash => hash?.slice(0, 8) || 'Unknown';
let workers = [];
let busy = false;

function row(w) {
    const status = w.job?.state || (!w.online ? 'Offline' : w.available ? 'Update available'
        : w.fresh && w.candidate === w.revision ? 'Current' : 'Check required');
    return `<article class="worker" data-name="${esc(w.name)}">
        <div class="identity">
            ${w.role === 'agent' ? `<input type="checkbox" aria-label="Select ${esc(w.name)}"
                ${selected.has(w.name) ? 'checked' : ''} ${w.ready ? '' : 'disabled'}>` : ''}
            <div><strong>${esc(w.name)}</strong><small>${esc(w.platform || 'Awaiting connection')}${w.role === 'both' ? ' · Server + agent' : ''}</small></div>
        </div>
        <div><small>Installed</small><code>${esc(short(w.revision))}</code></div>
        <div><small>Release</small>${esc(w.tag || '—')} <small>${w.candidate ? esc(short(w.candidate)) : ''}</small></div>
        <span class="update-state" data-state="${esc(status)}">${esc(status)}</span>
        <div class="update-actions">
            <button class="btn btn--quiet" data-action="check" ${w.online && !w.job ? '' : 'disabled'}>Check</button>
            <button class="btn" data-action="install" ${w.ready ? '' : 'disabled'}>Update</button>
            <button class="icon-btn" ${w.job ? 'disabled' : ''} data-action="revoke" title="Revoke worker" aria-label="Revoke ${esc(w.name)}"><i class="fa-solid fa-unlink"></i></button>
        </div></article>`;
}

function render(data) {
    workers = data.workers;
    for (const w of workers) {
        w.job = data.jobs.find(j => active(j) && j.name === w.name);
        w.ready = w.available && w.online && !w.job;
    }
    for (const [name, target] of selected) {
        if (!workers.some(w => w.ready && w.name === name && w.candidate === target)) selected.delete(name);
    }
    const agents = workers.filter(w => w.role === 'agent');
    const server = workers.find(w => w.role !== 'agent');
    $('management').hidden = false;
    $('running').textContent = 'Running commit ' + short(data.server);
    const paint = (id, html) => {
        const el = $(id);
        if (el.dataset.rendered === html) return;
        el.innerHTML = html;
        el.dataset.rendered = html;
    };
    paint('server', server ? row(server) : '<p>Register a server worker below to enable updates.</p>');
    paint('agents', agents.map(row).join('') || '<p>No separate agent workers registered.</p>');
    $('unmanaged').textContent = data.unmanaged.length ? 'Without a worker · ' + data.unmanaged.join(', ') : '';
    $('check-all').disabled = !workers.some(w => w.online && !w.job);
    $('selected').disabled = !selected.size;
    $('install-all').disabled = !agents.some(w => w.ready);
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
        const releases = list.map(w => w.name + ' → ' + w.tag + ' (' + short(w.candidate) + ')');
        if (!confirm('Install and restart these services?\n\n' + releases.join('\n') +
            (list.some(w => w.role !== 'agent') ? '\n\nThe dashboard will briefly disconnect.' : ''))) return;
    }
    await change('/jobs', { action, targets: Object.fromEntries(
        list.map(w => [w.name, action === 'install' ? w.candidate : ''])) });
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
    $('register').onsubmit = event => {
        event.preventDefault();
        perform(async () => {
            const result = await change('/workers', Object.fromEntries(new FormData(event.target)));
            $('secret').hidden = false;
            $('secret').querySelector('input').value = result.token;
            event.target.reset();
        });
    };
    const clearToken = () => {
        $('secret').querySelector('input').value = '';
        $('secret').hidden = true;
    };
    $('dismiss').onclick = clearToken;
    window.addEventListener('pagehide', clearToken);
    $('agents').onchange = event => {
        const name = event.target.closest('.worker').dataset.name;
        if (event.target.checked) selected.set(name, workers.find(w => w.name === name).candidate);
        else selected.delete(name);
        $('agents').dataset.rendered = '';
        $('selected').disabled = !selected.size;
    };
    $('management').onclick = event => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        if (!action) return;
        const name = event.target.closest('.worker').dataset.name;
        if (action === 'revoke') {
            if (confirm('Revoke access for ' + name + '? A running installation may still finish.')) {
                perform(() => change('/workers/' + encodeURIComponent(name), undefined, 'DELETE'));
            }
        } else perform(() => submit(action, workers.filter(w => w.name === name)));
    };
    $('check-all').onclick = () => perform(() => submit('check', workers.filter(w => w.online && !w.job)));
    $('selected').onclick = () => perform(() => submit('install', workers.filter(w => selected.has(w.name))));
    $('install-all').onclick = () => perform(() => submit('install', workers.filter(w => w.role === 'agent' && w.ready)));
    await refresh();
    setInterval(refresh, 5000);
}
start();
