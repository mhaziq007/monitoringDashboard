/* Security page: your signed-in sessions (everyone), and the audit log of
   sign-ins and sensitive changes (admins only). */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { api, getJson } from './api.js';
import { logout } from './auth.js';
import { toast } from './toast.js';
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
    crowdsec_changed: 'fa-shield-halved',
    immich_changed: 'fa-images',
    downloads_changed: 'fa-download',
    jellyfin_changed: 'fa-play',
    backrest_changed: 'fa-box-archive',
    netalertx_changed: 'fa-ethernet',
    router_changed: 'fa-route',
    seerr_changed: 'fa-inbox',
    tdarr_changed: 'fa-film',
    scrutiny_changed: 'fa-heart-pulse',
    drives_changed: 'fa-heart-pulse',
    hardware_changed: 'fa-microchip',
    units_changed: 'fa-gears',
    heartbeat_changed: 'fa-heart',
    dozzle_changed: 'fa-scroll',
    dns_check_changed: 'fa-signs-post',
    cert_check_changed: 'fa-certificate',
    session_revoked: 'fa-plug-circle-xmark',
    sessions_revoked: 'fa-plug-circle-xmark',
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
        `<span title="${esc(entry.ip || '')}">${esc(entry.ip || 'no address')}${entry.location ? ` (${esc(entry.location)})` : ''}</span>`,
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

// --- Signed-in sessions --------------------------------------------------------

let scope = 'mine';
let sessionRows = [];
/* Scripts sign in often, so the list is cut to the newest few until asked. */
const SESSIONS_SHOWN = 6;
let sessionsAll = false;
const firstFew = (items) => (sessionsAll ? items : items.slice(0, SESSIONS_SHOWN));

function deviceIcon(agent) {
    const a = (agent || '').toLowerCase();
    if (/iphone|android|ipad|mobile/.test(a)) return 'fa-mobile-screen';
    if (/curl|python|wget|go-http|node/.test(a)) return 'fa-terminal';
    return 'fa-display';
}

function sessionRow(s) {
    const now = Date.now() / 1000;
    const seen = s.current ? 'active now' : s.last_seen ? `last active ${ago(now - s.last_seen)}` : 'not used since the update';
    const meta = [
        `<span title="${esc(s.ip)}">${esc(s.ip || 'no address yet')}${s.location ? ` (${esc(s.location)})` : ''}</span>`,
        esc(seen),
        s.created_at ? `signed in ${esc(when(s.created_at).split(' · ')[0])}` : '',
    ].filter(Boolean).join(' · ');
    return `
        <div class="alert-row session-row" data-severity="info" data-open="false">
            <span class="alert-row__icon"><i class="fa-solid ${deviceIcon(s.user_agent)}"></i></span>
            <div class="alert-row__body">
                <div class="alert-row__title" title="${esc(s.user_agent)}">${esc(client(s.user_agent))}${
                    s.current ? ' <span class="badge badge--muted">This browser</span>' : ''}</div>
                <div class="alert-row__meta">${meta}</div>
            </div>
            <button type="button" class="btn btn--quiet btn--small" data-revoke="${esc(s.id)}"
                    data-current="${s.current}">Sign out</button>
        </div>`;
}

function renderSessions() {
    const list = $('sessions-list');
    $('sessions-sub').textContent = scope === 'all'
        ? 'Every account\'s signed-in browsers and scripts'
        : 'Every browser and script signed in to your account';
    $('sessions-others').hidden = scope === 'all' || sessionRows.length < 2;
    const more = $('sessions-more');
    more.hidden = true;
    if (!sessionRows.length) {
        list.innerHTML = '<div class="alert-empty">No live sessions</div>';
        return;
    }
    if (scope === 'mine') {
        list.innerHTML = firstFew(sessionRows).map(sessionRow).join('');
        more.hidden = sessionRows.length <= SESSIONS_SHOWN;
        more.textContent = sessionsAll ? 'Show fewer' : `Show all ${sessionRows.length}`;
        return;
    }
    const users = new Map();
    sessionRows.forEach((s) => {
        if (!users.has(s.username)) users.set(s.username, []);
        users.get(s.username).push(s);
    });
    const cut = [...users.values()].some((items) => items.length > SESSIONS_SHOWN);
    more.hidden = !cut;
    more.textContent = sessionsAll ? 'Show fewer' : `Show all ${sessionRows.length}`;
    list.innerHTML = [...users.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([user, items]) => {
        const yours = items.some((s) => s.current);
        return `
            <section class="service-group">
                <div class="service-group__head">
                    <span class="service-group__title">${esc(user)}${yours ? ' (you)' : ''}</span>
                    <span class="service-group__count">${items.length}</span>
                    <span class="service-group__rule"></span>
                    ${yours ? '' : `<button type="button" class="link-btn" data-revoke-user="${esc(user)}">Sign out everywhere</button>`}
                </div>
                <div class="alert-list">${firstFew(items).map(sessionRow).join('')}</div>
            </section>`;
    }).join('');
}

async function loadSessions() {
    try {
        sessionRows = await getJson(`/api/sessions${scope === 'all' ? '?all=true' : ''}`);
        renderSessions();
    } catch (err) {
        console.error('Sessions request failed:', err);
    }
}

async function send(path, method, success) {
    const response = await api(path, { method });
    if (!response.ok) {
        const detail = (await response.json().catch(() => ({}))).detail;
        toast(detail || `Could not do that (${response.status})`);
        return false;
    }
    toast(success, { tone: 'ok' });
    return true;
}

function mountSessions() {
    $('sessions-more').addEventListener('click', () => {
        sessionsAll = !sessionsAll;
        renderSessions();
    });
    $('sessions-scope').addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (!btn || btn.dataset.scope === scope) return;
        scope = btn.dataset.scope;
        document.querySelectorAll('#sessions-scope button').forEach((b) => {
            b.classList.toggle('is-active', b === btn);
        });
        loadSessions();
    });

    $('sessions-list').addEventListener('click', async (event) => {
        const one = event.target.closest('[data-revoke]');
        const user = event.target.closest('[data-revoke-user]');
        if (one) {
            if (one.dataset.current === 'true') {
                if (confirm('Sign out this browser?')) logout();
                return;
            }
            one.disabled = true;
            if (await send(`/api/sessions/${encodeURIComponent(one.dataset.revoke)}`, 'DELETE', 'Session signed out')) {
                loadSessions();
                if (isAdmin()) loadLog();
            } else {
                one.disabled = false;
            }
        } else if (user) {
            const name = user.dataset.revokeUser;
            if (!confirm(`Sign ${name} out of every browser and script?`)) return;
            if (await send(`/api/users/${encodeURIComponent(name)}/sessions`, 'DELETE', `${name} signed out everywhere`)) {
                loadSessions();
                loadLog();
            }
        }
    });

    $('sessions-others').addEventListener('click', async () => {
        if (!confirm('Sign out every other browser and script on your account? This one stays signed in.')) return;
        if (await send('/api/sessions/revoke-others', 'POST', 'Other sessions signed out')) {
            loadSessions();
            if (isAdmin()) loadLog();
        }
    });
}

async function refresh() {
    await loadSessions();
    if (!isAdmin()) return;
    // Only the newest page is refreshed, so older pages already loaded stay put.
    if (rows.length <= PAGE) await loadLog();
    await loadSummary();
}

async function start() {
    mountShell();
    connectStream({});   // keeps the topbar's link indicator honest

    mountSessions();
    setInterval(refresh, 30000);
    if (!isAdmin()) {
        await loadSessions();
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

    $('crowdsec-title').closest('section').hidden = !hasPanel('crowdsec');
    $('geo-title').closest('section').hidden = !hasPanel('geo');
    if (hasPanel('crowdsec')) import('./crowdsec-panel.js').then(m => m.startCrowdsec());
    if (hasPanel('geo')) import('./geo-panel.js').then(m => m.startGeo());
    if (hasPanel('authelia')) import('./authelia-panel.js').then(m => m.startAuthelia());
    await Promise.all([loadSessions(), loadLog(), loadSummary()]);
}

start();
