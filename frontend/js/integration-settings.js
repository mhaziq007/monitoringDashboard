/* Settings → Seerr, Tdarr, NetAlertX, Router, OmniRoute, Open WebUI and Ollama: where each is, its key or
   login (never sent back: the server says has_key, has_token or
   has_password), and what its alerts do. Server: backend/api_integrations.py and
   backend/api_ai.py. */

import { getJson } from './api.js';
import { toast } from './toast.js';
import { send, statusLine } from './settings-form.js';

const $ = (id) => document.getElementById(id);
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

/** One form. `fields` maps a setting to its element id and kind; `secret`
    is the setting typed into `#<name>-<secret>`, sent only when typed. */
function wire({ name, title, secret, extraSecret, fields, tested }) {
    const status = (message, ok) => statusLine($(`${name}-form-status`), message, ok);
    const secretEl = secret ? $(`${name}-${secret}`) : null;
    // A second secret (Navidrome's API key), sent as its snake_case name when typed.
    const extraEl = extraSecret ? $(`${name}-${extraSecret}`) : null;
    const extraKey = extraSecret?.replace(/-/g, '_');

    function fill(s) {
        for (const [key, [id, kind]] of Object.entries(fields)) {
            const el = $(id);
            if (kind === 'check') el.checked = s[key];
            else if (kind === 'number') {
                if (![...el.options].some((o) => Number(o.value) === s[key])) {
                    el.add(new Option(plural(s[key], 'day'), String(s[key])));
                }
                el.value = String(s[key]);
            } else if (kind === 'percent' || kind === 'int') {
                if (![...el.options].some((o) => Number(o.value) === s[key])) {
                    el.add(new Option(kind === 'percent' ? `${s[key]}%` : String(s[key]), String(s[key])));
                }
                el.value = String(s[key]);
            } else el.value = s[key] ?? '';
        }
        if (extraEl) {
            extraEl.value = '';
            $(`${name}-${extraSecret}-hint`).hidden = !s[`has_${extraKey}`];
        }
        if (!secretEl) return;
        secretEl.value = '';
        $(`${name}-${secret}-hint`).hidden = !s[`has_${secret}`];
    }

    /** What the connection test needs: the address, login and secret as typed. */
    function typed() {
        const body = {};
        for (const [key, [id, kind]] of Object.entries(fields)) {
            if (kind === 'text') body[key] = $(id).value.trim();
        }
        if (extraEl?.value) body[extraKey] = extraEl.value.trim();
        if (secretEl?.value) body[secret] = secret === 'password' ? secretEl.value : secretEl.value.trim();
        return body;
    }

    function all() {
        const body = typed();
        for (const [key, [id, kind]] of Object.entries(fields)) {
            if (kind === 'check') body[key] = $(id).checked;
            else if (kind === 'number' || kind === 'percent' || kind === 'int') body[key] = Number($(id).value);
            else if (kind === 'select') body[key] = $(id).value;
        }
        return body;
    }

    async function save(body, message) {
        try {
            fill(await send(`/api/settings/${name}`, 'PUT', body));
        } catch (err) {
            status(err.message);
            return;
        }
        status('');
        toast(message, { tone: 'ok' });
    }

    $(`${name}-test`).addEventListener('click', async () => {
        status('Testing…', true);
        try {
            status(tested(await send(`/api/${name}/test`, 'POST', typed())), true);
        } catch (err) {
            status(err.message);
        }
    });
    $(`${name}-form`).addEventListener('submit', (event) => {
        event.preventDefault();
        save(all(), `${title} settings saved`);
    });
    getJson(`/api/settings/${name}`).then(fill)
        .catch((err) => console.error(`${title} settings request failed:`, err));
    return { save };
}

export function startIntegrationSettings() {
    wire({
        name: 'seerr', title: 'Seerr', secret: 'key',
        fields: {
            enabled: ['seerr-enabled', 'check'], url: ['seerr-url', 'text'], stuck_days: ['seerr-stuck', 'number'],
            alerts: ['seerr-alerts', 'select'], names: ['seerr-names', 'select'],
        },
        tested: (r) => `Connected to Seerr ${r.version}. ${r.pending ? `${plural(r.pending, 'request')} waiting for approval.`
            : 'Nothing waiting for approval.'}`,
    });
    const tdarr = wire({
        name: 'tdarr', title: 'Tdarr', secret: 'key',
        fields: {
            enabled: ['tdarr-enabled', 'check'], url: ['tdarr-url', 'text'],
            alerts: ['tdarr-alerts', 'select'], names: ['tdarr-names', 'select'],
        },
        tested: (r) => `Connected. ${r.nodes ? plural(r.nodes, 'node') : 'No node is'} connected to Tdarr; ${
            plural(r.queued, 'file')} waiting.`,
    });
    $('tdarr-key-clear').addEventListener('click', () => tdarr.save({ key: '' }, 'Tdarr API key removed'));
    wire({
        name: 'netalertx', title: 'NetAlertX', secret: 'token',
        fields: {
            enabled: ['netalertx-enabled', 'check'], url: ['netalertx-url', 'text'],
            new_devices: ['netalertx-new', 'select'], skip_random: ['netalertx-random', 'check'],
            down: ['netalertx-down', 'select'], names: ['netalertx-names', 'select'],
        },
        tested: (r) => `Connected. NetAlertX knows ${plural(r.devices, 'device')}, ${r.online} online.`,
    });
    wire({
        name: 'router', title: 'Router', secret: 'password',
        fields: {
            enabled: ['router-enabled', 'check'], url: ['router-url', 'text'], username: ['router-username', 'text'],
            wan: ['router-wan', 'text'], notes: ['router-notes', 'select'],
        },
        tested: (r) => `Connected to ${r.model || 'the router'}${r.release ? ` (${r.release})` : ''}. The WAN is ${
            r.wan_up ? 'up' : 'down'}.${r.traffic ? '' : ' Traffic is not readable: add network.device status to the login\'s ACL.'}`,
    });
    wire({
        name: 'omniroute', title: 'OmniRoute', secret: 'token',
        fields: {
            enabled: ['omniroute-enabled', 'check'], url: ['omniroute-url', 'text'],
            alerts: ['omniroute-alerts', 'select'], names: ['omniroute-names', 'select'],
            quota_alerts: ['omniroute-quota-alerts', 'select'],
        },
        tested: (r) => `Connected. OmniRoute routes to ${plural(r.providers, 'provider')}${
            r.failing ? `; ${r.failing} failing` : ', none failing'}.`,
    });
    wire({
        name: 'openwebui', title: 'Open WebUI', secret: 'key',
        fields: {
            enabled: ['openwebui-enabled', 'check'], url: ['openwebui-url', 'text'],
            alerts: ['openwebui-alerts', 'select'],
        },
        tested: (r) => `Connected to Open WebUI ${r.version}. ${plural(r.models, 'model')} to chat with.`,
    });
    wire({
        name: 'speedtest', title: 'Speedtest Tracker', secret: 'token',
        fields: {
            enabled: ['speedtest-enabled', 'check'], url: ['speedtest-url', 'text'],
            slow_pct: ['speedtest-slow', 'percent'], alerts: ['speedtest-alerts', 'select'],
        },
        tested: (r) => `Connected. ${plural(r.tests, 'test')} in the last 30 days${r.latest ? `; the latest: ${
            r.latest.ok ? `${Math.round(r.latest.down / 1e6)} Mbps down, ${Math.round(r.latest.up / 1e6)} up` : 'failed'}` : ''}.`,
    });
    const navidrome = wire({
        name: 'navidrome', title: 'Navidrome', secret: 'password', extraSecret: 'api-key',
        fields: {
            enabled: ['navidrome-enabled', 'check'], url: ['navidrome-url', 'text'],
            username: ['navidrome-username', 'text'], alerts: ['navidrome-alerts', 'select'],
            names: ['navidrome-names', 'select'],
        },
        tested: (r) => `Connected. ${plural(r.songs ?? 0, 'song')}; ${r.playing} playing now.`,
    });
    $('navidrome-api-key-clear').addEventListener('click', () => navidrome.save({ api_key: '' }, 'Navidrome API key removed'));
    wire({
        name: 'explo', title: 'Explo', secret: 'password',
        fields: {
            enabled: ['explo-enabled', 'check'], url: ['explo-url', 'text'], username: ['explo-username', 'text'],
            names: ['explo-names', 'select'],
        },
        tested: (r) => `Connected. ${plural(r.playlists, 'playlist')}, ${plural(r.tracks, 'track')}.`,
    });
    wire({
        name: 'authelia', title: 'Authelia',
        fields: {
            enabled: ['authelia-enabled', 'check'], url: ['authelia-url', 'text'],
            burst: ['authelia-burst', 'int'], alerts: ['authelia-alerts', 'select'],
        },
        tested: (r) => `Connected. Since Authelia started: ${plural(r.totals.ok, 'sign-in')}, ${r.totals.failed} failed, ${
            r.totals.banned} banned.`,
    });
    wire({
        name: 'ollama', title: 'Ollama',
        fields: { enabled: ['ollama-enabled', 'check'], url: ['ollama-url', 'text'] },
        tested: (r) => `Connected to Ollama ${r.version}. ${plural(r.installed, 'model')} installed, ${
            r.loaded} loaded now.`,
    });
}
