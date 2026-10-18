/* rain service worker: fresh loads first, cached copy only when offline. */
var CACHE = 'rain-v4';
var SHELL = [
  '/static/app.css?v=3',
  '/static/app.js?v=3',
  '/static/icon.svg',
  '/static/fonts/biorhyme-700.woff2',
  '/static/fonts/cabin-400.woff2',
  '/static/fonts/cabin-600.woff2'
];

self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open(CACHE).then(function (cache) {
      // A missing font must not fail the whole install.
      return Promise.all(SHELL.map(function (url) {
        return cache.add(url).catch(function () {});
      }));
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (event) {
  event.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.map(function (k) {
        return k === CACHE ? null : caches.delete(k);
      }));
    }).then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (event) {
  var req = event.request;
  if (req.method !== 'GET') return;

  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/api/') === 0 || url.pathname === '/login') return;

  // Static assets are immutable and versioned: cache first.
  if (url.pathname.indexOf('/static/') === 0) {
    event.respondWith(
      caches.match(req).then(function (hit) {
        return hit || fetch(req).then(function (res) {
          if (res && res.status === 200) {
            var copy = res.clone();
            caches.open(CACHE).then(function (c) { c.put(req, copy); });
          }
          return res;
        });
      })
    );
    return;
  }

  // The feed itself: network first, so read/hidden state is never stale. The
  // cached copy is only a fallback for when the server is unreachable — serving
  // it eagerly used to resurrect removed sources from the previous day's page.
  if (req.mode === 'navigate') {
    event.respondWith(
      caches.open(CACHE).then(function (cache) {
        return fetch(req).then(function (res) {
          // Never cache a response that came back through the login redirect,
          // or a logged-out visitor would poison the feed cache.
          if (res && res.status === 200 && res.type === 'basic' && !res.redirected) {
            cache.put(req, res.clone());
          } else if (res && res.redirected) {
            cache.delete(req);
          }
          return res;
        }).catch(function () {
          return cache.match(req).then(function (hit) {
            return hit || Response.error();
          });
        });
      })
    );
  }
});
