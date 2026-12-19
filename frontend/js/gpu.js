/* An NVIDIA GPU as the agent reads it from nvidia-smi: load and memory, then
   temperature, power against its limit, fan, clocks, the video encoder and
   decoder, slowdowns, and what runs on it. Used by the node drawer
   (devices.js) and the AI page (ai-page.js). Agents from before some of these
   fields leave them out; what is missing is not shown. */

import { bytes, esc, loadTone, tempTone, watts } from './format.js';

function kv(key, value, tone = '') {
    return `<div class="kv__item"${tone ? ` data-tone="${tone}"` : ''}>
        <span class="kv__key">${esc(key)}</span>
        <span class="kv__val">${esc(value)}</span>
    </div>`;
}

function meter(label, pct, note, metric) {
    return `
        <div class="metric" data-metric="${metric}"${loadTone(pct) ? ` data-load="${loadTone(pct)}"` : ''}>
            <div class="metric__head">
                <span class="metric__label">${esc(label)}</span>
                <span class="metric__value">${pct.toFixed(0)}%</span>
            </div>
            <div class="meter meter--lg"><i class="meter__fill" style="width:${Math.min(100, pct)}%"></i></div>
            ${note ? `<div class="disk__foot">${esc(note)}</div>` : ''}
        </div>`;
}

const num = (v) => typeof v === 'number' && Number.isFinite(v);
const mhz = (v) => (v >= 1000 ? `${(v / 1000).toFixed(2)} GHz` : `${Math.round(v)} MHz`);

/** "Driver 560.35 · CUDA 12.6", or ''. */
export function gpuVersions(gpu) {
    return [gpu.driver && `Driver ${gpu.driver}`, gpu.cuda && `CUDA ${gpu.cuda}`].filter(Boolean).join(' · ');
}

/** Slowdowns worth a word: hitting the power cap under load is normal. */
export function gpuSlowdown(gpu) {
    const why = gpu.slowdown || [];
    if (!why.length) return null;
    const serious = why.filter((w) => w !== 'power cap');
    return serious.length ? ['warn', `Slowing down: ${serious.join(', ')}`] : ['', 'At its power limit'];
}

/** The body of a GPU's details: meters, figures, then its processes. */
export function gpuBody(gpu) {
    const vram = gpu.mem_total ? (gpu.mem_used / gpu.mem_total) * 100 : 0;
    const items = [
        kv('Temp', num(gpu.temp) ? `${gpu.temp.toFixed(0)}°C` : '—', tempTone(gpu.temp)),
        kv('Power', num(gpu.power_limit) && num(gpu.power)
            ? `${Math.round(gpu.power)} / ${Math.round(gpu.power_limit)} W` : watts(gpu.power), 'power'),
    ];
    if (num(gpu.fan)) items.push(kv('Fan', `${Math.round(gpu.fan)}%`));
    if (num(gpu.clock_sm)) {
        items.push(kv('Core clock', mhz(gpu.clock_sm)));
    }
    if (num(gpu.clock_mem)) items.push(kv('Mem clock', mhz(gpu.clock_mem)));
    if (num(gpu.enc)) items.push(kv('Encoder', `${Math.round(gpu.enc)}%`, gpu.enc > 0 ? 'ok' : ''));
    if (num(gpu.dec)) items.push(kv('Decoder', `${Math.round(gpu.dec)}%`, gpu.dec > 0 ? 'ok' : ''));
    if (gpu.pstate) items.push(kv('Power state', `${gpu.pstate}${gpu.pstate === 'P0' ? ' (full speed)' : ''}`));
    const slow = gpuSlowdown(gpu);
    const procs = gpu.processes || [];
    const list = procs.length ? `
        <div class="gpu-tasks">
            <div class="gpu-tasks__head"><i class="fa-solid fa-list"></i> GPU processes
                <b>${procs.length}</b>
                ${procs.length > 3 ? '<span>Scroll or drag</span>' : ''}
            </div>
            <ul class="gpu-procs" aria-label="GPU processes"${procs.length > 3 ? ' tabindex="0"' : ''}>
                ${procs.map((p) => `
                    <li class="gpu-proc" title="${esc([p.name, p.container, `PID ${p.pid}`].filter(Boolean).join(' · '))}">
                        <span class="gpu-proc__name">${esc(p.container || p.name || `PID ${p.pid}`)}</span>
                        <span class="gpu-proc__what">${p.container ? esc(p.name) : 'Host'}</span>
                        <span class="gpu-proc__pid">PID ${esc(p.pid)}</span>
                        <span class="gpu-proc__mem">${num(p.mem) ? bytes(p.mem) : '—'}</span>
                    </li>`).join('')}
            </ul>
        </div>` : (Array.isArray(gpu.processes) ? '<p class="field__hint">No active GPU processes.</p>' : '');
    return `
        <div class="gpu">
            <div class="gpu__meters">
                ${meter('GPU load', gpu.utilization ?? 0, '', 'gpu')}
                ${meter('VRAM', vram, `${bytes(gpu.mem_used)} of ${bytes(gpu.mem_total)}`, 'vram')}
                ${slow ? `<p class="gpu-slow"${slow[0] ? ` data-tone="${slow[0]}"` : ''}>${esc(slow[1])}</p>` : ''}
            </div>
            <div class="kv gpu__facts">${items.join('')}</div>
        </div>
        ${list}`;
}

// Preserve the list position when telemetry replaces a card's detail markup.
export function refreshDetails(root, html) {
    const previous = root.querySelector('.gpu-procs');
    const offset = previous?.scrollTop || 0;
    const focused = previous === document.activeElement;
    root.innerHTML = html;
    const list = root.querySelector('.gpu-procs');
    if (!list) return;
    list.scrollTop = offset;
    if (focused) list.focus({ preventScroll: true });
    if (list.tabIndex !== 0) return;
    list.addEventListener('pointerdown', (event) => {
        // Touch uses native scrolling. Leave the scrollbar itself to the browser.
        if (event.pointerType !== 'mouse' || event.button !== 0
            || event.clientX >= list.getBoundingClientRect().left + list.clientWidth) return;
        const start = list.scrollTop;
        list.setPointerCapture(event.pointerId);
        list.onpointermove = (move) => {
            if (move.pointerId === event.pointerId) list.scrollTop = start + event.clientY - move.clientY;
        };
        list.onlostpointercapture = () => { list.onpointermove = null; };
    });
}

/** A GPU's history chart (createTrendChart): load and VRAM in percent, the
    temperature in °C, on one 0 to 100 scale. */
export const GPU_CHART = {
    series: [
        { key: 'gpu', label: 'Load', color: '--m-gpu' },
        { key: 'vram', label: 'VRAM', color: '--m-vram' },
        { key: 'gpu_temp', label: 'Temp', color: '--m-power', readout: (v) => `${v.toFixed(0)}°C` },
    ],
    axis: (v) => `${Math.round(v)}`,
    readout: (v) => `${v.toFixed(0)}%`,
    minPeak: 10,
    max: 100,
};

/** The chart's legend: what each line is. */
export const GPU_LEGEND = '<span class="legend__item"><i style="background: var(--m-gpu)"></i>Load</span>'
    + '<span class="legend__item"><i style="background: var(--m-vram)"></i>VRAM</span>'
    + '<span class="legend__item"><i style="background: var(--m-power)"></i>°C</span>';
