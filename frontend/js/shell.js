/* Wiring shared by every page: theme, account, sign out, link indicator, and
   the agent key's copy button (Settings › Agent key). */

import { getJson, token } from './api.js';
import { logout } from './auth.js';
import { mountAccount } from './account.js';
import { mountThemeToggle } from './theme.js';
import { hasPage, watchPages } from './capabilities.js';
import { isAdmin } from './role.js';

export function mountShell() {
    mountAgentKey();
    mountThemeToggle();
    mountAccount();
    checkServerVersion();
    setInterval(checkServerVersion, 10 * 60 * 1000);

    const logoutBtn = document.getElementById('logout-btn');
    if (logoutBtn) logoutBtn.addEventListener('click', logout);

    mountNavigation();
    watchPages();
}

function mountNavigation() {
    const groups = [
        ['', [['Overview', 'index.html', 'table-cells-large']]],
        ['Infrastructure', [
            ['Devices', 'index.html#devices', 'server'],
            ['Services', 'services.html', 'layer-group'],
            ['Network', 'network.html', 'network-wired'],
        ]],
        ['Monitoring', [
            ['Alerts', 'alerts.html', 'bell'],
            ['Health', 'health.html', 'heart-pulse'],
            ['Security', 'security.html', 'shield-halved'],
        ]],
        ['Applications', [
            ['Media', 'media.html', 'images'],
            ['Music', 'music.html', 'music'],
            ['AI', 'ai.html', 'brain'],
        ]],
    ];
    if (isAdmin()) groups.push(['Administration', [['Settings', 'settings.html', 'sliders']]]);

    const sidebar = document.createElement('aside');
    sidebar.className = 'sidebar';
    sidebar.id = 'sidebar';
    sidebar.innerHTML = `
        <a class="brand" href="index.html" aria-label="Wyrmwatch home">
            <span class="brand__mark"><i class="fa-solid fa-dragon"></i></span>
            <span class="brand__name">Wyrm<span>watch</span></span>
        </a>
        <button class="icon-btn side-close" aria-label="Close navigation"><i class="fa-solid fa-xmark"></i></button>
        <nav aria-label="Sections">${groups.map(([title, links]) => `
            <div class="side-group">
                ${title ? `<div class="side-title">${title}</div>` : ''}
                ${links.map(([name, href, icon]) => `
                    <a href="${href}" title="${name}" aria-label="${name}">
                        <i class="fa-solid fa-${icon}"></i><span>${name}</span>
                    </a>`).join('')}
            </div>`).join('')}
        </nav>`;

    function syncLinks() {
        for (const link of sidebar.querySelectorAll('nav a')) {
            link.hidden = !hasPage(link.getAttribute('href').split('.')[0]);
        }
        for (const group of sidebar.querySelectorAll('.side-group')) {
            group.hidden = !group.querySelector('a:not([hidden])');
        }
        const network = document.querySelector('main a[href="network.html"]');
        if (network) network.hidden = !hasPage('network');
    }
    syncLinks();
    window.addEventListener('navigation-change', syncLinks);

    const bar = document.querySelector('.topbar__inner');
    bar.insertAdjacentHTML('afterbegin', `
        <button class="icon-btn side-toggle" aria-controls="sidebar"><i class="fa-solid fa-bars"></i></button>
        <span class="side-location"></span>`);
    const toggle = bar.querySelector('.side-toggle');
    const dialog = document.createElement('dialog');
    dialog.className = 'side-dialog';
    dialog.setAttribute('aria-label', 'Navigation');
    document.body.append(dialog);

    const mobile = matchMedia('(max-width: 1039px)');
    const sync = () => {
        const expanded = mobile.matches ? dialog.open : !document.body.classList.contains('rail');
        toggle.title = mobile.matches ? 'Open navigation' : expanded ? 'Collapse sidebar' : 'Expand sidebar';
        toggle.setAttribute('aria-label', toggle.title);
        toggle.setAttribute('aria-expanded', String(expanded));
    };
    const layout = () => {
        dialog.close();
        document.body.classList.toggle('rail', localStorage.getItem('sidebar-compact') === 'yes');
        if (mobile.matches) dialog.append(sidebar);
        else document.body.prepend(sidebar);
        sync();
    };
    toggle.onclick = () => {
        if (mobile.matches) dialog.showModal();
        else {
            const compact = document.body.classList.toggle('rail');
            localStorage.setItem('sidebar-compact', compact ? 'yes' : 'no');
            window.dispatchEvent(new Event('resize'));
        }
        sync();
    };
    dialog.onclose = sync;
    dialog.onclick = (event) => {
        if (event.target === dialog || event.target.closest('a, button')) dialog.close();
    };
    mobile.addEventListener('change', layout);
    layout();

    const highlight = () => {
        const page = location.pathname.split('/').pop() || 'index.html';
        const current = page === 'index.html' && location.hash === '#devices' ? 'index.html#devices' : page;
        sidebar.querySelectorAll('nav a').forEach((link) => {
            if (link.getAttribute('href') === current) {
                link.setAttribute('aria-current', 'page');
                bar.querySelector('.side-location').textContent = link.title;
            } else link.removeAttribute('aria-current');
        });
    };
    window.addEventListener('hashchange', highlight);
    highlight();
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
    const warning = document.getElementById('stream-warning');
    if (warning && state !== 'idle') warning.hidden = state === 'live';
    const label = el.querySelector('.link-state__label');
    if (label) {
        label.textContent = { live: 'Live', down: 'Reconnecting', idle: 'Connecting' }[state] || 'Idle';
    }
}
