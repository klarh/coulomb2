"""Writes to the sites' bucket, through a spool on this machine's disk.

A publish waits only for its files to be on this disk, durably, not for the
bucket: each write is a file in the spool folder and an entry in the server's
store (namespace "spool": "q/<seq>" the queue, "k/<key>" the latest for a key),
and an uploader sends them on in the background. Reads see the spool first, so
the host, its accounts and same-server readers see a write at once; readers of
the bucket see it once it's uploaded.

Order, for readers of the bucket: what's taken from the queue at once (a
window: everything waiting, up to WINDOW) goes out in phases -- content-
addressed files (several at once), then pages, then the files changed in place
(heads, identity, the pack catalog), then deletions (DeleteObjects, a thousand
at a time), then the CDN purges asked for meanwhile. So a head never reaches
the bucket before what it names, and a page isn't purged before it's there.
A key written twice in a window goes out once, as it was last.

Robust to interruption: an entry leaves the queue only once its window is all
uploaded, so a restart (or another process: one uploader at a time, by a lease
in the store) sends again whatever wasn't confirmed -- all of it idempotent.
A bucket that's down: windows are tried again, waiting longer each time; the
queue grows, and past MAX_PENDING writes wait for room (then fail: the publish
is tried again later). Timed and counted (`coulomb.metrics`: "spool.*").
"""

from __future__ import annotations

import itertools
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import layout, metrics
from .codec import decode, encode

NS = "spool"
WINDOW = 500  # entries taken from the queue at once
AT_ONCE = 8  # uploads in parallel
MAX_PENDING = 50_000  # queued past this: writes wait for room ...
ROOM_WAIT_S = 120  # ... this long, then fail
LEASE_MS = 30_000
RETRY_MAX_S = 60

_seq = itertools.count()


def _next_seq() -> str:
    """Ordered across this machine's processes (by the clock, then the process, then a counter)."""
    return f"{time.time_ns():020d}{os.getpid() % 10_000_000:07d}{next(_seq) % 1_000_000:06d}"


def _kind(key: str) -> int:
    """Which phase a key goes out in: 0 content-addressed, 1 a page, 2 changed in place."""
    path = key.split("/", 1)[1] if "/" in key else ""
    if path.startswith(layout.ROOT):
        return 2 if layout.is_mutable(path) else 0
    return 1


class Spool:
    """The spool of one bucket (`inner`, an S3Target) on this machine: `view()` is what the
    host writes to and reads from, as it would the bucket. `upload`: run an uploader here
    (it takes turns with other processes' by a lease); `purge(kind, what)`: the CDN's."""

    def __init__(self, kv, folder, inner, upload: bool = True, purge=None):
        self.kv, self.dir, self.inner = kv, Path(folder), inner
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.purge = purge
        self._wake = threading.Event()
        self._stop = False
        self._puts = 0
        self._thread = None
        self._pool = None
        metrics.gauge("spool.pending", self.pending)
        metrics.gauge("spool.oldest_s", self.oldest_s)
        if upload:
            self._pool = ThreadPoolExecutor(AT_ONCE, thread_name_prefix="spool-up")
            self._thread = threading.Thread(target=self._run, name="spool", daemon=True)
            self._thread.start()

    def view(self) -> SpooledBucket:
        return SpooledBucket(self, "")

    # --- writing and reading ------------------------------------------------------------------

    def put(self, key: str, data: bytes, content_type: str | None = None) -> None:
        from .durable import write_atomic

        self._room()
        seq = _next_seq()
        with metrics.timed("spool.write"):
            write_atomic(self.dir / seq, bytes(data), 0o600)
            self.kv.put(NS, "q/" + seq, encode({"k": key, "op": "put", "ct": content_type, "n": len(data)}))
            self.kv.put(NS, "k/" + key, seq.encode())
        metrics.count("spool.bytes_in", len(data))
        self._wake.set()

    def delete(self, key: str) -> None:
        seq = _next_seq()
        self.kv.put(NS, "q/" + seq, encode({"k": key, "op": "del"}))
        self.kv.put(NS, "k/" + key, seq.encode())
        self._wake.set()

    def defer(self, kind: str, what) -> None:
        """A CDN purge (`purge(kind, what)`), once what's queued before it is uploaded."""
        self.kv.put(NS, "q/" + _next_seq(), encode({"k": "", "op": "purge", "kind": kind, "what": what}))
        self._wake.set()

    def get(self, key: str) -> bytes | None:
        seq = self.kv.get(NS, "k/" + key)
        if seq is not None:
            raw = self.kv.get(NS, "q/" + seq.decode())
            if raw is not None:
                if decode(raw)["op"] == "del":
                    return None
                try:
                    return (self.dir / seq.decode()).read_bytes()
                except FileNotFoundError:
                    pass  # (uploaded meanwhile)
        return self.inner.get(key)

    def _room(self):
        self._puts += 1
        if self._puts % 64:
            return
        deadline = time.monotonic() + ROOM_WAIT_S
        while self.kv.count(NS, "q/") > MAX_PENDING:
            metrics.count("spool.full_waits")
            if time.monotonic() > deadline:
                from .services import ServiceError

                raise ServiceError("the sites' storage is behind: try again shortly")
            time.sleep(0.5)

    # --- state ------------------------------------------------------------------------------

    def pending(self) -> int:
        return self.kv.count(NS, "q/")

    def oldest_s(self) -> float:
        got = self.kv.scan(NS, "q/", None, 1)
        if not got:
            return 0.0
        return max(0.0, (time.time_ns() - int(got[0][0][2:22])) / 1e9)

    def drain(self, timeout: float = 30) -> bool:
        """Wait until the queue is empty (by whichever process uploads). True: it is."""
        deadline = time.monotonic() + timeout
        while self.pending():
            if time.monotonic() > deadline:
                return False
            self._wake.set()
            time.sleep(0.02)
        return True

    def stop(self):
        self._stop = True
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        if self._pool is not None:
            self._pool.shutdown(wait=False)

    # --- the uploader -----------------------------------------------------------------------

    def _lease(self) -> bool:
        me = metrics.WHO.encode()
        if self.kv.add(NS, "lease", me, LEASE_MS):
            return True
        if self.kv.get(NS, "lease") == me:
            self.kv.put(NS, "lease", me, LEASE_MS)
            return True
        return False

    def _run(self):
        wait = 1.0
        while not self._stop:
            try:
                if not self._lease():
                    self._wake.wait(LEASE_MS / 3000)
                    self._wake.clear()
                    continue
                if self.upload_once():
                    wait = 1.0
                    continue
                self._wake.wait(1.0)
                self._wake.clear()
            except Exception as e:  # noqa: BLE001 -- kept going: the bucket may be back soon
                metrics.count("spool.failed_windows")
                import sys

                print(f"spool: {e}", file=sys.stderr, flush=True)
                self._wake.wait(wait)
                self._wake.clear()
                wait = min(wait * 2, RETRY_MAX_S)

    def upload_once(self) -> int:
        """Send one window of the queue; returns how many entries it took (0: none waiting).
        Raises if the bucket refused (the window stays queued)."""
        window = self.kv.scan(NS, "q/", None, WINDOW)
        if not window:
            return 0
        last: dict[str, tuple[str, dict]] = {}
        purges = []
        for k, raw in window:
            e = decode(raw)
            if e["op"] == "purge":
                purges.append(e)
            else:
                last[e["k"]] = (k[2:], e)
        puts = [[], [], []]
        dels = []
        for key, (seq, e) in last.items():
            if e["op"] == "del":
                dels.append(key)
            else:
                puts[_kind(key)].append((key, seq, e))
        with metrics.timed("spool.window"):
            for phase in puts:
                if phase:
                    list(self._pool.map(self._send, phase) if self._pool else map(self._send, phase))
            if dels:
                if hasattr(self.inner, "delete_many"):
                    self.inner.delete_many(dels)
                else:
                    for key in dels:
                        self.inner.delete(key)
            for e in purges:
                if self.purge is not None:
                    self.purge(e["kind"], e["what"])
        for k, _ in window:
            seq = k[2:]
            self.kv.delete(NS, k)
            (self.dir / seq).unlink(missing_ok=True)
        for key, (seq, _) in last.items():
            if self.kv.get(NS, "k/" + key) == seq.encode():  # (not written again since)
                self.kv.delete(NS, "k/" + key)
        metrics.count("spool.uploaded", len(window))
        return len(window)

    def _send(self, item):
        key, seq, e = item
        try:
            data = (self.dir / seq).read_bytes()
        except FileNotFoundError:
            metrics.count("spool.lost")  # (a restored backup without it: the bucket's copy stays)
            return
        self.inner.put(key, data, e.get("ct"))

    def cleanup(self, older_s: float = 3600) -> int:
        """Spool files no entry names (a crash between the file and its entry): removed."""
        n, now = 0, time.time()
        for f in self.dir.iterdir():
            if f.name.endswith(".tmp") or f.stat().st_mtime > now - older_s:
                continue
            if self.kv.get(NS, "q/" + f.name) is None:
                f.unlink(missing_ok=True)
                n += 1
        return n


class SpooledBucket:
    """The bucket as the host sees it (put, get, delete, under), through the spool."""

    def __init__(self, spool: Spool, sub: str):
        self.spool, self.sub = spool, sub

    @property
    def flat(self):
        return getattr(self.spool.inner, "flat", False)

    @property
    def name(self):
        return self.spool.inner.name

    @property
    def edge(self):
        return self.spool.inner.edge

    @edge.setter
    def edge(self, v):
        self.spool.inner.edge = v

    def under(self, sub: str) -> SpooledBucket:
        return SpooledBucket(self.spool, self.sub + sub)

    def put(self, path: str, data: bytes, content_type: str | None = None) -> None:
        self.spool.put(self.sub + path, data, content_type)

    def get(self, path: str) -> bytes | None:
        return self.spool.get(self.sub + path)

    def delete(self, path: str) -> None:
        self.spool.delete(self.sub + path)


class AfterUpload:
    """A CDN's purges (`coulomb.cdn.Purges`), once what was written before them is uploaded."""

    def __init__(self, spool: Spool):
        self.spool = spool

    def urls(self, urls) -> None:
        self.spool.defer("urls", list(urls))

    def prefix(self, url: str) -> None:
        self.spool.defer("prefix", url)
