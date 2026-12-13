/* Health page: the tailnet as seen from the dashboard's machine, and what the
   drive, DNS, certificate and VPN checks find. Their settings: settings.html. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { startDrivesPanel } from './drives-panel.js';
import { startNetChecksPanel } from './netchecks-panel.js';

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    startDrivesPanel();
    startNetChecksPanel();
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
