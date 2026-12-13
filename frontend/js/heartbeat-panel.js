/* The "Heartbeat" panel on the Alerts page (admins only): a ping URL from
   healthchecks.io or similar that the server calls every minute after its
   alert checks have run. Server: backend/heartbeat.py. The saved URL is never
   sent back here, only its host. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { ago } from './format.js';

const $ = (id) => document.getElementById(id);

function render(s) {
    const line = $('heartbeat-status');
    const st = s.status;
    if (!s.has_url) {
        line.dataset.tone = '';
        line.textContent = 'Not set up.';
    } else if (!s.enabled) {
        line.dataset.tone = 'warn';
        line.textContent = `Off. Saved for ${s.host}.`;
    } else if (st.ok === null) {
        line.dataset.tone = '';
        line.textContent = `On, pinging ${s.host}. The first ping goes out within a minute.`;
    } else if (st.ok) {
        line.dataset.tone = 'ok';
        line.textContent = `Pinging ${s.host} · last ping ${ago(Date.now() / 1000 - st.at)}`;
    } else {
        line.dataset.tone = 'crit';
        line.textContent = `The last ping to ${s.host} failed ${ago(Date.now() / 1000 - st.at)}: ${st.error}`
            + (st.last_ok ? ` (last good one ${ago(Date.now() / 1000 - st.last_ok)})` : '');
    }
    $('heartbeat-enabled').checked = s.enabled;
    $('heartbeat-remove').hidden = !s.has_url;
    $('heartbeat-url').placeholder = s.has_url ? `Saved (${s.host})` : 'https://hc-ping.com/…';
    if (!s.has_url) $('heartbeat-setup').open = true;
}

async function load() {
    try {
        render(await getJson('/api/settings/heartbeat'));
    } catch (err) {
        console.error('Heartbeat request failed:', err);
    }
}

function formStatus(message, ok = false) {
    const el = $('heartbeat-form-status');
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

async function save(body, message) {
    try {
        render(await send('/api/settings/heartbeat', 'PUT', body));
    } catch (err) {
        formStatus(err.message);
        return;
    }
    formStatus('');
    $('heartbeat-url').value = '';
    toast(message, { tone: 'ok' });
}

export function startHeartbeatPanel() {
    $('heartbeat-test').addEventListener('click', async () => {
        formStatus('Sending…', true);
        try {
            const r = await send('/api/heartbeat/test', 'POST', { url: $('heartbeat-url').value.trim() });
            formStatus(`${r.host} took the ping. Its check should show it now.`, true);
        } catch (err) {
            formStatus(err.message);
        }
    });
    $('heartbeat-form').addEventListener('submit', (event) => {
        event.preventDefault();
        const url = $('heartbeat-url').value.trim();
        save({ enabled: $('heartbeat-enabled').checked, url: url || null }, 'Heartbeat saved');
    });
    $('heartbeat-remove').addEventListener('click', () => {
        if (window.confirm('Remove the saved ping URL? The heartbeat stops, and the outside check will alert.')) {
            save({ enabled: false, url: '' }, 'Heartbeat removed');
        }
    });
    load();
    setInterval(load, 30000);
}
