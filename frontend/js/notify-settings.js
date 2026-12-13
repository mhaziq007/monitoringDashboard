/* Notifications, on the Settings page: the ntfy and Telegram channels, the
   link a notification opens, and the daily summary, reminders and weekly
   report. Server: /api/settings/notifications (backend/api_alerts.py). */

import { api, getJson } from './api.js';
import { toast } from './toast.js';
import { esc } from './format.js';

export const CHANNEL_NAMES = { ntfy: 'ntfy', telegram: 'Telegram' };

const $ = (id) => document.getElementById(id);
let settings = null;

export function when(seconds) {
    const d = new Date(seconds * 1000);
    const time = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    return d.toDateString() === new Date().toDateString()
        ? time
        : `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${time}`;
}

/** Each channel's last delivery, when it failed. */
function renderChannelStatus() {
    for (const name of Object.keys(CHANNEL_NAMES)) {
        const last = settings.status?.[name];
        const line = $(`${name}-status`);
        line.hidden = !(last && !last.ok);
        if (last && !last.ok) line.textContent = `Last delivery failed ${when(last.at)}: ${last.error}`;
    }
}

function fillForm() {
    const { ntfy, telegram } = settings;
    $('ntfy-enabled').checked = ntfy.enabled;
    $('ntfy-url').value = ntfy.url;
    $('telegram-enabled').checked = telegram.enabled;
    $('telegram-chat').value = telegram.chat_id;
    $('telegram-chats').hidden = true;
    for (const [name, empty] of [['ntfy', 'Only if the topic needs one'], ['telegram', '123456789:AA...']]) {
        $(`${name}-token`).value = '';
        $(`${name}-token`).placeholder = settings[name].has_token
            ? 'A token is saved; type a new one to replace it' : empty;
        $(`${name}-token-clear`).hidden = !settings[name].has_token;
    }
    $('click-url').value = settings.click_url;
    $('click-url').placeholder = `${window.location.origin}/alerts.html`;
    $('digest-hour').value = settings.digest_hour === null ? 'off' : String(settings.digest_hour);
    $('remind-every').value = settings.remind_every === null ? 'off' : String(settings.remind_every);
    $('weekly-day').value = settings.weekly_day === null ? 'off' : String(settings.weekly_day);
    $('weekly-hour').value = String(settings.weekly_hour);
    $('weekly-hour').disabled = settings.weekly_day === null;
    renderChannelStatus();
}

async function loadSettings() {
    try {
        settings = await getJson('/api/settings/notifications');
        fillForm();
    } catch (err) {
        console.error('Notification settings request failed:', err);
    }
}

async function send(path, method, body) {
    const response = await api(path, {
        method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `the server answered ${response.status}`);
    return data;
}

const typed = (id) => $(id).value.trim();

async function save(event) {
    event.preventDefault();
    const hour = $('digest-hour').value;
    const choice = (id) => ($(id).value === 'off' ? null : Number($(id).value));
    try {
        settings = await send('/api/settings/notifications', 'PUT', {
            // A blank token field keeps the saved token.
            ntfy: { enabled: $('ntfy-enabled').checked, url: typed('ntfy-url'), token: typed('ntfy-token') || null },
            telegram: {
                enabled: $('telegram-enabled').checked,
                chat_id: typed('telegram-chat'),
                token: typed('telegram-token') || null,
            },
            click_url: typed('click-url'),
            digest_hour: hour === 'off' ? null : Number(hour),
            remind_every: choice('remind-every'),
            weekly_day: choice('weekly-day'),
            weekly_hour: Number($('weekly-hour').value),
        });
        fillForm();
        toast('Notification settings saved', { tone: 'ok' });
    } catch (err) {
        toast(`Could not save: ${err.message}`, { tone: 'crit' });
    }
}

async function previewWeekly() {
    const box = $('weekly-preview-text');
    if (!box.hidden) {
        box.hidden = true;
        return;
    }
    try {
        const r = await getJson('/api/weekly-report');
        box.textContent = `${r.title}\n\n${r.message}`;
        box.hidden = false;
    } catch (err) {
        toast(`Could not build the report: ${err.message}`, { tone: 'crit' });
    }
}

async function sendWeekly() {
    try {
        await send('/api/weekly-report/send', 'POST', {});
        toast('Weekly report sent', { tone: 'ok' });
    } catch (err) {
        toast(`Could not send it: ${err.message}`, { tone: 'crit' });
    }
}

async function clearToken(name) {
    try {
        settings = await send('/api/settings/notifications', 'PUT', { [name]: { token: '' } });
        fillForm();
        toast(`Saved ${CHANNEL_NAMES[name]} token removed`, { tone: 'ok' });
    } catch (err) {
        toast(`Could not remove the token: ${err.message}`, { tone: 'crit' });
    }
}

/** Tests what is typed, saved or not; blank fields fall back to the saved settings. */
async function sendTest(name) {
    const button = $(`${name}-test`);
    button.disabled = true;
    const body = name === 'ntfy'
        ? { channel: 'ntfy', url: typed('ntfy-url'), token: typed('ntfy-token') || null }
        : { channel: 'telegram', chat_id: typed('telegram-chat'), token: typed('telegram-token') || null };
    try {
        const result = await send('/api/notifications/test', 'POST', body);
        toast(result.ok ? `Test sent. Check ${name === 'ntfy' ? 'the ntfy app' : 'Telegram'}.`
            : `Test failed: ${result.error}`, { tone: result.ok ? 'ok' : 'crit' });
    } catch (err) {
        toast(`Test failed: ${err.message}`, { tone: 'crit' });
    } finally {
        button.disabled = false;
    }
}

/** Lists the chats that recently messaged the bot, so the ID is picked, not looked up. */
async function findChats() {
    const button = $('telegram-find');
    const picker = $('telegram-chats');
    button.disabled = true;
    try {
        const { chats, error } = await send('/api/notifications/telegram/chats', 'POST',
            { token: typed('telegram-token') || null });
        if (error) throw new Error(error);
        if (!chats.length) {
            toast('No chats yet: send your bot a message in Telegram, then try again.', { tone: 'warn' });
            picker.hidden = true;
            return;
        }
        $('telegram-chat').value = chats[0].id;
        picker.innerHTML = chats.map((c) =>
            `<option value="${esc(c.id)}">${esc(c.name)}${c.type && c.type !== 'private' ? ` (${esc(c.type)})` : ''} · ${esc(c.id)}</option>`).join('');
        picker.hidden = chats.length < 2;
        toast(chats.length > 1 ? 'Pick your chat from the list, then save.' : `Found ${chats[0].name}. Save to keep it.`,
            { tone: 'ok' });
    } catch (err) {
        toast(`Could not read the bot's chats: ${err.message}`, { tone: 'crit' });
    } finally {
        button.disabled = false;
    }
}

export function startNotifySettings() {
    const hours = [...Array(24).keys()]
        .map((h) => `<option value="${h}">${String(h).padStart(2, '0')}:00</option>`);
    $('digest-hour').innerHTML = `<option value="off">Off</option>${hours.join('')}`;
    const days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
    $('weekly-day').innerHTML = `<option value="off">Off</option>${days.map((d, i) => `<option value="${i}">${d}s</option>`).join('')}`;
    $('weekly-hour').innerHTML = hours.join('');
    $('weekly-day').addEventListener('change', () => { $('weekly-hour').disabled = $('weekly-day').value === 'off'; });
    $('weekly-preview').addEventListener('click', previewWeekly);
    $('weekly-send').addEventListener('click', sendWeekly);
    // Two forms, one set of settings: either Save sends both.
    $('notify-form').addEventListener('submit', save);
    $('schedule-form').addEventListener('submit', save);
    for (const name of Object.keys(CHANNEL_NAMES)) {
        $(`${name}-test`).addEventListener('click', () => sendTest(name));
        $(`${name}-token-clear`).addEventListener('click', () => clearToken(name));
    }
    $('telegram-find').addEventListener('click', findChats);
    $('telegram-chats').addEventListener('change', (event) => { $('telegram-chat').value = event.target.value; });
    loadSettings();
    // Delivery failures show up without a reload; the fields being typed in are left alone.
    setInterval(async () => {
        try {
            settings = { ...settings, status: (await getJson('/api/settings/notifications')).status };
            renderChannelStatus();
        } catch (err) {
            console.error('Notification status request failed:', err);
        }
    }, 60000);
}
