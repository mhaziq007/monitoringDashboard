/* Media page: Immich's photo frame, library, storage and job queues; what
   Jellyfin is playing and what was added (jellyfin-panel.js); the Arr apps and
   qBittorrent (downloads-panel.js); Seerr's requests and Tdarr's transcodes
   (library-panel.js). Server: backend/api_media.py, api_downloads.py and
   api_integrations.py; settings: settings.html. */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { api, getJson } from './api.js';
import { esc, ago, bytes } from './format.js';
import { fillImages } from './blob-images.js';

const $ = (id) => document.getElementById(id);
const PHOTO_EVERY = 30000;
const READ_EVERY = 60000;
const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

let immichUrl = '';
const n = (value) => Number(value).toLocaleString();

// --- Library, storage, queues -------------------------------------------------

function statusLine(data) {
    const line = $('im-status');
    const { status } = data;
    const checked = status.checked ? ` · checked ${ago(Date.now() / 1000 - status.checked)}` : '';
    if (!status.configured) {
        line.dataset.tone = '';
        line.textContent = 'Not connected to Immich.';
    } else if (status.ok === false) {
        line.dataset.tone = 'crit';
        line.textContent = `Immich is not answering: ${status.error}${data.library ? ' (showing its last report)' : ''}`;
    } else if (status.ok === null) {
        line.dataset.tone = '';
        line.textContent = 'Reading Immich…';
    } else {
        line.dataset.tone = 'ok';
        line.textContent = `Immich ${data.version}${checked}`;
    }
}

function renderLibrary(lib) {
    const facts = [];
    if (lib) {
        facts.push(['Photos', n(lib.photos)], ['Videos', n(lib.videos)]);
        if (lib.size !== null) facts.push(['Library', bytes(lib.size)]);
        if (lib.everyone && lib.users > 1) facts.push(['Users', n(lib.users)]);
    }
    $('lib').innerHTML = facts.map(([k, v]) => `<div class="lib__fact"><dt>${k}</dt><dd>${v}</dd></div>`).join('');
}

function renderStorage(store) {
    $('store').hidden = !store;
    if (!store) return;
    const pct = Math.round(store.percent);
    $('store').dataset.tone = pct >= 95 ? 'crit' : pct >= 85 ? 'warn' : '';
    $('store-figure').textContent = `${bytes(store.used)} of ${bytes(store.size)} · ${pct}%`;
    $('store-fill').style.width = `${Math.min(100, store.percent)}%`;
}

function renderQueues(queues, stuck) {
    $('q-block').hidden = !queues;
    if (!queues) return;
    const busy = queues.filter((q) => q.active || q.waiting || q.delayed || q.failed || q.paused);
    const idle = queues.filter((q) => !busy.includes(q));
    const failed = queues.reduce((sum, q) => sum + q.failed, 0);
    const line = $('q-status');
    if (stuck.length) {
        line.dataset.tone = 'warn';
        line.textContent = `${stuck.length} stuck: jobs waiting and none running`;
    } else if (busy.some((q) => q.active)) {
        line.dataset.tone = '';
        line.textContent = `Working: ${n(busy.reduce((s, q) => s + q.active + q.waiting, 0))} jobs to go`;
    } else {
        line.dataset.tone = 'ok';
        line.textContent = 'Nothing to do';
    }
    if (failed) line.textContent += ` · ${n(failed)} failed`;

    $('queues').innerHTML = busy.map((q) => {
        const tone = stuck.includes(q.name) ? 'warn' : q.active ? 'busy' : '';
        const state = q.paused ? 'Paused' : stuck.includes(q.name) ? 'Stuck' : q.active ? `${n(q.active)} running`
            : q.waiting || q.delayed ? 'Waiting' : 'Idle';
        const parts = [];
        if (q.waiting) parts.push(`${n(q.waiting)} waiting`);
        if (q.delayed) parts.push(`${n(q.delayed)} delayed`);
        if (q.failed) parts.push(`<span class="queue__failed">${n(q.failed)} failed</span>`);
        return `<div class="queue" data-tone="${tone}">
            <div class="queue__head"><span class="queue__name">${esc(q.label)}</span><span class="queue__state">${state}</span></div>
            <div class="queue__counts">${parts.join(' · ') || '&nbsp;'}</div>
        </div>`;
    }).join('');
    const idleLine = $('q-idle');
    idleLine.textContent = !idle.length ? '' : busy.length ? `${idle.length} more idle` : `All ${idle.length} idle`;
    idleLine.title = idle.map((q) => q.label).join(', ');
}

let photosWanted = null;

// --- Photo size -----------------------------------------------------------------

const PHOTO_SIZES = ['s', 'm', 'l'];

function setPhotoSize(size) {
    const chosen = PHOTO_SIZES.includes(size) ? size : 'm';
    $('media').dataset.size = chosen;
    for (const btn of $('frame-size').querySelectorAll('button')) {
        const on = btn.dataset.size === chosen;
        btn.classList.toggle('is-active', on);
        btn.setAttribute('aria-pressed', String(on));
    }
    localStorage.setItem('photoSize', chosen);
}

function mountPhotoSize() {
    setPhotoSize(localStorage.getItem('photoSize'));
    $('frame-size').addEventListener('click', (event) => {
        const btn = event.target.closest('button[data-size]');
        if (btn) setPhotoSize(btn.dataset.size);
    });
}

async function read() {
    let data;
    try {
        data = await getJson('/api/immich');
    } catch (err) {
        console.error('Immich request failed:', err);
        return;
    }
    connected('immich', data.status.configured);
    $('im-block').hidden = !data.status.configured;
    statusLine(data);
    renderLibrary(data.library);
    renderStorage(data.storage);
    renderQueues(data.queues, data.stuck || []);
    $('im-notes').innerHTML = data.notes.map((t) => `<li>${esc(t[0].toUpperCase() + t.slice(1))}.</li>`).join('');
    immichUrl = data.url;
    renderMemories(data);
    if (data.photos !== photosWanted) {
        photosWanted = data.photos;
        frame.toggle(data.photos);
    }
}

// --- On this day: Immich's memories for today, one row of photos per year ------

let memoriesShown = '';
let memories = [];

function renderMemories(data) {
    const box = $('im-memories');
    const list = data.memories || [];
    memories = list;
    box.hidden = !list.length && !data.memories_note;
    $('im-memories-note').textContent = data.memories_note
        ? data.memories_note[0].toUpperCase() + data.memories_note.slice(1) : '';
    const key = JSON.stringify(list.map((m) => [m.year, m.photos.map((p) => p.id)]));
    if (key === memoriesShown) return;          // the same photos: no refetching, no flicker
    memoriesShown = key;
    const thisYear = new Date().getFullYear();
    $('im-memories-list').innerHTML = list.map((m) => {
        const years = thisYear - m.year;
        return `
            <div class="memory">
                <div class="memory__when"><b>${years === 1 ? 'A year ago' : `${years} years ago`}</b><span>${m.year}</span></div>
                <div class="memory__photos">${m.photos.map((p) => `
                    <button type="button" class="memory__photo" data-id="${esc(p.id)}"
                        title="${esc([takenOn(p.taken), p.place].filter(Boolean).join(' · ') || 'Show it in the frame')}">
                        <img alt="" data-blob="/api/immich/photos/${esc(p.id)}?size=thumbnail">
                        ${p.video ? '<i class="fa-solid fa-play memory__video" aria-label="Video"></i>' : ''}
                    </button>`).join('')}
                </div>
            </div>`;
    }).join('');
    fillImages($('im-memories-list'));
}

function mountMemories() {
    $('im-memories-list').addEventListener('click', async (event) => {
        const btn = event.target.closest('.memory__photo');
        if (!btn || $('frame').hidden) return;
        const photo = memories.flatMap((m) => m.photos).find((p) => p.id === btn.dataset.id);
        if (!photo) return;
        try {
            frame.show(await frame.load(photo));
            frame.schedule();                     // the frame carries on from here after its usual wait
        } catch (err) {
            console.error('Memory photo:', err);
        }
    });
}

// --- The photo frame ----------------------------------------------------------

/** "14 March 2024", from the date as the camera wrote it (no time-zone shift). */
function takenOn(iso) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || '');
    if (!m) return '';
    return new Date(Date.UTC(+m[1], m[2] - 1, +m[3]))
        .toLocaleDateString(undefined, { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' });
}

const frame = {
    queue: [],
    current: null,
    timer: null,
    paused: false,
    busy: false,

    toggle(on) {
        $('frame').hidden = !on;
        $('frame-size').hidden = !on;
        $('media').dataset.frame = String(on);
        clearTimeout(this.timer);
        if (on) this.next();
    },

    async picks() {
        if (this.queue.length < 2) {
            const r = await api('/api/immich/photos?count=6');
            if (!r.ok) throw new Error(`photos responded ${r.status}`);
            this.queue.push(...await r.json());
        }
        return this.queue.shift();
    },

    async load(photo) {
        const r = await api(`/api/immich/photos/${photo.id}`);
        if (!r.ok) throw new Error(`photo responded ${r.status}`);
        const url = URL.createObjectURL(await r.blob());
        const img = new Image();
        img.src = url;
        img.alt = '';
        await img.decode().catch(() => {});
        return { photo, url };
    },

    async next() {
        if (this.busy) return;
        this.busy = true;
        clearTimeout(this.timer);
        try {
            const photo = await this.picks();
            if (photo) this.show(await this.load(photo));
            else $('frame-caption').textContent = 'No photos on the timeline yet.';
        } catch (err) {
            console.error('Photo frame:', err);
        } finally {
            this.busy = false;
            this.schedule();
        }
    },

    schedule() {
        clearTimeout(this.timer);
        if (!this.paused && !document.hidden && !$('frame').hidden) {
            this.timer = setTimeout(() => this.next(), PHOTO_EVERY);
        }
    },

    show({ photo, url }) {
        const stage = $('frame-stage');
        const slide = document.createElement('div');
        slide.className = 'frame__slide';
        slide.style.setProperty('--photo', `url("${url}")`);
        const img = document.createElement('img');
        img.className = 'frame__img';
        img.src = url;
        img.alt = [takenOn(photo.taken), photo.place].filter(Boolean).join(', ') || 'A photo from Immich';
        slide.append(img);
        stage.append(slide);
        const old = this.current;
        requestAnimationFrame(() => slide.classList.add('is-shown'));
        const drop = () => {
            stage.querySelectorAll('.frame__slide:not(:last-child)').forEach((s) => s.remove());
            if (old) URL.revokeObjectURL(old.url);
        };
        if (old && !reduceMotion.matches) setTimeout(drop, 1300); else drop();
        this.current = { photo, url };

        const when = takenOn(photo.taken);
        $('frame-caption').innerHTML = [when && `<span>${esc(when)}</span>`,
            photo.place && `<span class="frame__place"><i class="fa-solid fa-location-dot"></i>${esc(photo.place)}</span>`]
            .filter(Boolean).join('');
        const open = $('frame-open');
        open.hidden = !immichUrl;
        if (immichUrl) open.href = `${immichUrl}/photos/${photo.id}`;
    },

    mount() {
        $('frame-next').addEventListener('click', () => this.next());
        $('frame-pause').addEventListener('click', (e) => {
            this.paused = !this.paused;
            const btn = e.currentTarget;
            btn.setAttribute('aria-pressed', String(this.paused));
            btn.title = this.paused ? 'Play' : 'Pause';
            btn.setAttribute('aria-label', btn.title);
            btn.querySelector('i').className = `fa-solid ${this.paused ? 'fa-play' : 'fa-pause'}`;
            this.schedule();
        });
        // A hidden tab neither fetches nor advances; it picks up where it was.
        document.addEventListener('visibilitychange', () => this.schedule());
    },
};

/** The "nothing is connected" line shows once every part has answered no. */
const parts = { immich: null, jellyfin: null, downloads: null, seerr: null, tdarr: null };
function connected(part, on) {
    parts[part] = on;
    $('media-empty').hidden = !Object.values(parts).every((v) => v === false);
}

async function start() {
    mountShell();
    connectStream({});   // keeps the topbar's link indicator honest
    for (const name of Object.keys(parts)) {
        if (!hasPanel(name)) parts[name] = false;
    }
    if (hasPanel('jellyfin')) {
        import('./jellyfin-panel.js').then(m => m.startJellyfinPanel(on => connected('jellyfin', on)));
    }
    if (hasPanel('downloads')) {
        import('./downloads-panel.js').then(m => m.startDownloadsPanel(on => connected('downloads', on)));
    }
    if (hasPanel('seerr') || hasPanel('tdarr')) {
        import('./library-panel.js').then(m => m.startLibraryPanels(connected));
    }
    if (hasPanel('immich')) {
        frame.mount();
        mountMemories();
        mountPhotoSize();
        await read();
        setInterval(read, READ_EVERY);
    }
}

start();
