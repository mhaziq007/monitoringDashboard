// A bookmark to a disabled page must not start its module, stream or timers.
import { ensureAuthenticated } from './auth.js';

async function boot() {
    if (!await ensureAuthenticated()) return;
    const main = document.querySelector('main[data-page]');
    const page = main.dataset.page;
    const styles = [];
    if (['music', 'media', 'ai'].includes(page)) styles.push('workspace');
    if (page === 'music' || page === 'ai') styles.push(page);
    for (const name of styles) {
        const link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = 'css/' + name + '.css';
        document.head.append(link);
    }
    if (page === 'music' || page === 'media') await import('./workspace.js');
    await import('./' + page + '-page.js');
    main.hidden = false;
}

boot();
