/* Health page: what the drive, backup, DNS, certificate and VPN checks find.
   The tailnet, the router and NetAlertX: network-page.js. Their settings:
   settings.html. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { startDrivesPanel } from './drives-panel.js';
import { startNetChecksPanel } from './netchecks-panel.js';
import { startBackrestPanel } from './backrest-panel.js';

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    startDrivesPanel();
    startBackrestPanel();
    startNetChecksPanel();
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
