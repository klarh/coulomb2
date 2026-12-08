// The service worker of the web front end's pages, where browsers run the
// account's device (design C.L.7; /app/sw.js, scope /app/). A Web Push
// wake-up carries nothing: an open page's device syncs and reads its inbox;
// with none in view, a notification says only that something came.
"use strict";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(clients.claim()));

self.addEventListener("push", (e) => e.waitUntil((async () => {
  const open = await clients.matchAll({type: "window", includeUncontrolled: true});
  for (const c of open) c.postMessage({event: "woken"});
  if (!open.some((c) => c.visibilityState === "visible")) {
    await registration.showNotification("Coulomb", {body: "New message", tag: "coulomb-new"});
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
