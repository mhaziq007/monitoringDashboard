/* Settings → Status page: on or off, its title, which services it shows, and
   the secret link to share (a new one ends the old). Server: backend/api_more.py
   (statuspage.py). */

import { getJson } from './api.js';
import { toast } from './toast.js';
import { esc } from './format.js';
import { copy } from './clipboard.js';
import { send, statusLine } from './settings-form.js';

const $ = (id) => document.getElementById(id);

function linkFor(token) {
    // status.html beside this page, wherever the dashboard is served from.
    return token ? new URL(`status.html#${token}`, location.href).href : '';
}

function fill(s) {
    $('statuspage-enabled').checked = s.enabled;
    $('statuspage-title').value = s.title;
    const chosen = new Set(s.services);
    $('statuspage-services').innerHTML = s.available.length ? s.available.map((name) => `
        <label class="check"><input type="checkbox" value="${esc(name)}"${chosen.has(name) ? ' checked' : ''}><span>${esc(name)}</span></label>`)
        .join('') : '<p class="field__hint">No services yet: add them on the Services page.</p>';
    $('statuspage-link').value = linkFor(s.token);
    $('statuspage-link-field').hidden = !s.enabled || !s.token;
}

export function startStatusPageSettings() {
    const status = (message, ok) => statusLine($('statuspage-form-status'), message, ok);
    $('statuspage-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        const body = {
            enabled: $('statuspage-enabled').checked,
            title: $('statuspage-title').value.trim() || 'Our services',
            services: [...$('statuspage-services').querySelectorAll('input:checked')].map((i) => i.value),
        };
        try {
            fill(await send('/api/settings/statuspage', 'PUT', body));
            status('');
            toast(body.enabled ? 'Status page saved' : 'Status page turned off', { tone: 'ok' });
        } catch (err) {
            status(err.message);
        }
    });
    $('statuspage-copy').addEventListener('click', async () => {
        if (await copy($('statuspage-link').value)) toast('Link copied', { tone: 'ok' });
    });
    $('statuspage-new').addEventListener('click', async () => {
        try {
            fill(await send('/api/settings/statuspage/new-link', 'POST', {}));
            toast('New link made: the old one no longer works', { tone: 'ok' });
        } catch (err) {
            status(err.message);
        }
    });
    getJson('/api/settings/statuspage').then(fill).catch((err) => console.error('Status page settings failed:', err));
}
