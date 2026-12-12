"""Several worker processes on one store: which one holds each account, and
wake-ups between them (sharding, stage 1).

A signed-in account is held by one worker at a time: its folder's stores
are opened by one thread of one process (`hosted.Account`). Everything else
(the roles: sites, inboxes, push, ...) any worker serves, from the store
they share.

In the store, namespace "place":
  w/<worker>  {"address", "sites"}: its heartbeat, written every BEAT_S and
              kept LEASE_S. A worker whose heartbeat is gone holds nothing.
  a/<name>    {"owner", "epoch"}: who holds the account, changed only by
              compare-and-swap; the epoch goes up at every change.

A worker that can't renew its heartbeat for FENCE_S (less than LEASE_S)
stops serving its accounts and lets them go, before anyone may take them.
On one machine a lock file per account (held while it's loaded; the kernel
drops it when the process dies) keeps two processes from ever opening one.

The router (coulomb.router) reads the same records to send an account's
requests to its worker; a worker asked for an account another live worker
holds says which (NotOwner, HTTP 421), and the router asks that one.

Wake-ups (namespace "bus"): what the roles tell the web front end in
process (a push mailbox woken, a site changed) reaches the worker that
holds the account through the store: each worker reads what's new about
once a second.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .codec import decode, encode
from .kv import KV

NS = "place"
BEAT_S = 5
LEASE_S = 15
FENCE_S = 10
OWNER_HEADER = "X-Coulomb-Owner"  # (a 421's: the worker that holds the account)


class NotOwner(Exception):
    """Another live worker holds the account (`owner`); None: it can't be held here now."""

    def __init__(self, owner: str | None):
        super().__init__(f"held by {owner}" if owner else "not here now")
        self.owner = owner


def live_workers(kv: KV) -> dict[str, dict]:
    """{worker: {"address", "sites"}} for those whose heartbeat is current."""
    return {k[2:]: v for k, v in kv.scanc(NS, "w/")}


def owner_of(kv: KV, name: str) -> str | None:
    """The live worker holding the account, if any."""
    rec = kv.getc(NS, "a/" + name)
    if not rec or not rec.get("owner"):
        return None
    return rec["owner"] if kv.get(NS, "w/" + rec["owner"]) is not None else None


class Placement:
    def __init__(self, kv: KV, worker: str, address: str, locks: str | Path, sites: str | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.kv, self.worker, self.clock = kv, worker, clock
        self.record = {"address": address, "sites": sites}
        self.locks = Path(locks)
        self.locks.mkdir(parents=True, exist_ok=True)
        self._held: dict[str, int] = {}  # name -> its lock file's descriptor
        self._mutex = threading.Lock()
        self._beat_at: float | None = None
        self._stop = threading.Event()
        self.beat()

    # --- this worker's heartbeat --------------------------------------------------------------

    def beat(self) -> bool:
        try:
            self.kv.putc(NS, "w/" + self.worker, self.record, LEASE_S * 1000)
        except Exception:  # noqa: BLE001 -- the store is away: fenced if it stays away
            return False
        self._beat_at = self.clock()
        return True

    def ok(self) -> bool:
        """Whether this worker may serve its accounts (its heartbeat is recent)."""
        return self._beat_at is not None and self.clock() - self._beat_at < FENCE_S

    def start(self, on_fenced: Callable[[], None] = lambda: None):
        def loop():
            while not self._stop.wait(BEAT_S):
                self.beat()
                if not self.ok():
                    on_fenced()
        threading.Thread(target=loop, name="placement", daemon=True).start()

    def stop(self):
        self._stop.set()
        for name in list(self._held):
            self.release(name)
        try:
            self.kv.delete(NS, "w/" + self.worker)
        except Exception:  # noqa: BLE001,S110 -- it expires anyway
            pass

    # --- accounts -------------------------------------------------------------------------------

    def holds(self, name: str) -> bool:
        return name in self._held

    def claim(self, name: str):
        """Hold the account here; NotOwner if another live worker does (or it can't be now)."""
        if not self.ok():
            raise NotOwner(None)
        key = "a/" + name
        while True:
            raw = self.kv.get(NS, key)
            rec = decode(raw) if raw is not None else None
            if rec and rec.get("owner") == self.worker:
                break
            if rec and rec.get("owner") and self.kv.get(NS, "w/" + rec["owner"]) is not None:
                raise NotOwner(rec["owner"])
            new = encode({"owner": self.worker, "epoch": (rec or {}).get("epoch", 0) + 1})
            if raw is None and self.kv.add(NS, key, new) or raw is not None and self.kv.cas(NS, key, new, raw):
                break
        with self._mutex:
            if name in self._held:
                return
            import fcntl

            fd = os.open(self.locks / (name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:  # (a process that lost it hasn't let go yet)
                os.close(fd)
                self._give_up(name)
                raise NotOwner(None) from None
            self._held[name] = fd

    def release(self, name: str):
        """Let the account go (unloaded here): any worker may hold it next."""
        with self._mutex:
            fd = self._held.pop(name, None)
        self._give_up(name)
        if fd is not None:
            os.close(fd)  # (and its lock with it)

    def _give_up(self, name: str):
        key = "a/" + name
        try:
            raw = self.kv.get(NS, key)
            rec = decode(raw) if raw is not None else None
            if rec and rec.get("owner") == self.worker:
                self.kv.cas(NS, key, encode({"owner": None, "epoch": rec.get("epoch", 0) + 1}), raw)
        except Exception:  # noqa: BLE001,S110 -- its heartbeat lapses; then it's free anyway
            pass


class Bus:
    """Wake-ups between workers, through the store: `publish(topic, key)`;
    each worker's `poll()` returns [(topic, key)] published since by others."""

    NS = "bus"
    KEEP_MS = 60_000
    OVERLAP_MS = 3_000  # (a key written a little late, by a slow writer, is still read)

    def __init__(self, kv: KV, origin: str, clock: Callable[[], int] = lambda: int(time.time() * 1000)):
        self.kv, self.origin, self.clock = kv, origin, clock
        self._from = clock()
        self._seen: dict[str, int] = {}

    def publish(self, topic: str, key: str):
        now = self.clock()
        try:
            self.kv.putc(self.NS, f"{now:013d}/{self.origin}/{os.urandom(4).hex()}", {"t": topic, "k": key},
                         self.KEEP_MS)
        except Exception:  # noqa: BLE001,S110 -- a lost wake-up: the account syncs on its schedule
            pass

    def poll(self) -> list[tuple[str, str]]:
        now = self.clock()
        out = []
        for k, v in self.kv.scanc(self.NS, after=f"{self._from - self.OVERLAP_MS:013d}"):
            if k in self._seen or k.split("/")[1] == self.origin:
                continue
            self._seen[k] = now
            if isinstance(v, dict) and isinstance(v.get("t"), str) and isinstance(v.get("k"), str):
                out.append((v["t"], v["k"]))
        self._from = now
        self._seen = {k: t for k, t in self._seen.items() if now - t < 2 * self.OVERLAP_MS + 1000}
        return out
