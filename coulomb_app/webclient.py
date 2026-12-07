"""The page side of the Web Worker (browser only): starts a plain Worker
that runs its own Pyodide (same version and wheel as the page, so the
browser cache serves them) and the controller (webworker). No
SharedArrayBuffer or cross-origin isolation is needed, so it works on any
static host, GitHub Pages included."""

from __future__ import annotations

import asyncio
import json

WORKER_JS = """
importScripts(CONFIG.pyodide);
const ready = (async () => {
  const py = await loadPyodide();
  // hashlib: OpenSSL's pbkdf2_hmac. pynacl, cryptography: Pyodide's own builds, else signing and
  // encryption run in Python (far slower, and not constant-time)
  await py.loadPackage(["sqlite3", "hashlib", "pynacl", "cryptography", ...CONFIG.wheels]);
  await py.runPythonAsync("from coulomb_app.webworker import start, handle\\nawait start()");
  return py;
})();
let chain = Promise.resolve();  // one call at a time: controller calls never interleave
async function run({id, method, args}) {
  let result;
  try {
    const py = await ready;
    py.globals.set("_m", method);
    py.globals.set("_a", args);
    result = await py.runPythonAsync("await handle(_m, _a)");
  } catch (err) {
    result = JSON.stringify({error: String(err), kind: "WorkerError"});
  }
  postMessage({id, result});
}
onmessage = (e) => { chain = chain.then(() => run(e.data)); };
"""


class RemoteError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class WorkerClient:
    def __init__(self, wheels: list[str], pyodide_url: str):
        import js  # type: ignore[import-not-found]
        from pyodide.ffi import create_proxy, to_js  # type: ignore[import-not-found]

        self._to_js = lambda d: to_js(d, dict_converter=js.Object.fromEntries)
        src = "const CONFIG = " + json.dumps({"pyodide": pyodide_url, "wheels": wheels}) + ";\n" + WORKER_JS
        url = js.URL.createObjectURL(js.Blob.new([src], self._to_js({"type": "text/javascript"})))
        self.worker = js.Worker.new(url)
        self._pending: dict[int, asyncio.Future] = {}
        self._next = 0
        self._onmessage = create_proxy(self._reply)  # kept: a dropped proxy would be freed
        self.worker.onmessage = self._onmessage

    @classmethod
    async def start(cls) -> WorkerClient:
        """Find the app's wheel and the page's Pyodide, and start the worker."""
        import tomllib

        import js  # type: ignore[import-not-found]
        import pyodide_js  # type: ignore[import-not-found]

        base = js.document.baseURI
        cfg = tomllib.loads(await (await js.fetch(js.URL.new("pyscript.toml", base).href)).text())
        wheels = [js.URL.new(p, base).href for p in cfg.get("packages", []) if "coulomb_app" in p]
        pyodide = f"https://cdn.jsdelivr.net/pyodide/v{pyodide_js.version}/full/pyodide.js"
        return cls(wheels, pyodide)

    def _reply(self, event):
        data = event.data
        fut = self._pending.pop(int(data.id), None)
        if fut is not None and not fut.done():
            fut.set_result(str(data.result))

    async def call(self, method: str, *args):
        self._next += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[self._next] = fut
        self.worker.postMessage(self._to_js({"id": self._next, "method": method, "args": json.dumps(list(args))}))
        reply = json.loads(await fut)
        if "error" in reply:
            raise RemoteError(reply.get("kind", "Error"), reply["error"])
        return reply["ok"]
