"""Private items (design C.X.2): what this device opened, kept sealed --
the core's output of encryption, and the private engine's source.

An item is a dict with at least "id", "at" and "inner" (the opened
record), and usually "from" and "ref"; it belongs to an app ("dm", ...)
and a thread (a conversation, a circle). Each is sealed by the device's
private vault; what lookups need stands beside it as keyed hashes (an HMAC
under this file's own key), so the file alone doesn't say who talks with
whom: the thread, the item's id and ref, its target ("inner"."to"), its
sender. Times and the app stay in the clear.

What the core keeps here is storage: the items, their scrubbing (a
deletion by its sender drops the content in place, `scrub`), keyed-hash
sets (`mark`: ids handled, refs held, deletions that came first...),
sealed config, and a change log read by engines through cursors, as the
public store's is. What items mean -- folding edits and reactions, pages,
unread counts, search -- is an app's build rules over them (C.X.5), kept in
an engine's sealed book in this same file (`book`).

Files are the truth; the database is an index. Each item, each set member
and each config value is a file of its own under `items/` beside the
database (`private/items/`): items and config sealed, paths named only by
what the database shows in the clear anyway (keyed hashes, app and set
names). The database can be deleted: it's built again from the files
(`rebuild`; engines rebuild their maps by their rules). A transaction's
files are written at its commit, after an intent file that names them,
so a crash leaves nothing the next open can't reconcile (`_recover`).

    items/key                    the keyed hashes' key (sealed)
    items/i/<hh>/<item hash>     {"app", "th": the thread's hash, "seq", "backed", "x": item} (sealed)
    items/m/<set>/<hash>         a set's member: its value, if any
    items/c/<name>               a config value (sealed)
    items/pending                (while a commit is under way) the paths it writes
"""

from __future__ import annotations

import hashlib
import hmac
import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .codec import decode, encode
from .store import PurityError

AAD = b"coulomb/items"
KEY_AAD = b"coulomb/items-key"
FILES = "items"  # the directory of the truth, beside the database (`files_of`)


def files_of(path: Path) -> Path:
    """Where the files of the items database at `path` are."""
    return path.parent / FILES


def _item_path(hid: bytes) -> str:
    return f"i/{hid[:1].hex()}/{hid.hex()}"


def _mark_path(set_: str, h: bytes) -> str:
    return f"m/{set_}/{h.hex()}"


def _config_path(name: str) -> str:
    return f"c/{name}"


def _safe(name: str) -> str:
    if not name or "/" in name or name.startswith(".") or "\\" in name:
        raise ValueError(f"not a name for a file: {name!r}")
    return name

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id BLOB NOT NULL UNIQUE, app TEXT NOT NULL, thread BLOB NOT NULL, at INTEGER NOT NULL,
  ref BLOB, tgt BLOB, sender BLOB, deleted INTEGER NOT NULL DEFAULT 0, backed INTEGER NOT NULL DEFAULT 0,
  data BLOB NOT NULL, n INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS items_thread ON items(thread, at, id);
CREATE INDEX IF NOT EXISTS items_app ON items(app, at);
CREATE INDEX IF NOT EXISTS items_at ON items(at);
CREATE INDEX IF NOT EXISTS items_ref ON items(ref);
CREATE INDEX IF NOT EXISTS items_sender ON items(sender);
CREATE INDEX IF NOT EXISTS items_unbacked ON items(backed) WHERE backed=0;
CREATE TABLE IF NOT EXISTS marks(set_ TEXT NOT NULL, h BLOB NOT NULL, v BLOB, PRIMARY KEY(set_, h)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY, v BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS changes(rev INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, map TEXT, key BLOB);
CREATE TABLE IF NOT EXISTS consumers(name TEXT PRIMARY KEY, rev INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB NOT NULL);
"""


FLOOR = "coulomb.keep.floor"  # (config: the time this device's items start from, `coulomb.keep`)


def scrub(x: dict, at: int):
    """Drop a deleted item's content, keeping its place (and its target, for an edit's)."""
    x["inner"] = {"type": x["inner"]["type"]} | ({"to": x["inner"]["to"]} if "to" in x["inner"] else {})
    x["deleted"] = at


class Items:
    """`path` None: in memory (a device that keeps no private state). `vault`
    None: plaintext (development). `key`: the keyed hashes' key for a new
    file (default: a random one; an existing file keeps its own)."""

    def __init__(self, path: Path | None, vault=None, key: bytes | None = None):
        self.path, self.vault = path, vault
        self.dir = files_of(Path(path)) if path else None
        self.db = sqlite3.connect(str(path) if path else ":memory:", timeout=60, isolation_level=None)
        if path:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA journal_size_limit=1048576")
        self.db.executescript(SCHEMA)
        self._floor = None  # (`floor`, as kept in config)
        sized = {r[1] for r in self.db.execute("PRAGMA table_info(items)")}
        self._depth = 0
        self._guard = 0  # >0 while a derivation rule runs (see derive.Ctx)
        self._ops: dict[str, bytes | None] = {}  # (this transaction's files: path -> content, None: gone)
        self._written: set[str] = set()  # (files committed since `take_written`)
        self.damaged: list[str] = []  # (files that didn't open when indexed: left as they are, not indexed)
        # (whether the index's mark values are sealed: before, in the clear -- one way or the other, never both)
        self._marks_sealed = self.db.execute("SELECT 1 FROM meta WHERE k='marks'").fetchone() is not None
        r = self.db.execute("SELECT v FROM meta WHERE k='key'").fetchone()
        kf = self.dir / "key" if self.dir else None
        if kf is not None and kf.exists():
            self._k = self._open(kf.read_bytes(), KEY_AAD)
            if r is None or self._open(r[0], KEY_AAD) != self._k:  # (the index is gone, or isn't these files')
                self._reset_index()
                self.rebuild()
            else:
                self._recover()
        elif r is None:
            self._k = key or os.urandom(32)
            self.db.execute("INSERT INTO meta VALUES('key', ?)", (self._seal(self._k, KEY_AAD),))
            self._sealed_marks_from_now()
            if self.dir:
                self._write_key()
        else:
            self._k = self._open(r[0], KEY_AAD)
            if self.dir:  # (kept before the files were the truth: written out once)
                self._export()
        self._seal_marks()
        if "n" not in sized:
            self._add_sizes()

    def close(self):
        self.db.close()

    def checkpoint(self):
        """Everything written into the file itself (none left in its write-ahead log): before it's copied."""
        if self.path:
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # --- plumbing ---------------------------------------------------------------------------

    @contextmanager
    def tx(self):
        if self._depth == 0:
            from . import metrics

            with metrics.timed("db.lock_wait", db="items"):
                self.db.execute("BEGIN IMMEDIATE")
            self._ops = {}
        self._depth += 1
        try:
            yield
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self._ops = {}
                self.db.execute("ROLLBACK")
            raise
        self._depth -= 1
        if self._depth == 0:
            ops, self._ops = self._ops, {}
            self._commit(ops)

    # --- the files (the truth) --------------------------------------------------------------

    def _put(self, rel: str, data: bytes | None):
        """A file this transaction writes (None: removes), at its commit."""
        if self._depth == 0:
            raise RuntimeError("items' files are written inside a transaction")
        if self.dir is not None:
            self._ops[rel] = data

    def _commit(self, ops: dict[str, bytes | None]):
        """The files first (named in an intent file before), then the index."""
        from .durable import write_all, write_atomic

        if not ops:
            self.db.execute("COMMIT")
            return
        pending = self.dir / "pending"
        self.dir.mkdir(parents=True, exist_ok=True)
        write_atomic(pending, encode(sorted(ops)))
        write_all({self.dir / rel: data for rel, data in ops.items()})  # (on the disk before the index says so)
        self.db.execute("COMMIT")
        pending.unlink()
        self._written.update(ops)

    def take_written(self) -> set[str]:
        """The files (paths under `dir`) committed since the last call: what a copy elsewhere must take."""
        got, self._written = self._written, set()
        return got

    def _write_key(self):
        from .vault import write_atomic

        self.dir.mkdir(parents=True, exist_ok=True)
        write_atomic(self.dir / "key", self._seal(self._k, KEY_AAD))

    def _item_file(self, hid: bytes, app: str, th: bytes, seq: int, backed: bool, x: dict) -> bytes:
        return self._seal(encode({"app": app, "th": th, "seq": seq, "backed": bool(backed), "x": x}), AAD + hid)

    def _recover(self):
        """(At open.) A commit cut short: the index brought in line with the files it named."""
        pending = self.dir / "pending"
        if not pending.exists():
            return
        rels = decode(pending.read_bytes())
        with self.tx():
            for rel in rels:
                self._reindex(rel)
        pending.unlink()

    def _reindex(self, rel: str):
        """One path's index rows as its file says (gone: no rows). A file that
        doesn't open (cut short by a disk that lost it, or tampered with) is
        left where it is, reported in `damaged`, and not indexed."""
        try:
            self._reindex_file(rel)
        except Exception:  # noqa: BLE001 -- (anything a damaged file can raise: the rest still opens)
            self.damaged.append(rel)

    def _reindex_file(self, rel: str):
        f = self.dir / rel
        data = f.read_bytes() if f.exists() else None
        kind, _, rest = rel.partition("/")
        if kind == "i":
            hid = bytes.fromhex(rest.split("/")[1])
            r = self.db.execute("SELECT app FROM items WHERE id=?", (hid,)).fetchone()
            if data is None:
                if r is not None:
                    self.db.execute("DELETE FROM items WHERE id=?", (hid,))
                    self._log("item", r[0], hid)
                return
            got = decode(self._open(data, AAD + hid))
            self.db.execute("DELETE FROM items WHERE id=?", (hid,))
            self._index_item(hid, got["app"], got["th"], got["seq"], got["backed"], got["x"])
            self._log("item", got["app"], hid)
        elif kind == "m":
            set_, _, h = rest.partition("/")
            self._log("state", set_, bytes.fromhex(h))  # (a rule may have read it)
            if data is None:
                self.db.execute("DELETE FROM marks WHERE set_=? AND h=?", (set_, bytes.fromhex(h)))
            else:
                h = bytes.fromhex(h)
                v = self._mark_from_file(set_, h, data)
                self.db.execute("INSERT OR REPLACE INTO marks(set_, h, v) VALUES(?,?,?)",
                                (set_, h, self._mark_stored(set_, h, v)))
        elif kind == "c":
            if data is None:
                self.db.execute("DELETE FROM config WHERE name=?", (rest,))
            else:
                self.db.execute("INSERT OR REPLACE INTO config VALUES(?,?)",
                                (rest, self._seal(self._open(data, AAD + b"c/" + rest.encode()))))
            self._log("config", rest, None)

    def _index_item(self, hid: bytes, app: str, th: bytes, seq: int | None, backed: bool, x: dict) -> int:
        to = x["inner"].get("to")
        data = self._seal(encode(x))
        cur = self.db.execute(
            "INSERT INTO items(seq, id, app, thread, at, ref, tgt, sender, deleted, backed, data, n) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (seq, hid, app, th, int(x["at"]), self.h(x["ref"]) if x.get("ref") is not None else None,
             self.h(to) if isinstance(to, bytes) else None, self.h(x["from"]) if x.get("from") else None,
             int(bool(x.get("deleted"))), int(bool(backed)), data, len(data)))
        return cur.lastrowid

    def _add_sizes(self):
        """(An index from before items' sizes were kept.) Each item's size, once."""
        self.db.execute("ALTER TABLE items ADD COLUMN n INTEGER NOT NULL DEFAULT 0")
        self.db.execute("UPDATE items SET n=length(data)")

    # --- what this device keeps (`coulomb.keep`) -------------------------------------------------

    def floor(self) -> int:
        """The time this device's items start from: older ones aren't kept
        here, nor taken in again (`add` refuses them). 0: everything."""
        if self._floor is None:
            self._floor = self.config(FLOOR) or 0
        return self._floor

    def cutoff(self, budget: int) -> int:
        """The time from which the newest items fit in `budget` bytes: 0 if they all do."""
        self._check()
        r = self.db.execute("SELECT at FROM (SELECT at, SUM(n) OVER (ORDER BY at DESC, seq DESC) AS s "
                            "FROM items) WHERE s > ? LIMIT 1", (budget,)).fetchone()
        return 0 if r is None else r[0] + 1

    def bytes(self) -> int:
        """About how much room the items take (sealed)."""
        self._check()
        return self.db.execute("SELECT IFNULL(SUM(n), 0) FROM items").fetchone()[0]

    def keep_from(self, at: int) -> int:
        """Items older than `at` dropped from this device; `at` the floor from now on. Returns how many."""
        dropped = 0
        with self.tx():
            self.set_config(FLOOR, at)
            self._floor = None
            for hid, app in self.db.execute("SELECT id, app FROM items WHERE at<?", (at,)).fetchall():
                self.db.execute("DELETE FROM items WHERE id=?", (hid,))
                self._put(_item_path(hid), None)
                self._log("item", app, hid)
                dropped += 1
        return dropped

    def _reset_index(self):
        """An index that isn't these files': emptied (engines' books too), and the key taken from the files."""
        have = [r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                               "AND name NOT LIKE 'sqlite_%'")]
        with self.tx():
            for t in have:
                if t not in ("consumers",):
                    self.db.execute(f"DELETE FROM {t}")
            self.db.execute("DELETE FROM consumers")
            self.db.execute("INSERT INTO meta VALUES('key', ?)", (self._seal(self._k, KEY_AAD),))
            self._sealed_marks_from_now()

    def rebuild(self):
        """The index built again from the files (O(all), only when it's gone).
        Every item is logged as changed, so engines over them rebuild."""
        if self.dir is None:
            return
        with self.tx():
            self.db.execute("DELETE FROM items")
            self.db.execute("DELETE FROM marks")
            self.db.execute("DELETE FROM config")
            for kind in ("i", "m", "c"):
                base = self.dir / kind
                if base.is_dir():
                    for f in sorted(base.rglob("*")):
                        if f.is_file() and not f.name.endswith(".tmp"):
                            self._reindex(f.relative_to(self.dir).as_posix())
        (self.dir / "pending").unlink(missing_ok=True)

    def _export(self):
        """(Once, for an index kept before the files.) Every row written out as its file."""
        with self.tx():
            for seq, hid, app, th, backed, d in self.db.execute(
                    "SELECT seq, id, app, thread, backed, data FROM items").fetchall():
                self._put(_item_path(hid), self._item_file(hid, app, th, seq, backed, decode(self._open(d))))
            for set_, h, v in self.db.execute("SELECT set_, h, v FROM marks").fetchall():
                self._put(_mark_path(set_, h), self._mark_file(set_, h, self._mark_v(set_, h, v)))
            for name, v in self.db.execute("SELECT name, v FROM config").fetchall():
                self._put(_config_path(name), self._seal(self._open(v), AAD + b"c/" + name.encode()))
            self._write_key()

    def _check(self):
        if self._guard:
            raise PurityError("derivation rules must read items through ctx")

    @contextmanager
    def unguarded(self):
        g, self._guard = self._guard, 0
        try:
            yield
        finally:
            self._guard = g

    def h(self, value) -> bytes:
        """The keyed hash a value is found by (an id, a thread, a sender)."""
        return hmac.new(self._k, encode(value), hashlib.sha256).digest()[:16]

    def _seal(self, data: bytes, aad: bytes = AAD) -> bytes:
        return self.vault.seal(data, aad) if self.vault is not None else data

    def _open(self, data: bytes, aad: bytes = AAD) -> bytes:
        return self.vault.unseal(data, aad) if self.vault is not None else data

    def _rows(self, sql: str, *args) -> list[dict]:
        self._check()
        return [decode(self._open(d)) for (d,) in self.db.execute(sql, args)]

    def book(self):
        """Where an engine over these items keeps its work: sealed, in this file."""
        from .derive import SealedBook

        return SealedBook(self.db, self.tx, self._k, self.vault)

    # --- items ------------------------------------------------------------------------------

    def _log(self, kind: str, name: str | None, key: bytes | None):
        self.db.execute("INSERT INTO changes(kind, map, key) VALUES(?,?,?)", (kind, name, key))

    def add(self, x: dict, app: str, thread, backed: bool = False) -> bool:
        """Keep a new item (False if its id is here already)."""
        hid = self.h(x["id"])
        if x["at"] < self.floor():
            return False  # (older than this device keeps)
        with self.tx():
            if self.db.execute("SELECT 1 FROM items WHERE id=?", (hid,)).fetchone() is not None:
                return False
            th = self.h(thread)
            seq = self._index_item(hid, app, th, None, backed, x)
            self._put(_item_path(hid), self._item_file(hid, app, th, seq, backed, x))
            self._log("item", app, hid)
        return True

    def _held(self, hid: bytes):
        """(app, seq, backed, thread hash) of a kept item (None if there's none)."""
        r = self.db.execute("SELECT app, seq, backed, thread FROM items WHERE id=?", (hid,)).fetchone()
        return None if r is None else (r[0], r[1], bool(r[2]), r[3])

    def update(self, x: dict):
        """Write back an item changed in place (scrubbed, delivered...)."""
        hid = self.h(x["id"])
        with self.tx():
            held = self._held(hid)
            if held is None:
                return
            app, seq, backed, th = held
            data = self._seal(encode(x))
            self.db.execute("UPDATE items SET data=?, deleted=?, n=? WHERE id=?",
                            (data, int(bool(x.get("deleted"))), len(data), hid))
            self._put(_item_path(hid), self._item_file(hid, app, th, seq, backed, x))
            self._log("item", app, hid)

    def remove(self, iid: bytes) -> bool:
        hid = self.h(iid)
        with self.tx():
            r = self.db.execute("SELECT app FROM items WHERE id=?", (hid,)).fetchone()
            if r is None:
                return False
            self.db.execute("DELETE FROM items WHERE id=?", (hid,))
            self._put(_item_path(hid), None)
            self._log("item", r[0], hid)
        return True

    def get(self, iid: bytes, app: str | None = None) -> dict | None:
        """The item (of that app, when given)."""
        return self.get_hashed(self.h(iid), app)

    def get_hashed(self, hid: bytes, app: str | None = None) -> dict | None:
        got = self._rows("SELECT data FROM items WHERE id=?" + (" AND app=?" if app else ""),
                         hid, *([app] if app else []))
        return got[0] if got else None

    def app_of(self, iid: bytes) -> str | None:
        self._check()
        r = self.db.execute("SELECT app FROM items WHERE id=?", (self.h(iid),)).fetchone()
        return r[0] if r else None

    def by_ref(self, ref: bytes, thread=None) -> dict | None:
        """The item with this ref (in `thread`, when given): the first kept."""
        if thread is None:
            got = self._rows("SELECT data FROM items WHERE ref=? ORDER BY seq LIMIT 1", self.h(ref))
        else:
            got = self._rows("SELECT data FROM items WHERE ref=? AND thread=? ORDER BY seq LIMIT 1", self.h(ref),
                             self.h(thread))
        return got[0] if got else None

    def from_sender(self, sender: bytes, to: bytes) -> list[dict]:
        """Items of `sender` with ref `to`, or aimed at it."""
        return self._rows("SELECT data FROM items WHERE sender=? AND (ref=? OR tgt=?)", self.h(sender),
                          self.h(to), self.h(to))

    def has_thread(self, thread) -> bool:
        self._check()
        return self.db.execute("SELECT 1 FROM items WHERE thread=? LIMIT 1", (self.h(thread),)).fetchone() is not None

    def in_thread(self, thread, limit: int, before: tuple[int, bytes] | None = None) -> list[dict]:
        """The newest `limit` items of `thread` older than `before` ((at, id)), newest first."""
        sql, args = "SELECT data FROM items WHERE thread=?", [self.h(thread)]
        if before is not None:
            sql += " AND (at<? OR (at=? AND id<?))"
            args += [before[0], before[0], self.h(before[1])]
        return self._rows(sql + " ORDER BY at DESC, id DESC LIMIT ?", *args, limit)

    def thread_ids(self, thread) -> list[bytes]:
        """The keyed hashes of a thread's items."""
        self._check()
        return [h for (h,) in self.db.execute("SELECT id FROM items WHERE thread=?", (self.h(thread),))]

    def last(self) -> dict | None:
        """The item kept most recently."""
        got = self._rows("SELECT data FROM items ORDER BY seq DESC LIMIT 1")
        return got[0] if got else None

    def newest(self, n: int, app: str | None = None) -> list[dict]:
        """The `n` items kept most recently, newest first."""
        if app is None:
            return self._rows("SELECT data FROM items ORDER BY seq DESC LIMIT ?", n)
        return self._rows("SELECT data FROM items WHERE app=? ORDER BY seq DESC LIMIT ?", app, n)

    def span(self, app: str, lo: int, hi: int):
        """An app's items with `at` in [lo, hi), newest first (read as they're taken)."""
        self._check()
        cur = self.db.execute("SELECT data FROM items WHERE app=? AND at>=? AND at<? ORDER BY at DESC, seq DESC",
                              (app, lo, hi))
        for (d,) in cur:
            yield decode(self._open(d))

    def ids(self, app: str | None = None, lo: int | None = None, hi: int | None = None):
        """The ids of an app's items (with `at` in [lo, hi), when given), newest first."""
        self._check()
        sql, args = "SELECT data FROM items WHERE 1", []
        if app is not None:
            sql, args = sql + " AND app=?", [*args, app]
        if lo is not None:
            sql, args = sql + " AND at>=?", [*args, lo]
        if hi is not None:
            sql, args = sql + " AND at<?", [*args, hi]
        for (d,) in self.db.execute(sql + " ORDER BY at DESC", args).fetchall():
            yield decode(self._open(d))["id"]

    def hashed_ids(self, app: str | None = None, lo: int | None = None, hi: int | None = None) -> list[bytes]:
        """`ids`, as their keyed hashes (nothing opened)."""
        self._check()
        sql, args = "SELECT id FROM items WHERE 1", []
        if app is not None:
            sql, args = sql + " AND app=?", [*args, app]
        if lo is not None:
            sql, args = sql + " AND at>=?", [*args, lo]
        if hi is not None:
            sql, args = sql + " AND at<?", [*args, hi]
        return [h for (h,) in self.db.execute(sql + " ORDER BY at DESC", args).fetchall()]

    def nth_at(self, app: str, n: int, lo: int = 0) -> int | None:
        """The time of the `n`th oldest item of an app at or after `lo`."""
        self._check()
        r = self.db.execute("SELECT at FROM items WHERE app=? AND at>=? ORDER BY at LIMIT 1 OFFSET ?",
                            (app, lo, n)).fetchone()
        return r[0] if r else None

    def count(self, app: str | None = None) -> int:
        self._check()
        if app is None:
            return self.db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM items WHERE app=?", (app,)).fetchone()[0]

    def unbacked(self, limit: int, app: str | None = None) -> list[dict]:
        if app is None:
            return self._rows("SELECT data FROM items WHERE backed=0 ORDER BY seq LIMIT ?", limit)
        return self._rows("SELECT data FROM items WHERE backed=0 AND app=? ORDER BY seq LIMIT ?", app, limit)

    def set_backed(self, ids: list[bytes]):
        with self.tx():
            for i in ids:
                hid = self.h(i)
                held = self._held(hid)
                if held is None or held[2]:
                    continue
                app, seq, _, th = held
                self.db.execute("UPDATE items SET backed=1 WHERE id=?", (hid,))
                self._put(_item_path(hid), self._item_file(hid, app, th, seq, True, self.get_hashed(hid)))

    # --- sets (keyed hashes, with an optional value) -----------------------------------------

    def mark(self, set_: str, value, v: bytes | None = None, log: bool = False):
        """`value` in the set (only its keyed hash is kept), with `v` (sealed) if given.
        `log`: in the change log, for rules that read it (`state`)."""
        h = self.h(value)
        with self.tx():
            r = self.db.execute("SELECT v FROM marks WHERE set_=? AND h=?", (set_, h)).fetchone()
            if r is not None and self._mark_v(set_, h, r[0]) == v:
                return
            self.db.execute("INSERT OR REPLACE INTO marks(set_, h, v) VALUES(?,?,?)",
                            (set_, h, self._mark_stored(set_, h, v)))
            self._put(_mark_path(_safe(set_), h), self._mark_file(set_, h, v))
            if log:
                self._log("state", set_, h)

    def _mark_v(self, set_: str, h: bytes, stored: bytes | None) -> bytes | None:
        if stored is None or not self._marks_sealed:
            return stored
        return self._open(stored, _mark_aad(set_, h))

    def _mark_stored(self, set_: str, h: bytes, v: bytes | None) -> bytes | None:
        if v is None or not self._marks_sealed:
            return v
        return self._seal(v, _mark_aad(set_, h))

    def _sealed_marks_from_now(self):
        """(An empty index.) Its mark values are sealed."""
        self.db.execute("INSERT OR REPLACE INTO meta VALUES('marks', 'sealed')")
        self._marks_sealed = True

    def _mark_file(self, set_: str, h: bytes, v: bytes | None) -> bytes:
        return b"" if v is None else b"+" + self._seal(v, _mark_aad(set_, h))

    def _mark_from_file(self, set_: str, h: bytes, data: bytes) -> bytes | None:
        if not data:
            return None
        if data[:1] == b"=":  # (older: the value in the clear -- sealed when the marks are next looked over)
            return data[1:]
        return self._open(data[1:], _mark_aad(set_, h))

    def _seal_marks(self):
        """(Once, from before mark values were sealed.) Each value sealed, in the index and in its file."""
        if self._marks_sealed:
            return
        with self.tx():
            rows = self.db.execute("SELECT set_, h, v FROM marks WHERE v IS NOT NULL").fetchall()
            self._sealed_marks_from_now()
            for set_, h, v in rows:
                self.db.execute("UPDATE marks SET v=? WHERE set_=? AND h=?", (self._mark_stored(set_, h, v), set_, h))
                self._put(_mark_path(set_, h), self._mark_file(set_, h, v))

    def state(self, set_: str, key, default=None):
        """This device's private state for `key` in `set_` (any value; `set_state`):
        sealed, and named by the keyed hash of `key` alone, in the index and its file."""
        v = self.mark_value(set_, key)
        return default if v is None else decode(v)

    def set_state(self, set_: str, key, value):
        """(None: forgotten.) Logged: rules may read it (`derive.Ctx.state`)."""
        if value is None:
            self.unmark(set_, key, log=True)
        else:
            self.mark(set_, key, encode(value), log=True)

    def unmark(self, set_: str, value, log: bool = False):
        h = self.h(value)
        with self.tx():
            if self.db.execute("DELETE FROM marks WHERE set_=? AND h=?", (set_, h)).rowcount:
                self._put(_mark_path(_safe(set_), h), None)
                if log:
                    self._log("state", set_, h)

    def marked(self, set_: str, value) -> bool:
        self._check()
        return self.db.execute("SELECT 1 FROM marks WHERE set_=? AND h=?", (set_, self.h(value))).fetchone() \
            is not None

    def mark_value(self, set_: str, value) -> bytes | None:
        self._check()
        h = self.h(value)
        r = self.db.execute("SELECT v FROM marks WHERE set_=? AND h=?", (set_, h)).fetchone()
        return self._mark_v(set_, h, r[0]) if r else None

    def marks(self, set_: str) -> int:
        self._check()
        return self.db.execute("SELECT COUNT(*) FROM marks WHERE set_=?", (set_,)).fetchone()[0]

    # --- config (sealed values; names in the clear) --------------------------------------------

    def config(self, name: str, default=None):
        self._check()
        r = self.db.execute("SELECT v FROM config WHERE name=?", (name,)).fetchone()
        return decode(self._open(r[0])) if r else default

    def set_config(self, name: str, value):
        with self.tx():
            if self.config(name, _NONE) == value:
                return
            self.db.execute("INSERT OR REPLACE INTO config VALUES(?,?)", (name, self._seal(encode(value))))
            self._put(_config_path(_safe(name)), self._seal(encode(value), AAD + b"c/" + name.encode()))
            self._log("config", name, None)

    # --- change log (read by engines through cursors) ---------------------------------------

    def changes_since(self, rev: int):
        return self.db.execute("SELECT rev, kind, map, key FROM changes WHERE rev>? ORDER BY rev", (rev,)).fetchall()

    def change_rev(self) -> int:
        return self.db.execute("SELECT MAX(rev) FROM changes").fetchone()[0] or 0

    def change_seq(self) -> int:
        """The last change ever logged (pruning doesn't lower it): what tells a view to look again."""
        r = self.db.execute("SELECT seq FROM sqlite_sequence WHERE name='changes'").fetchone()
        return r[0] if r else 0

    def consumer_rev(self, name: str) -> int | None:
        r = self.db.execute("SELECT rev FROM consumers WHERE name=?", (name,)).fetchone()
        return r[0] if r else None

    def set_consumer_rev(self, name: str, rev: int):
        self.db.execute("INSERT OR REPLACE INTO consumers VALUES(?,?)", (name, rev))

    def prune_changes(self):
        low = self.db.execute("SELECT MIN(rev) FROM consumers").fetchone()[0]
        if low is None:
            self.db.execute("DELETE FROM changes")
        else:
            self.db.execute("DELETE FROM changes WHERE rev<=?", (low,))


class _None:
    pass


def _mark_aad(set_: str, h: bytes) -> bytes:
    return AAD + b"m/" + set_.encode() + b"/" + h



_NONE = _None()


def reseal(path: Path, old, new):
    """Everything sealed in the items file at `path` (items, its key, config,
    and the sealed books' memos, dependencies and built entries), from vault
    `old` to `new` (the private tier given its own master key, C.K.4): one
    transaction."""
    from .derive import SealedBook

    def re(b: bytes | None, aad: bytes) -> bytes | None:
        return None if b is None else new.seal(old.unseal(b, aad), aad)

    db = sqlite3.connect(str(path), isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for seq, d in db.execute("SELECT seq, data FROM items").fetchall():
            db.execute("UPDATE items SET data=? WHERE seq=?", (re(d, AAD), seq))
        for name, v in db.execute("SELECT name, v FROM config").fetchall():
            db.execute("UPDATE config SET v=? WHERE name=?", (re(v, AAD), name))
        if db.execute("SELECT 1 FROM meta WHERE k='marks'").fetchone():  # (values sealed: else in the clear still)
            for set_, h, v in db.execute("SELECT set_, h, v FROM marks WHERE v IS NOT NULL").fetchall():
                db.execute("UPDATE marks SET v=? WHERE set_=? AND h=?", (re(v, _mark_aad(set_, h)), set_, h))
        r = db.execute("SELECT v FROM meta WHERE k='key'").fetchone()
        if r:
            db.execute("UPDATE meta SET v=? WHERE k='key'", (re(r[0], KEY_AAD),))
        aad = SealedBook.AAD
        if "memo" in have:
            for rid, v, ks in db.execute("SELECT rowid, value, ks FROM memo").fetchall():
                db.execute("UPDATE memo SET value=?, ks=? WHERE rowid=?", (re(v, aad), re(ks, aad), rid))
        if "deps" in have:
            for rid, sb in db.execute("SELECT rowid, sb FROM deps WHERE sb IS NOT NULL").fetchall():
                db.execute("UPDATE deps SET sb=? WHERE rowid=?", (re(sb, aad), rid))
        if "imap" in have:
            for rid, v in db.execute("SELECT rowid, value FROM imap").fetchall():
                db.execute("UPDATE imap SET value=? WHERE rowid=?", (re(v, aad), rid))
        _reseal_files(files_of(Path(path)), re)
        db.execute("COMMIT")
    finally:
        db.close()


def _reseal_files(d: Path, re):
    """The files' sealed parts under a new vault (each file replaced whole: a crash leaves each old or new)."""
    from .vault import write_atomic

    if not d.is_dir():
        return
    if (d / "key").exists():
        write_atomic(d / "key", re((d / "key").read_bytes(), KEY_AAD))
    for f in (d / "i").rglob("*") if (d / "i").is_dir() else ():
        if f.is_file() and not f.name.endswith(".tmp"):
            write_atomic(f, re(f.read_bytes(), AAD + bytes.fromhex(f.name)))
    for f in (d / "c").iterdir() if (d / "c").is_dir() else ():
        if f.is_file() and not f.name.endswith(".tmp"):
            write_atomic(f, re(f.read_bytes(), AAD + b"c/" + f.name.encode()))
    for f in (d / "m").rglob("*") if (d / "m").is_dir() else ():
        if f.is_file() and not f.name.endswith(".tmp"):
            data = f.read_bytes()
            if data[:1] == b"+":  # (a sealed value: b"", none; b"=", older, in the clear)
                write_atomic(f, b"+" + re(data[1:], _mark_aad(f.parent.name, bytes.fromhex(f.name))))


def drop(path: Path):
    """The items database at `path` and its files, gone (the tier dropped: C.K.2)."""
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    shutil.rmtree(files_of(Path(path)), ignore_errors=True)


def migrate_dm_log(items: Items, path: Path, vault, app: str, thread_of):
    """(History from before `items`.) Move a `dmlog` file's items and sets
    into `items` (which took that history's hash key, so the sets carry
    over as they are), then delete it. Its word index is built again by
    rules; its "request" and "index" sets aren't kept (rules derive them)."""
    old = sqlite3.connect(str(path), isolation_level=None)
    try:
        def opened(d):
            return decode(vault.unseal(d, b"coulomb/dm-log") if vault is not None else d)

        with items.tx():
            for backed, d in old.execute("SELECT backed, data FROM items ORDER BY seq").fetchall():
                x = opened(d)
                items.add(x, app, thread_of(x), backed=bool(backed))
            for set_, h, v in old.execute("SELECT set_, h, v FROM marks WHERE set_ NOT IN ('request', 'index')"):
                items.db.execute("INSERT OR REPLACE INTO marks VALUES(?,?,?)", (set_, h, items._mark_stored(set_, h, v)))
                items._put(_mark_path(set_, h), items._mark_file(set_, h, v))
    finally:
        old.close()
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
