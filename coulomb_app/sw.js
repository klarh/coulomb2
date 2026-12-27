// The web front end's service worker (/app/sw.js, scope /app/), on every
// server: it makes the front end installable (coulomb_app.pwa).
// - Files whose URL carries their content's hash (?v=) come from its cache
//   once fetched; a new version replaces the old one there.
// - Pages always come from the server, never a cache: they hold an
//   account's posts and messages. With no network, the offline page shows.
// - Where browsers run the account's device (design C.L.7), a Web Push
//   wake-up carries nothing: an open page's device syncs and reads its
//   inbox; with none in view, a notification shows what that device draws
//   (as the chat settings say: who, what, or only that something came),
//   never anything from the server. With no page open: only that something came.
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

// A push: open pages look for what's new; with none in view, a notification. For an account
// this server holds, it says what came (GET /app/notify/what: web_notify); else only that
// something did.
async function what() {
  try {
    // (not waited on long: a gate in front that holds it mustn't keep the notification back)
    const r = await fetch("/app/notify/what", {credentials: "same-origin", cache: "no-store",
                                               signal: AbortSignal.timeout(4000)});
    if (r.ok && (r.headers.get("Content-Type") || "").startsWith("application/json")) return await r.json();
  } catch { /* (offline, or signed out) */ }
  return {};
}

// (where the browser runs the device: what an open page's device draws, the first to answer)
function fromPages(open) {
  return new Promise((done) => {
    let left = open.length;
    const t = setTimeout(() => done(null), 10000);
    if (!left) { clearTimeout(t); return done(null); }
    for (const c of open) {
      const ch = new MessageChannel();
      ch.port1.onmessage = (m) => {
        const d = m.data;
        if (d && typeof d.title === "string") { clearTimeout(t); done(d); }
        else if (--left === 0) { clearTimeout(t); done(null); }
      };
      c.postMessage({event: "notice"}, [ch.port2]);
    }
  });
}

self.addEventListener("push", (e) => e.waitUntil((async () => {
  const open = await clients.matchAll({type: "window", includeUncontrolled: true});
  for (const c of open) c.postMessage({event: "woken"});
  let w = await what();
  if (!w.title && open.length) w = (await fromPages(open)) || w;
  if (!w.test && open.some((c) => c.visibilityState === "visible")) return;
  // (one at a time, and a new one shown anew: some desktops update one with the same tag
  // in place without showing it, renotify or not)
  for (const n of await registration.getNotifications({tag: "coulomb-new"})) n.close();
  await registration.showNotification(w.title || "Coulomb", {
    body: w.body || "New message", tag: "coulomb-new", icon: "/app/icon-192.png",
    data: {url: typeof w.url === "string" && w.url.startsWith("/app/") ? w.url : "/app/messages"}});
})()));

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || "/app/messages";
  e.waitUntil((async () => {
    const open = await clients.matchAll({type: "window"});
    const c = open.find((w) => new URL(w.url).pathname.startsWith("/app/"));
    if (!c) return clients.openWindow(url);
    await c.focus();
    if (c.navigate) await c.navigate(url);
  })());
});
