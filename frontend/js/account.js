/* Account dialog: change the username and/or password. Opened from the topbar
   on every page. The server signs every session out on a change and hands
   this browser a fresh one, so the page reloads with it afterwards.
   Admins also manage the other accounts here (the Users section). */

import { api, token, Unauthorized } from './api.js';
import { isAdmin } from './role.js';
import { esc } from './format.js';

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
            <section class="users" id="users" data-admin hidden aria-labelledby="users-title">
                <h2 class="users__title" id="users-title">Users</h2>
                <p class="auth__sub">A read-only user sees the dashboard but changes nothing, and is shown no keys,
                    tokens or notification settings: right for scripts and agents.</p>
                <ul class="users__list" id="users-list"></ul>
                <form class="auth__form" id="users-form" autocomplete="off">
                    <div class="field">
                        <label for="users-name">Username</label>
                        <input type="text" id="users-name" autocomplete="off" required minlength="3" maxlength="64">
                    </div>
                    <div class="field">
                        <label for="users-password" id="users-password-label">Password</label>
                        <input type="password" id="users-password" autocomplete="new-password" required maxlength="256">
                    </div>
                    <div class="field" id="users-role-field">
                        <label for="users-role">Access</label>
                        <select id="users-role">
                            <option value="viewer" selected>Read-only</option>
                            <option value="admin">Admin (can change everything)</option>
                        </select>
                    </div>
                    <div class="field">
                        <label for="users-current">Your password</label>
                        <input type="password" id="users-current" autocomplete="current-password" required>
                    </div>
                    <p class="auth__error" id="users-error" role="alert"></p>
                    <button type="submit" class="btn" id="users-submit"><span>Add user</span></button>
                    <button type="button" class="link-btn" id="users-cancel" hidden>Cancel</button>
                </form>
            </section>
        </div>`;
    document.body.appendChild(root);

    root.addEventListener('click', (event) => {
        if (event.target === root || event.target.closest('[data-close]')) close();
    });
    root.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') close();
    });
    $('account-form').addEventListener('submit', onSubmit);
    $('users-form').addEventListener('submit', onUsersSubmit);
    $('users-cancel').addEventListener('click', () => setResetting(null));
    $('users-list').addEventListener('click', onUsersClick);
}

/* --- Users (admins only) ---------------------------------------------------- */

let resetting = null;   // the username whose password the form is setting, or null when adding

function renderUsers(users) {
    $('users-list').innerHTML = users.map((user) => `
        <li class="users__item">
            <span class="users__name">${esc(user.username)}${user.you ? ' <span class="users__you">(you)</span>' : ''}</span>
            <span class="badge${user.role === 'viewer' ? ' badge--muted' : ''}">${user.role === 'viewer' ? 'Read-only' : 'Admin'}</span>
            <span class="users__sessions">${user.sessions} signed in</span>
            ${user.you ? '' : `
                <button type="button" class="link-btn link-btn--quiet" data-reset="${esc(user.username)}">New password</button>
                <button type="button" class="link-btn" data-remove="${esc(user.username)}">Remove</button>`}
        </li>`).join('');
}

async function loadUsers() {
    const section = $('users');
    section.hidden = !isAdmin();
    if (section.hidden) return;
    try {
        const response = await api('/api/users');
        if (response.ok) renderUsers(await response.json());
    } catch (err) {
        if (err instanceof Unauthorized) signedOut();
    }
}

function setResetting(username) {
    resetting = username;
    $('users-name').value = username || '';
    $('users-name').readOnly = Boolean(username);
    $('users-password').value = '';
    $('users-password-label').textContent = username ? `New password for ${username}` : 'Password';
    $('users-role-field').hidden = Boolean(username);
    $('users-submit').querySelector('span').textContent = username ? 'Set password' : 'Add user';
    $('users-cancel').hidden = !username;
    $('users-error').textContent = '';
    (username ? $('users-password') : $('users-name')).focus();
}

async function usersRequest(path, method, body) {
    const errorEl = $('users-error');
    errorEl.textContent = '';
    try {
        const response = await api(path, {
            method,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ...body, current_password: $('users-current').value }),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            errorEl.textContent = data.detail || 'Could not save the change.';
            return false;
        }
        renderUsers(data);
        return true;
    } catch (err) {
        if (err instanceof Unauthorized) return signedOut();
        errorEl.textContent = 'Cannot reach the server.';
        return false;
    }
}

async function onUsersSubmit(event) {
    event.preventDefault();
    const password = $('users-password').value;
    if (password.length < MIN_PASSWORD) {
        $('users-error').textContent = `The password must be at least ${MIN_PASSWORD} characters.`;
        return;
    }
    $('users-submit').disabled = true;
    const done = resetting
        ? await usersRequest(`/api/users/${encodeURIComponent(resetting)}/password`, 'PUT', { new_password: password })
        : await usersRequest('/api/users', 'POST', {
            username: $('users-name').value.trim(), password, role: $('users-role').value,
        });
    $('users-submit').disabled = false;
    if (done) {
        setResetting(null);
        $('users-current').value = '';
    }
}

async function onUsersClick(event) {
    const reset = event.target.closest('[data-reset]');
    if (reset) return setResetting(reset.dataset.reset);
    const remove = event.target.closest('[data-remove]');
    if (!remove) return;
    const name = remove.dataset.remove;
    if (!$('users-current').value) {
        $('users-error').textContent = `Enter your password below first, then click Remove for ${name} again.`;
        $('users-current').focus();
        return;
    }
    if (!window.confirm(`Remove ${name}? It is signed out everywhere at once.`)) return;
    if (await usersRequest(`/api/users/${encodeURIComponent(name)}`, 'DELETE', {})) $('users-current').value = '';
}

async function open(event) {
    opener = event?.currentTarget || null;
    if (!root) build();
    $('account-form').reset();
    $('account-error').textContent = '';
    $('users-form').reset();
    setResetting(null);
    root.classList.add('is-open');
    loadUsers();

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
