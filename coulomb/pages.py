"""Locally stable pagination (design §9).

Page boundaries are content-defined: a page ends after any key whose hash
falls under a threshold (the same idea as tree chunking). Inserting or removing
an item only changes the page containing it (or splits/merges it with a
neighbor). Historical pages never shift, as long as pages are named by their
anchor (first key) rather than by ordinal position.
"""

from __future__ import annotations

import hashlib

from .ids import b32


def is_boundary(key: bytes, target: int) -> bool:
    h = hashlib.sha256(b"coulomb/v1\x00page-boundary\x00" + key).digest()
    return int.from_bytes(h[:8], "big") < (2**64) // target


def mark_level(key: bytes) -> int:
    """Leading zero bits of the key's boundary hash: is_boundary(key, 2**j)
    iff mark_level(key) >= j. Stored with index keys so boundaries can be
    ranged over directly (pages of any power-of-two target, O(pages))."""
    h = int.from_bytes(hashlib.sha256(b"coulomb/v1\x00page-boundary\x00" + key).digest()[:8], "big")
    return 64 - h.bit_length()


def paginate(keys: list[bytes], target: int = 20, min_size: int | None = None,
             max_size: int | None = None) -> list[list[bytes]]:
    """Split sorted keys into content-defined pages (~target items each).

    Pure boundaries give geometric page sizes (target 20: p5≈2, p95≈58).
    max_size (default 3*target) cuts long runs; cuts re-synchronize at the very
    next natural boundary, so an insert still changes only the page around it.
    min_size (default 1 = off) ignores boundaries until a page has that many
    items: target 20, min 5 gives sizes ≈7..60 instead of ≈2..60, but an insert
    can then occasionally ripple into neighboring pages (M5 measurement: 1.26
    pages changed per insert on average, versus 1.08)."""
    min_size = min_size or 1
    max_size = max_size or 3 * target
    pages, cur = [], []
    for k in keys:
        cur.append(k)
        if (is_boundary(k, target) and len(cur) >= min_size) or len(cur) >= max_size:
            pages.append(cur)
            cur = []
    if cur:
        pages.append(cur)
    return pages


def page_name(anchor: bytes) -> str:
    """Stable short name for a page from its first key."""
    return b32(hashlib.sha256(anchor).digest())[:16]


def page_bounds(pages: list[list[bytes]], upper: bytes | None = None) -> list[tuple[str, bytes, bytes | None]]:
    """[(name, lo, hi)] half-open bounds for each page; the last page is open-ended
    (hi = upper), so new items at the end land there."""
    out = []
    for i, p in enumerate(pages):
        hi = pages[i + 1][0] if i + 1 < len(pages) else upper
        out.append((page_name(p[0]), p[0], hi))
    return out
