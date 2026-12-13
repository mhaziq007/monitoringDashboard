/* The "Agent key" section of the Settings page: make a new key for the agents,
   optionally keeping the old one working for a day while nodes move over.
   Server side: /api/agent-key/* in backend/main.py. */

import { api, getJson, Unauthorized } from './api.js';
import { toast } from './toast.js';
import { esc } from './format.js';
import { copy } from './clipboard.js';

const $ = (id) => document.getElementById(id);
let status = null;
let newKey = '';

const linuxCommand = (key) => `sudo ./scripts/install-agent.sh --key ${key}`;
const windowsCommand = (key) => `.\\scripts\\install-agent.ps1 -Server <dashboard URL> -Key ${key}`;

function clock(epoch) {
    return new Date(epoch * 1000).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

function render() {
    if (!status) return;
    const line = $('agentkey-status');
    if (status.previous_valid_until) {
        const waiting = status.on_old_key;
        line.dataset.tone = waiting.length ? 'warn' : 'ok';
        line.innerHTML = `The old key keeps working until <b>${esc(clock(status.previous_valid_until))}</b>. `
            + (waiting.length
                ? `Still on it: ${waiting.map((h) => `<b>${esc(h)}</b>`).join(', ')}.`
                : 'Every node that has reported since uses the new key.');
    } else {
        line.dataset.tone = '';
        line.textContent = 'Every agent signs its reports with this key. Make a new one if it may have leaked.';
    }

    const result = $('agentkey-result');
    result.hidden = !newKey;
    if (newKey) {
        $('agentkey-linux').textContent = linuxCommand(newKey);
        $('agentkey-windows').textContent = windowsCommand(newKey);
    }
}

async function load() {
    try {
        status = await getJson('/api/agent-key/status');
        render();
    } catch (err) {
        console.error('Agent key status request failed:', err);
    }
}

async function rotate(event) {
    event.preventDefault();
    const keepOld = $('agentkey-keep').checked;
    const warning = keepOld
        ? 'Make a new agent key? The old one keeps working for 24 hours; update every node before then.'
        : 'Make a new agent key and stop the old one now? Every node drops off until it has the new key.';
    if (!window.confirm(warning)) return;

    const button = $('agentkey-submit');
    button.disabled = true;
    try {
        const response = await api('/api/agent-key/rotate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ current_password: $('agentkey-password').value, keep_old_hours: keepOld ? 24 : 0 }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || `the server answered ${response.status}`);
        newKey = data.agent_auth_key;
        status = data;
        $('agentkey-password').value = '';
        render();
        toast('New agent key made. Update each node with the command below.', { tone: 'ok' });
    } catch (err) {
        if (err instanceof Unauthorized) return window.location.reload();
        toast(`Could not make a new key: ${err.message}`, { tone: 'crit' });
    } finally {
        button.disabled = false;
    }
}

export function startAgentKeyPanel() {
    $('agentkey-form').addEventListener('submit', rotate);
    for (const [button, target] of [['agentkey-copy-linux', 'agentkey-linux'], ['agentkey-copy-windows', 'agentkey-windows']]) {
        $(button).addEventListener('click', async () => {
            toast(await copy($(target).textContent) ? 'Command copied' : 'Could not copy; select the command instead',
                { tone: 'ok' });
        });
    }
    load();
    setInterval(load, 30000);   // nodes move off the old key as they report
}
