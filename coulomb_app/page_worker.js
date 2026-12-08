// The account's browser device, in a SharedWorker shared by the site's open
// tabs, or a worker of its own where browsers have none (design C.L.7; served at /app/page-worker.js with CONFIG first):
// Pyodide from CONFIG.pyodide, our Python from CONFIG.bundle, then
// coulomb_app.page_worker answers the pages: {id, method, args} in,
// {id, ok} or {id, error, kind} out. While a page is open it syncs every
// CONFIG.every seconds.
"use strict";
importScripts(CONFIG.pyodide + "pyodide.js");

const ports = new Set();
let handle = null;
const ready = (async () => {
  const py = await loadPyodide({indexURL: CONFIG.pyodide});
  await py.loadPackage(["sqlite3", "hashlib", "pynacl", "cryptography"]);
  const zip = await (await fetch(CONFIG.bundle, {credentials: "same-origin"})).arrayBuffer();
  py.unpackArchive(zip, "zip", {extractDir: "/lib/coulomb-web"});
  py.runPython("import sys; sys.path.insert(0, '/lib/coulomb-web')");
  handle = py.pyimport("coulomb_app.page_worker").handle;
})();

let queue = Promise.resolve();  // (one call at a time: the device isn't shared between calls)
function call(method, args) {
  const run = queue.then(async () => {
    await ready;
    return JSON.parse(handle(method, JSON.stringify(args || [])));
  });
  queue = run.catch(() => {});
  return run;
}

setInterval(() => {
  if (ports.size) call("sync").then((r) => {
    if (r.ok) for (const p of ports) p.postMessage({event: "synced", detail: r.ok});
  });
}, CONFIG.every * 1000);

function attach(port) {
  ports.add(port);
  port.onmessage = async (m) => {
    const {id, method, args} = m.data || {};
    if (method === "bye") { ports.delete(port); return; }
    let out;
    try { out = await call(method, args); } catch (err) { out = {error: String(err), kind: "Error"}; }
    port.postMessage({id, ...out});
  };
  if (port.start) port.start();
}
// a SharedWorker (one for the site's tabs), or where there's none (Android) a worker per page
if (typeof SharedWorkerGlobalScope !== "undefined" && self instanceof SharedWorkerGlobalScope) {
  onconnect = (e) => attach(e.ports[0]);
} else {
  attach(self);
}
