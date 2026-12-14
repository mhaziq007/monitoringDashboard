/* The router and the devices on the network, on the Health page. Addresses
   reach admins only; device names reach viewers only when Settings allows.
   Server: backend/api_integrations.py (router.py, netalertx.py). */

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

/** NetAlertX writes "2026-12-14 09:30:00" in its own time zone: read as local. */
function since(text, now) {
    const t = Date.parse((text || '').replace(' ', 'T'));
    return Number.isNaN(t) ? '' : ago(now - t / 1000);
}

function deviceRow(d, now, meta) {
    // An unnamed device goes by its maker; its address is on the line below.
    const name = d.name || (d.vendor ? `${d.vendor} device` : d.ip || d.mac);
    const where = [d.ip, d.name ? d.vendor : ''].filter(Boolean).join(' · ');
    return `<li${d.online ? '' : ' data-off'}>
        <span class="rows__main" title="${esc(d.mac)}">${esc(name)}</span>
        <span class="rows__sub">${esc(where)}</span>
        <span class="rows__meta">${meta(d, now)}</span>
    </li>`;
}

function tile(title, state, tone, rows) {
    return `<article class="arr__app" data-tone="${tone}">
        <header class="arr__head"><span class="arr__name">${title}</span><span class="arr__state">${state}</span></header>
        <ul class="rows">${rows}</ul>
    </article>`;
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
        if (c.new) facts.push(fact(`<b>${n(c.new)}</b> new`));
        if (c.archived) facts.push(fact(`${n(c.archived)} archived`));
    }
    $('nax-strip').innerHTML = facts.join('');
    const now = r.now;
    const tiles = [];
    if (r.names && r.down?.length) {
        tiles.push(tile('Down', plural(r.down.length, 'device'), 'warn', r.down.map((d) => deviceRow(d, now,
            (x) => (x.since ? `off ${ago(now - x.since).replace(' ago', '')}` : `seen ${since(x.last_seen, now)}`))).join('')));
    }
    if (r.names && r.new?.length) {
        tiles.push(tile('New', 'not yet confirmed in NetAlertX', '', r.new.map((d) => deviceRow(d, now,
            (x) => `first seen ${since(x.first_seen, now)}`)).join('')));
    }
    if (r.names && r.newest?.length) {
        tiles.push(tile('Newest', 'by first seen', '', r.newest.map((d) => deviceRow(d, now,
            (x) => since(x.first_seen, now))).join('')));
    }
    $('nax-names').hidden = r.names || !c;
    $('nax-lists').innerHTML = tiles.join('');
    $('nax-lists').hidden = !tiles.length;
}

export function startNetworkPanels() {
    readRouter();
    readDevices();
    setInterval(readRouter, ROUTER_EVERY);
    setInterval(readDevices, DEVICES_EVERY);
}
