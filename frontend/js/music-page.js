/* Music page: Navidrome (what is playing, the library and its scans, albums
   added, played lately and played most) and Explo (the discovery playlists,
   and which tracks made it into the library). What people play and the
   playlists reach viewers only when Settings allows. Covers come through the
   dashboard server. Server: backend/api_more.py (navidrome.py, explo.py). */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { getJson } from './api.js';
import { ago, esc } from './format.js';
import { fillImages } from './blob-images.js';
import { mountSummary, summaryCard } from './app-summary.js';

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;
const fact = (html, tone = '') => `<span class="qb__fact"${tone ? ` data-tone="${tone}"` : ''}>${html}</span>`;
const loaded = { nd: hasPanel('navidrome') ? null : false, ex: hasPanel('explo') ? null : false };
const summary = mountSummary($('music-summary'), ['library', 'discovery']);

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

function showEmpty() {
    if (loaded.nd === null || loaded.ex === null) return;
    $('music-empty').hidden = loaded.nd || loaded.ex;
}

function openLink(id, url) {
    $(id).hidden = !url;
    if (url) $(id).href = url;
}

const cover = (path, cls = 'cover') => (path
    ? `<span class="${cls}" data-poster><img alt="" data-blob="${esc(path)}"></span>`
    : `<span class="${cls}" data-poster="none"><i class="fa-solid fa-compact-disc"></i></span>`);
const clock = (s) => (s == null ? '' : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, '0')}`);

// --- Navidrome ------------------------------------------------------------------------

function ndCover(id) {
    return id ? `/api/navidrome/covers/${encodeURIComponent(id)}` : '';
}

function playingCard(p) {
    const pct = p.duration ? Math.min(100, (p.position / p.duration) * 100) : 0;
    const paused = p.state && p.state !== 'playing';
    return `
        <article class="track-now"${paused ? ' data-paused="true"' : ''}>
            ${cover(ndCover(p.cover), 'cover cover--lg')}
            <div class="track-now__body">
                <p class="track-now__title">${esc(p.title)}</p>
                <p class="track-now__sub">${esc([p.artist, p.album].filter(Boolean).join(' — '))}</p>
                <p class="track-now__who"><i class="fa-solid fa-user"></i>${esc(p.user)}${p.player
                    ? ` <span>${esc(p.player)}</span>` : ''}${paused ? ' <span class="track-now__state">Paused</span>' : ''}</p>
                <div class="meter"><i class="meter__fill" style="width:${pct}%"></i></div>
                <p class="track-now__time"><span>${clock(p.position)}</span><span>${[p.suffix?.toUpperCase(),
                    p.bitrate ? `${p.bitrate} kbps` : '', clock(p.duration)].filter(Boolean).join(' · ')}</span></p>
            </div>
        </article>`;
}

function albumTile(a, now) {
    return `
        <div class="album" title="${esc([a.name, a.artist, a.year].filter(Boolean).join(' · '))}">
            ${cover(ndCover(a.cover), 'cover cover--square')}
            <p class="album__name">${esc(a.name)}</p>
            <p class="album__sub">${esc(a.artist)}${a.added ? ` · ${ago(now - a.added)}` : ''}</p>
        </div>`;
}

function albumRow(a, now, what) {
    const note = what === 'frequent' ? plural(a.plays, 'play') : a.played ? ago(now - a.played) : '';
    return `
        <li class="album-row">
            ${cover(ndCover(a.cover), 'cover cover--sm')}
            <span class="album-row__text"><b>${esc(a.name)}</b><span>${esc(a.artist)}</span></span>
            <span class="album-row__note">${esc(note)}</span>
        </li>`;
}

async function readNavidrome() {
    let d;
    try {
        d = await getJson('/api/navidrome');
    } catch (err) {
        console.error('Navidrome request failed:', err);
        return;
    }
    loaded.nd = d.status.configured;
    $('nd-block').hidden = !d.status.configured;
    showEmpty();
    if (!d.status.configured) return summary('library', '');
    openLink('nd-open', d.url);
    const scan = d.scan;
    const playingCount = d.playing_count ?? 0;
    headline($('nd-status'), d.status, 'Navidrome',
        scan ? `${plural(scan.songs ?? 0, 'song')}${playingCount ? ` · ${playingCount} playing` : ''}` : 'Navidrome',
        scan?.error ? 'warn' : 'ok', Boolean(scan));
    const scanNote = scan?.error ? 'Last scan failed' : scan?.scanning ? 'Scanning library'
        : scan?.last ? `Scanned ${ago(d.now - scan.last)}` : 'Navidrome library';
    summary('library', [
        summaryCard('music', 'Songs', scan?.songs == null ? null : n(scan.songs), scanNote, scan?.error ? 'warn' : ''),
        summaryCard('folder-open', 'Folders', scan?.folders == null ? null : n(scan.folders), 'Library folders'),
        summaryCard('headphones', 'Now playing', d.playing_count, playingCount ? 'Listening sessions' :
            d.playing_count == null ? 'Awaiting playback data' : 'No active sessions', playingCount ? 'ok' : ''),
    ].join(''));
    $('nd-strip').hidden = !scan?.error;
    $('nd-strip').textContent = scan?.error ? `Scan failed: ${scan.error}` : '';
    $('nd-names').hidden = d.names;
    const playing = d.playing || [];
    $('nd-now-part').hidden = !playing.length;
    $('nd-now').innerHTML = playing.map(playingCard).join('');
    const lists = d.lists || {};
    $('nd-new-part').hidden = !(lists.newest || []).length;
    $('nd-new').innerHTML = (lists.newest || []).map((a) => albumTile(a, d.now)).join('');
    $('nd-cols').hidden = !(lists.recent || []).length && !(lists.frequent || []).length;
    $('nd-recent').innerHTML = (lists.recent || []).slice(0, 8).map((a) => albumRow(a, d.now, 'recent')).join('')
        || '<li class="field__hint">Nothing played yet.</li>';
    $('nd-frequent').innerHTML = (lists.frequent || []).slice(0, 8).map((a) => albumRow(a, d.now, 'frequent')).join('')
        || '<li class="field__hint">Nothing played yet.</li>';
    fillImages($('nd-block'));
}

// --- Explo ----------------------------------------------------------------------------

let explo = null;
let exploTab = localStorage.getItem('exploTab') || '';

function filterTracks() {
    const query = $('ex-search').value.trim().toLowerCase();
    const filter = $('ex-filter').value;
    const rows = $('ex-tracks').children;
    let visible = 0;
    for (const row of rows) {
        row.hidden = (filter !== 'all' && row.dataset.library !== filter)
            || !row.querySelector('.ex-track__text').textContent.toLowerCase().includes(query);
        if (!row.hidden) visible++;
    }
    $('ex-result').textContent = visible ? `${visible} of ${rows.length}` : 'No matching tracks';
}

function renderExploTracks() {
    const lists = explo?.playlists || [];
    const list = lists.find((p) => p.id === exploTab) || lists[0];
    if (!list) {
        $('ex-filters').hidden = true;
        // Accounts not shown the tracks: each playlist's counts only.
        $('ex-tracks').innerHTML = '';
        $('ex-strip').innerHTML = (explo?.counts || []).map((c) => fact(`${esc(c.name)} <b>${c.tracks}</b>${
            c.in_library ? ` · ${c.in_library} in the library` : ''}`)).join('');
        $('ex-strip').hidden = !$('ex-strip').innerHTML;
        return;
    }
    $('ex-strip').hidden = false;
    exploTab = list.id;
    document.querySelectorAll('#ex-tabs button').forEach((b) => {
        const on = b.dataset.id === list.id;
        b.classList.toggle('is-active', on);
        b.setAttribute('aria-selected', String(on));
    });
    const found = list.tracks.filter((t) => t.in_library === true).length;
    const missing = list.tracks.filter(t => t.in_library === false).length;
    const known = found + missing > 0;
    $('ex-filters').hidden = !list.tracks.length;
    $('ex-filter').hidden = !known;
    if (!known) $('ex-filter').value = 'all';
    $('ex-strip').innerHTML = [
        fact(`<b>${list.tracks.length}</b> tracks`),
        known ? fact(`<i class="fa-solid fa-check"></i><b>${found}</b> in the library`, 'ok') : '',
        missing ? fact(`<b>${missing}</b> not found`, 'warn') : '',
        list.custom && list.source ? fact(`Imported from ${esc(list.source.replace('_', ' '))}`) : '',
        list.fetched ? fact(`Fetched ${ago(Date.now() / 1000 - list.fetched)}`) : '',
    ].join('');
    $('ex-tracks').innerHTML = list.tracks.map((t) => `
        <li class="ex-track" data-library="${t.in_library == null ? 'unknown' : t.in_library ? 'found' : 'missing'}"${t.in_library === false ? ' data-missing="true"' : ''}>
            <span class="ex-track__rank">${t.rank ?? ''}</span>
            ${cover(t.cover ? `/api/explo/covers/${encodeURIComponent(t.cover)}` : '', 'cover cover--sm')}
            <span class="ex-track__text"><b>${esc(t.title)}</b><span>${esc([t.artist, t.album].filter(Boolean).join(' — '))}</span></span>
            <span class="ex-track__state">${t.in_library === true ? '<i class="fa-solid fa-check"></i>In the library'
                : t.in_library === false ? 'Not found' : ''}</span>
        </li>`).join('');
    filterTracks();
    fillImages($('ex-tracks'));
}

async function readExplo() {
    let d;
    try {
        d = await getJson('/api/explo');
    } catch (err) {
        console.error('Explo request failed:', err);
        return;
    }
    loaded.ex = d.status.configured;
    $('ex-block').hidden = !d.status.configured;
    showEmpty();
    if (!d.status.configured) return summary('discovery', '');
    openLink('ex-open', d.url);
    const counts = d.counts || [];
    summary('discovery', summaryCard('compass', 'Playlists', d.counts ? counts.length : null,
        d.run?.running ? 'Refreshing playlists' : 'Explo discovery'));
    headline($('ex-status'), d.status, 'Explo',
        `${plural(counts.length, 'playlist')}${d.run?.running ? ' · a run is going' : d.run?.exit_code
            ? ` · the last run ended with code ${d.run.exit_code}` : ''}`,
        d.run?.exit_code ? 'warn' : 'ok', Boolean(d.counts));
    $('ex-names').hidden = d.names;
    explo = d;
    const lists = d.playlists || [];
    $('ex-tabs').hidden = !lists.length;
    $('ex-tabs').innerHTML = lists.map((p) => `
        <button type="button" role="tab" data-id="${esc(p.id)}">${esc(p.name)}</button>`).join('');
    renderExploTracks();
}

function start() {
    mountShell();
    $('ex-search').addEventListener('input', filterTracks);
    $('ex-filter').addEventListener('change', filterTracks);
    $('ex-tabs').addEventListener('click', (event) => {
        const btn = event.target.closest('button[data-id]');
        if (!btn) return;
        exploTab = btn.dataset.id;
        $('ex-search').value = '';
        $('ex-filter').value = 'all';
        $('ex-tracks').scrollTop = 0;
        localStorage.setItem('exploTab', exploTab);
        renderExploTracks();
    });
    if (hasPanel('navidrome')) {
        readNavidrome();
        setInterval(readNavidrome, 30000);
    }
    if (hasPanel('explo')) {
        readExplo();
        setInterval(readExplo, 5 * 60000);
    }
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
