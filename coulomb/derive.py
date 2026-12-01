"""Incremental view derivation (design §9, §II.12).

View rules are pure functions `fn(ctx, key) -> value` registered under a rule
ID. Every read through `ctx` records a dependency:

    ctx.entity(id)                      that entity's state
    ctx.range(map, lo, hi, owner=, limit=, reverse=)
                                        query-shaped: a key added/removed/changed
                                        that could alter *this* result -- inside
                                        [lo, hi), of that owner, and (with a limit)
                                        not beyond the last row returned; a
                                        previously empty range counts too
    ctx.config(name)                    a config value (lazy=True: read but not
                                        invalidated by later changes)
    ctx.get(rule, key)                  another view, compared by value hash

Work is proportional to what changed, never to the number of memos:

  * Push marking. The store's change log (read through this engine's own
    cursor) marks directly affected memos DIRTY; marking propagates CHECK to
    transitive dependents through reverse edges, and flags the output files
    and manifests built from them. Clean memos are never visited.
  * Pull evaluation with early cutoff. A CHECK memo re-validates its derived
    inputs; if all hash the same it is clean again without recomputing.
  * Outputs. A manifest rule returns {"files": {path: [rule, key]}, "subs":
    [[rule, key], ...]}; sub-manifests let a site partition its file list so a
    new post only re-lists one partition. `sync_outputs` re-evaluates only
    flagged manifests and files and returns the changed bytes.
  * Values live in the device cache as content-addressed files (small values
    inline); memos nothing depends on are garbage-collected incrementally.
  * Indexed invalidation: range deps are bucketed by the common prefix of
    their bounds, so a key change looks up only deps whose prefix matches.

Versioning: a new rule ID is a new rule (old memos are dropped by `prune`).
A rule's `revision` can be bumped instead: old memos stay valid until their
inputs change ("future builds use the new code, cached output isn't broken");
`upgrade(rule)` forces recomputation of memos from older revisions.
"""

from __future__ import annotations

import hashlib
from typing import Callable

from .codec import decode, encode
from .ids import entity_of_key, owner_of
from .index import Entity
from .pages import mark_level
from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS memo(ns TEXT, rule TEXT, key BLOB, value BLOB, hash BLOB, state INT, rev INT,
    PRIMARY KEY(ns, rule, key));
CREATE INDEX IF NOT EXISTS memo_rev ON memo(ns, rule, rev);
CREATE TABLE IF NOT EXISTS deps(ns TEXT, rule TEXT, key BLOB, kind TEXT, map TEXT, lo BLOB, hi BLOB,
    owner BLOB, cp BLOB, mark INT, dhash BLOB);
CREATE INDEX IF NOT EXISTS deps_memo ON deps(ns, rule, key);
CREATE INDEX IF NOT EXISTS deps_entity ON deps(ns, lo) WHERE kind = 'entity';
CREATE INDEX IF NOT EXISTS deps_range ON deps(ns, map, cp) WHERE kind = 'range';
CREATE INDEX IF NOT EXISTS deps_config ON deps(ns, map) WHERE kind = 'config';
CREATE INDEX IF NOT EXISTS deps_rev ON deps(ns, map, lo) WHERE kind = 'derived';
CREATE TABLE IF NOT EXISTS outputs(ns TEXT, path TEXT, rule TEXT, key BLOB, hash BLOB, mrule TEXT, mkey BLOB,
    PRIMARY KEY(ns, path));
CREATE INDEX IF NOT EXISTS outputs_memo ON outputs(ns, rule, key);
CREATE TABLE IF NOT EXISTS manifests(ns TEXT, rule TEXT, key BLOB, hash BLOB, files BLOB, subs BLOB, root INT,
    PRIMARY KEY(ns, rule, key));
CREATE TABLE IF NOT EXISTS dirty_outputs(ns TEXT, path TEXT, PRIMARY KEY(ns, path));
CREATE TABLE IF NOT EXISTS dirty_manifests(ns TEXT, rule TEXT, key BLOB, PRIMARY KEY(ns, rule, key));
CREATE TABLE IF NOT EXISTS gc_candidates(ns TEXT, rule TEXT, key BLOB, PRIMARY KEY(ns, rule, key));
CREATE TABLE IF NOT EXISTS cas(hash BLOB PRIMARY KEY, refs INT);
"""

CLEAN, CHECK, DIRTY = 0, 1, 2
INLINE_MAX = 1024  # larger values are stored as content-addressed cache files
CP_MAX = 48  # range-dep bucket prefix length

ViewFn = Callable[["Ctx", object], object]


class CycleError(Exception):
    pass


def _h(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


def _common_prefix(a: bytes, b: bytes) -> bytes:
    n = min(len(a), len(b), CP_MAX)
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return a[:i]


class Ctx:
    """The only way a rule may read state (the store raises PurityError on
    direct reads while a rule runs)."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._store = engine.store
        self.deps: list[tuple] = []

    def entity(self, eid: bytes) -> Entity | None:
        self.deps.append(("entity", None, eid, None, None, None, None, None))
        with self._store.unguarded():
            return self._store.entity(eid)

    def range(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, *, owner: bytes | None = None,
              limit: int | None = None, reverse: bool = False, marks: int | None = None) -> list[tuple[bytes, object]]:
        """marks=j: only keys with mark_level >= j -- and only changes to such
        keys invalidate the result (a boundary index for pagination)."""
        with self._store.unguarded():
            rows = self._store.range(map_, lo, hi, owner=owner, limit=limit, reverse=reverse, marks=marks)
        dlo, dhi = lo, hi
        if limit is not None and len(rows) >= limit:
            # keys beyond the last row returned cannot change a limited result
            if reverse:
                dlo = rows[-1][0]
            else:
                dhi = rows[-1][0] + b"\x00"
        cp = _common_prefix(dlo, dhi) if dlo is not None and dhi is not None else b""
        self.deps.append(("range", map_, dlo, dhi, owner, cp, marks, None))
        return rows

    def count(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, *,
              owner: bytes | None = None) -> int:
        """Number of keys in a range (same dependency as reading it)."""
        cp = _common_prefix(lo, hi) if lo is not None and hi is not None else b""
        self.deps.append(("range", map_, lo, hi, owner, cp, None, None))
        with self._store.unguarded():
            return self._store.count(map_, lo, hi, owner=owner)

    def config(self, name: str, default=None, lazy: bool = False):
        self.deps.append(("config-lazy" if lazy else "config", name, None, None, None, None, None, None))
        with self._store.unguarded():
            return self._store.config(name, default)

    def get(self, rule: str, key=None):
        value, h = self._engine._get(rule, key)
        self.deps.append(("derived", rule, encode(key), None, None, None, None, h))
        return value


class Engine:
    def __init__(self, store: Store, rules: dict[str, ViewFn] | None = None, ns: str = "default"):
        self.store, self.ns = store, ns
        store.db.executescript(SCHEMA)
        self.rules: dict[str, tuple[ViewFn, int]] = {
            k: (v if isinstance(v, tuple) else (v, 0)) for k, v in (rules or {}).items()}
        self._fresh: dict[tuple, tuple] = {}
        self._stack: list[tuple] = []
        self.recomputed: list[tuple] = []  # (rule, key) recomputed since the last refresh (tests/metrics)
        self.visited = 0  # memos looked at since the last refresh (tests/metrics)
        if store.consumer_rev(ns) is None:
            store.set_consumer_rev(ns, store.change_rev())

    def rule(self, rule_id: str, revision: int = 0):
        def deco(fn):
            self.rules[rule_id] = (fn, revision)
            return fn

        return deco

    def _x(self, sql, *args):
        return self.store.db.execute(sql, args)

    # --- invalidation (push) ---------------------------------------------------------

    def refresh(self):
        """Consume this engine's unread change-log entries and mark what they
        affect. Cost: O(changes × matching deps + transitively marked memos)."""
        st, ns = self.store, self.ns
        self._fresh.clear()
        self.recomputed = []
        self.visited = 0
        last = st.consumer_rev(ns) or 0
        changes = st.changes_since(last)
        if not changes:
            return
        with st.tx():
            hits: set[tuple] = set()
            for _rev, kind, map_, key in changes:
                if kind == "entity":
                    hits.update(self._x("SELECT rule, key FROM deps WHERE ns=? AND kind='entity' AND lo=?",
                                        ns, key).fetchall())
                elif kind == "key":
                    try:
                        owner = owner_of(entity_of_key(key))
                    except ValueError:
                        owner = None
                    prefixes = [key[:i] for i in range(min(len(key), CP_MAX) + 1)]
                    marks = ",".join("?" * len(prefixes))
                    hits.update(self._x(
                        f"SELECT rule, key FROM deps WHERE ns=? AND kind='range' AND map=? AND cp IN ({marks}) "
                        "AND (lo IS NULL OR lo<=?) AND (hi IS NULL OR hi>?) AND (owner IS NULL OR owner=?) "
                        "AND (mark IS NULL OR mark<=?)",
                        ns, map_, *prefixes, key, key, owner, mark_level(key)).fetchall())
                elif kind == "config":
                    hits.update(self._x("SELECT rule, key FROM deps WHERE ns=? AND kind='config' AND map=?",
                                        ns, map_).fetchall())
            for rule, kb in hits:
                self._mark(rule, kb, DIRTY)
            st.set_consumer_rev(ns, changes[-1][0])
            st.prune_changes()

    def _mark(self, rule: str, kb: bytes, state: int):
        """Set a memo DIRTY/CHECK; newly marked memos propagate CHECK to their
        dependents and flag the outputs/manifests built from them."""
        ns = self.ns
        self._fresh.clear()  # values read earlier in this cycle may now be stale
        todo = [(rule, kb, state)]
        while todo:
            rule, kb, state = todo.pop()
            row = self._x("SELECT state FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, kb).fetchone()
            if row is None or row[0] >= state:
                continue
            self._x("UPDATE memo SET state=? WHERE ns=? AND rule=? AND key=?", state, ns, rule, kb)
            if row[0] != CLEAN:
                continue  # already marked: dependents were marked then
            self._x("INSERT OR IGNORE INTO dirty_outputs SELECT ns, path FROM outputs WHERE ns=? AND rule=? AND key=?",
                    ns, rule, kb)
            self._x("INSERT OR IGNORE INTO dirty_manifests SELECT ns, rule, key FROM manifests "
                    "WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
            for r, k in self._x("SELECT rule, key FROM deps WHERE ns=? AND kind='derived' AND map=? AND lo=?",
                                ns, rule, kb).fetchall():
                todo.append((r, k, CHECK))

    def touch_config(self, name: str):
        """Recompute everything that read `name`, lazily-read included (e.g. to
        roll a new template out to all pages after all)."""
        with self.store.tx():
            for r, k in self._x("SELECT rule, key FROM deps WHERE ns=? AND kind IN ('config','config-lazy') "
                                "AND map=?", self.ns, name).fetchall():
                self._mark(r, k, DIRTY)

    def upgrade(self, rule: str):
        """Force memos computed by older revisions of `rule` to recompute."""
        rev = self.rules[rule][1]
        with self.store.tx():
            for (kb,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=? AND rev<?", self.ns, rule, rev).fetchall():
                self._mark(rule, kb, DIRTY)

    # --- evaluation (pull) ---------------------------------------------------------------

    def get(self, rule: str, key=None):
        return self._get(rule, key)[0]

    def _get(self, rule: str, key):
        kb = encode(key)
        mk = (rule, kb)
        if mk in self._fresh:
            return self._fresh[mk]
        if mk in self._stack:
            raise CycleError(f"cycle through {rule}")
        if rule not in self.rules:
            raise KeyError(f"unknown view rule {rule}")
        self.visited += 1
        row = self._x("SELECT value, hash, state FROM memo WHERE ns=? AND rule=? AND key=?", self.ns, rule, kb).fetchone()
        if row is not None and (row[2] == CLEAN or (row[2] == CHECK and self._inputs_same(rule, kb))):
            if row[2] != CLEAN:
                self._x("UPDATE memo SET state=0 WHERE ns=? AND rule=? AND key=?", self.ns, rule, kb)
            out = (self._load(row[0], row[1]), row[1])
            self._fresh[mk] = out
            return out
        out = self._compute(rule, key, kb, row)
        self._fresh[mk] = out
        return out

    def _inputs_same(self, rule, kb) -> bool:
        for map_, lo, dhash in self._x("SELECT map, lo, dhash FROM deps WHERE ns=? AND rule=? AND key=? "
                                       "AND kind='derived'", self.ns, rule, kb).fetchall():
            if map_ not in self.rules or self._get(map_, decode(lo))[1] != dhash:
                return False
        return True

    def _compute(self, rule, key, kb, old_row):
        st, ns = self.store, self.ns
        fn, rev = self.rules[rule]
        self._stack.append((rule, kb))
        ctx = Ctx(self)
        st._guard += 1
        try:
            value = fn(ctx, key)
        finally:
            st._guard -= 1
            self._stack.pop()
        vb = encode(value)
        h = _h(vb)
        with st.tx():
            old_targets = {(m, lo) for m, lo in self._x(
                "SELECT map, lo FROM deps WHERE ns=? AND rule=? AND key=? AND kind='derived'", ns, rule, kb)}
            if old_row is not None and old_row[0] is None and old_row[1] != h:
                self._cas_deref(old_row[1])
            stored = vb
            if len(vb) > INLINE_MAX:
                if old_row is None or old_row[0] is not None or old_row[1] != h:
                    self._cas_ref(h, vb)
                stored = None
            self._x("INSERT OR REPLACE INTO memo VALUES(?,?,?,?,?,0,?)", ns, rule, kb, stored, h, rev)
            self._x("DELETE FROM deps WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
            deps = list(dict.fromkeys(ctx.deps))
            st.db.executemany("INSERT INTO deps VALUES(?,?,?,?,?,?,?,?,?,?,?)", [(ns, rule, kb, *d) for d in deps])
            new_targets = {(d[1], d[2]) for d in deps if d[0] == "derived"}
            for m, lo in old_targets - new_targets:
                self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, m, lo)
            if not self._stack:
                self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, rule, kb)
        self.recomputed.append((rule, key))
        return value, h

    # --- value storage -----------------------------------------------------------------

    @staticmethod
    def _cas_path(h: bytes) -> str:
        x = h.hex()
        return f"memo/{x[:2]}/{x}"

    def _cas_ref(self, h: bytes, vb: bytes):
        cur = self._x("UPDATE cas SET refs=refs+1 WHERE hash=?", h)
        if cur.rowcount == 0:
            self.store.cache.put(self._cas_path(h), vb)
            self._x("INSERT INTO cas VALUES(?,1)", h)

    def _cas_deref(self, h: bytes):
        self._x("UPDATE cas SET refs=refs-1 WHERE hash=?", h)
        if self._x("SELECT 1 FROM cas WHERE hash=? AND refs<=0", h).fetchone():
            self._x("DELETE FROM cas WHERE hash=?", h)
            self.store.cache.delete(self._cas_path(h))

    def _load(self, inline: bytes | None, h: bytes):
        if inline is not None:
            return decode(inline)
        data = self.store.cache.get(self._cas_path(h))
        if data is None or _h(data) != h:
            raise KeyError("memo value missing from cache")
        return decode(data)

    # --- outputs ---------------------------------------------------------------------------

    @staticmethod
    def _manifest(value) -> tuple[dict, list]:
        if isinstance(value, dict) and set(value) <= {"files", "subs"} and ("files" in value or "subs" in value):
            return dict(value.get("files") or {}), [list(s) for s in value.get("subs") or []]
        return dict(value), []  # plain {path: [rule, key]}

    def sync_outputs(self, root_rule: str, key=None) -> dict[str, bytes | None]:
        """Bring the output set of manifest `root_rule` up to date and return
        what changed: {path: bytes} for new/changed files, {path: None} for
        files that are gone. Only flagged manifests and files are evaluated."""
        st, ns = self.store, self.ns
        self.refresh()
        changes: dict[str, bytes | None] = {}
        kb = encode(key)
        with st.tx():
            if self._x("SELECT 1 FROM manifests WHERE ns=? AND rule=? AND key=?", ns, root_rule, kb).fetchone() is None:
                self._x("INSERT INTO manifests VALUES(?,?,?,NULL,?,?,1)", ns, root_rule, kb, encode({}), encode([]))
                self._x("INSERT OR IGNORE INTO dirty_manifests VALUES(?,?,?)", ns, root_rule, kb)
            while True:
                row = self._x("SELECT rule, key FROM dirty_manifests WHERE ns=? LIMIT 1", ns).fetchone()
                if row is None:
                    break
                self._x("DELETE FROM dirty_manifests WHERE ns=? AND rule=? AND key=?", ns, *row)
                self._apply_manifest(row[0], row[1], changes)
            for (path,) in self._x("SELECT path FROM dirty_outputs WHERE ns=?", ns).fetchall():
                self._x("DELETE FROM dirty_outputs WHERE ns=? AND path=?", ns, path)
                out = self._x("SELECT rule, key, hash FROM outputs WHERE ns=? AND path=?", ns, path).fetchone()
                if out is None:
                    continue
                value, h = self._get(out[0], decode(out[1]))
                if h != out[2]:
                    changes[path] = value.encode("utf-8") if isinstance(value, str) else value
                    self._x("UPDATE outputs SET hash=? WHERE ns=? AND path=?", h, ns, path)
        self.gc()
        return changes

    def sync_routed(self, manifests=(), files=(), deletes=()) -> dict[str, bytes | None]:
        """For a device that never evaluated the root manifest (a shallow
        device, C.D): bring up to date only the sub-manifests and files the
        app's routes name for what changed, plus anything already known here
        that the change log marked. `manifests`: [(rule, key)], evaluated and
        all their files written; `files`: [(path, rule, key)]; `deletes`:
        paths the routes decided are gone. Returns {path: bytes | None}."""
        st, ns = self.store, self.ns
        self.refresh()
        changes: dict[str, bytes | None] = {}
        with st.tx():
            for r, k in manifests:
                kb = encode(k)
                if self._x("SELECT 1 FROM manifests WHERE ns=? AND rule=? AND key=?", ns, r, kb).fetchone() is None:
                    # root=1: a seeded manifest is never dropped by a parent we don't evaluate
                    self._x("INSERT INTO manifests VALUES(?,?,?,NULL,?,?,1)", ns, r, kb, encode({}), encode([]))
                self._x("INSERT OR IGNORE INTO dirty_manifests VALUES(?,?,?)", ns, r, kb)
            for path, r, k in files:
                row = self._x("SELECT rule, key FROM outputs WHERE ns=? AND path=?", ns, path).fetchone()
                if row is None or row != (r, encode(k)):
                    self._x("INSERT OR REPLACE INTO outputs VALUES(?,?,?,?,NULL,NULL,NULL)", ns, path, r, encode(k))
                self._x("INSERT OR IGNORE INTO dirty_outputs VALUES(?,?)", ns, path)
            for path in deletes:
                self._drop_output(path, None)
                self._x("DELETE FROM dirty_outputs WHERE ns=? AND path=?", ns, path)
                changes[path] = None
            while True:
                row = self._x("SELECT rule, key FROM dirty_manifests WHERE ns=? LIMIT 1", ns).fetchone()
                if row is None:
                    break
                self._x("DELETE FROM dirty_manifests WHERE ns=? AND rule=? AND key=?", ns, *row)
                self._apply_manifest(row[0], row[1], changes)
            for (path,) in self._x("SELECT path FROM dirty_outputs WHERE ns=?", ns).fetchall():
                self._x("DELETE FROM dirty_outputs WHERE ns=? AND path=?", ns, path)
                out = self._x("SELECT rule, key, hash FROM outputs WHERE ns=? AND path=?", ns, path).fetchone()
                if out is None:
                    continue
                value, h = self._get(out[0], decode(out[1]))
                if h != out[2]:
                    changes[path] = value.encode("utf-8") if isinstance(value, str) else value
                    self._x("UPDATE outputs SET hash=? WHERE ns=? AND path=?", h, ns, path)
        self.gc()
        return changes

    def _apply_manifest(self, rule: str, kb: bytes, changes: dict):
        ns = self.ns
        row = self._x("SELECT hash, files, subs FROM manifests WHERE ns=? AND rule=? AND key=?", ns, rule, kb).fetchone()
        if row is None:
            return  # removed by its parent meanwhile
        value, h = self._get(rule, decode(kb))
        if h == row[0]:
            return
        files, subs = self._manifest(value)
        old_files, old_subs = decode(row[1]), decode(row[2])
        for path in old_files.keys() - files.keys():
            self._drop_output(path, changes, owner=(rule, kb))
        for path, (r, k) in files.items():
            if old_files.get(path) != [r, k]:
                if path in old_files:
                    self._drop_output(path, None)
                self._x("INSERT OR REPLACE INTO outputs VALUES(?,?,?,?,NULL,?,?)", ns, path, r, encode(k), rule, kb)
                self._x("INSERT OR IGNORE INTO dirty_outputs VALUES(?,?)", ns, path)
        old_sk = {encode(s) for s in old_subs}
        new_sk = {encode(s) for s in subs}
        for s in old_sk - new_sk:
            r, k = decode(s)
            self._drop_manifest(r, encode(k), changes)
        for s in new_sk - old_sk:
            r, k = decode(s)
            self._x("INSERT OR IGNORE INTO manifests VALUES(?,?,?,NULL,?,?,0)", ns, r, encode(k), encode({}), encode([]))
            self._x("INSERT OR IGNORE INTO dirty_manifests VALUES(?,?,?)", ns, r, encode(k))
        self._x("UPDATE manifests SET hash=?, files=?, subs=? WHERE ns=? AND rule=? AND key=?",
                h, encode(files), encode(subs), ns, rule, kb)

    def _drop_output(self, path: str, changes: dict | None, owner: tuple | None = None):
        """`owner`: the manifest letting go of `path`; if another manifest
        lists it by now (a post moving between pages, when the new page was
        applied first), it stays."""
        row = self._x("SELECT rule, key, mrule, mkey FROM outputs WHERE ns=? AND path=?", self.ns, path).fetchone()
        if row is None:
            return
        if owner is not None and row[2] is not None and (row[2], row[3]) != owner:
            return
        row = row[:2]
        self._x("DELETE FROM outputs WHERE ns=? AND path=?", self.ns, path)
        self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", self.ns, *row)
        if changes is not None:
            changes[path] = None

    def _drop_manifest(self, rule: str, kb: bytes, changes: dict):
        ns = self.ns
        row = self._x("SELECT files, subs FROM manifests WHERE ns=? AND rule=? AND key=? AND root=0",
                      ns, rule, kb).fetchone()
        if row is None:
            return
        for path in decode(row[0]):
            self._drop_output(path, changes, owner=(rule, kb))
        for r, k in decode(row[1]):
            self._drop_manifest(r, encode(k), changes)
        self._x("DELETE FROM manifests WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
        self._x("DELETE FROM dirty_manifests WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
        self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, rule, kb)

    def outputs(self, root_rule: str, key=None) -> dict[str, bytes]:
        """Every output file of a manifest, evaluated (O(outputs); for tests and
        render-everything callers -- incremental callers use sync_outputs)."""
        self.refresh()
        files: dict[str, bytes] = {}
        todo = [(root_rule, key)]
        while todo:
            r, k = todo.pop()
            fs, subs = self._manifest(self.get(r, k))
            for path, (fr, fk) in fs.items():
                v = self.get(fr, fk)
                files[path] = v.encode("utf-8") if isinstance(v, str) else v
            todo.extend((sr, sk) for sr, sk in subs)
        return files

    # --- garbage collection ------------------------------------------------------------

    def gc(self) -> int:
        """Delete memos nothing needs (no dependents, not an output or manifest),
        cascading to their inputs. Cost: O(candidates)."""
        ns, n = self.ns, 0
        with self.store.tx():
            while True:
                rows = self._x("SELECT rule, key FROM gc_candidates WHERE ns=? LIMIT 256", ns).fetchall()
                if not rows:
                    break
                for rule, kb in rows:
                    self._x("DELETE FROM gc_candidates WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
                    if self._x("SELECT 1 FROM deps WHERE ns=? AND kind='derived' AND map=? AND lo=? LIMIT 1",
                               ns, rule, kb).fetchone():
                        continue
                    if self._x("SELECT 1 FROM outputs WHERE ns=? AND rule=? AND key=? LIMIT 1", ns, rule, kb).fetchone():
                        continue
                    if self._x("SELECT 1 FROM manifests WHERE ns=? AND rule=? AND key=?", ns, rule, kb).fetchone():
                        continue
                    row = self._x("SELECT value, hash FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, kb).fetchone()
                    if row is None:
                        continue
                    if row[0] is None:
                        self._cas_deref(row[1])
                    for m, lo in self._x("SELECT map, lo FROM deps WHERE ns=? AND rule=? AND key=? AND kind='derived'",
                                         ns, rule, kb).fetchall():
                        self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, m, lo)
                    self._x("DELETE FROM deps WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
                    self._x("DELETE FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
                    self._fresh.pop((rule, kb), None)
                    n += 1
        return n

    def prune(self) -> int:
        """Drop memos of rules no longer registered (after renaming a rule ID).
        O(memos of those rules)."""
        ns, n = self.ns, 0
        with self.store.tx():
            for (rule,) in self._x("SELECT DISTINCT rule FROM memo WHERE ns=?", ns).fetchall():
                if rule not in self.rules:
                    for (kb,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=?", ns, rule).fetchall():
                        self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, rule, kb)
                        n += 1
            # unregistered rules can't be outputs any more
            self._x("DELETE FROM outputs WHERE ns=? AND rule NOT IN (%s)" % ",".join("?" * len(self.rules)),
                    ns, *self.rules)
        self.gc()
        return n

    # --- checking purity -----------------------------------------------------------------

    def verify(self, limit: int | None = None) -> list[tuple]:
        """Recompute clean memos from scratch and report those whose value
        differs: a rule reading something it didn't declare (time, randomness,
        globals) or a missed invalidation. For tests and debugging."""
        bad = []
        rows = self._x("SELECT rule, key, hash FROM memo WHERE ns=? AND state=0" + (" LIMIT ?" if limit else ""),
                       self.ns, *([limit] if limit else [])).fetchall()
        for rule, kb, h in rows:
            if rule not in self.rules:
                continue
            ctx = Ctx(self)
            self.store._guard += 1
            try:
                value = self.rules[rule][0](ctx, decode(kb))
            finally:
                self.store._guard -= 1
            if _h(encode(value)) != h:
                bad.append((rule, decode(kb)))
        return bad

