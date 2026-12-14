/* The chat on the AI page: an admin talks to Open WebUI's models through the
   dashboard (POST /api/openwebui/chat, backend/api_ai.py), which streams the
   answer back as lines of JSON. The conversation lives in this tab only:
   nothing is saved, here or in Open WebUI, and a reload starts afresh.
   Answers are shown as text; only ``` code blocks, `code` and **bold** are
   given form, after escaping. */

import { api } from './api.js';
import { esc } from './format.js';

const $ = (id) => document.getElementById(id);
const MODEL_KEY = 'chatModel';

const history = [];          // {role, content} sent with each question
let running = null;          // the AbortController of the answer on its way

/** The little formatting answers carry, on escaped text. */
export function formatAnswer(text) {
    return text.split('```').map((part, i) => {
        if (i % 2) {
            const body = part.replace(/^[\w+-]*\n/, '');      // the language after ```
            return `<pre class="chat__code"><code>${esc(body.replace(/\n$/, ''))}</code></pre>`;
        }
        return esc(part)
            .replace(/`([^`\n]+)`/g, '<code>$1</code>')
            .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    }).join('');
}

function nearBottom(log) {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
}

function bubble(role, html, tone = '') {
    const log = $('chat-log');
    $('chat-empty').hidden = true;
    const el = document.createElement('div');
    el.className = `chat__msg chat__msg--${role}`;
    if (tone) el.dataset.tone = tone;
    el.innerHTML = html;
    log.append(el);
    log.scrollTop = log.scrollHeight;
    return el;
}

function busy(on) {
    $('chat-send').hidden = on;
    $('chat-stop').hidden = !on;
    $('chat-model').disabled = on;
}

async function ask(text) {
    const model = $('chat-model').value;
    if (!model) return;
    history.push({ role: 'user', content: text });
    const asked = bubble('user', esc(text));
    const answer = bubble('assistant', '<span class="chat__typing" aria-label="Thinking"><i></i><i></i><i></i></span>');
    answer.dataset.model = model;
    const log = $('chat-log');
    running = new AbortController();
    busy(true);
    let reply = '';
    let failed = '';
    try {
        const response = await api('/api/openwebui/chat', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ model, messages: history }), signal: running.signal,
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
                    answer.innerHTML = formatAnswer(reply);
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
    if (reply) history.push({ role: 'assistant', content: reply });
    else history.pop();                       // nothing came back: ask again from the same place
    if (failed || stopped || !reply) {
        const note = failed ? `Open WebUI: ${failed}` : stopped ? 'Stopped.' : 'No answer came back.';
        answer.innerHTML = (reply ? formatAnswer(reply) : '')
            + `<p class="chat__note"${failed ? ' data-tone="crit"' : ''}>${esc(note)}</p>`;
        if (!reply) {
            answer.dataset.tone = failed ? 'crit' : '';
            asked.remove();                                             // the question goes back in the box
            $('chat-input').value = $('chat-input').value || text;
        }
    }
    log.scrollTop = log.scrollHeight;
    $('chat-input').focus();
}

function grow(input) {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
}

/** Fill the model list from GET /api/openwebui, keeping the choice. */
export function setModels(models) {
    const select = $('chat-model');
    const chosen = select.value || localStorage.getItem(MODEL_KEY);
    select.replaceChildren(...models.map((m) => new Option(m.name === m.id ? m.id : `${m.name} (${m.id})`, m.id)));
    if (models.some((m) => m.id === chosen)) select.value = chosen;
    $('chat-send').disabled = !models.length;
}

export function startChat() {
    const input = $('chat-input');
    $('chat-model').addEventListener('change', (e) => localStorage.setItem(MODEL_KEY, e.target.value));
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
    $('chat-new').addEventListener('click', () => {
        running?.abort();
        history.length = 0;
        $('chat-log').querySelectorAll('.chat__msg').forEach((el) => el.remove());
        $('chat-empty').hidden = false;
        input.focus();
    });
}
