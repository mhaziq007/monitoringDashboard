/* The "Container logs" panel on the Alerts page (admins only): where Dozzle
   is, for the Logs links beside each container in a node's details. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';

const $ = (id) => document.getElementById(id);

function fill(s) {
    $('dozzle-url').value = s.url;
    $('dozzle-match-host').checked = s.match_host;
}

function formStatus(message) {
    const el = $('dozzle-form-status');
    el.hidden = !message;
    el.textContent = message || '';
}

export async function startDozzlePanel() {
    $('dozzle-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        const response = await api('/api/settings/dozzle', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url: $('dozzle-url').value.trim(), match_host: $('dozzle-match-host').checked }),
        });
        const json = await response.json().catch(() => ({}));
        if (!response.ok) {
            formStatus(json.detail || `Failed (${response.status})`);
            return;
        }
        formStatus('');
        fill(json);
        toast(json.url ? 'Dozzle links saved' : 'Dozzle links turned off', { tone: 'ok' });
    });
    try {
        fill(await getJson('/api/settings/dozzle'));
    } catch (err) {
        console.error('Dozzle settings request failed:', err);
    }
}
