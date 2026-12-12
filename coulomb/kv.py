"""The state behind live services (design C.L.2): a small key-value store
with expiry, so a service runs on whatever its operator has.

    kv = open_kv("memory:")                 # tests, a stateless role
    kv = open_kv("sqlite:///srv/state.db")  # one small server
    kv = open_kv("postgres://user@host/db") # several processes, one database

Keys live in namespaces (a service and, for an identity's services, the
identity). Values are bytes; `getc`/`putc` store CBOR. Every operation is
atomic on its own, and services are written so that is enough when several
processes share a store:
  * `add` inserts only if the key is absent (or expired): a sequencer's
    next entry, a nonce, are claimed with it, so two racing writers can't
    both win;
  * `delete` says whether it removed something: a one-time prekey goes to
    whoever deleted it;
  * `cas` writes only if the current value is the one expected (a site's
    view head, on the content host).
Expired keys read as absent; they're deleted as they're met, and all at
once every PURGE_EVERY_MS (on a write), so keys nobody reads again (a
nonce, a merge window) don't pile up.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from .codec import decode, encode

PURGE_EVERY_MS = 60_000


class KV:
    def __init__(self, clock: Callable[[], int]):
        self.clock = clock
        self._purged: int | None = None

    def purge(self):
        """Delete every expired key."""

    def _tidy(self):
        now = self.clock()
        if self._purged is None or now - self._purged >= PURGE_EVERY_MS:
            self._purged = now
            self.purge()

    # (backends implement these seven)
    def get(self, ns: str, key: str) -> bytes | None: ...
    def put(self, ns: str, key: str, value: bytes, ttl_ms: int | None = None): ...
    def add(self, ns: str, key: str, value: bytes, ttl_ms: int | None = None) -> bool: ...
    def delete(self, ns: str, key: str) -> bool: ...
    def scan(self, ns: str, prefix: str = "", after: str | None = None, limit: int | None = None
             ) -> list[tuple[str, bytes]]: ...
    def count(self, ns: str, prefix: str = "") -> int: ...
    def cas(self, ns: str, key: str, value: bytes, expect: bytes | None) -> bool: ...

    def getc(self, ns: str, key: str, default=None):
        v = self.get(ns, key)
        return default if v is None else decode(v)

    def putc(self, ns: str, key: str, value, ttl_ms: int | None = None):
        self.put(ns, key, encode(value), ttl_ms)

    def addc(self, ns: str, key: str, value, ttl_ms: int | None = None) -> bool:
        return self.add(ns, key, encode(value), ttl_ms)

    def scanc(self, ns: str, prefix: str = "", after: str | None = None, limit: int | None = None):
        return [(k, decode(v)) for k, v in self.scan(ns, prefix, after, limit)]

    def _expires(self, ttl_ms):
        return None if ttl_ms is None else self.clock() + ttl_ms


class MemoryKV(KV):
    """In this process only (tests; roles that keep nothing)."""

    def __init__(self, clock: Callable[[], int]):
        super().__init__(clock)
        self.data: dict[str, dict[str, tuple[bytes, int | None]]] = {}
        self.lock = threading.RLock()

    def _live(self, ns, key):
        row = self.data.get(ns, {}).get(key)
        if row is not None and row[1] is not None and row[1] <= self.clock():
            del self.data[ns][key]
            return None
        return row

    def get(self, ns, key):
        with self.lock:
            row = self._live(ns, key)
            return None if row is None else row[0]

    def purge(self):
        with self.lock:
            now = self.clock()
            for rows in self.data.values():
                for k in [k for k, (_, exp) in rows.items() if exp is not None and exp <= now]:
                    del rows[k]

    def put(self, ns, key, value, ttl_ms=None):
        self._tidy()
        with self.lock:
            self.data.setdefault(ns, {})[key] = (bytes(value), self._expires(ttl_ms))

    def add(self, ns, key, value, ttl_ms=None):
        self._tidy()
        with self.lock:
            if self._live(ns, key) is not None:
                return False
            self.put(ns, key, value, ttl_ms)
            return True

    def delete(self, ns, key):
        with self.lock:
            return self._live(ns, key) is not None and self.data[ns].pop(key, None) is not None

    def scan(self, ns, prefix="", after=None, limit=None):
        with self.lock:
            keys = sorted(k for k in self.data.get(ns, {}) if k.startswith(prefix) and (after is None or k > after))
            out = []
            for k in keys:
                row = self._live(ns, k)
                if row is not None:
                    out.append((k, row[0]))
                    if limit is not None and len(out) >= limit:
                        break
            return out

    def cas(self, ns, key, value, expect):
        with self.lock:
            row = self._live(ns, key)
            if (None if row is None else row[0]) != expect:
                return False
            self.put(ns, key, value)
            return True

    def count(self, ns, prefix=""):
        with self.lock:
            return sum(1 for k in list(self.data.get(ns, {})) if k.startswith(prefix) and self._live(ns, k))


class SqlKV(KV):
    """SQLite or Postgres (any DB-API driver): one table, (ns, k) primary key.
    Postgres needs `psycopg` installed; the SQL is the subset both speak."""

    def __init__(self, connect: Callable, clock: Callable[[], int], param: str = "?"):
        super().__init__(clock)
        self._connect, self.p = connect, param
        self._local = threading.local()
        self._x("CREATE TABLE IF NOT EXISTS kv (ns TEXT NOT NULL, k TEXT NOT NULL, v BYTEA NOT NULL, "
                "expires BIGINT, PRIMARY KEY (ns, k))" if param == "%s" else
                "CREATE TABLE IF NOT EXISTS kv (ns TEXT NOT NULL, k TEXT NOT NULL, v BLOB NOT NULL, "
                "expires INTEGER, PRIMARY KEY (ns, k))")
        self._x("CREATE INDEX IF NOT EXISTS kv_expires ON kv (expires)")

    @property
    def db(self):
        c = getattr(self._local, "db", None)
        if c is None:
            c = self._local.db = self._connect()
        return c

    def _x(self, sql: str, *args):
        sql = sql.replace("?", self.p)
        cur = self.db.cursor()
        try:
            cur.execute(sql, args)
            rows = cur.fetchall() if cur.description else None
            n = cur.rowcount
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        finally:
            cur.close()
        return rows, n

    def _live_cond(self):
        return "(expires IS NULL OR expires > ?)"

    def get(self, ns, key):
        rows, _ = self._x(f"SELECT v FROM kv WHERE ns=? AND k=? AND {self._live_cond()}", ns, key, self.clock())
        return bytes(rows[0][0]) if rows else None

    def purge(self):
        # (several processes on one store: one of them does it each time)
        if self.add("kv", "purge", b"", PURGE_EVERY_MS):
            self._x("DELETE FROM kv WHERE expires IS NOT NULL AND expires <= ?", self.clock())

    def put(self, ns, key, value, ttl_ms=None):
        self._tidy()
        self._x("INSERT INTO kv (ns, k, v, expires) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (ns, k) DO UPDATE SET v = excluded.v, expires = excluded.expires",
                ns, key, bytes(value), self._expires(ttl_ms))

    def add(self, ns, key, value, ttl_ms=None):
        self._tidy()
        now = self.clock()
        self._x("DELETE FROM kv WHERE ns=? AND k=? AND expires IS NOT NULL AND expires <= ?", ns, key, now)
        _, n = self._x("INSERT INTO kv (ns, k, v, expires) VALUES (?, ?, ?, ?) ON CONFLICT (ns, k) DO NOTHING",
                       ns, key, bytes(value), self._expires(ttl_ms))
        return n == 1

    def delete(self, ns, key):
        _, n = self._x(f"DELETE FROM kv WHERE ns=? AND k=? AND {self._live_cond()}", ns, key, self.clock())
        return n == 1

    def scan(self, ns, prefix="", after=None, limit=None):
        # (expired rows are passed over, not deleted: a read takes no write lock; purge deletes them)
        sql = f"SELECT k, v FROM kv WHERE ns=? AND k >= ? AND k < ? AND {self._live_cond()}"
        args = [ns, prefix, prefix + "￿", self.clock()]
        if after is not None:
            sql += " AND k > ?"
            args.append(after)
        sql += " ORDER BY k"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        rows, _ = self._x(sql, *args)
        return [(k, bytes(v)) for k, v in rows]

    def cas(self, ns, key, value, expect):
        if expect is None:
            return self.add(ns, key, value)
        _, n = self._x(f"UPDATE kv SET v=?, expires=NULL WHERE ns=? AND k=? AND v=? AND {self._live_cond()}",
                       bytes(value), ns, key, bytes(expect), self.clock())
        return n == 1

    def count(self, ns, prefix=""):
        rows, _ = self._x(f"SELECT COUNT(*) FROM kv WHERE ns=? AND k >= ? AND k < ? AND {self._live_cond()}",
                          ns, prefix, prefix + "\uffff", self.clock())
        return int(rows[0][0])


def open_kv(url: str, clock: Callable[[], int]) -> KV:
    """"memory:", "sqlite:///path" (or a bare path), or "postgres://…"."""
    if url in ("memory:", "none", ""):
        return MemoryKV(clock)
    if url.startswith(("postgres://", "postgresql://")):
        try:
            import psycopg
        except ImportError:
            raise RuntimeError("a Postgres store needs psycopg installed (pip install psycopg)") from None
        return SqlKV(lambda: psycopg.connect(url), clock, "%s")
    import sqlite3

    path = url.removeprefix("sqlite:///")

    def connect():
        c = sqlite3.connect(path, timeout=30, isolation_level="DEFERRED")
        c.execute("PRAGMA journal_mode=WAL")
        return c

    return SqlKV(connect, clock)
