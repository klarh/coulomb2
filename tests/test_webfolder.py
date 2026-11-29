"""Browser folders (webfolder), natively: an in-memory stand-in for the File
System Access API. Publishing goes into the shadow copy and its outbox; the
drain copies it to the folder with the same safeguards as a native folder
(claim, refuse occupied unless adopted, back up before replacing, refuse
another identity), and keeps changes pending while access isn't allowed."""

import asyncio
import json

from coulomb.transport import DirFetcher
from coulomb_app import webfolder
from coulomb_app.controller import Client


class FakeFS:
    """What `globalThis.coulombFolders` offers, over dicts: {dest id: {path: bytes}}."""

    def __init__(self):
        self.folders: dict[str, dict[str, bytes]] = {}
        self.granted: dict[str, str] = {}

    def pick(self, dest_id, files=None):
        self.folders[dest_id] = dict(files or {})
        self.granted[dest_id] = "granted"

    async def permission(self, dest_id, request):
        return self.granted.get(dest_id, "missing")

    async def list(self, dest_id, path):
        pre = path + "/" if path else ""
        out = {}
        for p in self.folders[dest_id]:
            if p.startswith(pre):
                head, _, rest = p[len(pre):].partition("/")
                out[head] = "directory" if rest else "file"
        return sorted(out.items())

    async def read(self, dest_id, path):
        return self.folders[dest_id].get(path)

    async def write(self, dest_id, path, data):
        self.folders[dest_id][path] = bytes(data)

    async def remove(self, dest_id, path):
        self.folders[dest_id].pop(path, None)

    async def forget(self, dest_id):
        self.folders.pop(dest_id, None)


def flush(c, fs):
    out = c.flush()
    asyncio.run(webfolder.drain_client(c, fs))
    return {pid: c.profile(pid).status() for pid in out}


def test_browser_folder_as_home(tmp_path):
    fs = FakeFS()
    c = Client(tmp_path / "web", DirFetcher({}))
    fs.pick("dweb1")
    a = c.create("Alice", "http://localhost:8000/", [{"id": "dweb1", "kind": "webdir", "folder_name": "site"}])["id"]
    assert c.destinations(a)[0]["home"] and c.locations(a)[0]["destinations"][0]["label"] == "Folder site"
    c.post(a, "saved to my folder")
    st = flush(c, fs)[a]
    assert st["published"], st
    folder = fs.folders["dweb1"]
    assert "saved to my folder" in folder["index.html"].decode()
    assert json.loads(folder[webfolder.MARK])["identity"] == c.whoami(a)["identity"]
    assert not webfolder.queued(c.folders, "dweb1")

    # a new visit: the browser wants the user to allow access again
    fs.granted["dweb1"] = "prompt"
    c.post(a, "while access is pending")
    st = flush(c, fs)[a]
    row = st["destinations"][0]
    assert not st["published"] and row["error_kind"] == "permission" and not st["retry"]
    assert "allow access to the folder" in st["summary"]
    assert "while access is pending" not in folder["index.html"].decode()
    fs.granted["dweb1"] = "granted"  # the user clicked Allow
    st = flush(c, fs)[a]
    assert st["published"] and "while access is pending" in fs.folders["dweb1"]["index.html"].decode()


def test_browser_folder_safeguards(tmp_path):
    fs = FakeFS()
    c = Client(tmp_path / "web", DirFetcher({}))
    a = c.create("Alice", "http://localhost:8000/", [])["id"]
    c.post(a, "hello")
    # an occupied folder is refused until the user allows using it
    fs.pick("docs", {"index.html": b"hand-made", "notes/todo.txt": b"keep", ".git/HEAD": b"ref"})
    assert asyncio.run(webfolder.inspect(fs, "docs"))["sample"] == ["index.html", "notes/todo.txt"]
    c.add_destination(a, {"id": "docs", "kind": "webdir", "folder_name": "docs"})
    st = flush(c, fs)[a]
    row = next(r for r in st["destinations"] if r["id"] == "docs")
    assert row["error_kind"] == "occupied" and "already has files" in row["error"]
    assert fs.folders["docs"]["index.html"] == b"hand-made" and webfolder.MARK not in fs.folders["docs"]
    c.update_destination(a, "docs", {"adopt": True})
    st = flush(c, fs)[a]
    assert st["published"], st
    docs = fs.folders["docs"]
    assert b"hello" in docs["index.html"] and docs["notes/todo.txt"] == b"keep"
    assert [v for k, v in docs.items() if k.startswith(".coulomb-backup/") and k.endswith("index.html")] == [b"hand-made"]
    assert json.loads(docs[webfolder.MARK])["preexisting"] == ["notes/todo.txt"]

    # another identity can't take a claimed folder
    b = c.create("Bob", "https://bob.example/", [])["id"]
    fs.folders["bobs"] = dict(docs)
    fs.granted["bobs"] = "granted"
    c.add_destination(b, {"id": "bobs", "kind": "webdir"})
    c.post(b, "bob")
    st = flush(c, fs)[b]
    assert st["destinations"][0]["error_kind"] == "occupied" and "another identity" in st["destinations"][0]["error"]

    # removing the destination drops the shadow copy, not the folder
    c.remove_destination(a, "docs")
    assert not (c.folders / "docs").exists() and "index.html" in fs.folders["docs"]
