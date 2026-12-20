import { getJson } from './api.js';

export const sessionPath = '/api/auth/me?navigation=true';
const current = document.querySelector('main[data-page]')?.dataset.page;
let pages;
let initialized = false;

// An older server may still be running after a frontend update.
export const hasPage = name => !pages || !(name in pages) || pages[name].length > 0;
export const hasPanel = (name, page = current) => !pages || !!pages[page]?.includes(name);

export function setPages(next) {
    const previous = pages;
    const changed = initialized && JSON.stringify(previous) !== JSON.stringify(next);
    initialized = true;
    pages = next;
    if (current && !hasPage(current)) {
        location.replace('index.html');
        return false;
    }
    if (changed) {
        window.dispatchEvent(new Event('navigation-change'));
        // Rebuild only the affected page so obsolete panel timers are disposed.
        // AI handles live GPU arrivals and removals via the stream. Keep chat intact.
        const panels = state => state?.[current]?.filter(name => name !== 'gpu').join();
        if (current && panels(previous) !== panels(next)) {
            location.reload();
        }
    }
    return true;
}

export function watchPages() {
    let pending = false;
    let queued = false;
    async function refresh() {
        if (document.hidden) return;
        if (pending) {
            queued = true;
            return;
        }
        pending = true;
        try {
            const session = await getJson(sessionPath);
            if (session.pages) setPages(session.pages);
        } catch (error) {
            console.warn('Keeping the previous navigation', error);
        } finally {
            pending = false;
            if (queued) {
                queued = false;
                refresh();
            }
        }
    }
    setInterval(refresh, 60000);
    document.addEventListener('visibilitychange', refresh);
    window.addEventListener('pageshow', event => { if (event.persisted) refresh(); });
    window.addEventListener('settings-saved', refresh);
}
