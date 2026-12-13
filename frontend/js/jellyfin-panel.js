/* Jellyfin on the Media page: what is playing (and whether it is transcoded,
   why, and on what hardware) and what was added. Viewers see the counts only,
   unless Settings shows them more. Server: backend/api_media.py. */

import { getJson } from './api.js';
import { esc, ago } from './format.js';
import { fillImages } from './blob-images.js';

const $ = (id) => document.getElementById(id);
const READ_EVERY = 30000;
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

function playingCard(p) {
    const runtime = p.item.runtime;
    const pct = runtime ? Math.min(100, (p.position / runtime) * 100) : 0;
    const tone = !p.transcode ? 'direct' : p.transcode.hardware ? 'transcode' : 'software';
    const why = p.transcode?.reasons?.length ? `<p class="play__why">${esc(p.transcode.reasons.join(', '))}</p>` : '';
    return `<article class="play" data-tone="${tone}"${p.paused ? ' data-paused' : ''}>
        ${poster(p.item.poster, p.item.title)}
        <div class="play__main">
            <h3 class="play__title">${esc(p.item.title)}</h3>
            ${p.item.subtitle ? `<p class="play__sub">${esc(p.item.subtitle)}</p>` : ''}
            <p class="play__who"><i class="fa-solid fa-user"></i>${esc(p.user)}<span>${esc(p.device || p.client)}</span></p>
            <div class="meter"><span class="meter__fill" style="width:${pct.toFixed(1)}%"></span></div>
            <p class="play__foot">
                <span class="play__method">${p.paused ? '<i class="fa-solid fa-pause"></i>' : ''}${method(p)}</span>
                <span class="play__time">${clock(p.position)}${runtime ? ` / ${clock(runtime)}` : ''}</span>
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

    const list = $('jf-playing');
    list.hidden = !data.shown || !playing.length;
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
}
