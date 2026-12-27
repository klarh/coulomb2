"""Inside the page's SharedWorker (page_worker.js, design C.L.7): the
account's browser device (`page_device.PageDevice`), shared by the site's
open tabs. Pages send it the session's CSRF token and the browser key; it
starts the device, keeps it in step with the server, and answers the
message pages. Calls arrive as (method, JSON args) and leave as JSON
{"ok": result} or {"error", "kind"}."""

from __future__ import annotations

import json

DEVICE_DIR = "/home/pyodide/browser-device"  # (in memory: the state lives on the server, sealed)

_s: dict = {"csrf": None, "key": None, "dev": None, "shell": None}


def _call(op: str, req: dict) -> dict:
    from coulomb.codec import decode, encode
    from coulomb.webio import xhr_request

    status, out = xhr_request("POST", f"/app/private/{op}",
                              {"content-type": "application/cbor", "x-csrf": _s["csrf"] or ""}, encode(req), 60)
    if status == 409:
        return {"stale": True, "error": decode(out).get("error", "")}
    if status != 200:
        raise RuntimeError(f"{op}: {status} {out[:200]!r}")
    return decode(out)


def _device():
    from coulomb.transport import HttpFetcher

    from .page_device import PageDevice

    if _s["dev"] is None:
        if _s.get("retired"):
            raise PermissionError("handed back to the server")
        if _s["key"] is None:
            raise PermissionError("no browser key: sign in again")
        import shutil

        shutil.rmtree(DEVICE_DIR, ignore_errors=True)
        dev = PageDevice(_call, _s["key"], DEVICE_DIR, HttpFetcher())
        dev.start()
        _s["dev"] = dev
    return _s["dev"]


def _shell():
    """The message pages, over the device (page_shell)."""
    from .page_shell import Shell

    dev = _device()
    if _s["shell"] is None or _s["shell"].p.dev is not dev:
        _s["shell"] = Shell(dev, dev.web, _s["csrf"] or "")
    _s["shell"].sess.csrf = _s["csrf"] or ""
    return _s["shell"]


def _sync() -> dict:
    from .page_device import Stale

    try:
        out = _device().sync()
        if out["done"]:  # (handed back to the server's device: this one is revoked)
            _s.update(dev=None, shell=None, retired=True)
            return out
        shell = _shell()
        shell.chat._count(shell.acct)  # (the menu's count: the server's is nothing now)
        return {**out, "unread": shell.acct.unread}
    except Stale:
        _s["dev"] = None  # (another browser took over, or the state moved: start again next time)
        raise


METHODS = {
    "hello": lambda csrf: _s.update(csrf=csrf, retired=False) or {"key": _s["key"] is not None, "started": _s["dev"] is not None,
                                                   "routes": list(_routes())},
    "vapid": lambda: _device().vapid,
    "notify": lambda endpoint: _device().notify(endpoint) or True,
    "key": lambda hexkey: _s.update(key=bytes.fromhex(hexkey), dev=None) or True,
    "forget": lambda: _s.update(key=None, dev=None) or True,
    "sync": _sync,
    "conversations": lambda: _plain(_device().chat.conversations()),
    "render": lambda path, part="", since="", tz="": _shell().render(path, part, since, tz),
    "act": lambda route, form, files=(): _shell().act(route, form, files),
    "media": lambda path: _shell().media(path),
    "notice": lambda: _notice(),
    "stage_rewrap": lambda hexkey: _device().stage_rewrap(bytes.fromhex(hexkey)) or True,
}


def _notice():
    """What a notification shows, drawn here from what this device reads (the server never has
    it): after a sync, the newest chat with something new, as the "previews" setting has it."""
    _sync()
    shell = _shell()
    return shell.chat.notice(shell.p)


def _routes():
    from .page_shell import ROUTES

    return ROUTES


def _plain(v):
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def handle(method: str, args: str) -> str:
    fn = METHODS.get(method)
    if fn is None:
        return json.dumps({"error": f"unknown method {method}", "kind": "ValueError"})
    try:
        return json.dumps({"ok": _plain(fn(*json.loads(args)))})
    except Exception as e:  # noqa: BLE001 -- returned to the page
        return json.dumps({"error": str(e), "kind": type(e).__name__})
