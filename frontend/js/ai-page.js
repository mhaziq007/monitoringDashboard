/* AI page: OmniRoute's providers drawn round it and its latest requests; the
   chat through Open WebUI (chat.js, admins only); each machine's NVIDIA GPU
   from the live stream (gpu.js) and the models Ollama has loaded.
   Server: backend/api_ai.py (omniroute.py, openwebui.py, ollama.py). */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { getJson } from './api.js';
import { ago, bytes, esc } from './format.js';
import { isAdmin } from './role.js';
import { mountStar } from './tailnet-graph.js';
import { gpuBody, gpuSlowdown, gpuVersions } from './gpu.js';
import { setModels, startChat } from './chat.js';

const $ = (id) => document.getElementById(id);
const n = (value) => Number(value).toLocaleString();
const plural = (count, word) => `${n(count)} ${word}${count === 1 ? '' : 's'}`;
const fact = (html, tone = '') => `<span class="qb__fact"${tone ? ` data-tone="${tone}"` : ''}>${html}</span>`;
const OFFLINE_AFTER = 180;
const loaded = { omni: false, owui: false, ollama: false, gpu: false };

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

/** Nothing connected and no GPU: say where to start. */
function showEmpty() {
    if (!Object.values(loaded).every(Boolean)) return;
    $('ai-empty').hidden = !['omni-block', 'chat-block', 'gpu-block'].every((id) => $(id).hidden);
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

function renderRequests(data, now) {
    const el = $('omni-requests');
    $('omni-requests-part').hidden = !data.names;
    $('omni-names').hidden = data.names;
    if (!data.names) return;
    const rows = data.requests || [];
    if (!rows.length) {
        el.innerHTML = '<p class="field__hint">No requests yet.</p>';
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
    showEmpty();
    if (!data.status.configured) return;
    openLink('omni-open', data.url);
    const now = data.now;
    const providers = data.providers || [];
    const count = (state) => providers.filter((p) => p.state === state).length;
    const failing = count('error');
    headline($('omni-status'), data.status, 'OmniRoute',
        `${plural(providers.length, 'provider')}${failing ? ` · ${failing} failing` : ''}`,
        failing ? 'warn' : 'ok', Boolean(data.providers));
    const inFlight = (data.requests || []).filter((r) => r.state === 'active').length;
    $('omni-strip').innerHTML = data.providers ? [
        fact(`<b>${count('active')}</b> active now`, count('active') ? 'ok' : ''),
        fact(`<b>${count('recent')}</b> used in the last hour`),
        fact(`<b>${count('idle')}</b> idle`),
        failing ? fact(`<b>${failing}</b> failing`, 'crit') : '',
        data.names ? fact(`<b>${inFlight}</b> request${inFlight === 1 ? '' : 's'} in flight`) : '',
    ].join('') : '';
    $('omni-strip').hidden = !data.providers;
    if (data.providers) {
        renderMap(providers, now);
        renderRequests(data, now);
    }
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
    showEmpty();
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

function renderGpus() {
    loaded.gpu = true;
    const now = Date.now() / 1000;
    const list = [...gpuNodes.values()].sort((a, b) => a.hostname.localeCompare(b.hostname));
    $('gpu-cards').innerHTML = list.map((d) => {
        const offline = now - d.seen_at >= OFFLINE_AFTER;
        return `
            <article class="app-box__part ai-gpu__card"${offline ? ' data-offline="true"' : ''}>
                <div class="ai-part-head">
                    <h3 class="app-box__subtitle">${esc(d.hostname)}</h3>
                    <span class="app-box__note">${esc([d.gpu.name, gpuVersions(d.gpu)].filter(Boolean).join(' · '))}</span>
                </div>
                ${offline ? `<p class="backup__status" data-tone="warn">Offline: last report ${ago(now - d.seen_at)}</p>` : ''}
                ${gpuBody(d.gpu)}
            </article>`;
    }).join('');
    const first = list[0];
    const status = $('gpu-status');
    if (first) {
        const slow = gpuSlowdown(first.gpu);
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
    showEmpty();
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
    if (!await ensureAuthenticated()) return;
    mountShell();
    startChat();
    loadOmni();
    loadOwui();
    loadOllama();
    setInterval(loadOmni, 30000);
    setInterval(loadOllama, 30000);
    setInterval(loadOwui, 5 * 60000);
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
