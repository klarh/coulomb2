// The web front end's service worker (/app/sw.js, scope /app/), on every
// server: it makes the front end installable (coulomb_app.pwa).
// - Files whose URL carries their content's hash (?v=) come from its cache
//   once fetched; a new version replaces the old one there.
// - Pages always come from the server, never a cache: they hold an
//   account's posts and messages. With no network, the offline page shows.
// - Where browsers run the account's device (design C.L.7), a Web Push
//   wake-up carries nothing: an open page's device syncs and reads its
//   inbox; with none in view, a notification says only that something came.
// The server puts PRECACHE first: the offline page and what it loads.
"use strict";
const CACHE = "coulomb-assets";

self.addEventListener("install", (e) => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(PRECACHE)));
});
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
  await clients.claim();
})()));

async function hashed(req, url) {
  const cache = await caches.open(CACHE);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) {
    await cache.put(req, res.clone());
    for (const k of await cache.keys()) {  // (the versions before this one)
      const u = new URL(k.url);
      if (u.pathname === url.pathname && u.search !== url.search) await cache.delete(k);
    }
  }
  return res;
}

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin || !url.pathname.startsWith("/app/")) return;
  if (req.mode === "navigate") {
    e.respondWith(fetch(req).catch(async () => (await caches.match(PRECACHE[0])) || Response.error()));
  } else if (url.searchParams.has("v")) {
    e.respondWith(hashed(req, url));
  }
});

self.addEventListener("push", (e) => e.waitUntil((async () => {
  const open = await clients.matchAll({type: "window", includeUncontrolled: true});
  for (const c of open) c.postMessage({event: "woken"});
  if (!open.some((c) => c.visibilityState === "visible")) {
    await registration.showNotification("Coulomb", {body: "New message", tag: "coulomb-new", icon: "/app/icon-192.png"});
  }
})()));

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  e.waitUntil((async () => {
    const open = await clients.matchAll({type: "window"});
    const c = open.find((w) => new URL(w.url).pathname.startsWith("/app/"));
    if (!c) return clients.openWindow("/app/messages");
    await c.focus();
    if (c.navigate) await c.navigate("/app/messages");
  })());
});
