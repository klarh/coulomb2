// The static app's page side (design C.L.8). The files are on a static
// host, in a folder (window.coulombBase, ending in /); the pages are drawn
// by this browser's device in a worker (static_worker.js). Requests under
// the folder are answered by it, as a server would answer /app/...: app.js
// fetches pages, sends forms and long-polls events as it does anywhere.
// Images in pages are opened by the device too (blob: URLs).
"use strict";
(() => {
  const A = window.coulombBase || "/";
  const ASSETS = new Set(["index.html", "404.html", "app.js", "emoji.js", "emoji.json", "style.css", "static.js",
                          "worker.js", ".nojekyll", "version.json", "sw.js"]);
  const tz = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch { return ""; } })();
  const b64 = (u) => { let s = ""; for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode(...u.subarray(i, i + 0x8000)); return btoa(s); };
  const unb64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // --- the device --------------------------------------------------------------------------

  let worker = null, n = 0, wake = null;
  const waiting = new Map();
  function connect() {
    if (worker) return worker;
    worker = window.SharedWorker ? new SharedWorker(A + "worker.js", {name: "coulomb-device"})
      : {port: new Worker(A + "worker.js")};
    worker.port.onmessage = (m) => {
      const d = m.data || {};
      if (d.event === "reload") { location.reload(); return; }  // (another tab reloaded the app)
      if (d.event) { if (wake) wake(); return; }
      if (d.step) { stepShown(d.step); return; }
      if (waiting.has(d.id)) stepShown(null);
      const w = waiting.get(d.id);
      if (w) { waiting.delete(d.id); "error" in d ? w[1](new Error(d.error)) : w[0](d.ok); }
    };
    if (worker.port.start) worker.port.start();
    addEventListener("pagehide", () => worker.port.postMessage({method: "bye"}));
    return worker;
  }
  // What a long request is doing (the device says, as it goes: Start, an update), until it's done.
  function stepShown(step) {
    let el = document.querySelector(".steps");
    if (!step) { if (el) el.remove(); return; }
    if (!el) {
      el = document.createElement("div");
      el.className = "steps";
      el.setAttribute("role", "status");
      el.append(document.createElement("span"), document.createElement("progress"));
      document.body.append(el);
    }
    el.firstChild.textContent = step.text + "…";
    const bar = el.lastChild;
    if (step.total) { bar.max = step.total; bar.value = step.done; } else bar.removeAttribute("value");
  }

  function call(method, ...args) {
    connect();
    const id = ++n;
    return new Promise((ok, fail) => {
      waiting.set(id, [ok, fail]);
      worker.port.postMessage({id, method, args});
    });
  }

  // --- requests under the folder: the device's --------------------------------------------

  const toApp = (u) => "/app/" + u.pathname.slice(A.length) + u.search;
  const toPage = (p) => new URL(A + p.slice("/app/".length), location.href).href;
  const asset = (u) => {  // (the folder's own files: its manifests and icons too, pwa.APPS)
    const name = u.pathname.slice(A.length);
    return ASSETS.has(name) || name.endsWith(".zip") || /^[\w-]+\.(?:png|webmanifest)$/.test(name);
  };
  const mine = (u) => u.origin === location.origin && u.pathname.startsWith(A) && !asset(u);

  // (links and forms to our folder; images and links to them, opened by the device: data-app-*)
  const MEDIA = /^\/app\/(?:chat-media|gallery\/(?:media|sealed))\//;  // (what the device opens, as blobs)
  function rewrite(html) {
    return html
      .replace(/(<img\b[^>]*?)\ssrc=(['"]?)(\/app\/[^'"\s>]+)\2/g, "$1 data-app-src=$2$3$2")
      .replace(/(<a\b[^>]*?)\shref=(['"]?)(\/app\/(?:chat-|gallery\/)?media\/[^'"\s>]+|\/app\/gallery\/sealed\/[^'"\s>]+)\2/g,
               "$1 data-app-href=$2$3$2")
      .replace(/(\s(?:href|action|formaction)=)(['"]?)\/app\//g, `$1$2${A}`);
  }

  async function ask(method, path, body, headers) {
    const r = await call("handle", method, path, body, JSON.stringify(headers));
    return {...r, path};
  }

  async function answer(method, path, body, headers) {
    let r = await ask(method, path, body, headers);
    for (let hops = 0; (r.status === 302 || r.status === 303) && hops < 5; hops++) {
      const {"content-type": _, ...rest} = headers;  // (after a form: the page it went to, asked for as before)
      r = await ask("GET", r.headers.Location, "", rest);
    }
    const type = r.headers["Content-Type"] || "";
    const bytes = unb64(r.body);
    const out = type.startsWith("text/html") ? rewrite(new TextDecoder().decode(bytes)) : bytes;
    const res = new Response(out, {status: r.status, headers: r.headers});
    Object.defineProperty(res, "url", {value: toPage(r.path)});
    return res;
  }

  async function events(path, headers) {  // (a long poll, here: asked again until something's new)
    const q = new URL(path, location.href).searchParams;
    const seen = q.has("chat") ? {chat: q.get("chat"), posts: q.get("posts")} : null;
    const until = Date.now() + (q.get("c") === "devices" ? 5000 : 25000);
    for (;;) {
      const r = await ask("GET", path, "", headers);
      const got = JSON.parse(new TextDecoder().decode(unb64(r.body)));
      if (!seen || String(got.chat) !== seen.chat || String(got.posts) !== seen.posts || got.devices ||
          Date.now() >= until) {
        return new Response(JSON.stringify(got), {headers: {"Content-Type": "application/json"}});
      }
      await Promise.race([sleep(2000), new Promise((r) => { wake = r; })]);
    }
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const req = input instanceof Request ? input : null;
    const u = new URL(req ? req.url : String(input), location.href);
    if (!mine(u)) return realFetch(input, init);
    const method = (init.method || (req && req.method) || "GET").toUpperCase();
    const headers = {"x-tz": tz};
    new Headers(init.headers || (req && req.headers) || {}).forEach((v, k) => { headers[k] = v; });
    let body = "";
    if (init.body != null) {
      const r = new Request(location.href, {method: "POST", body: init.body});
      headers["content-type"] = r.headers.get("content-type") || "";
      body = b64(new Uint8Array(await r.arrayBuffer()));
    }
    const path = toApp(u);
    if (path.startsWith("/app/events")) return events(path, headers);
    return answer(method, path, body, headers);
  };

  // images (and links to them) in pages: blob: URLs, kept for the page
  const blobs = new Map();
  async function blob(path) {
    if (!blobs.has(path)) {
      blobs.set(path, ask("GET", path, "", {"x-tz": tz}).then((r) => r.status !== 200 ? null :
        URL.createObjectURL(new Blob([unb64(r.body)], {type: r.headers["Content-Type"]}))));
    }
    return blobs.get(path);
  }
  async function fill() {
    for (const el of document.querySelectorAll("[data-app-src],[data-app-href]")) {
      const src = el.dataset.appSrc, href = el.dataset.appHref;
      el.removeAttribute("data-app-src");
      el.removeAttribute("data-app-href");
      const url = await blob(src || href);
      if (url && src) el.src = url;
      if (url && href) { el.href = url; el.target = "_blank"; }
    }
  }

  // --- reloading the app (a [data-reload-app] button) -------------------------------------
  // Its own files fetched anew past every cache (the bundle aside: its name says its content),
  // the service worker's copies dropped, and the device, once what it's doing is done, closed:
  // every tab of it reloads onto the new files. The keys and data stay as they are.
  async function reloadApp() {
    try {
      const m = await (await realFetch(A + "version.json", {cache: "no-store"})).json();
      const names = [...(m.files || []), "index.html", "404.html"].filter((f) => !/^coulomb-.*\.zip$/.test(f));
      await Promise.all(names.map((f) => realFetch(A + f, {cache: "reload"}).catch(() => null)));
    } catch { /* (offline, or not a copy that says: the reload alone) */ }
    try { await caches.delete("coulomb-static"); } catch { /* (none) */ }
    try {
      const reg = navigator.serviceWorker && await navigator.serviceWorker.getRegistration(A);
      if (reg) await reg.update();
    } catch { /* (kept) */ }
    try { await Promise.race([call("close"), sleep(10000)]); } catch { /* (gone already) */ }
    location.reload();
  }
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest && ev.target.closest("[data-reload-app]");
    if (!b || b.disabled) return;
    b.disabled = true;
    b.textContent = "Reloading…";
    reloadApp();
  });
  const reloadButton = "<p><button type=button data-reload-app>Reload the app</button></p>";
  window.coulombStatic = {reloadApp};  // (app.js: a newer copy on the site, taken when no one's busy)

  // --- starting ---------------------------------------------------------------------------

  async function start() {
    new MutationObserver(fill).observe(document.body, {childList: true, subtree: true});
    const main = document.querySelector("main");
    try {
      const at = new URL(location.href);
      const r = await ask("GET", mine(at) ? toApp(at) : "/app/", "", {"x-tz": tz});
      if (!(r.headers["Content-Type"] || "").startsWith("text/html") && r.status === 200) {
        history.replaceState(null, "", A);  // (an image's address: the app instead)
      }
    } catch (e) {
      main.innerHTML = "<p class=err></p>" + reloadButton;  // (a device that won't start: new files may help)
      main.firstChild.textContent = e.message || String(e);
      return;
    }
    while (!window.coulombApp) await sleep(20);
    coulombApp.redraw();
  }
  connect();
  // (installable: its manifest comes with each page, app.js; this keeps the files for when GitHub isn't there)
  if ("serviceWorker" in navigator) navigator.serviceWorker.register(A + "sw.js", {scope: A}).catch(() => {});
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
