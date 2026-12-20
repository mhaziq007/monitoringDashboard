/* Network page: the tailnet as seen from the dashboard's machine
   (netchecks-panel.js, tailnet-graph.js), the router and the devices
   NetAlertX sees (network-panel.js), and the internet's speed (speed-panel.js). Their settings: settings.html. */

import { hasPanel } from './capabilities.js';
import { mountShell } from './shell.js';
import { connectStream } from './stream.js';

function start() {
    mountShell();
    document.getElementById('ts-title').closest('section').hidden = !hasPanel('tailscale');
    if (hasPanel('tailscale')) import('./netchecks-panel.js').then(m => m.startTailscalePanel());
    if (hasPanel('router') || hasPanel('netalertx')) {
        import('./network-panel.js').then(m => m.startNetworkPanels());
    }
    if (hasPanel('speedtest')) import('./speed-panel.js').then(m => m.startSpeedPanel());
    connectStream({});   // keeps the topbar's link indicator honest
}

start();
