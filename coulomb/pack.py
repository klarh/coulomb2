"""Packs and catalogs (design §7 "Deltas and packs are ordinary derivations", §II.11).

A pack bundles many small immutable artifacts into one fetch. It carries no
authority: every item self-verifies (nodes by digest, commits by signature
under the verified authority, objects by recomputing their ID), so a bad or
stale pack can only waste bandwidth; readers fall back to individual files.

Kinds of packs a publisher maintains:
  * commit-range packs: commits [from, to] of one writer, in aligned blocks of
    COMMIT_BLOCK so a full block's pack never changes (history catch-up);
  * view snapshot: every node reachable from a checkpoint's roots plus the live
    records (cold-start mirrors);
  * view delta: nodes and live records new since an earlier checkpoint.
Snapshot + chain of deltas is kept short: a new snapshot is cut when deltas
exceed half the snapshot's size, or when erasure removed content a retained
pack contains (packs are never mutated: they are replaced and deleted).
"""

from __future__ import annotations

import zlib

from .codec import decode, encode
from .crypto import tagged_hash
from .ids import b32

PACK_MAX = 64 * 1024 * 1024
COMMIT_BLOCK = 64
ITEM_KINDS = ("node", "commit", "record", "blob", "checkpoint", "envelope")


class PackError(ValueError):
    pass


def make_pack(items: list[tuple[str, bytes]]) -> tuple[bytes, bytes]:
    """-> (digest, pack bytes). Items are sorted for determinism; the pack is
    zlib-compressed (items are many small, similar objects: their shared
    structure compresses well together, never alone)."""
    for k, _ in items:
        if k not in ITEM_KINDS:
            raise PackError(f"bad item kind {k}")
    data = zlib.compress(encode({"t": "coulomb.pack", "items": sorted([k, b] for k, b in items)}), 9)
    return tagged_hash("pack", data), data


def open_pack(data: bytes, digest: bytes | None = None) -> list[tuple[str, bytes]]:
    if len(data) > PACK_MAX:
        raise PackError("pack too large")
    if digest is not None and tagged_hash("pack", data, digest[0]) != digest:
        raise PackError("pack digest mismatch")
    z = zlib.decompressobj()
    try:
        raw = z.decompress(data, PACK_MAX + 1)
    except zlib.error as e:
        raise PackError("malformed pack") from e
    if len(raw) > PACK_MAX or z.unconsumed_tail or not z.eof:
        raise PackError("malformed pack")
    p = decode(raw, PACK_MAX)
    if not isinstance(p, dict) or p.get("t") != "coulomb.pack" or not isinstance(p.get("items"), list):
        raise PackError("malformed pack")
    out = []
    for it in p["items"]:
        if not (isinstance(it, list) and len(it) == 2 and it[0] in ITEM_KINDS and isinstance(it[1], bytes)):
            raise PackError("malformed pack item")
        out.append((it[0], it[1]))
    return out


def pack_path(digest: bytes) -> str:
    return f"coulomb/p/{b32(digest)}.cbor"


CATALOG = "coulomb/p/catalog.cbor"


def make_catalog(entries: list[dict]) -> bytes:
    """entries: {"d", "size", and either "writer","from","to" (commit range) or
    "view","kind" ("snapshot"|"delta"),"base" (delta base seq or None),"seq"}."""
    return encode({"t": "coulomb.catalog", "packs": sorted(entries, key=encode)})


def read_catalog(data: bytes | None) -> list[dict]:
    if data is None:
        return []
    try:
        c = decode(data, 4 * 1024 * 1024)
        if isinstance(c, dict) and c.get("t") == "coulomb.catalog" and isinstance(c.get("packs"), list):
            return [e for e in c["packs"] if isinstance(e, dict) and isinstance(e.get("d"), bytes)]
    except ValueError:
        pass
    return []  # a broken catalog is just a missing hint


def view_chain(catalog: list[dict], view: str, have_seq: int | None, want_seq: int) -> list[dict] | None:
    """Packs to go from `have_seq` (None = nothing) to `want_seq`: either a
    delta chain from have_seq, or a snapshot plus deltas. None if impossible."""
    deltas = {e["base"]: e for e in catalog if e.get("view") == view and e.get("kind") == "delta"}
    snaps = [e for e in catalog if e.get("view") == view and e.get("kind") == "snapshot" and e["seq"] <= want_seq]

    def chain_from(seq):
        out = []
        while seq != want_seq:
            e = deltas.get(seq)
            if e is None or e["seq"] > want_seq:
                return None
            out.append(e)
            seq = e["seq"]
        return out

    if have_seq is not None:
        c = chain_from(have_seq)
        if c is not None:
            return c
    for s in sorted(snaps, key=lambda e: -e["seq"]):
        c = chain_from(s["seq"])
        if c is not None:
            return [s, *c]
    return None
