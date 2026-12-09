"""Private items (design C.X.2): what this device opened, kept sealed, one
row each -- the core's output of encryption, and the private engine's
source.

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
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .codec import decode, encode
from .store import PurityError

AAD = b"coulomb/items"
KEY_AAD = b"coulomb/items-key"

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id BLOB NOT NULL UNIQUE, app TEXT NOT NULL, thread BLOB NOT NULL, at INTEGER NOT NULL,
  ref BLOB, tgt BLOB, sender BLOB, deleted INTEGER NOT NULL DEFAULT 0, backed INTEGER NOT NULL DEFAULT 0,
  data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS items_thread ON items(thread, at, id);
CREATE INDEX IF NOT EXISTS items_app ON items(app, at);
CREATE INDEX IF NOT EXISTS items_ref ON items(ref);
CREATE INDEX IF NOT EXISTS items_sender ON items(sender);
CREATE INDEX IF NOT EXISTS items_unbacked ON items(backed) WHERE backed=0;
CREATE TABLE IF NOT EXISTS marks(set_ TEXT NOT NULL, h BLOB NOT NULL, v BLOB, PRIMARY KEY(set_, h)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY, v BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS changes(rev INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, map TEXT, key BLOB);
CREATE TABLE IF NOT EXISTS consumers(name TEXT PRIMARY KEY, rev INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB NOT NULL);
"""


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
        self.db = sqlite3.connect(str(path) if path else ":memory:", isolation_level=None)
        if path:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA journal_size_limit=1048576")
        self.db.executescript(SCHEMA)
        self._depth = 0
        self._guard = 0  # >0 while a derivation rule runs (see derive.Ctx)
        r = self.db.execute("SELECT v FROM meta WHERE k='key'").fetchone()
        if r is None:
            self._k = key or os.urandom(32)
            self.db.execute("INSERT INTO meta VALUES('key', ?)", (self._seal(self._k, KEY_AAD),))
        else:
            self._k = self._open(r[0], KEY_AAD)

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
        to = x["inner"].get("to")
        hid = self.h(x["id"])
        try:
            with self.tx():
                self.db.execute(
                    "INSERT INTO items(id, app, thread, at, ref, tgt, sender, deleted, backed, data) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (hid, app, self.h(thread), int(x["at"]), self.h(x["ref"]) if x.get("ref") is not None else None,
                     self.h(to) if isinstance(to, bytes) else None, self.h(x["from"]) if x.get("from") else None,
                     int(bool(x.get("deleted"))), int(backed), self._seal(encode(x))))
                self._log("item", app, hid)
        except sqlite3.IntegrityError:
            return False
        return True

    def update(self, x: dict):
        """Write back an item changed in place (scrubbed, delivered...)."""
        hid = self.h(x["id"])
        with self.tx():
            r = self.db.execute("SELECT app FROM items WHERE id=?", (hid,)).fetchone()
            if r is None:
                return
            self.db.execute("UPDATE items SET data=?, deleted=? WHERE id=?",
                            (self._seal(encode(x)), int(bool(x.get("deleted"))), hid))
            self._log("item", r[0], hid)

    def remove(self, iid: bytes) -> bool:
        hid = self.h(iid)
        with self.tx():
            r = self.db.execute("SELECT app FROM items WHERE id=?", (hid,)).fetchone()
            if r is None:
                return False
            self.db.execute("DELETE FROM items WHERE id=?", (hid,))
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
            self.db.executemany("UPDATE items SET backed=1 WHERE id=?", [(self.h(i),) for i in ids])

    # --- sets (keyed hashes, with an optional value) -----------------------------------------

    def mark(self, set_: str, value, v: bytes | None = None):
        self.db.execute("INSERT OR REPLACE INTO marks(set_, h, v) VALUES(?,?,?)", (set_, self.h(value), v))

    def unmark(self, set_: str, value):
        self.db.execute("DELETE FROM marks WHERE set_=? AND h=?", (set_, self.h(value)))

    def marked(self, set_: str, value) -> bool:
        self._check()
        return self.db.execute("SELECT 1 FROM marks WHERE set_=? AND h=?", (set_, self.h(value))).fetchone() \
            is not None

    def mark_value(self, set_: str, value) -> bytes | None:
        self._check()
        r = self.db.execute("SELECT v FROM marks WHERE set_=? AND h=?", (set_, self.h(value))).fetchone()
        return r[0] if r else None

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
        db.execute("COMMIT")
    finally:
        db.close()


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
                items.db.execute("INSERT OR REPLACE INTO marks VALUES(?,?,?)", (set_, h, v))
    finally:
        old.close()
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
