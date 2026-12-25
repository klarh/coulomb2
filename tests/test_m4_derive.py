"""M4: unified incremental derivation, retraction, strict no-op, stable pages."""

import math

from coulomb.derive import Engine
from coulomb.ids import ckey, split_oid
from coulomb.pages import paginate
from coulomb.index import links_prefix
from coulomb.repo import publish_files
from coulomb.store import Store
from coulomb.sync import ALL, Selection, follow, sync_source
from coulomb.transport import DirTarget
from mini_site import POST, make_engine, post_path

from .conftest import POST as POST_T

assert POST == POST_T


def _site(world, repo, name="site"):
    eng = make_engine(repo.store, page_target=8)
    target = DirTarget(world.tmp / name)
    return eng, target


def render(repo, eng, target):
    files = eng.outputs("mb.site@1")
    return publish_files(repo.store, target, files), files


def test_new_reply_invalidates_previously_empty_query(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    p42 = alice.create({"type": POST, "text": "post 42"})
    other = alice.create({"type": POST, "text": "another"})
    alice.build()
    eng, target = _site(world, alice)
    render(alice, eng, target)
    assert "<section class=replies></section>" in (target.root / post_path(p42)).read_text()

    reply = bob.create({"type": POST, "text": "a reply!", "links": [["reply", p42]]})
    world.build_publish(bob, "bob")
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    alice.sync(world.fetcher)
    out, _ = render(alice, eng, target)
    assert ("mb.post@1", p42) in eng.recomputed  # the empty "replies to p42" range changed
    assert not any(r == "mb.post@1" and k == other for r, k in eng.recomputed)
    assert "a reply!" in (target.root / post_path(p42)).read_text()
    assert post_path(other) not in out["written"]

    # delete retracts the reply from the thread and removes its page
    bob.delete(reply)
    world.build_publish(bob, "bob")
    alice.sync(world.fetcher)
    out, _ = render(alice, eng, target)
    assert "a reply!" not in (target.root / post_path(p42)).read_text()
    assert post_path(reply) in out["deleted"]
    assert not (target.root / post_path(reply)).exists()


def test_strict_noop(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    for i in range(30):
        alice.create({"type": POST, "text": f"post {i}"})
    alice.build()
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    world.build_publish(bob, "bob")
    alice.sync(world.fetcher)
    eng, target = _site(world, alice)
    render(alice, eng, target)
    # unrelated source activity advances Bob's frontier but changes nothing selected
    bob.create({"type": POST, "text": "unrelated"})
    world.build_publish(bob, "bob")
    alice.sync(world.fetcher)
    alice.build()
    out, _ = render(alice, eng, target)
    assert out == {"written": [], "deleted": [], "gone": []}
    assert eng.recomputed == []
    # nothing at all changed: still nothing to do
    out, _ = render(alice, eng, target)
    assert out == {"written": [], "deleted": [], "gone": []}


def test_pagination_is_locally_stable(world):
    alice = world.identity("alice")
    base = world.clock.t
    for i in range(200):
        alice.create({"type": POST, "text": f"post {i}"}, at=base + 1000 * i)
    alice.build()
    eng, target = _site(world, alice)
    _, files1 = render(alice, eng, target)
    pages1 = {p for p in files1 if p.startswith("feed/")}
    assert len(pages1) > 10
    # backdated insert lands in a historical page
    new = alice.create({"type": POST, "text": "backdated"}, at=base + 1000 * 50 + 1)
    alice.build()
    out, files2 = render(alice, eng, target)
    pages2 = {p for p in files2 if p.startswith("feed/")}
    changed_pages = [p for p in out["written"] if p.startswith("feed/")]
    # Locality: only pages within the *natural run* (between two content-defined
    # boundaries) containing the new key change -- one page, or several when the
    # max-size cap split a long run -- plus one neighbor whose nav link changed.
    new_key = ckey(POST, alice.get(new).created, *split_oid(new))
    old_keys = [k for k, _ in alice.store.range("time") if k != new_key]
    runs = paginate(old_keys, 8, 1, 10**9)
    run = next((r for r in runs if r[-1] > new_key), runs[-1])
    # pages covering the run after the insert (a boundary key splits it: +1),
    # plus the two neighbors whose nav links may change (page_target 8 -> max 24)
    bound = math.ceil((len(run) + 1) / 24) + 1 + 2
    assert len(changed_pages) <= bound
    assert len(pages1 ^ pages2) <= bound
    rendered_pages = [k for r, k in eng.recomputed if r == "mb.feed-page@1"]
    assert len(rendered_pages) <= bound
    assert len(pages2) > 10 and len(rendered_pages) < len(pages2) / 3


def test_convergence_regardless_of_order(world):
    alice, bob, carol = world.identity("alice"), world.identity("bob"), world.identity("carol")
    a = alice.create({"type": POST, "text": "a"})
    for who, name in ((bob, "bob"), (carol, "carol")):
        for i in range(5):
            who.create({"type": POST, "text": f"{name} {i}", "links": [["reply", a]]})
        world.build_publish(who, name)
    outs = []
    for order in (("bob", "carol"), ("carol", "bob")):
        st = Store()
        repos = {"bob": bob, "carol": carol}
        for n in order:
            follow(st, repos[n].iid, [world.url(n)], [ALL])
            sync_source(st, repos[n].iid, world.fetcher)
        eng = make_engine(st, page_target=4)
        files = eng.outputs("mb.site@1")
        outs.append((files, {m: st.build_root(m) for m in st.rules}))
    assert outs[0] == outs[1]


def test_engine_basics(world):
    st = Store()
    eng = Engine(st)
    calls = []

    @eng.rule("count@1")
    def count(ctx, prefix):
        calls.append(prefix)
        return len(ctx.range("time"))

    @eng.rule("label@1")
    def label(ctx, _):
        n = ctx.get("count@1", b"")
        return "many" if n > 2 else "few"

    @eng.rule("top@1")
    def top(ctx, _):
        calls.append("top")
        return ctx.get("label@1") + "!"

    eng.refresh()
    assert eng.get("top@1") == "few!"
    alice = world.identity("alice")
    st2 = alice.store
    eng2 = Engine(st2, eng.rules)
    eng2.refresh()
    assert eng2.get("top@1") == "few!"
    alice.create({"type": POST, "text": "1"})
    alice.build()
    calls.clear()
    eng2.refresh()
    assert eng2.get("top@1") == "few!"
    assert calls == [b""]  # count recomputed; label unchanged => top cut off
    for i in range(3):
        alice.create({"type": POST, "text": f"x{i}"})
    alice.build()
    eng2.refresh()
    assert eng2.get("top@1") == "many!"
