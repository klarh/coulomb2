"""Reading other servers' head relays (C.A.3) once for everyone here.

The accounts here (or the one account of the app with no server) follow people elsewhere. Each
of those may be carried by a head relay: the one its identity names (a `coulomb.heads` service),
or else the one the server hosting its site runs. Instead of every account polling every site,
each relay is asked once what changed (`changes`, from a cursor: it never learns whom anyone
follows), and the accounts following what changed are woken. A server also registers a wake
token with each relay (through its own push service), so it's told as changes happen and reads
then; without one (the app with no server) a relay is read every so often while a page is open.

What a relay says carries no authority: a change only makes the copies we keep of that
source's files (transport.POLITE) stale, so the next sync asks its site, and verifies, as
always. A relay that withholds is still caught: sources are polled anyway, just less often.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.parse

from coulomb.codec import decode
from coulomb.ids import unb32
from coulomb.services import ServiceError, call
from coulomb.transport import POLITE, FetchError

WHERE_EVERY_S = 3600  # a server's /.well-known/coulomb.json (which relay it runs) is read again after this
WATCH_EVERY_S = 86400  # a wake token given to a relay is renewed this often (it keeps them 30 days)
FAIL_FIRST_S, FAIL_MOST_S = 60, 3600  # a relay that can't be read: tried again after this, doubling


class Relays:
    """`net`: service calls; `fetcher`: reading servers' /.well-known/coulomb.json. `push`: this
    server's push service and where it answers ({"svc": Push, "url"}): wake tokens for relays;
    None (the app with no server): relays are read every `every` = (with a page open, without)
    seconds instead, as they are with a wake token every `every[1]`. `here`: this server's own
    address (its relay is read in-process: not by this)."""

    def __init__(self, net, fetcher, push: dict | None = None, every=(60, 600), here: str | None = None,
                 clock=time.time):
        self.net, self.fetcher, self.push, self.every, self.here, self.clock = net, fetcher, push, every, here, clock
        self.lock = threading.Lock()
        self.follows: dict[str, dict[bytes, list[str]]] = {}  # account -> {iid: locations} (followed elsewhere)
        self.where: dict[bytes, str | None] = {}  # iid -> its relay's url (None: none found)
        self.servers: dict[str, tuple[dict | None, float]] = {}  # origin -> (its relay {"url", "key"}, when read)
        self.relays: dict[str, dict] = {}  # url -> {"svc", "cursor", "seen": {iid: digest}, "read_at", ...}
        self.mailboxes: dict[bytes, str] = {}  # (a wake token's mailbox -> its relay)

    # --- what's followed, and through which relay ------------------------------------------------

    def set_follows(self, name: str, follows: dict[bytes, list[str]], authority=None):
        """Account `name` follows these identities elsewhere ({iid: locations}); `authority(iid)`:
        the verified authority its store holds for one, if any (the relay it names)."""
        found = {}
        for iid, locs in follows.items():
            auth = authority(iid) if authority is not None else None
            found[iid] = self._relay_of(auth, locs)
        with self.lock:
            self.follows[name] = dict(follows)
            for iid, svc in found.items():
                self.where[iid] = svc["url"] if svc else None
                if svc and svc["url"] not in self.relays:
                    self.relays[svc["url"]] = {"svc": svc, "cursor": 0, "seen": {}, "read_at": 0.0, "woken": True,
                                               "watched_at": 0.0, "mailbox": None, "token": None, "next": 0.0,
                                               "fails": 0}
            self._tidy()

    def forget(self, name: str):
        with self.lock:
            self.follows.pop(name, None)
            self._tidy()

    def _tidy(self):
        """(Under lock.) Relays nobody here depends on any more are let go."""
        used = {self.where.get(i) for f in self.follows.values() for i in f}
        for url in [u for u in self.relays if u not in used]:
            r = self.relays.pop(url)
            if r["mailbox"] is not None:
                self.mailboxes.pop(r["mailbox"], None)

    def _relay_of(self, auth, locs: list[str]) -> dict | None:
        """The relay carrying a source: the one its identity names, else its host server's."""
        if auth is not None:
            for s in auth.services:
                if s.get("kind") == "coulomb.heads":
                    return self._mine_or({"url": s["url"], "key": s["key"]})
        for loc in locs[:1]:
            u = urllib.parse.urlsplit(loc)
            if u.scheme not in ("https", "http") or not u.netloc:
                continue
            origin = f"{u.scheme}://{u.netloc}/"
            got = self.servers.get(origin)
            if got is None or self.clock() - got[1] >= WHERE_EVERY_S:
                got = (self._server_relay(origin, loc), self.clock())
                self.servers[origin] = got
            return self._mine_or(got[0])
        return None

    def _mine_or(self, svc: dict | None) -> dict | None:
        return None if svc is None or (self.here and svc["url"].startswith(self.here)) else svc

    def _server_relay(self, origin: str, loc: str) -> dict | None:
        """The relay a Coulomb server at `origin` runs, if `loc` is one of its sites."""
        try:
            raw = self.fetcher.get(origin + ".well-known/coulomb.json")
            info = json.loads(raw) if raw else None
        except (FetchError, ValueError):
            return None
        if not isinstance(info, dict) or not isinstance(info.get("roles"), dict):
            return None
        url, key, sites = info["roles"].get("heads"), info.get("key"), info.get("sites")
        if not (isinstance(url, str) and isinstance(key, str) and isinstance(sites, str)):
            return None
        if not loc.startswith(sites.split("{name}")[0]):  # (a site it hosts: it carries those)
            return None
        try:
            return {"url": url, "key": unb32(key)}
        except ValueError:
            return None

    def followers(self, iid: bytes) -> list[str]:
        with self.lock:
            return [n for n, f in self.follows.items() if iid in f]

    # --- reading them ---------------------------------------------------------------------------

    def due(self, active: bool, now: float | None = None) -> list[str]:
        """Relays to read now: woken, or not read for a while (`every`: with a page open or not;
        a relay that will wake us: the longer)."""
        now = self.clock() if now is None else now
        out = []
        with self.lock:
            for url, r in self.relays.items():
                if now < r["next"]:
                    continue
                every = self.every[1] if (r["watched_at"] or not active) else self.every[0]
                if r["woken"] or now - r["read_at"] >= every:
                    out.append(url)
        return out

    def read(self, url: str, now: float | None = None) -> set[bytes]:
        """Ask relay `url` what changed; the sources followed here among them (their files'
        copies made stale, so the next sync fetches them). A relay that can't be read is left
        for a while."""
        now = self.clock() if now is None else now
        with self.lock:
            r = self.relays.get(url)
            if r is None:
                return set()
            r["woken"], svc, cursor = False, r["svc"], r["cursor"]
        try:
            if self.push is not None and now - r["watched_at"] >= WATCH_EVERY_S:
                self._watch(r)
            got = call(self.net, svc, "changes", {"cursor": cursor})
        except (ServiceError, FetchError, OSError, ValueError) as e:
            with self.lock:
                r["fails"] += 1
                r["next"] = now + min(FAIL_MOST_S, FAIL_FIRST_S * 2 ** (r["fails"] - 1))
                r["error"] = str(e)[:200]
            return set()
        changed = set()
        with self.lock:
            r["fails"], r["next"], r["read_at"], r["error"] = 0, 0.0, now, None
            if isinstance(got, dict) and isinstance(got.get("cursor"), int):
                r["cursor"] = got["cursor"]
            followed = {i: locs for f in self.follows.values() for i, locs in f.items()}
            for raw in (got.get("heads") or []) if isinstance(got, dict) else []:
                try:
                    iid = decode(raw)["id"]
                except (ValueError, KeyError, TypeError):
                    continue
                if not isinstance(iid, bytes):
                    continue
                d = hashlib.blake2b(raw, digest_size=16).digest()
                before = r["seen"].get(iid)
                r["seen"][iid] = d
                if before is not None and before != d and iid in followed:  # (first sighting: nothing to say)
                    changed.add(iid)
        for iid in changed:
            for loc in followed[iid]:
                POLITE.expire(loc)
        return changed

    def _watch(self, r: dict):
        """Give the relay a wake token of this server's push service (a mailbox only this knows)."""
        push = self.push["svc"]
        me = {"url": self.push["url"], "key": push.key.public}
        if r["token"] is None:
            mid = os.urandom(16)
            r["token"] = call(self.net, me, "register", {"channel": {"kind": "mailbox", "id": mid}})
            r["mailbox"] = mid
            with self.lock:
                self.mailboxes[mid] = r["svc"]["url"]
        call(self.net, r["svc"], "watch", {"wake": {**me, "token": r["token"]}})
        r["watched_at"] = self.clock()

    def woken(self, mid: bytes) -> bool:
        """This server's push service flagged a mailbox: if it's a relay's, read it soon."""
        with self.lock:
            url = self.mailboxes.get(mid)
            r = self.relays.get(url) if url else None
            if r is None:
                return False
            r["woken"] = True
            return True

    def describe(self) -> list[dict]:
        with self.lock:
            return [{"url": u, "watched": bool(r["watched_at"]), "read_at": r["read_at"], "error": r.get("error"),
                     "sources": sum(1 for v in self.where.values() if v == u)} for u, r in self.relays.items()]
