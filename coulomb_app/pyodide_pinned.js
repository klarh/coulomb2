// Loading Pyodide (before a worker's own code; CONFIG first). With
// CONFIG.pins ({file: "sha256-..."}, for the release at CONFIG.pyodide),
// every file of it is checked: its core files against the pins, its
// packages against its lockfile (pinned itself: Pyodide passes each
// package's hash as the fetch's integrity), and anything else under
// CONFIG.pyodide is refused. Without pins (an operator's own copy), as is.
"use strict";

async function loadPinnedPyodide() {
  const base = CONFIG.pyodide, pins = CONFIG.pins;
  if (!pins) {
    importScripts(base + "pyodide.js");
    return loadPyodide({indexURL: base});
  }
  const raw = self.fetch.bind(self);
  self.fetch = (input, init) => {
    const url = new URL(typeof input === "string" ? input : input.url || String(input), self.location.href).href;
    if (!url.startsWith(base)) return raw(input, init);
    const want = pins[url.slice(base.length).split(/[?#]/)[0]];
    if (!want && !(init && init.integrity)) return Promise.reject(new Error("not a pinned file: " + url));
    return raw(input, want ? {...init, integrity: want} : init);
  };
  const script = async (file) => {
    const r = await self.fetch(base + file);
    if (!r.ok) throw new Error(file + ": HTTP " + r.status);
    return URL.createObjectURL(new Blob([await r.arrayBuffer()], {type: "text/javascript"}));
  };
  const [main, asm] = await Promise.all([script("pyodide.js"), script("pyodide.asm.js")]);
  const load = self.importScripts.bind(self);
  self.importScripts = (...urls) => load(...urls.map((u) => {
    if (u === base + "pyodide.asm.js") return asm;
    if (String(u).startsWith(base)) throw new Error("not a pinned file: " + u);
    return u;
  }));
  load(main);
  return loadPyodide({indexURL: base});
}
