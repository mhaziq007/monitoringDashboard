/* Canvas charts. All colours are read from the CSS tokens so the palette
   still lives in exactly one place. */

const cache = new Map();
// Registered at import, before any chart's own listener, so redraws after a
// theme switch read the new colours.
window.addEventListener('themechange', () => cache.clear());

/** Resolve a CSS custom property once and remember it. */
function cssVar(name) {
    if (!cache.has(name)) {
        cache.set(name, getComputedStyle(document.documentElement).getPropertyValue(name).trim());
    }
    return cache.get(name);
}

/** Size the backing store for the display density and return the CSS box. */
function prepare(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    if (!width || !height) return null;

    if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
        canvas.width = Math.round(width * dpr);
        canvas.height = Math.round(height * dpr);
    }

    const ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    return { ctx, width, height };
}

function withAlpha(color, alpha) {
    // Tokens are hex; convert so the area fill can fade out.
    const hex = color.replace('#', '');
    const full = hex.length === 3 ? hex.split('').map((c) => c + c).join('') : hex;
    const r = parseInt(full.slice(0, 2), 16);
    const g = parseInt(full.slice(2, 4), 16);
    const b = parseInt(full.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

/**
 * Small inline trend line over the caller's ring buffer of percentages.
 * The series always spans the full width: while the buffer is still filling
 * a fixed window would draw a stub pinned to the right edge, which reads as
 * a broken chart rather than a young one.
 */
export function drawSparkline(canvas, history, colorToken) {
    const box = prepare(canvas);
    if (!box || !history || history.length < 2) return;

    const { ctx, width, height } = box;
    const color = cssVar(colorToken);
    const step = width / (history.length - 1);
    // Scaled to the recent peak (at least 10%), so a quiet machine's line
    // still moves under its meter instead of lying flat along the bottom.
    const top = Math.min(100, Math.max(10, Math.ceil(Math.max(...history) / 10) * 10));
    const y = (value) => height - 1.5 - (Math.max(0, Math.min(top, value)) / top) * (height - 3);

    ctx.beginPath();
    history.forEach((value, i) => {
        if (i === 0) ctx.moveTo(i * step, y(value));
        else ctx.lineTo(i * step, y(value));
    });

    // Fill under the curve first, then stroke on top of it.
    ctx.save();
    ctx.lineTo(width, height);
    ctx.lineTo(0, height);
    ctx.closePath();
    const gradient = ctx.createLinearGradient(0, 0, 0, height);
    gradient.addColorStop(0, withAlpha(color, 0.22));
    gradient.addColorStop(1, withAlpha(color, 0));
    ctx.fillStyle = gradient;
    ctx.fill();
    ctx.restore();

    ctx.beginPath();
    history.forEach((value, i) => {
        if (i === 0) ctx.moveTo(i * step, y(value));
        else ctx.lineTo(i * step, y(value));
    });
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    ctx.stroke();
}

function timeLabel(unixSeconds, range) {
    const d = new Date(unixSeconds * 1000);
    if (range === '6h' || range === '24h') {
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    }
    if (range === '7d') {
        return d.toLocaleDateString([], { weekday: 'short' });
    }
    return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

function fullLabel(unixSeconds, range) {
    const d = new Date(unixSeconds * 1000);
    if (range === '6h' || range === '24h') {
        return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    }
    return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${
        d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })}`;
}

const BASE_PAD = { top: 14, right: 10, bottom: 22, left: 38 };
const axisFont = () => `500 11px ${cssVar('--font-ui') || 'Inter, sans-serif'}`;

// Seconds each range covers, and the server's spacing between its points
// (the raw 1-minute samples for 6h, the SQL bucket size for the rest).
const SPAN = { '6h': 21600, '24h': 86400, '7d': 604800, '30d': 2592000 };
const STEP = { '6h': 60, '24h': 300, '7d': 1800, '30d': 7200 };

// A wider spacing than this means nothing was recorded in between (the
// server was down), so the line breaks there instead of bridging the hole.
const GAP_STEPS = 2.5;

/**
 * A time series over the selected range, with a hover crosshair and readout.
 * Returns a controller so the page can push new data and force redraws.
 *
 * opts.series   [{ key, label, color }]: one line per entry, read from each
 *               point's `key`; a missing value breaks the line like a gap
 * opts.axis     value -> left-gutter label
 * opts.readout  value -> tooltip text (a series' own `readout` wins)
 * opts.minPeak  smallest top of the auto-scaled axis, so a quiet series is
 *               not magnified into noise
 * opts.max      the axis never goes above this (100 for percentages)
 */
export function createTrendChart(canvas, tip, opts) {
    const { series, axis, readout, minPeak = 0, max = Infinity } = opts;
    let points = [];
    let range = '6h';
    let hoverIndex = -1;
    const summary = canvas.closest('.overview .panel.trend') ? document.createElement('div') : null;
    if (summary) {
        summary.className = 'trend-summary';
        canvas.parentElement.after(summary);
    }
    canvas.tabIndex = 0;
    canvas.setAttribute('role', 'img');
    canvas.setAttribute('aria-label', series.map((s) => s.label).join(' and ') + ' history. Use arrow keys to inspect readings.');
    tip.setAttribute('role', 'status');
    let peak = 1;
    // Its own copy: the left gutter widens to fit this chart's widest label.
    const PAD = { ...BASE_PAD };

    const valueOf = (p, s) => (typeof p[s.key] === 'number' ? p[s.key] : null);

    function geometry() {
        const width = canvas.clientWidth;
        const height = canvas.clientHeight;
        // Points sit at their timestamps across the whole range. Spacing them
        // evenly by index squeezed hours of downtime out of the picture. The
        // window ends at the newest point, so it uses the server's clock
        // rather than comparing it with this browser's.
        const end = points.length ? points[points.length - 1].time : 0;
        const start = end - SPAN[range];
        const plotW = width - PAD.left - PAD.right;
        return {
            width,
            height,
            plotW,
            plotH: height - PAD.top - PAD.bottom,
            start,
            xAt: (time) => PAD.left + ((time - start) / SPAN[range]) * plotW,
            timeAt: (x) => start + ((x - PAD.left) / plotW) * SPAN[range],
        };
    }

    /** Split one series into runs with no gap or missing value inside them. */
    function runs(s) {
        const limit = STEP[range] * GAP_STEPS;
        const out = [];
        let run = [];
        points.forEach((p, i) => {
            const broken = valueOf(p, s) === null || (i > 0 && p.time - points[i - 1].time > limit);
            if (broken && run.length) {
                out.push(run);
                run = [];
            }
            if (valueOf(p, s) !== null) run.push(p);
        });
        if (run.length) out.push(run);
        return out;
    }

    function draw() {
        const box = prepare(canvas);
        if (!box) return;
        const { ctx, width, height } = box;

        const values = points.flatMap((p) => series.map((s) => valueOf(p, s))).filter((v) => v !== null);
        if (points.length < 2 || !values.length) {
            ctx.fillStyle = cssVar('--fg-muted');
            ctx.font = `500 13px ${cssVar('--font-ui') || 'Inter, sans-serif'}`;
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillText('Waiting for readings', width / 2, height / 2, width - 8);
            return;
        }

        peak = Math.min(max, Math.max(minPeak, ...values) * 1.12) || 1;
        // Wide enough for the longest axis label ("131.3M" did not fit 38 px).
        ctx.font = axisFont();
        const intervals = height < 95 ? 2 : height < 150 ? 3 : 4;
        const levels = Array.from({ length: intervals + 1 }, (_, i) => peak * i / intervals);
        const widest = Math.max(...levels.map((level) => ctx.measureText(axis(level)).width));
        PAD.left = Math.max(BASE_PAD.left, Math.ceil(widest) + 12);
        const g = geometry();
        const { xAt } = g;
        const yAt = (v) => PAD.top + g.plotH - (v / peak) * g.plotH;
        const baseline = PAD.top + g.plotH;

        // Horizontal grid with value labels on the left gutter.
        ctx.strokeStyle = cssVar('--border');
        ctx.fillStyle = cssVar('--fg-muted');
        ctx.font = axisFont();
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        ctx.lineWidth = 1;

        ctx.save();
        for (const value of levels) {
            ctx.setLineDash(value ? [3, 4] : []);
            const y = Math.round(yAt(value)) + 0.5;
            ctx.beginPath();
            ctx.moveTo(PAD.left, y);
            ctx.lineTo(width - PAD.right, y);
            ctx.stroke();
            ctx.fillText(axis(value), PAD.left - 8, y);
        }

        ctx.restore();

        for (const s of series) {
            const color = cssVar(s.color);
            for (const run of runs(s)) {
                if (run.length === 1) {
                    // A lone sample between two gaps would otherwise be invisible.
                    ctx.beginPath();
                    ctx.arc(xAt(run[0].time), yAt(valueOf(run[0], s)), 2, 0, Math.PI * 2);
                    ctx.fillStyle = color;
                    ctx.fill();
                    continue;
                }

                // Area fill for a lone series only; overlapping fills of two
                // series muddy each other.
                if (series.length === 1) {
                    const gradient = ctx.createLinearGradient(0, PAD.top, 0, baseline);
                    gradient.addColorStop(0, withAlpha(color, 0.32));
                    gradient.addColorStop(1, withAlpha(color, 0));
                    ctx.beginPath();
                    ctx.moveTo(xAt(run[0].time), baseline);
                    run.forEach((p) => ctx.lineTo(xAt(p.time), yAt(valueOf(p, s))));
                    ctx.lineTo(xAt(run[run.length - 1].time), baseline);
                    ctx.closePath();
                    ctx.fillStyle = gradient;
                    ctx.fill();
                }

                ctx.beginPath();
                run.forEach((p, i) => {
                    if (i === 0) ctx.moveTo(xAt(p.time), yAt(valueOf(p, s)));
                    else ctx.lineTo(xAt(p.time), yAt(valueOf(p, s)));
                });
                ctx.strokeStyle = color;
                ctx.lineWidth = height < 100 ? 1.6 : 2.2;
                ctx.lineJoin = 'round';
                ctx.lineCap = 'round';
                ctx.stroke();
            }
        }

        // Fit labels to the actual plot width, including small drawer charts.
        ctx.fillStyle = cssVar('--fg-muted');
        ctx.font = axisFont();
        ctx.textBaseline = 'top';
        const labelWidth = Math.max(...[0, .5, 1].map((f) =>
            ctx.measureText(timeLabel(g.start + f * SPAN[range], range)).width));
        const count = Math.max(2, Math.min(7, Math.floor(g.plotW / (labelWidth + 22))));
        const ticks = Array.from({ length: count }, (_, i) => i / (count - 1));
        ticks.forEach((f, n) => {
            const time = g.start + f * SPAN[range];
            ctx.textAlign = n === 0 ? 'left' : n === ticks.length - 1 ? 'right' : 'center';
            ctx.fillText(timeLabel(time, range), xAt(time), height - PAD.bottom + 8);
        });

        // Hover crosshair, with a ringed dot on every series that has a value.
        if (hoverIndex >= 0 && hoverIndex < points.length) {
            const p = points[hoverIndex];
            const x = xAt(p.time);
            ctx.strokeStyle = cssVar('--border-strong');
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(Math.round(x) + 0.5, PAD.top);
            ctx.lineTo(Math.round(x) + 0.5, baseline);
            ctx.stroke();

            for (const s of series) {
                const v = valueOf(p, s);
                if (v === null) continue;
                ctx.beginPath();
                ctx.arc(x, yAt(v), 3.5, 0, Math.PI * 2);
                ctx.fillStyle = cssVar(s.color);
                ctx.fill();
                ctx.strokeStyle = cssVar('--surface-1');
                ctx.lineWidth = 2;
                ctx.stroke();
            }
        }
    }

    /** Index of the point nearest in time to the pointer; points are sorted. */
    function nearest(time) {
        let lo = 0;
        let hi = points.length - 1;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (points[mid].time < time) lo = mid + 1;
            else hi = mid;
        }
        if (lo > 0 && time - points[lo - 1].time < points[lo].time - time) lo -= 1;
        return lo;
    }

    function onMove(event) {
        if (points.length < 2) return;
        const rect = canvas.getBoundingClientRect();
        const g = geometry();
        const x = Math.max(PAD.left, Math.min(PAD.left + g.plotW, event.clientX - rect.left));
        inspect(nearest(g.timeAt(x)));
    }

    function inspect(index) {
        const g = geometry();

        if (index !== hoverIndex) {
            hoverIndex = index;
            draw();
        }

        const p = points[index];
        const present = series.filter((s) => valueOf(p, s) !== null);
        // One series needs no key; with several, a swatch names each value.
        // A series may carry its own readout (a temperature beside percentages).
        const read = (s) => (s.readout || readout)(valueOf(p, s));
        const rows = series.length === 1
            ? present.map((s) => `<b>${read(s)}</b>`)
            : present.map((s) => `<i style="background:${cssVar(s.color)}"></i>${s.label} <b>${read(s)}</b>`);
        tip.innerHTML = `${rows.join('<br>') || '<b>No data</b>'}<br><span>${fullLabel(p.time, range)}</span>`;

        // Keep the readout inside the panel even at the earliest and latest sample.
        const x = canvas.offsetLeft + g.xAt(p.time);
        const w = tip.offsetWidth;
        const left = x + 12 + w <= g.width ? x + 12 : x - w - 12;
        tip.style.left = `${Math.max(0, Math.min(left, g.width - w))}px`;
        tip.style.top = '0';
        tip.classList.add('is-visible');
    }

    function onLeave() {
        hoverIndex = -1;
        tip.classList.remove('is-visible');
        tip.textContent = '';
        draw();
    }

    canvas.addEventListener('pointermove', onMove);
    canvas.addEventListener('pointerdown', onMove);
    canvas.addEventListener('pointerleave', (event) => {
        if (event.pointerType !== 'touch') onLeave();
    });
    canvas.addEventListener('pointercancel', onLeave);
    canvas.addEventListener('blur', onLeave);
    canvas.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') return onLeave();
        if (points.length < 2) return;
        const last = points.length - 1;
        const next = { Home: 0, End: last, ArrowLeft: hoverIndex < 0 ? last : hoverIndex - 1,
            ArrowRight: hoverIndex + 1 }[event.key];
        if (typeof next !== 'number') return;
        event.preventDefault();
        event.stopPropagation();
        inspect(Math.max(0, Math.min(last, next)));
    });
    const redraw = () => {
        draw();
        if (hoverIndex >= 0) inspect(hoverIndex);
    };
    new ResizeObserver(redraw).observe(canvas);
    window.addEventListener('themechange', redraw);

    return {
        setData(nextPoints, nextRange) {
            const selected = nextRange && range !== nextRange ? null : points[hoverIndex]?.time;
            if (nextRange) range = nextRange;
            // The 6h buffer can run a few minutes past the window; drop those
            // so neither the line nor the hover reaches into the axis gutter.
            const all = nextPoints || [];
            const end = all.length ? all[all.length - 1].time : 0;
            points = all.filter((p) => p.time >= end - SPAN[range]);
            if (summary) {
                const stats = series.flatMap((s) => {
                    const values = points.map((p) => valueOf(p, s)).filter((v) => v !== null);
                    if (!values.length) return [];
                    const format = s.readout || readout;
                    const peakLabel = series.length === 1 ? 'Peak' : `${s.label} peak`;
                    const high = [peakLabel, format(Math.max(...values))];
                    return series.length === 1 ? [['Low', format(Math.min(...values))], high] : [high];
                });
                summary.hidden = !stats.length;
                summary.innerHTML = stats.map(([label, value]) => `<span>${label} <b>${value}</b></span>`).join('');
            }
            if (selected != null && points.length > 1 && selected >= points[0].time) {
                hoverIndex = nearest(selected);
                redraw();
            } else onLeave();
        },
        redraw,
    };
}
