"""A folder on the user's computer as a destination, from a browser (the
File System Access API: Chrome, Edge; not Firefox or Safari).

Publishing is synchronous (rounds read and compare-and-swap the head), but
a browser only writes to folders asynchronously. So a browser folder has
two parts:

  shadow   `ShadowFolderTarget`: a copy of what the folder holds, in the
           device directory (IndexedDB). Rounds and mirrors publish into it
           like into any folder, and every changed path goes to an outbox.
  drain    `drain()`: after a flush, the worker copies the outbox to the
           real folder, then clears it. Until that succeeds (the folder is
           unreachable, or the browser needs the user to allow access again)
           the changes stay pending, and status says why.

The real folder gets the same safeguards as a native one (FolderTarget):
  * it is claimed with a marker naming the identity, and a folder claimed by
    another identity is refused;
  * an unclaimed folder must be empty (hidden entries don't count) unless
    the user allowed using it (`adopt`). Then every file that was there is
    copied to `.coulomb-backup/<time>/` before the site first replaces or
    deletes it.

The folder's handle is chosen on the page (a user gesture), kept in
IndexedDB by destination id, and used from the worker. `FS_JS` defines the
handful of async operations both need (`globalThis.coulombFolders`); tests
substitute an in-memory object with the same methods.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from coulomb.transport import DirTarget, FolderTarget, TargetConflict

MARK, BACKUP = FolderTarget.MARK, FolderTarget.BACKUP
ADOPT_LIMIT = FolderTarget.ADOPT_LIMIT


class FolderPermission(PermissionError):
    """The browser needs the user to allow access to the folder (again)."""


def check_path(path: str):
    parts = Path(path).parts
    if (not path or Path(path).is_absolute() or ".." in parts or "\\" in path
            or parts[0] in (MARK, BACKUP, ".coulomb-lock")):
        raise TargetConflict(f"refusing to write {path!r} outside the site")


class ShadowFolderTarget(DirTarget):
    """What a browser folder holds, kept in the device directory; changed
    paths are queued for `drain`."""

    def __init__(self, folders: Path, dest_id: str):
        super().__init__(Path(folders) / dest_id, name=f"webdir:{dest_id}")
        self.outbox = Path(folders) / f"{dest_id}.outbox"

    def _queue(self, path: str):
        self.outbox.parent.mkdir(parents=True, exist_ok=True)
        with open(self.outbox, "a") as f:
            f.write(path + "\n")

    def put(self, path: str, data: bytes) -> None:
        check_path(path)
        super().put(path, data)
        self._queue(path)

    def delete(self, path: str) -> None:
        check_path(path)
        super().delete(path)
        self._queue(path)

    def put_if(self, path: str, data: bytes, expect: bytes | None) -> bool:
        # one writer (this browser's worker): no lock file needed (nor fcntl, which Pyodide lacks)
        if self.read(path) != expect:
            return False
        self.put(path, data)
        return True


def queued(folders: Path, dest_id: str) -> list[str]:
    p = Path(folders) / f"{dest_id}.outbox"
    if not p.exists():
        return []
    return list(dict.fromkeys(x for x in p.read_text().splitlines() if x))


async def _bytes(v) -> bytes | None:
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)
    return bytes(v.to_py())  # a JS Uint8Array


async def _visible(fs, dest_id: str, limit: int, prefix: str = "") -> list[str]:
    """Visible files under the folder (hidden entries skipped), up to `limit` + 1."""
    out = []
    for name, kind in sorted(await _entries(fs, dest_id, prefix)):
        if name.startswith("."):
            continue
        path = f"{prefix}/{name}" if prefix else name
        if kind == "directory":
            out += await _visible(fs, dest_id, limit - len(out), path)
        else:
            out.append(path)
        if len(out) > limit:
            break
    return out


async def _entries(fs, dest_id: str, path: str) -> list[tuple[str, str]]:
    v = await fs.list(dest_id, path)
    v = v.to_py() if hasattr(v, "to_py") else v
    return [(str(n), str(k)) for n, k in v]


async def inspect(fs, dest_id: str, limit: int = 5) -> dict:
    """Like FolderTarget.inspect: {"state": "empty" | "claimed" | "occupied",
    "owner", "sample", "more"}."""
    mark = await _bytes(await fs.read(dest_id, MARK))
    if mark is not None:
        try:
            owner = json.loads(mark).get("identity")
        except ValueError:
            owner = None
        return {"state": "claimed", "owner": owner, "sample": [], "more": False}
    files = await _visible(fs, dest_id, limit)
    return {"state": "occupied" if files else "empty", "owner": None, "sample": files[:limit],
            "more": len(files) > limit}


async def _claim(fs, dest_id: str, owner: str, adopt: bool) -> dict:
    info = await inspect(fs, dest_id)
    if info["state"] == "claimed":
        if info["owner"] != owner:
            raise TargetConflict(f"the folder holds the site of another identity ({info['owner']})")
        return json.loads(await _bytes(await fs.read(dest_id, MARK)))
    mark = {"identity": owner, "created": int(time.time() * 1000)}
    if info["state"] == "occupied":
        if not adopt:
            more = ", …" if info["more"] else ""
            raise TargetConflict(f"the folder already has files ({', '.join(info['sample'])}{more}): choose an "
                                 "empty folder, or allow using it (existing files are backed up first)")
        pre = await _visible(fs, dest_id, ADOPT_LIMIT)
        if len(pre) > ADOPT_LIMIT:
            raise TargetConflict(f"the folder has more than {ADOPT_LIMIT} files: choose a site folder")
        mark["adopted"] = mark["created"]
        mark["preexisting"] = pre
    await _write(fs, dest_id, MARK, json.dumps(mark).encode())
    return mark


async def _write(fs, dest_id: str, path: str, data: bytes):
    try:
        from pyodide.ffi import to_js  # type: ignore[import-not-found]

        data = to_js(data)
    except ImportError:
        pass
    await fs.write(dest_id, path, data)


async def drain(fs, folders: Path, d: dict, owner: str):
    """Copy a browser folder's outbox to the real folder, with the
    safeguards; clears the outbox when done. Raises FolderPermission or
    TargetConflict (nothing is written then), or whatever the browser raised."""
    dest_id = d["id"]
    paths = queued(folders, dest_id)
    if not paths:
        return
    state = str(await fs.permission(dest_id, False))
    if state == "missing":
        raise FolderPermission("this browser no longer has the folder: choose it again")
    if state != "granted":
        raise FolderPermission("allow access to the folder")
    mark = await _claim(fs, dest_id, owner, bool(d.get("adopt")))
    pre = set(mark.get("preexisting", ()))
    shadow = Path(folders) / dest_id
    stamp, dirty = None, False
    for p in paths:
        check_path(p)
        f = shadow / p
        data = f.read_bytes() if f.is_file() else None
        if p in pre:
            cur = await _bytes(await fs.read(dest_id, p))
            if cur is not None and cur != data:
                stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
                await _write(fs, dest_id, f"{BACKUP}/{stamp}/{p}", cur)
            pre.discard(p)
            dirty = True
        if data is None:
            await fs.remove(dest_id, p)
        else:
            await _write(fs, dest_id, p, data)
    if dirty:
        mark["preexisting"] = sorted(pre)
        await _write(fs, dest_id, MARK, json.dumps(mark).encode())
    (Path(folders) / f"{dest_id}.outbox").unlink(missing_ok=True)


async def drain_client(client, fs) -> None:
    """Drain every browser folder of every identity; outcomes go to each
    destination's status."""
    from .profile import classify, now_ms

    for pid in client.ids():
        p = client.profile(pid)
        if p.state() != "ready":
            continue
        for d in p.destinations():
            if d["kind"] != "webdir" or not queued(client.folders, d["id"]):
                continue
            try:
                await drain(fs, client.folders, d, p.settings.get("identity", ""))
            except FolderPermission as e:
                p._set_status(d["id"], {"error": str(e), "error_kind": "permission", "at": now_ms()})
            except Exception as e:  # noqa: BLE001 -- recorded; the outbox keeps the changes
                p._set_status(d["id"], {"error": str(e)[:300], "error_kind": classify(e), "at": now_ms()})
            else:
                p._set_status(d["id"], {"last_ok": now_ms()})


# The browser side: folder handles kept in IndexedDB by destination id, and
# the async file operations (page and worker both load this).
FS_JS = r"""
globalThis.coulombFolders = globalThis.coulombFolders || (() => {
  const open = () => new Promise((res, rej) => {
    const q = indexedDB.open("coulomb-folders", 1);
    q.onupgradeneeded = () => q.result.createObjectStore("handles");
    q.onsuccess = () => res(q.result); q.onerror = () => rej(q.error);
  });
  const tx = async (mode, f) => {
    const db = await open();
    return new Promise((res, rej) => {
      const t = db.transaction("handles", mode); const r = f(t.objectStore("handles"));
      t.oncomplete = () => res(r.result); t.onerror = () => rej(t.error);
    });
  };
  const dir = async (h, parts, create) => { for (const p of parts) h = await h.getDirectoryHandle(p, {create}); return h; };
  const split = (path) => { const parts = path.split("/"); const name = parts.pop(); return [parts, name]; };
  const api = {
    supported: () => typeof globalThis.showDirectoryPicker === "function",
    async pick(id) {
      const h = await globalThis.showDirectoryPicker({mode: "readwrite", id: "coulomb-site"});
      await tx("readwrite", s => s.put(h, id));
      return h.name;
    },
    forget: (id) => tx("readwrite", s => s.delete(id)),
    async permission(id, request) {
      const h = await tx("readonly", s => s.get(id));
      if (!h) return "missing";
      const o = {mode: "readwrite"};
      let p = h.queryPermission ? await h.queryPermission(o) : "granted";
      if (p !== "granted" && request && h.requestPermission) p = await h.requestPermission(o);
      return p;
    },
    async list(id, path) {
      const h = await tx("readonly", s => s.get(id));
      let d; try { d = await dir(h, path ? path.split("/") : [], false); } catch (e) { return []; }
      const out = []; for await (const [name, e] of d.entries()) out.push([name, e.kind]); return out;
    },
    async read(id, path) {
      const h = await tx("readonly", s => s.get(id)); const [parts, name] = split(path);
      try { const d = await dir(h, parts, false); const f = await (await d.getFileHandle(name)).getFile();
            return new Uint8Array(await f.arrayBuffer()); } catch (e) { return null; }
    },
    async write(id, path, bytes) {
      const h = await tx("readonly", s => s.get(id)); const [parts, name] = split(path);
      const d = await dir(h, parts, true); const w = await (await d.getFileHandle(name, {create: true})).createWritable();
      await w.write(bytes); await w.close();
    },
    async remove(id, path) {
      const h = await tx("readonly", s => s.get(id)); const [parts, name] = split(path);
      try { const d = await dir(h, parts, false); await d.removeEntry(name); } catch (e) {}
    },
  };
  return api;
})();
"""


def browser_fs():
    """The JS folder API (defined on first use), in a page or a worker."""
    import js  # type: ignore[import-not-found]
    from pyodide.code import run_js  # type: ignore[import-not-found]

    if not hasattr(js, "coulombFolders"):
        run_js(FS_JS)
    return js.coulombFolders
