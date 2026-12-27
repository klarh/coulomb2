"""Inside the static app's worker (static_worker.js, design C.L.8): this
browser's device and the pages it draws (`static_web.StaticWeb`), over
IndexedDB. Calls come as JSON strings and leave as JSON strings."""

from __future__ import annotations

import base64
import json

_web = None


async def start(apps: str = "null", here: str | None = None, bundle: str | None = None) -> str:
    """`apps`: the build's choice of parts, JSON (null: all of them); `here`: the app's folder's
    address (where its own files are: copying it, updating it); `bundle`: the Python running
    (its file's name, with its hash: the version shown)."""
    global _web
    from coulomb.webio import load

    base = await load()
    from .controller import Client
    from .static_web import StaticWeb

    chosen = json.loads(apps)
    _web = StaticWeb(Client(base), **({"apps": tuple(chosen)} if chosen else {}), here=here, bundle=bundle)
    try:
        from js import (
            coulombStep,  # (static_worker.js: to every page, while a request goes on)
        )
    except ImportError:
        coulombStep = None
    if coulombStep is not None:
        _web.step = lambda text, done=None, total=None: coulombStep(json.dumps(
            {"text": text, "done": done, "total": total}))
    return json.dumps({"ok": True})


async def handle(method: str, path: str, body: str, headers: str) -> str:
    """A request of the page's (static.js): {"status", "headers", "body" (base64)}."""
    from coulomb.webio import persist

    status, out_headers, data = _web.handle(method, path, base64.b64decode(body), json.loads(headers))
    if method == "POST":
        await persist()
    return json.dumps({"status": status, "headers": out_headers, "body": base64.b64encode(data).decode()})


async def tick() -> str:
    from coulomb.webio import persist

    got = _web.tick()
    if got["wrote"]:
        await persist()
    return json.dumps(got)
