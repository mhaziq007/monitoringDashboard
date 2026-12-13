/* The "Network checks" panel on the Alerts page: DNS servers, HTTPS
   certificates and VPN containers, and (for admins) their settings.
   Server: backend/dnscheck.py, backend/certcheck.py, agent.py's VPN check. */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { ago, esc } from './format.js';
import { isAdmin } from './role.js';

const $ = (id) => document.getElementById(id);
const filled = { dns: false, certs: false };
const checkedAgo = (t) => (t ? ` · checked ${ago(Date.now() / 1000 - t)}` : '');
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

function row({ tone, name, sub = '', why = '', state, more = '', title = '' }) {
    return `
        <div class="ctr netrow" data-tone="${tone}"${title ? ` title="${esc(title)}"` : ''}>
            <span class="ctr__dot"></span>
            <span class="ctr__main">
                <span class="ctr__name">${name}</span>
                ${sub ? `<span class="ctr__image">${esc(sub)}</span>` : ''}
                ${why ? `<span class="netrow__why">${esc(why)}</span>` : ''}
                ${more}
            </span>
            <span class="ctr__state">${esc(state)}</span>
        </div>`;
}

function setStatus(id, tone, text) {
    const el = $(id);
    el.dataset.tone = tone;
    el.textContent = text;
}

// --- DNS ---------------------------------------------------------------------------

function topList(label, items) {
    if (!items || !items.length) return '';
    return `<details class="netrow__more"><summary>${esc(label)}</summary><ol>${
        items.map((i) => `<li>${esc(i.name)} <span>(${i.count.toLocaleString()})</span></li>`).join('')}</ol></details>`;
}

function dnsRow(s) {
    const st = s.stats;
    const subParts = [s.address];
    if (s.ok) subParts.push(`answers ${s.answers.join(', ')} in ${s.latency} ms`);
    if (st) {
        const period = st.period_hours ? ` over ${st.period_hours >= 48 ? `${st.period_hours / 24} days` : `${st.period_hours} h`}` : '';
        subParts.push(`${st.queries.toLocaleString()} queries${period}, ${st.blocked_percent}% blocked`);
        subParts.push(`protection ${st.protection ? 'on' : 'OFF'}`);
    }
    let tone = 'ok';
    let why = '';
    if (!s.ok) {
        tone = 'crit';
        why = s.fails > 1 ? `${s.error} (${s.fails} checks in a row)` : s.error;
    } else if (st && !st.protection) {
        tone = 'warn';
        why = 'AdGuard protection is switched off';
    } else if (s.stats_error) {
        why = `Stats: ${s.stats_error}`;
    }
    const more = st ? topList('Top clients', st.top_clients) + topList('Top blocked domains', st.top_blocked) : '';
    return row({ tone, name: `<b>${esc(s.label)}</b>`, sub: subParts.join(' · '), why,
        state: s.ok ? (tone === 'warn' ? 'Unprotected' : 'OK') : (s.answers.length ? 'Wrong' : 'No answer'), more });
}

function renderDns(dns) {
    if (!dns.configured) {
        setStatus('dns-status', '', isAdmin() ? 'Not set up. Add your DNS servers below.' : 'DNS checks are not set up.');
        $('dns-list').innerHTML = '';
        if (isAdmin()) $('dns-setup').open = true;
        return;
    }
    if (!dns.checked) {
        setStatus('dns-status', '', 'Checking…');
        return;
    }
    const bad = dns.servers.filter((s) => !s.ok).length;
    setStatus('dns-status', bad ? 'crit' : 'ok',
        (bad ? `${bad} of ${plural(dns.servers.length, 'server')} failing` : `All ${plural(dns.servers.length, 'server')} answer correctly`)
        + ` for ${dns.name}${checkedAgo(dns.checked)}`);
    $('dns-list').innerHTML = dns.servers.map(dnsRow).join('');
}

// --- Certificates ------------------------------------------------------------------

function days(n) {
    if (n < 0) return 'expired';
    if (n < 1) return 'under a day';
    return `${Math.floor(n)} day${Math.floor(n) === 1 ? '' : 's'}`;
}

const PROBLEM = {
    expired: ['crit', 'Expired'],
    mismatch: ['warn', 'Wrong name'],
    untrusted: ['', 'Not public'],
    unreachable: ['', 'No answer'],
};

function renderCerts(certs, warnDays) {
    if (!certs.configured) {
        setStatus('certs-status', '', 'Certificate checks are switched off.');
        $('certs-list').innerHTML = '';
        return;
    }
    if (!certs.checked) {
        setStatus('certs-status', '', 'Checking…');
        return;
    }
    const soon = certs.certs.filter((c) => c.days_left < warnDays).length;
    const broken = certs.problems.filter((p) => p.state === 'expired' || p.state === 'mismatch').length;
    const first = certs.certs[0];
    let text = `${plural(certs.certs.length, 'certificate')}`;
    text += first ? `, next to expire in ${days(first.days_left)} (${first.subject})` : '';
    if (soon || broken) text = `${soon + broken} need attention · ${text}`;
    setStatus('certs-status', broken || (first && first.days_left <= 3) ? 'crit' : soon ? 'warn' : 'ok',
        text + checkedAgo(certs.checked));
    const rows = certs.certs.map((c) => {
        const date = new Date(c.not_after * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
        const tone = c.days_left <= 3 ? 'crit' : c.days_left < warnDays ? 'warn' : 'ok';
        const hosts = c.hosts.length > 1 ? `${c.hosts.length} names` : c.hosts[0];
        return row({ tone, name: `<b>${esc(c.subject)}</b>`, sub: `${c.issuer || 'Unknown CA'} · ${hosts} · until ${date}`,
            state: days(c.days_left), title: c.hosts.join('\n') });
    });
    rows.push(...certs.problems.map((p) => {
        const [tone, state] = PROBLEM[p.state] || ['', p.state];
        return row({ tone, name: `<b>${esc(p.host)}</b>`, sub: p.state === 'untrusted' ? 'Self-signed or private CA: not alerted' : '',
            why: p.state === 'untrusted' ? '' : p.error, state });
    }));
    $('certs-list').innerHTML = rows.join('');
}

// --- VPN ---------------------------------------------------------------------------

const VERDICT = {
    ok: ['ok', 'Protected'],
    leak: ['crit', 'Leaking'],
    down: ['warn', 'No tunnel'],
    unknown: ['', 'Unknown'],
};

function renderVpn(vpn) {
    if (!vpn.length) {
        setStatus('vpn-status', '', 'No VPN containers reported yet.');
        $('vpn-list').innerHTML = '';
        return;
    }
    const leaks = vpn.filter((v) => v.verdict === 'leak').length;
    const down = vpn.filter((v) => v.verdict === 'down').length;
    setStatus('vpn-status', leaks ? 'crit' : down ? 'warn' : 'ok',
        leaks ? `${plural(leaks, 'container')} leaking through your home connection`
            : down ? `${down} of ${plural(vpn.length, 'VPN container')} without a tunnel`
                : `${vpn.length === 1 ? 'Traffic stays' : `All ${vpn.length} containers keep traffic`} behind the VPN`);
    $('vpn-list').innerHTML = vpn.map((v) => {
        const [tone, state] = VERDICT[v.verdict] || ['', v.verdict];
        const sub = [
            v.vpn_ip ? `exit ${v.vpn_ip}${v.vpn_loc ? ` (${v.vpn_loc})` : ''}` : '',
            v.home_ip ? `home ${v.home_ip}` : '',
            v.routed.length ? `carries ${v.routed.join(', ')}` : '',
            v.stale ? 'node not reporting' : '',
        ].filter(Boolean).join(' · ');
        const why = v.verdict === 'leak' ? 'Its public address is your home address' : v.error;
        return row({ tone, name: `<b>${esc(v.host)}</b> · ${esc(v.container)}`, sub, why, state });
    }).join('');
}

// --- Tailscale -----------------------------------------------------------------------

const KEY_WARN_DAYS = 14;   // alerting.TS_KEY_WARN_DAYS

function keyText(m, now) {
    if (m.expired || (m.key_expiry && m.key_expiry <= now)) return ['crit', 'key expired'];
    if (!m.key_expiry) return ['', 'key never expires'];
    const d = (m.key_expiry - now) / 86400;
    return [d < KEY_WARN_DAYS ? 'warn' : '', d < 1.5 ? 'key expires within a day' : `key expires in ${days(Math.round(d))}`];
}

const LINK = {
    direct: ['ok', 'direct'], relayed: ['warn', 'relayed'], idle: ['', 'idle'], offline: ['', 'offline'],
};

function renderTailscale(ts) {
    const now = Date.now() / 1000;
    if (!ts.reporting.length) {
        setStatus('ts-status', '', 'No agent reports Tailscale yet. It needs the tailscale command on the machine.');
        $('ts-list').innerHTML = '';
        $('ts-links').innerHTML = '';
        return;
    }
    const keys = ts.machines.map((m) => keyText(m, now)[0]);
    const expired = keys.filter((k) => k === 'crit').length;
    const soon = keys.filter((k) => k === 'warn').length;
    const relayed = ts.links.filter((l) => l.state === 'relayed').length;
    const online = ts.machines.filter((m) => m.online).length;
    setStatus('ts-status', expired ? 'crit' : soon || relayed ? 'warn' : 'ok',
        expired ? `${plural(expired, 'key')} expired`
            : soon ? `${plural(soon, 'key')} expiring within ${KEY_WARN_DAYS} days`
                : relayed ? `${plural(relayed, 'link')} going through a relay`
                    : `${online} of ${plural(ts.machines.length, 'machine')} online · no key expiring soon`);
    $('ts-list').innerHTML = ts.machines.map((m) => {
        const [keyTone, key] = keyText(m, now);
        const tone = keyTone || (m.online ? 'ok' : '');
        const sub = [m.os, (m.ips || [])[0], key,
            m.node ? `agent on ${m.node}` : m.seen_by?.length ? `seen by ${m.seen_by.join(', ')}` : ''].filter(Boolean).join(' · ');
        return row({ tone, name: `<b>${esc(m.name || m.dns)}</b>`, sub, state: m.online ? 'online' : 'offline', title: m.dns });
    }).join('');
    $('ts-links').innerHTML = ts.links.length
        ? `<div class="net__sub">Links between nodes</div>${ts.links.map((l) => {
            const [tone, state] = LINK[l.state] || ['', l.state];
            return row({ tone, name: `${esc(l.a)} ↔ ${esc(l.b)}`, state: l.state === 'relayed' && l.relay ? `${state} (${l.relay})` : state,
                title: l.state === 'idle' ? 'No traffic between them right now, so Tailscale has not set up a path' : '' });
        }).join('')}` : '';
}

// --- Loading and forms ---------------------------------------------------------------

async function load() {
    try {
        const data = await getJson('/api/netchecks');
        renderDns(data.dns);
        renderCerts(data.certs, data.certs.warn_days);
        renderVpn(data.vpn);
    } catch (err) {
        console.error('Network checks request failed:', err);
    }
    try {
        renderTailscale(await getJson('/api/tailscale'));
    } catch (err) {
        console.error('Tailscale request failed:', err);
    }
}

async function send(path, method, body) {
    const response = await api(path, {
        method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const json = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(json.detail || `Failed (${response.status})`);
    return json;
}

function formStatus(id, message, ok = false) {
    const el = $(id);
    el.hidden = !message;
    el.textContent = message || '';
    el.style.color = ok ? 'var(--ok)' : '';
}

function fillDns(s) {
    $('dns-enabled').checked = s.enabled;
    $('dns-name').value = s.name;
    $('dns-expect').value = s.expect_text;
    $('dns-servers').value = s.servers_text;
    $('dns-username').value = s.username;
    $('dns-password').value = '';
    $('dns-password-hint').hidden = !s.has_password;
    filled.dns = true;
}

function fillCerts(s) {
    $('certs-enabled').checked = s.enabled;
    $('certs-hosts').value = s.hosts_text;
    $('certs-warn').value = s.warn_days;
    const n = s.service_hosts.length;
    $('certs-from-services').textContent = n
        ? `Already checked from your service URLs: ${s.service_hosts.join(', ')}.`
        : 'None of your service URLs use https://, so only the extra hosts below are checked.';
    filled.certs = true;
}

function dnsBody() {
    const body = {
        enabled: $('dns-enabled').checked, name: $('dns-name').value.trim(), expect: $('dns-expect').value.trim(),
        servers: $('dns-servers').value, username: $('dns-username').value.trim(),
    };
    if ($('dns-password').value) body.password = $('dns-password').value;
    return body;
}

function mountForms() {
    $('dns-setup').addEventListener('toggle', async () => {
        if ($('dns-setup').open && !filled.dns) fillDns(await getJson('/api/settings/dns'));
    });
    $('certs-setup').addEventListener('toggle', async () => {
        if ($('certs-setup').open && !filled.certs) fillCerts(await getJson('/api/settings/certs'));
    });
    $('dns-test').addEventListener('click', async () => {
        formStatus('dns-form-status', 'Testing…', true);
        try {
            const { servers } = await send('/api/dns/test', 'POST', dnsBody());
            const bad = servers.filter((s) => !s.ok);
            const stats = servers.filter((s) => s.stats_error);
            formStatus('dns-form-status', bad.length
                ? bad.map((s) => `${s.label}: ${s.error}`).join('; ')
                : `All ${plural(servers.length, 'server')} answer correctly.`
                    + (stats.length ? ` Stats: ${stats.map((s) => `${s.label}: ${s.stats_error}`).join('; ')}` : ''),
            !bad.length && !stats.length);
        } catch (err) {
            formStatus('dns-form-status', err.message);
        }
    });
    $('dns-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            fillDns(await send('/api/settings/dns', 'PUT', dnsBody()));
        } catch (err) {
            formStatus('dns-form-status', err.message);
            return;
        }
        formStatus('dns-form-status', '');
        toast('DNS check settings saved', { tone: 'ok' });
        await load();
    });
    $('certs-form').addEventListener('submit', async (event) => {
        event.preventDefault();
        formStatus('certs-form-status', 'Checking…', true);
        try {
            fillCerts(await send('/api/settings/certs', 'PUT', {
                enabled: $('certs-enabled').checked, hosts: $('certs-hosts').value,
                warn_days: Number($('certs-warn').value),
            }));
        } catch (err) {
            formStatus('certs-form-status', err.message);
            return;
        }
        formStatus('certs-form-status', '');
        toast('Certificate settings saved', { tone: 'ok' });
        await load();
    });
}

export function startNetChecksPanel() {
    if (isAdmin()) mountForms();
    load();
    setInterval(load, 60000);
}
