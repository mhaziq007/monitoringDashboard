/* Wiring shared by every page: theme, account, sign out, link indicator, and
   the agent key's copy button (Settings › Agent key). */

import { getJson, token } from './api.js';
import { logout } from './auth.js';
import { mountAccount } from './account.js';
import { mountThemeToggle } from './theme.js';
import { isAdmin } from './role.js';

export function mountShell() {
    mountAgentKey();
    mountThemeToggle();
    mountAccount();
    checkServerVersion();
    setInterval(checkServerVersion, 10 * 60 * 1000);

    const logoutBtn = document.getElementById('logout-btn');
    if (logoutBtn) logoutBtn.addEventListener('click', logout);

    // On a phone the tab bar scrolls sideways: bring this page's tab into view.
    const active = document.querySelector('.nav__link.is-active');
    const nav = active?.parentElement;
    if (nav && nav.scrollWidth > nav.clientWidth) {
        nav.scrollLeft = active.offsetLeft - (nav.clientWidth - active.offsetWidth) / 2;
    }
}

/**
 * The agent key's copy button. The key is fetched only when copied and never kept in
 * the page or in localStorage, so it is not lying around for a script or a
 * shared computer to pick up.
 */
function mountAgentKey() {
    const chip = document.getElementById('agent-key');
    const value = document.getElementById('agent-key-value');
    if (!chip || !value || !token.get() || !isAdmin()) return;

    const LABEL = value.textContent.trim() || 'Copy the agent key';

    const flash = (text) => {
        value.textContent = text;
        setTimeout(() => { value.textContent = LABEL; }, 1600);
    };

    chip.addEventListener('click', async () => {
        let key;
        try {
            key = (await getJson('/api/auth/agent-key')).agent_auth_key;
        } catch {
            return flash('Unavailable');
        }
        try {
            await navigator.clipboard.writeText(key);
        } catch {
            // Clipboard denied (plain HTTP away from localhost): show it to copy by hand.
            value.textContent = key;
            setTimeout(() => { value.textContent = LABEL; }, 15000);
            return;
        }
        flash('Copied');
    });
}

/**
 * After a `git pull` the browser gets the new pages at once, but the server
 * keeps running the old code until it restarts, so new features fail in
 * confusing ways. The server reports both commits; say so when they differ.
 */
async function checkServerVersion() {
    let version;
    try {
        const response = await fetch('/api/version');
        if (!response.ok) return;   // a server older than this check
        version = await response.json();
    } catch {
        return;
    }
    let banner = document.getElementById('stale-banner');
    if (!version.stale) {
        banner?.remove();
        return;
    }
    if (!banner) {
        banner = document.createElement('div');
        banner.id = 'stale-banner';
        banner.className = 'stale-banner';
        document.querySelector('.topbar')?.after(banner);
    }
    banner.innerHTML = `<i class="fa-solid fa-rotate"></i><span>The dashboard server is still running older
        code (${version.running}) than is installed (${version.installed}). On the server, run
        <code>sudo ./scripts/update.sh</code> or <code>sudo systemctl restart homelab-dashboard</code>.</span>`;
}

/** Reflect stream health in the topbar: connecting / live / down. */
export function setLinkState(state) {
    const el = document.getElementById('link-state');
    if (!el) return;
    el.dataset.state = state;
    const label = el.querySelector('.link-state__label');
    if (label) {
        label.textContent = { live: 'Live', down: 'Reconnecting', idle: 'Connecting' }[state] || 'Idle';
    }
}
