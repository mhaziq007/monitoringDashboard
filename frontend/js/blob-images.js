/* Pictures the server hands out behind the session (posters, photos): fetched
   with the token and shown as blob: URLs, since an <img src> cannot send it.
   Kept for the page's life, so a redraw every few seconds fetches nothing. */

import { api } from './api.js';

const cache = new Map();       // path -> Promise<object URL or ''>
const KEEP = 150;

export function blobUrl(path) {
    if (!cache.has(path)) {
        cache.set(path, api(path)
            .then((r) => (r.ok ? r.blob() : null))
            .then((blob) => (blob ? URL.createObjectURL(blob) : ''))
            .catch(() => ''));
        if (cache.size > KEEP) {
            const [oldest] = cache.keys();
            cache.get(oldest).then((url) => url && URL.revokeObjectURL(url));
            cache.delete(oldest);
        }
    }
    return cache.get(path);
}

/** Fill every <img data-blob="/api/..."> under `root`. */
export function fillImages(root) {
    for (const img of root.querySelectorAll('img[data-blob]')) {
        const path = img.dataset.blob;
        img.removeAttribute('data-blob');
        blobUrl(path).then((url) => {
            if (url) img.src = url;
            else img.closest('[data-poster]')?.setAttribute('data-poster', 'none');
        });
    }
}
