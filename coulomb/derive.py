"""Incremental derivation (design §9, §II.12, C.X): the build system apps are
written in.

Rules are pure functions registered under an id. Every read through `ctx`
records a dependency:

    ctx.entity(id)                      a public entity's state
    ctx.range(map, lo, hi, owner=, limit=, reverse=, marks=)
                                        a range of one of the core's maps (the
                                        public store's): a key added, removed or
                                        changed that could alter *this* result --
                                        inside [lo, hi), of that owner, and (with
                                        a limit) not beyond the last row returned;
                                        a previously empty range counts too
    ctx.count(map, lo, hi, owner=)      the same dependency, for a count
    ctx.identity(iid)                   an identity's current authority
    ctx.item(id)                        a private item (`coulomb.items`)
    ctx.scan(map, prefix, ...)          a range of a map this engine builds
    ctx.lookup(map, key)                one entry of such a map
    ctx.config(name)                    a config value (lazy=True: read but not
                                        invalidated by later changes)
    ctx.get(rule, key)                  another view, compared by value hash

Three kinds of built item (C.X.1):

  * a **value**: a view rule `fn(ctx, key) -> value`, pulled (`get`) and
    memoized;
  * an **index**: an index rule `fn(ctx, dkey) -> [(key tuple, value)]`,
    called once per key of its *domain* (each private item of an app, each
    public entity with a key in a range of a core map, or each group of
    another index's entries). Its entries are materialized into the map
    named by the rule, diffed per domain key, and their changes invalidate
    whatever scanned them -- so indexes chain. Built eagerly (`build`),
    read by `scan`, `count` and `lookup`;
  * a **file**: a view rule listed by a manifest rule ({"files": {path:
    [rule, key]}, "subs": [[rule, key], ...]}), materialized into the
    publication target by `sync_outputs`.

Work is proportional to what changed, never to the number of memos:

  * Push marking. The change logs (the public store's, and the private
    items store's) are read through this engine's own cursors; they mark
    directly affected memos DIRTY; marking propagates CHECK to transitive
    dependents through reverse edges, and flags the outputs, manifests and
    index memos built from them. Clean memos are never visited.
  * Pull evaluation with early cutoff. A CHECK memo re-validates its derived
    inputs; if all hash the same it is clean again without recomputing.
  * Indexed invalidation: range and scan dependencies are bucketed by the
    common prefix of their bounds, so a key change looks up only the
    dependencies whose prefix matches.

**Books** (C.X.3): where an engine keeps its memos, dependencies and built
maps. A plain book is the public store's database and cache. A sealed book
lives in the private tier: memo keys, entity, item and identity ids are
keyed hashes (the key itself sealed beside it); values and built entries
are sealed; change hashes are keyed; range dependencies on public maps
have their bounds sealed and are found by keyed hashes of key prefixes; a
built map's key elements are hashed, except integers (times), which keep
their order.

Versioning: a new rule ID is a new rule (old memos are dropped by `prune`).
A rule's `revision` can be bumped instead: old memos stay valid until their
inputs change ("future builds use the new code, cached output isn't broken");
`upgrade(rule)` forces recomputation of memos from older revisions. An index
rule's new revision rebuilds all of its entries.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass

from .codec import decode, encode
from .ids import ckey, entity_of_key, owner_of, prefix_range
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
CREATE INDEX IF NOT EXISTS deps_state ON deps(ns, map, lo) WHERE kind = 'state';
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
CREATE TABLE IF NOT EXISTS imap(ns TEXT, map TEXT, key BLOB, value BLOB, dkey BLOB, PRIMARY KEY(ns, map, key, dkey));
CREATE INDEX IF NOT EXISTS imap_memo ON imap(ns, map, dkey);
CREATE TABLE IF NOT EXISTS dirty_indexes(ns TEXT, rule TEXT, key BLOB, PRIMARY KEY(ns, rule, key));
CREATE TABLE IF NOT EXISTS index_revs(ns TEXT, rule TEXT, rev INT, PRIMARY KEY(ns, rule));
"""
# columns added since the first schema (ALTERed into older databases)
COLUMNS = {"memo": [("ks", "BLOB")], "deps": [("sb", "BLOB"), ("cpl", "INT")]}
LATER_INDEXES = """
CREATE INDEX IF NOT EXISTS deps_id ON deps(ns, kind, lo) WHERE kind IN ('item', 'identity');
CREATE INDEX IF NOT EXISTS deps_scan ON deps(ns, map, cp) WHERE kind = 'scan';
CREATE INDEX IF NOT EXISTS deps_cpl ON deps(ns, map, cpl) WHERE kind = 'range' AND sb IS NOT NULL;
"""

CLEAN, CHECK, DIRTY = 0, 1, 2
INLINE_MAX = 1024  # (plain book) larger values are stored as content-addressed cache files
CP_MAX = 48  # range-dep bucket prefix length
ROUNDS_MAX = 64  # times one index memo may be rebuilt in one build before it's called a cycle
CHUNK = 256  # index memos built in one transaction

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


def _after(key: bytes) -> bytes:
    """The smallest key greater than every key starting with `key`'s elements."""
    return key + b"\xff"


# --- books -----------------------------------------------------------------------------------


class Book:
    """A plain book: memos, dependencies and built maps as they are, in the
    public store's database (content-addressed values in its cache)."""

    sealed = False

    def __init__(self, db, tx, cache=None):
        self.db, self._tx, self.cache = db, tx, cache

    @contextmanager
    def tx(self):
        with self._tx():
            yield

    def ref(self, x) -> bytes:
        """How an entity, item or identity id is kept in a dependency."""
        return x

    def mk(self, kb: bytes) -> bytes:
        """How a memo key (encoded) is kept."""
        return kb

    def ks(self, kb: bytes) -> bytes | None:
        """The memo key itself, kept beside `mk` when that doesn't say it."""
        return None

    def vh(self, vb: bytes) -> bytes:
        """A value's change hash (early cutoff)."""
        return _h(vb)

    def seal(self, b: bytes) -> bytes:
        return b

    def unseal(self, b: bytes) -> bytes:
        return b

    def elem(self, e):
        return e

    def key(self, t) -> bytes:
        """A built map's key, from a tuple (or one element)."""
        t = t if isinstance(t, tuple) else (t,)
        return ckey(*(self.elem(e) for e in t))

    def cp(self, prefix: bytes) -> bytes:
        """A range dependency's bucket, as kept (sealed: keyed)."""
        return prefix


class SealedBook(Book):
    """A sealed book (C.X.3): in the private tier, under `vault` (None: the
    plaintext development mode; ids are still keyed hashes) and keyed hashes
    under `key`."""

    sealed = True
    AAD = b"coulomb/derive"

    def __init__(self, db, tx, key: bytes, vault=None):
        super().__init__(db, tx)
        self._k, self.vault = key, vault

    def h(self, b: bytes) -> bytes:
        return hmac.new(self._k, b, hashlib.sha256).digest()[:16]

    def ref(self, x) -> bytes:
        return self.h(encode(x))

    def mk(self, kb: bytes) -> bytes:
        return self.h(kb)

    def ks(self, kb: bytes) -> bytes:
        return self.seal(kb)

    def vh(self, vb: bytes) -> bytes:
        return hmac.new(self._k, b"value:" + vb, hashlib.sha256).digest()

    def seal(self, b: bytes) -> bytes:
        return self.vault.seal(b, self.AAD) if self.vault is not None else b

    def unseal(self, b: bytes) -> bytes:
        return self.vault.unseal(b, self.AAD) if self.vault is not None else b

    def elem(self, e):
        if isinstance(e, int) and not isinstance(e, bool):
            return e
        return self.h(encode(e))

    def cp(self, prefix: bytes) -> bytes:
        return self.h(b"cp:" + prefix)


# --- domains of index rules ---------------------------------------------------------------------


@dataclass(frozen=True)
class Items:
    """Each private item of an app (`coulomb.items`; app None: every item)."""

    app: str | None = None


@dataclass(frozen=True)
class Entities:
    """Each public entity with a key in [prefix...] of a core map."""

    map: str
    prefix: bytes = b""


@dataclass(frozen=True)
class Groups:
    """Each group of another index's entries: `of(value)` is the group key
    (a tuple, which must be its entries' key prefix: it's checked)."""

    map: str
    of: Callable[[object], tuple | None]


@dataclass
class IndexRule:
    fn: Callable
    rev: int
    domain: Items | Entities | Groups
    background: bool  # built a batch at a time (`build(budget=)`), e.g. a search index


# --- the context --------------------------------------------------------------------------------


class Ctx:
    """The only way a rule may read state (the stores raise PurityError on
    direct reads while a rule runs)."""

    def __init__(self, engine: Engine):
        self._engine = engine
        self._store = engine.store
        self._book = engine.book
        self.deps: list[tuple] = []

    def _dep(self, kind, map_=None, lo=None, hi=None, owner=None, cp=None, mark=None, dhash=None, sb=None, cpl=None):
        self.deps.append((kind, map_, lo, hi, owner, cp, mark, dhash, sb, cpl))

    def entity(self, eid: bytes) -> Entity | None:
        self._dep("entity", lo=self._book.ref(eid))
        with self._store.unguarded():
            return self._store.entity(eid)

    def _range_dep(self, map_, lo, hi, owner, marks):
        b = self._book
        cp = _common_prefix(lo, hi) if lo is not None and hi is not None else b""
        if b.sealed:  # (bounds sealed; found by the keyed hash of their common prefix)
            self._dep("range", map_, None, None, None, b.cp(cp), marks, None,
                      b.seal(encode([lo, hi, owner])), len(cp))
        else:
            self._dep("range", map_, lo, hi, owner, cp, marks)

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
        self._range_dep(map_, dlo, dhi, owner, marks)
        return rows

    def count(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, *,
              owner: bytes | None = None) -> int:
        """Number of keys in a range of a core map (same dependency as reading it)."""
        self._range_dep(map_, lo, hi, owner, None)
        with self._store.unguarded():
            return self._store.count(map_, lo, hi, owner=owner)

    def config(self, name: str, default=None, lazy: bool = False):
        self._dep("config-lazy" if lazy else "config", name)
        src = self._engine.items if self._engine.items is not None else self._store
        with src.unguarded():
            return src.config(name, default)

    def identity(self, iid: bytes):
        """The identity's authority, as the engine's `identities` reads it (None: unknown)."""
        self._dep("identity", lo=self._book.ref(iid))
        with self._store.unguarded():
            return self._engine.identities(iid)

    def state(self, set_: str, key, default=None):
        """This device's private state for `key` in `set_` (`Items.state`)."""
        items = self._engine.items
        if items is None:
            raise RuntimeError("this engine has no private items")
        with items.unguarded():
            self._dep("state", set_, items.h(key))
            return items.state(set_, key, default)

    def item(self, iid: bytes) -> dict | None:
        """A private item (None: not held, or not yet)."""
        items = self._engine.items
        if items is None:
            raise RuntimeError("this engine has no private items")
        h = self._book.ref(iid)  # (= the items' own keyed hash of it: the book shares their key)
        self._dep("item", lo=h)
        return self._engine._item(h)

    def scan(self, map_: str, prefix=(), *, after=None, before=None, limit: int | None = None,
             reverse: bool = False) -> list[tuple[bytes, object]]:
        """[(place, value)] of a built map: the entries under `prefix` (a
        tuple), from `after` (inclusive) to `before` (exclusive) -- each a
        tuple continuing the prefix, or a place (bytes) as returned -- in key
        order (`reverse`: from the end). A place is the entry's key as kept:
        a cursor, and in a sealed book nothing more."""
        lo, hi = self._engine._bounds(prefix, after, before)
        rows = self._engine._imap_range(map_, lo, hi, limit, reverse)
        dlo, dhi = lo, hi
        if limit is not None and len(rows) >= limit:
            if reverse:
                dlo = rows[-1][0]
            else:
                dhi = rows[-1][0] + b"\x00"
        self._dep("scan", map_, dlo, dhi, None, _common_prefix(dlo, dhi))
        return rows

    def count_in(self, map_: str, prefix=(), *, after=None, before=None) -> int:
        """How many entries `scan` would return (same dependency)."""
        lo, hi = self._engine._bounds(prefix, after, before)
        self._dep("scan", map_, lo, hi, None, _common_prefix(lo, hi))
        return self._engine._imap_count(map_, lo, hi)

    def lookup(self, map_: str, key):
        """One entry of a built map by its whole key (a tuple), or None."""
        k = self._book.key(key)
        self._dep("scan", map_, k, k + b"\x00", None, _common_prefix(k, k + b"\x00"))
        return self._engine._imap_get(map_, k)

    def get(self, rule: str, key=None):
        value, h = self._engine._get(rule, key)
        self._dep("derived", rule, self._book.mk(encode(key)), dhash=h)
        return value


# --- the engine ---------------------------------------------------------------------------------


class Engine:
    """`store`: the public store (its entities, maps and change log). `book`:
    where this engine keeps its work (default: plainly, in the store).
    `items`: a private items store (with a sealed book). `identities`: iid ->
    authority, for `ctx.identity` (default: the store's identity files, verified)."""

    def __init__(self, store: Store, rules: dict[str, ViewFn] | None = None, ns: str = "default", *,
                 book: Book | None = None, items=None, identities=None):
        self.store, self.ns, self.items = store, ns, items
        self.identities = identities if identities is not None else store.authority
        self.book = book if book is not None else Book(store.db, store.tx, store.cache)
        if items is not None and not self.book.sealed:
            raise ValueError("an engine over private items keeps a sealed book (`items.book()`)")
        db = self.book.db
        db.executescript(SCHEMA)
        for table, cols in COLUMNS.items():
            have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}  # (fixed names)
            for col, typ in cols:
                if col not in have:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
        db.executescript(LATER_INDEXES)
        self.rules: dict[str, tuple[ViewFn, int]] = {
            k: (v if isinstance(v, tuple) else (v, 0)) for k, v in (rules or {}).items()}
        self.indexes: dict[str, IndexRule] = {}
        self._shared: set[tuple[str, bytes]] = set()  # entry keys two domain keys held during a build
        self._icache: dict[tuple, dict | None] = {}  # items opened since the last refresh
        self._fresh: dict[tuple, tuple] = {}
        self._stack: list[tuple] = []
        self.recomputed: list[tuple] = []  # (rule, key) recomputed since the last refresh (tests/metrics)
        self._lost: set[bytes] = set()  # (memo values whose files were lost: written again when computed)
        self.visited = 0  # memos looked at since the last refresh (tests/metrics)
        # This engine's place in the public store's change log: a sealed
        # engine's (private: its tier may stay locked for long) is a weak
        # consumer, holding back pruning only so far; if the store pruned past
        # it, what read the store is checked again (`_rescan`).
        if store.consumer_rev(ns) is None:
            store.set_consumer_rev(ns, store.change_seq(), weak=self.book.sealed)
        if items is not None and items.consumer_rev(ns) is None:
            items.set_consumer_rev(ns, items.change_rev())

    def rule(self, rule_id: str, revision: int = 0):
        def deco(fn):
            self.rules[rule_id] = (fn, revision)
            return fn

        return deco

    def index(self, map_: str, domain: Items | Entities | Groups, revision: int = 0, background: bool = False):
        """Register an index rule building map `map_` (its id too): `fn(ctx,
        dkey) -> [(key tuple, value)]` for each key of `domain`. Every key it
        emits must be unique in the map (include the domain key in it)."""
        def deco(fn):
            if isinstance(domain, Items) and (self.items is None or not self.book.sealed):
                raise ValueError("an items domain needs an engine over private items, with a sealed book")
            self.rules[map_] = (fn, revision)
            self.indexes[map_] = IndexRule(fn, revision, domain, background)
            return fn

        return deco

    def _x(self, sql, *args):
        return self.book.db.execute(sql, args)

    # --- invalidation (push) ---------------------------------------------------------

    def refresh(self):
        """Consume this engine's unread change-log entries and mark what they
        affect. Cost: O(changes × matching deps + transitively marked memos).
        Marks are kept before the cursors move: a crash marks twice, never misses."""
        self.recomputed = []
        self.visited = 0
        new_ix = self._new_index_revs()
        st, ns, sealed = self.store, self.ns, self.book.sealed
        cur = st.consumer_rev(ns) or 0
        lost = sealed and st.lost_changes(cur)
        changes = [] if lost else st.changes_since(cur)
        ichanges = self.items.changes_since(self.items.consumer_rev(ns) or 0) if self.items is not None else []
        if not changes and not ichanges and not lost and not new_ix:
            return  # (nothing new: what was read since the last refresh still holds; a repeat is cheap)
        self._fresh.clear()
        self._icache.clear()
        if not changes and not ichanges and not lost:
            return
        with self.book.tx():
            if lost:
                self._rescan()
            for _rev, kind, map_, key in changes:
                self._store_change(kind, map_, key)
            for _rev, kind, name, key in ichanges:
                self._items_change(kind, name, key)
            if ichanges:  # (the items' file is the sealed book's: one transaction)
                with self.items.tx():
                    self.items.set_consumer_rev(ns, ichanges[-1][0])
                    self.items.prune_changes()
        if changes or lost:  # (after the marks are kept: a crash marks again, never misses)
            with st.tx():
                st.set_consumer_rev(ns, changes[-1][0] if changes else st.change_seq(), weak=sealed)
                st.prune_changes()

    def _rescan(self):
        """The store pruned changes this engine hadn't read: everything that
        read the store is checked again (O(those memos), only after such a gap)."""
        ns = self.ns
        for rule, kb in self._x("SELECT DISTINCT rule, key FROM deps WHERE ns=? AND kind IN "
                                "('entity', 'range', 'identity')", ns).fetchall():
            self._mark(rule, kb, DIRTY)
        for name, ix in self.indexes.items():
            if isinstance(ix.domain, Entities):
                for (kb,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=?", ns, name).fetchall():
                    self._mark(name, kb, DIRTY)
                self._want_all(name)

    def _hits(self, sql: str, *args):
        for rule, kb in self._x(sql, *args).fetchall():
            self._mark(rule, kb, DIRTY)

    def _store_change(self, kind: str, map_: str | None, key: bytes):
        ns, b = self.ns, self.book
        if kind == "entity":
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='entity' AND lo=?", ns, b.ref(key))
        elif kind == "identity":
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='identity' AND lo=?", ns, b.ref(key))
        elif kind == "key":
            try:
                owner = owner_of(entity_of_key(key))
            except ValueError:
                owner = None
            if b.sealed:
                lens = [n for (n,) in self._x("SELECT DISTINCT cpl FROM deps WHERE ns=? AND kind='range' AND map=? "
                                              "AND sb IS NOT NULL", ns, map_) if n <= len(key)]
                cps = [b.cp(key[:n]) for n in lens]
                for i in range(0, len(cps), 400):
                    chunk = cps[i:i + 400]
                    for rule, kb, sb, mark in self._x(
                            f"SELECT rule, key, sb, mark FROM deps WHERE ns=? AND kind='range' AND map=? "
                            f"AND cp IN ({','.join('?' * len(chunk))})", ns, map_, *chunk).fetchall():
                        lo, hi, dep_owner = decode(b.unseal(sb))
                        if (lo is None or lo <= key) and (hi is None or hi > key) and \
                                (dep_owner is None or dep_owner == owner) and (mark is None or mark <= mark_level(key)):
                            self._mark(rule, kb, DIRTY)
            else:
                prefixes = [key[:i] for i in range(min(len(key), CP_MAX) + 1)]
                marks = ",".join("?" * len(prefixes))
                self._hits(
                    f"SELECT rule, key FROM deps WHERE ns=? AND kind='range' AND map=? AND cp IN ({marks}) "
                    "AND (lo IS NULL OR lo<=?) AND (hi IS NULL OR hi>?) AND (owner IS NULL OR owner=?) "
                    "AND (mark IS NULL OR mark<=?)",
                    ns, map_, *prefixes, key, key, owner, mark_level(key))
            for name, ix in self.indexes.items():  # (domains: each entity with a key in a core map's range)
                d = ix.domain
                if isinstance(d, Entities) and d.map == map_ and key.startswith(d.prefix):
                    self._want(name, entity_of_key(key))
        elif kind == "config" and self.items is None:
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='config' AND map=?", ns, map_)

    def _items_change(self, kind: str, name: str | None, key: bytes | None):
        ns = self.ns
        if kind == "item":  # (key: the item's keyed hash -- the book's own `ref`)
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='item' AND lo=?", ns, key)
            app = name
            for rname, ix in self.indexes.items():
                d = ix.domain
                if isinstance(d, Items) and (d.app is None or d.app == app):
                    self._want_mk(rname, key)
        elif kind == "config":
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='config' AND map=?", ns, name)
        elif kind == "state":  # (key: the state's keyed hash in its set)
            self._hits("SELECT rule, key FROM deps WHERE ns=? AND kind='state' AND map=? AND lo=?", ns, name, key)

    def _mark(self, rule: str, kb: bytes, state: int):
        """Set a memo DIRTY/CHECK; newly marked memos propagate CHECK to their
        dependents and flag the outputs, manifests and index memos built from them."""
        ns = self.ns
        self._fresh.clear()  # values read earlier in this cycle may now be stale
        todo = [(rule, kb, state)]
        while todo:
            rule, kb, state = todo.pop()
            row = self._x("SELECT state FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, kb).fetchone()
            if row is None or row[0] >= state:
                continue
            self._x("UPDATE memo SET state=? WHERE ns=? AND rule=? AND key=?", state, ns, rule, kb)
            if rule in self.indexes:
                self._x("INSERT OR IGNORE INTO dirty_indexes VALUES(?,?,?)", ns, rule, kb)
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
        with self.book.tx():
            for r, k in self._x("SELECT rule, key FROM deps WHERE ns=? AND kind IN ('config','config-lazy') "
                                "AND map=?", self.ns, name).fetchall():
                self._mark(r, k, DIRTY)

    def upgrade(self, rule: str):
        """Force memos computed by older revisions of `rule` to recompute."""
        rev = self.rules[rule][1]
        with self.book.tx():
            for (kb,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=? AND rev<?", self.ns, rule, rev).fetchall():
                self._mark(rule, kb, DIRTY)

    # --- evaluation (pull) ---------------------------------------------------------------

    def get(self, rule: str, key=None):
        return self._get(rule, key)[0]

    def _get(self, rule: str, key):
        if rule in self.indexes:
            raise KeyError(f"{rule} is an index: read it with scan")
        kb = encode(key)
        mk = self.book.mk(kb)
        mkey = (rule, mk)
        if mkey in self._fresh:
            return self._fresh[mkey]
        if mkey in self._stack:
            raise CycleError(f"cycle through {rule}")
        if rule not in self.rules:
            raise KeyError(f"unknown view rule {rule}")
        self.visited += 1
        row = self._x("SELECT value, hash, state FROM memo WHERE ns=? AND rule=? AND key=?", self.ns, rule, mk).fetchone()
        if row is not None and (row[2] == CLEAN or (row[2] == CHECK and self._inputs_same(rule, mk))):
            if row[2] != CLEAN:
                self._x("UPDATE memo SET state=0 WHERE ns=? AND rule=? AND key=?", self.ns, rule, mk)
            value = self._load(row[0], row[1])
            if value is not _MISSING:
                out = (value, row[1])
                self._fresh[mkey] = out
                return out
        out = self._compute(rule, key, kb, mk, row)
        self._fresh[mkey] = out
        return out

    def _inputs_same(self, rule, mk) -> bool:
        for map_, lo, dhash in self._x("SELECT map, lo, dhash FROM deps WHERE ns=? AND rule=? AND key=? "
                                       "AND kind='derived'", self.ns, rule, mk).fetchall():
            if map_ not in self.rules or map_ in self.indexes:
                return False
            key = self._key_of(map_, lo)
            if key is _MISSING or self._get(map_, key)[1] != dhash:
                return False
        return True

    def _key_of(self, rule: str, mk: bytes):
        """The key of memo (rule, mk): the encoded key itself (plain), or the
        sealed one beside it -- or, for an items domain, the item's id (its
        memos are keyed by the item's keyed hash alone)."""
        if not self.book.sealed:
            return decode(mk)
        ix = self.indexes.get(rule)
        if ix is not None and isinstance(ix.domain, Items):
            x = self._item(mk, ix.domain.app)
            return _MISSING if x is None else x["id"]
        row = self._x("SELECT ks FROM memo WHERE ns=? AND rule=? AND key=?", self.ns, rule, mk).fetchone()
        if row is None or row[0] is None:
            return _MISSING
        return decode(self.book.unseal(row[0]))

    def _item(self, h: bytes, app: str | None = None) -> dict | None:
        """An item by its keyed hash: opened once per refresh (items don't change while rules run)."""
        k = (h, app)
        if k not in self._icache:
            with self.items.unguarded():
                self._icache[k] = self.items.get_hashed(h, app)
        return self._icache[k]

    def _run(self, rule, key):
        """Call a rule under purity guards; returns (value, ctx)."""
        fn = self.rules[rule][0]
        ctx = Ctx(self)
        guards = [self.store] + ([self.items] if self.items is not None else [])
        for g in guards:
            g._guard += 1
        try:
            value = fn(ctx, key)
        finally:
            for g in guards:
                g._guard -= 1
        return value, ctx

    def _compute(self, rule, key, kb, mk, old_row):
        ns, rev = self.ns, self.rules[rule][1]
        self._stack.append((rule, mk))
        try:
            value, ctx = self._run(rule, key)
        finally:
            self._stack.pop()
        vb = encode(value)
        h = self.book.vh(vb)
        with self.book.tx():
            old_targets = {(m, lo) for m, lo in self._x(
                "SELECT map, lo FROM deps WHERE ns=? AND rule=? AND key=? AND kind='derived'", ns, rule, mk)}
            if old_row is not None and old_row[0] is None and old_row[1] != h and not self.book.sealed:
                self._cas_deref(old_row[1])
            stored = self.book.seal(vb)
            if not self.book.sealed and len(vb) > INLINE_MAX:
                if old_row is None or old_row[0] is not None or old_row[1] != h:
                    self._cas_ref(h, vb)
                elif h in self._lost:  # (the same value, its file lost: kept again, the count as it was)
                    self.book.cache.put(self._cas_path(h), vb, derived=True)
                    self._lost.discard(h)
                stored = None
            self._x("INSERT OR REPLACE INTO memo(ns, rule, key, value, hash, state, rev, ks) VALUES(?,?,?,?,?,0,?,?)",
                    ns, rule, mk, stored, h, rev, self.book.ks(kb))
            self._write_deps(rule, mk, ctx.deps)
            new_targets = {(d[1], d[2]) for d in ctx.deps if d[0] == "derived"}
            for m, lo in old_targets - new_targets:
                self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, m, lo)
            if not self._stack:
                self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, rule, mk)
        self.recomputed.append((rule, key))
        return value, h

    def _write_deps(self, rule, mk, deps):
        self._x("DELETE FROM deps WHERE ns=? AND rule=? AND key=?", self.ns, rule, mk)
        self.book.db.executemany(
            "INSERT INTO deps(ns, rule, key, kind, map, lo, hi, owner, cp, mark, dhash, sb, cpl) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", [(self.ns, rule, mk, *d) for d in dict.fromkeys(deps)])

    # --- value storage -----------------------------------------------------------------

    @staticmethod
    def _cas_path(h: bytes) -> str:
        x = h.hex()
        return f"memo/{x[:2]}/{x}"

    def _cas_ref(self, h: bytes, vb: bytes):
        cur = self._x("UPDATE cas SET refs=refs+1 WHERE hash=?", h)
        if cur.rowcount == 0 or h in self._lost:
            self.book.cache.put(self._cas_path(h), vb, derived=True)  # (lost in a crash: computed again)
            self._lost.discard(h)
        if cur.rowcount == 0:
            self._x("INSERT INTO cas VALUES(?,1)", h)

    def _cas_deref(self, h: bytes):
        self._x("UPDATE cas SET refs=refs-1 WHERE hash=?", h)
        if self._x("SELECT 1 FROM cas WHERE hash=? AND refs<=0", h).fetchone():
            self._x("DELETE FROM cas WHERE hash=?", h)
            self.book.cache.delete(self._cas_path(h), derived=True)

    def _load(self, stored: bytes | None, h: bytes):
        """A memo's value; _MISSING if its file was lost (not flushed: it's
        derived) or doesn't match its hash -- computed again, and kept again."""
        if stored is not None:
            return decode(self.book.unseal(stored))
        data = self.book.cache.get(self._cas_path(h))
        if data is None or _h(data) != h:
            self._lost.add(h)
            return _MISSING
        return decode(data)

    # --- built maps (index rules) -------------------------------------------------------------

    def _bounds(self, prefix, after, before) -> tuple[bytes, bytes]:
        b = self.book
        p = b.key(tuple(prefix)) if prefix else b""
        lo, hi = prefix_range(p) if p else (b"", b"\xff")

        def bound(x):
            return x if isinstance(x, bytes) else p + b.key(tuple(x) if isinstance(x, (tuple, list)) else (x,))

        if after is not None:
            lo = max(lo, bound(after))
        if before is not None:
            hi = min(hi, bound(before))
        return lo, hi

    def _imap_range(self, map_, lo, hi, limit, reverse) -> list[tuple[bytes, object]]:
        sql = "SELECT key, value FROM imap WHERE ns=? AND map=? AND key>=? AND key<? ORDER BY key" + \
            (" DESC" if reverse else "") + (" LIMIT ?" if limit is not None else "")
        args = [self.ns, map_, lo, hi] + ([limit] if limit is not None else [])
        return [(k, decode(self.book.unseal(v))) for k, v in self._x(sql, *args).fetchall()]

    def _imap_count(self, map_, lo, hi) -> int:
        return self._x("SELECT COUNT(*) FROM imap WHERE ns=? AND map=? AND key>=? AND key<?",
                       self.ns, map_, lo, hi).fetchone()[0]

    def _imap_get(self, map_, k):
        r = self._x("SELECT value FROM imap WHERE ns=? AND map=? AND key=?", self.ns, map_, k).fetchone()
        return decode(self.book.unseal(r[0])) if r else None

    def scan(self, map_: str, prefix=(), *, after=None, before=None, limit: int | None = None,
             reverse: bool = False) -> list[tuple[bytes, object]]:
        """A query (C.X.1): read a built map as it is now (`build` first)."""
        lo, hi = self._bounds(prefix, after, before)
        return self._imap_range(map_, lo, hi, limit, reverse)

    def count(self, map_: str, prefix=(), *, after=None, before=None) -> int:
        lo, hi = self._bounds(prefix, after, before)
        return self._imap_count(map_, lo, hi)

    def lookup(self, map_: str, key):
        """One entry by its whole key: a tuple, or a place (bytes) as a scan returned it."""
        return self._imap_get(map_, key if isinstance(key, bytes) else self.book.key(key))

    def has(self, map_: str, key) -> bool:
        """Is there an entry with this whole key (a tuple, or a place)? (`lookup` can't tell a None value.)"""
        k = key if isinstance(key, bytes) else self.book.key(key)
        return self._x("SELECT 1 FROM imap WHERE ns=? AND map=? AND key=? LIMIT 1", self.ns, map_, k).fetchone() \
            is not None

    def key(self, t) -> bytes:
        """A built map's key (or key prefix) for tuple `t`, as kept: with a
        place's further elements (as kept) appended, a scan bound."""
        return self.book.key(tuple(t))

    def rows(self, map_: str) -> int:
        """Entries in a built map (what its size goes by)."""
        return self._x("SELECT COUNT(*) FROM imap WHERE ns=? AND map=?", self.ns, map_).fetchone()[0]

    def _want(self, rule: str, dkey):
        """Domain key `dkey` of index rule `rule` changed: (re)build it."""
        kb = encode(dkey)
        items = isinstance(self.indexes[rule].domain, Items)
        self._want_mk(rule, self.book.mk(kb), None if items else self.book.ks(kb))

    def _want_mk(self, rule: str, mk: bytes, ks: bytes | None = None):
        """(Re)build memo `mk` of index rule `rule` (`ks`: its sealed key, but
        for an items domain, whose memos are keyed by the item's keyed hash)."""
        if self._x("SELECT 1 FROM memo WHERE ns=? AND rule=? AND key=?", self.ns, rule, mk).fetchone() is None:
            self._x("INSERT INTO memo(ns, rule, key, value, hash, state, rev, ks) VALUES(?,?,?,NULL,NULL,?,?,?)",
                    self.ns, rule, mk, DIRTY, self.rules[rule][1], ks)
            self._x("INSERT OR IGNORE INTO dirty_indexes VALUES(?,?,?)", self.ns, rule, mk)
        else:
            self._mark(rule, mk, DIRTY)

    def _want_all(self, rule: str):
        """Every key of an index rule's domain, (re)built."""
        d = self.indexes[rule].domain
        if isinstance(d, Items):
            with self.items.unguarded():
                for h in self.items.hashed_ids(d.app):
                    self._want_mk(rule, h)
            return
        for key in self._domain_keys(d):
            self._want(rule, key)

    def _domain_has(self, rule: str, dkey) -> bool:
        d = self.indexes[rule].domain
        if isinstance(d, Items):
            return self._item(self.book.mk(encode(dkey)), d.app) is not None
        if isinstance(d, Entities):
            lo, hi = prefix_range(d.prefix) if d.prefix else (b"", b"\xff")
            return self.store.q1("SELECT 1 FROM emissions WHERE entity=? AND map=? AND key>=? AND key<? LIMIT 1",
                                 dkey, d.map, lo, hi) is not None
        lo, hi = prefix_range(self.book.key(tuple(dkey)))
        return self._imap_count(d.map, lo, hi) > 0

    def _entry_changed(self, map_: str, key: bytes, old, new):
        """A built map's entry changed (old/new: decoded values, None if absent)."""
        ns = self.ns
        prefixes = [key[:i] for i in range(min(len(key), CP_MAX) + 1)]
        marks = ",".join("?" * len(prefixes))
        self._hits(f"SELECT rule, key FROM deps WHERE ns=? AND kind='scan' AND map=? AND cp IN ({marks}) "
                   "AND lo<=? AND hi>?", ns, map_, *prefixes, key, key)
        for name, ix in self.indexes.items():
            d = ix.domain
            if isinstance(d, Groups) and d.map == map_:
                for v in (old, new):
                    if v is None:
                        continue
                    g = d.of(v)
                    if g is not None:
                        if not key.startswith(self.book.key(tuple(g))):
                            raise ValueError(f"{name}: a group key must be its entries' key prefix")
                        self._want(name, tuple(g))

    def _new_index_revs(self) -> bool:
        """An index rule new to this book, or at a new revision: every key of its domain is built.
        Whether there was one."""
        ns, new = self.ns, False
        for name, ix in self.indexes.items():
            r = self._x("SELECT rev FROM index_revs WHERE ns=? AND rule=?", ns, name).fetchone()
            if r is not None and r[0] == ix.rev:
                continue
            new = True
            with self.book.tx():
                self._want_all(name)
                self._x("INSERT OR REPLACE INTO index_revs VALUES(?,?,?)", ns, name, ix.rev)
        return new

    def _domain_keys(self, d) -> Iterable:
        if isinstance(d, Items):
            raise ValueError("an items domain is listed by keyed hash (`_want_all`)")
        if isinstance(d, Entities):
            lo, hi = prefix_range(d.prefix) if d.prefix else (b"", b"\xff")
            seen = set()
            for (eid,) in self.store.q("SELECT entity FROM emissions WHERE map=? AND key>=? AND key<?", d.map, lo, hi):
                if eid not in seen:
                    seen.add(eid)
                    yield eid
        else:
            seen = set()
            for _, v in self._imap_range(d.map, b"", b"\xff", None, False):
                g = d.of(v)
                if g is not None and tuple(g) not in seen:
                    seen.add(tuple(g))
                    yield tuple(g)

    def build(self, budget: int | None = None) -> int:
        """Bring every index up to date (`refresh` first); background rules
        (`index(background=True)`) at most `budget` domain keys this time
        (None: all). Returns how many index memos were rebuilt."""
        self.refresh()
        ns, done, rounds, spent = self.ns, 0, {}, 0
        self._shared = set()
        while True:  # (passes: each builds what's dirty, rule by rule in registration order -- what's
            busy = False  # read first is built first -- then the next takes what that work dirtied)
            for rule, ix in self.indexes.items():
                if ix.background and budget is not None and spent >= budget:
                    continue
                limit = budget - spent if ix.background and budget is not None else -1
                keys = [k for (k,) in self._x("SELECT key FROM dirty_indexes WHERE ns=? AND rule=? LIMIT ?",
                                              ns, rule, limit).fetchall()]
                for i in range(0, len(keys), CHUNK):
                    with self.book.tx():
                        for mk in keys[i:i + CHUNK]:
                            n = rounds[(rule, mk)] = rounds.get((rule, mk), 0) + 1
                            if n > ROUNDS_MAX:
                                raise CycleError(f"index {rule} keeps changing what it reads")
                            self._x("DELETE FROM dirty_indexes WHERE ns=? AND rule=? AND key=?", ns, rule, mk)
                            busy = True
                            if self._build_one(rule, mk):
                                done += 1
                                spent += ix.background
            if not busy:
                break
        for rule, k in self._shared:
            if self._x("SELECT COUNT(*) FROM imap WHERE ns=? AND map=? AND key=?", ns, rule, k).fetchone()[0] > 1:
                raise ValueError(f"{rule}: two domain keys emit the same key")
        return done

    def pending(self, rule: str | None = None) -> int:
        """Index memos waiting to be built (of `rule`)."""
        if rule is None:
            return self._x("SELECT COUNT(*) FROM dirty_indexes WHERE ns=?", self.ns).fetchone()[0]
        return self._x("SELECT COUNT(*) FROM dirty_indexes WHERE ns=? AND rule=?", self.ns, rule).fetchone()[0]

    def _build_one(self, rule: str, mk: bytes) -> bool:
        ns = self.ns
        row = self._x("SELECT state FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, mk).fetchone()
        if row is None or row[0] == CLEAN:
            return False
        if row[0] == CHECK and self._inputs_same(rule, mk):
            self._x("UPDATE memo SET state=0 WHERE ns=? AND rule=? AND key=?", ns, rule, mk)
            return False
        key = self._key_of(rule, mk)
        if key is _MISSING:
            self._drop_index_memo(rule, mk)
            return True
        if isinstance(key, list):
            key = tuple(key)
        if not self._domain_has(rule, key):
            self._drop_index_memo(rule, mk)
            return True
        entries, ctx = self._run(rule, key)
        b = self.book
        new: dict[bytes, tuple[bytes, object]] = {}
        for k, v in entries or ():
            kk = b.key(k)
            if kk in new:
                raise ValueError(f"{rule} emitted one key twice")
            new[kk] = (encode(v), v)
        old = {k: v for k, v in self._x("SELECT key, value FROM imap WHERE ns=? AND map=? AND dkey=?",
                                         ns, rule, mk).fetchall()}
        for k in old.keys() - new.keys():
            ov = decode(b.unseal(old[k]))
            self._x("DELETE FROM imap WHERE ns=? AND map=? AND key=? AND dkey=?", ns, rule, k, mk)
            self._entry_changed(rule, k, ov, None)
        for k, (vb, v) in new.items():
            if k in old and b.unseal(old[k]) == vb:
                continue
            if k not in old and self._x("SELECT 1 FROM imap WHERE ns=? AND map=? AND key=? AND dkey!=?",
                                        ns, rule, k, mk).fetchone():
                self._shared.add((rule, k))  # (an error only if it's still so when the build ends)
            self._x("INSERT OR REPLACE INTO imap VALUES(?,?,?,?,?)", ns, rule, k, b.seal(vb), mk)
            self._entry_changed(rule, k, decode(b.unseal(old[k])) if k in old else None, v)
        h = b.vh(encode(sorted(new)))
        self._x("UPDATE memo SET value=NULL, hash=?, state=0, rev=? WHERE ns=? AND rule=? AND key=?",
                h, self.rules[rule][1], ns, rule, mk)
        self._write_deps(rule, mk, ctx.deps)
        self.recomputed.append((rule, key))
        return True

    def _drop_index_memo(self, rule: str, mk: bytes):
        ns, b = self.ns, self.book
        for k, v in self._x("SELECT key, value FROM imap WHERE ns=? AND map=? AND dkey=?", ns, rule, mk).fetchall():
            self._x("DELETE FROM imap WHERE ns=? AND map=? AND key=? AND dkey=?", ns, rule, k, mk)
            self._entry_changed(rule, k, decode(b.unseal(v)), None)
        self._x("DELETE FROM deps WHERE ns=? AND rule=? AND key=?", ns, rule, mk)
        self._x("DELETE FROM memo WHERE ns=? AND rule=? AND key=?", ns, rule, mk)

    def drop_entries(self, rule: str, keys: Iterable, hashed: bool = False):
        """(Storage policy, C.X.1) Drop the entries of these domain keys
        (`hashed`: as kept, e.g. items' keyed hashes) without rebuilding
        them; they stay built-as-empty until something they read changes,
        or `touch`."""
        ns, b = self.ns, self.book
        with b.tx():
            for key in keys:
                mk = key if hashed else b.mk(encode(key))
                for k, v in self._x("SELECT key, value FROM imap WHERE ns=? AND map=? AND dkey=?", ns, rule, mk).fetchall():
                    self._x("DELETE FROM imap WHERE ns=? AND map=? AND key=? AND dkey=?", ns, rule, k, mk)
                    self._entry_changed(rule, k, decode(b.unseal(v)), None)
                self._x("UPDATE memo SET hash=NULL, state=0 WHERE ns=? AND rule=? AND key=?", ns, rule, mk)

    def touch(self, rule: str, keys: Iterable, hashed: bool = False):
        """Rebuild these domain keys of an index rule at the next `build`
        (`hashed`: as kept; only for an items domain, whose memos need nothing more)."""
        if hashed and not isinstance(self.indexes[rule].domain, Items):
            raise ValueError("only an items domain's keys can be given hashed")
        with self.book.tx():
            for key in keys:
                if hashed:
                    self._want_mk(rule, key)
                else:
                    self._want(rule, key)

    def clear_index(self, rule: str):
        """Every entry of an index rule gone, and its memos (built again from its whole domain on demand: `rebuild`)."""
        ns = self.ns
        with self.book.tx():
            for (mk,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=?", ns, rule).fetchall():
                self._drop_index_memo(rule, mk)
            self._x("DELETE FROM dirty_indexes WHERE ns=? AND rule=?", ns, rule)

    def rebuild(self, rule: str):
        """Every key of an index rule's domain is built again at the next `build`."""
        with self.book.tx():
            self._want_all(rule)

    # --- outputs ---------------------------------------------------------------------------

    @staticmethod
    def _manifest(value) -> tuple[dict, list]:
        if isinstance(value, dict) and set(value) <= {"files", "subs"} and ("files" in value or "subs" in value):
            return dict(value.get("files") or {}), [list(s) for s in value.get("subs") or []]
        return dict(value), []  # plain {path: [rule, key]}

    def _no_outputs(self):
        if self.book.sealed:
            raise RuntimeError("a sealed engine builds values and indexes, not files")

    def sync_outputs(self, root_rule: str, key=None) -> dict[str, bytes | None]:
        """Bring the output set of manifest `root_rule` up to date and return
        what changed: {path: bytes} for new/changed files, {path: None} for
        files that are gone. Only flagged manifests and files are evaluated."""
        self._no_outputs()
        ns = self.ns
        self.refresh()
        changes: dict[str, bytes | None] = {}
        kb = encode(key)
        with self.book.tx():
            if self._x("SELECT 1 FROM manifests WHERE ns=? AND rule=? AND key=?", ns, root_rule, kb).fetchone() is None:
                self._x("INSERT INTO manifests VALUES(?,?,?,NULL,?,?,1)", ns, root_rule, kb, encode({}), encode([]))
                self._x("INSERT OR IGNORE INTO dirty_manifests VALUES(?,?,?)", ns, root_rule, kb)
            self._drain(changes)
        self.gc()
        return changes

    def _drain(self, changes: dict):
        ns = self.ns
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

    def sync_routed(self, manifests=(), files=(), deletes=()) -> dict[str, bytes | None]:
        """For a device that never evaluated the root manifest (a shallow
        device, C.D): bring up to date only the sub-manifests and files the
        app's routes name for what changed, plus anything already known here
        that the change log marked. `manifests`: [(rule, key)], evaluated and
        all their files written; `files`: [(path, rule, key)]; `deletes`:
        paths the routes decided are gone. Returns {path: bytes | None}."""
        self._no_outputs()
        ns = self.ns
        self.refresh()
        changes: dict[str, bytes | None] = {}
        with self.book.tx():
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
            self._drain(changes)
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
        self._no_outputs()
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
        """Delete memos nothing needs (no dependents, not an output, manifest
        or index), cascading to their inputs. Cost: O(candidates)."""
        ns, n = self.ns, 0
        with self.book.tx():
            while True:
                rows = self._x("SELECT rule, key FROM gc_candidates WHERE ns=? LIMIT 256", ns).fetchall()
                if not rows:
                    break
                for rule, kb in rows:
                    self._x("DELETE FROM gc_candidates WHERE ns=? AND rule=? AND key=?", ns, rule, kb)
                    if rule in self.indexes:
                        continue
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
                    if row[0] is None and not self.book.sealed:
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
        """Drop memos (and built entries) of rules no longer registered (after
        renaming a rule ID). O(memos of those rules)."""
        ns, n = self.ns, 0
        with self.book.tx():
            for (rule,) in self._x("SELECT DISTINCT rule FROM memo WHERE ns=?", ns).fetchall():
                if rule not in self.rules:
                    for (kb,) in self._x("SELECT key FROM memo WHERE ns=? AND rule=?", ns, rule).fetchall():
                        self._x("INSERT OR IGNORE INTO gc_candidates VALUES(?,?,?)", ns, rule, kb)
                        n += 1
            for (map_,) in self._x("SELECT DISTINCT map FROM imap WHERE ns=?", ns).fetchall():
                if map_ not in self.indexes:
                    self._x("DELETE FROM imap WHERE ns=? AND map=?", ns, map_)
                    self._x("DELETE FROM index_revs WHERE ns=? AND rule=?", ns, map_)
            # unregistered rules can't be outputs any more
            self._x("DELETE FROM outputs WHERE ns=? AND rule NOT IN (%s)" % ",".join("?" * len(self.rules)),
                    ns, *self.rules)
        self.gc()
        return n

    # --- checking purity -----------------------------------------------------------------

    def verify(self, limit: int | None = None) -> list[tuple]:
        """Recompute clean memos from scratch and report those whose value (an
        index's: entries) differs: a rule reading something it didn't declare
        (time, randomness, globals) or a missed invalidation. For tests and debugging."""
        bad = []
        rows = self._x("SELECT rule, key, hash FROM memo WHERE ns=? AND state=0" + (" LIMIT ?" if limit else ""),
                       self.ns, *([limit] if limit else [])).fetchall()
        for rule, mk, h in rows:
            if rule not in self.rules:
                continue
            key = self._key_of(rule, mk)
            if key is _MISSING:
                continue
            if rule in self.indexes:
                if isinstance(key, list):
                    key = tuple(key)
                if h is None or not self._domain_has(rule, key):
                    continue
                entries, _ = self._run(rule, key)
                got = self.book.vh(encode(sorted(self.book.key(k) for k, _ in entries or ())))
                stored = {k: decode(self.book.unseal(v)) for k, v in self._x(
                    "SELECT key, value FROM imap WHERE ns=? AND map=? AND dkey=?", self.ns, rule, mk).fetchall()}
                fresh = {self.book.key(k): v for k, v in entries or ()}
                if got != h or sorted((k, encode(v)) for k, v in stored.items()) != \
                        sorted((k, encode(v)) for k, v in fresh.items()):
                    bad.append((rule, key))
                continue
            value, _ = self._run(rule, key)
            if self.book.vh(encode(value)) != h:
                bad.append((rule, key))
        return bad


class _Missing:
    pass


_MISSING = _Missing()
