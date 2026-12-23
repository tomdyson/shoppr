const CACHE_NAME = 'shoppr-v3';

// How long to wait for the network before using a cached copy
const NETWORK_TIMEOUT_MS = 3000;

const STATIC_ASSETS = [
    '/',
    '/dist/output.css',
    '/manifest.json',
    '/paris-figure.jpg',
    '/paris-figure-down.jpg',
    // Must match the script tag in index.html: without Vue the page is blank
    'https://cdn.jsdelivr.net/npm/vue@2/dist/vue.min.js'
];

// Install event - cache static assets
self.addEventListener('install', event => {
    event.waitUntil(
        caches.open(CACHE_NAME)
            .then(cache => cache.addAll(STATIC_ASSETS))
            .then(() => self.skipWaiting())
    );
});

// Activate event - clean up old caches
self.addEventListener('activate', event => {
    event.waitUntil(
        caches.keys()
            .then(keys => Promise.all(
                keys.filter(key => key !== CACHE_NAME)
                    .map(key => caches.delete(key))
            ))
            .then(() => self.clients.claim())
    );
});

// Fetch event - network first, fallback to cache
self.addEventListener('fetch', event => {
    // Skip non-GET requests
    if (event.request.method !== 'GET') return;

    // Skip API requests - always go to network. index.html keeps its own saved
    // copy of each list for use without signal.
    if (new URL(event.request.url).pathname.startsWith('/api/')) return;

    event.respondWith(networkFirst(event));
});

async function networkFirst(event) {
    const { request } = event;
    const cached = await caches.match(request) ||
        // Every list URL serves the same page
        (request.mode === 'navigate' ? await caches.match('/') : undefined);

    const network = fetch(request).then(async response => {
        if (response.ok) {
            const cache = await caches.open(CACHE_NAME);
            await cache.put(request, response.clone());
        }
        // Mid-deploy the proxy answers with an error page
        return response.status >= 500 && cached ? cached : response;
    });

    // Let a slow response finish updating the cache after we've answered
    event.waitUntil(network.catch(() => {}));

    if (!cached) {
        return network.catch(() => new Response('Offline', {
            status: 503,
            statusText: 'Service Unavailable'
        }));
    }

    const fallback = network.catch(() => cached);
    // A list's PDF changes and can be slow to generate, so never hurry it
    if (new URL(request.url).pathname.endsWith('.pdf')) return fallback;

    // On a weak signal requests can hang rather than fail
    return Promise.race([
        fallback,
        new Promise(resolve => setTimeout(() => resolve(cached), NETWORK_TIMEOUT_MS))
    ]);
}
