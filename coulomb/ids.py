"""Identity/object IDs, text forms, and the ordered tuple key encoding (design §II.4, §II.8)."""

from __future__ import annotations

import base64
import struct

from .codec import _head, encode
from .crypto import HASH_LEN, check_digest, hasher

KINDS = ("op", "record", "blob")


class IdError(ValueError):
    pass


# --- object IDs -------------------------------------------------------------


def object_id(owner: bytes, kind: str, payload: bytes) -> bytes:
    """ObjectId = owner || tagged_hash("object", cbor([owner, kind, payload])).

    The CBOR array has a fixed prefix before the payload bytes, so this hashes
    in one streaming pass without copying large blobs.
    """
    alg = check_digest(owner)
    if kind not in KINDS:
        raise IdError(f"unknown object kind {kind!r}")
    payload = bytes(payload)
    prefix = encode([owner, kind, b""])[:-1]  # everything except the empty bstr header
    h = hasher("object", alg)
    h.update(prefix)
    h.update(_head(2, len(payload)))
    h.update(payload)
    return owner + bytes([alg]) + h.digest()


def record_id(owner: bytes, record: dict) -> bytes:
    return object_id(owner, "record", encode(record))


def split_oid(oid: bytes) -> tuple[bytes, bytes]:
    """ObjectId -> (owner IdentityId, object digest)."""
    if not isinstance(oid, bytes) or len(oid) < 2:
        raise IdError("malformed object id")
    n = HASH_LEN.get(oid[0])
    if n is None:
        raise IdError("unsupported owner hash algorithm")
    owner, digest = oid[: n + 1], oid[n + 1 :]
    check_digest(digest)
    return owner, digest


def owner_of(oid: bytes) -> bytes:
    return split_oid(oid)[0]


def is_oid(v) -> bool:
    try:
        split_oid(v)
        return True
    except (IdError, ValueError):
        return False


# --- text forms -------------------------------------------------------------


def b32(b: bytes) -> str:
    return base64.b32encode(b).decode("ascii").rstrip("=").lower()


def unb32(s: str) -> bytes:
    s = s.upper()
    try:
        return base64.b32decode(s + "=" * (-len(s) % 8))
    except Exception as e:  # binascii.Error
        raise IdError(f"bad base32: {s!r}") from e


def identity_text(iid: bytes) -> str:
    return "c1i" + b32(iid)


def object_text(oid: bytes) -> str:
    owner, digest = split_oid(oid)
    return "c1o" + b32(owner) + "." + b32(digest)


def parse_identity(s: str) -> bytes:
    if not s.startswith("c1i"):
        raise IdError("identity text must start with c1i")
    iid = unb32(s[3:])
    check_digest(iid)
    return iid


def parse_object(s: str) -> bytes:
    if not s.startswith("c1o") or "." not in s:
        raise IdError("object text must look like c1o<owner>.<digest>")
    o, d = s[3:].split(".", 1)
    oid = unb32(o) + unb32(d)
    split_oid(oid)
    return oid


def parse_any(s: str) -> bytes:
    return parse_object(s) if s.startswith("c1o") else parse_identity(s)


# --- ordered tuple keys ("ckey") --------------------------------------------

T_UINT, T_BYTES, T_TEXT = 0x10, 0x20, 0x30


def _esc(b: bytes) -> bytes:
    return b.replace(b"\x00", b"\x00\xff") + b"\x00"


def ckey(*elements) -> bytes:
    """Order-preserving tuple encoding: bytewise order of keys == tuple order
    (with uint < bytes < text when types differ)."""
    out = bytearray()
    for e in elements:
        if isinstance(e, bool):
            raise IdError("bool not allowed in keys")
        if isinstance(e, int):
            if not 0 <= e < 2**64:
                raise IdError("key integers must be uint64")
            out.append(T_UINT)
            out += struct.pack(">Q", e)
        elif isinstance(e, (bytes, bytearray)):
            out.append(T_BYTES)
            out += _esc(bytes(e))
        elif isinstance(e, str):
            out.append(T_TEXT)
            out += _esc(e.encode("utf-8"))
        else:
            raise IdError(f"unsupported key element {type(e).__name__}")
    return bytes(out)


def unckey(key: bytes) -> tuple:
    out = []
    i, n = 0, len(key)
    while i < n:
        t = key[i]
        i += 1
        if t == T_UINT:
            if i + 8 > n:
                raise IdError("truncated key")
            out.append(struct.unpack(">Q", key[i : i + 8])[0])
            i += 8
        elif t in (T_BYTES, T_TEXT):
            buf = bytearray()
            while True:
                if i >= n:
                    raise IdError("unterminated key element")
                c = key[i]
                if c == 0:
                    if i + 1 < n and key[i + 1] == 0xFF:
                        buf.append(0)
                        i += 2
                        continue
                    i += 1
                    break
                buf.append(c)
                i += 1
            out.append(bytes(buf) if t == T_BYTES else buf.decode("utf-8"))
        else:
            raise IdError(f"bad key element tag {t:#x}")
    return tuple(out)


def oid_elems(oid: bytes) -> tuple[bytes, bytes]:
    """ObjectIds appear in keys as two elements (owner, digest) so that an owner
    is a usable key prefix."""
    return split_oid(oid)


def entity_key(oid: bytes) -> bytes:
    """Archive key for an entity; every index key ends with these elements."""
    return ckey(*split_oid(oid))


def entity_of_key(key: bytes) -> bytes:
    """Recover the entity ObjectId from any index key (its last two elements)."""
    t = unckey(key)
    if len(t) < 2 or not isinstance(t[-1], bytes) or not isinstance(t[-2], bytes):
        raise IdError("index key does not end in an entity id")
    oid = t[-2] + t[-1]
    split_oid(oid)
    return oid


def prefix_range(prefix: bytes) -> tuple[bytes, bytes]:
    """[lo, hi) covering every key that starts with `prefix` (a whole number of
    ckey elements). 0xff never begins an element, so prefix+0xff bounds them."""
    return prefix, prefix + b"\xff"


def embed_ids(emb) -> list[bytes]:
    """Every object an embed uses: its blob ("id"), a large file's other
    chunks ("chunks", in order, the first being "id"), and its smaller
    versions ("variants": thumbnails a device made), C.X.13."""
    if not isinstance(emb, dict):
        return []
    out = [emb.get("id")]
    out += emb.get("chunks") or [] if isinstance(emb.get("chunks"), list) else []
    out += [v.get("id") for v in emb.get("variants") or [] if isinstance(v, dict)] \
        if isinstance(emb.get("variants"), list) else []
    return list(dict.fromkeys(o for o in out if isinstance(o, bytes)))


def record_objects(record) -> list[bytes]:
    """Every object a record's embeds use (`embed_ids`)."""
    embs = record.get("embeds") if isinstance(record, dict) else None
    return list(dict.fromkeys(o for e in (embs if isinstance(embs, list) else []) for o in embed_ids(e)))
