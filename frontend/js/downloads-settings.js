/* Settings → Downloads: the Arr apps (a row each), qBittorrent, who sees
   download names, and whether and when a stalled download alerts. Keys and passwords are
   never sent back; a blank one keeps what is saved. Server:
   backend/api_downloads.py. */

import { getJson } from './api.js';
import { toast } from './toast.js';
import { esc } from './format.js';
import { send, statusLine } from './settings-form.js';

const $ = (id) => document.getElementById(id);
const status = (message, ok) => statusLine($('downloads-form-status'), message, ok);

const LABELS = { sonarr: 'Sonarr', radarr: 'Radarr', lidarr: 'Lidarr', readarr: 'Readarr', whisparr: 'Whisparr',
    prowlarr: 'Prowlarr', bazarr: 'Bazarr' };
const PORTS = { sonarr: 8989, radarr: 7878, lidarr: 8686, readarr: 8787, whisparr: 6969, prowlarr: 9696, bazarr: 6767 };

function row(app) {
    const div = document.createElement('div');
    div.className = 'arr-row';
    div.dataset.kind = app.kind;
    if (app.id) div.dataset.id = app.id;
    const label = LABELS[app.kind];
    div.innerHTML = `
        <label class="arr-row__kind check"><input type="checkbox" class="arr-enabled"${app.enabled === false ? '' : ' checked'}
            aria-label="Read ${esc(label)}"><span>${esc(label)}</span></label>
        <input type="text" class="arr-name" maxlength="40" placeholder="Name" value="${esc(app.name || label)}" aria-label="Name">
        <input type="url" class="arr-url" placeholder="http://192.168.0.10:${PORTS[app.kind]}" value="${esc(app.url || '')}"
            aria-label="${esc(label)} URL">
        <input type="password" class="arr-key" autocomplete="off" aria-label="${esc(label)} API key"
            placeholder="${app.has_key ? 'Key saved; blank keeps it' : 'API key'}">
        <button type="button" class="icon-btn arr-test" title="Test" aria-label="Test ${esc(label)}"><i class="fa-solid fa-plug"></i></button>
        <button type="button" class="icon-btn icon-btn--danger arr-remove" title="Remove" aria-label="Remove ${esc(label)}"><i class="fa-solid fa-trash"></i></button>
        <p class="arr-row__status" aria-live="polite"></p>`;
    return div;
}

/** One row as the server takes it: no key unless one was typed. */
function rowValue(div) {
    const app = {
        kind: div.dataset.kind,
        name: div.querySelector('.arr-name').value.trim(),
        url: div.querySelector('.arr-url').value.trim(),
        enabled: div.querySelector('.arr-enabled').checked,
    };
    if (div.dataset.id) app.id = div.dataset.id;
    const key = div.querySelector('.arr-key').value.trim();
    if (key) app.key = key;
    return app;
}

function fill(s) {
    const list = $('arr-apps');
    list.replaceChildren(...s.apps.map(row));
    const q = s.qbit;
    $('qbit-enabled').checked = q.enabled;
    $('qbit-url').value = q.url;
    $('qbit-username').value = q.username;
    $('qbit-password').value = '';
    $('qbit-key').value = '';
    $('qbit-password-hint').hidden = !q.has_password;
    $('qbit-key-hint').hidden = !q.has_key;
    const stalled = $('qbit-stalled');
    if (![...stalled.options].some((o) => Number(o.value) === s.stalled_hours)) {
        stalled.add(new Option(`${s.stalled_hours} hours`, String(s.stalled_hours)));
    }
    stalled.value = String(s.stalled_hours);
    $('downloads-titles').value = s.titles;
    $('qbit-stalled-alert').value = s.stalled_alert || 'notify';
    $('arr-alert').value = s.arr_alert || 'notify';
    stalled.disabled = $('qbit-stalled-alert').value === 'off';
}

function qbitTyped() {
    const q = { url: $('qbit-url').value.trim(), username: $('qbit-username').value.trim() };
    const password = $('qbit-password').value;
    const key = $('qbit-key').value.trim();
    if (password) q.password = password;
    if (key) q.key = key;
    return q;
}

export function startDownloadsSettings() {
    $('qbit-stalled-alert').addEventListener('change', (event) => {
        $('qbit-stalled').disabled = event.target.value === 'off';
    });
    $('arr-add').addEventListener('click', () => {
        const div = row({ kind: $('arr-add-kind').value });
        $('arr-apps').append(div);
        div.querySelector('.arr-url').focus();
    });
    $('arr-apps').addEventListener('click', async (event) => {
        const div = event.target.closest('.arr-row');
        if (!div) return;
        if (event.target.closest('.arr-remove')) {
            div.remove();
            status('Removed. Save to keep the change.', true);
            return;
        }
        if (!event.target.closest('.arr-test')) return;
        const line = div.querySelector('.arr-row__status');
        line.dataset.tone = '';
        line.textContent = 'Testing…';
        try {
            const r = await send('/api/downloads/test', 'POST', { app: rowValue(div) });
            line.dataset.tone = 'ok';
            line.textContent = `Connected${r.version ? ` to ${r.version}` : ''}. `
                + `${r.warnings ? `${r.warnings} health warning${r.warnings === 1 ? '' : 's'}` : 'Healthy'}`
                + `${r.queue != null ? `, ${r.queue} in the queue` : ''}.`;
        } catch (err) {
            line.dataset.tone = 'crit';
            line.textContent = err.message;
        }
    });
    $('qbit-test').addEventListener('click', async () => {
        status('Testing…', true);
        try {
            const r = await send('/api/downloads/test', 'POST', { qbit: qbitTyped() });
            status(`Connected to qBittorrent ${r.version || ''}: ${r.connection || 'unknown connection'}, `
                + `${r.torrents} torrent${r.torrents === 1 ? '' : 's'}.`, true);
        } catch (err) {
            status(err.message);
        }
    });
    $('downloads-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            fill(await send('/api/settings/downloads', 'PUT', {
                apps: [...$('arr-apps').querySelectorAll('.arr-row')].map(rowValue),
                qbit: { ...qbitTyped(), enabled: $('qbit-enabled').checked },
                titles: $('downloads-titles').value,
                stalled_hours: Number($('qbit-stalled').value),
                stalled_alert: $('qbit-stalled-alert').value,
                arr_alert: $('arr-alert').value,
            }));
        } catch (err) {
            status(err.message);
            return;
        }
        status('');
        toast('Download settings saved', { tone: 'ok' });
    });
    getJson('/api/settings/downloads').then(fill)
        .catch((err) => console.error('Download settings request failed:', err));
}
