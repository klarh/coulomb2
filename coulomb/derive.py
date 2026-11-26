"""Incremental view derivation with dependency tracking (design §9, §II.12).

View rules are pure functions `fn(ctx, key) -> value` registered under a
versioned rule ID. Every read through `ctx` records a dependency:

    ctx.entity(id)                exact entity
    ctx.range(map, lo, hi, ...)   query-shaped: any key change inside [lo, hi)
                                  invalidates it, including a previously empty range
    ctx.config(name)              local config / subscription settings
    ctx.get(rule, key)            another derived value (with early cutoff)

Memos persist in the store. On each run the engine reads the store's change
log, marks directly-affected memos dirty, and recomputes on demand. A memo
whose only changed inputs are derived values that recomputed to the *same*
hash is not recomputed (early cutoff), so unrelated changes do no work and
`publish_files` writes no bytes (strict no-op).
"""

from __future__ import annotations

import hashlib
from typing import Callable

from .codec import decode, encode
from .index import Entity
from .store import Store

SCHEMA = """
CREATE TABLE IF NOT EXISTS memo(rule TEXT, key BLOB, value BLOB, hash BLOB, dirty INT, PRIMARY KEY(rule, key));
CREATE TABLE IF NOT EXISTS deps(rule TEXT, key BLOB, kind TEXT, map TEXT, lo BLOB, hi BLOB, dhash BLOB);
CREATE INDEX IF NOT EXISTS deps_owner ON deps(rule, key);
CREATE INDEX IF NOT EXISTS deps_lookup ON deps(kind, map, lo);
"""

ViewFn = Callable[["Ctx", object], object]


class CycleError(Exception):
    pass


def _h(b: bytes) -> bytes:
    return hashlib.sha256(b).digest()


class Ctx:
    def __init__(self, engine: Engine):
        self.engine = engine
        self.store = engine.store
        self.deps: list[tuple] = []

    def entity(self, eid: bytes) -> Entity | None:
        self.deps.append(("entity", None, eid, None, None))
        return self.store.entity(eid)

    def range(self, map_: str, lo: bytes | None = None, hi: bytes | None = None, *, owner: bytes | None = None,
              limit: int | None = None, reverse: bool = False) -> list[tuple[bytes, object]]:
        self.deps.append(("range", map_, lo, hi, None))
        return self.store.range(map_, lo, hi, owner=owner, limit=limit, reverse=reverse)

    def config(self, name: str, default=None):
        self.deps.append(("config", name, None, None, None))
        return self.store.config(name, default)

    def get(self, rule: str, key=None):
        value, h = self.engine._get(rule, key)
        self.deps.append(("derived", rule, encode(key), None, h))
        return value


class Engine:
    def __init__(self, store: Store, rules: dict[str, ViewFn] | None = None):
        self.store = store
        store.db.executescript(SCHEMA)
        self.rules: dict[str, ViewFn] = dict(rules or {})
        self._fresh: dict[tuple, tuple] = {}
        self._stack: list[tuple] = []
        self.recomputed: list[tuple] = []  # (rule, key) recomputed in the current run (for tests/metrics)

    def rule(self, rule_id: str):
        def deco(fn):
            self.rules[rule_id] = fn
            return fn

        return deco

    # --- invalidation ----------------------------------------------------------------

    def refresh(self):
        """Consume the store's change log and mark affected memos dirty. Call
        after the store changes (build/sync), before reading values."""
        st = self.store
        last = st.get_meta("engine_rev", 0)
        changes = st.changes_since(last)
        self._fresh.clear()
        self.recomputed = []
        if not changes:
            return
        with st.tx():
            for _rev, kind, map_, key in changes:
                if kind == "entity":
                    st.db.execute(
                        "UPDATE memo SET dirty=1 WHERE (rule, key) IN "
                        "(SELECT rule, key FROM deps WHERE kind='entity' AND lo=?)", (key,))
                elif kind == "key":
                    st.db.execute(
                        "UPDATE memo SET dirty=1 WHERE (rule, key) IN "
                        "(SELECT rule, key FROM deps WHERE kind='range' AND map=? "
                        "AND (lo IS NULL OR lo<=?) AND (hi IS NULL OR hi>?))", (map_, key, key))
                elif kind == "config":
                    st.db.execute(
                        "UPDATE memo SET dirty=1 WHERE (rule, key) IN "
                        "(SELECT rule, key FROM deps WHERE kind='config' AND map=?)", (map_,))
            st.set_meta("engine_rev", changes[-1][0])
            # One engine per store: the change log is only needed until consumed.
            st.db.execute("DELETE FROM changes WHERE rev<=?", (changes[-1][0],))

    # --- evaluation ---------------------------------------------------------------------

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
        st = self.store
        row = st.q1("SELECT value, hash, dirty FROM memo WHERE rule=? AND key=?", rule, kb)
        if row is not None and not row[2] and self._deps_unchanged(rule, kb):
            out = (decode(row[0]), row[1])
            self._fresh[mk] = out
            return out
        # recompute
        self._stack.append(mk)
        try:
            ctx = Ctx(self)
            value = self.rules[rule](ctx, key)
        finally:
            self._stack.pop()
        vb = encode(value)
        h = _h(vb)
        with st.tx():
            st.db.execute("INSERT OR REPLACE INTO memo VALUES(?,?,?,?,0)", (rule, kb, vb, h))
            st.db.execute("DELETE FROM deps WHERE rule=? AND key=?", (rule, kb))
            st.db.executemany(
                "INSERT INTO deps VALUES(?,?,?,?,?,?,?)", [(rule, kb, *d) for d in dict.fromkeys(ctx.deps)]
            )
        self.recomputed.append((rule, key))
        out = (value, h)
        self._fresh[mk] = out
        return out

    def _deps_unchanged(self, rule, kb) -> bool:
        for map_, lo, dhash in self.store.q(
            "SELECT map, lo, dhash FROM deps WHERE rule=? AND key=? AND kind='derived'", rule, kb
        ):
            if map_ not in self.rules:
                return False
            if self._get(map_, decode(lo))[1] != dhash:
                return False
        return True

    # --- outputs ----------------------------------------------------------------------------

    def outputs(self, root_rule: str, key=None) -> dict[str, bytes]:
        """Evaluate a site rule returning {path: [rule, key]} and then each
        output (which must be bytes or str) -> {path: bytes}."""
        self.refresh()
        site = self.get(root_rule, key)
        files = {}
        for path, (rule, k) in site.items():
            v = self.get(rule, k)
            files[path] = v.encode("utf-8") if isinstance(v, str) else v
        return files

    def gc(self):
        """Drop memos of rules no longer registered (e.g. after a version bump)."""
        with self.store.tx():
            for (rule,) in self.store.q("SELECT DISTINCT rule FROM memo"):
                if rule not in self.rules:
                    self.store.db.execute("DELETE FROM memo WHERE rule=?", (rule,))
                    self.store.db.execute("DELETE FROM deps WHERE rule=?", (rule,))
