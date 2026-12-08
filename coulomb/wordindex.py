"""A device's word index over records in its store (design C.B.7): circle
posts, which only members can open, and the rooms it's in.

Like the message history's index (`dmlog`), words are kept as keyed hashes
of their beginnings (`words`). Each indexed record is a row: its kind, its
time, a keyed hash of its id (to replace or drop it) and its id sealed
under the device's vault. The file alone says how often hashed words occur
together, not the words or which records hold them. It's in the private
tier, beside the history, and only proposes candidates: what's shown is
checked against the record as it reads now.
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from pathlib import Path

from .codec import decode, encode
from .words import PREFIX, word_keys

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(doc INTEGER PRIMARY KEY, kind INTEGER NOT NULL, at INTEGER NOT NULL,
  rh BLOB NOT NULL UNIQUE, ref BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS docs_at ON docs(at, rh);
CREATE TABLE IF NOT EXISTS words(h BLOB NOT NULL, doc INTEGER NOT NULL, PRIMARY KEY(h, doc)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS words_doc ON words(doc);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v BLOB);
"""
AAD = b"coulomb/search-ref"


class WordIndex:
    def __init__(self, path: Path | str | None, key: bytes, vault=None):
        self.path, self._k, self.vault = path, key, vault
        self._db: sqlite3.Connection | None = None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            self._db = sqlite3.connect(str(self.path) if self.path else ":memory:", isolation_level=None)
            if self.path:
                self._db.execute("PRAGMA journal_mode=WAL")
                self._db.execute("PRAGMA journal_size_limit=1048576")
            self._db.executescript(SCHEMA)
        return self._db

    def close(self):
        if self._db is not None:
            self._db.close()
            self._db = None

    def get(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return decode(r[0]) if r else default

    def set(self, k: str, v):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, encode(v)))

    def _wh(self, key: str) -> bytes:
        return hmac.new(self._k, b"word:" + key.encode(), hashlib.sha256).digest()[:8]

    def _rh(self, ref: bytes) -> bytes:
        return hmac.new(self._k, b"ref:" + ref, hashlib.sha256).digest()[:16]

    def _seal(self, ref: bytes) -> bytes:
        return self.vault.seal(ref, AAD) if self.vault is not None else ref

    def _open(self, data: bytes) -> bytes:
        return self.vault.unseal(data, AAD) if self.vault is not None else data

    def put(self, kind: int, ref: bytes, at: int, text: str):
        """Index (again) the record `ref`: its words now replace any before."""
        keys = word_keys(text)
        with self.db:
            self._drop(self._rh(ref))
            if not keys:
                return
            cur = self.db.execute("INSERT INTO docs(kind, at, rh, ref) VALUES(?,?,?,?)",
                                  (kind, int(at), self._rh(ref), self._seal(ref)))
            self.db.executemany("INSERT OR IGNORE INTO words(h, doc) VALUES(?,?)",
                                [(self._wh(k), cur.lastrowid) for k in keys])

    def _drop(self, rh: bytes):
        r = self.db.execute("SELECT doc FROM docs WHERE rh=?", (rh,)).fetchone()
        if r is not None:
            self.db.execute("DELETE FROM words WHERE doc=?", (r[0],))
            self.db.execute("DELETE FROM docs WHERE doc=?", (r[0],))

    def drop(self, ref: bytes):
        with self.db:
            self._drop(self._rh(ref))

    def drop_kind(self, kind: int):
        with self.db:
            self.db.execute("DELETE FROM words WHERE doc IN (SELECT doc FROM docs WHERE kind=?)", (kind,))
            self.db.execute("DELETE FROM docs WHERE kind=?", (kind,))

    def drop_before(self, at: int) -> int:
        with self.db:
            self.db.execute("DELETE FROM words WHERE doc IN (SELECT doc FROM docs WHERE at<?)", (at,))
            return self.db.execute("DELETE FROM docs WHERE at<?", (at,)).rowcount

    def rows(self) -> int:
        """Word rows (what the index's size goes by)."""
        return self.db.execute("SELECT COUNT(*) FROM words").fetchone()[0]

    def oldest(self, n: int) -> int | None:
        """The time of the `n`th oldest record indexed."""
        r = self.db.execute("SELECT at FROM docs ORDER BY at LIMIT 1 OFFSET ?", (n,)).fetchone()
        return r[0] if r else None

    def search(self, terms: list[str], kinds: list[int], limit: int, before: tuple[int, bytes] | None = None) \
            -> list[tuple[tuple[int, bytes], int, bytes]]:
        """[((at, key), kind, record id)] whose words the index says include
        every term, newest first, older than `before`. Candidates only."""
        if not terms or not kinds:
            return []
        sql = " INTERSECT ".join(["SELECT doc FROM words WHERE h=?"] * len(terms))
        args: list = [self._wh(t[:PREFIX]) for t in terms]
        where = f"WHERE d.kind IN ({','.join('?' * len(kinds))})"
        args += kinds
        if before is not None:
            where += " AND (d.at<? OR (d.at=? AND d.rh<?))"
            args += [before[0], before[0], before[1]]
        rows = self.db.execute(f"SELECT d.at, d.rh, d.kind, d.ref FROM docs d JOIN ({sql}) w ON w.doc=d.doc {where} "
                               "ORDER BY d.at DESC, d.rh DESC LIMIT ?", (*args, limit)).fetchall()
        return [((at, rh), kind, self._open(ref)) for at, rh, kind, ref in rows]
