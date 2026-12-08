"""A device's message history, one row per item (design C.B.7): read and
written a page or an item at a time, so nothing about messaging costs in
proportion to how much was ever said.

Rows live in a SQLite file of the device's own (`dm.sqlite`, beside
`dm.sealed`). Each item is sealed by the device's vault, as the rest of its
messaging state is; what queries need stands beside it as keyed hashes (an
HMAC under a key kept in the sealed state), so the file alone doesn't say
who talks with whom: the conversation, the item's id and ref, the target of
a reaction, edit or deletion, the sender. Times stay in the clear (a
conversation is read newest first, by time), as do two flags: whether an
item is a control (a reaction, an edit, a deletion) or shown, and whether
it counts as content (for unread counts).

Search (`search`): the words of each item's text, kept as keyed hashes too
(`words`): a word's prefixes, so "mee" finds "meeting". The index only
proposes items; what's shown is checked against the item as it reads now
(edited, deleted), so a hash collision or a stale word never shows. The
file alone gives away how often hashed words occur together, not the words.
Rows from before the index are added newest first, a batch at a time
(`index_backlog`).

Also here, as sets of keyed hashes: the entity ids already handled
(`seen`), the refs ever held (`refs`: a message reaching us twice, by inbox
and by a backup, is kept once), deletions (`retracted`: a deletion can
arrive before its target), and the history backup records already merged.
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from pathlib import Path

from .codec import decode, encode
from .words import PREFIX, matches, query_terms, word_keys, words  # noqa: F401 -- (search's, used from here)

SHOWN, CONTROL_ROW, SILENT = 0, 1, 2  # kind: in a conversation's pages; folded into them; kept only

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  id BLOB NOT NULL UNIQUE, conv BLOB NOT NULL, at INTEGER NOT NULL, kind INTEGER NOT NULL,
  content INTEGER NOT NULL, mine INTEGER NOT NULL, ref BLOB, tgt BLOB, sender BLOB,
  deleted INTEGER NOT NULL DEFAULT 0, backed INTEGER NOT NULL DEFAULT 0, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS items_conv ON items(conv, kind, at, id);
CREATE INDEX IF NOT EXISTS items_ref ON items(ref);
CREATE INDEX IF NOT EXISTS items_tgt ON items(conv, tgt);
CREATE INDEX IF NOT EXISTS items_sender ON items(sender);
CREATE INDEX IF NOT EXISTS items_unbacked ON items(backed) WHERE backed=0;
CREATE TABLE IF NOT EXISTS convs(conv BLOB PRIMARY KEY, at INTEGER NOT NULL, data BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS convs_at ON convs(at);
CREATE TABLE IF NOT EXISTS marks(set_ TEXT NOT NULL, h BLOB NOT NULL, v BLOB, PRIMARY KEY(set_, h)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS words(h BLOB NOT NULL, seq INTEGER NOT NULL, PRIMARY KEY(h, seq)) WITHOUT ROWID;
"""
def item_text(x: dict) -> str:
    """The searchable text of a history item (a message's, or an edit's new text)."""
    inner = x.get("inner") or {}
    t = inner.get("text")
    if not isinstance(t, str) and isinstance(inner.get("set"), dict):
        t = inner["set"].get("text")
    return t if isinstance(t, str) else ""


def reseal(path: Path, old, new):
    """Every sealed row of the history at `path`, from vault `old` to `new`
    (the private tier given its own master key, C.K.4): one transaction."""
    db = sqlite3.connect(str(path), isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        for table, key in (("items", "seq"), ("convs", "conv")):
            for k, d in db.execute(f"SELECT {key}, data FROM {table}").fetchall():  # (fixed names)
                db.execute(f"UPDATE {table} SET data=? WHERE {key}=?",
                           (new.seal(old.unseal(d, b"coulomb/dm-log"), b"coulomb/dm-log"), k))
        db.execute("COMMIT")
    finally:
        db.close()


class DmLog:
    """`kind(item)` -> SHOWN, CONTROL_ROW or SILENT; `content(item)` -> bool;
    `listed(item)` -> whether it moves its conversation up the list."""

    def __init__(self, path: Path | None, key: bytes, vault=None, *, kind, content, listed, me: bytes | None):
        self.path, self._k, self.vault = path, key, vault
        self.kind_of, self.content_of, self.listed_of, self.me = kind, content, listed, me
        self._db: sqlite3.Connection | None = None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = sqlite3.connect(str(self.path) if self.path else ":memory:", isolation_level=None)
            if self.path:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA journal_size_limit=1048576")
            self._db.executescript(SCHEMA)
            if self._db.execute("SELECT 1 FROM marks WHERE set_='index' AND h=?", (b"below",)).fetchone() is None:
                # (rows kept before there was an index: added newest first by `index_backlog`)
                top = self._db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM items").fetchone()[0]
                self._db.execute("INSERT INTO marks VALUES('index', ?, ?)", (b"below", top.to_bytes(8, "big")))
        return self._db

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    @property
    def version(self) -> int:
        """Changes when anything here changes (rows written on this connection)."""
        return self.db.total_changes

    # --- encoding ---------------------------------------------------------------------------

    def h(self, value) -> bytes:
        """The keyed hash a value is found by (a conversation, an id, a sender)."""
        return hmac.new(self._k, encode(value), hashlib.sha256).digest()[:16]

    def _seal(self, x: dict) -> bytes:
        data = encode(x)
        return self.vault.seal(data, b"coulomb/dm-log") if self.vault is not None else data

    def _open(self, data: bytes) -> dict:
        return decode(self.vault.unseal(data, b"coulomb/dm-log") if self.vault is not None else data)

    def _rows(self, sql: str, *args) -> list[dict]:
        return [self._open(d) for (d,) in self.db.execute(sql, args)]

    # --- items ------------------------------------------------------------------------------

    def add(self, x: dict, backed: bool = False) -> bool:
        """Keep a new item (False if its id is here already)."""
        to = x["inner"].get("to")
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO items(id, conv, at, kind, content, mine, ref, tgt, sender, deleted, backed, data) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.h(x["id"]), self.h(x["conv"]), int(x["at"]), self.kind_of(x), int(self.content_of(x)),
                     int(x["from"] == self.me), self.h(x["ref"]) if x.get("ref") is not None else None,
                     self.h(to) if isinstance(to, bytes) else None,
                     self.h(x["from"]) if x.get("from") else None, int(bool(x.get("deleted"))), int(backed),
                     self._seal(x)))
                self._index(self.db.execute("SELECT last_insert_rowid()").fetchone()[0], x)
                if x.get("request"):
                    self.mark("request", x["conv"])
                if self.listed_of(x):
                    self.db.execute("INSERT INTO convs(conv, at, data) VALUES(?,?,?) ON CONFLICT(conv) DO UPDATE "
                                    "SET at=max(at, excluded.at)",
                                    (self.h(x["conv"]), int(x["at"]), self._seal({"conv": x["conv"]})))
        except sqlite3.IntegrityError:
            return False
        return True

    def update(self, x: dict):
        """Write back an item changed in place (scrubbed, delivered...)."""
        with self.db:
            self.db.execute("UPDATE items SET data=?, deleted=? WHERE id=?",
                            (self._seal(x), int(bool(x.get("deleted"))), self.h(x["id"])))
            if x.get("deleted"):
                self._unindex(self.h(x["id"]))

    def remove(self, iid: bytes) -> bool:
        with self.db:
            self._unindex(self.h(iid))
            return self.db.execute("DELETE FROM items WHERE id=?", (self.h(iid),)).rowcount > 0

    # --- search -----------------------------------------------------------------------------
    # (what's indexed follows the device's choice: `floor`, a time below which nothing is, and
    # `indexing`, whether at all: chat.search.Search sets both)

    floor = 0
    indexing = True

    def _wh(self, key: str) -> bytes:
        return hmac.new(self._k, b"word:" + key.encode(), hashlib.sha256).digest()[:8]

    def _index(self, seq: int, x: dict):
        if x.get("deleted") or not self.indexing or int(x.get("at") or 0) < self.floor:
            return
        self.db.executemany("INSERT OR IGNORE INTO words(h, seq) VALUES(?,?)",
                            [(self._wh(k), seq) for k in word_keys(item_text(x))])

    def _unindex(self, hid: bytes):
        r = self.db.execute("SELECT seq FROM items WHERE id=?", (hid,)).fetchone()
        if r is not None:
            self.db.execute("DELETE FROM words WHERE seq=?", (r[0],))

    def _below(self) -> int:
        return int.from_bytes(self.db.execute("SELECT v FROM marks WHERE set_='index' AND h=?",
                                              (b"below",)).fetchone()[0], "big")

    def _set_below(self, seq: int):
        self.db.execute("UPDATE marks SET v=? WHERE set_='index' AND h=?", (seq.to_bytes(8, "big"), b"below"))

    def index_backlog(self, n: int = 500) -> int:
        """Index up to `n` more rows not indexed yet (kept before the index,
        or before indexing was turned on), newest first, down to `floor`;
        how many are left."""
        below = self._below()
        if below <= 1 or not self.indexing:
            return 0
        rows = self.db.execute("SELECT seq, data FROM items WHERE seq<? AND at>=? ORDER BY seq DESC LIMIT ?",
                               (below, self.floor, n)).fetchall()
        with self.db:
            for seq, d in rows:
                self._index(seq, self._open(d))
            low = rows[-1][0] if len(rows) == n else 1
            self._set_below(low)
        return self.db.execute("SELECT COUNT(*) FROM items WHERE seq<? AND at>=?", (low, self.floor)).fetchone()[0]

    def unindex_all(self):
        """(Indexing turned off.) No words kept; turned on again, everything is indexed anew."""
        with self.db:
            self.db.execute("DELETE FROM words")
            self._set_below(self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM items").fetchone()[0])

    def unindex_before(self, at: int) -> int:
        """Words of items older than `at` leave (the floor went up)."""
        return self.db.execute("DELETE FROM words WHERE seq IN (SELECT seq FROM items WHERE at<?)", (at,)).rowcount

    def index_rows(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM words").fetchone()[0]

    def oldest_indexed(self, n: int) -> int | None:
        """The time of the `n`th oldest indexed item (for a floor that drops about n)."""
        r = self.db.execute("SELECT at FROM items WHERE seq IN (SELECT DISTINCT seq FROM words) ORDER BY at "
                            "LIMIT 1 OFFSET ?", (n,)).fetchone()
        return r[0] if r else None

    def search(self, terms: list[str], limit: int, before: tuple[int, bytes] | None = None) \
            -> list[tuple[tuple[int, bytes], dict]]:
        """[((at, key), item)] whose text the index says has every term,
        newest first, older than `before`. Candidates only: check them."""
        if not terms:
            return []
        keys = [self._wh(t[:PREFIX]) for t in terms]
        sql = " INTERSECT ".join(["SELECT seq FROM words WHERE h=?"] * len(keys))
        args: list = list(keys)
        where = ""
        if before is not None:
            where = "WHERE i.at<? OR (i.at=? AND i.id<?)"
            args += [before[0], before[0], before[1]]
        rows = self.db.execute(f"SELECT i.at, i.id, i.data FROM items i JOIN ({sql}) w ON w.seq=i.seq {where} "
                               "ORDER BY i.at DESC, i.id DESC LIMIT ?", (*args, limit)).fetchall()
        return [((at, k), self._open(d)) for at, k, d in rows]

    def get(self, iid: bytes) -> dict | None:
        got = self._rows("SELECT data FROM items WHERE id=?", self.h(iid))
        return got[0] if got else None

    def by_ref(self, ref: bytes, conv=None) -> dict | None:
        """The item with this ref (in `conv`, when given)."""
        if conv is None:
            got = self._rows("SELECT data FROM items WHERE ref=? ORDER BY seq LIMIT 1", self.h(ref))
        else:
            got = self._rows("SELECT data FROM items WHERE ref=? AND conv=? ORDER BY seq LIMIT 1", self.h(ref),
                             self.h(conv))
        return got[0] if got else None

    def last(self) -> dict | None:
        """The item kept most recently."""
        got = self._rows("SELECT data FROM items ORDER BY seq DESC LIMIT 1")
        return got[0] if got else None

    def newest(self, n: int) -> list[dict]:
        """The `n` items kept most recently, newest first."""
        return self._rows("SELECT data FROM items ORDER BY seq DESC LIMIT ?", n)

    def from_sender(self, sender: bytes, to: bytes) -> list[dict]:
        """Items of `sender` with ref `to`, or aimed at it (edits)."""
        return self._rows("SELECT data FROM items WHERE sender=? AND (ref=? OR tgt=?)", self.h(sender),
                          self.h(to), self.h(to))

    def has_conv(self, conv) -> bool:
        return self.db.execute("SELECT 1 FROM items WHERE conv=? LIMIT 1", (self.h(conv),)).fetchone() is not None

    def page(self, conv, limit: int | None = None, before: tuple[int, bytes] | None = None,
             silent: bool = False, after: tuple[int, bytes] | None = None) -> tuple[list[dict], bool]:
        """(the newest `limit` shown items of `conv` older than `before` ((at,
        id): an item's place), and not older than `after`, oldest first;
        whether older ones exist). `silent`: SILENT items too. `limit` None:
        all of them."""
        kinds = (SHOWN, SILENT) if silent else (SHOWN,)
        sql = f"SELECT data FROM items WHERE conv=? AND kind IN ({','.join('?' * len(kinds))})"
        args: list = [self.h(conv), *kinds]
        if before is not None:
            sql += " AND (at<? OR (at=? AND id<?))"  # (ids compare as their keyed hashes: an order, stable)
            args += [before[0], before[0], self.h(before[1])]
        if after is not None:
            sql += " AND (at>? OR (at=? AND id>=?))"
            args += [after[0], after[0], self.h(after[1])]
        sql += " ORDER BY at DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit + 1)
        got = self._rows(sql, *args)
        more = limit is not None and len(got) > limit
        got = got[:limit] if limit is not None else got
        if after is not None and not more:  # (anything older than what's asked for)
            more = self.db.execute(
                f"SELECT 1 FROM items WHERE conv=? AND kind IN ({','.join('?' * len(kinds))}) "
                "AND (at<? OR (at=? AND id<?)) LIMIT 1",
                (self.h(conv), *kinds, after[0], after[0], self.h(after[1]))).fetchone() is not None
        got.sort(key=lambda x: (x["at"], self.h(x["id"])))
        return got, more

    def controls(self, conv, refs: list[bytes]) -> list[dict]:
        """The reactions, edits and deletions in `conv` aimed at these refs, in time order."""
        out: list[dict] = []
        hs = [self.h(r) for r in refs]
        for i in range(0, len(hs), 500):
            chunk = hs[i:i + 500]
            out += self._rows(f"SELECT data FROM items WHERE conv=? AND kind=? AND tgt IN ({','.join('?' * len(chunk))})",
                              self.h(conv), CONTROL_ROW, *chunk)
        return sorted(out, key=lambda x: (x["at"], self.h(x["id"])))

    def latest(self, conv, content_only: bool = True) -> dict | None:
        """The newest shown (content) item of `conv`."""
        got = self._rows("SELECT data FROM items WHERE conv=? AND kind=?" + (" AND content=1" if content_only else "")
                         + " ORDER BY at DESC, id DESC LIMIT 1", self.h(conv), SHOWN)
        return got[0] if got else None

    def latest_at(self, conv) -> int:
        r = self.db.execute("SELECT MAX(at) FROM items WHERE conv=?", (self.h(conv),)).fetchone()
        return r[0] or 0

    def unread(self, conv, after: int) -> int:
        """Content from others in `conv` after `after`, not deleted."""
        return self.db.execute(
            "SELECT COUNT(*) FROM items WHERE conv=? AND kind=? AND at>? AND content=1 AND mine=0 "
            "AND sender IS NOT NULL AND deleted=0", (self.h(conv), SHOWN, after)).fetchone()[0]

    def conversations(self) -> list[tuple[object, int]]:
        """[(conversation, latest at)], newest first."""
        return [(self._open(d)["conv"], at) for d, at in
                self.db.execute("SELECT data, at FROM convs ORDER BY at DESC")]

    def unbacked(self, limit: int) -> list[dict]:
        return self._rows("SELECT data FROM items WHERE backed=0 ORDER BY seq LIMIT ?", limit)

    def set_backed(self, ids: list[bytes]):
        with self.db:
            self.db.executemany("UPDATE items SET backed=1 WHERE id=?", [(self.h(i),) for i in ids])

    # --- sets -------------------------------------------------------------------------------

    def mark(self, set_: str, value, v: bytes | None = None):
        self.db.execute("INSERT OR REPLACE INTO marks(set_, h, v) VALUES(?,?,?)", (set_, self.h(value), v))

    def marked(self, set_: str, value) -> bool:
        return self.db.execute("SELECT 1 FROM marks WHERE set_=? AND h=?", (set_, self.h(value))).fetchone() \
            is not None

    def mark_value(self, set_: str, value) -> bytes | None:
        r = self.db.execute("SELECT v FROM marks WHERE set_=? AND h=?", (set_, self.h(value))).fetchone()
        return r[0] if r else None

    def count(self, set_: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM marks WHERE set_=?", (set_,)).fetchone()[0]
