"""Local verified state: content in files, indexes in SQLite (design §II.12).

Content (commits, objects, tree nodes, checkpoints, envelopes, packs, rendered
site files) lives in a `Files` store at its published path -- a partial clone
of a location. SQLite holds only what can be rebuilt from those files plus
local bookkeeping:

  * indexes: commit chains, ops, entities (current archive entries), index
    emissions, checkpoint positions, object presence/erasure;
  * incremental-work queues so no operation scans the whole repository:
    `tree_dirty` (keys to fold into tree roots), `erase_queue` (values that
    may have become unreachable), `records_dirty` (record-pack chunks),
    `nodes.refs` (reference counts for node garbage collection), the change
    log (`changes`, read by derivation engines through per-consumer cursors),
    and the publication `journal` (paths changed since each target's cursor).

Atomicity: index updates are SQLite transactions; content files are written
before the index rows that reference them (content-addressed, so a crash
leaves at worst an unreferenced file), and mutable heads last.
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from contextlib import contextmanager
from typing import Iterable

from . import layout, metrics
from .codec import decode, encode
from .files import Files, HomeFiles, MemFiles
from .fold import AcceptedOp, fold
from .ids import entity_of_key, owner_of, record_objects
from .index import CORE_RULES, Entity, IndexRule
from .pages import is_boundary, mark_level
from .tree import MISSING, MissingNode, build, decode_node, node_digest, update

RECORD_CHUNK = 64  # target records per record pack (content-defined over record ids)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB);
CREATE TABLE IF NOT EXISTS identities(id BLOB PRIMARY KEY, gen INT, rev INT, digest BLOB, revoked BLOB);
CREATE TABLE IF NOT EXISTS commits(owner BLOB, writer BLOB, seq INT, digest BLOB, PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS forks(owner BLOB, writer BLOB, seq INT, body BLOB, PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS ops(op_id BLOB, owner BLOB, writer BLOB, seq INT, entity BLOB, v BLOB, body BLOB,
    PRIMARY KEY(op_id, writer, seq));
CREATE INDEX IF NOT EXISTS ops_entity ON ops(entity);
CREATE INDEX IF NOT EXISTS ops_pos ON ops(owner, writer, seq);
CREATE TABLE IF NOT EXISTS covered(owner BLOB, writer BLOB, seq INT, PRIMARY KEY(owner, writer));
CREATE TABLE IF NOT EXISTS objects(id BLOB PRIMARY KEY, kind TEXT, held INT, at INT, n INT);
CREATE TABLE IF NOT EXISTS nodes(digest BLOB PRIMARY KEY, refs INT);
CREATE INDEX IF NOT EXISTS nodes_garbage ON nodes(refs) WHERE refs <= 0;
CREATE TABLE IF NOT EXISTS entities(id BLOB PRIMARY KEY, owner BLOB, entry BLOB, src BLOB, v BLOB, vb INT);
CREATE INDEX IF NOT EXISTS entities_owner ON entities(owner);
CREATE INDEX IF NOT EXISTS entities_values ON entities(owner, v) WHERE src IS NULL AND v IS NOT NULL;
CREATE INDEX IF NOT EXISTS entities_vbounds ON entities(owner, v) WHERE src IS NULL AND vb = 1;
CREATE TABLE IF NOT EXISTS refs(obj BLOB, entity BLOB, PRIMARY KEY(obj, entity));
CREATE TABLE IF NOT EXISTS expiries(entity BLOB PRIMARY KEY, at INT, done INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS expiries_due ON expiries(at) WHERE done = 0;
CREATE INDEX IF NOT EXISTS refs_entity ON refs(entity);
CREATE TABLE IF NOT EXISTS emissions(map TEXT, key BLOB, value BLOB, entity BLOB, owner BLOB, own INT, mark INT,
    PRIMARY KEY(map, key));
CREATE INDEX IF NOT EXISTS emissions_entity ON emissions(entity);
CREATE INDEX IF NOT EXISTS emissions_owner ON emissions(map, owner, key);
CREATE INDEX IF NOT EXISTS emissions_marks ON emissions(map, key) WHERE mark >= 3;
CREATE TABLE IF NOT EXISTS tree_dirty(scope TEXT, map TEXT, key BLOB, PRIMARY KEY(scope, map, key));
CREATE TABLE IF NOT EXISTS changes(rev INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, map TEXT, key BLOB);
CREATE TABLE IF NOT EXISTS consumers(name TEXT PRIMARY KEY, rev INT);
CREATE TABLE IF NOT EXISTS checkpoints(owner BLOB, view TEXT, seq INT, digest BLOB PRIMARY KEY, pos INTEGER);
CREATE INDEX IF NOT EXISTS checkpoints_view ON checkpoints(owner, view, pos);
CREATE TABLE IF NOT EXISTS subs(id BLOB PRIMARY KEY, body BLOB);
CREATE TABLE IF NOT EXISTS sub_keys(source BLOB, sel INT, key BLOB, value BLOB, entity BLOB,
    PRIMARY KEY(source, sel, key));
CREATE INDEX IF NOT EXISTS sub_keys_entity ON sub_keys(source, entity);
CREATE INDEX IF NOT EXISTS sub_keys_key ON sub_keys(key);
CREATE TABLE IF NOT EXISTS packs(digest BLOB PRIMARY KEY, meta BLOB, objects BLOB, kind TEXT, first BLOB, last BLOB);
CREATE INDEX IF NOT EXISTS packs_range ON packs(kind, first);
CREATE TABLE IF NOT EXISTS new_nodes(digest BLOB PRIMARY KEY);
CREATE TABLE IF NOT EXISTS journal(seq INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT);
CREATE TABLE IF NOT EXISTS deferred(path TEXT PRIMARY KEY, due INT);
CREATE TABLE IF NOT EXISTS targets(name TEXT PRIMARY KEY, cursor INT);
CREATE TABLE IF NOT EXISTS erase_queue(oid BLOB PRIMARY KEY);
CREATE TABLE IF NOT EXISTS records_dirty(v BLOB PRIMARY KEY);
CREATE TABLE IF NOT EXISTS base(entity BLOB PRIMARY KEY, owner BLOB, entry BLOB);
CREATE TABLE IF NOT EXISTS scoped(op BLOB PRIMARY KEY, ok INT);
CREATE TABLE IF NOT EXISTS authored(path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS held_ranges(map TEXT, lo BLOB, hi BLOB);
CREATE TABLE IF NOT EXISTS at_home(path TEXT PRIMARY KEY);
"""


WEAK_KEEP = 200_000  # changes a weak consumer of the log may hold back (`set_consumer_rev`)


_STATE_AAD = b"coulomb/device-state/"


def _state_path(name: str) -> str:
    """(Without a vault: development, or from before.)"""
    from urllib.parse import quote

    return "device/" + quote(name, safe="")


class PurityError(RuntimeError):
    """A derivation rule read the store directly instead of through its ctx."""



def expires(record) -> int | None:
    """When a record expires (ms; its "expires", C.X.10), if it does."""
    v = record.get("expires") if isinstance(record, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else None

class Store:
    def __init__(self, path: str = ":memory:", rules: Iterable[IndexRule] = (), files: Files | None = None,
                 cache: Files | None = None, owner: bytes | None = None):
        self.path = path
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)  # (a live backup holds the lock a moment)
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA wal_autocheckpoint=256")  # (an open account's log: about 1 MB, not 4)
            self.db.execute("PRAGMA journal_size_limit=1048576")
        self.db.executescript(SCHEMA)
        if "weak" not in {r[1] for r in self.db.execute("PRAGMA table_info(consumers)")}:
            self.db.execute("ALTER TABLE consumers ADD COLUMN weak INT NOT NULL DEFAULT 0")
        self.files: Files = files if files is not None else MemFiles()
        if isinstance(self.files, HomeFiles):
            self._wire_home(self.files)
        self.cache: Files = cache if cache is not None else MemFiles()  # device-private (engine values etc.)
        self.clock = None  # (the repo's: when an object was kept)
        self._depth = 0
        self._guard = 0  # >0 while a derivation rule runs (see derive.Ctx)
        if owner is not None and self.get_meta("owner") is None:
            self.set_meta("owner", owner)
        self.owner: bytes | None = self.get_meta("owner")
        if "at" not in {r[1] for r in self.db.execute("PRAGMA table_info(objects)")}:
            self.db.execute("ALTER TABLE objects ADD COLUMN at INT")  # (when it was kept: older ones count as oldest)
            self.db.execute("ALTER TABLE objects ADD COLUMN n INT")
            for (oid,) in self.db.execute("SELECT id FROM objects WHERE kind IN ('blob', 'sealed') AND held=1").fetchall():
                data = self.files.get(self.obj_path(oid))
                self.db.execute("UPDATE objects SET n=? WHERE id=?", (len(data) if data else 0, oid))
        self.db.execute("CREATE INDEX IF NOT EXISTS objects_kept ON objects(kind, at)")
        self._anchors: dict[bytes, dict] = {}
        self.remote_nodes = None  # fetch(digest) for own nodes not held (set by a shallow Repo)
        self.materializer = None  # a shallow Repo's on-demand reader (ensure_range / ensure_entity)
        self.vault = None  # (the device's everyday vault: device state sealed at rest, `state`)
        self.keep_kinds: dict = {}  # (the app's parts' kinds of content: `coulomb.keep.register`)
        self.settings_in = None  # (() -> Items: where this device's settings are kept, when its own state isn't -- the browser device's)
        self._rejects = self.q1("SELECT 1 FROM scoped WHERE ok=0 LIMIT 1") is not None
        self._opened: dict[bytes, dict] = {}  # a few unpacked packs (history read back from them)
        # identities as last saved (`last_seen`, and the authority verified from the bytes we hold):
        # read often, changed rarely. Dropped when another connection commits (`data_version`)
        # or a transaction rolls back.
        self._seen: dict[bytes, tuple | None] = {}
        self._verified: dict[bytes, tuple[bytes, object]] = {}
        self._version = None
        self.rules: dict[str, IndexRule] = {r.name: r for r in CORE_RULES}
        for r in rules:
            self.add_rule(r)

    def close(self):
        self.db.close()

    # --- transactions / raw access -------------------------------------------

    @contextmanager
    def tx(self):
        """Nested-safe transaction: only the outermost level commits."""
        if self._depth == 0:
            with metrics.timed("db.lock_wait", db="index"):
                self.db.execute("BEGIN IMMEDIATE")
            self.files.hold()
            self.cache.hold()
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.db.execute("ROLLBACK")
                self._seen.clear()
                self._verified.clear()
                self.files.release(commit=False)  # (nothing of it written)
                self.cache.release(commit=False)
            raise
        self._depth -= 1
        if self._depth == 0:
            self.files.release()  # (the files on disk first: then the index that points at them)
            self.cache.release()
            self.db.execute("COMMIT")

    def _check(self):
        if self._guard:
            raise PurityError("derivation rules must read through ctx, not the store")

    @contextmanager
    def unguarded(self):
        g, self._guard = self._guard, 0
        try:
            yield
        finally:
            self._guard = g

    def q(self, sql, *args):
        self._check()
        return self.db.execute(sql, args).fetchall()

    def q1(self, sql, *args):
        self._check()
        return self.db.execute(sql, args).fetchone()

    # --- meta -----------------------------------------------------------------

    def get_meta(self, k, default=None):
        r = self.q1("SELECT v FROM meta WHERE k=?", k)
        return decode(r[0]) if r else default

    def set_meta(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, encode(v)))

    # --- device state (files: what a rebuilt index can't work out) ----------------

    def state(self, name: str, default=None):
        """Device state an app keeps (a choice, a place in an outbox, what's
        been sent): a file of the device's own (`cache/device/`), so a
        rebuilt index keeps it -- unlike `meta`, which is the index's. With
        the device's vault (`vault`), sealed, and named by a keyed hash of
        `name`: nothing of it in the clear, an id in the name included.
        (Before: in `meta`, or in the clear here -- moved the first time
        it's read.)"""
        data = self.cache.get(self._state_path(name))
        if data is not None:
            return decode(self._state_open(name, data))
        plain = _state_path(name)
        if self.vault is not None and (old := self.cache.get(plain)) is not None:
            v = decode(old)
        else:
            old = self.q1("SELECT v FROM meta WHERE k=?", name)
            if old is None:
                return default
            v = decode(old[0])
        self.set_state(name, v)
        self.db.execute("DELETE FROM meta WHERE k=?", (name,))
        if self.vault is not None:
            self.cache.delete(plain)
        return default if v is None else v

    def set_state(self, name: str, value):
        path = self._state_path(name)
        if value is None:
            self.cache.delete(path)
        else:
            data = encode(value)
            if self.vault is not None:
                old = self.cache.get(path)
                if old is not None and self._state_open(name, old) == data:
                    return  # (sealing again would change the file for nothing)
                data = self.vault.seal(data, _STATE_AAD + name.encode())
            self.cache.put(path, data)

    def _state_path(self, name: str) -> str:
        if self.vault is None:
            return _state_path(name)
        return "device/" + hmac.new(self.vault.name_key(b"store-state"), name.encode(), hashlib.sha256).hexdigest()

    def _state_open(self, name: str, data: bytes) -> bytes:
        return data if self.vault is None else self.vault.unseal(data, _STATE_AAD + name.encode())

    # --- files and the publication journal -------------------------------------

    def prefix(self, owner: bytes | None) -> str:
        """Path prefix for an identity's content: '' for our own, else the
        imported-evidence prefix (the layout we publish it under)."""
        return "" if owner is None or owner == self.owner else layout.source_prefix(owner)

    def read_file(self, path: str) -> bytes | None:
        self._check()
        return self.files.get(path)

    def write_file(self, path: str, data: bytes, journal: bool = True) -> bool:
        """journal=False: a copy of something already published (e.g. a tree
        node fetched from our own location) -- kept, never re-uploaded."""
        self.db.execute("DELETE FROM deferred WHERE path=?", (path,))  # wanted again
        if self.files.put(path, data):
            if journal:
                self.db.execute("INSERT INTO journal(path) VALUES(?)", (path,))
            return True
        return False

    def delete_file(self, path: str, remote: bool = False) -> bool:
        """Delete a file (journaled, so publishing deletes it from hosts too).
        remote=True journals the deletion even if we never held a copy (e.g.
        a pack a previous builder made)."""
        if self.files.delete(path) or remote:
            self.db.execute("INSERT INTO journal(path) VALUES(?)", (path,))
            return True
        return False

    def delete_later(self, path: str, due: int):
        """Delete a file once `due` (ms) has passed (`reap`): it was replaced
        (a pack) or folded into a pack (loose history), and readers holding
        an older catalog may still fetch it for a while."""
        self.db.execute("INSERT OR IGNORE INTO deferred VALUES(?,?)", (path, due))

    def reap(self, now: int) -> int:
        """Delete the deferred files that are due. O(due)."""
        rows = self.q("SELECT path FROM deferred WHERE due<=?", now)
        with self.tx():
            for (path,) in rows:
                self.db.execute("DELETE FROM deferred WHERE path=?", (path,))
                self.delete_file(path, remote=True)
        return len(rows)

    def drop_file(self, path: str):
        """Forget a local copy only (not journaled: hosts keep theirs)."""
        self.files.delete(path)

    # --- left at home (`files.HomeFiles`) ---------------------------------------------------

    def _wire_home(self, f: HomeFiles):
        db = self.db
        f.away = lambda p: db.execute("SELECT 1 FROM at_home WHERE path=?", (p,)).fetchone() is not None
        f.unaway = lambda p: db.execute("DELETE FROM at_home WHERE path=?", (p,))
        f.away_list = lambda prefix: [r[0] for r in db.execute(
            "SELECT path FROM at_home WHERE path>=? AND path<? ORDER BY path", (prefix, prefix + "\U0010ffff"))]

    BIG_KINDS = ("blob", "sealed")  # (objects: images, still sealed or not)

    def may_leave(self, path: str) -> bool:
        """Whether a published file of ours is left at home: what's big and seldom read here
        -- images, packs, the rendered site. Not what builds and views read all the time
        (records, tree nodes, commits, checkpoints: small), nor what's changed in place
        (heads, identity, the pack catalog: the store is their authority)."""
        if not path.startswith(layout.ROOT):
            return True  # (a page of the site)
        rel = path[len(layout.ROOT):]
        if rel.startswith("p/"):
            return not layout.is_mutable(path)
        if rel.startswith("o/") and self.owner is not None:
            from .ids import unb32

            try:
                oid = self.owner + unb32(rel.rsplit("/", 1)[1])
            except ValueError:
                return False
            kind = self.q1("SELECT kind FROM objects WHERE id=?", oid)
            return kind is not None and kind[0] in self.BIG_KINDS
        return False

    def leave_at_home(self, paths) -> int:
        """Stop keeping a copy of `paths` (published, and now at home): they're read from
        there (`HomeFiles.home`). Not journaled: the home keeps them. Returns how many."""
        f = self.files
        if not isinstance(f, HomeFiles) or f.home is None:
            return 0
        here = [p for p in dict.fromkeys(paths) if self.may_leave(p) and f.inner.exists(p)]
        if not here:
            return 0
        with self.tx():  # (the rows first: a crash between leaves both, never neither)
            self.db.executemany("INSERT OR IGNORE INTO at_home VALUES(?)", [(p,) for p in here])
        for p in here:
            f.inner.delete(p)
        return len(here)

    def at_home(self) -> int:
        return self.q1("SELECT COUNT(*) FROM at_home")[0]

    def journal_since(self, cursor: int) -> tuple[list[str], int]:
        """Distinct paths changed after `cursor`, and the new cursor."""
        top = self.q1("SELECT MAX(seq) FROM journal")[0] or 0
        paths = [p for (p,) in self.q("SELECT DISTINCT path FROM journal WHERE seq>?", cursor)]
        return paths, top

    def journal_paths(self, cursor: int | None) -> list[str]:
        """Distinct paths changed after `cursor` (None: every journaled path)."""
        return [p for (p,) in self.q("SELECT DISTINCT path FROM journal WHERE seq>?", cursor or 0)]

    def drop_target(self, name: str):
        """Forget a target (no longer published to): its cursor no longer
        holds back journal trimming."""
        self.db.execute("DELETE FROM targets WHERE name=?", (name,))
        low = self.q1("SELECT MIN(cursor) FROM targets")[0]
        if low is not None:
            self.db.execute("DELETE FROM journal WHERE seq<=?", (low,))

    def target_cursor(self, name: str) -> int | None:
        r = self.q1("SELECT cursor FROM targets WHERE name=?", name)
        return r[0] if r else None

    def set_target_cursor(self, name: str, cursor: int):
        self.db.execute("INSERT OR REPLACE INTO targets VALUES(?,?)", (name, cursor))
        low = self.q1("SELECT MIN(cursor) FROM targets")[0]
        self.db.execute("DELETE FROM journal WHERE seq<=?", (low,))

    # --- identities -----------------------------------------------------------

    def _identities_fresh(self):
        """Drop what's remembered about identities if another connection has committed since."""
        v = self.db.execute("PRAGMA data_version").fetchone()[0]
        if v != self._version:
            self._seen.clear()
            self._verified.clear()
            self._version = v

    def last_seen(self, iid):
        """(gen, rev, digest, revoked admin keys of that generation, digest of
        the latest recovery event, (position, prev) of the first self-recovery
        (C.P.7) or None) or None. (Shared: don't change it.)"""
        self._identities_fresh()
        if iid in self._seen:
            return self._seen[iid]
        r = self.q1("SELECT gen, rev, digest, revoked FROM identities WHERE id=?", iid)
        out = None
        if r:
            extra = decode(r[3]) if r[3] else []
            if isinstance(extra, list):  # before recovery chains: just the revoked keys
                extra = {"revoked": extra, "chain": None}
            anchor = extra.get("anchor")
            out = (r[0], r[1], r[2], extra["revoked"], extra["chain"], tuple(anchor) if anchor else None)
        self._seen[iid] = out
        return out

    def save_identity(self, auth, keep_file: bool = True):
        anchor = list(auth.anchor) if auth.anchor else None
        self.db.execute("INSERT OR REPLACE INTO identities VALUES(?,?,?,?,?)",
                        (auth.id, auth.gen, auth.rev, auth.digest,
                         encode({"revoked": sorted(auth.revoked), "chain": auth.chain, "anchor": anchor})))
        self._note_unchecked(auth)
        self.log("identity", None, auth.id)
        self._seen.pop(auth.id, None)
        self._verified.pop(auth.id, None)
        if keep_file:
            data = encode(auth.envelope)
            self.write_file(self.prefix(auth.id) + layout.IDENTITY, data)
            self.remember_authority(auth.id, data, auth)

    def _note_unchecked(self, auth) -> None:
        """When this store first saw the identity's latest self-recovery (C.P.7): the time
        that counts, not the event's own (its owner chooses that). Device state, so a
        rebuilt index keeps it."""
        import time

        name = "unchecked/" + auth.id.hex()
        last = auth.unchecked[-1] if auth.unchecked else None
        cur = self.state(name)
        if last is None:
            if cur is not None:
                self.set_state(name, None)
        elif not (isinstance(cur, dict) and cur.get("digest") == last["digest"]):
            self.set_state(name, {"digest": last["digest"], "seen": int(time.time() * 1000), "posts": 0,
                                  "counted": 0, "last": None})

    def unchecked(self, iid: bytes) -> dict | None:
        """The identity's latest self-recovery as this store saw it: {"digest", "seen" (ms,
        when first seen here), "posts", "counted" (ms), "last"} (None: none)."""
        got = self.state("unchecked/" + iid.hex())
        return got if isinstance(got, dict) else None

    def count_unchecked_post(self, iid: bytes, post: bytes, gap_ms: int, now: int) -> dict | None:
        """Count `post` (one made since the self-recovery) toward it, if it's been at least
        `gap_ms` since the last one counted here: posts in a burst count once."""
        u = self.unchecked(iid)
        if u is None or u.get("last") == post or (u.get("counted") and now - u["counted"] < gap_ms):
            return u
        u = {**u, "posts": u["posts"] + 1, "counted": now, "last": post}
        self.set_state("unchecked/" + iid.hex(), u)
        return u

    def remember_authority(self, iid: bytes, data: bytes, auth) -> None:
        """`auth` was verified from `data`, the identity file this store holds for `iid`."""
        self._identities_fresh()
        self._verified[iid] = (data, auth)

    def verified_authority(self, iid: bytes, data: bytes | None = None):
        """The authority verified from the identity file held for `iid`, if remembered
        (`data`: only if that's what's held: a fetched copy that hasn't changed)."""
        self._identities_fresh()
        hit = self._verified.get(iid)
        return hit[1] if hit is not None and (data is None or hit[0] == data) else None

    def envelope(self, iid):
        data = self.read_file(self.prefix(iid) + layout.IDENTITY)
        return decode(data) if data else None

    def authority(self, iid):
        """The verified authority of the identity file held for `iid` (None: none held, or it doesn't verify)."""
        from .identity import EVERY_LOCATION, IdentityError, verify_identity

        data = self.read_file(self.prefix(iid) + layout.IDENTITY)
        if not data:
            return None
        hit = self.verified_authority(iid, data)
        if hit is not None:
            return hit
        try:
            auth = verify_identity(decode(data), iid, served=EVERY_LOCATION)
        except (IdentityError, ValueError):
            return None
        self.remember_authority(iid, data, auth)
        return auth

    # --- objects ----------------------------------------------------------------

    def obj_path(self, oid: bytes) -> str:
        return self.prefix(owner_of(oid)) + layout.obj(oid)

    def put_object(self, oid: bytes, kind: str, data: bytes):
        self.write_file(self.obj_path(oid), data)
        self.db.execute("INSERT OR REPLACE INTO objects VALUES(?,?,1,?,?)", (oid, kind, self._now(), len(data)))

    def _now(self) -> int:
        import time

        return self.clock() if self.clock is not None else int(time.time() * 1000)

    def media_bytes(self, kind: str) -> int:
        """How much room others' images of `kind` ("blob", "sealed") take here."""
        own = self.owner or b""
        return self.q1("SELECT IFNULL(SUM(n), 0) FROM objects WHERE kind=? AND held=1 AND substr(id, 1, ?) != ?",
                       kind, len(own), own)[0]

    def forget_media(self, kind: str, before: int | None, budget: int | None) -> int:
        """Others' images held here ("blob": followed sites'; "sealed":
        messages' and circles', still sealed), dropped from this device only
        -- not journaled, so not from any site: those kept before `before`,
        then the oldest past `budget` bytes. Shown again, they're fetched
        again (while their sites have them). Returns how many."""
        own = self.owner or b""
        theirs = "kind=? AND held=1 AND substr(id, 1, ?) != ?"
        args = (kind, len(own), own)
        gone = set()
        if before is not None:
            gone |= {r[0] for r in self.q(f"SELECT id FROM objects WHERE {theirs} AND IFNULL(at, 0) < ?",  # noqa: S608
                                          *args, before)}
        if budget is not None:
            gone |= {r[0] for r in self.q(
                f"SELECT id FROM (SELECT id, SUM(IFNULL(n, 0)) OVER (ORDER BY IFNULL(at, 0) DESC, id DESC) AS s "  # noqa: S608
                f"FROM objects WHERE {theirs}) WHERE s > ?", *args, budget)}
        with self.tx():
            for oid in gone:
                self.db.execute("DELETE FROM objects WHERE id=?", (oid,))
                self.drop_file(self.obj_path(oid))
        return len(gone)

    def get_object(self, oid: bytes) -> bytes | None:
        r = self.q1("SELECT held FROM objects WHERE id=?", oid)
        if not r or not r[0]:
            return None
        data = self.files.get(self.obj_path(oid))
        if data is None and owner_of(oid) == self.owner:
            data = self.packed_record(oid)  # folded into a record pack
        return data

    def holds_object(self, oid: bytes) -> bool:
        """Whether `get_object` would have it (here, or at home), without reading it."""
        r = self.q1("SELECT held FROM objects WHERE id=?", oid)
        if not r or not r[0]:
            return False
        return self.files.exists(self.obj_path(oid)) or (owner_of(oid) == self.owner
                                                         and self.packed_record(oid) is not None)

    def has_object(self, oid: bytes) -> bool:
        """True if the object is held *or was held and has since been erased*."""
        return self.q1("SELECT 1 FROM objects WHERE id=?", oid) is not None

    def erase_object(self, oid: bytes):
        """Erasure: the bytes go, the fact that they were erased stays."""
        self.db.execute("UPDATE objects SET held=0 WHERE id=?", (oid,))
        self.delete_file(self.obj_path(oid))

    def forget_object(self, oid: bytes):
        """Drop an imported object (and its row): we no longer hold it."""
        self.db.execute("DELETE FROM objects WHERE id=?", (oid,))
        self.delete_file(self.obj_path(oid))

    def record(self, oid: bytes) -> dict | None:
        data = self.get_object(oid)
        return decode(data) if data is not None else None

    # --- tree nodes ---------------------------------------------------------------
    #
    # Own nodes are reference counted: refs = (#parent nodes held) + (#pins: cached
    # roots, retained checkpoint roots). New nodes start at 0 and gain refs as
    # parents/pins appear; `collect_nodes` deletes refs<=0 nodes and cascades, so
    # garbage collection costs O(garbage), never a full walk. Imported (source)
    # nodes live under that source's prefix and are kept as evidence.

    def node_path(self, d: bytes, scope: bytes | None = None) -> str:
        return self.prefix(scope) + layout.node(d)

    def put_node(self, data: bytes, scope: bytes | None = None, fetched: bool = False) -> bytes:
        """fetched=True: a copy of one of our own published nodes (a shallow
        device reading its trees): kept but not journaled or packed again."""
        d = node_digest(data)
        if scope is not None and scope != self.owner:
            self.write_file(self.node_path(d, scope), data)
            return d
        if self.q1("SELECT 1 FROM nodes WHERE digest=?", d) is not None and self.files.exists(self.node_path(d)):
            return d
        self.write_file(self.node_path(d), data, journal=not fetched)
        self.db.execute("INSERT OR IGNORE INTO nodes VALUES(?,0)", (d,))
        if not fetched:
            self.db.execute("INSERT OR IGNORE INTO new_nodes VALUES(?)", (d,))
        node = decode_node(data)
        if node["l"] > 0:
            for e in node["e"]:
                self._ref(e[1], +1)
        return d

    def _ref(self, d: bytes, delta: int):
        cur = self.db.execute("UPDATE nodes SET refs=refs+? WHERE digest=?", (delta, d))
        if cur.rowcount == 0:
            self.db.execute("INSERT INTO nodes VALUES(?,?)", (d, delta))

    def pin_node(self, d: bytes):
        self._ref(d, +1)

    def unpin_node(self, d: bytes):
        self._ref(d, -1)

    def fetch_node(self, d: bytes, scope: bytes | None = None, remote: bool = True) -> bytes:
        """Local copy; for our own nodes, falls back to `remote_nodes` (a
        shallow device updates trees whose untouched nodes it never fetched)."""
        self._check()
        data = self.files.get(self.node_path(d, scope))
        if data is None:
            if remote and self.remote_nodes is not None and (scope is None or scope == self.owner):
                return self.remote_nodes(d)
            raise MissingNode(d)
        return data

    def has_node(self, d: bytes, scope: bytes | None = None) -> bool:
        return self.files.exists(self.node_path(d, scope))

    def collect_nodes(self) -> int:
        """Delete own nodes nothing references (and whatever that frees)."""
        n = 0
        with self.tx():
            while True:
                rows = self.db.execute("SELECT digest FROM nodes WHERE refs<=0 LIMIT 512").fetchall()
                if not rows:
                    break
                for (d,) in rows:
                    data = self.files.get(self.node_path(d))
                    self.db.execute("DELETE FROM nodes WHERE digest=?", (d,))
                    if data is None:
                        continue
                    self.delete_file(self.node_path(d))
                    n += 1
                    node = decode_node(data)
                    if node["l"] > 0:
                        for e in node["e"]:
                            self._ref(e[1], -1)
        return n

    # --- commits / ops ----------------------------------------------------------

    def commit_path(self, owner, writer, seq) -> str:
        return self.prefix(owner) + layout.commit(writer, seq)

    def chain(self, owner, writer) -> dict[int, bytes]:
        """seq -> digest for a whole chain (O(chain); prefer commit_digest/head_seq)."""
        return {s: d for s, d in self.q("SELECT seq, digest FROM commits WHERE owner=? AND writer=?", owner, writer)}

    def commit_digest(self, owner, writer, seq) -> bytes | None:
        r = self.q1("SELECT digest FROM commits WHERE owner=? AND writer=? AND seq=?", owner, writer, seq)
        return r[0] if r else None

    def fork_seq(self, owner, writer) -> int | None:
        r = self.q1("SELECT MIN(seq) FROM forks WHERE owner=? AND writer=?", owner, writer)
        return r[0] if r else None

    def head_seq(self, owner, writer) -> int:
        r = self.q1("SELECT MAX(seq) FROM commits WHERE owner=? AND writer=?", owner, writer)
        return r[0] or 0

    def commit_body(self, owner, writer, seq) -> bytes | None:
        if self.commit_digest(owner, writer, seq) is None:
            return None
        data = self.files.get(self.commit_path(owner, writer, seq))
        if data is None and owner == self.owner:
            data = self.packed_commit(writer, seq)
        return data

    def insert_commit(self, commit: dict, digest: bytes) -> str:
        """Insert a signature-checked commit. Returns 'new', 'dup', 'fork', or 'gap'."""
        from .writer import op_entity, op_id

        owner, w, seq = commit["id"], commit["w"], commit["seq"]
        r = self.commit_digest(owner, w, seq)
        if r is not None:
            if r == digest:
                return "dup"
            self.db.execute("INSERT OR IGNORE INTO forks VALUES(?,?,?,?)", (owner, w, seq, encode(commit)))
            return "fork"
        if seq > 1:
            p = self.commit_digest(owner, w, seq - 1)
            if p is None:
                return "gap"
            if p != commit["prev"]:
                # Signed commit that does not extend our chain: equivocation.
                self.db.execute("INSERT OR IGNORE INTO forks VALUES(?,?,?,?)", (owner, w, seq, encode(commit)))
                return "fork"
        with self.tx():
            self.write_file(self.commit_path(owner, w, seq), encode(commit))
            self.db.execute("INSERT INTO commits VALUES(?,?,?,?)", (owner, w, seq, digest))
            for op in commit["ops"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO ops VALUES(?,?,?,?,?,?,?)",
                    (op_id(owner, op), owner, w, seq, op_entity(op), op.get("v"), encode(op)),
                )
        return "new"

    # --- anchors: folding on top of a signed checkpoint --------------------------
    #
    # A device may start from a verified `mine` checkpoint instead of history
    # (rule @3 makes archive entries a sufficient statistic of the ops they
    # cover, see fold.py). The anchor is that checkpoint's frontier; `base`
    # holds verified entries at the anchor (NULL entry = verified absent).
    # Ops at or below the anchor are never folded again. A *complete* anchor
    # (cold builder, anchored index rebuild) holds the whole archive, so a
    # missing base row means absent; an incomplete one (shallow writer)
    # resolves base entries on demand.

    def amend_commit(self, commit: dict, digest: bytes):
        """Replace our open head commit by a re-signed one with more ops (see
        `Repo._amend`, which folds the new ones)."""
        from .writer import op_entity, op_id

        owner, w, seq = commit["id"], commit["w"], commit["seq"]
        with self.tx():
            self.write_file(self.commit_path(owner, w, seq), encode(commit))
            self.db.execute("UPDATE commits SET digest=? WHERE owner=? AND writer=? AND seq=?", (digest, owner, w, seq))
            for op in commit["ops"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO ops VALUES(?,?,?,?,?,?,?)",
                    (op_id(owner, op), owner, w, seq, op_entity(op), op.get("v"), encode(op)),
                )

    def anchor(self, owner) -> dict[bytes, int]:
        a = self._anchors.get(owner)
        if a is None:
            a = {w: s for w, s in self.get_meta("anchor:" + owner.hex(), [])}
            self._anchors[owner] = a
        return a

    def anchor_complete(self, owner) -> bool:
        return bool(self.get_meta("anchor_complete:" + owner.hex(), True))

    def set_anchor(self, owner: bytes, cp: dict, digest: bytes, complete: bool):
        """Anchor `owner`'s fold at checkpoint `cp` (already verified). The
        frontier commits become chain bases (rows without bodies) so later
        commits link to them, and coverage starts there."""
        with self.tx():
            for w, s, d in cp["frontier"]:
                if not s:
                    continue
                cur = self.commit_digest(owner, w, s)
                if cur is None:
                    self.db.execute("INSERT INTO commits VALUES(?,?,?,?)", (owner, w, s, d))
                elif cur != d:
                    raise ValueError("signed checkpoint names a commit that conflicts with ours")
                cov = self.q1("SELECT seq FROM covered WHERE owner=? AND writer=?", owner, w)
                if cov is None or cov[0] < s:
                    self.db.execute("INSERT OR REPLACE INTO covered VALUES(?,?,?)", (owner, w, s))
            self.set_meta("anchor:" + owner.hex(), [[w, s] for w, s, _ in cp["frontier"]])
            self.set_meta("anchor_cp:" + owner.hex(), digest)
            self.set_meta("anchor_complete:" + owner.hex(), complete)
        self._anchors.pop(owner, None)

    def chain_base(self, owner, writer) -> int:
        return self.anchor(owner).get(writer, 0)

    def set_base(self, eid: bytes, entry: dict | None):
        self.db.execute("INSERT OR REPLACE INTO base VALUES(?,?,?)",
                        (eid, owner_of(eid), None if entry is None else encode(entry)))

    def base(self, eid: bytes) -> tuple[bool, dict | None]:
        """(known, entry) of an entity at the anchor."""
        owner = owner_of(eid)
        if not self.anchor(owner):
            return True, None
        r = self.q1("SELECT entry FROM base WHERE entity=?", eid)
        if r is None:
            return self.anchor_complete(owner), None
        return True, (decode(r[0]) if r[0] is not None else None)

    def unresolved(self, owner: bytes, eids) -> list[bytes]:
        """Entities whose base entry an incomplete anchor doesn't know yet."""
        if not self.anchor(owner) or self.anchor_complete(owner):
            return []
        return [e for e in eids if self.q1("SELECT 1 FROM base WHERE entity=?", e) is None]

    def pending_entities(self, owner: bytes, limits: dict[bytes, int]) -> set[bytes]:
        """Entities with ops above current coverage (what the next advance folds)."""
        out = set()
        for w, s in limits.items():
            c = self.q1("SELECT seq FROM covered WHERE owner=? AND writer=?", owner, w)
            out |= {e for (e,) in self.q("SELECT DISTINCT entity FROM ops WHERE owner=? AND writer=? AND seq>? "
                                         "AND seq<=?", owner, w, c[0] if c else 0, s)}
        return out

    # --- fold with coverage ------------------------------------------------------

    def covered(self, owner) -> dict[bytes, int]:
        return {w: s for w, s in self.q("SELECT writer, seq FROM covered WHERE owner=?", owner)}

    def advance(self, owner: bytes, limits: dict[bytes, int], scopes: dict | None = None) -> set[bytes]:
        """Move the covered frontier for `owner` toward `limits` (per-writer
        accepted seq), refolding affected entities. Returns changed entity ids.

        A writer's coverage is capped below any op the builder can't account
        for, so a checkpoint never claims coverage it doesn't have and its
        archive stays a sufficient statistic (Appendix A.10, fold.py):
          * the op whose value would become current but isn't held;
          * an edit whose entity has no covered create (an orphan) -- it is
            covered once the create is;
          * a scoped writer's op whose value (and so its type) isn't held."""
        old = self.covered(owner)
        anchor = self.anchor(owner)
        target = dict(limits)
        for w in old:
            target.setdefault(w, 0)
        for w, s in anchor.items():
            target[w] = max(target.get(w, 0), s)
        while True:
            affected = set()
            for w in set(old) | set(target):
                a, b = sorted((old.get(w, 0), target.get(w, 0)))
                if a != b:
                    for (e,) in self.q(
                        "SELECT DISTINCT entity FROM ops WHERE owner=? AND writer=? AND seq>? AND seq<=?", owner, w, a, b
                    ):
                        affected.add(e)
            states, cap = {}, None
            for e in sorted(affected):
                entry, cap = self._fold_entity(owner, e, target, scopes)
                if cap is not None:
                    break
                states[e] = entry
            if cap is None:
                break
            w, s = cap
            target[w] = max(min(target[w], s), anchor.get(w, 0))
        changed = set()
        with self.tx():
            for w, s in target.items():
                self.db.execute("INSERT OR REPLACE INTO covered VALUES(?,?,?)", (owner, w, s))
                if owner == self.owner and s > old.get(w, 0):
                    # values introduced by newly covered ops may be superseded already
                    self.db.execute("INSERT OR IGNORE INTO erase_queue SELECT v FROM ops WHERE owner=? AND writer=? "
                                    "AND seq>? AND seq<=? AND v IS NOT NULL", (owner, w, old.get(w, 0), s))
            for e, entry in states.items():
                self._first_hold(owner, e)
                if self.set_entity(e, entry, None):
                    changed.add(e)
        return changed

    def refold(self, owner: bytes, eids, scopes: dict | None = None) -> set[bytes]:
        """Refold entities at current coverage (e.g. after their base entry was
        resolved or the anchor moved). Returns changed entity ids."""
        cov, changed = self.covered(owner), set()
        with self.tx():
            for e in eids:
                entry, _cap = self._fold_entity(owner, e, cov, scopes)
                self._first_hold(owner, e)
                if self.set_entity(e, entry, None):
                    changed.add(e)
        return changed

    def held(self, eid: bytes) -> bool:
        return self.q1("SELECT 1 FROM entities WHERE id=? AND src IS NULL", eid) is not None

    def _first_hold(self, owner: bytes, e: bytes):
        """An incomplete anchor's cached tree roots are the anchor checkpoint's
        trees (C.D). Before an entity is first held, its emissions are set to
        its entry there without marking trees, so a fold marks only the real
        change (an edit's old tag key is retracted from the tree)."""
        if owner != self.owner or not self.anchor(owner) or self.anchor_complete(owner) or self.held(e):
            return
        known, b = self.base(e)
        if known and b is not None and (b["s"] != "live" or self.has_object(b["v"])):
            self.set_entity(e, b, None, silent=True)

    def _fold_entity(self, owner, e, limits, scopes=None):
        """(entry, cap): cap = (writer, seq) to lower coverage to, or None."""
        anchor = self.anchor(owner)
        known, base = self.base(e)
        ops = []
        for oid, w, seq, body in self.q("SELECT op_id, writer, seq, body FROM ops WHERE entity=? AND owner=?", e, owner):
            if seq <= anchor.get(w, 0) or seq > limits.get(w, 0):
                continue
            op = decode(body)
            scope = (scopes or {}).get(w)
            if scope is not None:
                ok = self._scope_ok(oid, op, scope)
                if ok is None:
                    return None, (w, seq - 1)
                if not ok:
                    continue
            elif self._rejects and self.q1("SELECT 1 FROM scoped WHERE op=? AND ok=0", oid):
                continue  # decided while the writer was scoped (e.g. it has since been retired)
            ops.append((AcceptedOp(op, w, oid), seq))
        entry = fold([o for o, _ in ops], base)
        if entry is None:
            orphans = sorted((seq, w) for o, seq in ops if o.op["op"] == "edit")
            if orphans and known:
                seq, w = orphans[0]
                return None, (w, seq - 1)
        elif entry["s"] == "live" and not self.has_object(entry["v"]):
            for o, seq in ops:
                if o.op_id == entry["op"]:
                    return entry, (o.writer, seq - 1)
        return entry, None

    def _scope_ok(self, oid: bytes, op: dict, scope: dict) -> bool | None:
        """Is a scoped writer's op within its grant? None = can't tell yet (the
        value isn't held). Decided once, when first folded, and remembered."""
        if op["op"] == "delete":
            return bool(scope.get("delete"))
        r = self.q1("SELECT ok FROM scoped WHERE op=?", oid)
        if r is not None:
            return bool(r[0])
        if not self.has_object(op["v"]):
            return None
        rec = self.record(op["v"])
        t = rec.get("type") if isinstance(rec, dict) else None
        ok = isinstance(t, str) and any(t == p or (p.endswith("*") and t.startswith(p[:-1]))
                                        for p in scope.get("types", []))
        self.db.execute("INSERT OR REPLACE INTO scoped VALUES(?,?)", (oid, int(ok)))
        self._rejects = self._rejects or not ok
        return ok

    # --- entities and index emissions -------------------------------------------

    def entity(self, eid: bytes) -> Entity | None:
        r = self.q1("SELECT owner, entry, src FROM entities WHERE id=?", eid)
        if r is None and self.materializer is not None and owner_of(eid) == self.owner:
            self.materializer.ensure_entity(eid)  # a shallow device: learn it from the anchor
            r = self.q1("SELECT owner, entry, src FROM entities WHERE id=?", eid)
        if r is None:
            return None
        entry = decode(r[1])
        rec = self.record(entry["v"]) if entry["s"] == "live" else None
        if entry["s"] == "live":
            at = self.q1("SELECT at FROM expiries WHERE entity=?", eid)
            if at is not None and at[0] <= self._now():
                entry, rec = {**entry, "s": "expired"}, None  # (gone, as far as anything here shows)
        return Entity(eid, r[0], entry, rec, r[2])

    def expire(self, now: int) -> list[bytes]:
        """Entities past their record's `expires` (C.X.10): rules that read them
        are told (they're no longer live), and others' records and images are
        dropped from this device (not journaled: no site's). Returns our own
        expired entities, still live (for the author's device to delete)."""
        due = self.q("SELECT entity FROM expiries WHERE at <= ? AND done = 0", now)
        own = []
        if not due:  # (no write transaction for nothing: this runs at every sync)
            return own
        with self.tx():
            for (eid,) in due:
                if owner_of(eid) == self.owner:
                    own.append(eid)
                    continue
                self.db.execute("UPDATE expiries SET done=1 WHERE entity=?", (eid,))
                r = self.q1("SELECT v FROM entities WHERE id=?", eid)
                rec = self.record(r[0]) if r and r[0] else None
                gone = [r[0]] if r and r[0] else []
                gone += record_objects(rec)
                for oid in gone:
                    if owner_of(oid) == self.owner:
                        continue
                    self.db.execute("DELETE FROM objects WHERE id=?", (oid,))
                    self.drop_file(self.obj_path(oid))
                self.log("entity", None, eid)
        return own

    def set_entity(self, eid: bytes, entry: dict | None, src: bytes | None, silent: bool = False,
                   log: bool = True) -> bool:
        """Set (or remove, if entry is None) an entity's state and re-emit its
        index entries. Returns True if anything changed. silent=True: the
        state the cached tree roots already hold (a shallow device learning
        an entity it didn't hold): emissions change, trees aren't marked.
        log=False (with silent): nothing changed at all, we only learned it --
        derivation engines aren't told either."""
        r = self.q1("SELECT entry, src, v FROM entities WHERE id=?", eid)
        new = None if entry is None else (encode(entry), src)
        if (None if r is None else (r[0], r[1])) == new:
            return False
        owner = owner_of(eid)
        v = entry["v"] if entry is not None and entry["s"] == "live" else None
        with self.tx():
            if entry is None:
                self.db.execute("DELETE FROM entities WHERE id=?", (eid,))
            else:
                self.db.execute("INSERT OR REPLACE INTO entities VALUES(?,?,?,?,?,?)",
                                (eid, owner, new[0], src, v, int(v is not None and is_boundary(v, RECORD_CHUNK))))
            # objects referenced by current state (value + embeds): what erasure
            # must keep; anything that loses its last reference is queued
            old_refs = [o for (o,) in self.db.execute("SELECT obj FROM refs WHERE entity=?", (eid,))]
            self.db.execute("DELETE FROM refs WHERE entity=?", (eid,))
            if v is not None:
                self.db.execute("INSERT OR IGNORE INTO refs VALUES(?,?)", (v, eid))
                rec = self.record(v)
                for o in record_objects(rec):
                    self.db.execute("INSERT OR IGNORE INTO refs VALUES(?,?)", (o, eid))
            self.db.execute("DELETE FROM expiries WHERE entity=?", (eid,))
            if v is not None and expires(rec) is not None:
                self.db.execute("INSERT INTO expiries(entity, at) VALUES(?,?)", (eid, expires(rec)))
            if owner == self.owner and src is None and log:
                for o in old_refs:
                    self.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (o,))
                for x in {r[2] if r else None, v} - {None}:
                    self.db.execute("INSERT OR IGNORE INTO records_dirty VALUES(?)", (x,))
            if log:
                self.log("entity", None, eid)
            self.reindex(eid, silent=silent, log=log)
        return True

    def referenced(self, oid: bytes) -> bool:
        return self.q1("SELECT 1 FROM refs WHERE obj=? LIMIT 1", oid) is not None

    def reindex(self, eid: bytes, maps: Iterable[str] | None = None, silent: bool = False, log: bool = True):
        ent = self.entity(eid)
        maps = set(maps) if maps is not None else set(self.rules)
        new = {}
        if ent is not None:
            for name in maps:
                for k, v in self.rules[name].fn(ent):
                    if entity_of_key(k) != eid:
                        raise ValueError(f"index {name} emitted a key not ending in its entity id")
                    new[(name, k)] = encode(v)
        own = 1 if ent is not None and ent.src is None else 0
        old, was_own = {}, 0
        for m, k, v, o in self.q("SELECT map, key, value, own FROM emissions WHERE entity=?", eid):
            if m in maps:
                old[(m, k)] = v
                was_own |= o
        with self.tx():
            for mk in old.keys() - new.keys():
                self.db.execute("DELETE FROM emissions WHERE map=? AND key=?", mk)
                if log:
                    self._key_changed(mk, own or was_own, silent)
            for mk, v in new.items():
                if old.get(mk) != v:
                    self.db.execute(
                        "INSERT OR REPLACE INTO emissions VALUES(?,?,?,?,?,?,?)",
                        (*mk, v, eid, owner_of(eid), own, mark_level(mk[1]))
                    )
                    if log:
                        self._key_changed(mk, own or was_own, silent)

    def _key_changed(self, mk, own, silent=False):
        self.log("key", *mk)
        if silent:
            return
        self.db.execute("INSERT OR IGNORE INTO tree_dirty VALUES('all',?,?)", mk)
        if own:
            self.db.execute("INSERT OR IGNORE INTO tree_dirty VALUES('own',?,?)", mk)

    def add_rule(self, rule: IndexRule):
        """Register an app index rule; re-emits for all entities if new/changed."""
        self.rules[rule.name] = rule
        versions = self.get_meta("rule_versions", {})
        if versions.get(rule.name) != rule.version:
            with self.tx():
                for (eid,) in self.q("SELECT id FROM entities"):
                    self.reindex(eid, [rule.name])
                versions[rule.name] = rule.version
                self.set_meta("rule_versions", versions)

    def range(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, owner: bytes | None = None,
              limit: int | None = None, reverse: bool = False, marks: int | None = None):
        """Local (already verified) index range read: [(key, value)]. marks=j
        returns only keys with mark_level >= j (page boundaries of target 2**j).
        On a shallow device, own keys not held yet are first read from the
        signed trees (`materializer`), so the result is complete."""
        self._check()
        if self.materializer is not None and (owner is None or owner == self.owner):
            self.materializer.ensure_range(map_, lo, hi, limit, reverse, marks)
        sql = "SELECT key, value FROM emissions WHERE map=?"
        args: list = [map_]
        if marks is not None:
            sql += " AND mark>=?"
            args.append(marks)
        if lo is not None:
            sql += " AND key>=?"
            args.append(lo)
        if hi is not None:
            sql += " AND key<?"
            args.append(hi)
        if owner is not None:
            sql += " AND owner=?"
            args.append(owner)
        sql += " ORDER BY key" + (" DESC" if reverse else "")
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [(k, decode(v)) for k, v in self.db.execute(sql, args)]

    def count(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, owner: bytes | None = None) -> int:
        self._check()
        own_n = None
        if self.materializer is not None and (owner is None or owner == self.owner):
            own_n = self.materializer.count(map_, lo, hi)  # from the trees' counts, or None
        sql, args = "SELECT COUNT(*) FROM emissions WHERE map=?", [map_]
        if own_n is not None:
            if owner is not None:
                return own_n
            sql += " AND owner!=?"
            args.append(self.owner)
        for cond, v in (("key>=?", lo), ("key<?", hi), ("owner=?", owner)):
            if v is not None:
                sql += " AND " + cond
                args.append(v)
        return self.db.execute(sql, args).fetchone()[0] + (own_n or 0)

    # --- held ranges (shallow devices) -----------------------------------------
    #
    # [lo, hi) of an own index whose keys at the anchor's trees are all present
    # locally: held entities' emissions, plus "learned" rows for entities not
    # held (exactly the tree's entries, never marked dirty). Kept exact across
    # anchor moves by diffing the held intervals (Repo._merge_head).

    def held_intervals(self, map_: str) -> list[tuple[bytes, bytes | None]]:
        return sorted(self.q("SELECT lo, hi FROM held_ranges WHERE map=?", map_), key=lambda x: x[0])

    def range_held(self, map_: str, lo: bytes, hi: bytes | None) -> bool:
        for a, b in self.held_intervals(map_):
            if a <= lo and (b is None or (hi is not None and hi <= b)):
                return True
        return False

    def add_held(self, map_: str, lo: bytes, hi: bytes | None):
        """Add [lo, hi) to the held set of `map_`, merging overlapping intervals."""
        ivs = self.held_intervals(map_) + [(lo, hi)]
        ivs.sort(key=lambda x: x[0])
        merged: list[list] = []
        for a, b in ivs:
            if merged and (merged[-1][1] is None or a <= merged[-1][1]):
                if merged[-1][1] is not None and (b is None or b > merged[-1][1]):
                    merged[-1][1] = b
            else:
                merged.append([a, b])
        self.db.execute("DELETE FROM held_ranges WHERE map=?", (map_,))
        self.db.executemany("INSERT INTO held_ranges VALUES(?,?,?)", [(map_, a, b) for a, b in merged])

    def drop_held(self, map_: str):
        """Forget the held set of `map_` and the learned rows in it."""
        self.db.execute("DELETE FROM held_ranges WHERE map=?", (map_,))
        self.db.execute("DELETE FROM emissions WHERE map=? AND owner=? AND entity NOT IN "
                        "(SELECT id FROM entities)", (map_, self.owner))

    def learn_emission(self, map_: str, key: bytes, value, log: bool = False) -> bool:
        """Record an own tree entry of an entity we don't hold (value=MISSING:
        it left the tree). Held entities' rows are theirs; returns whether a
        row was added, changed or removed."""
        eid = entity_of_key(key)
        if self.held(eid):
            return False
        changed = False
        if value is MISSING:
            cur = self.db.execute("DELETE FROM emissions WHERE map=? AND key=?", (map_, key))
            changed = cur.rowcount > 0
        else:
            vb = encode(value)
            r = self.q1("SELECT value FROM emissions WHERE map=? AND key=?", map_, key)
            changed = r is None or r[0] != vb
            if changed:
                self.db.execute("INSERT OR REPLACE INTO emissions VALUES(?,?,?,?,?,?,?)",
                                (map_, key, vb, eid, owner_of(eid), 1, mark_level(key)))
        if changed and log:
            self.log("key", map_, key)
        return changed

    def build_root(self, map_: str, own: bool = False) -> bytes:
        """Authenticated tree root over an index: own entities only (the `mine`
        view) or everything held (`full`). Incremental from the last root."""
        scope = "own" if own else "all"
        meta = f"root:{scope}:{map_}"
        cached = self.get_meta(meta)
        with self.tx():
            if cached is not None and (self.has_node(cached) or (own and self.remote_nodes is not None)):
                changes = {}
                for (k,) in self.q("SELECT key FROM tree_dirty WHERE scope=? AND map=?", scope, map_):
                    r = self.q1("SELECT value, own FROM emissions WHERE map=? AND key=?", map_, k)
                    changes[k] = decode(r[0]) if r is not None and (r[1] or not own) else MISSING
                root = update(cached, changes, self.fetch_node, self.put_node)
            else:
                sql = "SELECT key, value FROM emissions WHERE map=?" + (" AND own=1" if own else "") + " ORDER BY key"
                root = build([(k, decode(v)) for k, v in self.db.execute(sql, (map_,))], self.put_node)
            self.db.execute("DELETE FROM tree_dirty WHERE scope=? AND map=?", (scope, map_))
            if root != cached:
                self.pin_node(root)  # the cached root is a GC root until replaced
                if cached is not None:
                    self.unpin_node(cached)
                self.set_meta(meta, root)
        return root

    # --- change log (read by derivation engines through cursors) -------------------

    def log(self, kind: str, map_: str | None, key: bytes | None):
        self.db.execute("INSERT INTO changes(kind, map, key) VALUES(?,?,?)", (kind, map_, key))

    def changes_since(self, rev: int):
        return self.q("SELECT rev, kind, map, key FROM changes WHERE rev>? ORDER BY rev", rev)

    def change_rev(self) -> int:
        return self.q1("SELECT MAX(rev) FROM changes")[0] or 0

    def oldest_change(self) -> int | None:
        """The oldest change still in the log (None: it's empty)."""
        return self.q1("SELECT MIN(rev) FROM changes")[0]

    def change_seq(self) -> int:
        """The last change ever logged (pruning the log doesn't lower it)."""
        r = self.q1("SELECT seq FROM sqlite_sequence WHERE name='changes'")
        return r[0] if r else 0

    def consumer_rev(self, name: str) -> int | None:
        r = self.q1("SELECT rev FROM consumers WHERE name=?", name)
        return r[0] if r else None

    def set_consumer_rev(self, name: str, rev: int, weak: bool = False):
        """A reader's place in the log. A weak one (private readers, which
        may be locked for long) holds back pruning by at most `WEAK_KEEP`
        changes: further behind, it finds the gap and reads everything again."""
        self.db.execute("INSERT OR REPLACE INTO consumers(name, rev, weak) VALUES(?,?,?)", (name, rev, int(weak)))

    def drop_consumer(self, name: str):
        self.db.execute("DELETE FROM consumers WHERE name=?", (name,))

    def lost_changes(self, rev: int) -> bool:
        """Were changes after `rev` pruned (so a reader there missed some)?"""
        seq = self.change_seq()
        return seq > rev and (self.oldest_change() or seq + 1) > rev + 1

    def prune_changes(self):
        """Drop log entries every consumer has seen (all, if none): weak
        consumers count only within `WEAK_KEEP` of the newest."""
        strong = self.q1("SELECT MIN(rev) FROM consumers WHERE weak=0")[0]
        weak = self.q1("SELECT MIN(rev) FROM consumers WHERE weak=1")[0]
        if weak is not None:
            weak = max(weak, self.change_seq() - WEAK_KEEP)
        lows = [x for x in (strong, weak) if x is not None]
        if not lows:
            self.db.execute("DELETE FROM changes")
        else:
            self.db.execute("DELETE FROM changes WHERE rev<=?", (min(lows),))

    def set_config(self, name: str, value):
        if self.get_meta("config:" + name) != value:
            with self.tx():
                self.set_meta("config:" + name, value)
                self.log("config", name, None)

    def config(self, name: str, default=None):
        return self.get_meta("config:" + name, default)

    # --- checkpoints ------------------------------------------------------------

    # Checkpoints are content-addressed files; several publishers may sign
    # siblings (same seq). `pos` orders the ones this device adopted or built:
    # the latest is the head of our local chain (v4, C.D).

    def checkpoint_path(self, owner, view, digest) -> str:
        return self.prefix(owner) + layout.view_checkpoint(view, digest)

    def save_checkpoint(self, cp: dict, digest: bytes, adopt: bool = True):
        """Store a verified checkpoint; `adopt` makes it our latest for its view."""
        known = self.q1("SELECT pos FROM checkpoints WHERE digest=?", digest)
        if known is None:
            self.write_file(self.checkpoint_path(cp["id"], cp["view"], digest), encode(cp))
            self.db.execute("INSERT INTO checkpoints VALUES(?,?,?,?,NULL)", (cp["id"], cp["view"], cp["seq"], digest))
        if adopt:
            top = self.q1("SELECT MAX(pos) FROM checkpoints WHERE owner=? AND view=?", cp["id"], cp["view"])[0]
            cur = self.q1("SELECT digest FROM checkpoints WHERE owner=? AND view=? AND pos=?", cp["id"], cp["view"],
                          top) if top is not None else None
            if cur is None or cur[0] != digest:
                self.db.execute("UPDATE checkpoints SET pos=? WHERE digest=?", ((top or 0) + 1, digest))

    def _cp(self, owner, view, digest):
        data = self.files.get(self.checkpoint_path(owner, view, digest))
        return decode(data) if data else None

    def latest_checkpoint(self, owner, view="mine"):
        r = self.q1("SELECT digest FROM checkpoints WHERE owner=? AND view=? AND pos IS NOT NULL ORDER BY pos DESC "
                    "LIMIT 1", owner, view)
        return (self._cp(owner, view, r[0]), r[0]) if r else (None, None)

    def recent_checkpoints(self, owner, view, n):
        """Our last n adopted checkpoints of a view, newest first."""
        return [self._cp(owner, view, d) for (d,) in self.q(
            "SELECT digest FROM checkpoints WHERE owner=? AND view=? AND pos IS NOT NULL ORDER BY pos DESC LIMIT ?",
            owner, view, n)]

    def checkpoint_back(self, owner, view, n):
        """The adopted checkpoint n positions before our latest (retention), or None."""
        r = self.q("SELECT digest FROM checkpoints WHERE owner=? AND view=? AND pos IS NOT NULL ORDER BY pos DESC "
                   "LIMIT 1 OFFSET ?", owner, view, n)
        return self._cp(owner, view, r[0][0]) if r else None

    def checkpoint_by_digest(self, digest):
        r = self.q1("SELECT owner, view FROM checkpoints WHERE digest=?", digest)
        return self._cp(r[0], r[1], digest) if r else None

    # --- packs ----------------------------------------------------------------------

    def add_pack(self, digest: bytes, data: bytes, meta: dict, objects: list):
        from .pack import pack_path

        self.write_file(pack_path(digest), data)
        meta = {**meta, "size": len(data)}
        self.db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?,?,?)",
                        (digest, encode(meta), encode(objects), meta.get("kind"), meta.get("first"), meta.get("last")))

    def delete_pack(self, digest: bytes, due: int | None = None):
        """Drop a pack from the catalog; its file goes now, or at `due` (ms) if
        readers holding the old catalog may still want it."""
        from .pack import pack_path

        self.db.execute("DELETE FROM packs WHERE digest=?", (digest,))
        self._opened.pop(digest, None)
        if due is None:
            self.delete_file(pack_path(digest), remote=True)
        else:
            self.delete_later(pack_path(digest), due)

    def packs(self, kinds: Iterable[str] | None = None) -> list[tuple[bytes, dict]]:
        """(digest, meta) of held packs, optionally of some kinds (meta["size"] is the byte size)."""
        if kinds is None:
            return [(d, decode(m)) for d, m in self.q("SELECT digest, meta FROM packs")]
        kinds = list(kinds)
        return [(d, decode(m)) for d, m in self.q(
            f"SELECT digest, meta FROM packs WHERE kind IN ({','.join('?' * len(kinds))})", *kinds)]

    def _unpacked(self, digest: bytes) -> dict:
        """{key: item bytes} of one of our packs (records by id, commits by
        (writer, seq)); a few stay open, since reads cluster."""
        got = self._opened.pop(digest, None)
        if got is None:
            from .ids import object_id
            from .pack import open_pack

            data = self.pack_data(digest)
            got = {}
            if data is not None:
                for kind, b in open_pack(data):
                    if kind == "record":
                        got[object_id(self.owner, "record", b)] = b
                    elif kind == "commit":
                        c = decode(b)
                        got[(c["w"], c["seq"])] = b
        self._opened[digest] = got
        while len(self._opened) > 8:
            self._opened.pop(next(iter(self._opened)))
        return got

    def packed_record(self, oid: bytes) -> bytes | None:
        """One of our records from the record pack whose id range holds it."""
        for (d,) in self.q("SELECT digest FROM packs WHERE kind='records' AND first<=? AND last>=?", oid, oid):
            data = self._unpacked(d).get(oid)
            if data is not None:
                return data
        return None

    def packed_commit(self, writer: bytes, seq: int) -> bytes | None:
        from .pack import COMMIT_BLOCK

        d = self.get_meta(f"commitblock:{writer.hex()}:{(seq - 1) // COMMIT_BLOCK}")
        return self._unpacked(d).get((writer, seq)) if d else None

    def pack_objects(self, digest: bytes) -> list:
        r = self.q1("SELECT objects FROM packs WHERE digest=?", digest)
        return decode(r[0]) if r else []

    def pack_data(self, digest: bytes) -> bytes | None:
        from .pack import pack_path

        return self.files.get(pack_path(digest))
