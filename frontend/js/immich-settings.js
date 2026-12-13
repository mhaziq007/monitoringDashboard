/* Where Immich is, its API key and who sees the photo frame (Settings page).
   The key is never sent back: the server only says whether one is saved.
   Server: backend/api_media.py. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';

const $ = (id) => document.getElementById(id);

function formStatus(message, ok = false) {
    const el = $('immich-form-status');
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

function fill(s) {
    $('immich-enabled').checked = s.enabled;
    $('immich-url').value = s.url;
    $('immich-key').value = '';
    $('immich-key-hint').hidden = !s.has_key;
    $('immich-photos').value = s.photos;
}

/** What the form says; a blank key keeps the saved one. */
function typed() {
    const body = { url: $('immich-url').value.trim() };
    const key = $('immich-key').value.trim();
    if (key) body.key = key;
    return body;
}

export function startImmichSettings() {
    $('immich-test').addEventListener('click', async () => {
        formStatus('Testing…', true);
        try {
            const r = await send('/api/immich/test', 'POST', typed());
            const notes = r.notes.length ? ` Note: ${r.notes.join('; ')}.` : '';
            formStatus(`Connected to Immich ${r.version}.${r.photos ? '' : ' It found no photos to show.'}${notes}`, true);
        } catch (err) {
            formStatus(err.message);
        }
    });
    $('immich-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            fill(await send('/api/settings/immich', 'PUT',
                { ...typed(), enabled: $('immich-enabled').checked, photos: $('immich-photos').value }));
        } catch (err) {
            formStatus(err.message);
            return;
        }
        formStatus('');
        toast('Immich settings saved', { tone: 'ok' });
    });
    getJson('/api/settings/immich').then(fill)
        .catch((err) => console.error('Immich settings request failed:', err));
}
