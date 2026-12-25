// The app with no server's service worker (sw.js beside its files, scope: its folder): it
// makes the app installable. Its own files come from the network when there is one, kept
// here for when there isn't (any address in the folder: its index.html, which draws the page,
// static.js). Python (Pyodide) comes from its CDN through the browser's own cache, not this.
// Nothing else (the account's data, other addresses) is kept here.
"use strict";
const CACHE = "coulomb-static";
const HERE = new URL("./", self.location.href).href;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(clients.claim()));

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET" || !req.url.startsWith(HERE)) return;
  const name = req.url.slice(HERE.length).split(/[?#]/)[0];
  const navigate = req.mode === "navigate";
  if (!navigate && name.includes("/")) return;  // (not one of the app's own files)
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const key = navigate ? HERE + "index.html" : HERE + name;  // (any address: the app, which draws it)
    try {
      const res = await fetch(req);
      if (res.ok && !navigate) await cache.put(key, res.clone());
      else if (navigate && name === "") await cache.put(key, res.clone());
      return res;
    } catch (err) {
      const hit = await cache.match(key);
      if (hit) return hit;
      throw err;
    }
  })());
});
