"""M2: fold semantics, authenticated trees, archive/tombstones, erasure."""


import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from coulomb import layout, tree
from coulomb.checkpoint import CheckpointError, verify_checkpoint
from coulomb.codec import decode, encode
from coulomb.fold import AcceptedOp, fold
from coulomb.index import parse_entry
from coulomb.ids import entity_key
from coulomb.writer import check_commit

from .conftest import POST

# --- fold ---------------------------------------------------------------------------


def _op(kind, at, w=b"w", n=0, v=b"v0", e=b"E"):
    op = {"op": kind, "at": at}
    if kind != "delete":
        op["v"] = v
    if kind != "create":
        op["e"] = e
    return AcceptedOp(op, w, bytes([n]))


def test_fold_precedence_and_terminal_delete():
    c = _op("create", 10, v=b"E")
    e1 = _op("edit", 20, n=1, v=b"v1")
    e2 = _op("edit", 15, w=b"z", n=2, v=b"v2")
    s = fold([c, e1, e2])
    assert s["s"] == "live" and s["v"] == b"v1" and s["c"] == 10 and s["m"] == 20
    assert fold([e2, e1, c]) == s  # order-independent
    late_edit = _op("edit", 10**12, n=3, v=b"v3")
    d = _op("delete", 30, n=4)
    assert fold([c, e1, d, late_edit])["s"] == "del"  # no resurrection
    assert fold([e1]) is None  # orphan edit
    assert fold([d])["s"] == "del"  # delete without create still tombstones


# --- trees ---------------------------------------------------------------------------


@settings(max_examples=40, deadline=None)
@given(st.sets(st.binary(min_size=1, max_size=6), max_size=300), st.randoms())
def test_tree_history_independent(keys, rnd):
    entries = sorted((k, len(k)) for k in keys)
    s = tree.MemoryNodes()
    r1 = tree.build(entries, s.put)
    # build via a different "history": incremental subsets, then the full set
    shuffled = list(entries)
    rnd.shuffle(shuffled)
    tree.build(sorted(shuffled[: len(shuffled) // 2]), s.put)
    assert tree.build(sorted(shuffled), s.put) == r1
    assert tree.walk(r1, s.fetch) == [tuple(e) for e in entries]
    assert tree.audit(r1, s.fetch)


def _big_tree(n=3000):
    s = tree.MemoryNodes()
    entries = [(b"k%06d" % i, i) for i in range(n)]
    return s, entries, tree.build(entries, s.put)


def test_tree_range_membership_nonmembership():
    s, entries, root = _big_tree()
    visited = set()
    got = tree.walk(root, s.fetch, b"k001000", b"k001100", visited)
    assert got == entries[1000:1100]
    assert len(visited) < 12  # proof is a handful of nodes, not the map
    assert tree.get(root, b"k002999", s.fetch) == 2999
    assert tree.get(root, b"k002999x", s.fetch) is tree.MISSING
    assert tree.count(root, s.fetch) == 3000


def test_tree_value_change_rewrites_one_path():
    s, entries, root = _big_tree()
    before = tree.all_nodes(root, s.fetch)
    entries[1234] = (entries[1234][0], -1)
    root2 = tree.build(entries, s.put)
    after = tree.all_nodes(root2, s.fetch)
    depth = 1
    n = tree.load(s.fetch, root2)
    depth = n["l"] + 1
    assert len(after - before) == depth
    assert list(tree.diff(root, root2, s.fetch)) == [entries[1234][0]]


def _tamper(s, root, mutate):
    """Rewrite the path to the first leaf with `mutate(leaf_node)`, rehashing parents."""
    path = []
    d = root
    while True:
        n = tree.load(s.fetch, d)
        path.append(n)
        if n["l"] == 0:
            break
        d = n["e"][0][1]
    leaf = mutate(path[-1])
    child = s.put(encode(leaf))
    for n in reversed(path[:-1]):
        n["e"][0][1] = child
        child = s.put(encode(n))
    return child


def test_tree_rejects_omission_and_misordering():
    s, entries, root = _big_tree()
    # omitting an entry from a leaf breaks the parent's count
    bad = _tamper(s, root, lambda n: {**n, "e": n["e"][1:2] + n["e"][2:]})
    with pytest.raises(tree.TreeError):
        tree.walk(bad, s.fetch, b"k000000", b"k000005")
    bad = _tamper(s, root, lambda n: {**n, "e": [n["e"][1], n["e"][0], *n["e"][2:]]})
    with pytest.raises(tree.TreeError):
        tree.walk(bad, s.fetch, b"k000000", b"k000005")
    # a node served under the wrong digest
    with pytest.raises(tree.TreeError):
        tree.walk(root, lambda d: tree.EMPTY_NODE)
    with pytest.raises(tree.MissingNode):
        tree.walk(root, lambda d: None)


# --- archive, checkpoints, deletion ----------------------------------------------------------


def test_create_edit_delete_archive(world):
    alice = world.identity("alice")
    p = alice.create({"type": POST, "text": "v1"})
    r1 = alice.build()
    e = alice.get(p)
    assert e.live and e.entry["v"] == p and e.record["text"] == "v1"
    v2 = alice.edit(p, {"type": POST, "text": "v2"})
    r2 = alice.build()
    assert alice.get(p).entry["v"] == v2 and alice.get(p).record["text"] == "v2"
    assert r2.roots["archive"] != r1.roots["archive"]
    assert p in r2.erased  # superseded original content is erased
    alice.delete(p)
    r3 = alice.build()
    assert alice.get(p).entry["s"] == "del"  # same stable ID, now a tombstone
    assert r3.roots["archive"] != r2.roots["archive"]
    assert v2 in r3.erased
    # no resurrection by a later edit
    alice.edit(p, {"type": POST, "text": "zombie"}, at=world.clock.t + 10**9)
    alice.build()
    assert alice.get(p).entry["s"] == "del"
    # checkpoint archive proves the tombstone
    cp, _ = alice.store.latest_checkpoint(alice.iid)
    wire = tree.get(cp["roots"]["archive"], entity_key(p), alice.store.fetch_node)
    assert set(wire) == {"d", "op"} and parse_entry(p, wire)[0]["s"] == "del"
    assert cp["seq"] == 4


def test_checkpoint_noop_and_verification(world):
    alice = world.identity("alice")
    alice.create({"type": POST, "text": "x"})
    r1 = alice.build()
    r2 = alice.build()
    assert r2.checkpoint["seq"] == r1.checkpoint["seq"]  # nothing changed: no new checkpoint
    auth = alice.authority
    cp = r1.checkpoint
    verify_checkpoint(cp, auth, "mine")
    with pytest.raises(CheckpointError):
        verify_checkpoint({**cp, "seq": 99}, auth)
    with pytest.raises(CheckpointError):
        verify_checkpoint(cp, auth, "mine", last_seen=(cp["seq"] + 1, b""))


def test_erasure_on_host_and_commits_still_verify(world):
    alice = world.identity("alice")
    blob = alice.put_blob(b"\x89PNG fake image")
    p = alice.create({"type": POST, "text": "secret", "embeds": [{"id": blob, "mime": "image/png", "size": 15}]})
    world.build_publish(alice, "alice")
    host = world.hosts["alice"].root
    assert (host / layout.obj(p)).exists() and (host / layout.obj(blob)).exists()
    alice.delete(p)
    world.build_publish(alice, "alice")
    assert not (host / layout.obj(p)).exists()
    assert not (host / layout.obj(blob)).exists()
    assert alice.store.get_object(p) is None  # erased locally too
    # history still verifies without payload bytes: commits sign references only
    wid = alice.keys["wid"]
    for seq in (1, 2):
        check_commit((host / layout.commit(wid, seq)).read_bytes(), alice.authority)
    # a bare 404 is not a deletion: only the signed archive says so
    cp = decode((host / layout.view_head("mine")).read_bytes())
    entry, _ = parse_entry(p, tree.get(cp["roots"]["archive"], entity_key(p),
                                       lambda d: (host / layout.node(d)).read_bytes()))
    assert entry["s"] == "del"


def test_lagging_builder_coverage(world):
    """Example C: coverage only advances over commits whose payloads are available."""
    from coulomb.repo import Repo

    alice = world.identity("alice")
    laptop = Repo.join(world.tmp / "devices" / "laptop", alice.iid, alice.envelope_bytes, "laptop", clock=world.clock)
    lwid = alice.grant_writer(laptop.writer_request())
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    laptop.create({"type": POST, "text": "one"})
    world.publish(laptop, "alice")
    p2 = laptop.create({"type": POST, "text": "two"})
    files = {p: laptop.store.files.get(p) for p in laptop.store.files.list() if laptop.publishable(p)}
    # simulate a partial upload: commit 2 is visible but its payload isn't
    for path, data in files.items():
        if path != layout.obj(p2):
            world.hosts["alice"].put(path, data)
    alice.pull(world.fetcher)
    r = alice.build()
    fr = {w: s for w, s, _ in r.checkpoint["frontier"]}
    assert fr[lwid] == 1  # honest coverage: commit 2 is not claimed
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    r = alice.build()
    assert {w: s for w, s, _ in r.checkpoint["frontier"]}[lwid] == 2
    assert alice.get(p2).live


def test_wire_entry_compact_and_canonical():
    from coulomb.codec import encode as enc
    from coulomb.index import EntryError, wire_entry

    owner = bytes([1]) + bytes(32)
    eid, v2, op = (owner + bytes([1]) + bytes([i]) * 32 for i in (1, 2, 3))
    fresh = {"s": "live", "v": eid, "c": 5, "m": 5, "op": op}
    edited = {"s": "live", "v": v2, "c": 5, "m": 9, "op": op}
    dead = {"s": "del", "op": op, "d": 11}
    for e in (fresh, edited, dead):
        w = wire_entry(eid, e)
        assert parse_entry(eid, w) == (e, None)
        src = bytes([1]) + bytes([7]) * 32  # a checkpoint digest
        assert parse_entry(eid, wire_entry(eid, e, src=src)) == (e, src)
    assert set(wire_entry(eid, fresh)) == {"c", "op"} and len(enc(wire_entry(eid, fresh))) < 50
    for bad in (
        {"c": 5, "op": op[33:], "m": 5},  # m == c must be omitted
        {"c": 5, "op": op[33:], "v": eid[33:]},  # v == entity must be omitted
        {"c": 5, "op": op[33:], "m": 4},
        {"c": 5, "d": 6, "op": op[33:]},
        {"c": -1, "op": op[33:]},
        {"c": 5, "op": op},  # full ObjectId instead of a digest
        {"c": 5, "op": op[33:], "x": 1},
    ):
        with pytest.raises(EntryError):
            parse_entry(eid, bad)
