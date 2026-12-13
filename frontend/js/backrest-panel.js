/* Backups on the Health page: each Backrest plan's last run, its last good
   backup and its last 30 days. Server: backend/backrest.py. */

import { getJson } from './api.js';
import { esc, ago, bytes } from './format.js';

const $ = (id) => document.getElementById(id);
const READ_EVERY = 5 * 60000;
const n = (value) => Number(value).toLocaleString();

/** When, from now: "in 3h 20m", "now". */
function until(seconds) {
    if (seconds <= 60) return 'now';
    return `in ${ago(seconds).replace(' ago', '')}`;
}

function planRow(p, now, staleHours) {
    const last = p.last;
    const finished = p.last_finished;
    const stale = p.next && p.last_good && now - p.last_good >= staleHours * 3600;
    const failed = finished?.status === 'failed';
    const tone = failed ? 'crit' : stale || finished?.status === 'warning' ? 'warn' : !last ? 'off' : 'ok';
    let lastText;
    if (!last) lastText = 'Never run';
    else if (last.status === 'running' || last.status === 'pending') {
        lastText = `<b>${last.status === 'running' ? 'Running' : 'Pending'}</b> since ${ago(now - last.time)}`;
    } else {
        const word = { ok: 'Backed up', warning: 'Backed up with warnings', failed: 'Failed', cancelled: 'Cancelled' };
        lastText = `<b>${word[last.status] || last.status}</b> ${ago(now - last.time)}`;
    }
    const good = failed || stale
        ? (p.last_good ? ` · last good ${ago(now - p.last_good)}` : ' · no good backup yet') : '';
    const days = p.history.length
        ? `<div class="days" aria-label="Last 30 days">${p.history.map((d) => `<i data-state="${esc(d.state)}"${
            d.overdue ? ' data-overdue' : ''} title="${d.day ? new Date(d.day * 1000).toLocaleDateString() : ''}: ${
            esc(d.state === 'none' ? 'no backup' : d.state)}"></i>`).join('')}</div>`
        : `<div class="plan__meta">${n(p.ok_30d)} good, ${n(p.failed_30d)} failed in 30 days</div>`;
    const meta = [
        p.next ? `next ${until(p.next - now)}` : 'not scheduled',
        `${n(p.snapshots)} snapshots`,
        p.protected ? bytes(p.protected) : '',
    ].filter(Boolean).join(' · ');
    return `<div class="plan" data-tone="${tone}">
        <div class="plan__name"><span>${esc(p.id)}</span></div>
        <div class="plan__last">${lastText}${good}</div>
        ${days}
        <div class="plan__meta">${meta}</div>
    </div>`;
}

async function load() {
    let data;
    try {
        data = await getJson('/api/backrest');
    } catch (err) {
        console.error('Backrest request failed:', err);
        return;
    }
    const { status, plans } = data;
    $('backups-block').hidden = !status.configured;
    if (!status.configured) return;
    $('backups-hours').textContent = data.stale_hours;
    const now = data.now;
    const line = $('backups-status');
    const failed = plans.filter((p) => p.last_finished?.status === 'failed').length;
    if (status.ok === false) {
        line.dataset.tone = 'crit';
        line.textContent = `Backrest is not answering: ${status.error}${plans.length ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        line.dataset.tone = '';
        line.textContent = 'Reading Backrest…';
    } else if (!plans.length) {
        line.dataset.tone = 'warn';
        line.textContent = 'Backrest has no backup plans';
    } else {
        const stale = plans.filter((p) => p.next && p.last_good && now - p.last_good >= data.stale_hours * 3600).length;
        line.dataset.tone = failed ? 'crit' : stale ? 'warn' : 'ok';
        line.textContent = [
            failed && `${failed} of ${plans.length} plans failed their last backup`,
            stale && `${stale} without a good backup for ${data.stale_hours} h`,
            !failed && !stale && `All ${plans.length} plan${plans.length === 1 ? '' : 's'} backed up`,
            `checked ${ago(Date.now() / 1000 - status.checked)}`,
        ].filter(Boolean).join(' · ');
    }
    $('backups-list').innerHTML = plans.map((p) => planRow(p, now, data.stale_hours)).join('');
}

export function startBackrestPanel() {
    load();
    setInterval(load, READ_EVERY);
}
