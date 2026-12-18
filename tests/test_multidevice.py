"""Multi-device builders (v4, design C.D): admin certificates, pull-bump-push
rounds, parallel pushes with and without compare-and-swap, shallow phones that
build and publish, and readers that tolerate sibling checkpoints."""

import re

import pytest

from coulomb import layout
from coulomb.codec import decode, encode
from coulomb.identity import (
    RollbackError,
    make_authority,
    make_envelope,
    verify_identity,
)
from coulomb.repo import Repo, RepoError
from coulomb.sync import ALL
from coulomb.transport import DirTarget

POST = "coulomb.microblog.post@1"


class NoCas(DirTarget):
    """A static host without conditional writes (plain overwrite)."""

    put_if = None


def post(text):
    return {"type": POST, "text": text}


def join(world, owner, name, admin=None):
    """A new device of `owner`'s identity, granted (as a writer + publisher) by `admin`."""
    admin = admin or owner
    d = Repo.join(world.tmp / "devices" / name, owner.iid, owner.envelope_bytes, name, clock=world.clock)
    admin.grant_device(d.device_request())
    world.publish(admin, "alice")
    d.refresh_identity(world.fetcher)
    return d


def live_head(world):
    data = (world.tmp / "hosts" / "alice" / layout.view_head("mine")).read_bytes()
    return decode(data)


def replayed_roots(world, owner, name):
    """Roots a fresh device computes by replaying every published commit:
    what the live head's roots must be."""
    r = Repo.join(world.tmp / "devices" / name, owner.iid, owner.envelope_bytes, name, clock=world.clock)
    r.pull(world.fetcher)
    return r.build(sign=False).roots


def frontier(cp):
    return {w: s for w, s, _ in cp["frontier"]}


# --- admin certificates ---------------------------------------------------------------------------


def test_admin_devices_administer_and_revocation_sticks(world):
    alice = world.identity("alice")
    assert alice.is_admin and alice.keys["admin_cert"] is not None
    world.build_publish(alice, "alice")
    phone = join(world, alice, "phone")
    assert not phone.is_admin
    with pytest.raises(RepoError):
        phone.grant_device({"key": b"\x01" * 32, "label": "x"})
    phone.install_admin(alice.issue_admin(phone.device_request()))
    assert phone.is_admin

    # the phone (no controller key) adds a tablet; its envelope carries its admin cert
    tablet = Repo.join(world.tmp / "devices" / "tablet", alice.iid, alice.envelope_bytes, "tablet", clock=world.clock)
    twid = phone.grant_device(tablet.device_request())
    env = decode(phone.envelope_bytes)
    assert env["admin"]["key"] == phone.device_key
    v = verify_identity(phone.envelope_bytes, alice.iid)
    assert v.signer == phone.device_key and twid in v.writers and tablet.device_key in v.publishers
    assert phone.publishable(layout.IDENTITY)
    world.publish(phone, "alice")
    alice.refresh_identity(world.fetcher)
    assert twid in alice.authority.writers

    # the laptop revokes the phone's admin key (and publisher grant)
    alice.revoke_admin(phone.device_key)
    world.publish(alice, "alice")
    phone.refresh_identity(world.fetcher)
    assert not phone.is_admin and not phone.is_publisher()
    with pytest.raises(RepoError):
        phone.grant_device({"key": b"\x02" * 32, "label": "y"})

    # a revoked admin signing an authority that un-revokes itself: rejected by
    # anyone who saw the revocation, accepted only on first contact (§3)
    cur = alice.authority
    forged = make_authority(alice.iid, cur.gen, cur.rev + 1, cur.locations, cur.writers,
                            {k: sorted(v) for k, v in cur.publishers.items()}, cur.digest, world.clock(),
                            phone._key("publisher"), cur.retired, revoked=())
    env = make_envelope(decode(alice.envelope_bytes)["genesis"], None, forged, phone.keys["admin_cert"])
    with pytest.raises(RollbackError):
        verify_identity(encode(env), alice.iid, alice.store.last_seen(alice.iid))
    assert verify_identity(encode(env), alice.iid).signer == phone.device_key  # first contact

    # a generation bump (recovery keys) voids every admin cert of the old generation
    alice.recover([alice.recovery[0]])
    assert alice.is_admin and alice.keys["admin_cert"]["gen"] == alice.authority.gen


# --- parallel pushes --------------------------------------------------------------------------------


def two_builders(world):
    """alice's laptop (controller, history) and a desktop (history replay), both builders."""
    alice = world.identity("alice")
    world.host("alice")
    for i in range(5):
        alice.create(post(f"old {i}"))
    alice.sync_publish(world.fetcher, world.host("alice"), backoff=0)
    desk = join(world, alice, "desk")
    desk.pull(world.fetcher)
    desk.refresh(world.fetcher)
    return alice, desk


def test_parallel_pushes_converge_without_cas(world):
    alice, desk = two_builders(world)
    host = NoCas(world.tmp / "hosts" / "alice")
    a = alice.create(post("from the laptop"))
    d = desk.create(post("from the desk"))
    pa = alice.prepare_round(world.fetcher)
    pd = desk.prepare_round(world.fetcher)
    assert pa["checkpoint"]["seq"] == pd["checkpoint"]["seq"] and pa["digest"] != pd["digest"]  # siblings
    assert alice.push_round(host, pa)["head_written"]
    assert desk.push_round(host, pd)["head_written"]  # plain overwrite: the desk's sibling is live
    assert not alice.confirm_round(world.fetcher, host, pa)["confirmed"]  # our head was replaced
    cd = desk.confirm_round(world.fetcher, host, pd)
    assert not cd["confirmed"] and "ahead" in cd["reason"]  # the laptop's commit isn't covered
    alice.sync_publish(world.fetcher, host, backoff=0)
    desk.sync_publish(world.fetcher, host, backoff=0)
    head = live_head(world)
    assert frontier(head)[alice.keys["wid"]] == alice.store.head_seq(alice.iid, alice.keys["wid"])
    assert frontier(head)[desk.keys["wid"]] == desk.store.head_seq(alice.iid, desk.keys["wid"])
    assert head["roots"] == replayed_roots(world, alice, "replay")
    for dev in (alice, desk):
        dev.refresh(world.fetcher)
        assert dev.get(a).live and dev.get(d).live


def test_parallel_pushes_with_cas_lose_cleanly(world):
    alice, desk = two_builders(world)
    host = world.host("alice")  # DirTarget: put_if under a lock
    alice.create(post("from the laptop"))
    desk.create(post("from the desk"))
    pa = alice.prepare_round(world.fetcher)
    pd = desk.prepare_round(world.fetcher)
    assert alice.push_round(host, pa)["head_written"]
    lost = desk.push_round(host, pd)
    assert not lost["head_written"] and lost["reason"] == "head changed"
    assert alice.confirm_round(world.fetcher, host, pa)["confirmed"] is False  # the desk's commit is ahead
    rep = desk.sync_publish(world.fetcher, host, backoff=0)
    assert rep["rounds"] == 1
    alice.sync_publish(world.fetcher, host, backoff=0)
    assert live_head(world)["roots"] == replayed_roots(world, alice, "replay")


def test_readers_tolerate_sibling_heads(world):
    alice, desk = two_builders(world)
    bob = world.identity("bob")
    bob.follow(alice.iid, [world.url("alice")], [ALL])
    host = NoCas(world.tmp / "hosts" / "alice")
    alice.create(post("laptop"))
    desk.create(post("desk"))
    pa, pd = alice.prepare_round(world.fetcher), desk.prepare_round(world.fetcher)
    alice.push_round(host, pa)
    bob.sync(world.fetcher)  # sees the laptop's sibling
    desk.push_round(host, pd)
    assert bob.sync(world.fetcher)[alice.iid].unchanged  # the desk's sibling is not newer, not an error
    desk.sync_publish(world.fetcher, host, backoff=0)
    alice.sync_publish(world.fetcher, host, backoff=0)
    bob.sync(world.fetcher)
    texts = {e.record["text"] for e in (bob.store.entity(x) for (x,) in bob.store.q(
        "SELECT id FROM entities WHERE owner=?", alice.iid)) if e.live and "text" in e.record}
    assert {"laptop", "desk"} <= texts


# --- shallow phones build too -----------------------------------------------------------------------


def test_shallow_phone_builds_and_publishes(world):
    alice = world.identity("alice")
    host = world.host("alice")
    posts = [alice.create(post(f"post {i} #old")) for i in range(40)]
    alice.sync_publish(world.fetcher, host, backoff=0)
    phone = join(world, alice, "phone")
    phone.bootstrap(world.fetcher)
    held = [phone.store.entity(x) for (x,) in phone.store.q("SELECT id FROM entities")]
    assert [e.type for e in held] == ["coulomb.keyring@1"] * 2  # nothing yet but the box and own box keys delivered to it
    assert phone.box_keyring() == alice.box_keyring()

    new = phone.create(post("hello from the phone"))
    phone.edit(posts[3], post("post 3, edited on the phone"))
    phone.delete(posts[5])
    rep = phone.sync_publish(world.fetcher, host, backoff=0)
    assert rep["rounds"] == 1
    head = live_head(world)
    assert frontier(head)[phone.keys["wid"]] == 1  # three writes before a publish: one commit
    assert head["roots"] == replayed_roots(world, alice, "replay1")  # path-local tree updates are exact
    held = phone.store.q1("SELECT COUNT(*) FROM entities")[0]
    assert held <= 5  # it touched three entities (plus its keyring)
    # the deleted post's payload left the host, but only after the confirmed round
    assert not (world.tmp / "hosts" / "alice" / layout.obj(posts[5])).exists()

    # the laptop catches up: pulling the phone's commits gives exactly the head's state
    alice.refresh(world.fetcher)
    assert alice.get(new).live and alice.get(posts[5]).entry["s"] == "del"
    r = alice.build()
    assert r.checkpoint["roots"] == head["roots"]

    # and the laptop posts again; the phone merges that head before its next round
    alice.create(post("laptop again"))
    alice.sync_publish(world.fetcher, host, backoff=0)
    phone.edit(new, post("hello again from the phone"))
    phone.sync_publish(world.fetcher, host, backoff=0)
    assert live_head(world)["roots"] == replayed_roots(world, alice, "replay2")


def test_shallow_phone_races_the_laptop(world):
    alice = world.identity("alice")
    host = NoCas(world.tmp / "hosts" / "alice")
    world.host("alice")
    posts = [alice.create(post(f"post {i}")) for i in range(20)]
    alice.sync_publish(world.fetcher, host, backoff=0)
    phone = join(world, alice, "phone")
    phone.bootstrap(world.fetcher)

    for rnd in range(3):
        # both edit the same post and each add one, then push in parallel
        alice.edit(posts[0], post(f"laptop edit {rnd}"))
        alice.create(post(f"laptop {rnd}"))
        phone.edit(posts[0], post(f"phone edit {rnd}"))
        phone.create(post(f"phone {rnd}"))
        first, second = (alice, phone) if rnd % 2 else (phone, alice)
        p1, p2 = first.prepare_round(world.fetcher), second.prepare_round(world.fetcher)
        first.push_round(host, p1)
        second.push_round(host, p2)  # overwrites: a sibling that lacks the other's commits
        for dev in (first, second):
            dev.sync_publish(world.fetcher, host, backoff=0)
        head = live_head(world)
        assert head["roots"] == replayed_roots(world, alice, f"replay{rnd}")
        for dev in (alice, phone):  # every commit of both devices is covered
            assert frontier(head)[dev.keys["wid"]] == dev.store.head_seq(alice.iid, dev.keys["wid"])
        alice.refresh(world.fetcher)
        phone.refresh(world.fetcher)
        assert alice.get(posts[0]).entry == phone.get(posts[0]).entry  # one winner, by precedence


# --- a shallow phone renders the site (routes, on-demand reads) -------------------------------------


def site_on_host(world, name):
    root = world.tmp / "hosts" / name
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
            if p.is_file() and not str(p.relative_to(root)).startswith(("coulomb/", ".coulomb"))}


def differing(got: dict, want: dict) -> list[str]:
    """The paths whose files differ, a page's header aside: it's who the site was when the
    page was drawn (microblog.views.site_me), so it may be older on one device than another."""
    def body(b):
        return re.sub(rb'<header class="site[^>]*>.*?</header>', b"", b, count=1, flags=re.DOTALL) if b is not None else None
    return sorted(p for p in set(got) | set(want) if body(got.get(p)) != body(want.get(p)))


def test_shallow_phone_renders_exactly_the_full_site(world):
    import random

    from microblog import schema
    from microblog.app import App

    rng = random.Random(7)
    lap = App(world.identity("alice"), world.fetcher)
    bob = App(world.identity("bob"), world.fetcher)
    lap.set_profile("Alice", "bio")
    bob.set_profile("Bob")
    host = world.host("alice")
    render = (lambda app: lambda _repo: app.render())
    posts = [lap.post(f"post {i} #t{i % 3}") for i in range(120)]
    lap.repo.sync_publish(world.fetcher, host, render=render(lap), backoff=0)
    bob.follow(lap.me, world.url("alice"))
    bob.sync()
    bob.post("hi", reply_to=posts[-2])
    bob.like(posts[-1])
    bob.build()
    bob.publish(world.host("bob"))

    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    papp.follow(bob.me, world.url("bob"))
    mine = []
    for rnd in range(6):
        papp.sync()
        ops = []
        for _ in range(3):
            op = rng.random()
            ops.append(round(op, 2))
            if op < 0.35 or not mine:
                mine.append(papp.post(f"phone {rnd} #t{rng.randrange(5)}"))
            elif op < 0.5:  # a reply to one of mine (replies too: threads nest)
                mine.append(papp.post(f"re {rnd} #t{rng.randrange(5)}", reply_to=rng.choice(mine)))
            elif op < 0.6:
                papp.repo.edit(mine[-1], schema.post(f"edited {rnd} #t{rng.randrange(5)}", None, None, None, [], []))
            elif op < 0.75:
                papp.repo.delete(mine.pop(rng.randrange(len(mine))))
            elif op < 0.85:
                papp.repo.delete(posts.pop(rng.randrange(len(posts))))  # an old post, never held before
            elif op < 0.92:
                papp.like(rng.choice(posts))
            else:
                papp.react(rng.choice(mine), rng.choice("👍🎉"))
        phone.sync_publish(world.fetcher, host, render=render(papp), backoff=0)
        assert papp._routed()  # never fell back to the whole site
        lap.repo.refresh(world.fetcher)
        lap.sync()
        lap.render()
        got, want = site_on_host(world, "alice"), lap.site_files()
        bad = differing(got, want)
        assert not bad, (f"round {rnd}", ops, [(p, p in got, p in want) for p in bad])
        bob.sync()  # bob answers deep in a thread: the phone's next sync must re-render the pages above it
        if mine:
            bob.post(f"bob {rnd}", reply_to=mine[-1])
            bob.react(mine[0], "🔥")
            bob.build()
            bob.publish(world.host("bob"))
    nested = [p for p, v in want.items() if b"<div class=replies>" in v and b"bob " in v]
    assert nested  # (threads did nest, with bob's replies in them)


@pytest.mark.parametrize("apart", [False, True])
def test_shallow_phone_renders_articles_exactly(world, apart):
    """Articles on a shallow device: the Articles section (articles.html and its pages) and its
    tab in the headers; each change rendered by routes alone, to exactly what a full render
    gives, the last article's going too (articles.html stays: older pages' tabs link to it).
    `apart`: the articles kept out of the Posts (then the Articles list carries their pages,
    and their search shards, a chain of its own)."""
    import json

    from microblog.app import App
    from microblog.views import post_path

    lap = App(world.identity("alice"), world.fetcher)
    lap.set_profile("Alice", "bio")
    if apart:
        lap.set_articles_in_posts(False)
    host = world.host("alice")
    render = (lambda app: lambda _repo: app.render())
    for i in range(20):
        lap.post(f"post {i} #t{i % 2}")
    first = [lap.article(f"Old {i}", f"Old words {i}.") for i in range(2)]
    lap.repo.sync_publish(world.fetcher, host, render=render(lap), backoff=0)

    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    arts = list(first)

    def check(label):
        lap.repo.refresh(world.fetcher)
        lap.sync()
        lap.render()
        got, want = site_on_host(world, "alice"), lap.site_files()
        bad = differing(got, want)
        assert not bad, (label, [(p, p in got, p in want) for p in bad])
        assert "articles.html" in want and (b">Articles</a>" in want["index.html"]) == bool(arts)
        posts = b"".join(v for p, v in want.items() if p == "index.html" or p.startswith("page/"))
        assert (b"words" in posts) == (bool(arts) and not apart)  # (an article's text: in the Posts or not)
        assert (b"words" in want["feed.xml"]) == (bool(arts) and not apart) and b"post " not in want["articles.xml"]
        assert (b"words" in want["articles.xml"]) == bool(arts)
        idx = json.loads(want["search.json"])
        assert ("articles" in idx) == apart
        shards = [p for p in want if p.startswith("search/articles/")]
        assert bool(shards) == (apart and bool(arts))
        for eid in arts:  # (each article's page, whichever list carries it)
            assert post_path(eid) in want
        return want

    for rnd, op in enumerate(["add", "post", "edit", "del"] + ["add"] * 18 + ["del", "edit"]):
        papp.sync()
        if op == "add":
            arts.append(papp.article(f"Article {rnd}", f"Long words {rnd}.\n\n## More\n\nAnd more #t{rnd % 2}."))
        elif op == "post":
            papp.post(f"a post {rnd}")
        elif op == "edit":
            papp.edit_post(arts[-1], title=f"Renamed {rnd}")
        else:
            papp.repo.delete(arts.pop(0))
        phone.sync_publish(world.fetcher, host, render=render(papp), backoff=0)
        assert papp._routed(), (rnd, op)
        want = check(f"round {rnd} {op}")
    assert any(p.startswith("articles/") for p in want)  # (the section did page)

    for eid in arts[:]:  # (the last one goes: the section, and its tab everywhere)
        papp.repo.delete(eid)
        arts.remove(eid)
    phone.sync_publish(world.fetcher, host, render=render(papp), backoff=0)
    assert papp._routed()
    want = check("none left")
    assert not any(p.startswith("articles/") for p in want) and b"No articles yet." in want["articles.html"]


def test_a_profile_change_renders_only_what_follows_it(world):
    """Who the site is (name, bio, picture) is in every page's header, but a change to it
    re-renders only the lists' newest pages, the feeds and style.css (the picture: every page
    draws it from there); other pages keep what they had until drawn again for another reason."""
    from microblog.app import App

    from .test_look import png

    lap = App(world.identity("alice"), world.fetcher)
    lap.set_profile("Alice", "first bio")
    host = world.host("alice")
    for i in range(40):
        lap.post(f"post {i} #t{i % 3}")
    world.publish_app(lap, "alice")
    before = site_on_host(world, "alice")
    lap.set_profile("Alicia", "second bio", png(8, 8))
    world.publish_app(lap, "alice")
    after = site_on_host(world, "alice")
    changed = sorted(p for p in after if after[p] != before.get(p) and not p.startswith("coulomb/"))
    assert changed == ["articles.html", "articles.json", "articles.xml", "feed.json", "feed.xml", "index.html",
                       "style.css", "tags.html"], changed
    assert b"Alicia" in after["index.html"] and b"second bio" in after["index.html"]
    old = next(p for p in after if p.startswith("page/"))
    assert b"Alice" in after[old] and b"Alicia" not in after[old]  # (as it was drawn)
    assert b'<span class="avatar me av56"' in after[old] and b"<img class=avatar" not in after[old]
    css = after["style.css"].decode()
    assert "span.avatar.me{background-image:url(" in css and "data:image/svg" not in css
    pic = css.split("span.avatar.me{background-image:url(\"")[1].split("\"")[0]
    assert (world.hosts["alice"].root / pic).read_bytes()[:4] == b"\x89PNG"  # (the picture's published there)

    phone = join(world, lap.repo, "phone")  # (a shallow device: routes alone)
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    papp.sync()
    papp.set_profile("Ally")
    phone.sync_publish(world.fetcher, host, render=lambda _r: papp.render(), backoff=0)
    assert papp._routed()
    lap.repo.refresh(world.fetcher)
    lap.sync()
    lap.render()
    got, want = site_on_host(world, "alice"), lap.site_files()
    bad = sorted(p for p in set(got) | set(want) if got.get(p) != want.get(p))
    assert not bad, bad
    assert b"Ally" in got["index.html"] and b"Ally" not in got[old]


def test_articles_kept_apart_on_the_site_and_in_readers_apps(world):
    """Keeping articles out of the Posts: the site's Posts, feeds and search change all at once
    (and back); a reader's app shows them as the site does (their Posts, and Home, without
    them; Articles, everyone's, with them)."""
    import json

    from coulomb.ids import object_text
    from microblog.app import App
    from microblog.views import post_path

    a, b = App(world.identity("alice"), world.fetcher), App(world.identity("bob"), world.fetcher)
    a.set_profile("Alice")
    b.set_profile("Bob")
    posts = [a.post(f"post {i}") for i in range(20)]
    art = a.article("An essay", "Long words.")
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")
    assert b"Long words" in site["index.html"] and "articles" not in json.loads(site["search.json"])
    assert a.articles_in_posts()

    eid = a.set_articles_in_posts(False)
    assert a.set_articles_in_posts(False) == eid and not a.articles_in_posts()  # (one record, edited)
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")
    assert not differing(site, a.site_files())  # (and nothing of the old layout left over)
    assert b"Long words" not in site["index.html"] and b"Long words" in site["articles.html"]
    assert b"Long words" not in site["feed.xml"] and b"Long words" in site["articles.xml"]
    assert post_path(art) in site and post_path(posts[0]) in site
    idx = json.loads(site["search.json"])
    assert b"Long words" in site[idx["articles"]] and b"Long words" not in site[idx["newest"]]

    b.follow(a.me, world.url("alice"))
    b.sync()
    assert not b.articles_in_posts(a.me)
    home = [c["id"] for c in b.view(["home"])["cards"]]
    theirs, _ = b.page_by(a.me)
    arts = [c["id"] for c in b.view(["articles"])["cards"]]
    assert object_text(art) not in home and art not in theirs and object_text(art) in arts
    assert object_text(posts[-1]) in home and posts[-1] in theirs
    assert b.page_by(a.me, articles=True)[0] == [art]

    a.set_articles_in_posts(True)  # (and back)
    world.publish_app(a, "alice")
    site = site_on_host(world, "alice")
    assert b"Long words" in site["index.html"] and "articles" not in json.loads(site["search.json"])
    assert not any(p.startswith("search/articles/") for p in site)
    b.sync()
    assert object_text(art) in [c["id"] for c in b.view(["home"])["cards"]] and art in b.page_by(a.me)[0]


def test_home_reads_articles_no_further_than_its_page(world):
    """Home skips the articles of those who keep them apart, reading them no further back than
    the page's last post; a refresh with nothing new keeps what was read."""
    from coulomb.index import time_prefix
    from microblog.app import App
    from microblog.schema import ARTICLE

    a, b = App(world.identity("alice"), world.fetcher), App(world.identity("bob"), world.fetcher)
    a.set_profile("Alice")
    b.set_profile("Bob")
    b.set_articles_in_posts(False)
    for i in range(30):
        b.article(f"apart {i}", "x")
    world.publish_app(b, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    posts = [a.post(f"post {i}") for i in range(10)]

    seen, rng = [], a.store.range

    def counting(map_, lo=None, hi=None, **kw):
        out = rng(map_, lo, hi, **kw)
        seen.extend(k for k, _ in out if k.startswith(time_prefix(ARTICLE)))
        return out
    a.store.range = counting
    got, before = a.home_page(4)
    assert got == posts[::-1][:4] and before is not None and not seen  # (all older than the page)
    a.store.range = rng

    a.engine.refresh()
    a.engine.get("microblog.site-prefs@1", b.me)
    fresh = dict(a.engine._fresh)
    a.engine.refresh()
    assert fresh and a.engine._fresh == fresh  # (nothing new: kept)
