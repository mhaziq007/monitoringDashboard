/* Requests (Seerr) and transcodes (Tdarr) on the Media page. Titles, who
   asked and file names reach viewers only when Settings allows.
   Server: backend/api_integrations.py (seerr.py, tdarr.py). */

import { hasPanel } from './capabilities.js';
import { getJson } from './api.js';
import { esc, ago } from './format.js';

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;
const SEERR_EVERY = 5 * 60000;
const TDARR_EVERY = 60000;
const SHOWN = 6;

const fact = (html, tone = '') => `<span class="qb__fact"${tone ? ` data-tone="${tone}"` : ''}>${html}</span>`;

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

function tile(title, state, tone, rows, more = 0) {
    return `<article class="arr__app" data-tone="${tone}">
        <header class="arr__head"><span class="arr__name">${title}</span><span class="arr__state">${state}</span></header>
        <ul class="rows">${rows}</ul>
        ${more > 0 ? `<p class="arr__queue">And ${n(more)} more.</p>` : ''}
    </article>`;
}

// --- Seerr ------------------------------------------------------------------------

function requestRow(r, now, when) {
    const kind = r.type === 'tv' ? (r.seasons.length ? `TV · S${r.seasons.join(', ')}` : 'TV') : 'Movie';
    const meta = [r.requested_by && `by ${esc(r.requested_by)}`, when(r, now)].filter(Boolean).join(' · ');
    return `<li>
        <span class="rows__main" title="${esc(r.title)}">${esc(r.title)}</span>
        <span class="rows__sub">${kind}${r.is4k ? ' · 4K' : ''}</span>
        <span class="rows__meta">${meta}</span>
    </li>`;
}

const asked = (r, now) => (r.created ? `asked ${ago(now - r.created)}` : '');
const approved = (r, now) => ((r.updated || r.created) ? `approved ${ago(now - (r.updated || r.created))}` : '');

async function readSeerr() {
    let r;
    try {
        r = await getJson('/api/seerr');
    } catch (err) {
        console.error('Seerr request failed:', err);
        return;
    }
    const on = r.status.configured;
    $('seerr-block').hidden = !on;
    if (!on) return false;
    const c = r.counts;
    const trouble = (c?.pending || 0) + (r.stuck_count || 0) + (r.failed_total || 0);
    headline($('seerr-status'), r.status, 'Seerr', c ? `${plural(c.total, 'request')} · Seerr ${r.version}` : '',
        r.failed_total ? 'crit' : trouble ? 'warn' : 'ok', !!c);
    const open = $('seerr-open');
    open.hidden = !r.url;
    if (r.url) open.href = `${r.url}/requests`;
    const facts = [];
    if (c) {
        facts.push(fact(`<b>${n(c.pending)}</b> waiting for approval`, c.pending ? 'warn' : ''),
            fact(`<b>${n(c.processing)}</b> on the way`));
        if (r.stuck_count) facts.push(fact(`<b>${n(r.stuck_count)}</b> not arrived after ${r.stuck_days} d`, 'warn'));
        if (r.failed_total) facts.push(fact(`<b>${n(r.failed_total)}</b> failed`, 'crit'));
        facts.push(fact(`<b>${n(c.available)}</b> available`, 'ok'));
        if (c.declined) facts.push(fact(`${n(c.declined)} declined`));
    }
    $('seerr-strip').innerHTML = facts.join('');
    const now = r.now;
    const tiles = [];
    if (r.names && c) {
        const stuckIds = new Set((r.stuck || []).map((x) => x.id));
        const onWay = (r.waiting || []).filter((x) => !stuckIds.has(x.id));
        if (r.pending?.length) {
            tiles.push(tile('Waiting for approval', plural(c.pending, 'request'), 'warn',
                r.pending.slice(0, SHOWN).map((x) => requestRow(x, now, asked)).join(''), c.pending - SHOWN));
        }
        if (r.failed?.length) {
            tiles.push(tile('Failed', 'retry in Seerr', 'crit',
                r.failed.slice(0, SHOWN).map((x) => requestRow(x, now, asked)).join(''), r.failed_total - SHOWN));
        }
        if (r.stuck?.length) {
            tiles.push(tile('Not arrived', `after ${plural(r.stuck_days, 'day')}`, 'warn',
                r.stuck.slice(0, SHOWN).map((x) => requestRow(x, now, approved)).join(''), r.stuck.length - SHOWN));
        }
        if (onWay.length) {
            tiles.push(tile('On the way', 'approved, downloading', '',
                onWay.slice(0, SHOWN).map((x) => requestRow(x, now, approved)).join(''), onWay.length - SHOWN));
        }
    }
    $('seerr-lists').innerHTML = tiles.join('');
    $('seerr-lists').hidden = !tiles.length;
    const hint = $('seerr-hint');
    hint.hidden = r.names || !c;
    hint.textContent = 'Titles and who asked are shown to admins.';
    return true;
}

// --- Tdarr ------------------------------------------------------------------------

function workerRow(w, node) {
    const pct = w.percent ?? 0;
    const type = w.type.replace(/^transcode/, 'Transcode ').replace(/^healthcheck/, 'Health check ')
        .replace(/(gpu|cpu)$/i, (m) => m.toUpperCase()).trim();
    const state = [w.fps ? `${w.fps} fps` : '', w.eta ? `${w.eta} left` : ''].filter(Boolean).join(' · ');
    return `<div class="torrent" data-group="downloading">
        <div class="torrent__head">
            <span class="torrent__name" title="${esc(w.file)}">${esc(w.file || 'A file')}</span>
            <span class="chip">${esc(type || 'Worker')}</span>
        </div>
        <div class="meter"><span class="meter__fill" style="width:${Math.min(100, pct)}%"></span></div>
        <div class="torrent__foot"><span>${w.percent != null ? `${pct}%` : esc(w.status)} · ${esc(node)}</span>
            <span class="torrent__state">${esc(state)}</span></div>
    </div>`;
}

async function readTdarr() {
    let r;
    try {
        r = await getJson('/api/tdarr');
    } catch (err) {
        console.error('Tdarr request failed:', err);
        return;
    }
    const on = r.status.configured;
    $('tdarr-block').hidden = !on;
    if (!on) return false;
    const d = r.data;
    const queued = d ? d.transcode_queue + d.health_queue : 0;
    const failed = d ? d.transcode_failed + d.health_failed : 0;
    const workers = d ? d.nodes.flatMap((node) => node.workers.map((w) => [w, node.name])) : [];
    let line = '';
    let tone = 'ok';
    if (d) {
        if (!d.nodes.length) [line, tone] = ['No node is connected', queued ? 'warn' : ''];
        else if (workers.length) line = `${plural(workers.length, 'worker')} running · ${n(queued)} to go`;
        else if (queued && d.nodes.every((x) => x.paused)) [line, tone] = [`Paused with ${n(queued)} waiting`, ''];
        else if (queued) [line, tone] = [`${plural(queued, 'file')} waiting, nothing running`, 'warn'];
        else line = 'Nothing to do';
        if (r.idle_since && queued) line += ` (since ${ago(r.now - r.idle_since)})`;
    }
    headline($('tdarr-status'), r.status, 'Tdarr', line, tone, !!d);
    const open = $('tdarr-open');
    open.hidden = !r.url;
    if (r.url) open.href = r.url;
    const facts = [];
    if (d) {
        facts.push(fact(`<b>${n(d.transcode_queue)}</b> to transcode`), fact(`<b>${n(d.health_queue)}</b> to health-check`),
            fact(`<b>${n(d.transcoded)}</b> transcoded`, 'ok'));
        if (failed) facts.push(fact(`<b>${n(failed)}</b> failed`, 'crit'));
        if (d.saved != null) {
            // In GB as Tdarr itself shows it, so the two agree.
            const gb = Math.abs(d.saved) / 1e9;
            const size = gb >= 1000 ? `${(gb / 1000).toFixed(2)} TB` : `${gb.toFixed(1)} GB`;
            facts.push(fact(d.saved >= 0 ? `Saved <b>${size}</b>` : `Grew <b>${size}</b>`));
        }
        const paused = d.nodes.filter((x) => x.paused).length;
        facts.push(fact(`<i class="fa-solid fa-server"></i>${plural(d.nodes.length, 'node')}${
            paused ? `, ${n(paused)} paused` : ''}`, paused ? 'warn' : ''));
    }
    $('tdarr-strip').innerHTML = facts.join('');
    $('tdarr-workers').innerHTML = workers.map(([w, node]) => workerRow(w, node)).join('');
    const files = d?.failed_files || [];
    $('tdarr-failed').innerHTML = files.length ? tile('Failed lately', 'see Error/Cancelled in Tdarr', 'crit',
        files.map((f) => `<li><span class="rows__main" title="${esc(f)}">${esc(f)}</span></li>`).join('')) : '';
    return true;
}

/** `connected(part, on)` tells the Media page whether each part is set up. */
export function startLibraryPanels(connected) {
    const seerr = async () => { const on = await readSeerr(); if (on !== undefined) connected('seerr', on); };
    const tdarr = async () => { const on = await readTdarr(); if (on !== undefined) connected('tdarr', on); };
    if (hasPanel('seerr')) {
        seerr();
        setInterval(seerr, SEERR_EVERY);
    }
    if (hasPanel('tdarr')) {
        tdarr();
        setInterval(tdarr, TDARR_EVERY);
    }
}
