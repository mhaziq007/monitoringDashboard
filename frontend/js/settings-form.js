/* Small helpers shared by the integration forms on the Settings page. */

import { api } from './api.js';

/** Send JSON; throw the server's reason on failure. */
export async function send(path, method, body) {
    const response = await api(path, {
        method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(json.detail || `Failed (${response.status})`);
    return json;
}

/** A form's status line: an error, or (ok) a confirmation. */
export function statusLine(el, message, ok = false) {
    el.hidden = !message;
    el.textContent = message || '';
    el.style.color = ok ? 'var(--ok)' : '';
}
