/* Health page: the tailnet as seen from the dashboard's machine, and what the
   drive, backup, DNS, certificate and VPN checks find. Their settings: settings.html. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { startDrivesPanel } from './drives-panel.js';
import { startNetChecksPanel } from './netchecks-panel.js';
import { startBackrestPanel } from './backrest-panel.js';
import { startNetworkPanels } from './network-panel.js';

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    startDrivesPanel();
    startBackrestPanel();
    startNetworkPanels();
    startNetChecksPanel();
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
