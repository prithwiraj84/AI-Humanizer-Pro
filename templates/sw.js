// AI Humanizer service worker: lets the site install as an app and shows an offline page.
// It caches only the app's own files (styles, script, icons, the offline page): never pages with your
// account on them, never your text, never API calls.
{% set shell = [url_for('engage.offline'), asset('css/main.css'), asset('js/app.js'), asset('img/favicon.svg'),
                asset('img/icon-192.png'), asset('img/icon-512.png'), asset('img/icon-maskable-192.png')] %}
const SHELL = {{ shell | tojson }};
// A new cache whenever a file changes (the URLs carry content hashes)
const CACHE = 'humanizer-' + [...SHELL.join('|')].reduce((h, c) => (h * 31 + c.charCodeAt(0)) | 0, 7).toString(36).replace('-', 'n');
const OFFLINE = SHELL[0];

// Each file on its own: one that fails to load (a proxy hiccup) must not stop the worker installing, or the
// browser would not offer to install the app
self.addEventListener('install', (event) => {
    event.waitUntil(caches.open(CACHE)
        .then(cache => Promise.allSettled(SHELL.map(url => cache.add(new Request(url, { cache: 'reload' })))))
        .then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
    event.waitUntil(caches.keys()
        .then(keys => Promise.all(keys.filter(k => k.startsWith('humanizer-') && k !== CACHE).map(k => caches.delete(k))))
        .then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
    const request = event.request;
    if (request.method !== 'GET') return;
    const url = new URL(request.url);
    if (url.origin !== location.origin) return;

    // Pages: always from the network; the offline page when there is none
    if (request.mode === 'navigate') {
        event.respondWith(fetch(request).catch(() => caches.match(OFFLINE)));
        return;
    }
    // Versioned static files: from the cache when there, else the network (and kept for next time)
    if (url.pathname.startsWith('/static/')) {
        event.respondWith(caches.match(request).then(hit => hit || fetch(request).then(response => {
            if (response.ok && url.searchParams.has('v')) {
                const copy = response.clone();
                caches.open(CACHE).then(cache => cache.put(request, copy));
            }
            return response;
        })));
    }
});

// A click on a "your rewrite is ready" notification brings the editor back
self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    event.waitUntil(self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(list => {
        const tab = list.find(c => new URL(c.url).pathname.startsWith('/editor'));
        return tab ? tab.focus() : self.clients.openWindow('/editor');
    }));
});
