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

import sqlite3
from contextlib import contextmanager
from typing import Iterable

from . import layout
from .codec import decode, encode
from .files import Files, MemFiles
from .fold import AcceptedOp, fold
from .ids import entity_of_key, owner_of
from .index import CORE_RULES, Entity, IndexRule
from .pages import is_boundary, mark_level
from .tree import MISSING, MissingNode, build, node_digest, update

RECORD_CHUNK = 64  # target records per record pack (content-defined over record ids)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB);
CREATE TABLE IF NOT EXISTS identities(id BLOB PRIMARY KEY, gen INT, rev INT, digest BLOB);
CREATE TABLE IF NOT EXISTS commits(owner BLOB, writer BLOB, seq INT, digest BLOB, PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS forks(owner BLOB, writer BLOB, seq INT, body BLOB, PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS ops(op_id BLOB, owner BLOB, writer BLOB, seq INT, entity BLOB, v BLOB, body BLOB,
    PRIMARY KEY(op_id, writer, seq));
CREATE INDEX IF NOT EXISTS ops_entity ON ops(entity);
CREATE INDEX IF NOT EXISTS ops_pos ON ops(owner, writer, seq);
CREATE TABLE IF NOT EXISTS covered(owner BLOB, writer BLOB, seq INT, PRIMARY KEY(owner, writer));
CREATE TABLE IF NOT EXISTS objects(id BLOB PRIMARY KEY, kind TEXT, held INT);
CREATE TABLE IF NOT EXISTS nodes(digest BLOB PRIMARY KEY, refs INT);
CREATE INDEX IF NOT EXISTS nodes_garbage ON nodes(refs) WHERE refs <= 0;
CREATE TABLE IF NOT EXISTS entities(id BLOB PRIMARY KEY, owner BLOB, entry BLOB, src BLOB, v BLOB, vb INT);
CREATE INDEX IF NOT EXISTS entities_owner ON entities(owner);
CREATE INDEX IF NOT EXISTS entities_values ON entities(owner, v) WHERE src IS NULL AND v IS NOT NULL;
CREATE INDEX IF NOT EXISTS entities_vbounds ON entities(owner, v) WHERE src IS NULL AND vb = 1;
CREATE TABLE IF NOT EXISTS refs(obj BLOB, entity BLOB, PRIMARY KEY(obj, entity));
CREATE INDEX IF NOT EXISTS refs_entity ON refs(entity);
CREATE TABLE IF NOT EXISTS emissions(map TEXT, key BLOB, value BLOB, entity BLOB, owner BLOB, own INT, mark INT,
    PRIMARY KEY(map, key));
CREATE INDEX IF NOT EXISTS emissions_entity ON emissions(entity);
CREATE INDEX IF NOT EXISTS emissions_owner ON emissions(map, owner, key);
CREATE INDEX IF NOT EXISTS emissions_marks ON emissions(map, key) WHERE mark >= 3;
CREATE TABLE IF NOT EXISTS tree_dirty(scope TEXT, map TEXT, key BLOB, PRIMARY KEY(scope, map, key));
CREATE TABLE IF NOT EXISTS changes(rev INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, map TEXT, key BLOB);
CREATE TABLE IF NOT EXISTS consumers(name TEXT PRIMARY KEY, rev INT);
CREATE TABLE IF NOT EXISTS checkpoints(owner BLOB, view TEXT, seq INT, digest BLOB, PRIMARY KEY(owner, view, seq));
CREATE INDEX IF NOT EXISTS checkpoints_digest ON checkpoints(digest);
CREATE TABLE IF NOT EXISTS subs(id BLOB PRIMARY KEY, body BLOB);
CREATE TABLE IF NOT EXISTS sub_keys(source BLOB, sel INT, key BLOB, value BLOB, entity BLOB,
    PRIMARY KEY(source, sel, key));
CREATE INDEX IF NOT EXISTS sub_keys_entity ON sub_keys(source, entity);
CREATE TABLE IF NOT EXISTS packs(digest BLOB PRIMARY KEY, meta BLOB, objects BLOB, kind TEXT, first BLOB, last BLOB);
CREATE INDEX IF NOT EXISTS packs_range ON packs(kind, first);
CREATE TABLE IF NOT EXISTS new_nodes(digest BLOB PRIMARY KEY);
CREATE TABLE IF NOT EXISTS journal(seq INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT);
CREATE TABLE IF NOT EXISTS targets(name TEXT PRIMARY KEY, cursor INT);
CREATE TABLE IF NOT EXISTS erase_queue(oid BLOB PRIMARY KEY);
CREATE TABLE IF NOT EXISTS records_dirty(v BLOB PRIMARY KEY);
"""


class PurityError(RuntimeError):
    """A derivation rule read the store directly instead of through its ctx."""


class Store:
    def __init__(self, path: str = ":memory:", rules: Iterable[IndexRule] = (), files: Files | None = None,
                 cache: Files | None = None, owner: bytes | None = None):
        self.path = path
        self.db = sqlite3.connect(path, isolation_level=None)
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.files: Files = files if files is not None else MemFiles()
        self.cache: Files = cache if cache is not None else MemFiles()  # device-private (engine values etc.)
        self._depth = 0
        self._guard = 0  # >0 while a derivation rule runs (see derive.Ctx)
        if owner is not None and self.get_meta("owner") is None:
            self.set_meta("owner", owner)
        self.owner: bytes | None = self.get_meta("owner")
        self.rules: dict[str, IndexRule] = {r.name: r for r in CORE_RULES}
        for r in rules:
            self.add_rule(r)

    # --- transactions / raw access -------------------------------------------

    @contextmanager
    def tx(self):
        """Nested-safe transaction: only the outermost level commits."""
        if self._depth == 0:
            self.db.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.db.execute("ROLLBACK")
            raise
        self._depth -= 1
        if self._depth == 0:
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

    # --- files and the publication journal -------------------------------------

    def prefix(self, owner: bytes | None) -> str:
        """Path prefix for an identity's content: '' for our own, else the
        imported-evidence prefix (the layout we publish it under)."""
        return "" if owner is None or owner == self.owner else layout.source_prefix(owner)

    def read_file(self, path: str) -> bytes | None:
        self._check()
        return self.files.get(path)

    def write_file(self, path: str, data: bytes) -> bool:
        if self.files.put(path, data):
            self.db.execute("INSERT INTO journal(path) VALUES(?)", (path,))
            return True
        return False

    def delete_file(self, path: str) -> bool:
        if self.files.delete(path):
            self.db.execute("INSERT INTO journal(path) VALUES(?)", (path,))
            return True
        return False

    def journal_since(self, cursor: int) -> tuple[list[str], int]:
        """Distinct paths changed after `cursor`, and the new cursor."""
        top = self.q1("SELECT MAX(seq) FROM journal")[0] or 0
        paths = [p for (p,) in self.q("SELECT DISTINCT path FROM journal WHERE seq>?", cursor)]
        return paths, top

    def target_cursor(self, name: str) -> int | None:
        r = self.q1("SELECT cursor FROM targets WHERE name=?", name)
        return r[0] if r else None

    def set_target_cursor(self, name: str, cursor: int):
        self.db.execute("INSERT OR REPLACE INTO targets VALUES(?,?)", (name, cursor))
        low = self.q1("SELECT MIN(cursor) FROM targets")[0]
        self.db.execute("DELETE FROM journal WHERE seq<=?", (low,))

    # --- identities -----------------------------------------------------------

    def last_seen(self, iid):
        r = self.q1("SELECT gen, rev, digest FROM identities WHERE id=?", iid)
        return tuple(r) if r else None

    def save_identity(self, auth, keep_file: bool = True):
        self.db.execute("INSERT OR REPLACE INTO identities VALUES(?,?,?,?)", (auth.id, auth.gen, auth.rev, auth.digest))
        if keep_file:
            self.write_file(self.prefix(auth.id) + layout.IDENTITY, encode(auth.envelope))

    def envelope(self, iid):
        data = self.read_file(self.prefix(iid) + layout.IDENTITY)
        return decode(data) if data else None

    # --- objects ----------------------------------------------------------------

    def obj_path(self, oid: bytes) -> str:
        return self.prefix(owner_of(oid)) + layout.obj(oid)

    def put_object(self, oid: bytes, kind: str, data: bytes):
        self.write_file(self.obj_path(oid), data)
        self.db.execute("INSERT OR REPLACE INTO objects VALUES(?,?,1)", (oid, kind))

    def get_object(self, oid: bytes) -> bytes | None:
        r = self.q1("SELECT held FROM objects WHERE id=?", oid)
        if not r or not r[0]:
            return None
        return self.files.get(self.obj_path(oid))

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

    def put_node(self, data: bytes, scope: bytes | None = None) -> bytes:
        d = node_digest(data)
        if scope is not None and scope != self.owner:
            self.write_file(self.node_path(d, scope), data)
            return d
        if self.q1("SELECT 1 FROM nodes WHERE digest=?", d) is not None and self.files.exists(self.node_path(d)):
            return d
        self.write_file(self.node_path(d), data)
        self.db.execute("INSERT OR IGNORE INTO nodes VALUES(?,0)", (d,))
        self.db.execute("INSERT OR IGNORE INTO new_nodes VALUES(?)", (d,))
        node = decode(data)
        if node.get("l", 0) > 0:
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

    def fetch_node(self, d: bytes, scope: bytes | None = None) -> bytes:
        self._check()
        data = self.files.get(self.node_path(d, scope))
        if data is None:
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
                    node = decode(data)
                    if node.get("l", 0) > 0:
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
        return self.files.get(self.commit_path(owner, writer, seq))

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

    # --- fold with coverage ------------------------------------------------------

    def covered(self, owner) -> dict[bytes, int]:
        return {w: s for w, s in self.q("SELECT writer, seq FROM covered WHERE owner=?", owner)}

    def advance(self, owner: bytes, limits: dict[bytes, int]) -> set[bytes]:
        """Move the covered frontier for `owner` toward `limits` (per-writer
        accepted seq), refolding affected entities. A writer's coverage is capped
        below any op whose resulting current value is not available locally (a
        builder must not claim coverage it can't index). Returns changed entity ids."""
        old = self.covered(owner)
        target = dict(limits)
        for w in old:
            target.setdefault(w, 0)
        while True:
            affected = set()
            for w in set(old) | set(target):
                a, b = sorted((old.get(w, 0), target.get(w, 0)))
                if a != b:
                    for (e,) in self.q(
                        "SELECT DISTINCT entity FROM ops WHERE owner=? AND writer=? AND seq>? AND seq<=?", owner, w, a, b
                    ):
                        affected.add(e)
            states, capped = {}, False
            for e in affected:
                entry, win = self._fold_entity(owner, e, target)
                if entry and entry["s"] == "live" and not self.has_object(entry["v"]):
                    w, s = win
                    target[w] = min(target[w], s - 1)
                    capped = True
                    break
                states[e] = entry
            if not capped:
                break
        changed = set()
        with self.tx():
            for w, s in target.items():
                self.db.execute("INSERT OR REPLACE INTO covered VALUES(?,?,?)", (owner, w, s))
                if owner == self.owner and s > old.get(w, 0):
                    # values introduced by newly covered ops may be superseded already
                    self.db.execute("INSERT OR IGNORE INTO erase_queue SELECT v FROM ops WHERE owner=? AND writer=? "
                                    "AND seq>? AND seq<=? AND v IS NOT NULL", (owner, w, old.get(w, 0), s))
            for e, entry in states.items():
                if self.set_entity(e, entry, None):
                    changed.add(e)
        return changed

    def _fold_entity(self, owner, e, limits):
        ops = []
        for oid, w, seq, body in self.q("SELECT op_id, writer, seq, body FROM ops WHERE entity=? AND owner=?", e, owner):
            if seq <= limits.get(w, 0):
                ops.append((AcceptedOp(decode(body), w, oid), seq))
        entry = fold([o for o, _ in ops])
        win = None
        if entry is not None:
            for o, seq in ops:
                if o.op_id == entry["op"]:
                    win = (o.writer, seq)
                    break
        return entry, win

    # --- entities and index emissions -------------------------------------------

    def entity(self, eid: bytes) -> Entity | None:
        r = self.q1("SELECT owner, entry, src FROM entities WHERE id=?", eid)
        if r is None:
            return None
        entry = decode(r[1])
        rec = self.record(entry["v"]) if entry["s"] == "live" else None
        return Entity(eid, r[0], entry, rec, r[2])

    def set_entity(self, eid: bytes, entry: dict | None, src: bytes | None) -> bool:
        """Set (or remove, if entry is None) an entity's state and re-emit its
        index entries. Returns True if anything changed."""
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
                for emb in (rec or {}).get("embeds") or []:
                    if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                        self.db.execute("INSERT OR IGNORE INTO refs VALUES(?,?)", (emb["id"], eid))
            if owner == self.owner and src is None:
                for o in old_refs:
                    self.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (o,))
                for x in {r[2] if r else None, v} - {None}:
                    self.db.execute("INSERT OR IGNORE INTO records_dirty VALUES(?)", (x,))
            self.log("entity", None, eid)
            self.reindex(eid)
        return True

    def referenced(self, oid: bytes) -> bool:
        return self.q1("SELECT 1 FROM refs WHERE obj=? LIMIT 1", oid) is not None

    def reindex(self, eid: bytes, maps: Iterable[str] | None = None):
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
                self._key_changed(mk, own or was_own)
            for mk, v in new.items():
                if old.get(mk) != v:
                    self.db.execute(
                        "INSERT OR REPLACE INTO emissions VALUES(?,?,?,?,?,?,?)",
                        (*mk, v, eid, owner_of(eid), own, mark_level(mk[1]))
                    )
                    self._key_changed(mk, own or was_own)

    def _key_changed(self, mk, own):
        self.log("key", *mk)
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
        returns only keys with mark_level >= j (page boundaries of target 2**j)."""
        self._check()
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
        sql, args = "SELECT COUNT(*) FROM emissions WHERE map=?", [map_]
        for cond, v in (("key>=?", lo), ("key<?", hi), ("owner=?", owner)):
            if v is not None:
                sql += " AND " + cond
                args.append(v)
        return self.db.execute(sql, args).fetchone()[0]

    def build_root(self, map_: str, own: bool = False) -> bytes:
        """Authenticated tree root over an index: own entities only (the `mine`
        view) or everything held (`full`). Incremental from the last root."""
        scope = "own" if own else "all"
        meta = f"root:{scope}:{map_}"
        cached = self.get_meta(meta)
        with self.tx():
            if cached is not None and self.has_node(cached):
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

    def consumer_rev(self, name: str) -> int | None:
        r = self.q1("SELECT rev FROM consumers WHERE name=?", name)
        return r[0] if r else None

    def set_consumer_rev(self, name: str, rev: int):
        self.db.execute("INSERT OR REPLACE INTO consumers VALUES(?,?)", (name, rev))

    def drop_consumer(self, name: str):
        self.db.execute("DELETE FROM consumers WHERE name=?", (name,))

    def prune_changes(self):
        """Drop log entries every registered consumer has seen (all, if none)."""
        low = self.q1("SELECT MIN(rev) FROM consumers")[0]
        if low is None:
            self.db.execute("DELETE FROM changes")
        else:
            self.db.execute("DELETE FROM changes WHERE rev<=?", (low,))

    def set_config(self, name: str, value):
        if self.get_meta("config:" + name) != value:
            with self.tx():
                self.set_meta("config:" + name, value)
                self.log("config", name, None)

    def config(self, name: str, default=None):
        return self.get_meta("config:" + name, default)

    # --- checkpoints ------------------------------------------------------------

    def checkpoint_path(self, owner, view, seq) -> str:
        return self.prefix(owner) + layout.view_checkpoint(view, seq)

    def save_checkpoint(self, cp: dict, digest: bytes):
        if self.q1("SELECT 1 FROM checkpoints WHERE owner=? AND view=? AND seq=?", cp["id"], cp["view"], cp["seq"]):
            return
        self.write_file(self.checkpoint_path(cp["id"], cp["view"], cp["seq"]), encode(cp))
        self.db.execute("INSERT OR IGNORE INTO checkpoints VALUES(?,?,?,?)", (cp["id"], cp["view"], cp["seq"], digest))

    def _cp(self, owner, view, seq):
        data = self.files.get(self.checkpoint_path(owner, view, seq))
        return decode(data) if data else None

    def latest_checkpoint(self, owner, view="mine"):
        r = self.q1("SELECT seq, digest FROM checkpoints WHERE owner=? AND view=? ORDER BY seq DESC LIMIT 1",
                    owner, view)
        return (self._cp(owner, view, r[0]), r[1]) if r else (None, None)

    def recent_checkpoints(self, owner, view, n):
        return [self._cp(owner, view, s) for (s,) in self.q(
            "SELECT seq FROM checkpoints WHERE owner=? AND view=? ORDER BY seq DESC LIMIT ?", owner, view, n)]

    def checkpoint_by_seq(self, owner, view, seq):
        if self.q1("SELECT 1 FROM checkpoints WHERE owner=? AND view=? AND seq=?", owner, view, seq) is None:
            return None
        return self._cp(owner, view, seq)

    def checkpoint_by_digest(self, digest):
        r = self.q1("SELECT owner, view, seq FROM checkpoints WHERE digest=?", digest)
        return self._cp(*r) if r else None

    # --- packs ----------------------------------------------------------------------

    def add_pack(self, digest: bytes, data: bytes, meta: dict, objects: list):
        from .pack import pack_path

        self.write_file(pack_path(digest), data)
        meta = {**meta, "size": len(data)}
        self.db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?,?,?)",
                        (digest, encode(meta), encode(objects), meta.get("kind"), meta.get("first"), meta.get("last")))

    def delete_pack(self, digest: bytes):
        from .pack import pack_path

        self.db.execute("DELETE FROM packs WHERE digest=?", (digest,))
        self.delete_file(pack_path(digest))

    def packs(self, kinds: Iterable[str] | None = None) -> list[tuple[bytes, dict]]:
        """(digest, meta) of held packs, optionally of some kinds (meta["size"] is the byte size)."""
        if kinds is None:
            return [(d, decode(m)) for d, m in self.q("SELECT digest, meta FROM packs")]
        kinds = list(kinds)
        return [(d, decode(m)) for d, m in self.q(
            f"SELECT digest, meta FROM packs WHERE kind IN ({','.join('?' * len(kinds))})", *kinds)]

    def pack_objects(self, digest: bytes) -> list:
        r = self.q1("SELECT objects FROM packs WHERE digest=?", digest)
        return decode(r[0]) if r else []

    def pack_data(self, digest: bytes) -> bytes | None:
        from .pack import pack_path

        return self.files.get(pack_path(digest))
