"""History stored once: sealed commit blocks and their records live only in
packs (after a grace period), and every reader -- a follower, another device,
the index rebuild -- reads them back from there."""

import zlib

from coulomb import layout
from coulomb.pack import COMMIT_BLOCK
from coulomb.sync import ALL

from .conftest import POST

N = COMMIT_BLOCK + 6


def _loose(root, kind):
    return sorted(p for p in (root / "coulomb" / kind).rglob("*") if p.is_file() and p.name != "head.cbor")


def _posts(world, grace):
    bob = world.identity("bob")
    bob.store.set_config("grace_ms", grace)
    bob.store.set_config("coalesce", False)  # a commit per post: whole blocks of them
    ids = [bob.create({"type": POST, "text": f"post {i}"}) for i in range(N)]
    world.build_publish(bob, "bob")
    world.build_publish(bob, "bob")  # (reaps what's due)
    return bob, ids


def test_sealed_history_is_stored_once(world):
    bob, ids = _posts(world, 0)
    host = world.hosts["bob"].root
    commits = _loose(host, "w")
    assert len(commits) == N - COMMIT_BLOCK  # the unsealed tail stays loose
    assert len(_loose(host, "o")) == N - COMMIT_BLOCK
    assert not (host / layout.obj(ids[0])).exists() and (host / layout.obj(ids[-1])).exists()
    # the device's own folder too, and it still reads everything
    assert len(_loose(bob.store.files.root, "w")) == N - COMMIT_BLOCK
    assert all(bob.get(e).record["text"] == f"post {i}" for i, e in enumerate(ids))


def test_grace_period_keeps_replaced_files(world):
    bob, ids = _posts(world, 3_600_000)
    host = world.hosts["bob"].root
    assert (host / layout.obj(ids[0])).exists() and len(_loose(host, "w")) == N  # not due yet
    world.clock.t += 3_600_001
    world.build_publish(bob, "bob")
    assert not (host / layout.obj(ids[0])).exists() and len(_loose(host, "w")) == N - COMMIT_BLOCK


def test_readers_read_folded_history(world):
    bob, ids = _posts(world, 0)
    alice = world.identity("alice")
    alice.follow(bob.iid, [world.url("bob")], [ALL])
    alice.sync(world.fetcher)
    assert alice.get(ids[0]).record["text"] == "post 0"
    assert sum(1 for e in ids if alice.get(e) is not None) == N
    # another device of bob's, catching up on the whole chain
    from coulomb.store import Store
    from coulomb.sync import fetch_catalog, fetch_identity, pull_writer

    s = Store()
    auth, base = fetch_identity(s, bob.iid, [world.url("bob")], world.fetcher)
    wid = bob.keys["wid"]
    rep = pull_writer(s, auth, wid, base, world.fetcher, True, fetch_catalog(world.fetcher, base))
    assert rep["new"] == N and rep.get("missing_values", 0) == 0


def test_edit_and_erase_folded_records(world):
    bob, ids = _posts(world, 0)
    host = world.hosts["bob"].root
    bob.edit(ids[1], {"type": POST, "text": "edited"})
    bob.delete(ids[2])
    out = world.build_publish(bob, "bob")
    assert ids[2] in out.erased
    assert bob.get(ids[1]).record["text"] == "edited"
    packs = [p for p in (host / "coulomb" / "p").glob("*.cbor") if p.name != "catalog.cbor"]
    assert not any(_has_exact(zlib.decompress(p.read_bytes()), "post 2") for p in packs)  # erased at once
    assert any(_has_exact(zlib.decompress(p.read_bytes()), "post 3") for p in packs)
    alice = world.identity("alice")
    alice.follow(bob.iid, [world.url("bob")], [ALL])
    alice.sync(world.fetcher)
    assert alice.get(ids[1]).record["text"] == "edited" and alice.get(ids[2]).record is None
    assert alice.get(ids[0]).record["text"] == "post 0"


def _has_exact(raw: bytes, text: str) -> bool:
    """`text` as a whole CBOR text string (not a prefix of "post 20")."""
    b = text.encode()
    return bytes([0x60 + len(b)]) + b in raw


def test_rebuild_index_reads_packs(world):
    bob, ids = _posts(world, 0)
    bob.rebuild_index()
    assert all(bob.get(e).record["text"] == f"post {i}" for i, e in enumerate(ids))
    bob.create({"type": POST, "text": "after"})
    world.build_publish(bob, "bob")


def test_repacking_runs_keeps_every_folded_record(world):
    """Record packs are re-cut as runs split and merge; records whose only
    copy is a replaced pack must make it into the new ones."""
    bob = world.identity("bob")
    bob.store.set_config("grace_ms", 0)
    ids = []
    for i in range(3 * COMMIT_BLOCK):
        ids.append(bob.create({"type": POST, "text": f"p{i}"}))
        if i % 10 == 9:
            world.build_publish(bob, "bob")
            assert all(bob.get(e).record is not None for e in ids)


# --- one commit per publish round ---------------------------------------------------------------


def _head(repo):
    return repo.store.head_seq(repo.iid, repo.keys["wid"])


def test_writes_between_builds_share_a_commit(world):
    bob = world.identity("bob")
    a = [bob.create({"type": POST, "text": f"a{i}"}) for i in range(5)]
    bob.edit(a[0], {"type": POST, "text": "a0 edited"})
    bob.delete(a[1])
    assert _head(bob) == 1 and bob.get(a[0]).record["text"] == "a0 edited" and not bob.get(a[1]).live
    world.build_publish(bob, "bob")  # sealed: covered by a checkpoint, and sent
    b = bob.create({"type": POST, "text": "b"})
    assert _head(bob) == 2
    world.build_publish(bob, "bob")
    alice = world.identity("alice")
    alice.follow(bob.iid, [world.url("bob")], [ALL])
    alice.sync(world.fetcher)
    assert alice.get(a[0]).record["text"] == "a0 edited" and alice.get(b).live and not alice.get(a[1]).live


def test_a_sealed_commit_is_never_signed_again(world):
    from coulomb.repo import Repo

    bob = world.identity("bob")
    bob.create({"type": POST, "text": "one"})
    world.publish(bob, "bob")  # (no build: a publish alone seals it)
    bob.create({"type": POST, "text": "two"})
    assert _head(bob) == 2
    again = Repo.open(world.tmp / "devices" / "bob", clock=world.clock)  # (the seal is kept with the key)
    again.create({"type": POST, "text": "three"})
    assert _head(again) == 2  # 2 was still open: it gathers "three"
    again.build()
    again.create({"type": POST, "text": "four"})
    assert _head(again) == 3


def test_open_commit_is_bounded_and_rebuildable(world):
    from coulomb.repo import OPEN_MAX

    bob = world.identity("bob")
    ids = [bob.create({"type": POST, "text": f"p{i}"}) for i in range(OPEN_MAX + 3)]
    assert _head(bob) == 2
    bob.rebuild_index()
    assert all(bob.get(e).live for e in ids)
    world.build_publish(bob, "bob")


def test_a_write_during_a_round_is_sealed_when_pushed(world):
    bob = world.identity("bob")
    bob.create({"type": POST, "text": "one"})
    host = world.host("bob")
    prep = bob.prepare_round(world.fetcher)
    bob.create({"type": POST, "text": "while uploading"})  # opens commit 2
    bob.push_round(host, prep)  # sends it, so it is sealed
    bob.create({"type": POST, "text": "after"})
    assert _head(bob) == 3
