/* Settings → Jellyfin: where it is, its API key (never sent back), who sees
   what is playing, and libraries left out of Recently added. Server:
   backend/api_media.py. */

import { getJson } from './api.js';
import { toast } from './toast.js';
import { esc } from './format.js';
import { send, statusLine } from './settings-form.js';

const $ = (id) => document.getElementById(id);
const status = (message, ok) => statusLine($('jellyfin-form-status'), message, ok);
let hidden = [];

function libraries(list) {
    $('jellyfin-libraries-field').hidden = !list.length;
    $('jellyfin-libraries').innerHTML = list.map((lib) => `<label class="check">
        <input type="checkbox" value="${esc(lib.id)}"${hidden.includes(lib.id) ? ' checked' : ''}>
        <span>${esc(lib.name)}</span></label>`).join('');
}

function fill(s) {
    $('jellyfin-enabled').checked = s.enabled;
    $('jellyfin-url').value = s.url;
    $('jellyfin-key').value = '';
    $('jellyfin-key-hint').hidden = !s.has_key;
    $('jellyfin-show').value = s.show;
    hidden = s.hidden_libraries;
    libraries(s.libraries || []);
}

function typed() {
    const body = { url: $('jellyfin-url').value.trim() };
    const key = $('jellyfin-key').value.trim();
    if (key) body.key = key;
    return body;
}

export function startJellyfinSettings() {
    $('jellyfin-test').addEventListener('click', async () => {
        status('Testing…', true);
        try {
            const r = await send('/api/jellyfin/test', 'POST', typed());
            status(`Connected to ${r.server || 'Jellyfin'} (${r.version}): ${r.libraries.length} libraries, `
                + `${r.playing} playing now.`, true);
            libraries(r.libraries);
        } catch (err) {
            status(err.message);
        }
    });
    $('jellyfin-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        const left = [...$('jellyfin-libraries').querySelectorAll('input:checked')].map((i) => i.value);
        try {
            fill(await send('/api/settings/jellyfin', 'PUT', {
                ...typed(), enabled: $('jellyfin-enabled').checked, show: $('jellyfin-show').value,
                hidden_libraries: left,
            }));
        } catch (err) {
            status(err.message);
            return;
        }
        status('');
        toast('Jellyfin settings saved', { tone: 'ok' });
    });
    getJson('/api/settings/jellyfin').then(fill)
        .catch((err) => console.error('Jellyfin settings request failed:', err));
}
