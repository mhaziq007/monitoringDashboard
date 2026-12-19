import { esc } from './format.js';

// Use the overview's stat cards. Each integration owns its part of the row.
export function summaryCard(icon, label, value, note, tone = '') {
    return `<div class="stat" data-tone="${tone}">
        <span class="stat__label"><i class="fa-solid fa-${icon}" aria-hidden="true"></i>${esc(label)}</span>
        <div class="stat__value">${esc(value ?? '—')}</div>
        <div class="stat__foot">${esc(note)}</div>
    </div>`;
}

export function mountSummary(root, groups) {
    const parts = new Map(groups.map(group => [group, '']));
    return (group, html) => {
        if (parts.get(group) === html) return;
        parts.set(group, html);
        root.innerHTML = [...parts.values()].join('');
        root.hidden = !root.childElementCount;
    };
}
