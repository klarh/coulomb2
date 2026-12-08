"""A device's word index over records in its store (design C.B.7): circle
posts, which only members can open, and the rooms it's in.

The message history (`dmlog`) uses the same index, in tables of its own
file. Words are kept as keyed hashes of their beginnings (`words`). Each indexed record is a row: its kind, its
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
CREATE TABLE IF NOT EXISTS {p}docs(doc INTEGER PRIMARY KEY, kind INTEGER NOT NULL, at INTEGER NOT NULL,
  rh BLOB NOT NULL UNIQUE, ref BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS {p}docs_at ON {p}docs(at, rh);
CREATE TABLE IF NOT EXISTS {p}words(h BLOB NOT NULL, doc INTEGER NOT NULL, PRIMARY KEY(h, doc)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS {p}words_doc ON {p}words(doc);
CREATE TABLE IF NOT EXISTS {p}meta(k TEXT PRIMARY KEY, v BLOB);
"""
AAD = b"coulomb/search-ref"


class WordIndex:
    """In a file of its own (`path`), or in tables of another's database
    (`db`: a function giving its connection; `prefix` names the tables).
    `vault`: what seals record ids (None: ids that say nothing already)."""

    def __init__(self, path: Path | str | None, key: bytes, vault=None, *, db=None, prefix: str = ""):
        self.path, self._k, self.vault = path, key, vault
        self._host, self._p = db, prefix
        self._db: sqlite3.Connection | None = None

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            if self._host is not None:
                conn = self._host()
            else:
                conn = sqlite3.connect(str(self.path) if self.path else ":memory:", isolation_level=None)
                if self.path:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA journal_size_limit=1048576")
            conn.executescript(SCHEMA.format(p=self._p))
            self._db = conn
        return self._db

    def close(self):
        if self._db is not None and self._host is None:
            self._db.close()
        self._db = None

    def get(self, k: str, default=None):
        r = self.db.execute(f"SELECT v FROM {self._p}meta WHERE k=?", (k,)).fetchone()
        return decode(r[0]) if r else default

    def set(self, k: str, v):
        self.db.execute(f"INSERT OR REPLACE INTO {self._p}meta VALUES(?,?)", (k, encode(v)))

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
            cur = self.db.execute(f"INSERT INTO {self._p}docs(kind, at, rh, ref) VALUES(?,?,?,?)",
                                  (kind, int(at), self._rh(ref), self._seal(ref)))
            self.db.executemany(f"INSERT OR IGNORE INTO {self._p}words(h, doc) VALUES(?,?)",
                                [(self._wh(k), cur.lastrowid) for k in keys])

    def _drop(self, rh: bytes):
        r = self.db.execute(f"SELECT doc FROM {self._p}docs WHERE rh=?", (rh,)).fetchone()
        if r is not None:
            self.db.execute(f"DELETE FROM {self._p}words WHERE doc=?", (r[0],))
            self.db.execute(f"DELETE FROM {self._p}docs WHERE doc=?", (r[0],))

    def drop(self, ref: bytes):
        with self.db:
            self._drop(self._rh(ref))

    def drop_kind(self, kind: int):
        with self.db:
            self.db.execute(f"DELETE FROM {self._p}words WHERE doc IN (SELECT doc FROM {self._p}docs WHERE kind=?)", (kind,))
            self.db.execute(f"DELETE FROM {self._p}docs WHERE kind=?", (kind,))

    def drop_before(self, at: int) -> int:
        with self.db:
            self.db.execute(f"DELETE FROM {self._p}words WHERE doc IN (SELECT doc FROM {self._p}docs WHERE at<?)", (at,))
            return self.db.execute(f"DELETE FROM {self._p}docs WHERE at<?", (at,)).rowcount

    def clear(self):
        with self.db:
            self.db.execute(f"DELETE FROM {self._p}words")
            self.db.execute(f"DELETE FROM {self._p}docs")

    def rows(self) -> int:
        """Word rows (what the index's size goes by)."""
        return self.db.execute(f"SELECT COUNT(*) FROM {self._p}words").fetchone()[0]

    def oldest(self, n: int) -> int | None:
        """The time of the `n`th oldest record indexed."""
        r = self.db.execute(f"SELECT at FROM {self._p}docs ORDER BY at LIMIT 1 OFFSET ?", (n,)).fetchone()
        return r[0] if r else None

    def search(self, terms: list[str], kinds: list[int], limit: int, before: tuple[int, bytes] | None = None) \
            -> list[tuple[tuple[int, bytes], int, bytes]]:
        """[((at, key), kind, record id)] whose words the index says include
        every term, newest first, older than `before`. Candidates only."""
        if not terms or not kinds:
            return []
        sql = " INTERSECT ".join([f"SELECT doc FROM {self._p}words WHERE h=?"] * len(terms))
        args: list = [self._wh(t[:PREFIX]) for t in terms]
        where = f"WHERE d.kind IN ({','.join('?' * len(kinds))})"
        args += kinds
        if before is not None:
            where += " AND (d.at<? OR (d.at=? AND d.rh<?))"
            args += [before[0], before[0], before[1]]
        rows = self.db.execute(f"SELECT d.at, d.rh, d.kind, d.ref FROM {self._p}docs d JOIN ({sql}) w ON w.doc=d.doc {where} "
                               "ORDER BY d.at DESC, d.rh DESC LIMIT ?", (*args, limit)).fetchall()
        return [((at, rh), kind, self._open(ref)) for at, rh, kind, ref in rows]
