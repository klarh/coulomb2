"""Runs inside a browser Web Worker (see webclient): owns the controller,
the repo, SQLite and the IndexedDB-backed device directory, so publish
rounds, syncs and renders never block the page. Calls arrive as
(method, JSON args) and leave as JSON {"ok": result} or {"error", "kind"}."""

from __future__ import annotations

import dataclasses
import json

# what the page may call; everything else is refused
METHODS = {"state", "security", "set_passphrase", "unlock", "create", "join", "check_grant", "grant",
           "install_admin", "post", "publish", "follow", "sync", "timeline", "whoami", "set_token"}
READ_ONLY = {"state", "security", "timeline", "whoami"}

_ctl = None


async def start():
    global _ctl
    from coulomb.webio import load

    base = await load()  # IndexedDB mount (+ sqlite3 if shipped separately)
    from .controller import Controller

    _ctl = Controller(base)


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
    except Exception as e:  # noqa: BLE001 -- returned to the page, shown to the user
        return json.dumps({"error": str(e), "kind": type(e).__name__})
    finally:
        if method not in READ_ONLY:
            await persist()
    return json.dumps({"ok": _plain(result)})
