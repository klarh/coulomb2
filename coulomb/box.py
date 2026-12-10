"""The personal box (design C.B.2–C.B.5): sealed records that only this
identity's devices can read, stored and published like everything else.

Keys:
  * the identity's box key (X-Wing for sealing, X25519 for pair tags) is
    in the authority (`box`: n, suite, pub, tag); its private parts are
    held by the identity's devices only, as a keyring {n: (xwing seed, tag
    key)} in the device's (sealed) keys file;
  * each device has its own delivery key `dbox` (X-Wing), sent in its
    device request; an admin delivers the keyring to it in a
    `coulomb.keyring@1` record sealed to that key (on grant, and to every
    remaining device whenever the box key rotates: revoking a device,
    recovery).

A sealed record (`coulomb.sealed@1`):
    {"type", "suite": 1, "tag": 16 bytes,
     "seal": {"hpke": {"n", "enc", "ct"}},   # K sealed to box key n
     "body": ChaCha20-Poly1305(K, nonce 0, padded cbor(inner), aad),
     "nonce"}
aad and HPKE info bind the identity and the record's nonce (part of its
entity id), so a copy elsewhere doesn't open. Decrypted records never enter
the store or any index: `Box.items()` decrypts on read, so no public rule
(pages, Atom, checkpoints) can see them.
"""

from __future__ import annotations

import os
import struct

from . import chacha, hpke, suites, x25519
from .codec import decode, encode
from .crypto import CryptoError
from .ids import entity_of_key, prefix_range
from .index import tag_prefix

SEALED = "coulomb.sealed@1"
KEYRING = "coulomb.keyring@1"
INNER_MAX = 256 * 1024 - 4096  # leaves room for the envelope within a record
SUITE = 1  # (the suite this module seals with: coulomb.suites)


BOX_PROPOSAL = "coulomb.box-proposal@1"  # a trusted device's next box key, for an admin to adopt (C.K.3)
BOX_BACKUP = "coulomb.box-backup@1"  # a box item: {"pub"} of the box backup key
BACKUP_WID = bytes(16)  # a keyring record sealed to the backup key carries this "wid"


class BoxError(ValueError):
    pass


# --- keys ------------------------------------------------------------------------------


def new_box_key(n: int, prev: dict | None = None) -> tuple[dict, list]:
    """(the authority's `box` entry, the keyring item [n, xwing seed, tag key]).
    prev: the box entry it replaces; its tag key stays listed as "prev" so
    readers keep finding messages under the old pair tags (C.B.7)."""
    xsk, tsk = hpke.xwing_generate(), x25519.generate()
    box = {"n": n, "suite": SUITE, "pub": hpke.xwing_public(xsk), "tag": x25519.public(tsk)}
    if prev is not None:
        box["prev"] = [prev["n"], prev["tag"]]
    return box, [n, xsk, tsk]


def pair_tag(tag_sk: bytes, their_tag_pub: bytes, n_mine: int, n_theirs: int, epoch: int = 0) -> bytes:
    """C.B.4: computable by exactly the two parties (for the box: ourselves)."""
    return tag_from_shared(x25519.shared(tag_sk, their_tag_pub), (n_mine, n_theirs), epoch)


def tag_from_shared(shared: bytes, ns: tuple[int, int], epoch: int) -> bytes:
    """A pair tag from the pair's X25519 secret and box key numbers (for two
    identities, ordered by identity id so both compute the same tag)."""
    return hpke.hkdf(shared, b"coulomb-tag/v1" + struct.pack(">III", ns[0], ns[1], epoch), 16)


# --- sealed to one device's delivery key (dbox) ----------------------------------------
# Each use has its own label; what's sealed is bound to the identity, the device and a
# fresh nonce, so it opens only as what it was sealed as, for that device.

TO_DEVICE = {"keyring": b"coulomb-keyring/v1", "own": b"coulomb-own-keyring/v1",
             "transfer": b"coulomb-dm-transfer/v1", "search": b"coulomb-search/v1", "gap": b"coulomb-dm-gap/v1"}


def seal_to_device(use: str, iid: bytes, wid: bytes, dbox: bytes, value) -> dict:
    """{"enc", "ct", "nonce"}: `value` sealed to device `wid`'s delivery key, for `use`."""
    nonce = os.urandom(16)
    enc, ct = hpke.seal(dbox, encode(value), info=TO_DEVICE[use] + iid + wid + nonce)
    return {"enc": enc, "ct": ct, "nonce": nonce}


def open_on_device(use: str, iid: bytes, wid: bytes, dbox_sk: bytes, sealed: dict):
    """What `seal_to_device` sealed to this device (`wid`, its key `dbox_sk`). Raises if it doesn't open."""
    return decode(hpke.open(dbox_sk, sealed["enc"], sealed["ct"], info=TO_DEVICE[use] + iid + wid + sealed["nonce"]))


def keyring_record(iid: bytes, wid: bytes, dbox: bytes, keyring: list) -> dict:
    """The keyring, sealed to one device's delivery key."""
    return {"type": KEYRING, "wid": wid, "dbox": dbox, "n": max(k[0] for k in keyring),
            **seal_to_device("keyring", iid, wid, dbox, sorted(keyring))}


def open_keyring(iid: bytes, record: dict, dbox_sk: bytes) -> list:
    ring = open_on_device("keyring", iid, record["wid"], dbox_sk, record)
    if not (isinstance(ring, list) and all(isinstance(k, list) and len(k) == 3 for k in ring)):
        raise BoxError("malformed keyring")
    return ring


# --- sealing ---------------------------------------------------------------------------


def _pad(data: bytes) -> bytes:
    size = 256
    while size < len(data) + 4:
        size *= 2
    return struct.pack(">I", len(data)) + data + bytes(size - len(data) - 4)


def _unpad(data: bytes) -> bytes:
    (n,) = struct.unpack(">I", data[:4])
    if n > len(data) - 4:
        raise BoxError("bad padding")
    return data[4:4 + n]


# --- sealed blobs (C.B.3): an image in a message, under its own key ------------------------------
#
# The ciphertext is an ordinary blob of the sender's (content-addressed, published
# with their files, erased when the message is deleted); the key travels only in
# the sealed message. Sizes are padded to coarse steps (at most ~1/16 more), so a
# blob's size says little about what's in it.

BLOB_AAD = b"coulomb-sealed-blob/v1"


def _blob_padded(n: int) -> int:
    step = max(4096, 1 << max(0, n.bit_length() - 5))
    return -(-(n + 4) // step) * step


def seal_blob(data: bytes) -> tuple[bytes, bytes]:
    """(ciphertext, key): `data` padded and sealed under a fresh key."""
    key = os.urandom(chacha.KEY)
    body = struct.pack(">I", len(data)) + bytes(data)
    body += bytes(_blob_padded(len(data)) - len(body))
    return chacha.seal(key, bytes(chacha.NONCE), body, BLOB_AAD), key


def open_blob(ct: bytes, key: bytes) -> bytes:
    """The data a sealed blob holds; raises BoxError if it was altered or the key is wrong."""
    try:
        body = chacha.open(key, bytes(chacha.NONCE), ct, BLOB_AAD)
    except CryptoError:
        raise BoxError("this sealed blob doesn't open with that key") from None
    (n,) = struct.unpack(">I", body[:4])
    if n > len(body) - 4:
        raise BoxError("bad sealed blob")
    return body[4:4 + n]


def _readable(record):
    """Raises BoxError if the record is sealed with a suite this code can't open."""
    try:
        suites.check_open(record.get("suite") if isinstance(record, dict) else None)
    except suites.UnsupportedSuite as e:
        raise BoxError(str(e)) from None


def _sealable(n):
    try:
        suites.check_seal(n)
    except suites.UnsupportedSuite as e:
        raise BoxError(str(e)) from None


def _aad(iid: bytes, nonce: bytes, tag: bytes) -> bytes:
    return b"coulomb-sealed/v1" + bytes([SUITE]) + iid + nonce + tag


def seal_record(iid: bytes, box: dict, tag: bytes, inner: dict) -> dict:
    """A sealed record for `inner` (an ordinary record with a `type`) to the
    box key `box` (the authority's entry)."""
    if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
        raise BoxError("a sealed record holds a record (a map with a 'type')")
    data = encode(inner)
    if len(data) > INNER_MAX:
        raise BoxError("record too large to seal")
    _sealable(box.get("suite"))
    nonce, k = os.urandom(16), os.urandom(32)
    enc, ct = hpke.seal(box["pub"], k, info=b"coulomb-box/v1" + iid + nonce)
    body = chacha.seal(k, bytes(12), _pad(data), _aad(iid, nonce, tag))
    return {"type": SEALED, "suite": SUITE, "tag": tag, "seal": {"hpke": {"n": box["n"], "enc": enc, "ct": ct}},
            "body": body, "nonce": nonce}


def open_record(iid: bytes, record: dict, keyring: dict) -> dict:
    """The inner record; raises BoxError if we can't (not ours, a key we
    don't hold, or altered). keyring: {n: (xwing seed, tag key)}."""
    _readable(record)
    try:
        h = record["seal"]["hpke"]
        key = keyring.get(h["n"])
        if key is None:
            raise BoxError(f"box key {h['n']} isn't on this device")
        k = hpke.open(key[0], h["enc"], h["ct"], info=b"coulomb-box/v1" + iid + record["nonce"])
        inner = decode(_unpad(chacha.open(k, bytes(12), record["body"], _aad(iid, record["nonce"], record["tag"]))))
    except (CryptoError, KeyError, TypeError, ValueError) as e:
        raise BoxError(f"can't open this sealed record: {e}") from None
    if not isinstance(inner, dict):
        raise BoxError("malformed sealed record")
    return inner


# --- the box of a repo -----------------------------------------------------------------


class Box:
    """A repo's personal box: `put`, `edit`, `items`, `delete`. Items are
    (entity id, inner record); decrypted on read, cached in memory only."""

    def __init__(self, repo):
        self.repo = repo
        self._cache: dict[bytes, dict] = {}
        self._listed: tuple | None = None  # (its keys, the change log rev it reflects, {eid: (created, inner)})
        self._tags: dict = {}  # box key -> its self tag

    @property
    def keyring(self) -> dict:
        return self.repo.box_keyring()

    def forget_private(self):
        """(The private tier locked.) What was opened leaves memory."""
        self._cache, self._listed, self._tags = {}, None, {}

    def _current(self):
        box = self.repo.authority.box
        ring = self.keyring
        if box is None or box["n"] not in ring:
            raise BoxError("this device doesn't hold the box key yet (an admin device delivers it)")
        return box, ring[box["n"]]

    def self_tag(self) -> bytes:
        box, (_xsk, tsk) = self._current()
        return pair_tag(tsk, box["tag"], box["n"], box["n"])

    def put(self, inner: dict) -> bytes:
        box, _ = self._current()
        return self.repo.create(seal_record(self.repo.iid, box, self.self_tag(), inner))

    def edit(self, eid: bytes, inner: dict) -> bytes:
        box, _ = self._current()
        return self.repo.edit(eid, seal_record(self.repo.iid, box, self.self_tag(), inner))

    def delete(self, eid: bytes):
        self.repo.delete(eid)

    def items(self, type_: str | None = None) -> list[tuple[bytes, dict]]:
        """Live box records we can open, oldest first (by creation time):
        those under the self tag of each box key we hold."""
        repo = self.repo
        ring = self.keyring
        box = repo.authority.box
        if box is None:
            return []
        # Kept up to date from the store's change log (only the entities that
        # changed since: a box record of ours is an entity of ours under a self
        # tag); listed again in full when the keys change or the log was pruned.
        store, key = repo.store, (tuple(sorted(ring)), box["n"])
        rev = store.change_seq()
        if self._listed is None or self._listed[0] != key or not self._caught_up(self._listed[1], rev, ring):
            self._listed = (key, rev, {eid: (created, inner) for created, eid, inner in self._list(ring)})
        got = sorted(self._listed[2].items(), key=lambda kv: (kv[1][0], kv[0]))
        return [(eid, inner) for eid, (_, inner) in got if type_ is None or inner.get("type") == type_]

    def _caught_up(self, since: int, rev: int, ring: dict) -> bool:
        """Apply the entities changed since `since` to the list; False if
        the log doesn't reach back that far (then it's listed again)."""
        if rev == since:
            return True
        store = self.repo.store
        low = store.q1("SELECT MIN(rev) FROM changes")[0]
        if low is None or low > since + 1:
            return False
        tags = {self._tag(n, tsk) for n, (_xsk, tsk) in ring.items()}
        items = self._listed[2]
        for _, kind, _, eid in store.changes_since(since):
            if kind != "entity" or not isinstance(eid, bytes):
                continue
            e = store.entity(eid)
            if e is None or e.owner != self.repo.iid:
                continue
            got = self._open(e, ring) if e.live and e.type == SEALED and e.record.get("tag") in tags else None
            if got is None:
                items.pop(eid, None)
            else:
                items[eid] = (e.created, got)
        self._listed = (self._listed[0], rev, items)
        return True

    def _tag(self, n, tsk) -> bytes:
        tag = self._tags.get((n, tsk))
        if tag is None:
            tag = self._tags[(n, tsk)] = pair_tag(tsk, x25519.public(tsk), n, n)
        return tag

    def _open(self, e, ring: dict) -> dict | None:
        oid = e.entry["v"]
        inner = self._cache.get(oid)
        if inner is None:
            try:
                inner = open_record(self.repo.iid, e.record, ring)
            except BoxError:
                return None  # altered, or a key this device lacks
            self._cache[oid] = inner
        return inner

    def _list(self, ring: dict) -> list[tuple[int, bytes, dict]]:
        repo, out = self.repo, []
        for n, (_xsk, tsk) in ring.items():
            for k, _ in repo.store.range("time", *prefix_range(tag_prefix(self._tag(n, tsk))), owner=repo.iid):
                e = repo.store.entity(entity_of_key(k))
                if not (e and e.live and e.type == SEALED):
                    continue
                inner = self._open(e, ring)
                if inner is not None:
                    out.append((e.created, e.id, inner))
        return out



# --- the own box (design C.L.7) -----------------------------------------------------------
#
# What only the identity's own devices read, a server's device included (private
# follows, mutes, settings), apart from the box, whose key others use to
# reach the identity (circles, welcomes) and which a hosted server mustn't hold.
# Nobody else encrypts to it, so its keys are symmetric: a keyring of
# [key id (16 bytes), key (32 bytes), made at (ms)], delivered to each device's dbox
# in a `coulomb.keyring@1` record with "box": "own". The newest key seals.

OWN = "own"


def new_own_key(at: int) -> list:
    return [os.urandom(16), os.urandom(32), at]


def own_keyring_record(iid: bytes, wid: bytes, dbox: bytes, ring: list) -> dict:
    return {"type": KEYRING, "box": OWN, "wid": wid, "dbox": dbox, "n": 0,
            **seal_to_device("own", iid, wid, dbox, sorted(ring))}


def open_own_keyring(iid: bytes, record: dict, dbox_sk: bytes) -> list:
    ring = open_on_device("own", iid, record["wid"], dbox_sk, record)
    if not (isinstance(ring, list) and all(isinstance(k, list) and len(k) == 3 and isinstance(k[0], bytes)
                                           and len(k[0]) == 16 and isinstance(k[1], bytes) and len(k[1]) == 32
                                           and isinstance(k[2], int) for k in ring)):
        raise BoxError("malformed keyring")
    return ring


def own_tag(key: bytes) -> bytes:
    return hpke.hkdf(key, b"coulomb-own-box/v1 tag", 16)


def seal_own(iid: bytes, kid: bytes, key: bytes, inner: dict) -> dict:
    if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
        raise BoxError("a sealed record holds a record (a map with a 'type')")
    data = encode(inner)
    if len(data) > INNER_MAX:
        raise BoxError("record too large to seal")
    nonce, tag = os.urandom(16), own_tag(key)
    k = hpke.hkdf(key, b"coulomb-own-box/v1 body" + nonce, 32)
    body = chacha.seal(k, bytes(chacha.NONCE), _pad(data), _aad(iid, nonce, tag))
    return {"type": SEALED, "suite": SUITE, "tag": tag, "seal": {"own": kid}, "body": body, "nonce": nonce}


def open_own(iid: bytes, record: dict, ring: dict) -> dict:
    """The inner record; raises BoxError if we can't. ring: {key id: key}."""
    _readable(record)
    try:
        key = ring.get(record["seal"]["own"])
        if key is None:
            raise BoxError("not a key this device holds")
        k = hpke.hkdf(key, b"coulomb-own-box/v1 body" + record["nonce"], 32)
        inner = decode(_unpad(chacha.open(k, bytes(chacha.NONCE), record["body"],
                                          _aad(iid, record["nonce"], record["tag"]))))
    except (KeyError, TypeError, CryptoError, ValueError) as e:
        raise BoxError(f"can't open: {e}") from None
    if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
        raise BoxError("malformed sealed record")
    return inner


class OwnBox:
    """A repo's own box: `put`, `edit`, `items`, `delete`, as `Box`'s."""

    def __init__(self, repo):
        self.repo = repo
        self._cache: dict[bytes, dict] = {}
        self._listed: tuple | None = None  # (key ids, store change seq, [(eid, inner)])

    def ready(self) -> bool:
        return bool(self.repo.own_keyring())

    def _current(self) -> tuple[bytes, bytes]:
        ring = self.repo.own_keyring()
        if not ring:
            raise BoxError("this device doesn't hold the own box key yet (an admin device delivers it)")
        kid = max(ring, key=lambda i: (ring[i][1], i))
        return kid, ring[kid][0]

    def put(self, inner: dict) -> bytes:
        kid, key = self._current()
        return self.repo.create(seal_own(self.repo.iid, kid, key, inner))

    def edit(self, eid: bytes, inner: dict) -> bytes:
        kid, key = self._current()
        return self.repo.edit(eid, seal_own(self.repo.iid, kid, key, inner))

    def delete(self, eid: bytes):
        self.repo.delete(eid)

    def items(self, type_: str | None = None) -> list[tuple[bytes, dict]]:
        """Live own-box records we can open, oldest first (by creation time)."""
        repo = self.repo
        ring = {i: k for i, (k, _) in repo.own_keyring().items()}
        mark = (tuple(sorted(ring)), repo.store.change_seq())
        if self._listed is None or self._listed[0] != mark:
            got = []
            for key in ring.values():
                for k, _ in repo.store.range("time", *prefix_range(tag_prefix(own_tag(key))), owner=repo.iid):
                    e = repo.store.entity(entity_of_key(k))
                    if not (e and e.live and e.type == SEALED):
                        continue
                    oid = e.entry["v"]
                    inner = self._cache.get(oid)
                    if inner is None:
                        try:
                            inner = self._cache[oid] = open_own(repo.iid, e.record, ring)
                        except BoxError:
                            continue
                    got.append((e.created, e.id, inner))
            self._listed = (mark, [(eid, inner) for _, eid, inner in sorted(got, key=lambda x: (x[0], x[1]))])
        return [(eid, inner) for eid, inner in self._listed[1] if type_ is None or inner.get("type") == type_]
