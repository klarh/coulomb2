"""Local verified state in one SQLite database (design §II.12).

Holds everything a client knows *after verification*: identities, commits,
ops, objects, tree nodes, entities (current archive entries), index emissions,
checkpoints, subscriptions, and a change log that drives incremental derivation.
SQLite gives local atomicity (invariant 11); `secure_delete` makes erasure
overwrite freed pages.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterable

from .codec import decode, encode
from .fold import AcceptedOp, fold
from .ids import entity_of_key, owner_of
from .index import CORE_RULES, Entity, IndexRule
from .tree import MISSING, MissingNode, build, node_digest, update

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB);
CREATE TABLE IF NOT EXISTS identities(id BLOB PRIMARY KEY, gen INT, rev INT, digest BLOB, envelope BLOB);
CREATE TABLE IF NOT EXISTS commits(owner BLOB, writer BLOB, seq INT, digest BLOB, body BLOB,
    PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS forks(owner BLOB, writer BLOB, seq INT, body BLOB, PRIMARY KEY(owner, writer, seq));
CREATE TABLE IF NOT EXISTS ops(op_id BLOB, owner BLOB, writer BLOB, seq INT, entity BLOB, body BLOB,
    PRIMARY KEY(op_id, writer, seq));
CREATE INDEX IF NOT EXISTS ops_entity ON ops(entity);
CREATE INDEX IF NOT EXISTS ops_pos ON ops(owner, writer, seq);
CREATE TABLE IF NOT EXISTS covered(owner BLOB, writer BLOB, seq INT, PRIMARY KEY(owner, writer));
CREATE TABLE IF NOT EXISTS objects(id BLOB PRIMARY KEY, kind TEXT, data BLOB);
CREATE TABLE IF NOT EXISTS nodes(digest BLOB PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS entities(id BLOB PRIMARY KEY, owner BLOB, entry BLOB, src BLOB);
CREATE INDEX IF NOT EXISTS entities_owner ON entities(owner);
CREATE TABLE IF NOT EXISTS emissions(map TEXT, key BLOB, value BLOB, entity BLOB, owner BLOB, own INT,
    PRIMARY KEY(map, key));
CREATE TABLE IF NOT EXISTS tree_dirty(scope TEXT, map TEXT, key BLOB, PRIMARY KEY(scope, map, key));
CREATE INDEX IF NOT EXISTS emissions_entity ON emissions(entity);
CREATE TABLE IF NOT EXISTS changes(rev INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, map TEXT, key BLOB);
CREATE TABLE IF NOT EXISTS checkpoints(owner BLOB, view TEXT, seq INT, digest BLOB, body BLOB,
    PRIMARY KEY(owner, view, seq));
CREATE TABLE IF NOT EXISTS subs(id BLOB PRIMARY KEY, body BLOB);
CREATE TABLE IF NOT EXISTS sub_keys(source BLOB, sel INT, key BLOB, value BLOB, PRIMARY KEY(source, sel, key));
CREATE TABLE IF NOT EXISTS source_nodes(source BLOB, digest BLOB, PRIMARY KEY(source, digest));
CREATE TABLE IF NOT EXISTS packs(digest BLOB PRIMARY KEY, meta BLOB, data BLOB, objects BLOB);
CREATE TABLE IF NOT EXISTS published(target TEXT, path TEXT, digest BLOB, PRIMARY KEY(target, path));
"""


class Store:
    def __init__(self, path: str = ":memory:", rules: Iterable[IndexRule] = ()):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA secure_delete=ON")
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.rules: dict[str, IndexRule] = {r.name: r for r in CORE_RULES}
        for r in rules:
            self.add_rule(r)
        self._depth = 0

    # --- transactions ---------------------------------------------------------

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

    def q(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def q1(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    # --- meta -----------------------------------------------------------------

    def get_meta(self, k, default=None):
        r = self.q1("SELECT v FROM meta WHERE k=?", k)
        return decode(r[0]) if r else default

    def set_meta(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, encode(v)))

    # --- identities -----------------------------------------------------------

    def last_seen(self, iid):
        r = self.q1("SELECT gen, rev, digest FROM identities WHERE id=?", iid)
        return tuple(r) if r else None

    def save_identity(self, auth):
        self.db.execute(
            "INSERT OR REPLACE INTO identities VALUES(?,?,?,?,?)",
            (auth.id, auth.gen, auth.rev, auth.digest, encode(auth.envelope)),
        )

    def envelope(self, iid):
        r = self.q1("SELECT envelope FROM identities WHERE id=?", iid)
        return decode(r[0]) if r else None

    # --- objects and nodes ----------------------------------------------------

    def put_object(self, oid: bytes, kind: str, data: bytes):
        self.db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?)", (oid, kind, data))
        self.db.execute("UPDATE objects SET data=? WHERE id=? AND data IS NULL", (data, oid))

    def get_object(self, oid: bytes) -> bytes | None:
        r = self.q1("SELECT data FROM objects WHERE id=?", oid)
        return r[0] if r else None

    def has_object(self, oid: bytes) -> bool:
        """True if the object is held *or was held and has since been erased*."""
        return self.q1("SELECT 1 FROM objects WHERE id=?", oid) is not None

    def erase_object(self, oid: bytes):
        self.db.execute("UPDATE objects SET data=NULL WHERE id=?", (oid,))

    def record(self, oid: bytes) -> dict | None:
        data = self.get_object(oid)
        return decode(data) if data is not None else None

    def put_node(self, data: bytes) -> bytes:
        d = node_digest(data)
        self.db.execute("INSERT OR IGNORE INTO nodes VALUES(?,?)", (d, data))
        return d

    def fetch_node(self, d: bytes) -> bytes:
        r = self.q1("SELECT data FROM nodes WHERE digest=?", d)
        if r is None:
            raise MissingNode(d)
        return r[0]

    def has_node(self, d: bytes) -> bool:
        return self.q1("SELECT 1 FROM nodes WHERE digest=?", d) is not None

    # --- commits / ops ----------------------------------------------------------

    def chain(self, owner, writer) -> dict[int, bytes]:
        return {s: d for s, d in self.q("SELECT seq, digest FROM commits WHERE owner=? AND writer=?", owner, writer)}

    def fork_seq(self, owner, writer) -> int | None:
        r = self.q1("SELECT MIN(seq) FROM forks WHERE owner=? AND writer=?", owner, writer)
        return r[0] if r else None

    def head_seq(self, owner, writer) -> int:
        r = self.q1("SELECT MAX(seq) FROM commits WHERE owner=? AND writer=?", owner, writer)
        return r[0] or 0

    def commit_body(self, owner, writer, seq) -> bytes | None:
        r = self.q1("SELECT body FROM commits WHERE owner=? AND writer=? AND seq=?", owner, writer, seq)
        return r[0] if r else None

    def insert_commit(self, commit: dict, digest: bytes) -> str:
        """Insert a signature-checked commit. Returns 'new', 'dup', 'fork', or 'gap'."""
        from .writer import op_entity, op_id

        owner, w, seq = commit["id"], commit["w"], commit["seq"]
        r = self.q1("SELECT digest FROM commits WHERE owner=? AND writer=? AND seq=?", owner, w, seq)
        if r is not None:
            if r[0] == digest:
                return "dup"
            self.db.execute("INSERT OR IGNORE INTO forks VALUES(?,?,?,?)", (owner, w, seq, encode(commit)))
            return "fork"
        if seq > 1:
            p = self.q1("SELECT digest FROM commits WHERE owner=? AND writer=? AND seq=?", owner, w, seq - 1)
            if p is None:
                return "gap"
            if p[0] != commit["prev"]:
                # Signed commit that does not extend our chain: equivocation.
                self.db.execute("INSERT OR IGNORE INTO forks VALUES(?,?,?,?)", (owner, w, seq, encode(commit)))
                return "fork"
        with self.tx():
            self.db.execute("INSERT INTO commits VALUES(?,?,?,?,?)", (owner, w, seq, digest, encode(commit)))
            for op in commit["ops"]:
                self.db.execute(
                    "INSERT OR IGNORE INTO ops VALUES(?,?,?,?,?,?)",
                    (op_id(owner, op), owner, w, seq, op_entity(op), encode(op)),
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
        r = self.q1("SELECT entry, src FROM entities WHERE id=?", eid)
        new = None if entry is None else (encode(entry), src)
        if (None if r is None else (r[0], r[1])) == new:
            return False
        with self.tx():
            if entry is None:
                self.db.execute("DELETE FROM entities WHERE id=?", (eid,))
            else:
                self.db.execute("INSERT OR REPLACE INTO entities VALUES(?,?,?,?)", (eid, owner_of(eid), new[0], src))
            self.log("entity", None, eid)
            self.reindex(eid)
        return True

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
                        "INSERT OR REPLACE INTO emissions VALUES(?,?,?,?,?,?)", (*mk, v, eid, owner_of(eid), own)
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
              limit: int | None = None, reverse: bool = False):
        """Local (already verified) index range read: [(key, value)]."""
        sql = "SELECT key, value FROM emissions WHERE map=?"
        args: list = [map_]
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
            self.set_meta(meta, root)
        return root

    # --- change log -------------------------------------------------------------

    def log(self, kind: str, map_: str | None, key: bytes | None):
        self.db.execute("INSERT INTO changes(kind, map, key) VALUES(?,?,?)", (kind, map_, key))

    def changes_since(self, rev: int):
        return self.q("SELECT rev, kind, map, key FROM changes WHERE rev>? ORDER BY rev", rev)

    def set_config(self, name: str, value):
        if self.get_meta("config:" + name) != value:
            with self.tx():
                self.set_meta("config:" + name, value)
                self.log("config", name, None)

    def config(self, name: str, default=None):
        return self.get_meta("config:" + name, default)

    # --- checkpoints ------------------------------------------------------------

    def save_checkpoint(self, cp: dict, digest: bytes):
        self.db.execute(
            "INSERT OR IGNORE INTO checkpoints VALUES(?,?,?,?,?)", (cp["id"], cp["view"], cp["seq"], digest, encode(cp))
        )

    def latest_checkpoint(self, owner, view="mine"):
        r = self.q1(
            "SELECT body, digest FROM checkpoints WHERE owner=? AND view=? ORDER BY seq DESC LIMIT 1", owner, view
        )
        return (decode(r[0]), r[1]) if r else (None, None)

    def recent_checkpoints(self, owner, view, n):
        return [decode(b) for (b,) in self.q(
            "SELECT body FROM checkpoints WHERE owner=? AND view=? ORDER BY seq DESC LIMIT ?", owner, view, n)]

    def checkpoint_by_seq(self, owner, view, seq):
        r = self.q1("SELECT body FROM checkpoints WHERE owner=? AND view=? AND seq=?", owner, view, seq)
        return decode(r[0]) if r else None

    def gc_nodes(self, keep: set) -> int:
        """Delete local nodes not in `keep` and not retained as source evidence."""
        doomed = [d for (d,) in self.q(
            "SELECT digest FROM nodes WHERE digest NOT IN (SELECT digest FROM source_nodes)") if d not in keep]
        with self.tx():
            self.db.executemany("DELETE FROM nodes WHERE digest=?", [(d,) for d in doomed])
        return len(doomed)

    def checkpoint_by_digest(self, digest):
        r = self.q1("SELECT body FROM checkpoints WHERE digest=?", digest)
        return decode(r[0]) if r else None
