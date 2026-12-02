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


def encode_node(level: int, entries: list) -> bytes:
    """A node's bytes: [level, entries], each key front-coded against the one
    before it ([shared prefix length, rest, value] in a leaf; [..., child,
    count] above). Sorted keys in one node share long prefixes (a type and
    the high bytes of a time; an owner), stored once instead of per entry."""
    out, prev = [], b""
    for e in entries:
        k = e[0]
        n = _shared(prev, k)
        out.append([n, k[n:], *e[1:]])
        prev = k
    return encode([level, out])


def _shared(a: bytes, b: bytes) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def decode_node(data: bytes) -> dict:
    """{"l": level, "e": [[key, value] | [key, child, count]]}; rejects any
    encoding but the canonical one (longest shared prefix, increasing keys)."""
    try:
        raw = decode(data, NODE_MAX)
    except ValueError as e:
        raise TreeError("malformed node") from e
    if not (isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], int) and not isinstance(raw[0], bool)
            and 0 <= raw[0] <= FORCE_LEVEL and isinstance(raw[1], list)):
        raise TreeError("malformed node")
    level, es, prev = raw[0], [], None
    width = 3 if level == 0 else 4
    for x in raw[1]:
        if not (isinstance(x, list) and len(x) == width and isinstance(x[0], int) and not isinstance(x[0], bool)
                and isinstance(x[1], bytes)):
            raise TreeError("malformed node entry")
        n, rest = x[0], x[1]
        base = prev or b""
        if not 0 <= n <= len(base) or (prev is None and n) or (rest and n < len(base) and base[n] == rest[0]):
            raise TreeError("non-canonical node key")
        k = base[:n] + rest
        if prev is not None and k <= prev:
            raise TreeError("node keys out of order")
        es.append([k, *x[2:]])
        prev = k
    return {"l": level, "e": es}


EMPTY_NODE = encode_node(0, [])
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
    return [chunk[0][0], put(encode_node(level, chunk)), count]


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
            return put(encode_node(level, chunks[0]))
        level_entries = [_ref(level, c, put) for c in chunks]
        level += 1


def update(root: bytes, changes: dict, fetch: Fetch, put: Put, q: int = Q) -> bytes:
    """Apply {key: new_value | MISSING} to the tree at `root`, returning the
    root that `build` would produce for the resulting entries.

    Path-local: only nodes on the paths to changed keys are loaded (plus a
    right neighbor when a chunk no longer closes at its old end). Boundaries
    depend only on keys, so each level is re-chunked from the first affected
    node until a chunk closes at a boundary the old chunking also had, and the
    resulting removed/added child refs become the changes for the level above.
    Cost: O(changes × depth) node loads, independent of tree size.
    """
    if not changes:
        return root
    nav = _Nav(root, fetch)
    top = nav.top
    if top["l"] >= FORCE_LEVEL - 1 or (top["l"] == 0 and not top["e"]):
        return _rebuild(root, changes, fetch, put, q)
    ch = dict(changes)
    level = 0
    while True:
        removed, added = _rechunk(nav, level, ch, put, q)
        if level == top["l"]:
            # the top level is the root node alone, so `added` is the whole new level
            if not added:
                return put(EMPTY_NODE)
            new_root = added[0][1] if len(added) == 1 else _build_from(level + 1, added, put, q)
            while True:  # a root with a single child is not canonical: descend
                node = load(fetch, new_root)
                if node["l"] == 0 or len(node["e"]) != 1:
                    return new_root
                new_root = node["e"][0][1]
        old_by_fk = {r[0]: r for r in removed}
        up = {r[0]: MISSING for r in removed}
        for r in added:
            up[r[0]] = r
        ch = {k: v for k, v in up.items() if v is MISSING or old_by_fk.get(k) != v}
        if not ch:
            return root  # nothing above changes
        level += 1


class _Nav:
    """Lazy, cached navigation of an existing tree by level and key."""

    def __init__(self, root: bytes, fetch: Fetch):
        self.root, self.fetch, self.cache = root, fetch, {}
        self.top = self.load(root)

    def load(self, d: bytes) -> dict:
        n = self.cache.get(d)
        if n is None:
            n = self.cache[d] = load(self.fetch, d)
        return n

    def _path(self, level: int, key: bytes):
        """Parents (node, chosen index) from the root down to `level`'s node containing key."""
        from bisect import bisect_right

        node, stack = self.top, []
        while node["l"] > level:
            es = node["e"]
            i = max(0, bisect_right([e[0] for e in es], key) - 1)
            stack.append((node, i))
            node = self.load(es[i][1])
        return stack

    def ref_at(self, level: int, key: bytes) -> list:
        """Ref [first_key, digest, count] of the node at `level` holding `key`
        (the first node, for keys below every existing key)."""
        stack = self._path(level, key)
        if not stack:
            return [self.top["e"][0][0] if self.top["e"] else b"", self.root, None]
        node, i = stack[-1]
        return node["e"][i]

    def next_ref(self, level: int, ref: list) -> list | None:
        stack = self._path(level, ref[0])
        while stack:
            node, i = stack.pop()
            if i + 1 < len(node["e"]):
                r = node["e"][i + 1]
                child = self.load(r[1])
                while child["l"] > level:
                    r = child["e"][0]
                    child = self.load(r[1])
                return r
        return None


def _rechunk(nav: _Nav, level: int, ch: dict, put, q):
    """Re-chunk the affected nodes of one level. Returns (removed old refs,
    added new refs)."""
    owner = {k: nav.ref_at(level, k)[0] for k in ch}
    starts: dict[bytes, list] = {}
    for k in ch:
        r = nav.ref_at(level, k)
        starts[r[0]] = r
    removed, added, done = [], [], set()
    for fk in sorted(starts):
        if fk in done:
            continue
        ref, cur, chunks = starts[fk], [], []
        while True:
            done.add(ref[0])
            merged = {e[0]: e for e in nav.load(ref[1])["e"]}
            for k, v in ch.items():
                if owner[k] == ref[0]:
                    if v is MISSING:
                        merged.pop(k, None)
                    else:
                        merged[k] = [k, v] if level == 0 else v
            for k in sorted(merged):
                cur.append(merged[k])
                if level < FORCE_LEVEL and boundary(level, k, q):
                    chunks.append(cur)
                    cur = []
            removed.append(ref)
            nxt = nav.next_ref(level, ref) if ref[1] != nav.root else None
            if nxt is None or (not cur and nxt[0] not in starts):
                break
            ref = nxt  # spill into (or continue with an affected) right neighbor
        if cur:
            chunks.append(cur)
        added.extend(_ref(level, c, put) for c in chunks)
    return removed, added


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
    return decode_node(data)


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


def iter_range(root: bytes, fetch: Fetch, lo: bytes | None = None, hi: bytes | None = None,
               reverse: bool = False):
    """Lazily yield (key, value) with lo <= key < hi in key order (descending
    if reverse), loading only the nodes on the way: a caller that stops after
    n entries costs O(depth + n / fanout) node loads. Entries are authentic
    (content-addressed path from the root); consuming the whole range is as
    complete as `walk`."""

    def rec(d, level):
        node = load(fetch, d)
        if level is not None and node["l"] != level:
            raise TreeError("node at wrong level")
        es = node["e"]
        if node["l"] == 0:
            items = [(k, v) for k, v in es if (lo is None or k >= lo) and (hi is None or k < hi)]
            yield from (reversed(items) if reverse else items)
            return
        kids = []
        for i, (fk, child, _count) in enumerate(es):
            cu = es[i + 1][0] if i + 1 < len(es) else None
            if _intersects(fk, cu, lo, hi):
                kids.append(child)
        for child in (reversed(kids) if reverse else kids):
            yield from rec(child, node["l"] - 1)

    yield from rec(root, None)


def count_range(root: bytes, fetch: Fetch, lo: bytes | None = None, hi: bytes | None = None) -> int:
    """Number of keys in [lo, hi), from the nodes' child counts: loads only the
    two boundary paths, O(depth * fanout) -- not the entries in between."""

    def rec(d, lower, upper):
        node = load(fetch, d)
        es = node["e"]
        if node["l"] == 0:
            return sum(1 for k, _ in es if (lo is None or k >= lo) and (hi is None or k < hi))
        n = 0
        for i, (fk, child, c) in enumerate(es):
            cu = es[i + 1][0] if i + 1 < len(es) else upper
            if not _intersects(fk, cu, lo, hi):
                continue
            if (lo is None or fk >= lo) and (hi is None or (cu is not None and cu <= hi)):
                n += c  # wholly inside
            else:
                n += rec(child, fk, cu)
        return n

    return rec(root, None, None)


def walk_held(root: bytes, fetch: Fetch) -> list:
    """Entries under `root` in the nodes we hold (a partial clone): subtrees
    whose nodes are missing are skipped. Every entry returned is authentic
    (content-addressed path from the root), but the result is not complete."""
    out: list = []
    stack = [root]
    while stack:
        try:
            node = load(fetch, stack.pop())
        except MissingNode:
            continue
        if node["l"] == 0:
            out.extend((k, v) for k, v in node["e"])
        else:
            stack.extend(e[1] for e in node["e"])
    return sorted(out)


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
    differ, loading only nodes that differ: both trees are expanded level by
    level, and a node present on both sides at the same level holds exactly
    the same entries (content-defined chunking), so the pair is skipped.
    `fetch` should consult a local cache before the network."""
    if old_root == new_root:
        return {}
    la, ar = _frontier(old_root, fetch) if old_root is not None else (0, [])
    lb, br = _frontier(new_root, fetch)
    while True:
        if la == lb:
            common = {r[1] for r in ar} & {r[1] for r in br}
            ar = [r for r in ar if r[1] not in common and _intersects(r[0], r[2], lo, hi)]
            br = [r for r in br if r[1] not in common and _intersects(r[0], r[2], lo, hi)]
            if la == 0:
                break
            ar, br, la, lb = _children(ar, fetch), _children(br, fetch), la - 1, lb - 1
        elif la > lb:
            ar, la = [r for r in _children(ar, fetch) if _intersects(r[0], r[2], lo, hi)], la - 1
        else:
            br, lb = [r for r in _children(br, fetch) if _intersects(r[0], r[2], lo, hi)], lb - 1
    old = {k: v for r in ar for k, v in load(fetch, r[1])["e"] if (lo is None or k >= lo) and (hi is None or k < hi)}
    new = {k: v for r in br for k, v in load(fetch, r[1])["e"] if (lo is None or k >= lo) and (hi is None or k < hi)}
    changes = {}
    for k in old.keys() | new.keys():
        x, y = old.get(k, MISSING), new.get(k, MISSING)
        if x is MISSING or y is MISSING or encode(x) != encode(y):
            changes[k] = (x, y)
    return changes


def _frontier(root: bytes, fetch: Fetch):
    """(level, [(first_key, digest, upper_bound)]) for a root."""
    node = load(fetch, root)
    return node["l"], [(node["e"][0][0] if node["e"] else b"", root, None)]


def _children(refs: list, fetch: Fetch) -> list:
    out = []
    for _fk, d, upper in refs:
        es = load(fetch, d)["e"]
        for i, e in enumerate(es):
            out.append((e[0], e[1], es[i + 1][0] if i + 1 < len(es) else upper))
    return out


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
