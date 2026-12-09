"""Keys released only for a while (design C.X.12): content sealed with a
key of its own, the key held by a live service the owner lists ("release":
normally the owner's own server), handed only to the readers the owner
named, and only until a time -- then forgotten.

The sealed blob is on the owner's site like any other, and mirrors, caches
and archives may keep it; without the key it's noise, and after `until`
the service no longer has one to give. The record that embeds it should
expire then too (C.X.10), so the ciphertext also leaves the hosts. A
reader that kept the key, or what it opened, isn't recalled: this narrows
who can keep a story, it can't stop a determined viewer.

    emb = seal(repo, data, readers=[bob], until=now + DAY)   # an embed: no key in it
    repo.create({"type": "story@1", "embeds": [emb], "expires": now + DAY})
    data = open_released(app, owner, emb)                    # a reader's device: bytes, or None
"""

from __future__ import annotations

import os

from .box import BoxError, open_blob, seal_blob
from .ids import owner_of
from .services import IdentityService, ServiceError, Visitors, call, op
from .sync import fetch_object_any

KIND = "release"
HOLD_MAX = 30 * 86_400_000  # (a key is held at most this long)
READERS_MAX = 1000
BLOB_MAX = 64 * 1024 * 1024


class KeyRelease(IdentityService, Visitors):
    kind = KIND

    @op
    def deposit(self, req):
        """(The owner's device.) {"id", "key", "readers": [iid], "until"}: held until then."""
        iid, _ = self.device_of(req)
        a, now = req["args"], self.clock()
        kid, key, readers, until = a.get("id"), a.get("key"), a.get("readers"), a.get("until")
        if not (isinstance(kid, bytes) and len(kid) == 16 and isinstance(key, bytes) and len(key) == 32
                and isinstance(readers, list) and len(readers) <= READERS_MAX
                and all(isinstance(r, bytes) for r in readers)
                and isinstance(until, int) and now < until <= now + HOLD_MAX):
            raise ServiceError("bad key to hold")
        self.kv.putc(self.ns(iid), kid.hex(), {"key": key, "readers": readers, "until": until}, until - now)
        return True

    @op
    def revoke(self, req):
        """(The owner's device.) Forget a key now."""
        iid, _ = self.device_of(req)
        kid = req["args"].get("id")
        return isinstance(kid, bytes) and self.kv.delete(self.ns(iid), kid.hex())

    @op
    def release(self, req):
        """(A reader's device: any identity, `Visitors`.) {"owner", "id"}: the key, if it's held for them."""
        reader, _, _ = self.visitor(req)
        owner, kid = req["args"].get("owner"), req["args"].get("id")
        held = self.kv.getc(self.ns(owner), kid.hex()) if isinstance(owner, bytes) and isinstance(kid, bytes) else None
        if held is None or (reader != owner and reader not in held["readers"]) or self.clock() >= held["until"]:
            raise ServiceError("no key for you here")
        return held["key"]


def service_of(authority) -> dict | None:
    """The release service an identity lists ({"url", "key"}), if any."""
    s = next((s for s in authority.services if s.get("kind") == KIND), None)
    return {"url": s["url"], "key": s["key"]} if s else None


def seal(repo, data: bytes, readers: list[bytes], until: int, net=None, **fields) -> dict:
    """Seal `data` as one of the repo's blobs, its key held by the identity's
    release service for `readers` until `until`. Returns the embed (no key in
    it: {"id", "release": {"id"}, ...fields})."""
    svc = service_of(repo.authority)
    if svc is None:
        raise ServiceError("list a release service first")
    ct, key = seal_blob(data)
    oid = repo.put_blob(ct)
    kid = os.urandom(16)
    call(net or repo.dm.net, svc, "enroll", {"locations": list(repo.authority.locations)}, repo.signer())
    call(net or repo.dm.net, svc, "deposit", {"id": kid, "key": key, "readers": list(readers), "until": until},
         repo.signer())
    return {**fields, "id": oid, "release": {"id": kid}}


def open_released(app, emb: dict, authority=None) -> bytes | None:
    """What a released embed holds, from this device (`app`): the key asked
    of its owner's release service, the blob fetched from their site. None
    if the key isn't (or is no longer) given, or the blob is gone."""
    from .store import Store
    from .sync import SyncError, fetch_identity

    oid, rel = emb.get("id"), emb.get("release")
    if not (isinstance(oid, bytes) and isinstance(rel, dict) and isinstance(rel.get("id"), bytes)):
        return None
    owner = owner_of(oid)
    if authority is None and owner == app.me:
        authority = app.repo.authority
    if authority is None:
        locs = app.follows.following().get(owner) or []
        try:
            authority, _ = fetch_identity(Store(":memory:", owner=owner), owner, locs, app.fetcher, keep_file=False)
        except SyncError:
            return None
    svc = service_of(authority)
    if svc is None:
        return None
    repo = app.repo
    try:
        key = call(app.net, svc, "release", {"owner": owner, "id": rel["id"],
                                              "locations": list(repo.authority.locations)}, repo.signer())
    except ServiceError:
        return None
    ct = repo.store.get_object(oid) or fetch_object_any(app.reader(), list(authority.locations), oid, "blob", BLOB_MAX)
    if ct is None:
        return None
    try:
        return open_blob(ct, key)
    except BoxError:
        return None
