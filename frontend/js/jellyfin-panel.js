/* Jellyfin on the Media page: what is playing (and whether it is transcoded,
   why, and on what hardware) and what was added. Viewers see the counts only,
   unless Settings shows them more. Server: backend/api_media.py. */

import { getJson } from './api.js';
import { esc, ago } from './format.js';
import { fillImages } from './blob-images.js';

const $ = (id) => document.getElementById(id);
const READ_EVERY = 30000;
// What is playing as last read, and when: positions move on every second from there.
const shown = { playing: [], at: 0 };
const n = (value) => Number(value).toLocaleString();

/** 2713 s -> "45:13", 4000 s -> "1:06:40". */
function clock(seconds) {
    const s = Math.max(0, Math.floor(seconds || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const ss = String(s % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

const poster = (id, label) => `<div class="poster" data-poster>${id
    ? `<img data-blob="/api/jellyfin/posters/${esc(id)}" alt="">` : ''}<span class="poster__none" aria-hidden="true">${
    esc((label || '?').slice(0, 1))}</span></div>`;

/** "Transcode · VAAPI · 1080p H264", or "Direct play". */
function method(p) {
    if (!p.transcode) return esc(p.method || 'Playing');
    const t = p.transcode;
    const parts = ['Transcode'];
    parts.push(t.hardware ? t.hardware.toUpperCase() : 'software');
    if (!t.video_direct && t.height) parts.push(`${t.height}p ${esc((t.video_codec || '').toUpperCase())}`.trim());
    else if (t.video_direct) parts.push('audio only');
    return parts.join(' · ');
}

/** Where `p` is now: its reported position plus the time since, unless paused. */
function positionNow(p) {
    if (p.position == null) return null;
    const moved = p.paused ? 0 : (performance.now() - shown.at) / 1000;
    const at = p.position + moved;
    return p.item.runtime ? Math.min(at, p.item.runtime) : at;
}

const timeText = (p, at) => {
    const runtime = p.item.runtime;
    return `${at == null ? '–' : clock(at)}${runtime ? ` / ${clock(runtime)}` : ''}`;
};

function playingCard(p, i) {
    const runtime = p.item.runtime;
    const at = positionNow(p);
    const pct = runtime && at != null ? Math.min(100, (at / runtime) * 100) : 0;
    const where = [p.device, p.client].filter(Boolean).join(' · ');
    const unknown = at == null ? ` title="${esc(p.client || 'The player')} has not reported where it is"` : '';
    const tone = !p.transcode ? 'direct' : p.transcode.hardware ? 'transcode' : 'software';
    const why = p.transcode?.reasons?.length ? `<p class="play__why">${esc(p.transcode.reasons.join(', '))}</p>` : '';
    return `<article class="play" data-tone="${tone}" data-i="${i}"${p.paused ? ' data-paused' : ''}>
        ${poster(p.item.poster, p.item.title)}
        <div class="play__main">
            <h3 class="play__title">${esc(p.item.title)}</h3>
            ${p.item.subtitle ? `<p class="play__sub">${esc(p.item.subtitle)}</p>` : ''}
            <p class="play__who"><i class="fa-solid fa-user"></i>${esc(p.user)}<span>${esc(where)}</span></p>
            <div class="meter"><span class="meter__fill" style="width:${pct.toFixed(1)}%"></span></div>
            <p class="play__foot">
                <span class="play__method">${p.paused ? '<i class="fa-solid fa-pause"></i>Paused · ' : ''}${method(p)}</span>
                <span class="play__time"${unknown}>${timeText(p, at)}</span>
            </p>
            ${why}
        </div>
    </article>`;
}

function recentCard(r) {
    return `<figure class="recent">
        ${poster(r.poster, r.title)}
        <figcaption><span class="recent__title">${esc(r.title)}</span>
            <span class="recent__sub">${esc(r.subtitle || r.type)}</span></figcaption>
    </figure>`;
}

function render(data) {
    const line = $('jf-status');
    const { status } = data;
    const playing = data.playing || [];
    if (status.ok === false) {
        line.dataset.tone = 'crit';
        line.textContent = `Jellyfin is not answering: ${status.error}`;
    } else if (status.ok === null) {
        line.dataset.tone = '';
        line.textContent = 'Reading Jellyfin…';
    } else if (!data.shown) {
        line.dataset.tone = '';
        line.textContent = `Jellyfin ${data.version || ''}`.trim() + ' · what is playing is shown to admins';
    } else {
        const transcoding = playing.filter((p) => p.transcode).length;
        const software = playing.filter((p) => p.transcode && !p.transcode.hardware).length;
        line.dataset.tone = software ? 'warn' : '';
        line.textContent = [`Jellyfin ${data.version || ''}`.trim(),
            playing.length ? `${playing.length} playing` : 'Nothing playing',
            transcoding ? `${transcoding} transcoding${software ? ` (${software} without hardware)` : ''}` : '',
            status.checked ? `checked ${ago(Date.now() / 1000 - status.checked)}` : ''].filter(Boolean).join(' · ');
    }
    const open = $('jf-open');
    open.hidden = !data.url;
    if (data.url) open.href = data.url;

    // The server read Jellyfin `now - playing_at` seconds before answering.
    const age = data.playing_at && data.now ? Math.max(0, data.now - data.playing_at) : 0;
    shown.playing = playing;
    shown.at = performance.now() - age * 1000;
    const list = $('jf-playing');
    $('jf-now').hidden = !data.shown || !playing.length;
    list.innerHTML = playing.map(playingCard).join('');
    fillImages(list);

    const c = data.counts;
    $('jf-counts').textContent = c ? [
        c.movies && `${n(c.movies)} movies`, c.series && `${n(c.series)} shows`, c.episodes && `${n(c.episodes)} episodes`,
        c.albums && `${n(c.albums)} albums`, c.books && `${n(c.books)} books`].filter(Boolean).join(' · ') : '';
    const recent = data.recent || [];
    $('jf-recent-block').hidden = !(data.shown && recent.length) && !c;
    $('jf-recent-title').textContent = data.shown && recent.length ? 'Recently added' : 'Jellyfin library';
    const grid = $('jf-recent');
    grid.hidden = !recent.length;
    grid.innerHTML = recent.map(recentCard).join('');
    fillImages(grid);
}

/** Moves each playing card's time and bar on, between reads. */
function tick() {
    if (document.hidden) return;
    for (const card of document.querySelectorAll('#jf-playing .play:not([data-paused])')) {
        const p = shown.playing[Number(card.dataset.i)];
        const at = p && positionNow(p);
        if (at == null) continue;
        card.querySelector('.play__time').textContent = timeText(p, at);
        if (p.item.runtime) {
            card.querySelector('.meter__fill').style.width = `${Math.min(100, (at / p.item.runtime) * 100).toFixed(1)}%`;
        }
    }
}

export function startJellyfinPanel(connected) {
    const read = async () => {
        let data;
        try {
            data = await getJson('/api/jellyfin');
        } catch (err) {
            console.error('Jellyfin request failed:', err);
            return;
        }
        const on = data.status.configured;
        connected(on);
        $('jf-block').hidden = !on;
        if (!on) {
            $('jf-recent-block').hidden = true;
            return;
        }
        render(data);
    };
    read();
    setInterval(() => { if (!document.hidden) read(); }, READ_EVERY);
    setInterval(tick, 1000);
}
