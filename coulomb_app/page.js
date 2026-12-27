// The page's side of the browser device (design C.L.7; /app/page.js, on
// accounts' pages when the server runs browser devices). The browser key
// (kdf.js derives it at sign-in) stays in the worker's memory; for
// reloads and new tabs within the browser session it's also kept in
// sessionStorage, wrapped by a non-extractable AES-GCM key that lives in
// IndexedDB (so sessionStorage alone doesn't give it away). Signing in with
// "Stay unlocked on this browser" keeps it in localStorage instead, the same
// way, until signing out: the next visit needs no password, and whoever can
// open this browser's profile can open the messages.
"use strict";
(() => {
  const STORE = "coulomb-browser-key";

  function idbKey(make) {  // the wrapping key: non-extractable, in IndexedDB
    return new Promise((done, fail) => {
      const open = indexedDB.open("coulomb-page", 1);
      open.onupgradeneeded = () => open.result.createObjectStore("keys");
      open.onerror = () => fail(open.error);
      open.onsuccess = async () => {
        const db = open.result;
        const get = db.transaction("keys").objectStore("keys").get("wrap");
        get.onerror = () => fail(get.error);
        get.onsuccess = async () => {
          if (get.result || !make) return done(get.result || null);
          const k = await crypto.subtle.generateKey({name: "AES-GCM", length: 256}, false, ["encrypt", "decrypt"]);
          const put = db.transaction("keys", "readwrite").objectStore("keys").put(k, "wrap");
          put.onsuccess = () => done(k);
          put.onerror = () => fail(put.error);
        };
      };
    });
  }

  const b64 = (u) => btoa(String.fromCharCode(...u));
  const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
  const hex = (u) => [...u].map((v) => v.toString(16).padStart(2, "0")).join("");

  async function keep(browserKey, stay) {  // (kdf.js, after deriving it; stay: past this browser session)
    const k = await idbKey(true);
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const ct = new Uint8Array(await crypto.subtle.encrypt({name: "AES-GCM", iv}, k, browserKey));
    unkeep();
    (stay ? localStorage : sessionStorage).setItem(STORE, b64(iv) + "." + b64(ct));
  }
  function unkeep() {
    sessionStorage.removeItem(STORE);
    try { localStorage.removeItem(STORE); } catch { /* (storage off) */ }
  }

  async function kept() {
    let v = sessionStorage.getItem(STORE);
    try { v = v || localStorage.getItem(STORE); } catch { /* (storage off) */ }
    if (!v) return null;
    const k = await idbKey(false);
    if (!k) return null;
    const [iv, ct] = v.split(".").map(unb64);
    try {
      return new Uint8Array(await crypto.subtle.decrypt({name: "AES-GCM", iv}, k, ct));
    } catch (e) {
      return null;
    }
  }

  // The device runs in one worker: a SharedWorker shared by the site's tabs; where browsers have
  // none (Chrome on Android), a worker in the one tab holding a Web Lock, which the other tabs
  // ask over a BroadcastChannel (so they don't take the lease from each other in turn).
  let worker = null, n = 0, bc = null, leader = false;
  const waiting = new Map();
  const tab = Math.random().toString(36).slice(2);
  const runs = () => !!(window.SharedWorker || window.Worker);
  function got(d) {  // an answer, or an event, from the device
    if (d.event) return document.dispatchEvent(new CustomEvent("coulomb-" + d.event, {detail: d.detail}));
    const w = waiting.get(d.id);
    if (w) { waiting.delete(d.id); clearTimeout(w[3]); d.error ? w[1](Object.assign(new Error(d.error), {kind: d.kind})) : w[0](d.ok); }
  }
  function own() {  // this page's worker runs the device
    worker = window.SharedWorker ? new SharedWorker("/app/page-worker.js", {name: "coulomb-browser-device"})
      : {port: new Worker("/app/page-worker.js")};
    worker.port.onmessage = (m) => {
      const d = m.data || {};
      if (typeof d.id === "string" && !d.id.startsWith(tab + ":")) return bc.postMessage(d);  // (another tab's)
      if (bc && d.event) bc.postMessage(d);  // (the other tabs see events too)
      got(d);
    };
    if (worker.port.start) worker.port.start();
    addEventListener("pagehide", () => worker.port.postMessage({method: "bye"}));
  }
  async function lead() {  // (this tab runs it now: the key it keeps, then what it was waiting on)
    leader = true;
    own();
    const csrf = document.querySelector("meta[name=csrf]");
    const key = await kept();
    if (csrf) {
      await call("hello", csrf.content).catch(() => {});
      if (key) await call("key", hex(key)).catch(() => {});
    }
    for (const [id, w] of waiting) {
      if (!w[4]) { w[4] = true; worker.port.postMessage({id, method: w[2][0], args: w[2][1]}); }
    }
  }
  function connect() {
    if (worker || bc || !runs()) return worker || bc;
    if (window.SharedWorker || !navigator.locks || !window.BroadcastChannel) { own(); return worker; }
    bc = new BroadcastChannel("coulomb-browser-device");
    bc.onmessage = (m) => {
      const d = m.data || {};
      if (d.ask) { if (leader) worker.port.postMessage({id: d.id, method: d.method, args: d.args}); }
      else if (d.event) { if (!leader) got(d); }
      else if (typeof d.id === "string" && d.id.startsWith(tab + ":")) got(d);
    };
    navigator.locks.request("coulomb-browser-device", () => { lead(); return new Promise(() => {}); });
    return bc;
  }
  function call(method, ...args) {
    if (!connect()) return Promise.reject(new Error("no workers here"));
    const id = worker && !bc ? ++n : `${tab}:${++n}`;
    return new Promise((ok, fail) => {
      const t = bc ? setTimeout(() => { waiting.delete(id); fail(new Error("the device didn't answer")); }, 120000) : 0;
      waiting.set(id, [ok, fail, [method, args], t, !!worker]);
      if (worker) worker.port.postMessage({id, method, args});
      else bc.postMessage({ask: true, id, method, args});
    });
  }

  // --- the message pages, drawn by the device ------------------------------------------------

  let routes = null;  // (/app/<these> and below are drawn here, once the device runs)
  const drawn = (path) => {  // (/app/<path>: one of those?)
    const p = path.slice(5).replace(/^\/+|\/+$/g, "");
    return routes.some((r) => p === r || p.startsWith(r + "/"));
  };
  const tz = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } })();

  // Images in messages, and a circle's pictures, are opened by the device: the server can't. What
  // it draws names them (data-media); they're filled in with blob: URLs, kept for the page.
  const MEDIA = /(<img\b[^>]*?)\ssrc=(['"]?)(\/app\/(?:chat-media|gallery\/sealed)\/[^'"\s>]+)\2/g;
  const local = (html) => html.replace(MEDIA, (_, head, q, src) => `${head} data-media=${q}${src}${q}`);
  const blobs = new Map();
  async function media(img) {
    const src = img.dataset.media;
    img.removeAttribute("data-media");
    let url = blobs.get(src);
    if (!url) {
      const got = await call("media", src).catch(() => null);
      if (!got) return;
      url = URL.createObjectURL(new Blob([unb64(got.data)], {type: got.type}));
      blobs.set(src, url);
    }
    img.src = url;
    const a = img.closest("a[href]");  // (a link to the image itself: the same)
    if (a && a.getAttribute("href") === src) a.href = url;
  }
  function fill() {
    for (const img of document.querySelectorAll("img[data-media]")) media(img);
  }

  function page(r, url) {  // a whole page: this one, its <main> from the device
    if (r.fragment != null) return {html: local(r.fragment), fragment: true, unread: r.unread, url};
    const root = document.documentElement.cloneNode(true);
    const main = document.createElement("main");
    main.innerHTML = local(r.main);
    if (r.wide) main.className = "wide";
    root.querySelector("main").replaceWith(main);
    root.querySelector("title").textContent = r.title + " · Coulomb";
    return {html: "<!doctype html>" + root.outerHTML, fragment: false, url};
  }

  async function form(body) {  // {field: value}, [[field, name, base64]]
    const fields = {}, files = [];
    for (const [k, v] of body instanceof FormData ? body.entries() : new URLSearchParams(body || "").entries()) {
      if (typeof v === "string") fields[k] = v;
      else if (v.size) files.push([k, v.name, b64(new Uint8Array(await v.arrayBuffer()))]);
    }
    return [fields, files];
  }

  // app.js asks this first: an answer from the device, or null (the server's)
  async function route(href, init, headers) {
    if (!routes) return null;
    const u = new URL(href, location.href);
    if (u.origin !== location.origin || !u.pathname.startsWith("/app/")) return null;
    try {
      if ((init && init.method || "GET").toUpperCase() === "POST") {
        const [fields, files] = await form(init.body);
        const went = await call("act", u.pathname.slice(5).replace(/^\/+|\/+$/g, ""), fields, files);
        if (!went) return null;
        const at = new URL(went.go, location.href);
        const r = await call("render", at.pathname + at.search, headers["X-Part"] || "", headers["X-From"] || "", tz);
        return r ? page(r, at.href) : {html: "", fragment: false, url: at.href, server: true};
      }
      if (!drawn(u.pathname)) return null;
      if (headers["X-Part"] && !(init && init.method)) await synced();  // (a live refresh: what's new first)
      const r = await call("render", u.pathname + u.search, headers["X-Part"] || "", headers["X-From"] || "", tz);
      return r ? page(r, u.href) : null;
    } catch (e) {
      console.warn("coulomb: the browser device:", e);
      return null;
    }
  }

  let last = 0;
  async function synced(now) {  // (at most every few seconds: a refresh asks, the worker's own round too)
    if (!now && Date.now() - last < 3000) return;
    last = Date.now();
    shown(await call("sync"));
  }
  function shown(r) {
    if (r && r.done) { routes = null; location.reload(); return; }  // (handed back: the server draws again)
    if (r && r.handback) routes = null;
    if (r && r.unread != null && window.coulombApp) coulombApp.badge(r.unread);
  }
  const active = () => !!routes;

  // --- notifications: Web Push wakes the device (sw.js) ------------------------------------------

  let vapid = null, reg = null;
  const canAsk = () => vapid && reg && window.Notification && Notification.permission === "default";

  async function subscribe() {
    const sub = await reg.pushManager.getSubscription() ||
      await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: unb64url(vapid)});
    await call("notify", sub.endpoint);
  }
  const unb64url = (s) => unb64(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4));

  function offer() {  // (the chat part's button: shown where it can do something)
    for (const b of document.querySelectorAll("[data-notify]")) b.hidden = !canAsk();
  }

  async function notifications() {
    if (!("serviceWorker" in navigator) || !window.PushManager) return;
    reg = await navigator.serviceWorker.register("/app/sw.js", {scope: "/app/"});
    navigator.serviceWorker.addEventListener("message", async (e) => {
      if (e.data && e.data.event === "notice" && e.ports[0]) {  // (drawn here, from what the device reads)
        const got = routes ? await call("notice").catch(() => null) : null;
        e.ports[0].postMessage(got && {title: String(got.title), body: String(got.body), url: String(got.url)});
        return;
      }
      if (!e.data || e.data.event !== "woken") return;
      await synced(true);
      if (window.coulombApp) coulombApp.refresh();
    });
    vapid = await call("vapid");
    if (vapid && window.Notification && Notification.permission === "granted") await subscribe();
    offer();
    document.addEventListener("click", async (e) => {
      const b = e.target.closest && e.target.closest("[data-notify]");
      if (!b || !canAsk()) return;
      if (await Notification.requestPermission() === "granted") await subscribe();
      offer();
    });
  }

  async function start() {
    const csrf = document.querySelector("meta[name=csrf]");
    if (!csrf || !runs()) return;
    const key = await kept();
    let st = await call("hello", csrf.content);
    if (!st.key && !key) {  // (signed in before this browser session: the next sign-in brings it)
      for (const el of document.querySelectorAll("[data-device-key]")) el.hidden = false;
      for (const el of document.querySelectorAll("[data-device]")) el.hidden = true;
      return;
    }
    if (!st.key) await call("key", hex(key));
    const first = await call("sync");
    last = Date.now();
    routes = first.handback ? null : st.routes;
    shown(first);
    document.addEventListener("coulomb-synced", (e) => {
      shown(e.detail);
      if (e.detail && (e.detail.files || e.detail.blocks) && window.coulombApp) coulombApp.refresh();
    });
    new MutationObserver(() => { fill(); offer(); }).observe(document.body, {childList: true, subtree: true});
    notifications().catch((e) => console.warn("coulomb: notifications:", e));
    if (location.pathname.startsWith("/app/") && drawn(location.pathname) && window.coulombApp) coulombApp.redraw();
  }

  window.coulombPage = {keep, kept, call, route, active,
                        forget: () => { unkeep(); return call("forget"); }};
  // signing out forgets the key here too (kept or not)
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (f && f.action && new URL(f.action, location.href).pathname === "/app/logout") {
      unkeep();
      if (worker) call("forget").catch(() => {});
    }
  }, true);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
