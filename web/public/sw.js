/* NoteDawg service worker. Bump VERSION to invalidate the app shell cache. */
const VERSION = "v1";
const CACHE = "notedawg-" + VERSION;
const SHELL = ["/", "/index.html", "/manifest.webmanifest"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)))
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);

  /* API traffic is never cached: let it go straight to the network. */
  if (url.pathname.startsWith("/api/")) return;

  /* Navigations: network first, cached shell when offline. */
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res.ok) {
            const copy = res.clone();
            caches.open(CACHE).then((cache) => cache.put("/index.html", copy));
          }
          return res;
        })
        .catch(() =>
          caches
            .match("/index.html")
            .then((hit) => hit || new Response("Offline", { status: 503 }))
        )
    );
    return;
  }

  /* Same-origin static assets (vite hashes them): cache first, then runtime cache. */
  if (req.method === "GET" && url.origin === self.location.origin) {
    event.respondWith(
      caches.match(req).then(
        (hit) =>
          hit ||
          fetch(req).then((res) => {
            if (res.ok) {
              const copy = res.clone();
              caches.open(CACHE).then((cache) => cache.put(req, copy));
            }
            return res;
          })
      )
    );
  }
});
