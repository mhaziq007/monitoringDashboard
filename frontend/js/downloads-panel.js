/* Downloads on the Media page: what qBittorrent is doing, and each Arr app's
   own health checks and queue. Titles only for accounts Settings allows.
   Server: backend/api_downloads.py. */

import { getJson } from './api.js';
import { esc, speed, uptime } from './format.js';

const $ = (id) => document.getElementById(id);
const READ_EVERY = 30000;
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;

const STATE = {
    errored: 'Error', stalled: 'Stalled', metadata: 'Fetching metadata', downloading: '',
    checking: 'Checking', queued: 'Queued', paused: 'Paused',
};

function eta(seconds) {
    if (!seconds || seconds >= 8640000) return '';
    return seconds < 60 ? 'under a minute left' : `${uptime(seconds)} left`;
}

function torrentRow(t, stalledHours) {
    const pct = Math.round(t.progress * 1000) / 10;
    let state;
    let tone = '';
    if (t.group === 'downloading') {
        state = [speed(t.dlspeed), eta(t.eta)].filter(Boolean).join(' · ');
    } else if (t.stalled_for != null) {
        state = `${STATE[t.group]} ${uptime(t.stalled_for)}`;
        tone = t.stalled_for >= stalledHours * 3600 ? 'warn' : '';
    } else {
        state = t.group === 'errored' ? `Error: ${t.state}` : STATE[t.group];
        tone = t.group === 'errored' ? 'crit' : '';
    }
    return `<div class="torrent" data-group="${esc(t.group)}" data-tone="${tone}">
        <div class="torrent__head">
            <span class="torrent__name" title="${esc(t.name)}">${esc(t.name)}</span>
            ${t.category ? `<span class="chip">${esc(t.category)}</span>` : ''}
        </div>
        <div class="meter"><span class="meter__fill" style="width:${pct}%"></span></div>
        <div class="torrent__foot"><span>${pct}%</span><span class="torrent__state">${esc(state)}</span></div>
    </div>`;
}

function renderQbit(q, stalledHours) {
    $('qb').hidden = !q;
    if (!q) return { stalled: 0, errored: 0, problem: '' };
    const c = q.counts || {};
    const st = q.status;
    const facts = [];
    if (st.ok === false) {
        facts.push(`<span class="qb__fact" data-tone="crit">qBittorrent is not answering: ${esc(st.error)}</span>`);
    } else if (q.connection !== undefined) {
        const tone = q.connection === 'disconnected' ? 'crit' : q.connection === 'firewalled' ? 'warn' : 'ok';
        facts.push(`<span class="qb__fact"><i class="fa-solid fa-arrow-down"></i>${speed(q.dl_speed)}</span>`,
            `<span class="qb__fact"><i class="fa-solid fa-arrow-up"></i>${speed(q.up_speed)}</span>`,
            `<span class="qb__fact" data-tone="${tone}"><i class="fa-solid fa-plug"></i>${esc(q.connection || '—')}</span>`);
        for (const [key, word] of [['downloading', 'downloading'], ['metadata', 'fetching metadata'],
            ['stalled', 'stalled'], ['queued', 'queued'], ['paused', 'paused'], ['errored', 'in error'],
            ['seeding', 'seeding']]) {
            if (c[key]) {
                const tone2 = key === 'errored' ? 'crit' : key === 'stalled' ? 'warn' : '';
                facts.push(`<span class="qb__fact" data-tone="${tone2}"><b>${n(c[key])}</b> ${word}</span>`);
            }
        }
        if (q.version) facts.push(`<span class="qb__fact qb__version">qBittorrent ${esc(q.version)}</span>`);
    }
    $('qb-strip').innerHTML = facts.join('');
    const list = q.torrents || [];
    $('qb-list').innerHTML = list.map((t) => torrentRow(t, stalledHours)).join('');
    const more = $('qb-more');
    more.hidden = !(q.listed_total > list.length) && q.torrents !== null;
    more.textContent = q.torrents === null ? 'Download names are shown to admins.'
        : `And ${n(q.listed_total - list.length)} more.`;
    const longStalled = list.filter((t) => t.stalled_for != null && t.stalled_for >= stalledHours * 3600).length;
    return { stalled: q.torrents === null ? 0 : longStalled, errored: c.errored || 0 };
}

function appTile(app) {
    const st = app.status;
    const health = app.health.filter((h) => h.type !== 'notice');
    const notices = app.health.filter((h) => h.type === 'notice');
    const q = app.queue;
    let state;
    let tone;
    if (st.ok === false) {
        [state, tone] = ['Not answering', 'crit'];
    } else if (st.ok === null) {
        [state, tone] = ['Reading…', ''];
    } else if (health.length) {
        [state, tone] = [plural(health.length, 'warning'), health.some((h) => h.type === 'error') ? 'crit' : 'warn'];
    } else {
        [state, tone] = ['Healthy', 'ok'];
    }
    const issues = st.ok === false ? `<li data-type="error">${esc(st.error)}</li>`
        : [...health, ...notices].map((h) => `<li data-type="${esc(h.type)}">${esc(h.message || h.source)}${
            h.wiki ? ` <a href="${esc(h.wiki)}" target="_blank" rel="noopener">Wiki</a>` : ''}</li>`).join('');
    let queue = '';
    if (q) {
        const line = q.total ? plural(q.total, 'item') + ' in the queue' : 'Queue empty';
        const attention = q.problem_count ? ` · <span class="arr__attention">${n(q.problem_count)} need${
            q.problem_count === 1 ? 's' : ''} attention</span>` : '';
        const problems = (q.problems || []).slice(0, 5).map((p) => `<li><b>${esc(p.title)}</b>${
            esc(p.message || p.state)}</li>`).join('');
        queue = `<p class="arr__queue">${line}${attention}</p>${problems ? `<ul class="arr__problems">${problems}</ul>` : ''}`;
    }
    return `<article class="arr__app" data-tone="${tone}">
        <header class="arr__head">
            <span class="arr__name">${esc(app.name)}</span>
            ${app.version ? `<span class="arr__version">${esc(app.version)}</span>` : ''}
            <span class="arr__state">${state}</span>
        </header>
        ${issues ? `<ul class="arr__issues">${issues}</ul>` : ''}
        ${queue}
    </article>`;
}

function render(data) {
    const qb = renderQbit(data.qbit, data.stalled_hours);
    $('arr').innerHTML = data.apps.map(appTile).join('');
    $('arr').hidden = !data.apps.length;

    const warnings = data.apps.reduce((sum, a) => sum + a.health.filter((h) => h.type !== 'notice').length, 0);
    const attention = data.apps.reduce((sum, a) => sum + (a.queue?.problem_count || 0), 0);
    const down = data.apps.filter((a) => a.status.ok === false).length + (data.qbit?.status.ok === false ? 1 : 0);
    const parts = [
        down && `${down} not answering`,
        warnings && plural(warnings, 'health warning'),
        attention && `${n(attention)} in a queue need${attention === 1 ? 's' : ''} attention`,
        qb.stalled && `${n(qb.stalled)} stalled over ${data.stalled_hours} h`,
        qb.errored && `${n(qb.errored)} in error`,
    ].filter(Boolean);
    const line = $('dl-status');
    line.dataset.tone = down || qb.errored ? 'crit' : parts.length ? 'warn' : 'ok';
    line.textContent = parts.length ? parts.join(' · ') : 'All healthy';
}

export function startDownloadsPanel(connected) {
    const read = async () => {
        let data;
        try {
            data = await getJson('/api/downloads');
        } catch (err) {
            console.error('Downloads request failed:', err);
            return;
        }
        const on = Boolean(data.apps.length || data.qbit);
        connected(on);
        $('dl-block').hidden = !on;
        if (on) render(data);
    };
    read();
    setInterval(() => { if (!document.hidden) read(); }, READ_EVERY);
}
