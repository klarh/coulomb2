"""Ordering by what a reader weighs (design C.RK): weights, mid-rank percentiles, engagement
that settles after a week, the reference table, and Home ranked within each page."""

import pytest

from coulomb.ids import object_text
from microblog import rank
from microblog.app import App

DAY = rank.DAY


def test_weights_and_percentiles():
    assert rank.check_weights({"reactions": 0.5, "length": 0, "rate": -1}) == {"reactions": 0.5, "rate": -1.0}
    for bad in ({"sparkle": 1}, {"length": 2}, {"length": True}, {"length": "1"}, [("length", 1)]):
        with pytest.raises(ValueError):
            rank.check_weights(bad)
    assert rank.percentile([], 3) == 0.5
    for share in (1, 5, 9):  # (yes and no are half apart however common yes is)
        ref = sorted([1] * share + [0] * (10 - share))
        assert rank.percentile(ref, 1) - rank.percentile(ref, 0) == pytest.approx(0.5)
    assert rank.percentile([1, 2, 3, 4], 9) == 1.0 and rank.percentile([1, 2, 3, 4], 0) == 0.0


def _people(world):
    apps = {}
    for name in ("alice", "bob", "carol"):
        apps[name] = App(world.identity(name), world.fetcher)
        apps[name].set_profile(name.title())
    return apps


def _share(world, apps, *names):
    for n in names:
        world.publish_app(apps[n], n)


def test_engagement_settles_after_its_first_week(world):
    """Reactions count at the age they came (age-matched while young); after the first week
    nothing more moves the post's rank, and its author's own don't count."""
    ps = _people(world)
    a, b = ps["alice"], ps["bob"]
    p = a.post("a post")
    a.react(p, "👍")  # (its author's: not counted)
    world.clock.t += 2 * rank.HOUR
    b.react(p, "🎉")
    world.clock.t += 8 * DAY
    b.post("late", reply_to=p)  # (past the first week)
    _share(world, ps, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    f = rank.Features(a.store, a.me, [b.me], world.clock())
    eng = f.engagement(a.store.entity(p))
    assert eng["reactions"] == [0, 0, 1, 1, 1, 1]  # (at 10 min, 1 h, 6 h, 1 d, 3 d, 7 d)
    assert eng["discussion"] == [0] * 6 and eng["near"][-1] == 1.0  # (bob: followed)


def test_home_is_ranked_within_each_page(world):
    ps = _people(world)
    a, b, c = ps["alice"], ps["bob"], ps["carol"]
    for i in range(6):  # (the reference: posts a week old and more, some reacted to)
        old = b.post(f"old {i}")
        if i % 2:
            c.react(old, "👍")
    world.clock.t += 10 * DAY
    quiet = b.post("quiet")
    world.clock.t += 1
    loved = c.post("loved")
    world.clock.t += 1
    newest = b.post("newest")
    b.react(loved, "👍")
    _share(world, ps, "bob", "carol")
    a.follow(b.me, world.url("bob"))
    a.follow(c.me, world.url("carol"))
    a.sync()
    world.clock.t += 3 * rank.HOUR

    ids = lambda v: [x["card"]["id"] for x in v["threads"]]
    latest = a.view(["home"], n=3)
    assert a.home_order() == {"preset": "latest", "weights": {}}
    a.set_home_order("best")
    best = a.view(["home"], n=3)
    assert ids(latest)[:3] == [object_text(e) for e in (newest, loved, quiet)]
    assert ids(best)[0] == object_text(loved) and set(ids(best)) == set(ids(latest))  # (loved: up from second)
    assert best["older"] == latest["older"]  # (pages are still cut by time)
    a.set_home_order(weights={"length": 0.5})
    assert a.home_order() == {"preset": "custom", "weights": {"length": 0.5}}
    with pytest.raises(ValueError):
        a.set_home_order("sparkly")


def test_one_author_cant_fill_a_slice(world):
    """Each further post by an author placed higher loses 0.1 × Σ|w|."""
    ps = _people(world)
    a, b = ps["alice"], ps["bob"]
    long_ = [a.post("one two three four five six") for _ in range(3)]
    short = b.post("one two")
    _share(world, ps, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    table = rank.Table(post={"length": [1] * 4 + [2] * 2 + [4] + [6] * 2 + [9] * 11})  # (6 words: .4; 2: .25)
    f = rank.Features(a.store, a.me, [b.me], world.clock())
    got = rank.order([*long_, short], {"length": 1}, table, f, a.store)
    newest_first = sorted(long_, key=lambda e: -a.store.entity(e).created)
    assert got == [*newest_first[:2], short, newest_first[2]]  # (alice .4, .3, then bob's .25 before her .2)
