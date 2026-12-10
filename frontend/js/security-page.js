/* Security page: the audit log of sign-ins and sensitive changes (admins only). */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { getJson } from './api.js';
import { esc, ago } from './format.js';
import { isAdmin } from './role.js';

const PAGE = 50;
const $ = (id) => document.getElementById(id);

const ICONS = {
    login_ok: 'fa-right-to-bracket',
    login_failed: 'fa-user-xmark',
    login_locked: 'fa-ban',
    register: 'fa-user-shield',
    logout: 'fa-right-from-bracket',
    password_check_failed: 'fa-key',
    account_changed: 'fa-user-pen',
    user_added: 'fa-user-plus',
    user_password_reset: 'fa-user-lock',
    user_removed: 'fa-user-minus',
    agent_key_rotated: 'fa-arrows-rotate',
    backup_key_rotated: 'fa-arrows-rotate',
    backup_downloaded: 'fa-download',
    notifications_changed: 'fa-bell',
};

let filter = 'all';
let rows = [];
let more = false;

/** "Firefox on Linux", from a User-Agent; the full string is in the tooltip. */
function client(agent) {
    if (!agent) return 'unknown client';
    const has = (s) => agent.toLowerCase().includes(s.toLowerCase());
    const browser = has('Edg/') ? 'Edge' : has('Firefox/') ? 'Firefox' : has('Chrome/') ? 'Chrome'
        : has('Safari/') ? 'Safari' : has('curl/') ? 'curl' : has('python') ? 'Python' : 'other client';
    const os = has('Android') ? 'Android' : (has('iPhone') || has('iPad')) ? 'iOS' : has('Windows') ? 'Windows'
        : has('Mac OS X') ? 'macOS' : has('Linux') ? 'Linux' : '';
    return os ? `${browser} on ${os}` : browser;
}

function when(ts) {
    const d = new Date(ts * 1000);
    return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} `
        + `${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })}`
        + ` · ${ago(Date.now() / 1000 - ts)}`;
}

function row(entry) {
    const who = entry.actor && entry.actor !== entry.username
        ? `${esc(entry.actor)} → ${esc(entry.username || '')}`
        : esc(entry.username || '—');
    const meta = [
        `<span>${esc(when(entry.timestamp))}</span>`,
        `<span title="${esc(entry.ip || '')}">${esc(entry.ip || 'no address')}</span>`,
        `<span title="${esc(entry.user_agent || '')}">${esc(client(entry.user_agent))}</span>`,
    ].join(' · ');
    const warn = entry.severity === 'warn';
    return `
        <div class="alert-row" data-severity="${warn ? 'warn' : 'info'}" data-open="${warn}">
            <span class="alert-row__icon"><i class="fa-solid ${ICONS[entry.event] || 'fa-shield-halved'}"></i></span>
            <div class="alert-row__body">
                <div class="alert-row__title">${esc(entry.label)} · ${who}</div>
                ${entry.detail ? `<div class="alert-row__message">${esc(entry.detail)}</div>` : ''}
                <div class="alert-row__meta">${meta}</div>
            </div>
        </div>`;
}

function render() {
    $('audit-list').innerHTML = rows.length
        ? rows.map(row).join('')
        : `<div class="alert-empty"><i class="fa-solid fa-circle-check"></i>${
            filter === 'failures' ? 'No failed attempts on record' : 'Nothing recorded yet'}</div>`;
    $('audit-more').hidden = !more;
    $('audit-sub').textContent = filter === 'failures'
        ? 'Failed sign-ins, lockouts and wrong passwords, newest first' : 'Newest first';

    // Behind nginx without --proxy-headers every caller looks like the proxy itself.
    const addresses = new Set(rows.map((r) => r.ip).filter(Boolean));
    $('proxy-hint').hidden = !(rows.length >= 3 && addresses.size === 1
        && ['127.0.0.1', '::1'].includes([...addresses][0]));
}

async function loadLog({ append = false } = {}) {
    const params = new URLSearchParams({ limit: String(PAGE) });
    if (filter === 'failures') params.set('failures', 'true');
    if (append && rows.length) params.set('before', String(rows[rows.length - 1].id));
    try {
        const page = await getJson(`/api/audit?${params}`);
        rows = append ? rows.concat(page) : page;
        more = page.length === PAGE;
        render();
    } catch (err) {
        console.error('Audit log request failed:', err);
    }
}

async function loadSummary() {
    try {
        const s = await getJson('/api/audit/summary');
        $('stat-logins').textContent = String(s.logins);
        $('stat-failures').textContent = String(s.failures);
        $('stat-lockouts').textContent = String(s.lockouts);
        $('stat-ips').textContent = String(s.failing_ips);
        $('stat-failures-card').dataset.tone = s.failures ? 'warn' : '';
        $('stat-lockouts-card').dataset.tone = s.lockouts ? 'crit' : '';
        $('retention-note').textContent = `Kept for ${s.retention_days} days`;
        $('top-failing').innerHTML = s.top_failing.length
            ? `<div class="alert-list" style="padding-bottom: 0">${s.top_failing.map((t) => `
                <div class="alert-row" data-severity="warn" data-open="true">
                    <span class="alert-row__icon"><i class="fa-solid fa-location-crosshairs"></i></span>
                    <div class="alert-row__body">
                        <div class="alert-row__title">${esc(t.ip || 'no address')}</div>
                        <div class="alert-row__meta">${t.count} failed attempt${t.count === 1 ? '' : 's'}</div>
                    </div>
                </div>`).join('')}</div>`
            : '<div class="alert-empty"><i class="fa-solid fa-circle-check"></i>No failed attempts</div>';
    } catch (err) {
        console.error('Audit summary request failed:', err);
    }
}

async function refresh() {
    // Only the newest page is refreshed, so older pages already loaded stay put.
    if (rows.length <= PAGE) await loadLog();
    await loadSummary();
}

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    connectStream({});   // keeps the topbar's link indicator honest

    if (!isAdmin()) {
        $('viewer-note').hidden = false;
        return;
    }

    $('audit-filter').addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (!btn || btn.dataset.filter === filter) return;
        filter = btn.dataset.filter;
        document.querySelectorAll('#audit-filter button').forEach((b) => {
            b.classList.toggle('is-active', b === btn);
        });
        loadLog();
    });
    $('audit-more').addEventListener('click', () => loadLog({ append: true }));

    await Promise.all([loadLog(), loadSummary()]);
    setInterval(refresh, 30000);
}

start();
