/* Network page: the tailnet as seen from the dashboard's machine
   (netchecks-panel.js, tailnet-graph.js), the router and the devices
   NetAlertX sees (network-panel.js), and the internet's speed (speed-panel.js). Their settings: settings.html. */

import { ensureAuthenticated } from './auth.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';
import { startTailscalePanel } from './netchecks-panel.js';
import { startNetworkPanels } from './network-panel.js';
import { startSpeedPanel } from './speed-panel.js';

async function start() {
    if (!await ensureAuthenticated()) return;
    mountShell();
    startTailscalePanel();
    startNetworkPanels();
    startSpeedPanel();
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
