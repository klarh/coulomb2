"""The server's side of a web account's browser device (design C.L.7).

A web account is two devices. The server's holds the writer, publisher and
controller and posts, follows, syncs and publishes. The browser's, trusted
with the box, holds the box keyring and the messaging state; it runs in the
page, and the server only keeps what the browser hands it:

  * its private state, as named chunks sealed under the browser key (the
    server never sees that key), with one version number. A change rewrites
    only the chunks it touches, so nothing costs in proportion to history;
  * a lease: one browser at a time may change the state. Taking it ends any
    other's; every change names the lease and the version it started from,
    and is applied whole (chunks, version, and the device's signed commits)
    or refused;
  * its inbox: the browser device can't publish to the identity's
    locations, so its commits and objects are written here (served at
    /app/inbox/<account>/ for any builder) and the server's device pulls
    them and republishes, as for any inbox writer;
  * what it reads: the people (and selections: pair tags, groups, circles)
    the browser asks for, which the server's device syncs as it syncs
    follows (`Reads`, a projection of the server's app);
  * a feed of records since a cursor (the store's change log): the
    identity's own keyrings, sealed records, device keys, transfers, box
    proposals, follows and profile, and whatever arrives from the people it
    reads.

Requests and answers are CBOR (`coulomb.codec`)."""

from __future__ import annotations

import hmac
import secrets
import sqlite3
from pathlib import Path

from coulomb import layout
from coulomb.box import BOX_PROPOSAL, KEYRING, SEALED
from coulomb.codec import decode, encode
from coulomb.ids import b32, unb32
from coulomb.sync import Selection
from coulomb.transport import MirrorFetcher

CHUNK_MAX = 4 << 20  # one chunk of private state
NAME_MAX = 200
FEED_MAX = 500  # entities per feed answer (more: ask again from its cursor)
CONSUMER = "browser-device"  # (the feed's place in the store's change log: kept from there on)
LAG_MAX = 200_000  # changes a device not seen since may lag by before the log stops keeping them

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB);
CREATE TABLE IF NOT EXISTS chunks(name TEXT PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS pending(path TEXT PRIMARY KEY, data BLOB NOT NULL);
"""


class LeaseError(ValueError):
    """Not the current lease, or not the current version: take the lease again."""


def own_types() -> tuple:
    """The identity's own records the browser device mirrors: what messaging
    reads (keyrings, sealed records, device keys, transfers, proposals),
    and who it follows and how it's named (the server's device makes those)."""
    from coulomb.dm import DEVKEYS, TRANSFER
    from microblog.schema import FOLLOW, PROFILE

    return (KEYRING, SEALED, DEVKEYS, TRANSFER, BOX_PROPOSAL, FOLLOW, PROFILE)


class BrowserDevice:
    """One account's browser device state, in <account>/browser/."""

    def __init__(self, base: str | Path):
        self.dir = Path(base)
        self.inbox = self.dir / "inbox"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.dir / "state.sqlite"), isolation_level=None, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._flush_pending()  # (a change committed, its inbox files not all written yet)

    def close(self):
        self.db.close()

    # --- meta ---------------------------------------------------------------------------

    def _get(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return default if r is None else decode(r[0])

    def _set(self, k: str, v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, encode(v)))

    @property
    def version(self) -> int:
        return self._get("version", 0)

    @property
    def wid(self) -> bytes | None:
        """The browser device's writer id, once granted."""
        return self._get("wid")

    def set_wid(self, wid: bytes):
        self._set("wid", wid)

    @property
    def mailbox(self) -> bytes | None:
        """Its push mailbox on this server (wake-ups for it sync the account)."""
        return self._get("mailbox")

    def set_mailbox(self, mid: bytes):
        self._set("mailbox", mid)

    def reset(self):
        """(Revoked.) Its state, lease and what it read are gone; a new browser
        device starts from nothing."""
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM chunks")
        db.execute("DELETE FROM meta WHERE k != 'version'")  # (the version goes on: no old change applies)
        db.execute("COMMIT")
        self._set("version", self.version + 1)

    # --- the lease ------------------------------------------------------------------------

    def lease(self) -> dict:
        """Take the lease (ending any other holder's)."""
        token = secrets.token_bytes(24)
        self._set("token", token)
        sizes = {n: s for n, s in self.db.execute("SELECT name, length(data) FROM chunks ORDER BY name")}
        return {"token": token, "version": self.version, "chunks": sizes, "wid": self.wid}

    def check(self, token):
        cur = self._get("token")
        if cur is None or not isinstance(token, bytes) or not hmac.compare_digest(cur, token):
            raise LeaseError("another browser holds the lease")

    def chunks(self, token, names: list[str]) -> dict[str, bytes]:
        self.check(token)
        out = {}
        for n in names:
            r = self.db.execute("SELECT data FROM chunks WHERE name=?", (n,)).fetchone()
            if r is not None:
                out[n] = r[0]
        return out

    def change(self, token, version: int, put: dict[str, bytes], drop: list[str], files: dict[str, bytes],
               verify=None) -> int:
        """Apply a change whole, or refuse it (LeaseError, ValueError). `verify(files)`
        runs first (the server's device pulls the commits); then the chunks, the
        version and the files go in one transaction."""
        self.check(token)
        if version != self.version:
            raise LeaseError("the state changed: take the lease again")
        for n, data in put.items():
            if not (isinstance(n, str) and 0 < len(n) <= NAME_MAX and isinstance(data, bytes)
                    and len(data) <= CHUNK_MAX):
                raise ValueError("bad chunk")
        for p, data in files.items():
            if not (self._allowed(p) and isinstance(data, bytes)):
                raise ValueError(f"not a file of this device: {p}")
        if verify is not None and files:
            verify(files)
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        try:
            for n, data in put.items():
                db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?)", (n, data))
            for n in drop:
                db.execute("DELETE FROM chunks WHERE name=?", (n,))
            for p, data in files.items():
                db.execute("INSERT OR REPLACE INTO pending VALUES(?,?)", (p, data))
            self._set("version", version + 1)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        self._flush_pending()
        return version + 1

    def _allowed(self, path) -> bool:
        """The browser device's own files: its writer's commits and head, and objects."""
        if not isinstance(path, str) or ".." in path.split("/") or path.startswith("/") or "\\" in path:
            return False
        wid = self.wid
        if wid is not None and path.startswith(layout.writer_head(wid)[: -len(layout.MUTABLE_SUFFIX)]):
            return True
        return path.startswith(layout.ROOT + "o/")

    def _flush_pending(self):
        for p, data in self.db.execute("SELECT path, data FROM pending").fetchall():
            f = self.inbox / p
            f.parent.mkdir(parents=True, exist_ok=True)
            tmp = f.with_name(f.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(f)
            self.db.execute("DELETE FROM pending WHERE path=?", (p,))

    def read_inbox(self, path: str) -> bytes | None:
        return self.read_file(self.dir, path)

    @staticmethod
    def read_file(base: Path, path: str) -> bytes | None:
        """A file of the inbox in `base` (<account>/browser), or None."""
        if not isinstance(path, str) or ".." in path.split("/") or path.startswith("/") or "\\" in path:
            return None
        f = Path(base) / "inbox" / path
        return f.read_bytes() if f.is_file() else None

    def overlay(self, inner, inbox_url: str, files: dict[str, bytes]):
        """A fetcher that reads the inbox as it will be after `files`."""
        return MirrorFetcher(inner, [inbox_url], lambda p: files.get(p) or self.read_inbox(p))

    # --- what it reads --------------------------------------------------------------------

    def reads(self) -> dict[bytes, tuple[list[str], list[Selection]]]:
        """{iid: (locations, selections)} the browser asked to have read."""
        raw = self._get("reads", {})
        return {unb32(k): (v["locations"], [Selection.from_cbor(s) for s in v["selections"]]) for k, v in raw.items()}

    def set_reads(self, reads: dict) -> bool:
        """`reads`: {iid (b32 text): {"locations": [...], "selections": [selection cbor]}}."""
        clean = {}
        for key, v in reads.items():
            iid = unb32(key) if isinstance(key, str) else None
            if not (isinstance(iid, bytes) and isinstance(v, dict) and isinstance(v.get("locations"), list)
                    and isinstance(v.get("selections"), list)):
                raise ValueError("bad reads")  # noqa: TRY004 -- (a bad request, shown as one)
            for s in v["selections"]:
                Selection.from_cbor(s)  # (raises if malformed)
            clean[b32(iid)] = {"locations": [str(u) for u in v["locations"]][:4], "selections": v["selections"]}
        if clean == self._get("reads", {}):
            return False
        self._set("reads", clean)
        return True

    # --- the feed -------------------------------------------------------------------------

    def feed(self, repo, since: int, ack: bool = True) -> dict:
        """Entities for the browser's mirror store since `since` (the change
        log's seq): {"cursor", "items": [{"id", "owner", "entry", "record"}],
        "envelopes": {iid (b32 text): envelope}, "more"}. `reset`: the log no longer
        reaches back that far (or since=0): everything relevant, from scratch.
        `ack`: the browser has everything up to `since`; the log keeps the rest
        for it (a consumer of the store's change log)."""
        st, me = repo.store, repo.iid
        readers = set(self.reads())
        types = own_types()

        def wanted(e) -> bool:
            if e.owner == me:
                return not e.live or e.type in types  # (a deletion: the mirror may hold it)
            return e.owner in readers

        seq, low = st.change_seq(), st.q1("SELECT MIN(rev) FROM changes")[0]
        # what was logged after `since` is all still there (else: from scratch)
        reset = since <= 0 or since > seq or (since < seq and (low is None or low > since + 1))
        if ack:
            st.set_consumer_rev(CONSUMER, seq if reset else since)
        if reset:
            ids = [r[0] for r in st.q("SELECT id FROM entities WHERE owner=?", me)]
            for iid in readers:
                ids += [r[0] for r in st.q("SELECT id FROM entities WHERE owner=?", iid)]
            cursor, more = seq, False
            rows = ids
        else:
            log = st.q("SELECT rev, key FROM changes WHERE rev>? AND kind='entity' ORDER BY rev LIMIT ?", since,
                       FEED_MAX + 1)
            more = len(log) > FEED_MAX
            log = log[:FEED_MAX]
            cursor = log[-1][0] if more else seq
            rows = list(dict.fromkeys(k for _, k in log))
        items, owners = [], set()
        for eid in rows:
            e = st.entity(eid)
            if e is None or not wanted(e):
                continue
            items.append({"id": eid, "owner": e.owner, "entry": encode(e.entry),
                          "record": encode(e.record) if e.record is not None else None})
            owners.add(e.owner)
        envelopes = {b32(o): encode(st.envelope(o)) for o in owners | {me} if st.envelope(o) is not None}
        return {"cursor": cursor, "items": items, "envelopes": envelopes, "more": more, "reset": reset}


class Reads:
    """A projection of the server's app: the people and selections the
    browser device asked for, read along with follows (C.L.7)."""

    def __init__(self, device: BrowserDevice):
        self.device = device

    def people_to_read(self) -> dict[bytes, list[str]]:
        return {i: locs for i, (locs, _) in self.device.reads().items()}

    def selections(self, iid: bytes) -> list[Selection]:
        got = self.device.reads().get(iid)
        return list(got[1]) if got else []

    def quiet(self) -> set:
        return set()

    def after_sync(self):
        pass

    def after_publish(self):
        pass
