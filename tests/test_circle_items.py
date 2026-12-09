"""Circle records opened into private items by the core (design C.X.2):
kept up to date as records change and as a circle's keys do, in O(what
changed), and caught up after a gap in the store's log."""

from coulomb import store as store_mod
from coulomb.circle import APP

from .test_circle import fam, note, sync  # noqa: F401 -- (fam: a fixture)


def held(repo, cid):
    """What's opened for a circle (without opening anything new)."""
    return sorted(x["inner"].get("text", "") for x in repo.items.in_thread(cid, 1000))


def test_opened_as_records_and_keys_change(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    first = a.circles.seal(cid, note("first"))
    a.circles.opened()
    assert held(a, cid) == ["first"]

    # in one pass: a new member's keys (the circle opened again) and a record that changed
    a.circles.add(cid, [c.iid])
    a.circles.edit(cid, first, note("first, edited"))
    sync(world, ["alice"], fam)
    for r in (a, b, c):
        r.circles.opened()
        assert held(r, cid) == ["first, edited"], r
    # deleted: gone from everyone's items as they read it
    a.delete(first)
    sync(world, ["alice"], fam)
    for r in (a, b, c):
        r.circles.opened()
        assert held(r, cid) == []

    # a circle forgotten: its items go too
    second = b.circles.seal(cid, note("second"))
    sync(world, ["bob"], fam)
    c.circles.opened()
    assert held(c, cid) == ["second"] and c.circles.find(second)[0] == cid
    a.circles.remove(cid, [c.iid])
    sync(world, ["alice"], fam)
    c.circles.forget(cid)
    c.circles.opened()
    assert held(c, cid) == [] and c.circles.find(second) is None


def test_opened_after_a_gap_in_the_log(world, fam):
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    a.circles.seal(cid, note("one"))
    sync(world, ["alice"], fam)
    b.circles.opened()
    a.circles.seal(cid, note("two"))
    old, store_mod.WEAK_KEEP = store_mod.WEAK_KEEP, 0
    try:
        sync(world, ["alice"], fam)
        b.store.prune_changes()  # (it held back only so far: the change is gone from the log)
    finally:
        store_mod.WEAK_KEEP = old
    b.circles.opened()
    assert held(b, cid) == ["one", "two"]


def test_nothing_opened_twice(world, fam):
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    a.circles.seal(cid, note("one"))
    sync(world, ["alice"], fam)
    b.circles.opened()
    seq = b.items.change_seq()
    sync(world, ["alice"], fam)  # (nothing new: nothing written)
    b.circles.opened()
    assert b.items.change_seq() == seq
    assert b.items.count(APP) == 1
