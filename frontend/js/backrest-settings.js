/* Settings → Backrest: where it is, its login (the password is never sent
   back), and when a plan counts as overdue. Server: backend/api_backups.py. */

import { getJson } from './api.js';
import { toast } from './toast.js';
import { send, statusLine } from './settings-form.js';

const $ = (id) => document.getElementById(id);
const status = (message, ok) => statusLine($('backrest-form-status'), message, ok);

function fill(s) {
    $('backrest-enabled').checked = s.enabled;
    $('backrest-url').value = s.url;
    $('backrest-username').value = s.username;
    $('backrest-password').value = '';
    $('backrest-password-hint').hidden = !s.has_password;
    const stale = $('backrest-stale');
    if (![...stale.options].some((o) => Number(o.value) === s.stale_hours)) {
        stale.add(new Option(`${s.stale_hours} hours`, String(s.stale_hours)));
    }
    stale.value = String(s.stale_hours);
}

function typed() {
    const body = { url: $('backrest-url').value.trim(), username: $('backrest-username').value.trim() };
    const password = $('backrest-password').value;
    if (password) body.password = password;
    return body;
}

export function startBackrestSettings() {
    $('backrest-test').addEventListener('click', async () => {
        status('Testing…', true);
        try {
            const r = await send('/api/backrest/test', 'POST', typed());
            status(`Connected. Backrest has ${r.plans} plan${r.plans === 1 ? '' : 's'}`
                + `${r.failing ? `, ${r.failing} with a failed last backup` : ''}.`, true);
        } catch (err) {
            status(err.message);
        }
    });
    $('backrest-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            fill(await send('/api/settings/backrest', 'PUT', {
                ...typed(), enabled: $('backrest-enabled').checked, stale_hours: Number($('backrest-stale').value),
            }));
        } catch (err) {
            status(err.message);
            return;
        }
        status('');
        toast('Backrest settings saved', { tone: 'ok' });
    });
    getJson('/api/settings/backrest').then(fill)
        .catch((err) => console.error('Backrest settings request failed:', err));
}
