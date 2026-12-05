"""Circles (design C.C): sealed audiences on static hosting alone.

A circle has members and admins. Anything a projection writes can be sealed
to it: one AEAD under the circle's current epoch key, whatever its size.

* **Epoch keys** change at every step of the roster chain. A step is a
  record in its author's repository, sealed under the previous key and
  listed under the author's control tag for it; it carries the new roster
  (sealed under the new key) and the new key wrapped (X-Wing HPKE) to each
  member's box key, recipients unnamed, padded to steps.
* **Tags** are per author and epoch, so nobody outside can tell which
  identities post to the same circle.
* **Newcomers** get a welcome sealed to their box key under a tag of the
  pair (admin, newcomer): the current key and roster, and, if history is on,
  the older keys with their member lists.
* **Forks** (steps made at the same moment on the same predecessor) resolve
  alike for everyone: a roster change beats a key rotation, a step that
  removes the other's author beats it, else the lower hash.

Opened records live in memory only; device state (keys, rosters) is in a
vault-sealed file beside the repository, and can be rebuilt from published
welcomes and steps (they're sealed to the box key every device holds).
"""

from __future__ import annotations

import hashlib
import os
import random
import struct

from . import chacha, hpke, x25519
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

STEP = "coulomb.circle-step@1"
WRAPS = "coulomb.circle-wraps@1"
LEAVE = "coulomb.circle-leave@1"
WELCOME = "coulomb.circle-welcome@1"
MAX_MEMBERS = 500
WRAPS_PER_RECORD = 160  # (a wrap is ~1.2 KB: a step and its parts stay within a record's size)
PAD_STEPS = (8, 32, 128, 512)
LATE_MS = 86400 * 1000  # records under a replaced key are read up to a day after the step replacing it
WATCH = 3  # how far back up the chain a later-seen competing step can still win
WRAP_CT_LEN = 32 + 16


class CircleError(ValueError):
    pass


# --- keys and tags ---------------------------------------------------------------------


def content_tag(k: bytes, author: bytes) -> bytes:
    return hpke.hkdf(k, b"coulomb-circle-tag/v1" + author, 16)


def control_tag(k: bytes, author: bytes) -> bytes:
    return hpke.hkdf(k, b"coulomb-circle-control/v1" + author, 16)


def seal(k: bytes, author: bytes, tag: bytes, inner: dict) -> dict:
    """A sealed record (C.B.3) under circle key `k`: one AEAD, no slots."""
    if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
        raise CircleError("a sealed record holds a record (a map with a 'type')")
    data = encode(inner)
    if len(data) > INNER_MAX:
        raise CircleError("record too large to seal")
    nonce = os.urandom(16)
    body = chacha.seal(hpke.hkdf(k, b"coulomb-circle-key/v1" + nonce), bytes(12), _pad(data), _aad(author, nonce, tag))
    return {"type": SEALED, "suite": SUITE, "tag": tag, "seal": {"circle": 1}, "body": body, "nonce": nonce}


def open_sealed(k: bytes, author: bytes, record: dict) -> dict | None:
    try:
        if "circle" not in record["seal"]:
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


def _padded(n: int) -> int:
    return next((s for s in PAD_STEPS if s >= n), n)


def step_hash(inner: dict) -> bytes:
    return hashlib.sha256(encode(inner)).digest()


def _iids(roster: dict) -> list[bytes]:
    return [m["iid"] for m in roster["members"]]


def _admins(roster: dict) -> set[bytes]:
    return {m["iid"] for m in roster["members"] if m.get("admin")}


def _same_but_box(a: dict, b: dict, author: bytes) -> bool:
    """`b` is `a`, but for the author's own box key number (a rotation)."""
    if a.get("name") != b.get("name") or len(a["members"]) != len(b["members"]):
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


def pick(cands: list[_Step]) -> _Step | None:
    """The step everyone applies of those on one predecessor."""
    for c in cands:
        if all(c is d or _beats(c, d) for d in cands):
            return c
    return min(cands, key=lambda c: (not c.change, c.h)) if cands else None


# --- a repo's circles ------------------------------------------------------------------


class Circles:
    """`repo.circles`. Also a projection for an app's sync (`selections`,
    `people_to_read`, `quiet`, `after_sync`, `after_publish`)."""

    def __init__(self, repo):
        self.repo = repo
        self._st: dict | None = None
        self._cache: dict[bytes, dict | None] = {}  # op digest -> opened inner
        self._wtags: dict = {}

    # --- device state --------------------------------------------------------------------

    def _files(self):
        p = self.repo.path
        return (p / "circles.sealed", p / "circles.cbor") if p else None

    @property
    def st(self) -> dict:
        if self._st is None:
            f, data = self._files(), None
            if f and f[0].exists():
                data = decode(self.repo.vault.unseal(f[0].read_bytes(), b"coulomb/circles"))
            elif f and f[1].exists():
                data = decode(f[1].read_bytes())
            self._st = data or {"circles": {}, "welcomes": {}}
        return self._st

    def save(self):
        from .vault import write_atomic

        f = self._files()
        if f is None:
            return
        if self.repo.vault is None:
            write_atomic(f[1], encode(self.st))
        else:
            write_atomic(f[0], self.repo.vault.seal(encode(self.st), b"coulomb/circles"))
            if f[1].exists():
                f[1].unlink()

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
        return auth.box["pub"]

    def _welcome_tag(self, peer: bytes) -> bytes | None:
        """A tag only an admin and a newcomer (or we, for ourselves) compute."""
        repo = self.repo
        try:
            if peer == repo.iid:
                box, ring = repo.authority.box, repo.box_keyring()
                if box is None or box["n"] not in ring:
                    return None
                shared, ns = x25519.shared(ring[box["n"]][1], box["tag"]), (box["n"], box["n"])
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

    def create(self, name: str) -> bytes:
        repo, cid, k = self.repo, os.urandom(16), os.urandom(32)
        h0 = hpke.hkdf(k, b"coulomb-circle-genesis/v1" + cid)
        roster = {"name": str(name)[:100], "members": [self._entry(repo.iid, True)]}
        now = repo.clock()
        c = {"cid": cid, "head": h0, "e": 0, "status": "in", "mine": {},
             "keys": {h0.hex(): {"e": 0, "k": k, "prev": None, "roster": roster, "from": now, "until": None}}}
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
        wraps = [list(hpke.seal(self._box_pub(m), kn, info=info)) for m in roster["members"]]
        wraps += [[os.urandom(hpke.ENC_LEN), os.urandom(WRAP_CT_LEN)] for _ in range(_padded(len(wraps)) - len(wraps))]
        random.SystemRandom().shuffle(wraps)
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
        self._advance(c, h, e, kn, prev, roster, now)
        c["mine"][h.hex()] = op
        return h

    def _advance(self, c, h: bytes, e: int, k: bytes, prev: bytes, roster: dict, at: int):
        keys = c["keys"]
        old = keys.get(c["head"].hex())
        if old is not None and old.get("until") is None:
            old["until"] = at
        keys.setdefault(h.hex(), {"e": e, "k": k, "prev": prev, "roster": roster, "from": at, "until": None})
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
            out.append({"cid": c["cid"], "name": r.get("name", ""), "status": c["status"], "members": len(r["members"]),
                        "admin": self.repo.iid in _admins(r), "locked": bool(c.get("locked"))})
        return sorted(out, key=lambda x: x["name"].lower())

    def roster(self, cid: bytes) -> dict:
        c = self._c(cid, need="")
        r = self._roster(c)
        return {"name": r.get("name", ""), "members": _iids(r), "admins": sorted(_admins(r)),
                "me_admin": self.repo.iid in _admins(r), "status": c["status"], "epoch": c["e"]}

    def seal(self, cid: bytes, inner: dict) -> bytes:
        """A record of mine, sealed to the circle; its entity id."""
        c = self._c(cid)
        k = self._key(c)
        return self.repo.create(seal(k, self.repo.iid, content_tag(k, self.repo.iid), inner))

    def edit(self, cid: bytes, eid: bytes, inner: dict) -> bytes:
        c = self._c(cid)
        k = self._key(c)
        return self.repo.edit(eid, seal(k, self.repo.iid, content_tag(k, self.repo.iid), inner))

    def records(self, cid: bytes, type_: str | None = None) -> list[dict]:
        """Live records of every member, opened and checked, oldest first:
        {"id", "author", "created", "edited", "inner", "epoch"}."""
        c = self._c(cid, need="")
        out, seen = [], set()
        for kd in c["keys"].values():
            k, until = kd["k"], kd.get("until")
            for author in _iids(kd["roster"]):
                for e in self._records(author, content_tag(k, author)):
                    if e.id in seen or (until is not None and e.created > until + LATE_MS):
                        continue
                    inner = self._open(e, k)
                    if inner is None or (type_ is not None and inner["type"] != type_):
                        continue
                    seen.add(e.id)
                    out.append({"id": e.id, "author": author, "created": e.created, "edited": e.entry.get("m"),
                                "inner": inner, "epoch": kd["e"]})
        return sorted(out, key=lambda x: (x["created"], x["id"]))

    def find(self, eid: bytes) -> tuple[bytes, dict] | None:
        """(circle id, record) of a sealed circle record we can open."""
        e = self.repo.store.entity(eid)
        if not (e and e.live and e.type == SEALED and "circle" in (e.record.get("seal") or {})):
            return None
        tag = e.record.get("tag")
        for c in self.st["circles"].values():
            for kd in c["keys"].values():
                if e.owner in _iids(kd["roster"]) and content_tag(kd["k"], e.owner) == tag:
                    inner = self._open(e, kd["k"])
                    if inner is not None:
                        return c["cid"], {"id": e.id, "author": e.owner, "created": e.created, "inner": inner}
        return None

    # --- as a projection ---------------------------------------------------------------

    def selections(self, iid: bytes) -> list:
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
            for kd in c["keys"].values():
                if iid in _iids(kd["roster"]):
                    tags.append(content_tag(kd["k"], iid))
        return [Selection("time", tag_prefix(t)) for t in sorted(set(tags))]

    def people_to_read(self) -> dict[bytes, list[str]]:
        out = {}
        for c in self.st["circles"].values():
            if c["status"] == "in":
                for m in self._roster(c)["members"]:
                    if m["iid"] != self.repo.iid:
                        out.setdefault(m["iid"], list(m.get("loc") or []))
        return out

    def quiet(self) -> set:
        return set()

    def after_publish(self):
        pass

    def after_sync(self):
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
        info = _wrap_info(c["cid"], s.inner["prev"], s.inner["e"])
        for _n, (xsk, _t) in sorted(self.repo.box_keyring().items(), reverse=True):
            for w in s.wraps:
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
            self._advance(c, s.h, known["e"], known["k"], s.inner["prev"], known["roster"], s.created)
            return "ok"
        got = self._unwrap(c, s)
        prev = c["keys"][s.inner["prev"].hex()]["roster"]
        if got is not None:
            k, roster = got
            valid = isinstance(roster, dict) and isinstance(roster.get("members"), list) and (
                s.change or _same_but_box(prev, roster, s.author))
            if valid and len(roster["members"]) <= MAX_MEMBERS:
                if self.repo.iid not in _iids(roster):
                    c["status"] = "removed"
                    return "out"
                self._advance(c, s.h, s.inner["e"], k, s.inner["prev"], roster, s.created)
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
            for i in range(len(chain) - 1, 0, -1):  # a competing step seen late, oldest first
                cands, _ = self._scan(c, chain[i])
                w = pick(cands)
                if w is not None and w.h != chain[i - 1]:
                    r = self._apply(c, w)
                    if r != "ok":
                        return True
                    moved = True
                    break
            if not moved:
                cands, _ = self._scan(c, c["head"])
                w = pick(cands)
                if w is None:
                    return changed
                r = self._apply(c, w)
                if r != "ok":
                    return True
            changed = True
        return changed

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
            try:
                if "add" in op:
                    self.add(c["cid"], op["add"], op.get("admin", False), op.get("history", True))
                elif "remove" in op:
                    self.remove(c["cid"], op["remove"])
                elif "admin_of" in op:
                    self.set_admin(c["cid"], op["admin_of"], op["on"])
                elif op.get("rotate"):
                    self.rotate(c["cid"])
            except CircleError:
                pass
            roster = self._roster(c)
        # members who left: removed by an admin
        if me in _admins(roster):
            _, leaves = self._scan(c, c["head"])
            gone = [i for i in leaves if i in _iids(roster) and i != me]
            if gone:
                self.remove(c["cid"], gone)
                changed = True
                roster = self._roster(c)
        # our box key changed (a device revoked): a new circle key
        mine = next((m for m in roster["members"] if m["iid"] == me), None)
        box = self.repo.authority.box
        if mine is not None and box is not None and mine.get("box") != box["n"]:
            try:
                self.rotate(c["cid"])
                changed = True
            except CircleError:
                pass
        return changed
