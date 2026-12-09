"""Records that expire (design C.X.10): past its time a record is gone
from what any device shows, readers drop their copies, and the author's
next build deletes it -- erased from the hosts like any deletion."""

import pytest

from coulomb.repo import RepoError
from coulomb.sync import ALL, follow

HOUR = 3_600_000


def test_a_record_expires(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    now = alice.clock()
    img = alice.put_blob(b"\x89PNG\r\n\x1a\n" + b"x" * 100)
    story = alice.create({"type": "story@1", "text": "today only", "expires": now + 24 * HOUR,
                          "embeds": [{"id": img, "mime": "image/png"}]})
    keeper = alice.create({"type": "story@1", "text": "for good"})
    world.build_publish(alice, "alice")
    assert (world.tmp / "hosts" / "alice" / alice.store.obj_path(img)).exists()
    follow(bob.store, alice.iid, [world.url("alice")], [ALL])
    bob.sync(world.fetcher)
    bob.store.put_object(img, "blob", alice.store.get_object(img))  # (as when shown: fetched)
    assert bob.get(story).live and bob.store.get_object(img) is not None

    world.clock.t += 25 * HOUR
    bob.sync(world.fetcher)  # (alice's devices were away: bob's own clock hides it)
    gone = bob.get(story)
    assert not gone.live and gone.record is None and bob.store.get_object(img) is None
    assert bob.get(keeper).live

    world.build_publish(alice, "alice")  # (alice's device: deleted, then erased once a checkpoint covers it)
    assert alice.get(story) is None or not alice.get(story).live
    world.build_publish(alice, "alice")
    assert not (world.tmp / "hosts" / "alice" / alice.store.obj_path(img)).exists()  # (gone from the host)
    bob.sync(world.fetcher)
    assert bob.get(story) is None or bob.get(story).entry["s"] != "live"


def test_expiry_is_in_the_future(world):
    alice = world.identity("alice")
    with pytest.raises(RepoError):
        alice.create({"type": "story@1", "expires": alice.clock() - 1})


def test_rules_see_it_go(world):
    """A rule that read an entity is computed again once it expires."""
    from coulomb.derive import Engine

    alice, bob = world.identity("alice"), world.identity("bob")
    story = alice.create({"type": "story@1", "text": "today only", "expires": alice.clock() + HOUR})
    world.build_publish(alice, "alice")
    follow(bob.store, alice.iid, [world.url("alice")], [ALL])
    bob.sync(world.fetcher)
    eng = Engine(bob.store, ns="t")

    @eng.rule("shown@1")
    def shown(ctx, eid):
        e = ctx.entity(eid)
        return e.record["text"] if e is not None and e.live else None

    assert eng.get("shown@1", story) == "today only"
    world.clock.t += 2 * HOUR
    bob.sync(world.fetcher)
    eng.refresh()
    assert eng.get("shown@1", story) is None
