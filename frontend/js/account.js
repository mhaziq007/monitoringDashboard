/* Account dialog: change the username and/or password. Opened from the topbar
   on every page. The server signs every session out on a change and hands
   this browser a fresh one, so the page reloads with it afterwards. */

import { api, token, agentKey, Unauthorized } from './api.js';

const MIN_PASSWORD = 10;   // auth.PASSWORD_LENGTH in backend/auth.py

let root = null;
let currentUsername = '';
let opener = null;

const $ = (id) => document.getElementById(id);

function build() {
    root = document.createElement('div');
    root.className = 'auth auth--dialog';
    root.id = 'account';
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-modal', 'true');
    root.setAttribute('aria-labelledby', 'account-title');
    root.innerHTML = `
        <div class="auth__card">
            <button type="button" class="icon-btn auth__close" data-close aria-label="Close">
                <i class="fa-solid fa-xmark"></i>
            </button>
            <div class="auth__mark"><i class="fa-solid fa-user-shield"></i></div>
            <h1 class="auth__title" id="account-title">Account</h1>
            <p class="auth__sub">Change your username or password. Every other signed-in browser is signed out.</p>
            <form class="auth__form" id="account-form">
                <div class="field">
                    <label for="account-username">Username</label>
                    <input type="text" id="account-username" autocomplete="username" required minlength="3" maxlength="64">
                </div>
                <div class="field">
                    <label for="account-new">New password <span class="field__optional">optional</span></label>
                    <input type="password" id="account-new" autocomplete="new-password" maxlength="256"
                           placeholder="Leave blank to keep it">
                </div>
                <div class="field">
                    <label for="account-confirm">Repeat new password</label>
                    <input type="password" id="account-confirm" autocomplete="new-password" maxlength="256">
                </div>
                <div class="field">
                    <label for="account-current">Current password</label>
                    <input type="password" id="account-current" autocomplete="current-password" required>
                </div>
                <p class="auth__error" id="account-error" role="alert"></p>
                <button type="submit" class="btn" id="account-submit"><span>Save changes</span></button>
            </form>
        </div>`;
    document.body.appendChild(root);

    root.addEventListener('click', (event) => {
        if (event.target === root || event.target.closest('[data-close]')) close();
    });
    root.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') close();
    });
    $('account-form').addEventListener('submit', onSubmit);
}

async function open(event) {
    opener = event?.currentTarget || null;
    if (!root) build();
    $('account-form').reset();
    $('account-error').textContent = '';
    root.classList.add('is-open');

    try {
        const response = await api('/api/auth/me');
        if (response.ok) currentUsername = (await response.json()).username;
    } catch (err) {
        if (err instanceof Unauthorized) return signedOut();
    }
    $('account-username').value = currentUsername;
    $('account-current').focus();
}

function close() {
    root?.classList.remove('is-open');
    opener?.focus();
}

function signedOut() {
    token.clear();
    window.location.reload();
}

async function onSubmit(event) {
    event.preventDefault();
    const errorEl = $('account-error');
    const submitEl = $('account-submit');
    errorEl.textContent = '';

    const username = $('account-username').value.trim();
    const newPassword = $('account-new').value;
    const body = { current_password: $('account-current').value };
    if (username !== currentUsername) body.username = username;
    if (newPassword || $('account-confirm').value) {
        if (newPassword.length < MIN_PASSWORD) {
            errorEl.textContent = `The new password must be at least ${MIN_PASSWORD} characters.`;
            return;
        }
        if (newPassword !== $('account-confirm').value) {
            errorEl.textContent = 'The new passwords do not match.';
            return;
        }
        body.new_password = newPassword;
    }
    if (!body.username && !body.new_password) {
        errorEl.textContent = 'Change the username or enter a new password first.';
        return;
    }

    submitEl.disabled = true;
    try {
        const response = await api('/api/auth/account', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            errorEl.textContent = data.detail || 'Could not save the changes.';
            return;
        }
        token.set(data.token);
        if (data.agent_auth_key) agentKey.set(data.agent_auth_key);
        submitEl.querySelector('span').textContent = 'Saved';
        // The open event stream still holds the old session; start over with the new one.
        window.location.reload();
    } catch (err) {
        if (err instanceof Unauthorized) return signedOut();
        console.error('Account change failed:', err);
        errorEl.textContent = 'Cannot reach the server.';
    } finally {
        submitEl.disabled = false;
    }
}

export function mountAccount() {
    const button = $('account-btn');
    if (button) button.addEventListener('click', open);
}
