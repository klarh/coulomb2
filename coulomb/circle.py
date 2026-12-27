"""Circles (design C.C, C.G): sealed audiences on static hosting alone.

A circle has members and admins. It is the core's, not any app's: anything
any projection writes can be sealed to it (one AEAD under the circle's
current epoch key, whatever its size), and `coulomb.scope` indexes what
members open into private maps shaped like the public ones. A circle's
`kind` only says where an app lists it ("posts": the Circles page, as a
space; "chat": Messages; "room": inside its parent's chat), never what it
can hold.

* **Epoch keys** change at every step of the roster chain. A step is a
  record in its author's repository, sealed under the previous key and
  listed under the author's control tag for it; it carries the new roster
  (sealed under the new key) and the new key wrapped (X-Wing HPKE) to each
  member's box key, each wrap naming its recipient and box key (C.G.4).
* **Tags** are per author and epoch, so nobody outside can tell which
  identities post to the same circle.
* **Newcomers** get a welcome sealed to their box key under a tag of the
  pair (admin, newcomer): the current key and roster, and, if history is on,
  the older keys with their member lists.
* **Forks** (steps made at the same moment on the same predecessor) resolve
  alike for everyone: a roster change beats a key rotation, a step that
  removes the other's author beats it, else the lower hash.

Device state (keys, rosters) is in a vault-sealed file beside the
repository, and can be rebuilt from published welcomes and steps (they're
sealed to the box key every device holds). Records are opened into the
device's private items (`coulomb.items`, app "circle", thread: the circle)
as they arrive, and a circle's again when its keys change (`opened`): what
they mean is apps' build rules over them (C.X.2).
"""

from __future__ import annotations

import hashlib
import os
import struct

from . import chacha, hpke, suites
from .box import (
    INNER_MAX,
    SEALED,
    SUITE,
    BoxError,
    _aad,
    _pad,
    _unpad,
    open_record,
    seal_record,
)
from .codec import decode, encode
from .crypto import CryptoError
from .dm import DMError
from .ids import entity_of_key, prefix_range
from .index import tag_prefix
from .sealed_state import SealedState

STEP = "coulomb.circle-step@1"
WRAPS = "coulomb.circle-wraps@1"
LEAVE = "coulomb.circle-leave@1"
WELCOME = "coulomb.circle-welcome@1"
MAX_MEMBERS = 500
WRAPS_PER_RECORD = 160  # (a wrap is ~1.2 KB: a step and its parts stay within a record's size)
DAY_MS = 86400 * 1000
WEEK_MS = 7 * DAY_MS
LATE_MS = DAY_MS  # records under a replaced key are read up to a day after the step replacing it
WATCH = 3  # how far back up the chain a later-seen competing step can still win
ROTATE = {}  # default key change period by kind, in ms (none: only on roster and box changes, C.G.4)
APP = "circle"  # the app of opened circle records in the private items
OPENER = "coulomb.circles"  # the opener's place in the store's change log (a weak consumer)
OPENED = "circle.opened"  # items set: circle -> digest of the keys its records were opened with
THREADS = "circle.threads"  # items config: the circles with opened records
ADMINS = "circle.admins"  # items config: {circle id (hex): its admins} (what apps' rules read of rosters)
LOG_CHECK_MS = 60_000  # (how often a device reads a circle's log when nothing woke it)
LOG_WATCH_MS = DAY_MS  # (its wake token, registered again so it never lapses)
LOG_OUT_MAX = 200  # (what waits to go to a log a device can't reach: the oldest go first)


class CircleError(ValueError):
    pass


# --- keys and tags ---------------------------------------------------------------------


def content_tag(k: bytes, author: bytes) -> bytes:
    return hpke.hkdf(k, b"coulomb-circle-tag/v1" + author, 16)


def key_id(k: bytes) -> bytes:
    """Which epoch key opens a record (the tags change only with membership)."""
    return hpke.hkdf(k, b"coulomb-circle-kid/v1", 4)


def _tb(kd: dict) -> bytes:
    """An epoch's tag base: its own key at a membership change, else inherited."""
    return kd.get("tb") or kd["k"]


def control_tag(k: bytes, author: bytes) -> bytes:
    return hpke.hkdf(k, b"coulomb-circle-control/v1" + author, 16)


def seal(k: bytes, author: bytes, tag: bytes, inner: dict) -> dict:
    """A sealed record (C.B.3) under circle key `k`: one AEAD, no slots."""
    if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
        raise CircleError("a sealed record holds a record (a map with a 'type')")
    links = inner.get("links")
    if links is not None and not (isinstance(links, list) and all(
            isinstance(x, list) and len(x) == 2 and isinstance(x[0], str) and isinstance(x[1], (bytes, str))
            for x in links)):
        raise CircleError("links: [[relation, target]] (inside the seal: indexed only by members, C.G.1)")
    data = encode(inner)
    if len(data) > INNER_MAX:
        raise CircleError("record too large to seal")
    nonce = os.urandom(16)
    body = chacha.seal(hpke.hkdf(k, b"coulomb-circle-key/v1" + nonce), bytes(12), _pad(data), _aad(author, nonce, tag))
    return {"type": SEALED, "suite": SUITE, "tag": tag, "seal": {"circle": key_id(k)}, "body": body, "nonce": nonce}


def open_sealed(k: bytes, author: bytes, record: dict) -> dict | None:
    try:
        if "circle" not in record["seal"] or not suites.readable(record.get("suite")):
            return None
        nonce = record["nonce"]
        inner = decode(_unpad(chacha.open(hpke.hkdf(k, b"coulomb-circle-key/v1" + nonce), bytes(12), record["body"],
                                          _aad(author, nonce, record["tag"]))))
    except (CryptoError, BoxError, KeyError, TypeError, ValueError):
        return None
    return inner if isinstance(inner, dict) and isinstance(inner.get("type"), str) else None


def _wrap_info(cid: bytes, prev: bytes, e: int) -> bytes:
    return b"coulomb-circle-wrap/v1" + cid + prev + e.to_bytes(4, "big")


def _roster_aad(cid: bytes, e: int) -> bytes:
    return b"coulomb-circle-roster/v1" + cid + e.to_bytes(4, "big")


def _wraps(to: list, k: bytes, info: bytes) -> list:
    """A new key for each (iid, box key, box key n), named by recipient (C.G.4):
    [enc, ct, iid, n]. Steps before C.G.4 held unnamed wraps, padded with
    random ones and shuffled, that members found by trial; those still open."""
    return [[*hpke.seal(pub, k, info=info), iid, n] for iid, pub, n in to]


def log_of(roster: dict) -> dict | None:
    """The log service a roster names ({"url", "key"}), or None."""
    g = roster.get("log") if isinstance(roster, dict) else None
    return g if isinstance(g, dict) and isinstance(g.get("url"), str) and isinstance(g.get("key"), bytes) else None


def log_scope(cid: bytes) -> bytes:
    """A circle's scope at its log (16 bytes: not its id, which the log needn't learn)."""
    return hashlib.sha256(b"coulomb-circle-log-scope/v1" + cid).digest()[:16]


def post_key(k: bytes):
    """The key an epoch posts to the log with: every member holding the epoch key has it, so
    one a step removed doesn't (C.G.5)."""
    from .crypto import SigningKey

    return SigningKey(hpke.hkdf(k, b"coulomb-circle-log/v1"))


def step_hash(inner: dict) -> bytes:
    return hashlib.sha256(encode(inner)).digest()


def _iids(roster: dict) -> list[bytes]:
    return [m["iid"] for m in roster["members"]]


def _admins(roster: dict) -> set[bytes]:
    return {m["iid"] for m in roster["members"] if m.get("admin")}


def _same_but_box(a: dict, b: dict, author: bytes) -> bool:
    """`b` is `a`, but for the author's own box key number (a rotation)."""
    if any(a.get(f) != b.get(f) for f in ("name", "kind", "rotate", "forget", "parent", "log")) or len(a["members"]) != len(b["members"]):
        return False
    for x, y in zip(a["members"], b["members"]):
        if x["iid"] != y["iid"] or bool(x.get("admin")) != bool(y.get("admin")):
            return False
        if x["iid"] != author and x.get("box") != y.get("box"):
            return False
    return True


class _Step:
    def __init__(self, h, author, created, inner, wraps):
        self.h, self.author, self.created, self.inner, self.wraps = h, author, created, inner, wraps

    @property
    def change(self) -> bool:
        return bool(self.inner.get("change"))

    @property
    def removes(self) -> list[bytes]:
        return list(self.inner.get("removes") or [])


def _beats(a: _Step, b: _Step) -> bool:
    if a.change != b.change:
        return a.change
    ra, rb = b.author in a.removes, a.author in b.removes
    if ra != rb:
        return ra
    return a.h < b.h


def pick(cands: list[_Step], order: dict | None = None) -> _Step | None:
    """The step everyone applies of those on one predecessor: the one the circle's log ordered
    first (`order`: {step hash (hex): its place}), else by the fork rules."""
    logged = [c for c in cands if order and c.h.hex() in order]
    if logged:
        return min(logged, key=lambda c: order[c.h.hex()])
    for c in cands:
        if all(c is d or _beats(c, d) for d in cands):
            return c
    return min(cands, key=lambda c: (not c.change, c.h)) if cands else None


# --- a repo's circles ------------------------------------------------------------------


class Circles:
    """`repo.circles`. Also a reader of an app's sync (`coulomb.reading`:
    `wants`, `of`, `upkeep`), and `after_publish`."""

    def __init__(self, repo):
        self.repo = repo
        self._st: dict | None = None
        self._state = SealedState(repo, "circles", lambda: {"circles": {}, "welcomes": {}})
        self._cache: dict[bytes, dict | None] = {}  # op digest -> opened inner
        self._wtags: dict = {}

    # --- device state --------------------------------------------------------------------

    def forget_private(self):
        """(The private tier locked.) Circle state and opened records leave memory."""
        self._st, self._cache, self._wtags = None, {}, {}
        self._state.forget()

    @property
    def st(self) -> dict:
        if self._st is None:
            self._st = self._state.load()
        return self._st

    def save(self):
        self._state.save(self.st)  # (circle keys are the trusted devices' only: C.K.2)

    def _c(self, cid: bytes, need: str = "in") -> dict:
        c = self.st["circles"].get(cid.hex())
        if c is None:
            raise CircleError("no such circle")
        if need and c["status"] != need:
            raise CircleError("you're not in this circle")
        return c

    # --- people and keys -------------------------------------------------------------------

    def _authority(self, iid: bytes):
        return self.repo.authority if iid == self.repo.iid else self.repo.dm.authority(iid)

    def _entry(self, iid: bytes, admin: bool) -> dict:
        auth = self._authority(iid)
        if auth is None or auth.box is None:
            raise CircleError("they haven't set up a box yet (read them first)")
        return {"iid": iid, "loc": list(auth.locations), "admin": bool(admin), "box": auth.box["n"]}

    def _box_pub(self, m: dict) -> bytes:
        auth = self._authority(m["iid"])
        if auth is None or auth.box is None:
            raise CircleError("a member's box key isn't known")
        if not suites.sealable(auth.box.get("suite")):
            raise CircleError(f"a member's box key: {suites.why_not(auth.box.get('suite'))}")
        return auth.box["pub"], auth.box["n"]

    def _welcome_tag(self, peer: bytes) -> bytes | None:
        """A tag only an admin and a newcomer (or we, for ourselves) compute."""
        repo = self.repo
        try:
            if peer == repo.iid:
                box, ring = repo.authority.box, repo.box_keyring()
                if box is None or box["n"] not in ring:
                    return None
                shared, ns = repo.dm.pair_secret(ring[box["n"]][1], box["tag"]), (box["n"], box["n"])
            else:
                shared, ns = repo.dm._pair(peer)
        except (DMError, CryptoError, KeyError, TypeError):  # (no box yet, either side)
            return None
        key = (peer, ns)
        if key not in self._wtags:
            self._wtags[key] = hpke.hkdf(shared, b"coulomb-circle-welcome/v1" + struct.pack(">II", *ns), 16)
        return self._wtags[key]

    def _records(self, owner: bytes, tag: bytes):
        store = self.repo.store
        for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
            e = store.entity(entity_of_key(k))
            if e and e.live and e.type == SEALED:
                yield e

    def _open(self, e, k: bytes) -> dict | None:
        oid = e.entry["v"]
        if oid not in self._cache:
            self._cache[oid] = open_sealed(k, e.owner, e.record)
        return self._cache[oid]

    # --- creating and changing -----------------------------------------------------------

    def create(self, name: str, kind: str = "posts", rotate: int | None = None, forget: int = 0,
               parent: bytes | None = None) -> bytes:
        """A circle with us as its admin. kind: where apps list it ("posts":
        the Circles page; "chat": Messages; "room": in its parent's chat),
        not what it holds (any projection's records);
        rotate: how often its key changes by itself, in ms (default: never, only
        with the roster and box keys); forget: how long members keep a replaced
        key, in ms (0: always; C.G.4); parent: the circle this one is a private
        room of (C.G.3: a sub-circle, its members a subset of the parent's)."""
        if self.repo.box_refused():
            raise CircleError("circles are kept by this identity's devices trusted with its box")
        repo, cid, k = self.repo, os.urandom(16), os.urandom(32)
        h0 = hpke.hkdf(k, b"coulomb-circle-genesis/v1" + cid)
        rotate = ROTATE.get(kind, 0) if rotate is None else max(0, int(rotate))
        roster = {"name": str(name)[:100], "kind": str(kind), "rotate": rotate, "suite": SUITE,
                  **({"forget": max(0, int(forget))} if forget else {}),
                  **({"parent": bytes(parent)} if parent is not None else {}),
                  "members": [self._entry(repo.iid, True)]}
        now = repo.clock()
        c = {"cid": cid, "head": h0, "e": 0, "status": "in", "mine": {},
             "keys": {h0.hex(): {"e": 0, "k": k, "tb": k, "prev": None, "roster": roster, "from": now, "until": None}}}
        self.st["circles"][cid.hex()] = c
        self._welcome(c, repo.iid, history=True)
        self.save()
        return cid

    def add(self, cid: bytes, iids, admin: bool = False, history: bool = True) -> bytes:
        c = self._c(cid)
        roster = self._mine_admin(c)
        new = [i for i in dict.fromkeys(iids) if i not in _iids(roster)]
        if not new:
            return c["head"]
        if len(roster["members"]) + len(new) > MAX_MEMBERS:
            raise CircleError(f"a circle has at most {MAX_MEMBERS} members")
        members = roster["members"] + [self._entry(i, admin) for i in new]
        h = self._step(c, {**roster, "members": sorted(members, key=lambda m: m["iid"])}, True, [],
                       {"add": new, "admin": admin, "history": history})
        for i in new:
            self._welcome(c, i, history)
        self.save()
        return h

    def remove(self, cid: bytes, iids) -> bytes:
        c = self._c(cid)
        roster = self._mine_admin(c)
        gone = [i for i in dict.fromkeys(iids) if i in _iids(roster) and i != self.repo.iid]
        if not gone:
            return c["head"]
        members = [m for m in roster["members"] if m["iid"] not in gone]
        h = self._step(c, {**roster, "members": members}, True, gone, {"remove": gone})
        self.save()
        return h

    def set_admin(self, cid: bytes, iid: bytes, on: bool) -> bytes:
        c = self._c(cid)
        roster = self._mine_admin(c)
        if iid not in _iids(roster) or (iid in _admins(roster)) == bool(on):
            return c["head"]
        members = [{**m, "admin": bool(on)} if m["iid"] == iid else m for m in roster["members"]]
        if not any(m["admin"] for m in members):
            raise CircleError("a circle needs an admin")
        h = self._step(c, {**roster, "members": members}, True, [], {"admin_of": iid, "on": bool(on)})
        self.save()
        return h

    def set_rotation(self, cid: bytes, ms: int) -> bytes:
        """How often the key changes by itself (0: only with membership)."""
        c = self._c(cid)
        roster = self._mine_admin(c)
        ms = max(0, int(ms))
        if roster.get("rotate") == ms:
            return c["head"]
        h = self._step(c, {**roster, "rotate": ms}, True, [], {"rotation": ms})
        self.save()
        return h

    def set_forget(self, cid: bytes, ms: int) -> bytes:
        """How long members keep a replaced key (0: always). Records under a
        forgotten key can't be opened again, on any member's device: forward
        secrecy per epoch, and newcomers' history only within the window."""
        c = self._c(cid)
        roster = self._mine_admin(c)
        ms = max(0, int(ms))
        if (roster.get("forget") or 0) == ms:
            return c["head"]
        new = {**roster, "forget": ms} if ms else {k: v for k, v in roster.items() if k != "forget"}
        h = self._step(c, new, True, [], {"forget": ms})
        self.save()
        return h

    def rotate(self, cid: bytes) -> bytes:
        """A new key, same roster (and our own current box key number)."""
        c = self._c(cid)
        me = self.repo.iid
        roster = self._roster(c)
        members = [self._entry(me, m.get("admin")) if m["iid"] == me else m for m in roster["members"]]
        h = self._step(c, {**roster, "members": members}, False, [], {"rotate": True})
        self.save()
        return h

    def leave(self, cid: bytes):
        c = self._c(cid)
        roster, me = self._roster(c), self.repo.iid
        if _admins(roster) == {me} and len(roster["members"]) > 1:
            raise CircleError("make someone else an admin first")
        k = self._key(c)
        self.repo.create(seal(k, me, control_tag(k, me), {"type": LEAVE, "circle": cid}))
        c["status"] = "left"
        self.save()

    def forget(self, cid: bytes):
        """Drop a circle we left or were removed from (its keys too)."""
        c = self._c(cid, need="")
        if c["status"] == "in":
            raise CircleError("leave it first")
        del self.st["circles"][cid.hex()]
        self.save()

    def _roster(self, c) -> dict:
        return c["keys"][c["head"].hex()]["roster"]

    def _key(self, c) -> bytes:
        return c["keys"][c["head"].hex()]["k"]

    def _mine_admin(self, c) -> dict:
        roster = self._roster(c)
        if self.repo.iid not in _admins(roster):
            raise CircleError("only an admin can do that")
        return roster

    def _step(self, c, roster: dict, change: bool, removes: list, op: dict) -> bytes:
        repo, me, cid = self.repo, self.repo.iid, c["cid"]
        prev, pk, e = c["head"], self._key(c), c["e"] + 1
        kn = os.urandom(32)
        info = _wrap_info(cid, prev, e)
        wraps = _wraps([(m["iid"], *self._box_pub(m)) for m in roster["members"]], kn, info)
        n12 = os.urandom(12)
        chunks = [wraps[i:i + WRAPS_PER_RECORD] for i in range(0, len(wraps), WRAPS_PER_RECORD)]
        now = repo.clock()
        inner = {"type": STEP, "circle": cid, "e": e, "prev": prev, "at": now, "change": change, "removes": removes,
                 "roster": n12 + chacha.seal(kn, n12, encode(roster), _roster_aad(cid, e)),
                 "wraps": chunks[0], "parts": len(chunks) - 1, "nonce": os.urandom(16)}
        h = step_hash(inner)
        tag = control_tag(pk, me)
        repo.create(seal(pk, me, tag, inner))
        for i, chunk in enumerate(chunks[1:]):
            repo.create(seal(pk, me, tag, {"type": WRAPS, "step": h, "i": i, "wraps": chunk}))
        self._advance(c, h, e, kn, prev, roster, now, kn if change else _tb(c["keys"][prev.hex()]))
        c["mine"][h.hex()] = op
        if log_of(self._roster_at(c, prev)) or log_of(roster):  # (ordered at the log, sent as soon as it can be)
            self._log_out(c, {"t": "step", "h": h, "prev": prev})
        return h

    def _advance(self, c, h: bytes, e: int, k: bytes, prev: bytes, roster: dict, at: int, tb: bytes):
        keys = c["keys"]
        old = keys.get(c["head"].hex())
        if old is not None and old.get("until") is None:
            old["until"] = at
        keys.setdefault(h.hex(), {"e": e, "k": k, "tb": tb, "prev": prev, "roster": roster, "from": at,
                                  "until": None})
        keys[h.hex()]["until"] = None
        c["head"], c["e"] = h, e
        c.pop("locked", None)

    def _welcome(self, c, iid: bytes, history: bool):
        repo = self.repo
        auth = self._authority(iid)
        tag = self._welcome_tag(iid)
        if auth is None or auth.box is None or tag is None:
            raise CircleError("they haven't set up a box yet (read them first)")
        head = c["head"].hex()
        keys = {head: c["keys"][head]}
        if history:
            for hh, kd in sorted(c["keys"].items(), key=lambda x: -x[1]["e"]):
                if hh != head:
                    keys[hh] = {**kd, "roster": {"members": [{"iid": i} for i in _iids(kd["roster"])]}}
            while len(encode(keys)) > INNER_MAX // 2 and len(keys) > 1:
                keys.pop(next(reversed(keys)))
        inner = {"type": WELCOME, "circle": c["cid"], "to": iid, "head": c["head"], "e": c["e"], "keys": keys,
                 "nonce": os.urandom(16)}
        repo.create(seal_record(repo.iid, auth.box, tag, inner))

    # --- reading ----------------------------------------------------------------------------

    def list(self) -> list[dict]:
        out = []
        for c in self.st["circles"].values():
            r = self._roster(c)
            out.append({"cid": c["cid"], "name": r.get("name", ""), "kind": r.get("kind", "posts"), "status": c["status"], "members": len(r["members"]),
                        "parent": r.get("parent"),
                        "admin": self.repo.iid in _admins(r), "locked": bool(c.get("locked"))})
        return sorted(out, key=lambda x: x["name"].lower())

    def roster(self, cid: bytes) -> dict:
        c = self._c(cid, need="")
        r = self._roster(c)
        return {"name": r.get("name", ""), "kind": r.get("kind", "posts"), "rotate": r.get("rotate", 0),
                "forget": r.get("forget", 0), "parent": r.get("parent"), "log": log_of(r),
                "members": _iids(r), "admins": sorted(_admins(r)),
                "me_admin": self.repo.iid in _admins(r), "status": c["status"], "epoch": c["e"]}

    def changes(self, cid: bytes) -> list[dict]:
        """Who joined and left, oldest first, along the epochs held:
        [{"at", "added": [iid], "removed": [iid]}] (the first epoch held: all
        its members, added)."""
        c = self._c(cid, need="")
        chain, h = [], c["head"]
        while h is not None and h.hex() in c["keys"]:
            chain.append(c["keys"][h.hex()])
            h = c["keys"][h.hex()]["prev"]
        out, before = [], None
        for kd in reversed(chain):
            now = _iids(kd["roster"])
            added = [i for i in now if before is None or i not in before]
            removed = [i for i in before or [] if i not in now]
            if added or removed:
                out.append({"at": kd["from"], "added": added, "removed": removed})
            before = now
        return out

    def seal(self, cid: bytes, inner: dict) -> bytes:
        """A record of mine, sealed to the circle; its entity id."""
        k, tag = self._sealing(cid)
        eid = self.repo.create(seal(k, self.repo.iid, tag, inner))
        self._item_out(cid, eid)
        return eid

    def edit(self, cid: bytes, eid: bytes, inner: dict) -> bytes:
        k, tag = self._sealing(cid)
        got = self.repo.edit(eid, seal(k, self.repo.iid, tag, inner))
        self._item_out(cid, eid)
        return got

    # --- the circle's log, where it has one (C.G.5) ----------------------------------------
    #
    # Everything here is a help, never a need: steps and records are on their authors' sites
    # whatever the log does, and a member who never reaches it reads them there (C.G.7). A log
    # adds one order for roster steps (`pick`), wake-ups, and word of who has posted.

    def set_log(self, cid: bytes, service: dict | None) -> bytes:
        """(Admins.) The log service the circle uses ({"url", "key"}: a server's sequencer), or
        none: a roster change, so every member learns it with the next key."""
        c = self._c(cid)
        roster = self._mine_admin(c)
        if service is not None and not (isinstance(service.get("url"), str) and isinstance(service.get("key"), bytes)):
            raise CircleError("a log service is {url, key}")
        new = {"url": service["url"], "key": bytes(service["key"])} if service else None
        if log_of(roster) == new:
            return c["head"]
        r = {k: v for k, v in roster.items() if k != "log"}
        h = self._step(c, {**r, **({"log": new} if new else {})}, True, [], {"log": bool(new)})
        self.save()
        return h

    def log(self, cid: bytes) -> dict | None:
        return log_of(self._roster(self._c(cid)))

    def _roster_at(self, c, h: bytes | None) -> dict:
        kd = c["keys"].get(h.hex()) if h is not None else None
        return kd["roster"] if kd else {}

    def _lg(self, c) -> dict:
        return c.setdefault("lg", {"after": 0, "chain": None, "cursor": "", "order": {}, "out": [],
                                   "read": 0, "watched": 0, "due": []})

    def _log_out(self, c, x: dict):
        out = self._lg(c)["out"]
        out.append(x)
        del out[:-LOG_OUT_MAX]

    def _item_out(self, cid: bytes, eid: bytes):
        c = self.st["circles"].get(cid.hex())
        if c is not None and log_of(self._roster(c)):
            self._log_out(c, {"t": "item", "eid": eid, "head": c["head"]})
            self.save()

    def _log_call(self, c, op: str, args: dict, k: bytes):
        from .services import call

        on = args.pop("_on", None)
        svc = log_of(self._roster(c)) or log_of(self._roster_at(c, on))
        return call(self.repo.dm._net(), svc, op, {"scope": log_scope(c["cid"]), **args},
                    signer=(post_key(k), self.repo.clock()))

    def log_sync(self, c, force: bool = False) -> bool:
        """Send what waits (steps first, in order; then word of my records, once they're
        published), read what's new (the steps' order, who posted), and keep the wake token
        registered. Failures wait for the next time. Whether the order changed."""
        from .services import ServiceError
        from .transport import FetchError

        svc = log_of(self._roster(c))
        if svc is None or c["status"] != "in":
            return False
        lg, now, me = self._lg(c), self.repo.clock(), self.repo.iid
        k = self._key(c)
        try:
            self._log_call(c, "log_open", {"key": post_key(k).public}, k)
        except ServiceError:
            pass  # (opened before, under a key since: steps have moved it on)
        except (FetchError, OSError):
            return False
        changed = self._log_read(c)
        keep = []
        for x in lg["out"]:
            try:
                if x["t"] == "step":
                    kd = c["keys"].get(x["h"].hex())
                    pk = c["keys"].get(x["prev"].hex())
                    if kd is None or pk is None:
                        continue
                    got = self._log_call(c, "log_append", {"data": encode({"t": "step", "h": x["h"]}),
                                                          "after": lg["after"], "next": post_key(kd["k"]).public,
                                                          "_on": x["prev"]}, pk["k"])
                    lg["order"][x["h"].hex()], lg["after"] = got["seq"], got["seq"]
                    changed = True
                elif x["t"] == "item":
                    kd = c["keys"].get(x["head"].hex())
                    if kd is not None:
                        self._log_call(c, "log_append", {"data": encode({"t": "item", "by": me, "eid": x["eid"]})},
                                       kd["k"])
            except ServiceError:
                continue  # (refused: another step came first, or the key moved on; the sites have it)
            except (FetchError, OSError):
                keep.append(x)
        lg["out"] = keep
        ref = self.repo.dm.wake_ref() if now - lg["watched"] > LOG_WATCH_MS else None
        if ref is not None:
            try:
                self._log_call(c, "log_watch", {"wake": ref}, k)
                lg["watched"] = now
            except (ServiceError, FetchError, OSError):
                pass
        return changed

    def _log_read(self, c) -> bool:
        """The log's new entries: steps' places (checked: signed by the log, chained), and who
        posted since (`due`)."""
        from .services import ServiceError, check_entry
        from .transport import FetchError

        lg, svc = self._lg(c), log_of(self._roster(c))
        got = None
        for h in self._chain(c):  # (the newest key of mine it had: on a step that lost, the one before)
            try:
                got = self._log_call(c, "log_read", {"after": lg["after"], "cursor": lg["cursor"]},
                                     c["keys"][h.hex()]["k"])
                break
            except ServiceError:
                continue
            except (FetchError, OSError):
                return False
        if got is None:
            return False
        changed = False
        scope = log_scope(c["cid"])
        for e in got.get("entries") or []:
            if lg["chain"] is not None and not check_entry(svc["key"], scope, lg["after"], lg["chain"], e):
                break  # (not the log's next entry: a lying or reset log is just not believed)
            try:
                x = decode(e["data"])
            except ValueError:
                x = {}
            if isinstance(x, dict) and x.get("t") == "step" and isinstance(x.get("h"), bytes):
                lg["order"].setdefault(x["h"].hex(), e["seq"])
                changed = True
            lg["after"], lg["chain"] = e["seq"], e["chain"]
        for it in got.get("items") or []:
            try:
                x = decode(it["data"])
            except ValueError:
                continue
            if isinstance(x, dict) and x.get("t") == "item" and isinstance(x.get("by"), bytes) \
                    and x["by"] != self.repo.iid and x["by"] not in lg["due"]:
                lg["due"].append(x["by"])
            lg["cursor"] = it["cursor"]
        lg["read"] = self.repo.clock()
        return changed

    def due(self) -> list[bytes]:
        """Members whose circle records the logs say are new since this was last asked (read
        them first, or now: a sync's `only`)."""
        out = []
        for c in self.st["circles"].values():
            lg = c.get("lg")
            if lg and lg["due"]:
                out += lg["due"]
                lg["due"] = []
        return list(dict.fromkeys(out))

    def _sealing(self, cid: bytes) -> tuple[bytes, bytes]:
        c = self._c(cid)
        kd = c["keys"][c["head"].hex()]
        return kd["k"], content_tag(_tb(kd), self.repo.iid)

    def _groups(self, c) -> dict:
        """{tag base: ({key id: [epoch]}, every member of those epochs)}."""
        out = {}
        for kd in c["keys"].values():
            g = out.setdefault(_tb(kd), ({}, set()))
            g[0].setdefault(key_id(kd["k"]), []).append(kd)
            g[1].update(_iids(kd["roster"]))
        return out

    def _open_member(self, e, kids: dict) -> tuple[dict, dict] | None:
        """(epoch, inner) of a member's record in a tag group, if it opens and
        was made while its key was current (give or take a day)."""
        kid = (e.record.get("seal") or {}).get("circle")
        for kd in kids.get(kid, []) if isinstance(kid, bytes) else []:
            until = kd.get("until")
            if e.owner not in _iids(kd["roster"]) or (until is not None and e.created > until + LATE_MS):
                continue
            inner = self._open(e, kd["k"])
            if inner is not None:
                return kd, inner
        return None

    # --- opened into items -------------------------------------------------------------

    def opened(self):
        """The private items (app "circle") brought up to date: records that
        changed since the last time, opened; circles whose keys changed (or
        that are gone), opened again (or dropped). O(what changed); after a
        gap in the store's log (`Store.lost_changes`), everything again."""
        repo = self.repo
        items, store = repo.items, repo.store
        cur = store.consumer_rev(OPENER)
        lost = cur is None or store.lost_changes(cur)
        changes = [] if lost else store.changes_since(cur)
        seq = changes[-1][0] if changes else store.change_seq()
        circles = {c["cid"]: c for c in self.st["circles"].values()}
        threads = set(items.config(THREADS) or [])
        admins = {cid.hex(): sorted(_admins(self._roster(c))) for cid, c in circles.items() if c["status"] == "in"}
        admins_moved = items.config(ADMINS) != admins
        again = set(circles) | threads if lost else {
            cid for cid in set(circles) | threads
            if cid not in circles or items.mark_value(OPENED, cid) != _keys_digest(circles[cid])}
        if not (lost or changes or again or set(circles) != threads or admins_moved):
            return  # (nothing new: nothing written)
        with items.tx():
            for cid in again:
                self._reopen(cid, circles.get(cid))
            todo = [k for _, kind, _, k in changes if kind == "entity"]
            if todo:
                tags = self._tags(circles)  # (every circle's: a record of one opened again may have changed too)
                for eid in dict.fromkeys(todo):
                    self._open_into(eid, tags)
            if set(circles) != threads:
                items.set_config(THREADS, sorted(circles))
            if admins_moved:
                items.set_config(ADMINS, admins)
        with store.tx():
            store.set_consumer_rev(OPENER, seq, weak=True)
            store.prune_changes()

    def _tags(self, circles: dict) -> dict:
        """{(author, content tag): (circle, {key id: [epoch]})} of these circles."""
        out = {}
        for cid, c in circles.items():
            for tb, (kids, members) in self._groups(c).items():
                for author in members:
                    out[(author, content_tag(tb, author))] = (cid, kids)
        return out

    def _item(self, cid: bytes, e, kd: dict, inner: dict) -> dict:
        return {"id": e.id, "circle": cid, "from": e.owner, "at": e.created or 0, "edited": e.entry.get("m"),
                "inner": inner, "epoch": kd["e"]}

    def _put(self, x: dict) -> bool:
        """Keep an opened record (written again only if it changed)."""
        items = self.repo.items
        if items.add(x, APP, x["circle"]):
            return True
        old = items.get(x["id"], APP)
        if old != x:
            items.update(x)
            return True
        return False

    def _open_into(self, eid: bytes, tags: dict):
        e = self.repo.store.entity(eid)
        got = None
        if e and e.live and e.type == SEALED and "circle" in (e.record.get("seal") or {}):
            hit = tags.get((e.owner, e.record.get("tag")))
            if hit is not None:
                opened = self._open_member(e, hit[1])
                if opened is not None:
                    got = self._item(hit[0], e, *opened)
        if got is not None:
            self._put(got)
        elif self.repo.items.get(eid, APP) is not None:  # (deleted, or no longer opens)
            self.repo.items.remove(eid)

    def _reopen(self, cid: bytes, c: dict | None):
        """Every record of a circle opened again (its keys changed), or all dropped (it's gone)."""
        items = self.repo.items
        keep = set()
        if c is not None:
            seen = set()
            for tb, (kids, members) in self._groups(c).items():
                for author in members:
                    for e in self._records(author, content_tag(tb, author)):
                        got = None if e.id in seen else self._open_member(e, kids)
                        if got is None:
                            continue
                        seen.add(e.id)
                        self._put(self._item(cid, e, *got))
                        keep.add(items.h(e.id))
            items.mark(OPENED, cid, _keys_digest(c))
        else:
            items.unmark(OPENED, cid)
        for h in items.thread_ids(cid):
            if h not in keep:
                x = items.get_hashed(h, APP)
                if x is not None:
                    items.remove(x["id"])

    # --- reading (what's opened) -------------------------------------------------------------

    def records(self, cid: bytes, type_: str | None = None) -> list[dict]:
        """Live records of every member, opened and checked, oldest first:
        {"id", "author", "created", "edited", "inner", "epoch"}."""
        self._c(cid, need="")
        self.opened()
        out = [_record(x) for x in reversed(self.repo.items.in_thread(cid, 1 << 30))]
        return [r for r in out if type_ is None or r["inner"]["type"] == type_]

    def newest(self, cid: bytes, before: tuple[int, bytes] | None = None):
        """Live records of every member, opened and checked, newest first
        (older than `before`: (created, id)), read a page at a time."""
        self._c(cid, need="")
        self.opened()
        items = self.repo.items
        while True:
            page = items.in_thread(cid, 64, before)
            for x in page:
                yield _record(x)
            if len(page) < 64:
                return
            before = (page[-1]["at"], page[-1]["id"])

    def find(self, eid: bytes) -> tuple[bytes, dict] | None:
        """(circle id, record) of a sealed circle record we can open."""
        self.opened()
        x = self.repo.items.get(eid, APP)
        return (x["circle"], _record(x)) if x is not None else None

    # --- as a projection ---------------------------------------------------------------

    def of(self, iid: bytes) -> list:
        """What to read of anyone read: welcomes they may have sealed to me,
        and my circles' records and steps of theirs."""
        from .sync import Selection

        tags = []
        if iid != self.repo.iid:
            w = self._welcome_tag(iid)
            if w is not None:
                tags.append(w)
        for c in self.st["circles"].values():
            if c["status"] != "in":
                continue
            for hh in self._chain(c):
                kd = c["keys"][hh.hex()]
                if iid in _iids(kd["roster"]):
                    tags.append(control_tag(kd["k"], iid))
            for tb, (_kids, members) in self._groups(c).items():
                if iid in members:
                    tags.append(content_tag(tb, iid))
        return [Selection("time", tag_prefix(t)) for t in sorted(set(tags))]

    def wants(self) -> dict:
        """The members of my circles (and where they are)."""
        from .reading import Want

        out = {}
        for c in self.st["circles"].values():
            if c["status"] == "in":
                for m in self._roster(c)["members"]:
                    if m["iid"] != self.repo.iid:
                        out.setdefault(m["iid"], Want(list(m.get("loc") or [])))
        return out

    def after_publish(self):
        """Word of what was just published goes to the circles' logs."""
        sent = False
        for c in self.st["circles"].values():
            if c.get("lg") and c["lg"]["out"]:
                self.log_sync(c)
                sent = True
        if sent:
            self.save()

    def upkeep(self):
        self.refresh()

    def refresh(self, peers=None) -> bool:
        """Take in welcomes and steps from what's been read; act on leaves
        (admins), our own box key changing, and our steps that lost a fork.
        Whether anything changed."""
        if self.repo.authority.box is None or self.repo.authority.box["n"] not in self.repo.box_keyring():
            return False
        if peers is None:
            peers = [row[0] for row in self.repo.store.q("SELECT id FROM subs")]
        changed = self._welcomes([self.repo.iid, *peers])
        for c in list(self.st["circles"].values()):
            if c["status"] == "in" and log_of(self._roster(c)):
                changed |= self.log_sync(c)
            if c["status"] == "in":
                changed |= self._follow_chain(c)
            if c["status"] == "in":
                changed |= self._upkeep(c)
        if changed:
            self.save()
        return changed

    def _welcomes(self, peers) -> bool:
        ring, changed = self.repo.box_keyring(), False
        for peer in dict.fromkeys(peers):
            tag = self._welcome_tag(peer)
            if tag is None:
                continue
            for e in self._records(peer, tag):
                if e.id.hex() in self.st["welcomes"]:
                    continue
                self.st["welcomes"][e.id.hex()] = 1
                changed = True
                try:
                    w = open_record(peer, e.record, ring)
                except BoxError:
                    continue
                self._take_welcome(peer, w)
        return changed

    def _take_welcome(self, sender: bytes, w: dict):
        try:
            cid, head, keys = w["circle"], w["head"], w["keys"]
            cur = keys[head.hex()]
            ok = (w["type"] == WELCOME and w["to"] == self.repo.iid and isinstance(cur["k"], bytes)
                  and (sender == self.repo.iid or sender in _admins(cur["roster"])))
        except (KeyError, TypeError, AttributeError):
            return
        if not ok or self.repo.iid not in _iids(cur["roster"]):
            return
        c = self.st["circles"].get(cid.hex())
        if c is not None and c["status"] == "in" and head.hex() in c["keys"]:
            return  # (nothing new: e.g. our own welcome to ourselves, on this device)
        if c is None or c["status"] != "in":
            c = {"cid": cid, "head": head, "e": w["e"], "status": "in", "mine": {}, "keys": {}}
            self.st["circles"][cid.hex()] = c
        for hh, kd in keys.items():
            c["keys"].setdefault(hh, kd)
        c["head"], c["e"], c["status"] = head, w["e"], "in"

    def _chain(self, c) -> list[bytes]:
        out, h = [], c["head"]
        while h is not None and len(out) <= WATCH and h.hex() in c["keys"]:
            out.append(h)
            h = c["keys"][h.hex()]["prev"]
        return out

    def _scan(self, c, parent: bytes) -> tuple[list[_Step], set[bytes]]:
        """(valid complete steps on `parent`, members who've said they leave)."""
        kd = c["keys"][parent.hex()]
        k, roster = kd["k"], kd["roster"]
        admins, members = _admins(roster), set(_iids(roster))
        steps, parts, leaves = [], {}, set()
        for author in members:
            for e in self._records(author, control_tag(k, author)):
                inner = self._open(e, k)
                if inner is None:
                    continue
                t = inner["type"]
                if t == LEAVE and inner.get("circle") == c["cid"]:
                    leaves.add(author)
                elif t == WRAPS and isinstance(inner.get("step"), bytes):
                    parts.setdefault((author, inner["step"]), {})[inner.get("i")] = inner.get("wraps") or []
                elif (t == STEP and inner.get("circle") == c["cid"] and inner.get("prev") == parent
                      and inner.get("e") == kd["e"] + 1 and (not inner.get("change") or author in admins)
                      and (inner.get("change") or not inner.get("removes"))):
                    steps.append(_Step(step_hash(inner), author, e.created, inner, None))
        done = []
        for s in steps:
            got = parts.get((s.author, s.h), {})
            n = s.inner.get("parts") or 0
            if all(i in got for i in range(n)):
                s.wraps = list(s.inner.get("wraps") or []) + [w for i in range(n) for w in got[i]]
                done.append(s)
        return done, leaves

    def _unwrap(self, c, s: _Step) -> tuple[bytes, dict] | None:
        info, me = _wrap_info(c["cid"], s.inner["prev"], s.inner["e"]), self.repo.iid
        ring = self.repo.box_keyring()
        named = [w for w in s.wraps if isinstance(w, list) and len(w) >= 4]
        if named:  # (C.G.4: ours by name; no trial)
            tries = [(ring[w[3]][0], w) for w in named if w[2] == me and w[3] in ring]
        else:  # (steps before C.G.4: unnamed and padded, found by trial)
            tries = [(xsk, w) for _n, (xsk, _t) in sorted(ring.items(), reverse=True) for w in s.wraps]
        for xsk, w in tries:
            try:
                k = hpke.open(xsk, w[0], w[1], info=info)
            except (CryptoError, IndexError, TypeError, ValueError):
                continue
            try:
                blob = s.inner["roster"]
                roster = decode(chacha.open(k, blob[:12], blob[12:], _roster_aad(c["cid"], s.inner["e"])))
            except (CryptoError, KeyError, TypeError, ValueError):
                return None
            return k, roster
        return None

    def _apply(self, c, s: _Step) -> str:
        """'ok', 'out' (removed) or 'locked' (a step without a key for us)."""
        known = c["keys"].get(s.h.hex())
        if known is not None:
            self._advance(c, s.h, known["e"], known["k"], s.inner["prev"], known["roster"], s.created, _tb(known))
            return "ok"
        got = self._unwrap(c, s)
        pkd = c["keys"][s.inner["prev"].hex()]
        prev = pkd["roster"]
        if got is not None:
            k, roster = got
            valid = isinstance(roster, dict) and isinstance(roster.get("members"), list) and (
                s.change or _same_but_box(prev, roster, s.author))
            if valid and len(roster["members"]) <= MAX_MEMBERS:
                if self.repo.iid not in _iids(roster):
                    c["status"] = "removed"
                    return "out"
                self._advance(c, s.h, s.inner["e"], k, s.inner["prev"], roster, s.created, k if s.change else _tb(pkd))
                return "ok"
        if self.repo.iid in s.removes:
            c["status"] = "removed"
            return "out"
        c["locked"] = s.h
        return "locked"

    def _follow_chain(self, c) -> bool:
        changed = False
        for _ in range(64):
            moved = False
            chain = self._chain(c)
            order = (c.get("lg") or {}).get("order")
            for i in range(len(chain) - 1, 0, -1):  # a competing step seen late, oldest first
                cands, _ = self._scan(c, chain[i])
                w = pick(cands, order)
                if w is not None and w.h != chain[i - 1]:
                    r = self._apply(c, w)
                    if r != "ok":
                        return True
                    moved = True
                    break
            if not moved:
                cands, _ = self._scan(c, c["head"])
                w = pick(cands, order)
                if w is None:
                    return changed
                r = self._apply(c, w)
                if r != "ok":
                    return True
            changed = True
        return changed

    def _forget_old(self, c, roster: dict) -> bool:
        """Drop keys replaced longer ago than the circle's `forget` (C.G.4);
        the epochs a later-seen competing step could still win from stay."""
        window = roster.get("forget") or 0
        if not window:
            return False
        now, keep = self.repo.clock(), {h.hex() for h in self._chain(c)}
        gone = [hh for hh, kd in c["keys"].items()
                if hh not in keep and kd.get("until") is not None and now - kd["until"] > window + LATE_MS]
        for hh in gone:
            del c["keys"][hh]
        return bool(gone)

    def _due(self, c) -> bool:
        """The key is older than the circle's period. Members take turns (an
        order of their own for each epoch), so usually just one changes it."""
        roster, kd = self._roster(c), c["keys"][c["head"].hex()]
        period = roster.get("rotate") or 0
        if not period:
            return False
        order = sorted(_iids(roster), key=lambda i: hpke.hkdf(kd["k"], b"coulomb-circle-turn/v1" + i, 8))
        turn = order.index(self.repo.iid) * period // (2 * len(order))
        return self.repo.clock() - kd["from"] >= period + turn

    def _upkeep(self, c) -> bool:
        me, roster = self.repo.iid, self._roster(c)
        changed = False
        # our steps that lost a fork: done again on the winner
        ancestors, h = set(), c["head"]
        while h is not None and h.hex() in c["keys"]:
            ancestors.add(h.hex())
            h = c["keys"][h.hex()]["prev"]
        recent = {h.hex() for h in self._chain(c)}
        for hh, op in list(c["mine"].items()):
            if hh in ancestors:
                if hh not in recent:  # (deep enough that no competing step can win any more)
                    del c["mine"][hh]
                    changed = True
                continue
            del c["mine"][hh]
            changed = True
            try:  # (a lost rotation needs no redo: the step that won changed the key too)
                if "add" in op:
                    self.add(c["cid"], op["add"], op.get("admin", False), op.get("history", True))
                elif "remove" in op:
                    self.remove(c["cid"], op["remove"])
                elif "admin_of" in op:
                    self.set_admin(c["cid"], op["admin_of"], op["on"])
                elif "rotation" in op:
                    self.set_rotation(c["cid"], op["rotation"])
                elif "forget" in op:
                    self.set_forget(c["cid"], op["forget"])
            except CircleError:
                pass
            roster = self._roster(c)
        changed |= self._forget_old(c, roster)
        # members who left: removed by an admin
        if me in _admins(roster):
            _, leaves = self._scan(c, c["head"])
            gone = [i for i in leaves if i in _iids(roster) and i != me]
            if gone:
                self.remove(c["cid"], gone)
                changed = True
                roster = self._roster(c)
        # our box key changed (a device revoked), or the key is due: a new circle key
        mine = next((m for m in roster["members"] if m["iid"] == me), None)
        box = self.repo.authority.box
        if mine is not None and box is not None and (mine.get("box") != box["n"] or self._due(c)):
            try:
                self.rotate(c["cid"])
                changed = True
            except CircleError:
                pass
        return changed


def _record(x: dict) -> dict:
    """An opened circle item, as `Circles.records` gives it."""
    return {"id": x["id"], "author": x["from"], "created": x["at"], "edited": x.get("edited"), "inner": x["inner"],
            "epoch": x.get("epoch")}


def _keys_digest(c: dict) -> bytes:
    """What opening a circle's records depends on: each epoch's key, members and end."""
    return hashlib.sha256(encode(sorted(
        [hh, kd["k"], kd.get("until"), _iids(kd["roster"])] for hh, kd in c["keys"].items()))).digest()[:16]
