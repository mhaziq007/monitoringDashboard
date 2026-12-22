/* Drive health: every drive the agents report (the Health page).
   Server: backend/drives.py. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { ago } from './format.js';
import { isAdmin } from './role.js';
import { driveRow } from './drives.js';

const $ = (id) => document.getElementById(id);

function render({ status, drives, problems }) {
    const line = $('drives-status');
    const failing = drives.filter((d) => d.failing).length;
    const warned = drives.filter((d) => d.status === 'warning').length;
    const checked = status.checked ? ` · checked ${ago(Date.now() / 1000 - status.checked)}` : '';
    if (!drives.length) {
        line.dataset.tone = '';
        line.textContent = 'No agent has reported a drive yet.';
    } else {
        line.dataset.tone = failing ? 'crit' : warned ? 'warn' : 'ok';
        line.textContent = (failing ? `${failing} of ${drives.length} drives failing`
            : warned ? `${warned} of ${drives.length} drives with a warning`
            : `All ${drives.length} drive${drives.length === 1 ? '' : 's'} passing`) + checked;
    }
    // The server puts problems first, then sorts by node.
    $('drives-list').innerHTML = drives.map((d) => driveRow(d, { where: true, actions: isAdmin() })).join('');

    const missing = $('drives-problems');
    missing.hidden = !problems.length;
    missing.textContent = problems.map((p) => `${p.node}: ${p.error}`).join(' · ');
}

async function load() {
    try {
        render(await getJson('/api/drives'));
    } catch (err) {
        console.error('Drive health request failed:', err);
    }
}

async function send(path, body) {
    const response = await api(path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(json.detail || `Failed (${response.status})`);
}

async function act(button) {
    const { driveAction: action, node, id } = button.dataset;
    button.disabled = true;
    try {
        if (action === 'remove') await send('/api/drives/remove', { node, id });
        else await send('/api/drives/accept', { node, id, accepted: action === 'accept' });
    } catch (err) {
        toast(err.message);
    }
    await load();
}

export function startDrivesPanel() {
    $('drives-list').addEventListener('click', (event) => {
        const button = event.target.closest('[data-drive-action]');
        if (button) act(button);
    });
    load();
    setInterval(load, 5 * 60000);
}
