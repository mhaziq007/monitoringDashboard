/* The family status page: the services an admin picked, up or down, and the
   share of checks each answered this week, refreshed every minute. The link's
   token is after the # (never sent in a request line or a log) and goes to
   the server in the X-Status-Token header. No sign-in, nothing else asked. */

const $ = (id) => document.getElementById(id);
const token = decodeURIComponent(location.hash.slice(1));
const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function dayName(i, days) {
    const d = new Date(Date.now() - (days - 1 - i) * 86400000);
    return d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
}

async function load() {
    let r;
    try {
        r = await fetch('api/public/status', { headers: { 'X-Status-Token': token }, cache: 'no-store' });
    } catch {
        $('sp-summary').textContent = 'Cannot reach the status page right now. It will try again in a minute.';
        $('sp-summary').dataset.tone = 'warn';
        return;
    }
    if (r.status === 404 || !token) {
        $('sp-missing').hidden = false;
        $('sp-list').innerHTML = '';
        $('sp-summary').textContent = '';
        return;
    }
    if (!r.ok) return;
    const d = await r.json();
    $('sp-missing').hidden = true;
    document.title = d.title;
    $('sp-title').textContent = d.title;
    const down = d.services.filter((s) => s.up === false);
    const summary = $('sp-summary');
    summary.dataset.tone = !d.services.length ? '' : down.length ? 'crit' : 'ok';
    summary.textContent = !d.services.length ? 'Nothing to show yet.'
        : down.length ? `${down.map((s) => s.name).join(', ')} ${down.length === 1 ? 'is' : 'are'} down right now.`
            : 'Everything is working.';
    $('sp-list').innerHTML = d.services.map((s) => {
        const state = s.up === null ? 'unknown' : s.up ? 'up' : 'down';
        const days = s.days || [];
        return `
            <li class="sp__item" data-state="${state}">
                <span class="sp__dot" aria-hidden="true"></span>
                <span class="sp__name">${esc(s.name)}</span>
                <span class="sp__state">${state === 'up' ? 'Working' : state === 'down' ? 'Down' : 'Not checked yet'}</span>
                <span class="sp__week" aria-label="The last ${days.length} days">${days.map((v, i) => `<i data-level="${
                    v === null ? 'none' : v >= 0.999 ? 'full' : v >= 0.95 ? 'most' : 'poor'}" title="${esc(dayName(i, days.length))}: ${
                    v === null ? 'not checked' : `${(v * 100).toFixed(1)}% up`}"></i>`).join('')}</span>
                <span class="sp__pct">${s.pct === null ? '' : `${s.pct.toFixed(s.pct >= 99.95 ? 0 : 1)}% this week`}</span>
            </li>`;
    }).join('');
    $('sp-foot').textContent = `Checked every 30 seconds · updated ${new Date(d.checked * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}

load();
setInterval(load, 60000);
window.addEventListener('hashchange', () => location.reload());
