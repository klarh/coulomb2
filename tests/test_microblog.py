"""The Twitter-like app (microblog/) end to end on top of the core."""

import pytest

from coulomb.ids import object_text
from microblog import schema
from microblog.app import DAY_MS, App
from microblog.text import render_text
from microblog.views import post_path, tag_slug


@pytest.fixture
def ab(world):
    alice = App(world.identity("alice"), world.fetcher)
    bob = App(world.identity("bob"), world.fetcher)
    alice.set_profile("Alice", "writes about #coulomb")
    bob.set_profile("Bob")
    return world, alice, bob


def page(world, name, path):
    return (world.hosts[name].root / path).read_text()


def test_post_reply_like_notifications_and_site(ab):
    world, alice, bob = ab
    p = alice.post("hello #Coulomb world")
    assert schema.link_targets(alice.store.entity(p).record, "tag") == ["coulomb"]
    world.publish_app(alice, "alice")

    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    assert [e.id for e in bob.timeline()] == [p]
    r = bob.post("hi alice!", reply_to=p)
    bob.like(p)
    assert bob.like(p) == bob.like(p)  # idempotent
    world.publish_app(bob, "bob")

    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    kinds = sorted(n.kind for n in alice.notifications())
    assert kinds == ["like", "reply"]  # bob's follow is private (in his box): no notification
    bob.set_public_follows(True)  # "publish who I follow"
    world.publish_app(bob, "bob")
    alice.sync()
    kinds = sorted(n.kind for n in alice.notifications())
    assert kinds == ["follow", "like", "reply"]
    anc, post, replies = alice.thread(r)
    assert anc == [p] and [x.id for x in alice.thread(p)[2]] == [r]

    world.publish_app(alice, "alice")
    home = page(world, "alice", "index.html")
    assert "Alice" in home and "hello" in home and 'href="tag/coulomb.html"' in home
    pp = page(world, "alice", post_path(p))
    assert "hi alice!" in pp and "❤️ 1<" in pp and "1 reply<" in pp
    assert 'href="../style.css"' in pp  # relative links: works under any path prefix
    assert "Content-Security-Policy" in pp and pp.count("<script") == 1  # (site.js alone: no inline script)
    assert '<script defer src="../site.js"></script>' in pp
    assert "hello" in page(world, "alice", f"tag/{tag_slug('coulomb')}.html")
    assert object_text(p) in page(world, "alice", "feed.xml")
    # Bob's reply card links back to Bob's site (location from Alice's follow record)
    assert world.url("bob") + post_path(r) in pp


def test_incremental_publish_touches_only_affected_pages(ab):
    world, alice, bob = ab
    posts = [alice.post(f"post {i}") for i in range(200)]
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    bob.like(posts[10])  # an old post: ~190 newer posts, so not on the newest page
    world.publish_app(bob, "bob")
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    out = world.publish_app(alice, "alice")
    html = [p for p in out["written"] if p.endswith(".html")]
    # the liked post's page, and the one feed page showing it -- not the other 199 posts
    assert post_path(posts[10]) in html
    assert len([p for p in html if p.startswith("post/")]) == 1
    assert len([p for p in html if p.startswith("page/")]) == 1
    assert "index.html" not in html  # newest page unaffected by a like on an old post
    # nothing changed -> nothing written
    alice.sync()
    out = world.publish_app(alice, "alice")
    assert not [p for p in out["written"] if not p.startswith("coulomb/")]


def test_deletes_and_unlikes_propagate(ab):
    world, alice, bob = ab
    p = alice.post("original")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    r = bob.post("a reply I will regret", reply_to=p)
    bob.like(p)
    world.publish_app(bob, "bob")
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    world.publish_app(alice, "alice")
    assert "regret" in page(world, "alice", post_path(p))

    bob.delete(r)
    bob.unlike(p)
    world.publish_app(bob, "bob")
    rep = alice.sync()[bob.me]
    assert r in rep.deleted
    world.publish_app(alice, "alice")
    pp = page(world, "alice", post_path(p))
    assert "regret" not in pp and "❤️" not in pp and "repl" not in pp
    assert not [n for n in alice.notifications() if n.kind in ("reply", "like")]


def test_repost_and_quote(ab):
    world, alice, bob = ab
    p = alice.post("quotable")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    bob.repost(p)
    q = bob.post("so true", quote=p)
    world.publish_app(bob, "bob")
    feed = "".join(f.read_text() for f in (world.hosts["bob"].root / "page").glob("*.html"))
    assert "↻ Bob reposted" in feed and "quotable" in feed and "so true" in feed
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    assert {n.kind for n in alice.notifications()} >= {"repost", "quote"}
    world.publish_app(alice, "alice")
    assert "1 repost<" in page(world, "alice", post_path(p))
    bob.unrepost(p)
    world.publish_app(bob, "bob")
    feed = "".join(f.read_text() for f in (world.hosts["bob"].root / "page").glob("*.html"))
    assert "reposted" not in feed
    assert q in [e.id for e in bob.timeline()]


def test_recent_window_follow(ab):
    world, alice, bob = ab
    now = world.clock.t
    old = alice.repo.create(schema.post("ancient history"), at=now - 30 * DAY_MS)
    new = alice.post("fresh")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"), recent_days=7)
    bob.sync()
    held = {e.id for e in bob.timeline()}
    assert new in held and old not in held
    assert bob.name(alice.me) == "Alice"  # profiles are synced regardless of window
    # replies to me are synced even if old
    b = bob.post("bob's old post")
    world.publish_app(bob, "bob")
    alice.follow(bob.me, world.url("bob"), recent_days=7)
    alice.sync()
    reply = alice.repo.create(schema.post("old reply", reply_to=b), at=now - 20 * DAY_MS)
    world.publish_app(alice, "alice")
    bob.sync()
    assert any(n.entity.id == reply for n in bob.notifications())


def test_follows_replicate_to_subscriptions(ab):
    """Follow records are the source of truth; sync() derives subscriptions."""
    world, alice, bob = ab
    alice.post("x")
    world.publish_app(alice, "alice")
    bob.repo.create(schema.follow(alice.me, [world.url("alice")]))  # e.g. made on another device
    assert alice.me in bob.following()
    bob.sync()
    assert bob.timeline()
    bob.unfollow(alice.me)
    bob.sync()
    assert not bob.following() and not [e for e in bob.timeline() if e.owner == alice.me]


def test_text_rendering_is_escaped():
    out = render_text('<script>alert(1)</script> **b** *e* `<i>` https://x.example/a?b=1&c="2" #tag',
                      lambda t: f"tag/{t}.html")
    assert "<script" not in out and "&lt;script&gt;" in out
    assert "<strong>b</strong>" in out and "<em>e</em>" in out and "<code>&lt;i&gt;</code>" in out
    assert 'href="https://x.example/a?b=1&amp;c=' in out and 'href="tag/tag.html"' in out
    # only http(s) URLs ever become links; anything else stays inert text
    assert "<a" not in render_text("[x](javascript:alert(1)) javascript:alert(1) data:text/html,<b>")


def test_a_markdown_subset_built_from_escaped_text():
    from microblog.text import render_text

    out = render_text("> said **this**\n> and more\n\n- one\n- *two*\n1. first\n\n```\n<b>raw</b> **not bold**\n```\n"
                      "[a link](https://example.org/x) ~~gone~~ #tag", lambda t: "/tag/" + t)
    assert "<blockquote><p>said <strong>this</strong><br>and more</p></blockquote>" in out
    assert "<ul><li>one</li><li><em>two</em></li></ul><ol><li>first</li></ol>" in out
    assert "<pre><code>&lt;b&gt;raw&lt;/b&gt; **not bold**</code></pre>" in out
    assert '<a href="https://example.org/x" rel="nofollow noopener noreferrer">a link</a>' in out
    assert "<del>gone</del>" in out and '<a class=tag href="/tag/tag">#tag</a>' in out
    for evil in ("[x](javascript:alert(1))", "[<img src=x onerror=1>](https://e.org/)", '[x](https://e.org/"onclick=1)',
                 "> " * 50 + "deep", "<script>alert(1)</script>"):
        html = render_text(evil)
        assert "<script" not in html and "<img" not in html and "javascript:" not in html.split('href="')[-1][:12]
        assert 'onclick=1"' not in html and html.count("<blockquote>") <= 3


def test_search_shards_chain_and_change_one_at_a_time(ab):
    import json

    world, alice, _ = ab
    posts = [alice.post(f"note {i} #t{i % 3}") for i in range(70)]
    world.publish_app(alice, "alice")
    shard, found = json.loads(page(world, "alice", "search.json"))["newest"], []
    while shard:
        got = json.loads(page(world, "alice", shard))
        found += [p[0] for p in got["posts"]]
        shard = got["older"]
    assert found == [post_path(p) for p in reversed(posts)]  # (every post once, newest first)
    alice.post("one more")
    changed = alice.render()
    shards = [p for p in changed if p.startswith("search/")]
    assert 1 <= len(shards) <= 2  # (its page's; and the one before, when the post starts a page)


def test_mentions_by_name(ab):
    world, alice, bob = ab
    bob.follow(alice.me, world.url("alice"))
    alice.follow(bob.me, world.url("bob"))
    p = alice.post("hi @Bob and @nobody, mail a@bob.example #x")
    rec = alice.store.entity(p).record
    assert schema.link_targets(rec, "mention") == [bob.me] and rec["handles"] == {"bob": bob.me}
    world.publish_app(alice, "alice")
    pp = page(world, "alice", post_path(p))
    assert f'<a class="mention h-card u-url" href="{world.url("bob")}">@Bob</a>' in pp
    assert "@nobody" in pp and 'href="mailto' not in pp and "a@bob.example" in pp  # (neither is a mention)
    bob.sync()
    assert [n.kind for n in bob.notifications()] == ["mention"]

    bob.set_profile("Robert")  # (names change; what the post meant doesn't)
    world.publish_app(bob, "bob")
    alice.sync()
    alice.edit_post(p, "hi again @bob")
    assert alice.store.entity(p).record["handles"] == {"bob": bob.me}
    assert alice.resolve_mentions("@robert")[0] == [bob.me]  # (his new name answers too)


def test_ambiguous_and_whole_identity_mentions(world):
    from coulomb.ids import identity_text

    alice, bob, carol = (App(world.identity(n), world.fetcher) for n in ("alice", "bob", "carol"))
    bob.set_profile("Bob")
    carol.set_profile("bob")  # (answers to "bob" too: so nobody does)
    for x in (bob, carol):
        x.build()
        x.publish(world.host(x.repo.authority.locations[0].split("//")[1].split(".")[0]))
        alice.follow(x.me, x.repo.authority.locations[0])
    alice.sync()
    assert alice.resolve_mentions("@bob") == ([], {})
    assert alice.resolve_mentions("@carol") == ([carol.me], {"carol": carol.me})
    whole = "@" + identity_text(bob.me)
    p = alice.post(f"hello {whole}")
    assert schema.link_targets(alice.store.entity(p).record, "mention") == [bob.me]
    alice.build()
    alice.publish(world.host("alice"))
    assert f'href="{world.url("bob")}">{whole}</a>' in page(world, "alice", post_path(p))


def test_feeds_carry_replies_under_their_posts(ab):
    """A feed's posts each with their newest replies nested under them
    (FEED_WIDTH a level, FEED_DEPTH deep); a reply already under a post on
    the page isn't shown again on its own."""
    from microblog.render import FEED_DEPTH, FEED_WIDTH

    _, alice, _ = ab
    p = alice.post("a post")
    for i in range(FEED_WIDTH + 2):
        alice.post(f"reply {i}", reply_to=p)
    rs = alice.engine.get("microblog.replies@1", p)  # (oldest first: posts in the same millisecond, by id)
    chain = [rs[-1]]
    for i in range(FEED_DEPTH):
        chain.append(alice.post(f"deeper {i}", reply_to=chain[-1]))
    ts = alice.view(["home"])["threads"]  # (a site page may split them: then each reply shows on its own)
    assert [t["card"]["id"] for t in ts] == [object_text(p)]  # (its replies: under it, not on their own)
    t = ts[0]
    assert t["rest"] == 2 and [n["card"]["id"] for n in t["replies"]] == [object_text(r) for r in rs[-FEED_WIDTH:]]
    node = t["replies"][-1]
    for _ in range(FEED_DEPTH - 1):
        node = node["replies"][0]
    assert node["replies"] == [] and node["more"]  # (deeper: on the reply's own page)


def test_cards_drawn_elsewhere_get_what_i_hold(ab):
    """with_mine: a card another reader drew (the server's directory) quoting or reposting a post
    it doesn't hold -- someone followed from elsewhere -- shows that post as my store has it."""
    world, alice, bob = ab
    p = alice.post("from my other site")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    gone = {"id": object_text(p), "owner": "x", "state": "missing"}
    drawn = {"id": "c1oother", "state": "ok", "quote": dict(gone),
             "replies": [{"kind": "repost", "state": "ok", "target": dict(gone)}]}
    bob.with_mine(drawn)
    assert drawn["quote"]["state"] == "ok" and drawn["quote"]["text"] == "from my other site"
    assert drawn["replies"][0]["target"]["state"] == "ok"
    elsewhere = {"quote": {"id": object_text(bob.post("x"))[:-2] + "zz", "state": "missing"}}
    bob.with_mine(elsewhere)  # (not held, or not an id: left as it was)
    assert elsewhere["quote"]["state"] == "missing"
