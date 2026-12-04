"""M3: selective proof-carrying sync (design §7, worked examples A, B, D)."""

import pytest

from coulomb import layout, tree
from coulomb.checkpoint import CheckpointError
from coulomb.codec import decode
from coulomb.identity import verify_identity
from coulomb.ids import entity_key
from coulomb.index import links_prefix, parse_entry
from coulomb.store import Store
from coulomb.sync import ALL, Selection, SyncError, follow, sync_source, verify_import

from .conftest import POST


@pytest.fixture
def abc(world):
    alice, bob, carol = world.identity("alice"), world.identity("bob"), world.identity("carol")
    thread = carol.create({"type": POST, "text": "carol's thread"})
    post42 = alice.create({"type": POST, "text": "alice post 42", "links": [["root", thread]]})
    world.build_publish(carol, "carol")
    world.build_publish(alice, "alice")
    for i in range(80):  # lots of unrelated history
        bob.create({"type": POST, "text": f"bob unrelated {i}"})
    reply = bob.create({"type": POST, "text": "nice post", "links": [["reply", post42], ["root", thread]]})
    world.build_publish(bob, "bob")
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    return world, alice, bob, carol, post42, reply


def test_example_a_selective_pull(abc):
    world, alice, bob, carol, post42, reply = abc
    world.fetcher.log.clear()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.added == [reply]
    got = alice.get(reply)
    assert got.record["text"] == "nice post" and got.src is not None
    log = world.fetcher.log
    assert not any("/w/" in u for u in log)  # no commits fetched
    assert not any(u.startswith(world.url("carol")) for u in log)  # no transitive fetch
    objs = [u for u in log if "/o/" in u]
    assert len(objs) == 1  # only the matching payload, not 80 unrelated posts
    assert len(log) < 15
    # the reply's Carol link stays unresolved: nothing of Carol's was imported
    assert not alice.store.q("SELECT 1 FROM entities WHERE owner=?", carol.iid)


def test_unchanged_sync_is_cheap(abc):
    world, alice, bob, *_ = abc
    alice.sync(world.fetcher)
    world.fetcher.log.clear()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.unchanged
    assert world.fetcher.log == [world.url("bob") + "coulomb/views/mine/head.cbor"]  # (the head alone)


def test_the_identity_is_read_hourly_or_when_a_head_needs_it(abc, monkeypatch):
    """Between reads of an identity (IDENTITY_EVERY_MS), a check reads only
    the head; a checkpoint signed under a newer authority has the identity
    read in the same sync."""
    from coulomb import sync

    world, alice, bob, *_ = abc
    t = [sync.now_ms()]
    monkeypatch.setattr(sync, "now_ms", lambda: t[0])
    ident = world.url("bob") + "coulomb/identity.cbor"
    alice.sync(world.fetcher)
    world.fetcher.log.clear()
    t[0] += sync.IDENTITY_EVERY_MS - 1
    alice.sync(world.fetcher)
    assert ident not in world.fetcher.log
    t[0] += 1  # (an hour since)
    alice.sync(world.fetcher)
    assert ident in world.fetcher.log

    # bob's authority changes: his next checkpoint names it, and alice reads it then
    from coulomb.crypto import SigningKey

    bob.set_services([{"kind": "sequencer", "url": "https://seq.example/", "key": SigningKey.generate().public}])
    bob.create({"type": POST, "text": "after the change"})
    world.build_publish(bob, "bob")
    world.fetcher.log.clear()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert ident in world.fetcher.log and not rep.unchanged
    assert alice.store.last_seen(bob.iid)[1] == bob.authority.rev


def test_unrelated_change_fetches_little(abc):
    world, alice, bob, *_ = abc
    alice.sync(world.fetcher)
    bob.create({"type": POST, "text": "more unrelated"})
    world.build_publish(bob, "bob")
    world.fetcher.log.clear()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert not rep.added and not rep.deleted
    assert not any("/o/" in u for u in world.fetcher.log)
    # links root unchanged and held entries are carried by it: no archive re-check
    assert not any("/n/" in u for u in world.fetcher.log)


def _archive_urls(world, who):
    cp, _ = who.store.latest_checkpoint(who.iid)
    return {layout.node(d) for d in tree.all_nodes(cp["roots"]["archive"], who.store.fetch_node)}


def test_selective_sync_skips_archive_via_carried_entries(abc):
    world, alice, bob, carol, post42, reply = abc
    world.fetcher.log.clear()
    alice.sync(world.fetcher)
    archive = _archive_urls(world, bob)
    assert not any(u.endswith(a) for u in world.fetcher.log for a in archive)
    # an edit changes the carried value in the selected index: still no archive
    bob.edit(reply, {"type": POST, "text": "edited", "links": [["reply", post42]]})
    world.build_publish(bob, "bob")
    world.fetcher.log.clear()
    assert alice.sync(world.fetcher)[bob.iid].updated == [reply]
    archive = _archive_urls(world, bob)
    assert not any(u.endswith(a) for u in world.fetcher.log for a in archive)
    # a deletion removes the key; the archive (tombstone) is consulted then
    bob.delete(reply)
    world.build_publish(bob, "bob")
    world.fetcher.log.clear()
    assert alice.sync(world.fetcher)[bob.iid].deleted == [reply]
    archive = _archive_urls(world, bob)
    assert any(u.endswith(a) for u in world.fetcher.log for a in archive)


def test_example_b_delete_is_authenticated_tombstone(abc):
    world, alice, bob, carol, post42, reply = abc
    alice.sync(world.fetcher)
    bob.delete(reply)
    world.build_publish(bob, "bob")
    assert not (world.hosts["bob"].root / layout.obj(reply)).exists()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.deleted == [reply]
    e = alice.get(reply)
    assert e.entry["s"] == "del" and e.record is None
    assert alice.store.get_object(reply) is None  # purged locally
    assert not alice.store.range("links", *[links_prefix("reply", alice.iid), links_prefix("reply", alice.iid) + b"\xff"])


def test_bare_404_is_unavailable_not_deleted(abc):
    world, alice, bob, carol, post42, reply = abc
    (world.hosts["bob"].root / layout.obj(reply)).unlink()  # host lost the bytes
    for p in (world.hosts["bob"].root / "coulomb" / "p").glob("*.cbor"):  # (and any pack of them)
        if p.name != "catalog.cbor":
            p.unlink()
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.unavailable == [reply] and not rep.deleted
    assert alice.get(reply) is None
    world.hosts["bob"].put(layout.obj(reply), bob.store.get_object(reply))
    rep = alice.sync(world.fetcher)[bob.iid]  # retried, since the import was incomplete
    assert rep.added == [reply]


def test_edit_propagates_without_index_change(abc):
    world, alice, bob, carol, post42, reply = abc
    alice.sync(world.fetcher)
    bob.edit(reply, {"type": POST, "text": "nice post (edited)", "links": [["reply", post42]]})
    world.build_publish(bob, "bob")
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.updated == [reply]
    assert alice.get(reply).record["text"] == "nice post (edited)"


def test_tampered_proof_rejected(abc):
    world, alice, bob, *_ = abc
    host = world.hosts["bob"].root
    cp = decode((host / layout.view_head("mine")).read_bytes())
    root = cp["roots"]["links"]
    p = host / layout.node(root)
    node = tree.decode_node(p.read_bytes())
    p.write_bytes(tree.encode_node(node["l"], node["e"][1:]))  # an entry dropped, under the original digest
    with pytest.raises(tree.TreeError):
        alice.sync(world.fetcher)
    # nothing was imported (atomic)
    assert not alice.store.q("SELECT 1 FROM entities WHERE src IS NOT NULL")


def test_rollback_checkpoint_rejected(abc):
    world, alice, bob, *_ = abc
    alice.sync(world.fetcher)
    old = (world.hosts["bob"].root / layout.view_head("mine")).read_bytes()
    bob.create({"type": POST, "text": "newer"})
    world.build_publish(bob, "bob")
    alice.sync(world.fetcher)
    world.hosts["bob"].put(layout.view_head("mine"), old)  # replayed old head
    with pytest.raises(CheckpointError):
        alice.sync(world.fetcher)


def test_identity_mismatch_rejected(abc):
    world, alice, bob, carol, *_ = abc
    alice.follow(carol.iid, [world.url("bob")], [ALL])  # wrong location for carol
    with pytest.raises(SyncError):
        sync_source(alice.store, carol.iid, world.fetcher)


def test_cold_start_all(abc):
    world, alice, bob, *_ = abc
    reader = Store()  # a reader with no identity at all
    follow(reader, bob.iid, [world.url("bob")], [ALL])
    rep = sync_source(reader, bob.iid, world.fetcher)
    assert len(rep.added) == 81
    assert not any("/w/" in u for u in world.fetcher.log)


def test_selection_change_and_unfollow(abc):
    world, alice, bob, carol, post42, reply = abc
    alice.sync(world.fetcher)
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", carol.iid))])
    rep = alice.sync(world.fetcher)[bob.iid]
    assert rep.dropped == [reply] and alice.get(reply) is None


def test_example_d_full_view_carries_provenance(abc):
    world, alice, bob, carol, post42, reply = abc
    alice.sync(world.fetcher)
    r = alice.build()
    full = r.full_checkpoint
    assert full["view"] == "full" and full["sources"][0][0] == bob.iid
    world.publish(alice, "alice")
    host = world.hosts["alice"].root
    # a third party reads Alice's full view...
    fetch_alice = lambda d: (host / layout.node(d)).read_bytes()
    entry, src = parse_entry(reply, tree.get(full["roots"]["archive"], entity_key(reply), fetch_alice))
    assert entry["s"] == "live" and src is not None
    # ...and verifies Bob's authorship from evidence Alice serves, against Bob's identity
    pre = host / layout.source_prefix(bob.iid)
    bob_auth = verify_identity((pre / layout.IDENTITY).read_bytes(), bob.iid)
    from coulomb.checkpoint import verify_checkpoint

    bob_cp, d = verify_checkpoint((pre / layout.view_head("mine")).read_bytes(), bob_auth, "mine")
    assert d == src
    fetch_src = lambda d: (pre / layout.node(d)).read_bytes()
    record = decode((pre / layout.obj(entry["v"])).read_bytes())
    # the evidence is the index path Alice walked (replies-to-me), which carries
    # the entry; the key is computed from the record, no contact with Bob needed
    assert verify_import(bob_cp, reply, entry, record, fetch_src)
    assert not verify_import(bob_cp, reply, {**entry, "m": entry["m"] + 1}, record, fetch_src)
    # Alice's mine view does not include Bob's post
    assert tree.get(r.checkpoint["roots"]["archive"], entity_key(reply), alice.store.fetch_node) is tree.MISSING


def test_follow_again_after_unfollowing(abc):
    world, alice, bob, carol, post42, reply = abc
    alice.sync(world.fetcher)
    from coulomb.sync import unfollow

    unfollow(alice.store, bob.iid)
    assert alice.get(reply) is None
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    assert alice.sync(world.fetcher)[bob.iid].added == [reply]

