"""Index-as-accelerator and engine efficiency: rebuilding the SQLite index from
files alone, and derivation work proportional to changes (not repo size)."""

import pytest

from coulomb.derive import INLINE_MAX, Ctx, Engine
from coulomb.ids import prefix_range
from coulomb.index import time_prefix
from coulomb.store import PurityError
from coulomb.sync import ALL
from microblog.app import App

POST = "coulomb.post@1"


def _state(repo):
    st = repo.store
    ents = {e: (en, s) for e, en, s in st.q("SELECT id, entry, src FROM entities")}
    emis = st.q("SELECT map, key, value FROM emissions ORDER BY map, key")
    return ents, emis, {m: st.build_root(m, own=True) for m in st.rules}, {m: st.build_root(m) for m in st.rules}


# --- the index is only an accelerator ------------------------------------------------------


def test_rebuild_index_from_files(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    for i in range(30):
        bob.create({"type": POST, "text": f"bob {i}"})
    world.build_publish(bob, "bob")
    a = [alice.create({"type": POST, "text": f"alice {i}"}) for i in range(20)]
    alice.edit(a[3], {"type": POST, "text": "edited"})
    alice.delete(a[4])  # erased after build: the rebuilt index must not cap coverage on it
    alice.follow(bob.iid, [world.url("bob")], [ALL])
    alice.sync(world.fetcher)
    r = world.build_publish(alice, "alice")
    assert r.erased
    before = _state(alice)
    nodes_before = alice.store.q("SELECT digest, refs FROM nodes ORDER BY digest")

    alice.rebuild_index()  # no network: world.fetcher is not used
    assert _state(alice) == before
    assert alice.store.q("SELECT digest, refs FROM nodes ORDER BY digest") == nodes_before
    # the rebuilt index continues seamlessly: nothing to sign, nothing to publish
    cp = alice.store.latest_checkpoint(alice.iid, "mine")[0]
    assert alice.build().checkpoint == cp
    out = world.publish(alice, "alice")
    assert not [p for p in out["written"] if "/n/" in p or "/o/" in p]
    alice.create({"type": POST, "text": "after rebuild"})
    world.build_publish(alice, "alice")


# --- engine: work proportional to change -----------------------------------------------------


def _engine(repo):
    eng = Engine(repo.store)

    @eng.rule("text@1")
    def text(ctx, eid):
        e = ctx.entity(eid)
        return e.record["text"] if e and e.live else None

    @eng.rule("latest@1")
    def latest(ctx, n):
        rows = ctx.range("time", *prefix_range(time_prefix(POST)), owner=repo.iid, reverse=True, limit=n)
        return [ctx.get("text@1", _eid(k)) for k, _ in rows]

    @eng.rule("all@1")
    def all_(ctx, _):
        return {"files": {f"{i}": ["text@1", _eid(k)]
                          for i, (k, _) in enumerate(ctx.range("time", *prefix_range(time_prefix(POST))))}}

    return eng


def _eid(k):
    from coulomb.ids import entity_of_key

    return entity_of_key(k)


def test_push_marking_visits_only_affected_memos(world):
    alice = world.identity("alice")
    ids = [alice.create({"type": POST, "text": f"p{i}"}) for i in range(300)]
    eng = _engine(alice)
    for e in ids:
        eng.get("text@1", e)
    eng.get("latest@1", 5)
    eng.refresh()
    assert eng.visited == 0
    alice.edit(ids[100], {"type": POST, "text": "changed"})
    eng.refresh()
    assert eng.get("text@1", ids[100]) == "changed"
    eng.get("latest@1", 5)
    assert eng.recomputed == [("text@1", ids[100])]  # latest@1: the limit narrowed its range dep
    assert eng.visited <= 3  # not 301
    alice.create({"type": POST, "text": "newest"})
    eng.refresh()
    assert eng.get("latest@1", 5)[0] == "newest"
    assert {r for r, _ in eng.recomputed} == {"latest@1", "text@1"}


def test_owner_scoped_range_deps(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    alice.create({"type": POST, "text": "a"})
    eng = _engine(alice)
    assert eng.get("latest@1", 3) == ["a"]
    bob.create({"type": POST, "text": "b"})
    world.build_publish(bob, "bob")
    alice.follow(bob.iid, [world.url("bob")], [ALL])
    alice.sync(world.fetcher)
    eng.refresh()
    eng.get("latest@1", 3)
    assert eng.recomputed == []  # someone else's posts can't change an owner=me read


def test_engines_have_independent_cursors(world):
    alice = world.identity("alice")
    e1 = alice.create({"type": POST, "text": "x"})
    one, two = _engine(alice), Engine(alice.store, _engine(alice).rules, ns="other")
    assert one.get("text@1", e1) == two.get("text@1", e1) == "x"
    alice.edit(e1, {"type": POST, "text": "y"})
    one.refresh()
    alice.build()  # prunes the change log only up to the slowest consumer
    two.refresh()
    assert one.get("text@1", e1) == two.get("text@1", e1) == "y"


def test_purity_guard_and_verify(world):
    alice = world.identity("alice")
    e1 = alice.create({"type": POST, "text": "x"})
    eng = Engine(alice.store)
    store = alice.store

    @eng.rule("sneaky@1")
    def sneaky(ctx, eid):
        return store.entity(eid)  # bypasses ctx: no dependency recorded

    with pytest.raises(PurityError):
        eng.get("sneaky@1", e1)
    assert not hasattr(Ctx(eng), "store")  # rules get no handle to the store

    counter = [0]

    @eng.rule("clock@1")
    def clock(ctx, _):
        counter[0] += 1  # hidden input
        return counter[0]

    eng.get("clock@1")
    assert eng.verify() == [("clock@1", None)]


def test_values_in_cache_files_and_incremental_gc(world):
    alice = world.identity("alice")
    e1 = alice.create({"type": POST, "text": "x" * (INLINE_MAX * 2)})
    eng = _engine(alice)
    out = eng.sync_outputs("all@1")
    assert list(out.values()) == [b"x" * (INLINE_MAX * 2)]
    memo_files = list(alice.store.cache.list("memo/"))
    assert len(memo_files) == 1  # large value: a content-addressed cache file
    assert alice.store.q1("SELECT value FROM memo WHERE rule='text@1'")[0] is None
    alice.delete(e1)
    out = eng.sync_outputs("all@1")
    assert out == {"0": None}
    assert alice.store.q1("SELECT COUNT(*) FROM memo WHERE rule='text@1'")[0] == 0  # collected
    assert not list(alice.store.cache.list("memo/"))


def test_lazy_config_and_rule_revisions(world):
    alice = world.identity("alice")
    ids = [alice.create({"type": POST, "text": f"p{i}"}) for i in range(3)]
    eng = Engine(alice.store)

    def page(ctx, eid):
        tpl = ctx.config("template", "v1", lazy=True)
        return f"{tpl}:{ctx.entity(eid).record['text']}"

    eng.rule("page@1")(page)
    alice.store.set_config("template", "v1")
    assert [eng.get("page@1", e) for e in ids] == ["v1:p0", "v1:p1", "v1:p2"]
    alice.store.set_config("template", "v2")  # lazy: cached pages stay valid...
    eng.refresh()
    assert eng.get("page@1", ids[0]) == "v1:p0" and eng.recomputed == []
    alice.edit(ids[1], {"type": POST, "text": "new"})  # ...pages rebuilt for other reasons pick it up
    eng.refresh()
    assert eng.get("page@1", ids[1]) == "v2:new"
    eng.touch_config("template")  # or roll it out everywhere
    assert [eng.get("page@1", e) for e in ids] == ["v2:p0", "v2:new", "v2:p2"]

    # a new revision of the code: old memos stay valid until upgrade() or their inputs change
    eng.rule("page@1", revision=1)(lambda ctx, eid: "r1:" + ctx.entity(eid).record["text"])
    eng.refresh()
    assert eng.get("page@1", ids[0]) == "v2:p0"
    eng.upgrade("page@1")
    assert eng.get("page@1", ids[0]) == "r1:p0"


# --- the microblog site at scale --------------------------------------------------------------


def test_microblog_new_post_work_is_bounded(world, monkeypatch):
    # Keys and nonces from a seeded source, so where the posts' keys fall is the same every run:
    # with random ones, the new post starts a page one time in eight or so, and a post that
    # starts a page rightly does more (the page list and two pages' bounds).
    import os
    import random

    monkeypatch.setattr(os, "urandom", random.Random(1).randbytes)
    alice = App(world.identity("alice"), world.fetcher)
    alice.set_profile("Alice")
    for i in range(400):
        alice.post(f"post {i} #t{i % 7}")
    alice.build()
    alice.publish(world.host("alice"))
    alice.post("one more #t3")
    alice.build()
    out = alice.publish(world.host("alice"))
    eng = alice.engine
    html = [p for p in out["written"] if not p.startswith("coulomb/")]
    # the new post's page, the newest feed page (+ index), the tag pages, tags.html, the feeds (Atom,
    # JSON), its page's search shard (+ search.json when it starts a page)
    assert len(html) <= 13, html
    assert len(eng.recomputed) <= 36, eng.recomputed  # pages plus their data memos (card, list, counts)
    # boundary-only pagination: feed-page list wasn't recomputed by a non-boundary post
    pages = alice.engine.get("microblog.pages@1", ["feed"])
    assert 10 <= len(pages) <= 60
    assert eng.verify() == []


def test_shallow_phone_post_reads_a_fraction_of_the_site(world):
    """A shallow phone posting to a 600-post site (every post in one tag, so
    the feed and the tag list are both long) renders exactly the full site
    while holding and reading only the pages it re-renders (design C.D)."""
    from tests.test_multidevice import join, site_on_host

    n = 600
    lap = App(world.identity("alice"), world.fetcher)
    lap.set_profile("Alice")
    for i in range(n):
        lap.post(f"post {i} #all")
    host = world.host("alice")
    lap.repo.sync_publish(world.fetcher, host, render=lambda _r: lap.render(), backoff=0)
    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    for i in range(2):
        papp.post(f"from the phone {i} #all")
        phone.sync_publish(world.fetcher, host, render=lambda _r: papp.render(), backoff=0)
    assert papp._routed()
    held = phone.store.q1("SELECT COUNT(*) FROM entities")[0]
    learned = phone.store.materializer.fetched
    assert held < n // 5 and learned < n // 2, (held, learned)
    lap.repo.refresh(world.fetcher)
    lap.render()
    assert site_on_host(world, "alice") == lap.site_files()
