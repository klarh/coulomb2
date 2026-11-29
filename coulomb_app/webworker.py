"""Runs inside a browser Web Worker (see webclient): owns the client,
the repo, SQLite and the IndexedDB-backed device directory, so publish
rounds, syncs and renders never block the page. Calls arrive as
(method, JSON args) and leave as JSON {"ok": result} or {"error", "kind"}."""

from __future__ import annotations

import dataclasses
import json

_ctl = None
METHODS: set[str] = set()  # what the page may call (the client's public surface); everything else is refused
READ_ONLY: set[str] = set()


async def start():
    global _ctl
    from coulomb.webio import load

    base = await load()  # IndexedDB mount (+ sqlite3 if shipped separately)
    from . import controller

    METHODS.update(controller.CLIENT_METHODS | controller.PROFILE_METHODS)
    READ_ONLY.update(controller.READ_ONLY)
    _ctl = controller.Client(base)


def _plain(v):
    if dataclasses.is_dataclass(v):
        return dataclasses.asdict(v)
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


async def handle(method: str, args: str) -> str:
    from coulomb.webio import persist

    if method not in METHODS:
        return json.dumps({"error": f"unknown method {method}", "kind": "ValueError"})
    try:
        result = getattr(_ctl, method)(*json.loads(args))
        if method == "flush":  # browser folders: copy what the flush put in their shadow copies
            from .webfolder import browser_fs, drain_client

            await drain_client(_ctl, browser_fs())
            result = {pid: _ctl.profile(pid).status() for pid in result}
        elif method == "remove_destination":
            from .webfolder import browser_fs

            await browser_fs().forget(json.loads(args)[1])
    except Exception as e:  # noqa: BLE001 -- returned to the page, shown to the user
        return json.dumps({"error": str(e), "kind": type(e).__name__})
    finally:
        if method not in READ_ONLY:
            await persist()
    return json.dumps({"ok": _plain(result)})
