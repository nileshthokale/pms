const SHELL_CACHE = 'pms-owner-shell-v1';
const OWNER_API_CACHE = 'pms-owner-api-v1';

const SHELL_ASSETS = [
  '/',
  '/index.html',
  '/manifest.webmanifest',
  '/icons/icon.svg',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/apple-touch-icon.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => undefined)
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== SHELL_CACHE && key !== OWNER_API_CACHE)
          .map((key) => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'CLEAR_OWNER_CACHE') {
    event.waitUntil(caches.delete(OWNER_API_CACHE));
  }
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // Never intercept non-GET requests (POST /owner/connect, /owner/logout, etc.)
  if (request.method !== 'GET') {
    return;
  }

  // Network-first for /owner/* API routes (same-origin or cross-origin API_BASE)
  if (url.pathname.startsWith('/owner/')) {
    event.respondWith(
      fetch(request)
        .then(async (response) => {
          // On 401/403 (revoked/expired), clear cached API data and return live auth error
          if (response.status === 401 || response.status === 403) {
            await caches.delete(OWNER_API_CACHE);
            return response;
          }
          // Only cache successful read responses (never cache /owner/status auth state)
          if (response.ok && !url.pathname.startsWith('/owner/status')) {
            const cache = await caches.open(OWNER_API_CACHE);
            cache.put(request, response.clone()).catch(() => undefined);
          }
          return response;
        })
        .catch(async () => {
          const cached = await caches.match(request);
          if (cached) {
            return cached;
          }
          return new Response(
            JSON.stringify({ detail: 'Offline and no cached data available' }),
            {
              status: 503,
              statusText: 'Service Unavailable',
              headers: { 'Content-Type': 'application/json' },
            }
          );
        })
    );
    return;
  }

  // Only handle same-origin GET requests for static shell
  if (url.origin !== self.location.origin) {
    return;
  }

  // App navigation fallback for SPA
  if (request.mode === 'navigate') {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone();
            caches.open(SHELL_CACHE).then((c) => c.put('/index.html', copy)).catch(() => undefined);
          }
          return response;
        })
        .catch(async () => (await caches.match('/index.html')) || Response.error())
    );
    return;
  }

  // Static shell: cache-first, update in background
  event.respondWith(
    caches.match(request).then((cached) => {
      const networkFetch = fetch(request)
        .then((response) => {
          if (response.ok) {
            const copy = response.clone();
            caches.open(SHELL_CACHE).then((c) => c.put(request, copy)).catch(() => undefined);
          }
          return response;
        })
        .catch(() => cached);
      return cached || networkFetch;
    })
  );
});
