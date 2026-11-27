const CACHE_NAME = 'azimut-v2';

self.addEventListener('install', () => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    // Purge tout ancien cache PWA éventuel pour garantir zéro donnée résiduelle
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(keys.map((key) => caches.delete(key))))
            .then(() => clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    const url = new URL(event.request.url);

    // 1. Ne jamais intercepter les requêtes hors origine (Supabase, Storage, Render, CDN)
    if (url.origin !== self.location.origin) {
        return;
    }

    // 2. Ignorer toutes les requêtes non-GET (POST, PUT, DELETE...)
    if (event.request.method !== 'GET') {
        return;
    }

    // 3. Passer directement au réseau sans mise en cache de pages dynamiques
    event.respondWith(fetch(event.request));
});