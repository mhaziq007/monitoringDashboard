/* Settings page (admins): where alerts go, check-ins, the heartbeat, the
   integrations (CrowdSec, Scrutiny, Immich, Jellyfin, downloads, Backrest, DNS, certificates, Dozzle), the agent key
   and the backup. Each section's own module does its loading and saving. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { isAdmin } from './role.js';
import { startNotifySettings } from './notify-settings.js';
import { startCheckins } from './checkins.js';
import { startHeartbeatPanel } from './heartbeat-panel.js';
import { startCrowdsecSettings } from './crowdsec-panel.js';
import { startScrutinySettings } from './drives-panel.js';
import { startImmichSettings } from './immich-settings.js';
import { startJellyfinSettings } from './jellyfin-settings.js';
import { startDownloadsSettings } from './downloads-settings.js';
import { startBackrestSettings } from './backrest-settings.js';
import { startIntegrationSettings } from './integration-settings.js';
import { startStatusPageSettings } from './statuspage-settings.js';
import { startNetChecksSettings } from './netchecks-panel.js';
import { startDozzlePanel } from './dozzle-panel.js';
import { startAgentKeyPanel } from './agent-key-panel.js';
import { startBackupPanel } from './backup-panel.js';

const $ = (id) => document.getElementById(id);

/** Marks the sidebar link of the section being read. */
function followScroll() {
    const links = [...$('settings-nav').querySelectorAll('a[href^="#"]')];
    const targets = links.map((a) => document.getElementById(a.hash.slice(1))).filter(Boolean);
    const mark = () => {
        // The last section whose heading has passed a line a little below the top bar.
        const line = 120;
        let current = targets[0];
        for (const t of targets) if (t.getBoundingClientRect().top <= line) current = t;
        // At the very bottom the last sections can never reach the line: mark the last.
        if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) current = targets.at(-1);
        for (const a of links) a.classList.toggle('is-current', a.hash === `#${current.id}`);
    };
    window.addEventListener('scroll', mark, { passive: true });
    mark();
}

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    connectStream({});   // keeps the topbar's link indicator honest
    if (!isAdmin()) {
        $('settings-viewer').hidden = false;
        return;
    }
    followScroll();
    startNotifySettings();
    startCheckins();
    startHeartbeatPanel();
    startCrowdsecSettings();
    startScrutinySettings();
    startImmichSettings();
    startJellyfinSettings();
    startDownloadsSettings();
    startBackrestSettings();
    startIntegrationSettings();
    startStatusPageSettings();
    startNetChecksSettings();
    startDozzlePanel();
    startAgentKeyPanel();
    startBackupPanel();
}

start();
