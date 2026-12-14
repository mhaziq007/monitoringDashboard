/* The chat on the AI page: an admin talks to Open WebUI's models through the
   dashboard (POST /api/openwebui/chat, backend/api_ai.py), which streams the
   answer back as lines of JSON. The conversation lives in this tab only:
   nothing is saved, here or in Open WebUI, and a reload starts afresh.
   Answers are shown as text; only ``` code blocks, `code` and **bold** are
   given form, after escaping. The model is chosen from a searchable list,
   grouped by the part of its id before "/" (or who serves it). */

import { api } from './api.js';
import { esc } from './format.js';
import { toast } from './toast.js';
import { copy as copyText } from './clipboard.js';

const $ = (id) => document.getElementById(id);
const MODEL_KEY = 'chatModel';

const history = [];          // {role, content} sent with each question
let running = null;          // the AbortController of the answer on its way
let models = [];
let model = '';

/** The little formatting answers carry, on escaped text. */
export function formatAnswer(text) {
    const parts = text.split('```');
    return parts.map((part, i) => {
        if (i % 2) {
            const lang = (part.match(/^([\w+-]*)\n/) || [])[1] || '';
            const body = part.replace(/^[\w+-]*\n/, '').replace(/\n$/, '');
            return `<div class="chat__code"><div class="chat__code-head"><span>${esc(lang || 'code')}</span>
                <button type="button" class="chat__copy" data-copy="code">Copy</button></div>
                <pre><code>${esc(body)}</code></pre></div>`;
        }
        // The code block's own margin stands in for the blank lines around it.
        let around = part;
        if (i > 0) around = around.replace(/^\n+/, '');
        if (i < parts.length - 1) around = around.replace(/\n+$/, '');
        return `<span class="chat__text">${esc(around)
            .replace(/`([^`\n]+)`/g, '<code>$1</code>')
            .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')}</span>`;
    }).join('');
}

// --- The model picker ----------------------------------------------------------------

const label = (m) => (m.name && m.name !== m.id ? m.name : m.id);
const group = (m) => (m.id.includes('/') ? m.id.split('/')[0] : (m.owned_by || 'other'));

function choose(id) {
    model = id;
    const m = models.find((x) => x.id === id);
    $('chat-model-name').textContent = m ? label(m) : 'Choose a model';
    $('chat-model-btn').title = m ? m.id : '';
    $('chat-welcome-model').textContent = m ? label(m) : 'the model above';
    $('chat-send').disabled = !m;
    if (m) localStorage.setItem(MODEL_KEY, id);
}

function renderList() {
    const q = $('chat-model-search').value.trim().toLowerCase();
    const found = models.filter((m) => !q || m.id.toLowerCase().includes(q) || label(m).toLowerCase().includes(q));
    const groups = new Map();
    found.forEach((m) => groups.set(group(m), [...(groups.get(group(m)) || []), m]));
    $('chat-model-list').innerHTML = found.length ? [...groups].map(([name, list]) => `
        <li class="picker__group" role="presentation">${esc(name)}</li>
        ${list.map((m) => `
            <li class="picker__item" role="option" tabindex="-1" data-id="${esc(m.id)}"
                aria-selected="${m.id === model}">
                <span class="picker__name">${esc(label(m))}</span>
                ${label(m) !== m.id ? `<span class="picker__id">${esc(m.id)}</span>` : ''}
            </li>`).join('')}`).join('')
        : '<li class="picker__none">No model matches.</li>';
}

function openPicker(open) {
    $('chat-model-pop').hidden = !open;
    $('chat-model-btn').setAttribute('aria-expanded', String(open));
    if (open) {
        $('chat-model-search').value = '';
        renderList();
        $('chat-model-search').focus();
        $('chat-model-list').querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'center' });
    }
}

function wirePicker() {
    $('chat-model-btn').addEventListener('click', () => openPicker($('chat-model-pop').hidden));
    $('chat-model-search').addEventListener('input', renderList);
    $('chat-model-list').addEventListener('click', (event) => {
        const item = event.target.closest('.picker__item');
        if (!item) return;
        choose(item.dataset.id);
        openPicker(false);
        $('chat-input').focus();
    });
    $('chat-picker').addEventListener('keydown', (event) => {
        const items = [...$('chat-model-list').querySelectorAll('.picker__item')];
        const at = items.indexOf(document.activeElement);
        if (event.key === 'Escape') {
            openPicker(false);
            $('chat-model-btn').focus();
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            const next = event.key === 'ArrowDown' ? Math.min(items.length - 1, at + 1) : Math.max(-1, at - 1);
            (next < 0 ? $('chat-model-search') : items[next])?.focus();
        } else if (event.key === 'Enter' && !$('chat-model-pop').hidden) {
            event.preventDefault();
            (at >= 0 ? items[at] : items[0])?.click();
        }
    });
    document.addEventListener('click', (event) => {
        if (!$('chat-model-pop').hidden && !$('chat-picker').contains(event.target)) openPicker(false);
    });
}

/** Fill the model list from GET /api/openwebui, keeping the choice. */
export function setModels(list) {
    models = list;
    const kept = model || localStorage.getItem(MODEL_KEY);
    choose(list.some((m) => m.id === kept) ? kept : (list[0]?.id || ''));
    if (!$('chat-model-pop').hidden) renderList();
}

// --- The conversation ------------------------------------------------------------------

function nearBottom(log) {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
}

function message(role, html) {
    const log = $('chat-log');
    $('chat-empty').hidden = true;
    log.classList.add('has-messages');
    const el = document.createElement('div');
    el.className = `chat__msg chat__msg--${role}`;
    el.innerHTML = html;
    log.append(el);
    log.scrollTop = log.scrollHeight;
    return el;
}

function busy(on) {
    $('chat-send').hidden = on;
    $('chat-stop').hidden = !on;
    $('chat-model-btn').disabled = on;
}

function answerHead(name) {
    return `<div class="chat__who"><i class="fa-solid fa-robot"></i><span>${esc(name)}</span></div>`;
}

async function ask(text) {
    const m = models.find((x) => x.id === model);
    if (!m) return;
    history.push({ role: 'user', content: text });
    const asked = message('user', esc(text));
    const answer = message('assistant', `${answerHead(label(m))}<div class="chat__body">
        <span class="chat__typing" aria-label="Thinking"><i></i><i></i><i></i></span></div>`);
    const body = answer.querySelector('.chat__body');
    const log = $('chat-log');
    running = new AbortController();
    busy(true);
    let reply = '';
    let failed = '';
    try {
        const response = await api('/api/openwebui/chat', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ model: m.id, messages: history }), signal: running.signal,
        });
        if (!response.ok) {
            const said = await response.json().catch(() => ({}));
            throw new Error(said.detail || `the dashboard answered ${response.status}`);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            let cut;
            while ((cut = buffer.indexOf('\n')) >= 0) {
                const line = buffer.slice(0, cut).trim();
                buffer = buffer.slice(cut + 1);
                if (!line) continue;
                const part = JSON.parse(line);
                if (part.error) failed = part.error;
                if (typeof part.delta === 'string') {
                    const follow = nearBottom(log);
                    reply += part.delta;
                    body.innerHTML = formatAnswer(reply);
                    if (follow) log.scrollTop = log.scrollHeight;
                }
            }
        }
    } catch (err) {
        if (err.name !== 'AbortError') failed = err.message;
    }
    const stopped = running.signal.aborted;
    running = null;
    busy(false);
    if (reply) {
        history.push({ role: 'assistant', content: reply });
        answer.dataset.text = reply;
        answer.insertAdjacentHTML('beforeend',
            '<div class="chat__actions"><button type="button" class="chat__copy" data-copy="answer">Copy</button></div>');
    } else {
        history.pop();                        // nothing came back: ask again from the same place
    }
    if (failed || stopped || !reply) {
        const note = failed ? `Open WebUI: ${failed}` : stopped ? 'Stopped.' : 'No answer came back.';
        body.innerHTML = (reply ? formatAnswer(reply) : '')
            + `<p class="chat__note"${failed ? ' data-tone="crit"' : ''}>${esc(note)}</p>`;
        if (!reply) {
            asked.remove();                   // the question goes back in the box
            $('chat-input').value = $('chat-input').value || text;
            grow($('chat-input'));
        }
    }
    if (nearBottom(log) || !reply) log.scrollTop = log.scrollHeight;
    $('chat-input').focus();
}

function grow(input) {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 240)}px`;
}

async function copy(button) {
    const text = button.dataset.copy === 'code'
        ? button.closest('.chat__code').querySelector('code').textContent
        : button.closest('.chat__msg').dataset.text;
    if (await copyText(text)) {
        button.textContent = 'Copied';
        setTimeout(() => { button.textContent = 'Copy'; }, 1500);
    } else {
        toast('Could not copy: the browser refused', { tone: 'warn' });
    }
}

export function startChat() {
    const input = $('chat-input');
    wirePicker();
    $('chat-form').addEventListener('submit', (event) => {
        event.preventDefault();
        const text = input.value.trim();
        if (!text || running) return;
        input.value = '';
        grow(input);
        ask(text);
    });
    input.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
            event.preventDefault();
            $('chat-form').requestSubmit();
        }
    });
    input.addEventListener('input', () => grow(input));
    $('chat-stop').addEventListener('click', () => running?.abort());
    $('chat-log').addEventListener('click', (event) => {
        const button = event.target.closest('.chat__copy');
        if (button) copy(button);
    });
    $('chat-new').addEventListener('click', () => {
        running?.abort();
        history.length = 0;
        $('chat-log').querySelectorAll('.chat__msg').forEach((el) => el.remove());
        $('chat-log').classList.remove('has-messages');
        $('chat-empty').hidden = false;
        input.focus();
    });
}
