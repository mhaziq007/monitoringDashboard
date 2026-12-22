/* Health page: what the drive, backup, DNS, certificate and VPN checks find.
   The tailnet, the router and NetAlertX: network-page.js. Their settings:
   settings.html. */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';

function start() {
    mountShell();
    const showDrives = hasPanel('scrutiny') || hasPanel('drives');
    document.getElementById('drives-title').closest('section').hidden = !showDrives;
    const checks = ['dns', 'certs', 'vpn'];
    for (const name of checks) {
        document.getElementById(name + '-title').closest('section').hidden = !hasPanel(name);
    }
    const showChecks = checks.some(name => hasPanel(name));
    document.querySelector('.health-grid').hidden = !showChecks;
    if (showDrives) import('./drives-panel.js').then(m => m.startDrivesPanel());
    if (hasPanel('backrest')) import('./backrest-panel.js').then(m => m.startBackrestPanel());
    if (showChecks) import('./netchecks-panel.js').then(m => m.startNetChecksPanel());
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
