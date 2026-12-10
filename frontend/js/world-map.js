/* World map: countries shaded by how many addresses came from them, a dot per
   city, a tooltip on each, and zoom (Ctrl + wheel, pinch, buttons) and drag to pan.
   A plain wheel always scrolls the page: a map that grabs it zooms by accident
   whenever the page is scrolled past it.

   The outlines in data/world-map.json are already projected (Equal Earth) by
   scripts/build-world-map.py; locations are projected here with the same
   formula and constants, so dots land where the outlines are. */

import { esc } from './format.js';

const SVG = 'http://www.w3.org/2000/svg';
const STEPS = 5;                     // shades of the sequential scale
const MIN_ZOOM = 1;
const MAX_ZOOM = 8;
const A1 = 1.340264, A2 = -0.081106, A3 = 0.000893, A4 = 0.003796, M = Math.sqrt(3) / 2;

let worldPromise = null;
const loadWorld = () => (worldPromise ??= fetch('data/world-map.json').then((r) => {
    if (!r.ok) throw new Error(`world map responded ${r.status}`);
    return r.json();
}));

function project(world, lon, lat) {
    const lam = (lon * Math.PI) / 180;
    const theta = Math.asin(M * Math.sin((lat * Math.PI) / 180));
    const t2 = theta * theta, t6 = t2 * t2 * t2;
    const x = (lam * Math.cos(theta)) / (M * (A1 + 3 * A2 * t2 + t6 * (7 * A3 + 9 * A4 * t2)));
    const y = theta * (A1 + A2 * t2 + t6 * (A3 + A4 * t2));
    const { x_max: xMax, y_max: yMax, scale } = world.projection;
    return [(x + xMax) * scale, (yMax - y) * scale];
}

const el = (name, attrs = {}) => {
    const node = document.createElementNS(SVG, name);
    Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
    return node;
};

/** Shade 1-5 relative to the busiest country, which always gets the strongest
    shade. Square-root steps, so one busy country does not leave every other
    one in the palest shade. 0 means none. */
const shadeOf = (count, max) => (count ? Math.min(STEPS, Math.max(1, Math.ceil(Math.sqrt(count / max) * STEPS))) : 0);

/** The counts each shade stands for, for the legend: [[low, high] | null, ...]. */
function shadeRanges(max) {
    const ranges = Array(STEPS).fill(null);
    for (let c = 1; c <= max; c += 1) {
        const i = shadeOf(c, max) - 1;
        ranges[i] = ranges[i] ? [ranges[i][0], c] : [c, c];
    }
    return ranges;
}

/**
 * @param {HTMLElement} host  an empty element; the map fills its width
 * @param {{ noun: (n:number) => string }} opts  "3 bans", "1 sign-in", ...
 */
export async function createWorldMap(host, opts) {
    const world = await loadWorld();
    const { width, height } = world;
    host.classList.add('world');
    host.innerHTML = `
        <div class="world__frame">
            <div class="world__zoom">
                <button type="button" class="icon-btn" data-zoom="in" aria-label="Zoom in" title="Zoom in">+</button>
                <button type="button" class="icon-btn" data-zoom="out" aria-label="Zoom out" title="Zoom out">−</button>
                <button type="button" class="icon-btn" data-zoom="reset" aria-label="Reset the view" title="Reset the view">⟲</button>
            </div>
            <div class="trend__tip world__tip"></div>
            <div class="world__hint" aria-hidden="true">Hold Ctrl and scroll to zoom</div>
        </div>
        <div class="world__legend"></div>`;
    const frame = host.querySelector('.world__frame');
    const tip = host.querySelector('.world__tip');
    const legend = host.querySelector('.world__legend');

    const svg = el('svg', { viewBox: `0 0 ${width} ${height}`, class: 'world__svg', role: 'img' });
    const clipId = `world-clip-${Math.random().toString(36).slice(2, 8)}`;
    const clip = el('clipPath', { id: clipId });
    clip.append(el('path', { d: world.outline }));
    const defs = el('defs');
    defs.append(clip);
    const view = el('g');
    const sphere = el('path', { d: world.outline, class: 'world__sphere' });
    const land = el('g', { 'clip-path': `url(#${clipId})` });
    const dots = el('g');
    const paths = {};
    Object.entries(world.countries).forEach(([code, country]) => {
        const p = el('path', { d: country.d, class: 'world__country', 'data-code': code });
        paths[code] = p;
        land.append(p);
    });
    view.append(sphere, land, dots);
    svg.append(defs, view);
    frame.prepend(svg);

    // --- Zoom and pan: a transform on the group, kept inside the map. -------
    let k = 1, tx = 0, ty = 0;
    let dotRadii = [];
    const clamp = () => {
        k = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, k));
        tx = Math.min(0, Math.max(width - width * k, tx));
        ty = Math.min(0, Math.max(height - height * k, ty));
    };
    const apply = () => {
        clamp();
        view.setAttribute('transform', `translate(${tx} ${ty}) scale(${k})`);
        // Dots and borders keep their on-screen size at any zoom.
        dots.querySelectorAll('circle').forEach((c, i) => c.setAttribute('r', dotRadii[i] / Math.sqrt(k)));
        frame.classList.toggle('is-zoomed', k > 1);
    };
    const zoomAt = (factor, cx = width / 2, cy = height / 2) => {
        const next = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, k * factor));
        tx = cx - ((cx - tx) * next) / k;
        ty = cy - ((cy - ty) * next) / k;
        k = next;
        apply();
    };
    const toMap = (event) => {
        const box = svg.getBoundingClientRect();
        return [((event.clientX - box.left) / box.width) * width, ((event.clientY - box.top) / box.height) * height];
    };
    const hint = host.querySelector('.world__hint');
    if (/Mac|iPhone|iPad/.test(navigator.platform)) hint.textContent = 'Hold ⌘ and scroll to zoom';
    let hintTimer = null;
    svg.addEventListener('wheel', (event) => {
        // Ctrl (or Cmd) + wheel zooms; trackpad pinches arrive as Ctrl + wheel too.
        if (!event.ctrlKey && !event.metaKey) {
            hint.classList.add('is-visible');
            clearTimeout(hintTimer);
            hintTimer = setTimeout(() => hint.classList.remove('is-visible'), 1200);
            return;   // the page scrolls as usual
        }
        event.preventDefault();
        hint.classList.remove('is-visible');
        zoomAt(event.deltaY < 0 ? 1.25 : 0.8, ...toMap(event));
    }, { passive: false });
    // Double-click zooms in on that spot, Shift + double-click out.
    svg.addEventListener('dblclick', (event) => {
        event.preventDefault();
        zoomAt(event.shiftKey ? 1 / 1.5 : 1.5, ...toMap(event));
    });
    host.querySelector('.world__zoom').addEventListener('click', (event) => {
        const action = event.target.closest('button')?.dataset.zoom;
        if (action === 'in') zoomAt(1.5);
        if (action === 'out') zoomAt(1 / 1.5);
        if (action === 'reset') { k = 1; tx = 0; ty = 0; apply(); }
    });
    let drag = null;
    svg.addEventListener('pointerdown', (event) => {
        if (k === 1) return;
        drag = { x: event.clientX, y: event.clientY, tx, ty };
        svg.setPointerCapture(event.pointerId);
        frame.classList.add('is-dragging');
    });
    svg.addEventListener('pointermove', (event) => {
        if (!drag) return;
        const box = svg.getBoundingClientRect();
        tx = drag.tx + ((event.clientX - drag.x) / box.width) * width;
        ty = drag.ty + ((event.clientY - drag.y) / box.height) * height;
        apply();
    });
    const endDrag = () => { drag = null; frame.classList.remove('is-dragging'); };
    svg.addEventListener('pointerup', endDrag);
    svg.addEventListener('pointercancel', endDrag);

    // --- Tooltip -------------------------------------------------------------
    let data = { countries: {}, points: [] };
    const showTip = (event, html) => {
        const box = frame.getBoundingClientRect();
        tip.innerHTML = html;
        tip.style.left = `${event.clientX - box.left}px`;
        tip.style.top = `${event.clientY - box.top - 12}px`;
        tip.classList.add('is-visible');
    };
    const hideTip = () => tip.classList.remove('is-visible');
    svg.addEventListener('pointermove', (event) => {
        if (drag) return hideTip();
        const dot = event.target.closest('circle');
        if (dot) {
            const p = data.points[Number(dot.dataset.i)];
            const place = [p.city, world.countries[p.country]?.name || p.country].filter(Boolean).join(', ');
            return showTip(event, `<b>${esc(place || 'Unknown place')}</b><br>${esc(opts.noun(p.count))}`
                + `<br><span>${p.top.map(esc).join('<br>')}${p.count > p.top.length && p.top.length >= 5 ? '<br>…' : ''}</span>`);
        }
        const code = event.target.closest('.world__country')?.dataset.code;
        if (!code) return hideTip();
        const c = data.countries[code];
        showTip(event, `<b>${esc(world.countries[code].name)}</b><br>${c
            ? `${esc(opts.noun(c.count))}${c.ips > 1 ? ` from ${c.ips} addresses` : ''}` : '<span>None</span>'}`);
    });
    svg.addEventListener('pointerleave', hideTip);

    // --- Data ----------------------------------------------------------------
    function update(next) {
        data = next;
        const counts = Object.values(data.countries).map((c) => c.count);
        const max = Math.max(0, ...counts);
        Object.entries(paths).forEach(([code, p]) => {
            p.dataset.shade = String(shadeOf(data.countries[code]?.count || 0, max));
        });

        const peak = Math.max(1, ...data.points.map((p) => p.count));
        dots.replaceChildren();
        dotRadii = [];
        // Biggest first, so small dots stay on top and can be hovered.
        data.points.slice().sort((a, b) => b.count - a.count).forEach((p) => {
            const [x, y] = project(world, p.lon, p.lat);
            const r = 2.5 + 7 * Math.sqrt(p.count / peak);
            dotRadii.push(r);
            dots.append(el('circle', { cx: x.toFixed(1), cy: y.toFixed(1), r, class: 'world__dot',
                'data-i': String(data.points.indexOf(p)) }));
        });
        apply();

        const total = counts.reduce((a, b) => a + b, 0);
        svg.setAttribute('aria-label', `World map: ${opts.noun(total)} from ${counts.length} countries`);
        legend.innerHTML = max ? `
            <span class="world__legend-label">Per country: fewer</span>
            ${shadeRanges(Math.min(max, 100000)).map((r, i) => `<span class="world__swatch" data-shade="${i + 1}"
                title="${r ? (r[0] === r[1] ? opts.noun(r[0]) : `${r[0]}–${opts.noun(r[1])}`) : 'not used at this scale'}"></span>`).join('')}
            <span class="world__legend-label">more (the busiest has ${esc(opts.noun(max))})</span>
            ${data.points.length ? '<span class="world__legend-dot"></span><span class="world__legend-label">a city, sized by count</span>' : ''}`
            : '';
    }

    return { update };
}
