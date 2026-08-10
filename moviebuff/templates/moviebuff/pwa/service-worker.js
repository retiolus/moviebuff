/* MovieBuff service worker.
 *
 * Rendered by moviebuff.pwa.views.service_worker: every path and version below
 * comes from the server, so nothing here has to be kept in sync by hand.
 */
'use strict';

const CONFIG = {{ config|safe }};

const SHELL_CACHE = 'moviebuff-shell-' + CONFIG.version;
const PAGE_CACHE = 'moviebuff-pages-' + CONFIG.version;
/* Posters outlive a release: they are addressed by content and never change. */
const IMAGE_CACHE = 'moviebuff-images';
const CURRENT = [SHELL_CACHE, PAGE_CACHE, IMAGE_CACHE];

self.addEventListener('install', (event) => {
    event.waitUntil((async () => {
        const cache = await caches.open(SHELL_CACHE);
        const urls = [CONFIG.offlineUrl].concat(CONFIG.precache);
        /* One missing file must not cost the whole installation. */
        await Promise.all(urls.map((url) =>
            cache.add(new Request(url, { cache: 'reload' })).catch(() => undefined)
        ));
    })());
});

self.addEventListener('activate', (event) => {
    event.waitUntil((async () => {
        if (self.registration.navigationPreload) {
            await self.registration.navigationPreload.enable();
        }
        const names = await caches.keys();
        await Promise.all(names
            .filter((name) => name.startsWith('moviebuff-') && CURRENT.indexOf(name) === -1)
            .map((name) => caches.delete(name)));
        await self.clients.claim();
    })());
});

self.addEventListener('message', (event) => {
    if (event.data && event.data.type === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});

function isSessionBoundary(url) {
    return CONFIG.sessionBoundary.some((path) => url.pathname === path);
}

function isPrivatePath(url) {
    return CONFIG.neverCache.some((prefix) => url.pathname.startsWith(prefix));
}

/* A page may be kept only if it is ours, final, public and still fresh. */
function isCacheablePage(url, response) {
    if (!response || !response.ok || response.redirected) {
        return false;
    }
    if (url.origin !== self.location.origin || isPrivatePath(url)) {
        return false;
    }
    const type = response.headers.get('Content-Type') || '';
    if (type.indexOf('text/html') === -1) {
        return false;
    }
    const control = response.headers.get('Cache-Control') || '';
    return control.indexOf('no-store') === -1 && control.indexOf('private') === -1;
}

async function offlineResponse(request) {
    const pages = await caches.open(PAGE_CACHE);
    /* The session cookie moves on its own (a CSRF token is enough); matching on
     * it would throw away the page the reader is asking for. Emptying the cache
     * at every sign-in and sign-out is what keeps one session out of another. */
    const cached = await pages.match(request, { ignoreVary: true });
    if (cached) {
        return cached;
    }
    const shell = await caches.open(SHELL_CACHE);
    const fallback = await shell.match(CONFIG.offlineUrl);
    if (fallback) {
        return fallback;
    }
    return new Response('', { status: 503, statusText: 'Offline' });
}

async function handleNavigation(event) {
    const request = event.request;
    const url = new URL(request.url);
    try {
        const preloaded = await event.preloadResponse;
        const response = preloaded || await fetch(request);
        if (isCacheablePage(url, response)) {
            const copy = response.clone();
            event.waitUntil(caches.open(PAGE_CACHE).then((cache) => cache.put(request, copy)));
        }
        return response;
    } catch (error) {
        return offlineResponse(request);
    }
}

async function staleWhileRevalidate(request) {
    const cache = await caches.open(SHELL_CACHE);
    const cached = await cache.match(request);
    const network = fetch(request).then((response) => {
        if (response && response.ok) {
            cache.put(request, response.clone());
        }
        return response;
    }).catch(() => undefined);
    if (cached) {
        return cached;
    }
    return (await network) || new Response('', { status: 503, statusText: 'Offline' });
}

async function trimCache(cache, limit) {
    const keys = await cache.keys();
    for (let i = 0; i < keys.length - limit; i += 1) {
        await cache.delete(keys[i]);
    }
}

async function cacheFirstImage(event) {
    const cache = await caches.open(IMAGE_CACHE);
    const cached = await cache.match(event.request);
    if (cached) {
        return cached;
    }
    try {
        const response = await fetch(event.request);
        /* status 0 is an opaque cross-origin image: still worth keeping. */
        if (response && (response.ok || response.status === 0)) {
            await cache.put(event.request, response.clone());
            event.waitUntil(trimCache(cache, CONFIG.imageLimit));
        }
        return response;
    } catch (error) {
        return new Response('', { status: 503, statusText: 'Offline' });
    }
}

self.addEventListener('fetch', (event) => {
    const request = event.request;
    const url = new URL(request.url);

    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
        return;
    }

    /* Signing in or out ends the life of every page kept for the last session. */
    if (isSessionBoundary(url)) {
        event.waitUntil(caches.delete(PAGE_CACHE));
    }

    if (request.method !== 'GET') {
        return;
    }

    if (request.mode === 'navigate') {
        event.respondWith(handleNavigation(event));
        return;
    }

    const sameOrigin = url.origin === self.location.origin;
    if (sameOrigin && url.pathname.startsWith(CONFIG.staticPrefix)) {
        event.respondWith(staleWhileRevalidate(request));
        return;
    }

    if (request.destination === 'image' && CONFIG.imageHosts.indexOf(url.hostname) !== -1) {
        event.respondWith(cacheFirstImage(event));
    }
});
