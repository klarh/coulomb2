"""HTTP inside a browser (Pyodide): synchronous XMLHttpRequest.

The core is synchronous, and a browser has no sockets, so requests block on
a sync XHR. In a worker (where the app's Python runs) bodies come back as an
ArrayBuffer, byte for byte. On a page's main thread, where a synchronous
request can't set responseType, through the x-user-defined charset trick --
which a body starting with a byte order mark (FF FE, FE FF, EF BB BF) defeats:
the browser decodes it as UTF-16 or UTF-8 whatever the charset says (a sealed
object starts so about once in 30,000; content-addressed reads then fail their
check). Cross-origin reads need
CORS: GitHub Pages and the GitHub API send it; S3 buckets must be configured to.
"""

from __future__ import annotations


def xhr_request(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    status, _, data = xhr_fetch(method, url, headers, body, timeout)
    return status, data


def xhr_fetch(method: str, url: str, headers: dict, body: bytes | None,
              timeout: float) -> tuple[int, dict, bytes]:
    from js import Uint8Array, XMLHttpRequest  # type: ignore[import-not-found]

    from .transport import FetchError

    req = XMLHttpRequest.new()
    req.open(method, url, False)
    try:
        req.responseType = "arraybuffer"  # (a worker: the bytes as they are)
        binary = True
    except Exception:  # noqa: BLE001 -- a page's main thread: as text, each byte one character
        req.overrideMimeType("text/plain; charset=x-user-defined")
        binary = False
    for k, v in headers.items():
        if k.lower() not in ("user-agent", "host", "content-length"):  # forbidden in browsers
            req.setRequestHeader(k, v)
    try:
        req.send(Uint8Array.new(body) if body is not None else None)
    except Exception as e:  # network error, CORS refusal
        raise FetchError(f"{method} {url}: {e}") from e
    if req.status == 0:
        raise FetchError(f"{method} {url}: no response (network or CORS)")
    got = {}
    for line in str(req.getAllResponseHeaders() or "").split("\r\n"):
        k, sep, v = line.partition(":")
        if sep:
            got[k.strip().lower()] = v.strip()
    if binary:
        return req.status, got, Uint8Array.new(req.response).to_bytes() if req.response else b""
    text = req.responseText
    return req.status, got, bytes(ord(c) & 0xFF for c in text)


# --- persistence: the device directory on IndexedDB -----------------------------------------

WEB_DIR = "/home/pyodide/coulomb"


def _syncfs(populate: bool):
    """FS.syncfs as an awaitable (IDBFS copies between memory and IndexedDB)."""
    import asyncio

    import pyodide_js  # type: ignore[import-not-found]
    from pyodide.ffi import create_once_callable  # type: ignore[import-not-found]

    fut = asyncio.get_event_loop().create_future()

    def done(err=None):
        if err:
            fut.set_exception(OSError(str(err)))
        else:
            fut.set_result(None)

    pyodide_js.FS.syncfs(populate, create_once_callable(done))
    return fut


async def ensure_stdlib():
    """Some Pyodide builds ship parts of the standard library as separate
    packages (sqlite3; OpenSSL-backed hashlib with pbkdf2_hmac): load them
    before anything imports the store or derives a key."""
    import hashlib

    import pyodide_js  # type: ignore[import-not-found]

    try:
        import sqlite3  # noqa: F401
    except ModuleNotFoundError:
        await pyodide_js.loadPackage("sqlite3")
    if not hasattr(hashlib, "pbkdf2_hmac"):
        await pyodide_js.loadPackage("hashlib")
        import importlib

        importlib.reload(hashlib)


async def load(path: str = WEB_DIR) -> str:
    """Mount `path` on IndexedDB and load what an earlier visit saved."""
    import os

    import pyodide_js  # type: ignore[import-not-found]

    await ensure_stdlib()

    os.makedirs(path, exist_ok=True)
    fs = pyodide_js.FS
    fs.mount(fs.filesystems.IDBFS, {}, path)
    await _syncfs(True)
    return path


async def persist():
    """Save the in-memory device directory to IndexedDB (after each change)."""
    await _syncfs(False)
