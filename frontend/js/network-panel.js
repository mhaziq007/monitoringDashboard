/* The router and the devices on the network, on the Network page. Addresses
   reach admins only; device names reach viewers only when Settings allows.
   Server: backend/api_integrations.py (router.py, netalertx.py). */

import { hasPanel } from './capabilities.js';
import { getJson } from './api.js';
import { esc, ago, bytes, speed, uptime } from './format.js';

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;
const ROUTER_EVERY = 60000;
const DEVICES_EVERY = 120000;

const fact = (html, tone = '', title = '') =>
    `<span class="qb__fact"${tone ? ` data-tone="${tone}"` : ''}${title ? ` title="${esc(title)}"` : ''}>${html}</span>`;

/** "Reading…", "not answering: …" or the given line, with the tone set. */
function headline(el, status, app, line, tone, hasData) {
    if (status.ok === false) {
        el.dataset.tone = 'crit';
        el.textContent = `${app} is not answering: ${status.error}${hasData ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        el.dataset.tone = '';
        el.textContent = `Reading ${app}…`;
    } else {
        el.dataset.tone = tone;
        el.textContent = `${line} · checked ${ago(Date.now() / 1000 - status.checked)}`;
    }
}

// --- The router -----------------------------------------------------------------

async function readRouter() {
    let r;
    try {
        r = await getJson('/api/router');
    } catch (err) {
        console.error('Router request failed:', err);
        return;
    }
    $('router-block').hidden = !r.status.configured;
    if (!r.status.configured) return;
    const d = r.data;
    const wan = d?.wan;
    headline($('router-status'), r.status, 'The router',
        d ? [d.model || d.hostname, d.release].filter(Boolean).join(' · ') : '', wan && !wan.up ? 'crit' : 'ok', !!d);
    if (!d) {
        $('router-strip').innerHTML = '';
        return;
    }
    const facts = [];
    if (wan.up) {
        facts.push(fact(`<i class="fa-solid fa-globe"></i><b>Online</b>${wan.uptime ? ` for ${uptime(wan.uptime)}` : ''}`,
            'ok', `${wan.name} (${wan.proto})`));
    } else {
        const gone = wan.down_since ? r.now - wan.down_since : null;
        const down = gone === null ? '' : ` for ${gone < 60 ? 'under a minute' : uptime(gone)}`;
        facts.push(fact(`<i class="fa-solid fa-globe"></i><b>WAN down</b>${down}`, 'crit', `${wan.name} (${wan.proto})`));
    }
    if (wan.public !== undefined && wan.public) {
        facts.push(fact(`<i class="fa-solid fa-location-arrow"></i>${esc(wan.public)}${wan.behind_nat ? ' (behind NAT)' : ''}`,
            wan.behind_nat ? 'warn' : '', wan.ipv6?.length ? `IPv6: ${wan.ipv6.join(', ')}` : ''));
    }
    if (d.rates) {
        facts.push(fact(`<i class="fa-solid fa-arrow-down"></i>${speed(d.rates.rx)}`),
            fact(`<i class="fa-solid fa-arrow-up"></i>${speed(d.rates.tx)}`));
    }
    if (d.load?.length) facts.push(fact(`Load <b>${d.load.map((v) => v.toFixed(2)).join(' ')}</b>`));
    const mem = d.memory;
    if (mem?.total && mem.available != null) {
        const used = Math.round((1 - mem.available / mem.total) * 100);
        facts.push(fact(`Memory <b>${used}%</b> of ${bytes(mem.total, 0)}`, used >= 90 ? 'warn' : ''));
    }
    if (d.uptime) facts.push(fact(`Up <b>${uptime(d.uptime)}</b>`));
    $('router-strip').innerHTML = facts.join('');
}

// --- NetAlertX ------------------------------------------------------------------

/** A device on one line: a dot for online, offline or down, its name (an
    unnamed one goes by its maker or address), address and maker below. */
function deviceRow(d, now, state) {
    const name = d.name || (d.vendor ? `${d.vendor} device` : d.ip || d.mac);
    const where = [d.ip !== name ? d.ip : '', d.name ? d.vendor : ''].filter(Boolean).join(' · ');
    let meta = '';
    if (state === 'down') meta = d.since ? `down ${ago(now - d.since).replace(' ago', '')}` : 'down';
    else if (d.recent) meta = `<span class="dev__new">joined ${ago(now - d.first_at)}</span>`;
    else if (state === 'offline' && d.last_at) meta = `seen ${ago(now - d.last_at)}`;
    return `<li class="dev" data-state="${state}" title="${esc(d.mac)}${d.first_at
        ? ` · first seen ${new Date(d.first_at * 1000).toLocaleDateString()}` : ''}">
        <span class="dev__dot"></span>
        <span class="dev__name">${esc(name)}</span>
        <span class="dev__meta">${meta}</span>
        <span class="dev__sub">${esc(where)}</span>
    </li>`;
}

async function readDevices() {
    let r;
    try {
        r = await getJson('/api/netalertx');
    } catch (err) {
        console.error('NetAlertX request failed:', err);
        return;
    }
    $('nax-block').hidden = !r.status.configured;
    if (!r.status.configured) return;
    const c = r.counts;
    headline($('nax-status'), r.status, 'NetAlertX', c ? `${plural(c.total, 'device')}, ${n(c.online)} online` : '',
        c?.down ? 'warn' : 'ok', !!c);
    const open = $('nax-open');
    open.hidden = !r.url;
    // The API server is on its own port; the web pages are on NetAlertX's usual one.
    if (r.url) open.href = r.url.replace(/:20212$/, ':20211');
    const facts = [];
    if (c) {
        facts.push(fact(`<b>${n(c.online)}</b> online`, 'ok'), fact(`<b>${n(c.offline)}</b> offline`));
        if (c.down) facts.push(fact(`<i class="fa-solid fa-triangle-exclamation"></i><b>${n(c.down)}</b> down`, 'warn'));
        if (c.recent) facts.push(fact(`<b>${n(c.recent)}</b> joined this week`));
        if (c.archived) facts.push(fact(`${n(c.archived)} archived`));
    }
    $('nax-strip').innerHTML = facts.join('');

    const now = r.now;
    const list = $('nax-lists');
    if (r.names && r.devices) {
        const down = new Set((r.down || []).map((d) => d.mac));
        const since = Object.fromEntries((r.down || []).map((d) => [d.mac, d.since]));
        const group = (title, devices) => (devices.length
            ? `<li class="dev-group">${title} <span>${n(devices.length)}</span></li>${devices.map((d) => deviceRow(
                { ...d, since: since[d.mac] }, now, down.has(d.mac) ? 'down' : d.online ? 'online' : 'offline')).join('')}`
            : '');
        const online = r.devices.filter((d) => d.online);
        const offline = r.devices.filter((d) => !d.online);
        // Down first among the offline ones: those are the ones that matter.
        offline.sort((a, b) => down.has(b.mac) - down.has(a.mac));
        list.innerHTML = `<ul class="devs">${group('Online', online)}${group('Offline', offline)}</ul>`;
    } else {
        list.innerHTML = '';
    }
    list.hidden = !list.innerHTML;
    $('nax-names').hidden = r.names || !c;
}

export function startNetworkPanels() {
    if (hasPanel('router')) {
        readRouter();
        setInterval(readRouter, ROUTER_EVERY);
    }
    if (hasPanel('netalertx')) {
        readDevices();
        setInterval(readDevices, DEVICES_EVERY);
    }
}
