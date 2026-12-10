/* The "Drive health" panel on the Alerts page: every drive Scrutiny reports,
   and (for admins) where to find Scrutiny. Server: backend/scrutiny.py. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { ago } from './format.js';
import { driveRow } from './drives.js';
import { isAdmin } from './role.js';

const $ = (id) => document.getElementById(id);
let filled = false;

function render(data) {
    const { status, drives } = data;
    const line = $('drives-status');
    const failing = drives.filter((d) => d.failing).length;
    const checked = status.checked ? ` · checked ${ago(Date.now() / 1000 - status.checked)}` : '';
    if (!status.configured) {
        line.dataset.tone = '';
        line.textContent = isAdmin() ? 'Not connected. Point it at your Scrutiny below.'
            : 'Not connected to Scrutiny yet.';
    } else if (status.ok === false) {
        line.dataset.tone = 'crit';
        line.textContent = `Scrutiny is not answering: ${status.error}${drives.length ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        line.dataset.tone = '';
        line.textContent = 'Reading Scrutiny…';
    } else if (!drives.length) {
        line.dataset.tone = 'warn';
        line.textContent = `Scrutiny answered but reports no drives yet${checked}`;
    } else {
        line.dataset.tone = failing ? 'crit' : 'ok';
        line.textContent = (failing ? `${failing} of ${drives.length} drives failing`
            : `All ${drives.length} drive${drives.length === 1 ? '' : 's'} passing`) + checked;
    }
    // Failing first, then by machine; drives without a host ID last.
    const sorted = [...drives].sort((a, b) => (b.failing - a.failing)
        || (!(a.node || a.host) - !(b.node || b.host))
        || (a.node || a.host).localeCompare(b.node || b.host));
    $('drives-list').innerHTML = sorted.map((d) => driveRow(d, { where: true })).join('');
    if (!status.configured && isAdmin()) $('scrutiny-setup').open = true;
}

async function load() {
    try {
        render(await getJson('/api/drives'));
    } catch (err) {
        console.error('Drive health request failed:', err);
    }
}

async function fillForm() {
    try {
        const s = await getJson('/api/settings/scrutiny');
        $('scrutiny-enabled').checked = s.enabled;
        $('scrutiny-url').value = s.url;
        filled = true;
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
    $('scrutiny-setup').addEventListener('toggle', () => {
        if ($('scrutiny-setup').open && !filled) fillForm();
    });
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
        await load();
    });
}

export function startDrivesPanel() {
    if (isAdmin()) {
        mountForm();
        fillForm();
    }
    load();
    setInterval(load, 5 * 60000);
}
