/* AI page: OmniRoute's providers drawn round it and its latest requests; the
   chat through Open WebUI (chat.js, admins only); each machine's NVIDIA GPU
   from the live stream (gpu.js) and the models Ollama has loaded.
   Server: backend/api_ai.py (omniroute.py, openwebui.py, ollama.py). */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { getJson } from './api.js';
import { ago, bytes, esc } from './format.js';
import { isAdmin } from './role.js';
import { mountSummary, summaryCard } from './app-summary.js';

let mountStar, setModels;
let gpu, createTrendChart;

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;
const OFFLINE_AFTER = 180;
const loaded = { omni: false, owui: false, ollama: false, gpu: false };
const summary = mountSummary($('ai-summary'), ['omni', 'gpu', 'models']);
const views = [...$('ai-views').querySelectorAll('a')];

/** 42300 -> "42.3K". */
function compact(value) {
    if (value == null) return '—';
    if (value >= 1e6) return `${(value / 1e6).toFixed(1)}M`;
    if (value >= 1e3) return `${(value / 1e3).toFixed(1)}K`;
    return String(value);
}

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

function openLink(id, url) {
    const link = $(id);
    link.hidden = !url;
    if (url) link.href = url;
}

// Keep panels mounted so switching views preserves the conversation and charts.
function updateViews() {
    const available = views.filter(link => !$(link.hash.slice(1)).hidden);
    const current = available.find(link => link.hash === location.hash) || available[0];
    for (const link of views) {
        const panel = $(link.hash.slice(1));
        link.hidden = panel.hidden;
        panel.classList.toggle('inactive-view', link !== current);
        if (link === current) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
    }
    $('ai-views').hidden = available.length < 2;
    $('ai-empty').hidden = !!current || !Object.values(loaded).every(Boolean);
}

// --- OmniRoute -----------------------------------------------------------------------

const LOCAL = new Set(['ollama', 'lmstudio', 'llamacpp', 'vllm']);
const CLI = /cli|code|codex|cursor|opencode/;

function providerIcon(p) {
    if (LOCAL.has(p.id)) return 'fa-solid fa-server';
    if (CLI.test(p.id)) return 'fa-solid fa-terminal';
    return p.keyless ? 'fa-solid fa-globe' : 'fa-solid fa-cloud';
}

function providerMeta(p, now) {
    if (p.state === 'error') return `failing${p.last_error_status ? ` · ${p.last_error_status}` : ''}`;
    if (p.state === 'active') return p.success_rate != null ? `active · ${p.success_rate}% ok` : 'active';
    if (p.last_at) return p.state === 'recent' ? ago(now - p.last_at) : `idle · ${ago(now - p.last_at)}`;
    return p.keyless ? 'no key needed' : 'connected, unused';
}

function providerTitle(p, now) {
    return [
        p.label,
        p.keyless ? 'No key needed' : plural(p.connections, 'connection'),
        p.total ? `${plural(p.total, 'request')}${p.success_rate != null ? `, ${p.success_rate}% answered` : ''}` : '',
        p.latency_ms != null ? `${Math.round(p.latency_ms)} ms on average` : '',
        p.last_at ? `Last request ${ago(now - p.last_at)}` : '',
        p.last_error_at ? `Last error ${ago(now - p.last_error_at)}` : '',
    ].filter(Boolean).join('\n');
}

function providerBox(p, now) {
    return `
        <div class="tsg__node" data-state="${p.state}" data-dns="${esc(p.id)}" tabindex="0"
             title="${esc(providerTitle(p, now))}">
            <i class="tsg__icon ${providerIcon(p)}"></i>
            <span class="tsg__text">
                <span class="tsg__name">${esc(p.label)}</span>
                <span class="tsg__meta">${esc(providerMeta(p, now))}</span>
            </span>
            <span class="tsg__dot" aria-hidden="true"></span>
        </div>`;
}

function renderMap(providers, now) {
    const root = $('omni-map');
    if (!providers.length) {
        root.dataset.layout = 'flat';
        root.innerHTML = '<p class="field__hint">No provider is connected in OmniRoute yet.</p>';
        return;
    }
    const half = Math.ceil(providers.length / 2);
    const active = providers.filter((p) => p.state === 'active').length;
    root.dataset.layout = 'star';
    root.innerHTML = `
        <svg class="tsg__lines" aria-hidden="true"></svg>
        <div class="tsg__col tsg__col--left">${providers.slice(0, half).map((p) => providerBox(p, now)).join('')}</div>
        <div class="tsg__hub">
            <div class="tsg__node tsg__node--hub">
                <i class="tsg__icon fa-solid fa-route"></i>
                <span class="tsg__text">
                    <span class="tsg__name">OmniRoute</span>
                    <span class="tsg__meta">${plural(providers.length, 'provider')}<br>${active} active now</span>
                </span>
            </div>
        </div>
        <div class="tsg__col tsg__col--right">${providers.slice(half).map((p) => providerBox(p, now)).join('')}</div>`;
    mountStar(root);
}

let requests = [];
let requestTime = 0;
function renderRequests() {
    const el = $('omni-requests');
    const filter = $('request-filter').value;
    const rows = requests.filter(r => !filter || r.state === filter);
    const now = requestTime;
    if (!rows.length) {
        el.innerHTML = filter ? '<p class="field__hint">No requests match this status.</p>'
            : '<p class="field__hint">No requests yet.</p>';
        return;
    }
    el.innerHTML = `
        <table class="ai-reqs">
            <thead><tr>
                <th scope="col"><span class="sr-only">State</span></th>
                <th scope="col">Model</th>
                <th scope="col" class="num">In / Cache / Out</th>
                <th scope="col" class="num">Cache</th>
                <th scope="col" class="num">tok/s</th>
                <th scope="col" class="num">When</th>
            </tr></thead>
            <tbody>${rows.map((r) => `
                <tr data-state="${r.state}"${r.error ? ` title="${esc(r.error)}"` : ''}>
                    <td><span class="ai-dot" data-state="${r.state}"
                        aria-label="${r.state === 'active' ? 'In flight' : r.state === 'error' ? 'Failed' : 'Answered'}"></span></td>
                    <td class="ai-reqs__model" title="${esc([r.model, r.provider_label, r.error].filter(Boolean).join('\n'))}">
                        <span class="ai-reqs__name">${esc(r.model || '—')}</span><span class="ai-reqs__via">${
                            esc(r.provider_label)}${r.state === 'error' ? ` · <span data-tone="crit">${
                            esc(r.error || (r.status ? `failed ${r.status}` : 'failed'))}</span>` : ''}</span>
                    </td>
                    <td class="num ai-reqs__tokens">${r.state === 'active' ? '<span class="ai-reqs__live">answering…</span>'
                        : `<span>${compact(r.in)}↑</span> <span>${compact(r.cache)}↺</span> <span>${compact(r.out)}↓</span>`}</td>
                    <td class="num">${r.cache_pct != null ? `${r.cache_pct}%` : '—'}</td>
                    <td class="num">${r.tps != null ? (r.tps >= 100 ? n(Math.round(r.tps)) : r.tps.toFixed(1)) : '—'}</td>
                    <td class="num">${r.at ? ago(now - r.at) : ''}</td>
                </tr>`).join('')}
            </tbody>
        </table>`;
}

// Model colours in the tokens chart, in order; "other" is grey.
const MODEL_COLORS = ['--m-cpu', '--m-gpu', '--m-disk', '--m-power', '--m-ram'];

function renderUsage(usage) {
    const days = usage?.days || [];
    $('omni-usage-part').hidden = !days.length;
    if (!days.length) return;
    const total = days.reduce((sum, d) => sum + d.tokens, 0);
    const cost = days.reduce((sum, d) => sum + (d.cost || 0), 0);
    $('omni-usage-note').textContent = `${compact(total)} tokens in ${days.length} days${
        cost >= 0.01 ? ` · $${cost.toFixed(2)}` : ''}`;
    const peak = Math.max(1, ...days.map((d) => d.tokens));
    const colour = (i) => `var(${MODEL_COLORS[i % MODEL_COLORS.length]})`;
    $('omni-usage').setAttribute('aria-label', `Tokens per day for the last ${days.length} days`);
    const chart = $('omni-usage');
    const selectedDate = chart.querySelector('.is-current')?.dataset.date;
    const bars = days.map((d, i) => {
        const parts = [...usage.models.map((m, k) => [m, d.models[m] || 0, colour(k)]), ['Other', d.other, 'var(--fg-faint)']]
            .filter(([, v]) => v > 0);
        const when = new Date(`${d.date}T12:00:00`);
        const title = [`${when.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })}: `
            + `${compact(d.tokens)} tokens, ${n(d.requests)} request${d.requests === 1 ? '' : 's'}`,
        ...parts.map(([m, v]) => `${m}: ${compact(v)}`)].join('\n');
        return `
            <button type="button" class="ai-usage__day" data-date="${esc(d.date)}" title="${esc(title)}" aria-label="${esc(title)}">
                <span class="ai-usage__bar" style="height:${(d.tokens / peak) * 100}%">${parts.map(([, v, c]) =>
                    `<i style="flex:${v};background:${c}"></i>`).join('')}</span>
                <span class="ai-usage__date">${(days.length - 1 - i) % 2 ? '' : when.getDate()}</span>
            </button>`;
    }).join('');
    if (chart.dataset.rendered !== bars) {
        const focused = chart.contains(document.activeElement);
        chart.dataset.rendered = bars;
        chart.innerHTML = bars;
        const day = [...chart.children].find(el => el.dataset.date === selectedDate) || chart.lastElementChild;
        showUsageDay(day);
        if (focused) day.focus({ preventScroll: true });
    }
    $('omni-usage-legend').innerHTML = [...usage.models.map((m, k) => [m, colour(k)]), ['Other', 'var(--fg-faint)']]
        .filter(([m]) => m !== 'Other' || days.some((d) => d.other > 0))
        .map(([m, c]) => `<li><i style="background:${c}"></i>${esc(m)}</li>`).join('');
}

function showUsageDay(day) {
    if (!day) return;
    $('omni-usage').querySelector('.is-current')?.classList.remove('is-current');
    day.classList.add('is-current');
    $('usage-detail').textContent = day.title.split('\n').join(' · ');
}

function untilText(seconds) {
    if (seconds < 3600) return `${Math.max(1, Math.round(seconds / 60))} min`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)} h`;
    return `${Math.round(seconds / 86400)} d`;
}

function renderQuotas(quotas, now) {
    const list = quotas || [];
    $('omni-quotas-part').hidden = !list.length;
    if (!list.length) return;
    const low = list.flatMap((q) => q.windows).filter((w) => w.left !== null && w.left < 10 && !w.unlimited).length;
    $('omni-quotas-note').textContent = low ? `${low} nearly used` : `${plural(list.length, 'account')}`;
    $('omni-quotas-note').dataset.tone = low ? 'warn' : '';
    $('omni-quotas').innerHTML = list.map((q) => `
        <div class="ai-quota">
            <div class="ai-quota__head"><b>${esc(q.label)}${q.account ? ` ${q.account}` : ''}</b>${
                q.plan ? `<span>${esc(q.plan)} plan</span>` : ''}</div>
            ${q.windows.map((w) => {
                if (w.credits) {
                    return `<div class="ai-quota__row"><span>${esc(w.name)}</span><span class="ai-quota__val">${
                        w.remaining != null ? `${w.remaining.toLocaleString(undefined, { maximumFractionDigits: 2 })} left` : '—'}</span></div>`;
                }
                const left = w.unlimited ? 100 : w.left;
                const tone = left == null ? '' : left < 10 ? 'crit' : left < 30 ? 'warn' : 'ok';
                const counts = w.total && !w.unlimited ? ` · ${n(Math.max(0, w.total - (w.used || 0)))} of ${n(w.total)}` : '';
                return `
                    <div class="ai-quota__row">
                        <span>${esc(w.name)}</span>
                        <span class="ai-quota__val"${tone && tone !== 'ok' ? ` data-tone="${tone}"` : ''}>${
                            w.unlimited ? 'unlimited' : left == null ? '—' : `${Math.round(left)}% left${counts}`}</span>
                    </div>
                    ${w.unlimited || left == null ? '' : `<div class="meter"><i class="meter__fill" data-tone="${tone}" style="width:${left}%"></i></div>`}
                    ${w.reset_at ? `<div class="ai-quota__reset">resets in ${untilText(w.reset_at - now)}</div>` : ''}`;
            }).join('')}
        </div>`).join('');
}

async function loadOmni() {
    let data;
    try {
        data = await getJson('/api/omniroute');
    } catch (err) {
        console.error('OmniRoute request failed:', err);
        return;
    } finally {
        loaded.omni = true;
    }
    $('omni-block').hidden = !data.status.configured;
    updateViews();
    if (!data.status.configured) return summary('omni', '');
    openLink('omni-open', data.url);
    const now = data.now;
    const providers = data.providers || [];
    const count = (state) => providers.filter((p) => p.state === state).length;
    const failing = count('error');
    headline($('omni-status'), data.status, 'OmniRoute',
        `${plural(providers.length, 'provider')}${failing ? ` · ${failing} failing` : ''}`,
        failing ? 'warn' : 'ok', Boolean(data.providers));
    const inFlight = (data.requests || []).filter((r) => r.state === 'active').length;
    const days = data.usage?.days || [];
    const period = plural(days.length, 'day');
    summary('omni', [
        summaryCard('route', 'Providers', data.providers ? providers.length : null,
            failing ? `${failing} failing` : `${count('active')} active now`, failing ? 'warn' : ''),
        summaryCard('arrow-right-arrow-left', 'Requests',
            days.length ? n(days.reduce((sum, day) => sum + day.requests, 0)) : null,
            days.length ? `Last ${period}` : 'No usage data'),
        summaryCard('layer-group', 'Tokens', days.length ? compact(days.reduce((sum, day) => sum + day.tokens, 0)) : null,
            days.length ? `Last ${period}` : 'No usage data'),
        data.names ? summaryCard('bolt', 'In flight', inFlight, 'Live requests', inFlight ? 'ok' : '') : '',
    ].join(''));
    $('omni-strip').innerHTML = ['active', 'recent', 'error', 'idle']
        .map(state => `<li data-state="${state}">${count(state)} ${state === 'error' ? 'failing' : state}</li>`)
        .join('');
    $('omni-map').closest('.app-box__part').hidden = !data.providers;
    if (data.providers) renderMap(providers, now);
    $('omni-requests-part').hidden = !data.names || !data.providers;
    $('omni-names').hidden = data.names;
    requests = data.names ? data.requests || [] : [];
    requestTime = now;
    renderRequests();
    renderUsage(data.usage);
    renderQuotas(data.quotas, now);
    $('omni-more').hidden = $('omni-usage-part').hidden && $('omni-quotas-part').hidden;
}

// --- Open WebUI and the chat ------------------------------------------------------------

async function loadOwui() {
    let data;
    try {
        data = await getJson('/api/openwebui');
    } catch (err) {
        console.error('Open WebUI request failed:', err);
        return;
    } finally {
        loaded.owui = true;
    }
    $('chat-block').hidden = !data.status.configured;
    updateViews();
    if (!data.status.configured) return;
    openLink('chat-open', data.url);
    headline($('chat-status'), data.status, 'Open WebUI',
        data.version ? `Open WebUI ${data.version} · ${plural(data.count, 'model')}` : 'Open WebUI', 'ok',
        data.version !== null);
    $('chat').hidden = !data.chat;
    $('chat-tools').hidden = !data.chat;
    $('chat-viewer').hidden = data.chat || isAdmin();
    if (data.chat && data.models) setModels(data.models);
}

// --- The GPU and Ollama ------------------------------------------------------------------

const gpuNodes = new Map();      // hostname -> the latest report with a GPU

function seen(device) {
    if (!device.gpu) {
        gpuNodes.delete(device.hostname);
        return;
    }
    gpuNodes.set(device.hostname, { ...device, seen_at: Date.now() / 1000 - (device.age || 0) });
}

const gpuCards = new Map();      // hostname -> { el, chart }
let historyTimer;
const GPU_HISTORY_EVERY = 5 * 60000;

function gpuCard(hostname) {
    const el = document.createElement('article');
    el.className = 'app-box__part ai-gpu__card';
    el.innerHTML = `
        <div class="ai-part-head">
            <h3 class="app-box__subtitle">${esc(hostname)}</h3>
            <span class="app-box__note" data-r="name"></span>
        </div>
        <p class="backup__status" data-tone="warn" data-r="offline" hidden></p>
        <div data-r="body"></div>
        <div class="mini ai-gpu__history">
            <div class="mini__label">Last 24 hours ${gpu.GPU_LEGEND}</div>
            <div class="trend__body mini__body">
                <canvas class="trend__canvas"></canvas><div class="trend__tip"></div>
            </div>
        </div>`;
    const chart = createTrendChart(el.querySelector('canvas'), el.querySelector('.trend__tip'), gpu.GPU_CHART);
    const card = { el, chart };
    gpuCards.set(hostname, card);
    loadGpuHistory(hostname);
    return card;
}

async function loadGpuHistory(hostname) {
    try {
        const data = await getJson(`/api/devices/${encodeURIComponent(hostname)}/history?range=24h`);
        gpuCards.get(hostname)?.chart.setData(data, '24h');
    } catch (err) {
        console.error(`GPU history for ${hostname} failed:`, err);
    }
}

async function renderGpus() {
    if (gpuNodes.size && !gpu) {
        [gpu, { createTrendChart }] = await Promise.all([import('./gpu.js'), import('./charts.js')]);
    }
    if (gpuNodes.size && !historyTimer) {
        historyTimer = setInterval(() => gpuCards.forEach((_, host) => loadGpuHistory(host)), GPU_HISTORY_EVERY);
    } else if (!gpuNodes.size && historyTimer) {
        clearInterval(historyTimer);
        historyTimer = null;
    }
    loaded.gpu = true;
    const now = Date.now() / 1000;
    const list = [...gpuNodes.values()].sort((a, b) => a.hostname.localeCompare(b.hostname));
    const root = $('gpu-cards');
    for (const [host, card] of gpuCards) {
        if (!gpuNodes.has(host)) {
            card.el.remove();
            gpuCards.delete(host);
        }
    }
    list.forEach((d) => {
        const card = gpuCards.get(d.hostname) || gpuCard(d.hostname);
        const offline = now - d.seen_at >= OFFLINE_AFTER;
        const r = (name) => card.el.querySelector(`[data-r="${name}"]`);
        card.el.dataset.offline = String(offline);
        r('name').textContent = [d.gpu.name, gpu.gpuVersions(d.gpu)].filter(Boolean).join(' · ');
        r('offline').hidden = !offline;
        r('offline').textContent = offline ? `Offline: last report ${ago(now - d.seen_at)}` : '';
        if (!r('body').querySelector('.gpu-procs:active')) gpu.refreshDetails(r('body'), gpu.gpuBody(d.gpu));
        root.append(card.el);                  // in name order
    });
    const online = list.filter(d => now - d.seen_at < OFFLINE_AFTER && d.gpu.utilization != null);
    const load = online.reduce((sum, d) => sum + d.gpu.utilization, 0);
    summary('gpu', list.length ? summaryCard('microchip', 'GPU load',
        online.length ? `${Math.round(load / online.length)}%` : null,
        online.length ? `Average across ${plural(online.length, 'GPU')}` : 'No live readings') : '');
    const first = list[0];
    const status = $('gpu-status');
    if (first) {
        const slow = gpu.gpuSlowdown(first.gpu);
        status.dataset.tone = slow?.[0] || 'ok';
        status.textContent = list.map((d) => `${d.hostname}: ${Math.round(d.gpu.utilization ?? 0)}% busy${
            d.gpu.temp != null ? `, ${Math.round(d.gpu.temp)}°C` : ''}`).join(' · ') + (slow?.[0] ? ` · ${slow[1]}` : '');
    } else {
        status.textContent = '';
    }
    updateGpuBlock();
}

let ollamaOn = false;

function updateGpuBlock() {
    $('gpu-block').hidden = !gpuNodes.size && !ollamaOn;
    $('gpu-cards').hidden = !gpuNodes.size;
    updateViews();
}

function modelRow(m, now) {
    const onGpu = m.gpu_pct ?? 0;
    const tone = onGpu >= 100 ? 'ok' : onGpu > 0 ? 'warn' : 'crit';
    const where = onGpu >= 100 ? 'all on the GPU' : onGpu > 0 ? `${onGpu}% on the GPU, the rest on the CPU`
        : 'on the CPU';
    const left = m.until ? m.until - now : null;
    return `
        <li class="ai-model">
            <div class="ai-model__head">
                <span class="ai-model__name">${esc(m.name)}</span>
                <span class="ai-model__size">${bytes(m.size)}</span>
            </div>
            <div class="meter"><i class="meter__fill" data-tone="${tone}" style="width:${Math.min(100, onGpu)}%"></i></div>
            <div class="ai-model__foot">
                <span data-tone="${tone === 'ok' ? '' : tone}">${esc(where)}</span>
                <span>${esc([m.params, m.quant, m.context ? `${n(m.context)} context` : '',
                    left != null ? (left > 0 ? `unloads in ${ago(left).replace(/ ago$/, '')}` : 'unloading') : '']
                    .filter(Boolean).join(' · '))}</span>
            </div>
        </li>`;
}

async function loadOllama() {
    let data;
    try {
        data = await getJson('/api/ollama');
    } catch (err) {
        console.error('Ollama request failed:', err);
        return;
    } finally {
        loaded.ollama = true;
    }
    ollamaOn = data.status.configured;
    summary('models', ollamaOn && data.data ? summaryCard('cubes', 'Loaded models',
        data.data.loaded.length, `${n(data.data.installed)} installed in Ollama`) : '');
    $('ollama-part').hidden = !ollamaOn;
    updateGpuBlock();
    if (!ollamaOn) return;
    const d = data.data;
    headline($('ollama-status'), data.status, 'Ollama', d ? `Ollama ${d.version}` : 'Ollama', 'ok', Boolean(d));
    $('ollama-note').textContent = d ? `${plural(d.installed, 'model')} installed · ${bytes(d.installed_bytes)}` : '';
    $('ollama-models').innerHTML = !d ? ''
        : d.loaded.length ? d.loaded.map((m) => modelRow(m, data.now)).join('')
            : '<li class="field__hint">Nothing loaded. Ollama loads a model when it is asked, and lets it go after 5 idle minutes.</li>';
}

async function start() {
    mountShell();
    for (const link of views) {
        link.addEventListener('click', event => {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            if (location.hash !== link.hash) window.history.pushState(null, '', link.hash);
            updateViews();
        });
    }
    window.addEventListener('hashchange', updateViews);
    $('request-filter').addEventListener('change', renderRequests);
    for (const event of ['pointerover', 'focusin', 'click']) {
        $('omni-usage').addEventListener(event, e => showUsageDay(e.target.closest('.ai-usage__day')));
    }
    loaded.omni = !hasPanel('omniroute');
    loaded.ollama = !hasPanel('ollama');
    loaded.owui = !hasPanel('openwebui');
    if (hasPanel('omniroute')) {
        ({ mountStar } = await import('./tailnet-graph.js'));
        loadOmni();
        setInterval(loadOmni, 30000);
    }
    if (hasPanel('ollama')) {
        loadOllama();
        setInterval(loadOllama, 30000);
    }
    if (hasPanel('openwebui')) {
        if (isAdmin()) {
            const chat = await import('./chat.js');
            setModels = chat.setModels;
            chat.startChat();
        }
        loadOwui();
        setInterval(loadOwui, 5 * 60000);
    }
    connectStream({
        init: (list) => {
            gpuNodes.clear();
            list.forEach(seen);
            renderGpus();
        },
        metrics: (device) => {
            const had = gpuNodes.has(device.hostname);
            seen(device);
            if (had || device.gpu) renderGpus();
        },
        removed: ({ hostname }) => {
            gpuNodes.delete(hostname);
            renderGpus();
        },
    });
}

start();
