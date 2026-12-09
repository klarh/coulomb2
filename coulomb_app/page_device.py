"""The browser device itself (design C.L.7, step 4): what runs in the
page's worker, against the server's side (`browser_device`, /app/private/).

It's an ordinary `Repo` trusted with the box, in a scratch directory:
  * its keys and private tier (keys.sealed, private/: the box keyring,
    messaging state, history, circles) are sealed under a random state key
    and kept on the server as 64 KiB blocks, each sealed again under its
    name, so a change sends only the blocks that changed (SQLite writes are
    local: O(change)). The state key is kept as one more chunk, "wrap",
    sealed under the browser key, which never leaves the page; a new
    password rewraps only that (`stage_rewrap`: "wrap.next" first, taken
    up by whichever key opens it);
  * its store is a mirror, filled from the server's feed (the identity's
    sealed records and keyrings, the people it reads); its own commits are
    pulled back from its inbox when it starts;
  * its work (messaging's upkeep, sending) makes commits, which go to the
    server with the changed blocks and what it reads (pair, group and
    circle tags) in one change, under the lease.

`call(op, request) -> answer` reaches the server: in the page a fetch,
in tests `respond`. A refused change (another browser took the lease, or
the state moved) raises `Stale`: drop this device and start again."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from coulomb.codec import decode
from coulomb.identity import EVERY_LOCATION, verify_identity
from coulomb.ids import b32, unb32
from coulomb.repo import Repo
from coulomb.vault import Vault

BLOCK = 64 * 1024
WRAP_AAD = b"coulomb-page/state-key"
MIRROR = b"mirror"  # (`src` of entities the feed brought: not this device's own)


class Stale(RuntimeError):
    """The lease or the version moved on: start again from the server's state."""


class Recorder:
    """A publish target that keeps what was written: the commits to send."""

    name = "page"

    def __init__(self):
        self.files: dict[str, bytes] = {}

    def put(self, path, data):
        self.files[path] = data

    def delete(self, path):
        self.files.pop(path, None)


class PageDevice:
    def __init__(self, call, browser_key: bytes, path: str | Path, fetcher, label: str = "browser", net=None):
        """net: how it reaches live services (inbox, prekeys, sequencer: C.B.9);
        None: HTTP."""
        self._call, self.path, self.fetcher, self.label, self.net = call, Path(path), fetcher, label, net
        self.browser = Vault(browser_key)
        self.vault: Vault | None = None  # (the state key's, once known)
        self._wrap: dict[str, bytes] = {}  # chunks to put with the next change (a new or promoted wrap)
        self._drop_next = False  # ("wrap.next" became "wrap": drop it with the next change)
        self.repo: Repo | None = None
        self.app = None
        self.chat = None
        self.web: dict = {}
        self.vapid: str | None = None  # (the push service's key for Web Push, if it sends it)
        self.token = None
        self.version = 0
        self.cursor = 0
        self.server: bytes | None = None  # (the server's device: the account may trust it again)
        self.handback = False  # (it does: hand it the box and history, then this device is done)
        self._handed = False
        self.done = False
        self._sent: dict[str, bytes] = {}  # block name -> digest of what the server holds

    def call(self, op: str, **req) -> dict:
        got = self._call(op, req)
        if got.get("stale"):
            raise Stale(got.get("error") or "stale")
        return got

    # --- starting -------------------------------------------------------------------------

    def start(self) -> Repo:
        """Take the lease; restore this device from its blocks (or make it,
        the first time); fill the mirror; pull its own commits back."""
        got = self.call("lease")
        self.token, self.version = got["token"], got["version"]
        self.web = got.get("web") or {}  # (what the message pages need of the server: page_shell)
        self.server, self.handback = got.get("server"), bool(got.get("handback"))
        iid = got["identity"]
        feed = self.call("feed", token=self.token, since=0)
        env = decode(feed["envelopes"][b32(iid)])
        if got["wid"] is None or "wrap" not in got["chunks"]:
            key = os.urandom(32)
            self.vault = Vault(key)
            self._wrap["wrap"] = self.browser.seal(key, WRAP_AAD)
            repo = Repo.join(self.path, iid, env, self.label, vault=self.vault)
            wid = self.call("device", token=self.token, request=repo.device_request())["wid"]
            repo.keys["wid"] = wid
            repo._save_keys()
        else:
            self.vault = Vault(self._state_key(got["chunks"]))
            self._restore(sorted(n for n in got["chunks"] if not n.startswith("wrap")))
            repo = Repo.open(self.path, vault=self.vault)
        self.repo = repo
        if self.net is not None:
            repo.dm.net = self.net
        self._apply(feed)
        self._catch_up()
        repo.pull(self.fetcher, writers=[repo.keys["wid"]])  # (its own chain: the next commit follows it)
        repo.publish(Recorder())  # (what's already sent: later publishes send only what's new)
        from chat import attach
        from microblog.app import App

        self.app = App(repo, self.fetcher)
        self.chat = attach(self.app)
        self.chat.search.default = {**self.chat.search.default, "max_mb": 50}  # (its state is uploaded: smaller)
        svc = got.get("push")
        self.vapid = (svc or {}).get("vapid")
        if svc and (repo.dm.st.get("push") or {}).get("url") != svc["url"]:
            repo.dm.set_push({"url": svc["url"], "key": svc["key"]})  # (this server's push service: wake-ups for it reach the server, C.L.7)
        if self._wrap:
            self.commit()  # (a new device's state, at once: its keys must outlive this page)
        return repo

    def _state_key(self, have) -> bytes:
        """The state key, from whichever wrap the browser key opens."""
        from coulomb.vault import VaultError

        names = [n for n in ("wrap", "wrap.next") if n in have]
        got = self.call("chunks", token=self.token, names=names)["chunks"]
        for n in names:
            try:
                key = self.browser.unseal(got[n], WRAP_AAD)
            except (VaultError, KeyError):
                continue
            if n == "wrap.next":  # (the password changed: this is the wrap now)
                self._wrap["wrap"] = got[n]
                self._drop_next = True
            return key
        raise Stale("this password's key doesn't open the browser device's state")

    def stage_rewrap(self, new_browser_key: bytes):
        """(Before a password change.) The state key wrapped for the new
        password too, as "wrap.next": the next start with either key works."""
        got = self.call("change", token=self.token, version=self.version,
                        put={"wrap.next": Vault(new_browser_key).seal(self._key_bytes(), WRAP_AAD)}, drop=[], files={})
        self.version = got["version"]

    def _key_bytes(self) -> bytes:
        got = self.call("chunks", token=self.token, names=["wrap"])["chunks"]
        if "wrap" in got:
            return self.browser.unseal(got["wrap"], WRAP_AAD)
        return self.browser.unseal(self._wrap["wrap"], WRAP_AAD)

    def _restore(self, names: list[str]):
        blocks = self.call("chunks", token=self.token, names=names)["chunks"]
        files: dict[str, dict[int, bytes]] = {}
        for name, sealed in blocks.items():
            path, _, i = name.rpartition("#")
            data = self.vault.unseal(sealed, b"coulomb-page/block " + name.encode())
            files.setdefault(path, {})[int(i)] = data
            self._sent[name] = hashlib.sha256(data).digest()
        for path, parts in files.items():
            f = self.path / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"".join(parts[i] for i in sorted(parts)))

    # --- the mirror -----------------------------------------------------------------------

    def _apply(self, feed: dict):
        st = self.repo.store
        for key, env in feed["envelopes"].items():
            iid = unb32(key)
            if st.envelope(iid) != decode(env):
                st.save_identity(verify_identity(decode(env), iid, served=EVERY_LOCATION))
        with st.tx():
            for item in feed["items"]:
                eid, entry = item["id"], decode(item["entry"])
                cur = st.q1("SELECT src FROM entities WHERE id=?", eid)
                if cur is not None and cur[0] is None:
                    continue  # (this device's own: its commits say)
                if item["record"] is not None and entry.get("s") == "live":
                    st.put_object(entry["v"], "record", item["record"])
                st.set_entity(eid, entry, MIRROR)
        self.cursor = feed["cursor"]

    def _catch_up(self):
        while True:
            feed = self.call("feed", token=self.token, since=self.cursor)
            self._apply(feed)
            if not feed["more"]:
                return

    # --- working ----------------------------------------------------------------------------

    def sync(self) -> dict:
        """What's new from the server, messaging's upkeep (device keys,
        sessions, groups, circles), then the change that sends it all."""
        self._catch_up()
        for p in self.app.projections:
            p.after_sync()
        self.repo.box_upkeep()  # (with the server trusted again: its box keyring, C.K.3)
        if self.handback and not self._handed:
            dbox = self.repo._device_dboxes(trusted=True).get(self.server)
            if dbox is not None:
                self.repo.dm.transfer_history(self.server, dbox)  # (the history it dropped)
                self._handed = True
        return self.commit()

    def notify(self, endpoint: str | None):
        """Be woken through this browser's Web Push subscription (notifications
        with no page open), or (None) the mailbox again."""
        channel = {"kind": "webpush", "endpoint": endpoint} if endpoint else None
        if (self.repo.dm.st.get("push") or {}).get("channel") != channel:
            self.repo.dm.set_channel(channel)
            self.commit()

    def reads(self) -> dict:
        """What the server should read for this device: messaging's
        selections of the people it follows and of its contacts."""
        app = self.app
        people = dict(app.following())
        for p in app.projections:
            people.update(p.people_to_read())
        out = {}
        for iid, locs in people.items():
            if iid == self.repo.iid:
                continue
            sels = [s.to_cbor() for p in app.projections for s in p.selections(iid)]
            if sels and locs:
                out[b32(iid)] = {"locations": list(locs), "selections": sels}
        return out

    def commit(self) -> dict:
        """One change: new commits, changed blocks, what to read."""
        sent = Recorder()
        self.repo.publish(sent)
        put, drop, digests = self._blocks()
        put.update(self._wrap)
        if self._drop_next:
            drop.append("wrap.next")
        push = self.repo.dm.push_info()
        got = self.call("change", token=self.token, version=self.version, put=put, drop=drop, files=sent.files,
                        reads=self.reads(), handed=self._handed, **({"mailbox": push["mailbox"]} if push else {}))
        self.version = got["version"]
        self.handback = self.handback or bool(got.get("handback"))
        self.done = bool(got.get("done"))
        self._sent, self._wrap, self._drop_next = digests, {}, False
        return {"files": len(sent.files), "blocks": len(put), "handback": self.handback, "done": self.done}

    def _persisted(self) -> dict[str, bytes]:
        """The device's files kept on the server: keys and the private tier."""
        search = self.chat.search._ix if self.chat is not None else None
        if search is not None and search._db is not None:
            search._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        items = getattr(self.repo, "_items", None)
        if items is not None:
            items.checkpoint()
        out = {}
        for f in [self.path / "keys.sealed", *sorted((self.path / "private").rglob("*"))]:
            rel = f.relative_to(self.path).as_posix()
            if f.is_file() and not rel.endswith(("-wal", "-shm", ".tmp")):
                out[rel] = f.read_bytes()
        return out

    def _blocks(self) -> tuple[dict[str, bytes], list[str], dict[str, bytes]]:
        put, digests = {}, {}
        for rel, data in self._persisted().items():
            for i in range(0, max(len(data), 1), BLOCK):
                name = f"{rel}#{i // BLOCK}"
                part = data[i:i + BLOCK]
                d = hashlib.sha256(part).digest()
                digests[name] = d
                if self._sent.get(name) != d:
                    put[name] = self.vault.seal(part, b"coulomb-page/block " + name.encode())
        drop = sorted(set(self._sent) - set(digests))
        return put, drop, digests
