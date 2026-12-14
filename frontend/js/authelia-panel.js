/* Sign-ins at Authelia, on the Security page (admins): successes, failures
   and bans per hour, 6 hours or day, and the totals. From Authelia's metrics,
   which hold no user names or addresses. Server: backend/api_more.py
   (authelia.py). */

import { getJson } from './api.js';
import { ago, esc } from './format.js';

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
let range = '24h';

function stat(label, icon, value, foot, tone = '') {
    return `<div class="stat"${tone ? ` data-tone="${tone}"` : ''}>
        <span class="stat__label eyebrow"><i class="fa-solid ${icon}"></i>${esc(label)}</span>
        <div class="stat__value">${value}</div>
        <div class="stat__foot">${esc(foot)}</div>
    </div>`;
}

function when(t, bucket) {
    const d = new Date(t * 1000);
    return bucket >= 86400 ? d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })
        : d.toLocaleString(undefined, { weekday: bucket > 3600 ? 'short' : undefined, hour: '2-digit', minute: '2-digit' });
}

async function load() {
    let d;
    try {
        d = await getJson(`/api/authelia?range=${range}`);
    } catch (err) {
        console.error('Authelia request failed:', err);
        return;
    }
    $('au-block').hidden = !d.status.configured;
    if (!d.status.configured) return;
    const status = $('au-status');
    if (d.status.ok === false) {
        status.dataset.tone = 'crit';
        status.textContent = `Authelia's metrics cannot be read: ${d.status.error}`;
    } else {
        status.dataset.tone = d.recent_failed >= d.burst ? 'warn' : 'ok';
        status.textContent = `${d.recent_failed ?? 0} failed in the last 15 minutes · checked ${
            d.status.checked ? ago(Date.now() / 1000 - d.status.checked) : 'not yet'}`;
    }
    const t = d.totals || {};
    const span = { '24h': 'Last 24 hours', '7d': 'Last 7 days', '30d': 'Last 30 days' }[range];
    $('au-stats').innerHTML = [
        stat('Signed in', 'fa-right-to-bracket', n(t.ok || 0), span),
        stat('Failed', 'fa-user-xmark', n(t.failed || 0), 'Wrong user name or password', t.failed ? 'warn' : ''),
        stat('Banned', 'fa-ban', n(t.banned || 0), 'Tried while Authelia was blocking them', t.banned ? 'crit' : ''),
        stat('Second factor', 'fa-shield-halved', `${n(t.ok_2fa || 0)}<span class="stat__unit"> ok</span>`,
            `${n(t.failed_2fa || 0)} failed · ${n(t.ok_passkey || 0)} passkey`),
    ].join('');
    const rows = d.history || [];
    const bucket = d.bucket;
    const slots = Math.round({ '24h': 86400, '7d': 604800, '30d': 2592000 }[range] / bucket);
    const first = Math.floor((d.now - slots * bucket) / bucket) * bucket + bucket;
    const byTime = new Map(rows.map((r) => [r.time, r]));
    const filled = Array.from({ length: slots }, (_, i) => byTime.get(first + i * bucket)
        || { time: first + i * bucket, ok: 0, failed: 0, banned: 0 });
    const peak = Math.max(1, ...filled.map((r) => r.ok + r.failed + r.banned));
    $('au-chart-title').textContent = `Sign-ins per ${bucket >= 86400 ? 'day' : bucket > 3600 ? '6 hours' : 'hour'}`;
    $('au-bars').setAttribute('aria-label', `${n(t.ok || 0)} sign-ins, ${n(t.failed || 0)} failed, ${n(t.banned || 0)} banned`);
    $('au-bars').innerHTML = filled.map((r) => {
        const total = r.ok + r.failed + r.banned;
        const title = `${when(r.time, bucket)}: ${r.ok} signed in, ${r.failed} failed, ${r.banned} banned`;
        return `<div class="au-bars__slot" title="${esc(title)}">
            <div class="au-bars__stack" style="height:${total ? Math.max(3, (total / peak) * 100) : 0}%">
                <i style="flex:${r.banned};background:var(--warn)"></i>
                <i style="flex:${r.failed};background:var(--crit)"></i>
                <i style="flex:${r.ok};background:var(--ok)"></i>
            </div>
        </div>`;
    }).join('');
    $('au-axis-start').textContent = when(first, bucket);
}

export function startAuthelia() {
    $('au-range').addEventListener('click', (event) => {
        const btn = event.target.closest('button[data-range]');
        if (!btn || btn.dataset.range === range) return;
        range = btn.dataset.range;
        document.querySelectorAll('#au-range button').forEach((b) => b.classList.toggle('is-active', b === btn));
        load();
    });
    load();
    setInterval(load, 60000);
}
