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

from . import chacha, hpke, x25519
from .codec import decode, encode
from .crypto import CryptoError
from .ids import entity_of_key, prefix_range
from .index import tag_prefix

SEALED = "coulomb.sealed@1"
KEYRING = "coulomb.keyring@1"
INNER_MAX = 256 * 1024 - 4096  # leaves room for the envelope within a record
SUITE = 1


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


def keyring_record(iid: bytes, wid: bytes, dbox: bytes, keyring: list) -> dict:
    """The keyring, sealed to one device's delivery key."""
    nonce = os.urandom(16)
    enc, ct = hpke.seal(dbox, encode(sorted(keyring)), info=b"coulomb-keyring/v1" + iid + wid + nonce)
    return {"type": KEYRING, "wid": wid, "dbox": dbox, "n": max(k[0] for k in keyring), "enc": enc, "ct": ct,
            "nonce": nonce}


def open_keyring(iid: bytes, record: dict, dbox_sk: bytes) -> list:
    pt = hpke.open(dbox_sk, record["enc"], record["ct"],
                   info=b"coulomb-keyring/v1" + iid + record["wid"] + record["nonce"])
    ring = decode(pt)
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
    nonce, k = os.urandom(16), os.urandom(32)
    enc, ct = hpke.seal(box["pub"], k, info=b"coulomb-box/v1" + iid + nonce)
    body = chacha.seal(k, bytes(12), _pad(data), _aad(iid, nonce, tag))
    return {"type": SEALED, "suite": SUITE, "tag": tag, "seal": {"hpke": {"n": box["n"], "enc": enc, "ct": ct}},
            "body": body, "nonce": nonce}


def open_record(iid: bytes, record: dict, keyring: dict) -> dict:
    """The inner record; raises BoxError if we can't (not ours, a key we
    don't hold, or altered). keyring: {n: (xwing seed, tag key)}."""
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

    @property
    def keyring(self) -> dict:
        return self.repo.box_keyring()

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
        repo, out = self.repo, []
        ring = self.keyring
        box = repo.authority.box
        if box is None:
            return []
        for n, (_xsk, tsk) in ring.items():
            tag = pair_tag(tsk, x25519.public(tsk), n, n)
            for k, _ in repo.store.range("time", *prefix_range(tag_prefix(tag)), owner=repo.iid):
                e = repo.store.entity(entity_of_key(k))
                if not (e and e.live and e.type == SEALED):
                    continue
                oid = e.entry["v"]
                inner = self._cache.get(oid)
                if inner is None:
                    try:
                        inner = open_record(repo.iid, e.record, ring)
                    except BoxError:
                        continue  # altered, or a key this device lacks
                    self._cache[oid] = inner
                if type_ is None or inner.get("type") == type_:
                    out.append((e.created, e.id, inner))
        return [(eid, inner) for _, eid, inner in sorted(out, key=lambda x: (x[0], x[1]))]
