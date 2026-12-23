"""Full-text search for a query service (design C.A.3), behind a flag.

The one place a query service processes text. Its costs are the operator's
to set, and enforced, never just described:

  * storage: a token index only (SQLite FTS5, contentless: post text is not
    kept, only what's needed to find a post), capped by `days` (older posts
    leave), `max_posts` and `max_mb` (the oldest leave first);
  * load on authors' storage: at most `fetch_per_round` records fetched per
    check round, newest first; the rest wait for later rounds (or age out);
  * load on the service: at most `qps` searches a second, `MAX_TERMS` terms
    each, answers of at most QUERY_MAX pointers.

Erasure (II.9): a post deleted, edited or dropped from the set leaves the
index when its owner's head shows it (removed rows are merged away by
`prune`). Answers are pointers, like every query answer: readers fetch and
verify the post at its author's site.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path

MAX_TERMS = 8
TERM_MAX = 64
QUERY_CHARS = 200
SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY, entity BLOB UNIQUE, owner BLOB, created INT, type TEXT);
CREATE INDEX IF NOT EXISTS docs_created ON docs(created, id);
CREATE INDEX IF NOT EXISTS docs_owner ON docs(owner);
CREATE TABLE IF NOT EXISTS pending(entity BLOB PRIMARY KEY, owner BLOB, created INT);
CREATE INDEX IF NOT EXISTS pending_created ON pending(created);
"""
FTS = ("CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(body, content='', contentless_delete=1, "
       "tokenize='unicode61 remove_diacritics 2')")


class SearchError(Exception):
    pass


class SearchIndex:
    """Tokens of members' posts, with the caps above. Used from one thread
    (the aggregator's); `limit` (the rate limit) from any."""

    def __init__(self, path: str | Path | None = None, days: int = 30, max_posts: int = 1_000_000,
                 max_mb: int = 512, fetch_per_round: int = 500, qps: float = 20.0, clock=None):
        self.days, self.max_posts, self.max_mb = days, max_posts, max_mb
        self.fetch_per_round, self.qps = fetch_per_round, qps
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.path = str(path) if path else ":memory:"
        self._db: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._window = (0, 0)  # (second, searches in it)

    @property
    def db(self) -> sqlite3.Connection:
        if self._db is None:
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, isolation_level=None)
            db.executescript(SCHEMA)
            if "type" not in {r[1] for r in db.execute("PRAGMA table_info(docs)")}:  # (an index from before types)
                db.execute("ALTER TABLE docs ADD COLUMN type TEXT")
            try:
                db.execute(FTS)
            except sqlite3.OperationalError as e:
                raise SearchError(f"this SQLite can't search (FTS5 with contentless_delete, 3.43+): {e}") from e
            self._db = db
        return self._db

    def describe(self) -> dict:
        return {"days": self.days, "max_posts": self.max_posts, "max_mb": self.max_mb}

    # --- filling ------------------------------------------------------------------------------

    def oldest_kept(self) -> int:
        return self.clock() - self.days * 86_400_000

    def want(self, entity: bytes, owner: bytes, created: int | None):
        """A member's post appeared or changed: (re)index it when its record
        can be fetched (`take`). Too old for the window: it isn't."""
        self.remove(entity)
        if created is not None and created >= self.oldest_kept():
            self.db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", (entity, owner, created))

    def take(self, n: int | None = None) -> list[tuple[bytes, bytes, int]]:
        """Up to `n` (default: a round's budget) waiting posts, newest first."""
        return self.db.execute("SELECT entity, owner, created FROM pending WHERE created>=? ORDER BY created DESC "
                               "LIMIT ?", (self.oldest_kept(), self.fetch_per_round if n is None else n)).fetchall()

    def add(self, entity: bytes, owner: bytes, created: int, text: str, type_: str | None = None):
        """Index a record's text (`type_`: its record type, what a search can ask for)."""
        db = self.db
        db.execute("DELETE FROM pending WHERE entity=?", (entity,))
        if created < self.oldest_kept():
            return
        self.remove(entity)
        cur = db.execute("INSERT INTO docs(entity, owner, created, type) VALUES(?,?,?,?)",
                         (entity, owner, created, type_))
        db.execute("INSERT INTO terms(rowid, body) VALUES(?,?)", (cur.lastrowid, text[:8000]))

    def skip(self, entity: bytes):
        """A waiting post that turned out not to be searchable (not a post, gone)."""
        self.db.execute("DELETE FROM pending WHERE entity=?", (entity,))

    def remove(self, entity: bytes):
        db = self.db
        db.execute("DELETE FROM pending WHERE entity=?", (entity,))
        r = db.execute("SELECT id FROM docs WHERE entity=?", (entity,)).fetchone()
        if r is not None:
            db.execute("DELETE FROM terms WHERE rowid=?", (r[0],))
            db.execute("DELETE FROM docs WHERE id=?", (r[0],))

    def forget_owner(self, owner: bytes):
        db = self.db
        db.execute("DELETE FROM pending WHERE owner=?", (owner,))
        for (rid,) in db.execute("SELECT id FROM docs WHERE owner=?", (owner,)).fetchall():
            db.execute("DELETE FROM terms WHERE rowid=?", (rid,))
        db.execute("DELETE FROM docs WHERE owner=?", (owner,))

    # --- the caps --------------------------------------------------------------------------

    def used_bytes(self) -> int:
        db = self.db
        pages = db.execute("PRAGMA page_count").fetchone()[0] - db.execute("PRAGMA freelist_count").fetchone()[0]
        return pages * db.execute("PRAGMA page_size").fetchone()[0]

    def count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM docs").fetchone()[0]

    def prune(self) -> int:
        """Enforce the window, `max_posts` and `max_mb` (the oldest leave
        first), then merge removed rows away. Returns how many left."""
        db = self.db
        gone = 0
        old = db.execute("SELECT entity FROM docs WHERE created<?", (self.oldest_kept(),)).fetchall()
        db.execute("DELETE FROM pending WHERE created<?", (self.oldest_kept(),))
        over = max(0, self.count() - len(old) - self.max_posts)
        if over:
            old += db.execute("SELECT entity FROM docs WHERE created>=? ORDER BY created, id LIMIT ?",
                              (self.oldest_kept(), over)).fetchall()
        for (e,) in old:
            self.remove(e)
            gone += 1
        if gone:
            db.execute("INSERT INTO terms(terms) VALUES('optimize')")
        while self.max_mb and self.used_bytes() > self.max_mb * 1024 * 1024 and self.count():
            batch = max(1, self.count() // 10)
            for (e,) in db.execute("SELECT entity FROM docs ORDER BY created, id LIMIT ?", (batch,)).fetchall():
                self.remove(e)
                gone += 1
            db.execute("INSERT INTO terms(terms) VALUES('optimize')")
        return gone

    # --- answering -------------------------------------------------------------------------

    def limit(self):
        """The rate limit: raises SearchError past `qps` searches a second."""
        with self._lock:
            now = int(time.monotonic())
            sec, n = self._window
            n = n + 1 if sec == now else 1
            self._window = (now, n)
            busy = n > max(1, int(self.qps))
        if busy:
            from . import metrics

            metrics.limited("search")
            raise SearchError("busy: try again in a moment")

    @staticmethod
    def match(q: str) -> str | None:
        """An FTS5 query from what someone typed: every term must appear
        (the last may be a prefix); punctuation and operators are just text."""
        if not isinstance(q, str) or len(q) > QUERY_CHARS:
            raise SearchError(f"a search is at most {QUERY_CHARS} characters")
        terms = [t[:TERM_MAX] for t in re.findall(r"\w+", q.lower())][:MAX_TERMS]
        if not terms:
            return None
        quoted = [f'"{t}"' for t in terms]
        if len(terms[-1]) >= 3:
            quoted[-1] += "*"
        return " AND ".join(quoted)

    def search(self, q: str, n: int, before: list | None = None, type_: str | None = None,
               untyped: bool = False) -> tuple[list[tuple[bytes, bytes, int]], list | None]:
        """([(entity, owner, created)], the cursor for older), newest first. `type_`: only
        records of that type (`untyped`: and those indexed with none, from before types)."""
        m = self.match(q)
        if m is None:
            return [], None
        args: list = [m, self.oldest_kept()]
        cond = ""
        if type_ is not None:
            cond = " AND (d.type = ?" + (" OR d.type IS NULL)" if untyped else ")")
            args.append(type_)
        if before is not None:
            if not (isinstance(before, list) and len(before) == 2 and all(isinstance(x, int) for x in before)):
                raise SearchError("bad cursor")
            cond += " AND (d.created < ? OR (d.created = ? AND d.id < ?))"
            args += [before[0], before[0], before[1]]
        rows = self.db.execute(
            "SELECT d.entity, d.owner, d.created, d.id FROM terms JOIN docs d ON d.id = terms.rowid "
            f"WHERE terms MATCH ? AND d.created >= ?{cond} ORDER BY d.created DESC, d.id DESC LIMIT ?",
            (*args, n + 1)).fetchall()
        more = len(rows) > n
        rows = rows[:n]
        return [(e, o, c) for e, o, c, _ in rows], ([rows[-1][2], rows[-1][3]] if more and rows else None)
