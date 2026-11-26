"""Content-defined authenticated ordered maps (design §II.7).

A map of byte-string keys to CBOR values is chunked into nodes whose boundaries
depend only on keys, so the same contents always give the same root digest
(history independence), and a range proof is simply the set of nodes visited.

Nodes are passed around as encoded bytes and named by
tagged_hash("tree-node", bytes). Storage is abstracted as two callables:
  put(node_bytes) -> digest      (used when building)
  fetch(digest)   -> node_bytes  (raises MissingNode; used when reading)
Every read path verifies digests, so `fetch` may be untrusted (e.g. HTTP).
"""

from __future__ import annotations

from typing import Callable, Iterable

from .codec import decode, encode
from .crypto import HASH_SHA256, tagged_hash

Q = 32
FORCE_LEVEL = 24
NODE_MAX = 1024 * 1024
SCHEMA = "coulomb.tree@1"


class TreeError(ValueError):
    pass


class MissingNode(TreeError):
    def __init__(self, digest: bytes):
        super().__init__(f"missing tree node {digest.hex()}")
        self.digest = digest


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()

Fetch = Callable[[bytes], bytes]
Put = Callable[[bytes], bytes]


def node_digest(node_bytes: bytes, alg: int = HASH_SHA256) -> bytes:
    return tagged_hash("tree-node", node_bytes, alg)


def boundary(level: int, key: bytes, q: int = Q, alg: int = HASH_SHA256) -> bool:
    h = tagged_hash("tree-boundary", encode([level, key]), alg)
    return int.from_bytes(h[1:9], "big") < (2**64) // q


EMPTY_NODE = encode({"t": "tree", "l": 0, "e": []})
EMPTY_ROOT = node_digest(EMPTY_NODE)


# --- building -----------------------------------------------------------------


def build(entries: Iterable[tuple[bytes, object]], put: Put, q: int = Q) -> bytes:
    """Build a tree from (key, value) pairs in strictly increasing key order."""
    level_entries = []
    prev = None
    for k, v in entries:
        if not isinstance(k, bytes):
            raise TreeError("keys must be bytes")
        if prev is not None and k <= prev:
            raise TreeError("entries must be strictly increasing by key")
        prev = k
        level_entries.append([k, v])
    return _build_from(0, level_entries, put, q)


def _ref(level: int, chunk: list, put: Put) -> list:
    count = len(chunk) if level == 0 else sum(e[2] for e in chunk)
    return [chunk[0][0], put(encode({"t": "tree", "l": level, "e": chunk})), count]


def _build_from(level: int, level_entries: list, put: Put, q: int) -> bytes:
    """Chunk a complete level's entries and build upward to the root."""
    while True:
        chunks, cur = [], []
        for e in level_entries:
            cur.append(e)
            if level < FORCE_LEVEL and boundary(level, e[0], q):
                chunks.append(cur)
                cur = []
        if cur or not chunks:
            chunks.append(cur)
        if len(chunks) == 1:
            return put(encode({"t": "tree", "l": level, "e": chunks[0]}))
        level_entries = [_ref(level, c, put) for c in chunks]
        level += 1


def update(root: bytes, changes: dict, fetch: Fetch, put: Put, q: int = Q) -> bytes:
    """Apply {key: new_value | MISSING} to the tree at `root`, returning the
    root that `build` would produce for the resulting entries.

    Work is proportional to the inner levels (≈ n/q node refs, all small) plus
    the leaves that actually change: boundaries depend only on keys, so each
    level is re-chunked only from the first affected node until a chunk closes
    at a boundary that the old chunking also had.
    """
    if not changes:
        return root
    top = load(fetch, root)
    if top["l"] >= FORCE_LEVEL - 1 or (top["l"] == 0 and not top["e"]):
        return _rebuild(root, changes, fetch, put, q)
    # node refs per level: levels[L] = [[first_key, digest, count], ...] in key order
    levels = {top["l"]: [[top["e"][0][0], root, None]]}
    for lvl in range(top["l"], 0, -1):
        refs = []
        for _fk, d, _c in levels[lvl]:
            refs.extend(load(fetch, d)["e"])
        levels[lvl - 1] = refs
    ch = dict(changes)
    level = 0
    while True:
        refs = levels[level]
        out, removed, added = _rechunk(level, refs, ch, fetch, put, q)
        if level == 0 and not out:
            return put(EMPTY_NODE)
        if len(out) == 1:
            return out[0][1]
        if level == top["l"]:
            return _build_from(level + 1, out, put, q)
        ch = {r[0]: MISSING for r in removed}
        for r in added:
            ch[r[0]] = r
        old_by_fk = {r[0]: r for r in removed}
        ch = {k: v for k, v in ch.items() if v is MISSING or old_by_fk.get(k) != v}
        if not ch:
            return root
        level += 1


def _rechunk(level, refs, ch, fetch, put, q):
    """Re-chunk the affected regions of one level. Returns (new refs for the
    level, removed old refs, added new refs)."""
    from bisect import bisect_right

    fks = [r[0] for r in refs]
    affected = sorted({max(0, bisect_right(fks, k) - 1) for k in ch})
    out, removed, added = [], [], []
    pos = ai = 0
    while ai < len(affected):
        start = affected[ai]
        out.extend(refs[pos:start])
        j, cur, chunks = start, [], []
        while True:
            lo = fks[j] if j > 0 else None
            hi = fks[j + 1] if j + 1 < len(refs) else None
            merged = {e[0]: e for e in load(fetch, refs[j][1])["e"]}
            for k, v in ch.items():
                if (lo is None or k >= lo) and (hi is None or k < hi):
                    if v is MISSING:
                        merged.pop(k, None)
                    else:
                        merged[k] = [k, v] if level == 0 else v
            for k in sorted(merged):
                cur.append(merged[k])
                if boundary(level, k, q):
                    chunks.append(cur)
                    cur = []
            removed.append(refs[j])
            j += 1
            while ai < len(affected) and affected[ai] < j:
                ai += 1
            if j >= len(refs):
                break
            if not cur and not (ai < len(affected) and affected[ai] == j):
                break
        if cur:
            chunks.append(cur)
        new = [_ref(level, c, put) for c in chunks]
        added.extend(new)
        out.extend(new)
        pos = j
    out.extend(refs[pos:])
    return out, removed, added


def _rebuild(root, changes, fetch, put, q):
    entries = dict(walk(root, fetch))
    for k, v in changes.items():
        if v is MISSING:
            entries.pop(k, None)
        else:
            entries[k] = v
    return build(sorted(entries.items()), put, q)


# --- reading / verifying -------------------------------------------------------


def load(fetch: Fetch, digest: bytes) -> dict:
    data = fetch(digest)
    if data is None:
        raise MissingNode(digest)
    if len(data) > NODE_MAX:
        raise TreeError("node too large")
    if node_digest(data, digest[0]) != digest:
        raise TreeError("node digest mismatch")
    node = decode(data, NODE_MAX)
    if not isinstance(node, dict) or set(node) != {"t", "l", "e"} or node["t"] != "tree":
        raise TreeError("malformed node")
    if not isinstance(node["l"], int) or not 0 <= node["l"] <= FORCE_LEVEL or not isinstance(node["e"], list):
        raise TreeError("malformed node")
    return node


def _intersects(a, b, lo, hi) -> bool:
    # [a, b) ∩ [lo, hi) nonempty; None = unbounded
    return (hi is None or a < hi) and (b is None or lo is None or b > lo)


def walk(root: bytes, fetch: Fetch, lo: bytes | None = None, hi: bytes | None = None, visited: set | None = None):
    """Verified range read: all (key, value) with lo <= key < hi, complete with
    respect to the signed root. Records visited node digests (the proof)."""
    out: list = []

    def rec(d, level, lower, upper, first, is_root):
        node = load(fetch, d)
        if visited is not None:
            visited.add(d)
        es = node["e"]
        if level is not None and node["l"] != level:
            raise TreeError("node at wrong level")
        if not es:
            if is_root and node["l"] == 0:
                return 0
            raise TreeError("empty non-root node")
        prev = None
        for e in es:
            if not isinstance(e, list) or len(e) != (2 if node["l"] == 0 else 3) or not isinstance(e[0], bytes):
                raise TreeError("malformed node entry")
            if prev is not None and e[0] <= prev:
                raise TreeError("node keys not strictly increasing")
            prev = e[0]
        if first is not None and es[0][0] != first:
            raise TreeError("child first key mismatch")
        if (lower is not None and es[0][0] < lower) or (upper is not None and es[-1][0] >= upper):
            raise TreeError("node keys outside parent bounds")
        if node["l"] == 0:
            for k, v in es:
                if (lo is None or k >= lo) and (hi is None or k < hi):
                    out.append((k, v))
            return len(es)
        total = 0
        for i, (fk, child, count) in enumerate(es):
            if not isinstance(count, int) or count < 1:
                raise TreeError("bad child count")
            total += count
            cu = es[i + 1][0] if i + 1 < len(es) else upper
            if _intersects(fk, cu, lo, hi):
                got = rec(child, node["l"] - 1, fk, cu, fk, False)
                if got != count:
                    raise TreeError("child count mismatch")
        return total

    rec(root, None, None, None, None, True)
    return out


def get(root: bytes, key: bytes, fetch: Fetch, visited: set | None = None):
    """Verified point lookup; returns MISSING for verified absence."""
    r = walk(root, fetch, key, key + b"\x00", visited)
    for k, v in r:
        if k == key:
            return v
    return MISSING


def count(root: bytes, fetch: Fetch) -> int:
    node = load(fetch, root)
    return len(node["e"]) if node["l"] == 0 else sum(e[2] for e in node["e"])


def all_nodes(root: bytes, fetch: Fetch) -> set:
    """Every node digest reachable from root (for publishing / packs)."""
    seen = set()
    stack = [root]
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen.add(d)
        node = load(fetch, d)
        if node["l"] > 0:
            stack.extend(e[1] for e in node["e"])
    return seen


def diff(old_root: bytes | None, new_root: bytes, fetch: Fetch, lo=None, hi=None) -> dict:
    """{key: (old_value|MISSING, new_value|MISSING)} for keys in [lo, hi) that
    differ. `fetch` should consult a local cache before the network so that only
    changed nodes are transferred."""
    old = dict(walk(old_root, fetch, lo, hi)) if old_root else {}
    new = dict(walk(new_root, fetch, lo, hi))
    changes = {}
    for k in old.keys() | new.keys():
        a, b = old.get(k, MISSING), new.get(k, MISSING)
        if a is MISSING or b is MISSING or encode(a) != encode(b):
            changes[k] = (a, b)
    return changes


def audit(root: bytes, fetch: Fetch, q: int = Q) -> bool:
    """Full canonicality check: rebuilding from the entries reproduces the root."""
    entries = walk(root, fetch)
    store: dict = {}

    def put(b):
        d = node_digest(b)
        store[d] = b
        return d

    return build(entries, put, q) == root


class MemoryNodes:
    """Dict-backed node store: .put / .fetch."""

    def __init__(self):
        self.nodes: dict[bytes, bytes] = {}

    def put(self, b: bytes) -> bytes:
        d = node_digest(b)
        self.nodes[d] = b
        return d

    def fetch(self, d: bytes) -> bytes:
        try:
            return self.nodes[d]
        except KeyError:
            raise MissingNode(d) from None
