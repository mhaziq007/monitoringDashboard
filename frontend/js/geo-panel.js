/* "Where they come from" on the Security page: one layer of addresses (bans,
   failed sign-ins, sign-ins) on a world map; beside it, the layers with how
   many each holds, and the top countries. Admins only. */

import { getJson } from './api.js';
import { esc } from './format.js';
import { createWorldMap } from './world-map.js';

const $ = (id) => document.getElementById(id);

const NOUNS = {
    bans: ['ban', 'bans'],
    bans_30d: ['ban', 'bans'],
    failures: ['failed attempt', 'failed attempts'],
    signins: ['sign-in', 'sign-ins'],
};

let layer = 'bans';
let map = null;

const noun = (n) => `${n} ${NOUNS[layer][n === 1 ? 0 : 1]}`;

function flag(code) {
    // Regional-indicator letters: "GB" -> 🇬🇧 (shown as letters where there is no emoji font).
    return /^[A-Z]{2}$/.test(code) ? String.fromCodePoint(...[...code].map((c) => 0x1f1a5 + c.charCodeAt(0))) : '';
}

function renderTable(data) {
    const rows = Object.entries(data.countries).sort((a, b) => b[1].count - a[1].count);
    const top = rows.slice(0, 10);
    const total = data.total || 0;
    $('geo-countries').innerHTML = top.length ? top.map(([code, c]) => `
        <tr>
            <td><span class="geo-flag" aria-hidden="true">${flag(code)}</span>${esc(c.name)}</td>
            <td class="cs-num">${c.count}</td>
            <td class="cs-num cs-muted">${total ? Math.round((c.count / total) * 100) : 0}%</td>
        </tr>`).join('')
        : '<tr><td class="cs-empty">Nothing to show for this layer yet</td></tr>';
    const parts = [`${noun(total)} in all`];
    if (rows.length > top.length) parts.push(`${rows.length} countries`);
    if (data.unlocated) parts.push(`${data.unlocated} not placed (private or unknown addresses)`);
    $('geo-countries-sub').textContent = parts.join(' · ');
}

/** How many each layer holds, beside its name in the list. */
async function loadCounts() {
    const layers = Object.keys(NOUNS).filter((l) => l !== layer);
    const found = await Promise.all(layers.map((l) => getJson(`/api/geo?layer=${l}`).catch(() => null)));
    layers.forEach((l, i) => setCount(l, found[i]));
}

function setCount(name, data) {
    const el = document.querySelector(`[data-count="${name}"]`);
    if (el) el.textContent = data && data.database ? Number(data.total || 0).toLocaleString() : '';
}

async function load() {
    let data;
    try {
        data = await getJson(`/api/geo?layer=${layer}`);
    } catch (err) {
        console.error('Map request failed:', err);
        return;
    }
    setCount(layer, data);
    $('geo-missing').hidden = Boolean(data.database);
    $('geo-body').hidden = !data.database;
    if (!data.database) return;

    if (!map) {
        try {
            map = await createWorldMap($('geo-map'), { noun });
        } catch (err) {
            console.error('Could not draw the map:', err);
            return;
        }
    }
    map.update(data);
    renderTable(data);
    $('geo-sub').textContent = `${data.label} · located on this server; no address is sent anywhere`;
    const built = data.database.built ? new Date(data.database.built * 1000).toLocaleDateString([], { year: 'numeric', month: 'short' }) : '';
    $('geo-credit').textContent = [data.database.attribution || data.database.type, built && `database from ${built}`]
        .filter(Boolean).join(' · ');
}

export function startGeo() {
    $('geo-layer').addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (!btn || btn.dataset.layer === layer) return;
        layer = btn.dataset.layer;
        document.querySelectorAll('#geo-layer button').forEach((b) => {
            b.classList.toggle('is-active', b === btn);
            b.setAttribute('aria-checked', String(b === btn));
        });
        load();
    });
    load().then(loadCounts);
    setInterval(() => load().then(loadCounts), 60000);
}
