// Gulf Coast Deals Offline Service Worker (gcd-pwa-v1)
const CACHE_NAME = "gcd-pwa-v1";
const CORE_ASSETS = ["./", "./index.html", "./manifest.json", "./summary.json"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(CORE_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

async function notifyOfflineCache() {
  try {
    const allClients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const c of allClients) {
      c.postMessage({ type: "GCD_OFFLINE_CACHE", cache: CACHE_NAME });
    }
  } catch (e) {}
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (!req || req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  const isCore =
    req.mode === "navigate" ||
    url.pathname.endsWith("/") ||
    /\/(index\.html|summary\.json|manifest\.json|icon[^/]*\.(?:png|svg|ico))$/i.test(url.pathname);
  if (!isCore) return;

  event.respondWith(
    fetch(req)
      .then((networkResp) => {
        if (networkResp && networkResp.ok) {
          const copy = networkResp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return networkResp;
      })
      .catch(async () => {
        const cache = await caches.open(CACHE_NAME);
        const cached = (await cache.match(req)) || (req.mode === "navigate" ? await cache.match("./index.html") : null);
        if (cached) {
          notifyOfflineCache();
          const headers = new Headers(cached.headers);
          headers.set("X-GCD-Offline-Cache", "1");
          return new Response(cached.body, {
            status: cached.status,
            statusText: cached.statusText,
            headers,
          });
        }
        return new Response("Offline — no cached copy available yet.", { status: 503, headers: { "Content-Type": "text/plain" } });
      })
  );
});
