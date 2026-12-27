// The static app's device (design C.L.8): Pyodide and our Python in a
// SharedWorker shared by the app's tabs (a plain worker where there's none,
// one tab at a time, by a lock), answering the pages: {id, method, args} in,
// {id, ok} or {id, error} out. Every CONFIG.every seconds it does its
// background work (fetch what's new, publish what's pending).
// CONFIG (where Pyodide and our Python are) comes first.
"use strict";

const ports = new Set();
let py = null;
self.coulombStep = (s) => {  // (what a long request is doing, from the Python: to every page)
  const step = JSON.parse(s);
  for (const p of ports) p.postMessage({step});
};
const held = new Promise((done) => {  // (one device: never two workers on the same storage)
  if (!self.navigator || !navigator.locks) return done(true);
  navigator.locks.request("coulomb-device", {ifAvailable: true}, (lock) => {
    done(!!lock);
    return lock ? new Promise(() => {}) : null;  // (kept while this worker lives)
  });
});
const ready = (async () => {
  if (!await held) throw new Error("Coulomb is open in another tab.");
  const p = await loadPinnedPyodide();
  await p.loadPackage(["sqlite3", "hashlib", "pynacl", "cryptography"]);
  const zip = await (await fetch(CONFIG.bundle)).arrayBuffer();
  p.unpackArchive(zip, "zip", {extractDir: "/lib/coulomb-web"});
  p.runPython("import sys; sys.path.insert(0, '/lib/coulomb-web')");
  py = p.pyimport("coulomb_app.static_worker");
  await py.start(JSON.stringify(CONFIG.apps || null), new URL(".", self.location.href).href, CONFIG.bundle);
})();

let queue = Promise.resolve();  // (one call at a time: the device isn't shared between calls)
function call(method, args) {
  const run = queue.then(async () => {
    await ready;
    return JSON.parse(await py[method](...(args || [])));
  });
  queue = run.catch(() => {});
  return run;
}

setInterval(() => {
  if (py) call("tick").then((r) => {
    if (r.synced || r.wrote) for (const p of ports) p.postMessage({event: "ticked", detail: r});
  }).catch(() => {});
}, CONFIG.every * 1000);

function attach(port) {
  ports.add(port);
  port.onmessage = async (m) => {
    const {id, method, args} = m.data || {};
    if (method === "bye") { ports.delete(port); return; }
    if (method === "close") {  // (the app reloaded: once what's under way is done, every tab reloads)
      await queue;
      for (const p of ports) if (p !== port) p.postMessage({event: "reload"});
      port.postMessage({id, ok: null});
      self.close();
      return;
    }
    let out;
    try { out = {ok: await call(method, args)}; } catch (err) { out = {error: String(err.message || err)}; }
    port.postMessage({id, ...out});
  };
  if (port.start) port.start();
}
if (typeof SharedWorkerGlobalScope !== "undefined" && self instanceof SharedWorkerGlobalScope) {
  onconnect = (e) => attach(e.ports[0]);
} else {
  attach(self);
}
