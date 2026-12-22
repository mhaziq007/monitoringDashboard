/* Drive health: every drive the agents or Scrutiny report (the Health page),
   which of the two is used and where Scrutiny is (the Settings page). Server:
   backend/drives.py, backend/scrutiny.py. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { ago, esc } from './format.js';
import { isAdmin } from './role.js';
import { driveRow } from './drives.js';

const $ = (id) => document.getElementById(id);

function render(data) {
    const { status, drives } = data;
    const agents = data.source === 'agents';
    const warned = drives.filter((d) => d.status === 'warning').length;
    const line = $('drives-status');
    const failing = drives.filter((d) => d.failing).length;
    const checked = status.checked ? ` · checked ${ago(Date.now() / 1000 - status.checked)}` : '';
    if (!status.configured) {
        line.dataset.tone = '';
        line.textContent = 'Not connected to Scrutiny.';
    } else if (status.ok === false) {
        line.dataset.tone = 'crit';
        line.textContent = `Scrutiny is not answering: ${status.error}${drives.length ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        line.dataset.tone = '';
        line.textContent = 'Reading Scrutiny…';
    } else if (agents && !drives.length) {
        line.dataset.tone = '';
        line.textContent = 'No agent has reported a drive yet.';
    } else if (!drives.length) {
        line.dataset.tone = 'warn';
        line.textContent = `Scrutiny answered but reports no drives yet${checked}`;
    } else {
        line.dataset.tone = failing ? 'crit' : warned ? 'warn' : 'ok';
        line.textContent = (failing ? `${failing} of ${drives.length} drives failing`
            : warned ? `${warned} of ${drives.length} drives with a warning`
            : `All ${drives.length} drive${drives.length === 1 ? '' : 's'} passing`) + checked;
    }
    // Failing first, then by machine; drives without a host ID last.
    const sorted = [...drives].sort((a, b) => (b.failing - a.failing)
        || ((b.status === 'warning') - (a.status === 'warning'))
        || (!(a.node || a.host) - !(b.node || b.host))
        || (a.node || a.host).localeCompare(b.node || b.host));
    $('drives-list').innerHTML = sorted.map((d) => driveRow(d, { where: true, actions: agents && isAdmin() })).join('');
    renderExtras(data);
}

/** Nodes that could not check their drives, and where the two sources differ. */
function renderExtras({ problems = [], compare = null, source }) {
    const missing = $('drives-problems');
    missing.hidden = !problems.length;
    missing.textContent = problems.map((p) => `${p.node}: ${p.error}`).join(' · ');

    const box = $('drives-compare');
    box.hidden = !compare;
    if (!compare) return;
    $('drives-compare-title').textContent = compare.length
        ? `Agents and Scrutiny differ on ${compare.length} drive${compare.length === 1 ? '' : 's'}`
        : 'Agents and Scrutiny agree on every drive';
    $('drives-compare-list').innerHTML = compare.map((d) => `
        <div class="ctr">
            <span class="ctr__main">
                <span class="ctr__name"><b>${esc(d.node)}</b> · /dev/${esc(d.name)}</span>
                <span class="ctr__image">Scrutiny: ${esc(d.scrutiny)}</span>
                <span class="ctr__image">Agent: ${esc(d.agent)}</span>
            </span>
        </div>`).join('') || `<p class="field__hint">Alerts come from ${source === 'agents' ? 'the agents' : 'Scrutiny'}.</p>`;
}

async function act(button) {
    const { driveAction: action, node, id } = button.dataset;
    button.disabled = true;
    try {
        if (action === 'remove') await send('/api/drives/remove', 'POST', { node, id });
        else await send('/api/drives/accept', 'POST', { node, id, accepted: action === 'accept' });
    } catch (err) {
        toast(err.message);
    }
    await load();
}

async function load() {
    try {
        render(await getJson('/api/drives'));
    } catch (err) {
        console.error('Drive health request failed:', err);
    }
}

async function fillSource() {
    try {
        const s = await getJson('/api/settings/drives');
        $('drives-source').value = s.source;
        $('drives-source').disabled = !s.scrutiny;
        $('drives-source-hint').textContent = s.scrutiny
            ? 'While Scrutiny is connected, the Health page lists where the two differ.'
            : 'Scrutiny is not connected, so the agents are used.';
    } catch (err) {
        console.error('Drive settings request failed:', err);
    }
}

function mountSource() {
    $('drives-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        const line = $('drives-form-status');
        line.hidden = true;
        try {
            await send('/api/settings/drives', 'PUT', { source: $('drives-source').value });
            toast('Drive health settings saved', { tone: 'ok' });
        } catch (err) {
            line.hidden = false;
            line.textContent = err.message;
        }
        fillSource();
    });
}

async function fillForm() {
    try {
        const s = await getJson('/api/settings/scrutiny');
        $('scrutiny-enabled').checked = s.enabled;
        $('scrutiny-url').value = s.url;
    } catch (err) {
        console.error('Scrutiny settings request failed:', err);
    }
}

function formStatus(message, ok = false) {
    const el = $('scrutiny-form-status');
    el.hidden = !message;
    el.textContent = message || '';
    el.style.color = ok ? 'var(--ok)' : '';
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
    $('scrutiny-test').addEventListener('click', async () => {
        formStatus('Testing…', true);
        try {
            const r = await send('/api/scrutiny/test', 'POST', { url: $('scrutiny-url').value.trim() });
            formStatus(`Connected. Scrutiny reports ${r.drives} drive${r.drives === 1 ? '' : 's'}`
                + `${r.failing ? `, ${r.failing} failing` : ''}.`, true);
        } catch (err) {
            formStatus(err.message);
        }
    });
    $('scrutiny-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            await send('/api/settings/scrutiny', 'PUT',
                { enabled: $('scrutiny-enabled').checked, url: $('scrutiny-url').value.trim() });
        } catch (err) {
            formStatus(err.message);
            return;
        }
        formStatus('');
        toast('Scrutiny settings saved', { tone: 'ok' });
        fillSource();
    });
}

/** The Health page: the drives and their verdicts. */
export function startDrivesPanel() {
    $('drives-list').addEventListener('click', (event) => {
        const button = event.target.closest('[data-drive-action]');
        if (button) act(button);
    });
    load();
    setInterval(load, 5 * 60000);
}

/** The Settings page (admins): which source is used, and where Scrutiny is. */
export function startScrutinySettings() {
    mountSource();
    fillSource();
    mountForm();
    fillForm();
}
