/* Disk-full forecasts (server: backend/forecast.py) and drive health read
   from Scrutiny (backend/scrutiny.py), drawn the same way on every page. */

import { esc, bytes } from './format.js';

/** alerting.py raises "full in about…" below this many days. */
export const FORECAST_WARN_DAYS = 7;

function days(n) {
    if (n < 1) return 'under a day';
    if (n < 1.5) return 'a day';
    if (n < 60) return `${Math.round(n)} days`;
    return `${Math.round(n / 30)} months`;
}

/** One line under a disk's meter, or '' when there is no forecast yet. */
export function forecastLine(f) {
    if (!f) return '';
    if (f.status === 'learning') {
        const hours = Math.floor(f.based_on_hours || 0);
        return `<div class="disk__forecast" data-status="learning"
            title="The forecast needs a day of hourly samples">
            <i class="fa-solid fa-chart-line"></i>Learning how fast it fills (${hours} of 24 h)</div>`;
    }
    if (f.status === 'stable') {
        return `<div class="disk__forecast" data-status="stable" title="Over the last week">
            <i class="fa-solid fa-chart-line"></i>Not filling up</div>`;
    }
    const tone = f.days_left < FORECAST_WARN_DAYS ? ' data-tone="warn"' : '';
    const date = new Date(f.full_at * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
    return `<div class="disk__forecast" data-status="filling"${tone}
        title="At this week's rate, full around ${esc(date)}">
        <i class="fa-solid fa-chart-line"></i>Full in about ${days(f.days_left)}
        <span class="disk__rate">+${bytes(f.rate_per_day)}/day</span></div>`;
}

/** Drive makers count in powers of ten: "2 TB", "500 GB". */
function capacity(value) {
    if (!value) return '';
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
    const i = Math.min(Math.floor(Math.log10(value) / 3), units.length - 1);
    return `${parseFloat((value / 1000 ** i).toFixed(i >= 4 ? 1 : 0))} ${units[i]}`;
}

function age(hours) {
    if (hours == null) return '';
    if (hours < 48) return `${hours} h powered on`;
    if (hours < 24 * 365) return `${Math.round(hours / 24)} days powered on`;
    return `${(hours / (24 * 365)).toFixed(1)} years powered on`;
}

export function driveName(drive) {
    return drive.label || (drive.name ? `/dev/${drive.name}` : drive.model || 'Drive');
}

/**
 * One drive. `where` adds the node (or Scrutiny's host ID) for lists that
 * span every machine.
 */
export function driveRow(drive, { where = false } = {}) {
    const host = where ? (drive.node || drive.host || 'No host ID') : '';
    const sub = [drive.model, capacity(drive.capacity), drive.protocol,
        drive.temp != null ? `${drive.temp}°C` : '', age(drive.power_on_hours)].filter(Boolean).join(' · ');
    return `
        <div class="ctr drive" data-status="${esc(drive.status)}"
            title="${esc([drive.serial && `Serial ${drive.serial}`, drive.collected && `Checked ${new Date(drive.collected).toLocaleString()}`].filter(Boolean).join(' · '))}">
            <span class="ctr__dot"></span>
            <span class="ctr__main">
                <span class="ctr__name">${host ? `<b>${esc(host)}</b> · ` : ''}${esc(driveName(drive))}</span>
                ${sub ? `<span class="ctr__image">${esc(sub)}</span>` : ''}
                ${drive.failing ? `<span class="drive__why">${esc(drive.status_text)}</span>` : ''}
            </span>
            <span class="ctr__state">${drive.failing ? 'Failing' : 'Passed'}</span>
        </div>`;
}
