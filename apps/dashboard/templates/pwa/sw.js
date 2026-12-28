{% load static %}/*
 * Eagle service worker: makes the dashboard installable and keeps the app shell
 * available offline.
 *
 * Rules:
 *   - Pages (navigations) always come from the network. Signed-in pages are never
 *     cached; without a connection the offline page is shown instead.
 *   - API calls (/api/, /dashboard/api/) and the admin are never cached: they hold
 *     live, private invoice data.
 *   - Static files (CSS, JS, fonts, icons) are served from the cache and refreshed
 *     in the background.
 *
 * Served by Django at /sw.js so its scope covers the whole site. A new deploy changes
 * the static URLs below, which changes this file, so browsers install the new version.
 */
const VERSION = "{{ version }}";
const SHELL = "eagle-shell-" + VERSION;
const STATIC = "eagle-static-" + VERSION;
const OFFLINE_URL = "/offline/";
const PRECACHE = [
  OFFLINE_URL,
  "{% static 'dashboard/css/dashboard.css' %}",
  "{% static 'dashboard/js/theme.js' %}",
  "{% static 'dashboard/js/pwa.js' %}",
  "{% static 'dashboard/icons/icon-192.png' %}",
  "{% static 'dashboard/icons/icon.svg' %}",
];
const NEVER_CACHE = [/^\/api\//, /^\/dashboard\/api\//, /^\/admin\//, /^\/healthz\//];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(SHELL).then((c) => c.addAll(PRECACHE)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k.startsWith("eagle-") && k !== SHELL && k !== STATIC).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (NEVER_CACHE.some((re) => re.test(url.pathname))) return;

  if (req.mode === "navigate") {
    event.respondWith(fetch(req).catch(() => caches.match(OFFLINE_URL)));
    return;
  }

  if (url.pathname.startsWith("{{ static_prefix }}")) {
    event.respondWith(
      caches.open(STATIC).then(async (cache) => {
        const hit = (await cache.match(req)) || (await caches.match(req));
        const fresh = fetch(req).then((res) => {
          if (res.ok) cache.put(req, res.clone());
          return res;
        }).catch(() => hit);
        return hit || fresh;
      })
    );
  }
});
