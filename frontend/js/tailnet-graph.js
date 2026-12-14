/* The tailnet as a star: the machine the dashboard runs on in the middle, every
   other machine around it, and a line to each coloured by the path the hub's
   agent found to it (agent.py, tailscale ping; GET /api/tailscale).
   Machines are HTML, laid out by CSS grid in two columns either side of the
   hub; the lines are an SVG drawn over the gaps once the boxes have settled.
   Below 700 px the columns stack under the hub and the lines give way to a
   coloured edge on each box. */

import { ago, esc } from './format.js';

const KEY_WARN_DAYS = 14;   // alerting.TS_KEY_WARN_DAYS
const SVG = 'http://www.w3.org/2000/svg';

const OS_ICON = {
    linux: 'fa-brands fa-linux',
    windows: 'fa-brands fa-windows',
    macos: 'fa-brands fa-apple',
    ios: 'fa-brands fa-apple',
    android: 'fa-brands fa-android',
};

/** What a link's line and dot show: lan, direct, relayed, unreachable, idle, offline. */
export function pathState(m) {
    const link = m.link;
    if (!link) return m.online ? 'idle' : 'offline';
    if (link.state === 'direct') return link.lan ? 'lan' : 'direct';
    return link.state;
}

function keyNote(m, now) {
    if (m.expired || (m.key_expiry && m.key_expiry <= now)) return ['crit', 'key expired'];
    if (!m.key_expiry) return null;
    const days = (m.key_expiry - now) / 86400;
    if (days >= KEY_WARN_DAYS) return null;
    return ['warn', days < 1.5 ? 'key expires within a day' : `key expires in ${Math.round(days)} d`];
}

const ms = (v) => (v == null ? '' : `${v < 10 ? v.toFixed(1) : Math.round(v)} ms`);

function pathText(m, state) {
    const link = m.link || {};
    switch (state) {
    case 'lan': return `LAN · ${ms(link.ms)}`;
    case 'direct': return link.ms != null ? `direct · ${ms(link.ms)}` : 'direct';
    case 'relayed': return [`relay${link.relay ? ` ${link.relay}` : ''}`, ms(link.ms)].filter(Boolean).join(' · ');
    case 'unreachable': return 'no answer';
    case 'offline': return 'offline';
    default: return 'idle';
    }
}

function details(m, now) {
    const link = m.link || {};
    const key = !m.key_expiry ? 'key never expires'
        : m.key_expiry <= now ? 'key expired' : `key expires in ${Math.round((m.key_expiry - now) / 86400)} days`;
    return [
        m.dns,
        [m.os, (m.ips || [])[0]].filter(Boolean).join(' · '),
        key,
        m.node ? `agent on ${m.node}` : '',
        link.error ? `ping: ${link.error}` : '',
        link.state === 'idle' ? 'No ping result yet, and no traffic: Tailscale has not set up a path' : '',
    ].filter(Boolean).join('\n');
}

function box(m, now) {
    const state = pathState(m);
    const note = keyNote(m, now);
    const icon = OS_ICON[String(m.os || '').toLowerCase()] || 'fa-solid fa-display';
    return `
        <div class="tsg__node" data-state="${state}" data-dns="${esc(m.dns)}" tabindex="0"
             title="${esc(details(m, now))}">
            <i class="tsg__icon ${icon}"></i>
            <span class="tsg__text">
                <span class="tsg__name">${esc(m.name || m.dns.split('.')[0])}</span>
                <span class="tsg__meta">${esc(pathText(m, state))}${
                    note ? ` · <span data-tone="${note[0]}">${esc(note[1])}</span>` : ''}</span>
            </span>
            <span class="tsg__dot" aria-hidden="true"></span>
        </div>`;
}

function hubBox(hub, count, measuredAt, now) {
    const icon = OS_ICON[String(hub.os || '').toLowerCase()] || 'fa-solid fa-server';
    const when = measuredAt ? `measured ${ago(now - measuredAt)}` : 'first measurement under way';
    return `
        <div class="tsg__node tsg__node--hub" title="${esc(details(hub, now))}">
            <i class="tsg__icon ${icon}"></i>
            <span class="tsg__text">
                <span class="tsg__name">${esc(hub.name || hub.dns.split('.')[0])}</span>
                <span class="tsg__meta">this dashboard<br>${count} machine${count === 1 ? '' : 's'} · ${esc(when)}</span>
            </span>
        </div>`;
}

const ORDER = ['unreachable', 'relayed', 'lan', 'direct', 'idle', 'offline'];

/** Draw the graph into `root` from GET /api/tailscale. */
export function renderTailnet(root, data) {
    const now = Date.now() / 1000;
    const hub = data.machines.find((m) => m.hub);
    const others = data.machines.filter((m) => !m.hub)
        .sort((a, b) => (ORDER.indexOf(pathState(a)) - ORDER.indexOf(pathState(b)))
            || (a.name || a.dns).localeCompare(b.name || b.dns));
    if (!hub) {
        root.dataset.layout = 'flat';
        root.innerHTML = `<div class="tsg__col">${others.map((m) => box(m, now)).join('')}</div>`;
        return;
    }
    // Problems first, then down the left column and on down the right.
    const half = Math.ceil(others.length / 2);
    root.dataset.layout = 'star';
    root.innerHTML = `
        <svg class="tsg__lines" aria-hidden="true"></svg>
        <div class="tsg__col tsg__col--left">${others.slice(0, half).map((m) => box(m, now)).join('')}</div>
        <div class="tsg__hub">${hubBox(hub, others.length, data.measured_at, now)}</div>
        <div class="tsg__col tsg__col--right">${others.slice(half).map((m) => box(m, now)).join('')}</div>`;
    drawLines(root);
    watch(root);
}

/** Lines for a star laid out with the same markup elsewhere (the AI page's
    provider map): boxes in .tsg__col--left/right, the hub in .tsg__hub, each
    box's data-dns naming it and data-state colouring its line. */
export function mountStar(root) {
    drawLines(root);
    watch(root);
}

/** A curve from the hub's side to each box's near side. */
function drawLines(root) {
    const svg = root.querySelector('.tsg__lines');
    const hubEl = root.querySelector('.tsg__node--hub');
    if (!svg || !hubEl || getComputedStyle(svg).display === 'none') return;
    const frame = root.getBoundingClientRect();
    svg.setAttribute('viewBox', `0 0 ${frame.width} ${frame.height}`);
    const hub = hubEl.getBoundingClientRect();
    const hubY = hub.top + hub.height / 2 - frame.top;
    svg.replaceChildren(...[...root.querySelectorAll('.tsg__col .tsg__node')].map((el) => {
        const r = el.getBoundingClientRect();
        const left = el.closest('.tsg__col--left') !== null;
        const x1 = (left ? hub.left : hub.right) - frame.left;
        const x2 = (left ? r.right : r.left) - frame.left;
        const y2 = r.top + r.height / 2 - frame.top;
        const bend = (x2 - x1) / 2;
        const path = document.createElementNS(SVG, 'path');
        path.setAttribute('d', `M${x1},${hubY} C${x1 + bend},${hubY} ${x2 - bend},${y2} ${x2},${y2}`);
        path.setAttribute('class', 'tsg__line');
        path.dataset.state = el.dataset.state;
        path.dataset.dns = el.dataset.dns;
        return path;
    }));
}

const watched = new WeakSet();

/** Redraw on resize, and light a machine's line while it is hovered or focused. */
function watch(root) {
    if (watched.has(root)) return;
    watched.add(root);
    new ResizeObserver(() => drawLines(root)).observe(root);
    const mark = (event) => {
        const el = event.target.closest?.('.tsg__node[data-dns]');
        const dns = event.type === 'mouseover' || event.type === 'focusin' ? el?.dataset.dns : null;
        root.querySelectorAll('.tsg__line').forEach((line) => {
            line.classList.toggle('is-lit', Boolean(dns) && line.dataset.dns === dns);
        });
        root.classList.toggle('has-lit', Boolean(dns));
    };
    for (const type of ['mouseover', 'mouseout', 'focusin', 'focusout']) root.addEventListener(type, mark);
}
