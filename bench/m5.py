"""M5 measurements: tree shape vs fanout, sync request/byte counts, rebuild
locality, pack and erasure costs.  Run:  python -m bench.m5 [--quick]"""

import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

from coulomb import tree
from coulomb.ids import ckey
from coulomb.index import links_prefix, wire_entry
from coulomb.store import Store
from coulomb.sync import ALL, Selection, fetch_catalog, fetch_identity, follow, pull_writer, sync_source
from tests.conftest import POST, World

QUICK = "--quick" in sys.argv


class Counting:
    def __init__(self, inner):
        self.inner, self.requests, self.bytes = inner, 0, 0

    def get(self, url, mutable=False):
        b = self.inner.get(url, mutable)
        self.requests += 1
        self.bytes += len(b or b"")
        return b

    def reset(self):
        self.requests = self.bytes = 0


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))]


def tree_shape(n=20000):
    print(f"\n## Tree shape vs fanout (n={n}, archive-like values)")
    rnd = random.Random(1)
    owner = bytes([1]) + bytes(32)
    entries = []
    for _ in range(n):
        d = bytes([1]) + rnd.randbytes(32)
        entry = {"s": "live", "v": owner + d, "c": 1_700_000_000_000, "m": 1_700_000_000_000,
                 "op": owner + bytes([1]) + rnd.randbytes(32)}
        entries.append((ckey(owner, d), wire_entry(owner + d, entry)))
    entries.sort()
    print("| Q | depth | nodes | leaf bytes p50 / p95 / max | lookup proof: nodes, bytes | 1 value change: bytes rewritten | 10 random inserts: bytes |")
    print("|---|---|---|---|---|---|---|")
    for q in (16, 32, 64, 128):
        s = tree.MemoryNodes()
        root = tree.build(entries, s.put, q)
        nodes = tree.all_nodes(root, s.fetch)
        leaves = [len(s.nodes[d]) for d in nodes if tree.load(s.fetch, d)["l"] == 0]
        depth = tree.load(s.fetch, root)["l"] + 1
        proof = []
        for k, _ in rnd.sample(entries, 50):
            v = set()
            tree.get(root, k, s.fetch, v)
            proof.append(sum(len(s.nodes[d]) for d in v))
        k0 = entries[n // 2][0]
        r2 = tree.update(root, {k0: {"s": "del", "op": b"x" * 66, "d": 2}}, s.fetch, s.put, q)
        changed = tree.all_nodes(r2, s.fetch) - nodes
        ins = {}
        for _ in range(10):
            d = bytes([1]) + rnd.randbytes(32)
            ins[ckey(owner, d)] = entries[0][1]
        r3 = tree.update(root, ins, s.fetch, s.put, q)
        changed10 = tree.all_nodes(r3, s.fetch) - nodes
        print(f"| {q} | {depth} | {len(nodes)} | {pct(leaves, .5)} / {pct(leaves, .95)} / {max(leaves)} | "
              f"{depth}, {statistics.mean(proof):.0f} | {sum(len(s.nodes[d]) for d in changed)} | "
              f"{sum(len(s.nodes[d]) for d in changed10)} |")


def build_times(n=20000):
    print(f"\n## Rebuild locality (n={n} entries)")
    s = tree.MemoryNodes()
    entries = [(ckey("k", i), None) for i in range(n)]
    t = time.perf_counter()
    root = tree.build(entries, s.put)
    full = time.perf_counter() - t
    t = time.perf_counter()
    tree.update(root, {ckey("k", n // 3): 1}, s.fetch, s.put)
    inc = time.perf_counter() - t
    print(f"full build {full * 1000:.0f} ms; incremental single-key update {inc * 1000:.1f} ms")


def end_to_end(n_posts=1000):
    print(f"\n## End to end (Bob has {n_posts} posts, 10% replies to Alice)")
    w = World(Path(tempfile.mkdtemp()))
    f = Counting(w.fetcher)
    alice, bob = w.identity("alice"), w.identity("bob")
    target = alice.create({"type": POST, "text": "alice"})
    w.build_publish(alice, "alice")
    for i in range(n_posts):
        rec = {"type": POST, "text": f"bob post {i} " + "lorem ipsum " * 5}
        if i % 10 == 0:
            rec["links"] = [["reply", target]]
        bob.create(rec)
    t = time.perf_counter()
    w.build_publish(bob, "bob")
    print(f"- initial build+publish: {time.perf_counter() - t:.2f} s")
    host = w.hosts["bob"].root
    files = [p for p in host.rglob("*") if p.is_file()]
    print(f"- hosted: {len(files)} files, {sum(p.stat().st_size for p in files) / 1e6:.2f} MB")

    rows = []
    alice.follow(bob.iid, [w.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    f.reset()
    alice.sync(f)
    rows.append(("selective cold: replies to me", f.requests, f.bytes))
    bob.create({"type": POST, "text": "new reply", "links": [["reply", target]]})
    t = time.perf_counter()
    w.build_publish(bob, "bob")
    inc_build = time.perf_counter() - t
    f.reset()
    alice.sync(f)
    rows.append(("selective incremental: +1 reply", f.requests, f.bytes))
    bob.create({"type": POST, "text": "unrelated"})
    w.build_publish(bob, "bob")
    f.reset()
    alice.sync(f)
    rows.append(("selective incremental: +1 unrelated", f.requests, f.bytes))
    for packs in (False, True):
        s = Store()
        follow(s, bob.iid, [w.url("bob")], [ALL])
        f.reset()
        sync_source(s, bob.iid, f, use_packs=packs)
        rows.append((f"mirror cold ({'packs' if packs else 'no packs'})", f.requests, f.bytes))
    for packs in (False, True):
        s = Store()
        auth, base = fetch_identity(s, bob.iid, [w.url("bob")], f)
        cat = fetch_catalog(f, base) if packs else None
        f.reset()
        pull_writer(s, auth, bob.keys["wid"], base, f, fetch_values=False, catalog=cat)
        rows.append((f"history catch-up, commits only ({'packs' if packs else 'no packs'})", f.requests, f.bytes))
    print("\n| operation | requests | bytes |\n|---|---|---|")
    for name, r, b in rows:
        print(f"| {name} | {r} | {b:,} |")
    print(f"\n- incremental build+publish after 1 post: {inc_build * 1000:.0f} ms")

    victim = bob.store.q("SELECT id FROM entities WHERE owner=? LIMIT 1", bob.iid)[0][0]
    bob.delete(victim)
    bob.build()
    out = bob.publish(w.hosts["bob"])
    pack_bytes = sum((host / p).stat().st_size for p in out["written"] if "/p/" in p and (host / p).exists())
    print(f"- erasure of one post: {len(out['written'])} files written ({pack_bytes:,} bytes of repacked packs), "
          f"{len(out['deleted'])} deleted")
    view = [(m["kind"], len(d)) for _, m, d, _ in bob.packs() if m.get("view")]
    print(f"- view packs after: {view}")


def pagination(n=5000):
    from coulomb.pages import paginate

    print(f"\n## Pagination (n={n} time keys)")
    print("| target | min | pages | size p5 / p50 / p95 / max | pages changed per random insert (mean / max) |")
    print("|---|---|---|---|---|")
    rnd = random.Random(2)
    keys = sorted(ckey("t", rnd.randrange(10**12), rnd.randbytes(8)) for _ in range(n))
    for target, mn in ((10, 1), (20, 1), (20, 5), (40, 1)):
        pages = paginate(keys, target, mn)
        sizes = [len(p) for p in pages]
        old = set(map(tuple, pages))
        changed = []
        for _ in range(200):
            k = ckey("t", rnd.randrange(10**12), rnd.randbytes(8))
            changed.append(len(set(map(tuple, paginate(sorted(keys + [k]), target, mn))) - old))
        print(f"| {target} | {mn} | {len(pages)} | {pct(sizes, .05)} / {pct(sizes, .5)} / {pct(sizes, .95)} / "
              f"{max(sizes)} | {statistics.mean(changed):.2f} / {max(changed)} |")


if __name__ == "__main__":
    tree_shape(5000 if QUICK else 20000)
    build_times(5000 if QUICK else 20000)
    pagination(2000 if QUICK else 5000)
    end_to_end(300 if QUICK else 1000)
