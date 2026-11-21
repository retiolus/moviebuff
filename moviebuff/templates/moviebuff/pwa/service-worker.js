/* MovieBuff service worker.
 *
 * Rendered by moviebuff.pwa.views.service_worker: every path and version below
 * comes from the server, so nothing here has to be kept in sync by hand.
 */
'use strict';

const CONFIG = {{ config|safe }};

const SHELL_CACHE = 'moviebuff-shell-' + CONFIG.version;
/* Pages outlive a release too. Tied to the version, they were thrown away at
 * every deployment, and "pages you have already opened" were almost never there
 * when the connection went. The session boundary still empties them. */
const PAGE_CACHE = CONFIG.pageCache;
/* Posters outlive a release: they are addressed by content and never change. */
const IMAGE_CACHE = 'moviebuff-images';
/* So do static files named after their content (moviebuff.static_storage), which a page
 * kept from an older release still names. */
const STATIC_CACHE = 'moviebuff-static';
const HASHED_NAME = /\.[0-9a-f]{12}(\.[A-Za-z0-9]+)?$/;
const CURRENT = [SHELL_CACHE, PAGE_CACHE, IMAGE_CACHE, STATIC_CACHE];

self.addEventListener('install', (event) => {
    event.waitUntil((async () => {
        const shell = await caches.open(SHELL_CACHE);
        const hashed = await caches.open(STATIC_CACHE);
        const urls = [CONFIG.offlineUrl].concat(CONFIG.precache);
        /* One missing file must not cost the whole installation. */
        await Promise.all(urls.map((url) => {
            const cache = HASHED_NAME.test(url) ? hashed : shell;
            return cache.add(new Request(url, { cache: 'reload' })).catch(() => undefined);
        }));
        await trimCache(hashed, CONFIG.staticLimit);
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

/* Something happened while nobody was looking.
 *
 * The words arrive already written, and already written in the reader's own
 * language: the server built them when it sealed the message, because a worker
 * has no session and no way to know which language to say them in. Nothing here
 * is translated, and nothing here may be — this file is byte-compared by the
 * browser to decide whether to install a new worker, so a string that varied
 * per reader would put every client in a permanent install loop.
 *
 * A push with a body that will not parse still shows something. A silent push
 * is one some browsers punish by taking the permission away. */
self.addEventListener('push', (event) => {
    let said = {};
    try {
        said = event.data ? event.data.json() : {};
    } catch (error) {
        said = {};
    }
    const title = said.title || 'MovieBuff';
    event.waitUntil(self.registration.showNotification(title, {
        body: said.body || '',
        icon: CONFIG.notificationIcon,
        /* Its own id, so one notification never replaces another. Two things
         * that happened are two things that happened. */
        tag: said.tag || undefined,
        data: { url: said.url || CONFIG.notificationsUrl },
    }));
});

/* Tapping one goes where it is about, in the window that is already open.
 *
 * A second window on the same site is the commonest way an installed app ends
 * up with two of itself, so an existing one is found, focused and steered
 * rather than added to. */
self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const data = event.notification.data || {};
    const target = data.url || CONFIG.notificationsUrl;
    event.waitUntil((async () => {
        const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        for (const client of open) {
            if (new URL(client.url).origin !== self.location.origin) {
                continue;
            }
            if ('focus' in client) {
                await client.focus();
            }
            if ('navigate' in client) {
                await client.navigate(target).catch(() => undefined);
            }
            return;
        }
        if (self.clients.openWindow) {
            await self.clients.openWindow(target);
        }
    })());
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

async function cachedPage(request) {
    const pages = await caches.open(PAGE_CACHE);
    /* The session cookie moves on its own (a CSRF token is enough); matching on
     * it would throw away the page the reader is asking for. Emptying the cache
     * at every sign-in and sign-out is what keeps one session out of another. */
    const cached = await pages.match(request, { ignoreVary: true });
    if (cached) {
        return cached;
    }
    /* "/" sends a signed-in reader on to their feed, and a redirect is never
     * kept: without this the installed app, launched offline, could only ever
     * open on the offline page, and its "home page" link led back to it. */
    const url = new URL(request.url);
    const standIns = CONFIG.standIns[url.pathname] || [];
    for (const path of standIns) {
        const found = await pages.match(path, { ignoreVary: true });
        if (found) {
            return found;
        }
    }
    return undefined;
}

async function offlineResponse(request) {
    const cached = await cachedPage(request);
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

async function fromNetwork(event) {
    const request = event.request;
    const url = new URL(request.url);
    const preloaded = await event.preloadResponse;
    const response = preloaded || await fetch(request);
    if (isCacheablePage(url, response)) {
        const copy = response.clone();
        event.waitUntil(caches.open(PAGE_CACHE).then(async (cache) => {
            /* Taken out first so a page read again moves to the end, and the
             * trim takes the ones nobody has opened for longest. */
            await cache.delete(request, { ignoreVary: true });
            await cache.put(request, copy);
            await trimCache(cache, CONFIG.pageLimit);
        }));
    }
    return response;
}

async function handleNavigation(event) {
    const network = fromNetwork(event);
    /* A phone with bars but no internet does not fail a request, it hangs on
     * it. When a copy is kept, the reader gets it after a few seconds rather
     * than a blank screen; the network answer, if it comes, still refreshes it. */
    const cached = await cachedPage(event.request);
    if (!cached) {
        return network.catch(() => offlineResponse(event.request));
    }
    event.waitUntil(network.catch(() => undefined));
    const late = new Promise((resolve) => {
        setTimeout(() => resolve(cached), CONFIG.networkPatience);
    });
    return Promise.race([network.catch(() => cached), late]);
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

/* A query on a hashed name (the icon font's) changes nothing, so it is matched without one. */
async function cacheFirst(event, name, { limit = 0, ignoreSearch = false } = {}) {
    const cache = await caches.open(name);
    const cached = await cache.match(event.request, { ignoreSearch });
    if (cached) {
        return cached;
    }
    try {
        const response = await fetch(event.request);
        /* status 0 is an opaque cross-origin image: still worth keeping. */
        if (response && (response.ok || response.status === 0)) {
            const copy = response.clone();
            event.waitUntil(cache.put(event.request, copy).then(() => (
                limit ? trimCache(cache, limit) : undefined
            )));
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
        event.respondWith(HASHED_NAME.test(url.pathname)
            ? cacheFirst(event, STATIC_CACHE, { limit: CONFIG.staticLimit, ignoreSearch: true })
            : staleWhileRevalidate(request));
        return;
    }

    if (request.destination === 'image' && CONFIG.imageHosts.indexOf(url.hostname) !== -1) {
        event.respondWith(cacheFirst(event, IMAGE_CACHE, { limit: CONFIG.imageLimit }));
    }
});
