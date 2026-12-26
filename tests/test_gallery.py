"""The gallery (design C.H.6): a projection of its own, with its own picture posts,
comments and reactions; its pages at gallery/; the app's Gallery tab reads its views."""

import pytest

import gallery
from coulomb.ids import identity_text, object_text
from coulomb.mentions import at_map
from gallery import photo_path
from microblog.app import App
from microblog.views import post_path

from .test_look import png
from .test_multidevice import join, site_on_host


def setup(world, name="alice"):
    a = App(world.identity(name), world.fetcher)
    a.set_profile(name.title())
    g = gallery.attach(a.host)
    return a, g


def test_picture_posts_are_the_gallerys_own(world):
    a, g = setup(world)
    blog = a.post("a post with a picture", images=[(png(4, 4), "image/png", "in the feed")])
    wide = g.post("a wide one #sea", [(png(40, 10), "image/png", "wide")])
    two = g.post("two", [(png(4, 4), "image/png", "one"), (png(4, 8), "image/png", "two", {"role": "cover"})])
    world.publish_app(a, "alice")
    root = world.hosts["alice"].root
    html = (root / "gallery/index.html").read_text()
    assert html.count('class="tile') == 2
    assert "g-span-2x1" in html and f'href="../gallery/{photo_path(wide)}"' in html  # (guessed from its shape)
    assert 'alt="two"' in html and 'alt="one"' not in html and "<span class=n>2</span>" in html  # (its cover)
    assert "in the feed" not in html and post_path(blog) not in html  # (the feed's posts aren't the gallery's)
    page = (root / "gallery" / photo_path(wide)).read_text()
    assert 'alt="wide"' in page and "a wide one" in page
    home = (root / "index.html").read_text()
    assert "a wide one" not in home and "gallery/index.html" in home  # (not in the feed; the feed links here)
    assert [t["post"] for t in g.tiles()["tiles"]] == [photo_path(two), photo_path(wide)]
    with pytest.raises(ValueError):
        g.post("no picture", [])


def test_comments_reactions_and_the_feed(world):
    a, ga = setup(world, "alice")
    b, gb = setup(world, "bob")
    p = ga.post("sunset", [(png(8, 8), "image/png", "the sun")])
    world.publish_app(a, "alice")
    b.follow(a.me, world.url("alice"))
    b.sync()
    feed = gb.feed()
    assert [x["id"] for x in feed["items"]] == [p] and feed["items"][0]["name"] == "Alice"
    c = gb.comment(p, "lovely")
    gb.react(p, "❤️")
    assert gb.react(p, "❤️") is not None  # (once per key)
    world.publish_app(b, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    answer = ga.comment(p, "thanks!", reply_to=c)
    again = ga.comment(p, "more", reply_to=answer)  # (answers stay one level deep)
    ga.react(c, "👍")
    v = ga.photo(p)
    assert v["reactions"] == [{"key": "❤️", "n": 1, "mine": False}] and v["comments"] == 3
    [top] = v["thread"]
    assert top["text"] == "lovely" and top["name"] == "Bob"
    assert [r["id"] for r in top["replies"]] == [answer, again] and top["reactions"][0]["key"] == "👍"
    world.publish_app(a, "alice")
    page = (world.hosts["alice"].root / "gallery" / photo_path(p)).read_text()
    assert "lovely" in page and "thanks!" in page and "❤️ 1" in page and "Bob" in page
    assert a.notifications() == [] and a.unseen() == 0  # (the gallery's are its own, not the feed's)
    notes = ga.notifications()
    assert sorted(x.kind for x in notes) == ["comment", "react"]
    assert ga.unseen() == 2
    shown = [ga.note(x) for x in notes]
    assert {x["kind"]: x["text"] for x in shown} == {"comment": "lovely", "react": None}
    assert all(x["photo"]["id"] == p and x["name"] == "Bob" for x in shown)
    ga.mark_seen()
    assert ga.unseen() == 0
    assert ga.notifications(muted={b.me}) == []
    b.sync()  # (Alice's answers to Bob's comment, and her reaction to it)
    assert sorted(x.kind for x in gb.notifications()) == ["react", "reply", "reply"]
    assert ga.feed(skip=lambda eid: True)["items"] == []
    ga.delete(answer)
    gb.react(p, "❤️", on=False)
    world.publish_app(b, "bob")
    a.sync()
    assert ga.photo(p)["reactions"] == [] and [r["id"] for r in ga.photo(p)["thread"][0]["replies"]] == [again]
    with pytest.raises(ValueError):
        ga.delete(c)  # (bob's)


def test_the_feed_pages(world):
    a, g = setup(world)
    eids = [g.post(f"p{i}", [(png(2 + i, 2), "image/png", f"pic {i}")]) for i in range(7)]
    first = g.feed(n=3)
    assert [x["id"] for x in first["items"]] == eids[::-1][:3] and first["older"] is not None
    second = g.feed(first["older"], n=3)
    third = g.feed(second["older"], n=3)
    assert [x["id"] for x in second["items"] + third["items"]] == eids[::-1][3:] and third["older"] is None
    assert [x["id"] for x in g.feed(owner=a.me, n=10)["items"]] == eids[::-1]


def test_gallery_hints_edits_and_presentation(world):
    a, g = setup(world)
    p = g.post("pics", [(png(4, 4), "image/png", "a"), (png(4, 4), "image/png", "b", {"focus": [100, 0]})],
               hints={"gallery.stack": False, "gallery.span": "2x2"})
    world.publish_app(a, "alice")
    html = (world.hosts["alice"].root / "gallery/index.html").read_text()
    assert html.count('class="tile g-span-2x2"') == 2 and "g-focus-r-t" in html
    a.present(p, {"gallery.stack": True}, images=[{"fit": "original"}, {}])
    g.edit(p, caption="new words")
    world.publish_app(a, "alice")
    html = (world.hosts["alice"].root / "gallery/index.html").read_text()
    assert html.count('class="tile') == 1 and "g-fit-original" in html and "new words" in html
    g.delete(p)
    world.publish_app(a, "alice")
    assert "No pictures yet." in (world.hosts["alice"].root / "gallery/index.html").read_text()


def test_the_gallery_pages_like_the_feed(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    g = a.host.add(gallery.Gallery(a.host))
    g.engine = gallery.part.make_engine(a.store, a.me, page_target=2)
    for i in range(12):
        g.post(f"p{i}", [(png(2 + i, 2), "image/png", f"pic {i}")])
    world.publish_app(a, "alice")
    files = g.site_files()
    pages = [p for p in files if p.startswith("gallery/page/")]
    assert len(pages) >= 2
    shown = "".join(v.decode() for p, v in files.items() if p.startswith("gallery/page/"))
    assert all(f'alt="pic {i}"' in shown for i in range(12))
    assert sum(p.startswith("gallery/p/") for p in files) == 12


def test_a_picture_page_steps_to_its_neighbors(world):
    """Each picture post's page links the one just newer (← , rel=prev) and just older (→,
    rel=next), as the app's picture page does; a new post adds the link to the last newest's."""
    a, g = setup(world)
    ids = [g.post(f"p{i}", [(png(2 + i, 2), "image/png", f"pic {i}")]) for i in range(3)]
    world.publish_app(a, "alice")
    page = lambda i: g.site_files()["gallery/" + photo_path(ids[i])].decode()
    href = lambda i: f'href="../../gallery/{photo_path(ids[i])}"'
    assert f"<a rel=prev {href(1)}>" in page(0) and "rel=next" not in page(0)  # (the oldest)
    assert f"<a rel=prev {href(2)}>" in page(1) and f"<a rel=next {href(0)}>" in page(1)
    assert "rel=prev" not in page(2) and f"<a rel=next {href(1)}>" in page(2)
    assert g.around(ids[1]) == (ids[2], ids[0]) and g.around(ids[2]) == (None, ids[1])
    newest = g.post("p3", [(png(6, 2), "image/png", "pic 3")])
    world.publish_app(a, "alice")
    assert f'<a rel=prev href="../../gallery/{photo_path(newest)}">' in page(2)
    g.delete(ids[1])
    world.publish_app(a, "alice")
    assert f"<a rel=next {href(0)}>" in page(2)  # (a gone one: stepped over)


def test_a_shallow_phone_renders_the_same_gallery(world):
    lap, gl = setup(world)
    host = world.host("alice")
    for i in range(10):
        if i % 3 == 0:
            gl.post(f"post {i}", [(png(3, 3), "image/png", f"pic {i}")])
        else:
            lap.post(f"post {i}")
    lap.repo.sync_publish(world.fetcher, host, render=lambda _r: lap.host.render(), backoff=0)
    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    gp = gallery.attach(papp.host)
    papp.sync()
    gp.post("from the phone", [(png(5, 2), "image/png", "phone pic")], hints={"gallery.span": "2x1"})
    phone.sync_publish(world.fetcher, host, render=lambda _r: papp.host.render(), backoff=0)
    lap.repo.refresh(world.fetcher)
    lap.sync()
    lap.host.render()
    got = site_on_host(world, "alice")
    want = {**lap.site_files(), **gl.site_files()}
    bad = sorted(p for p in set(got) | set(want) if got.get(p) != want.get(p))
    assert not bad, bad
    assert object_text(gp.feed()["items"][0]["id"]) in "".join(got)


def test_turned_off_its_pages_come_down_and_on_again_go_up(world):
    a, g = setup(world)
    p = g.post("sunset", [(png(8, 8), "image/png", "the sun")])
    world.publish_app(a, "alice")
    root = world.hosts["alice"].root
    assert (root / "gallery/index.html").exists() and (root / "gallery" / photo_path(p)).exists()
    off = App(a.repo, world.fetcher)  # (the same identity, the app built without the gallery)
    gone = gallery.unpublish(off.host)
    assert "gallery/index.html" in gone and "gallery/" + photo_path(p) in gone
    assert gallery.unpublish(off.host) == []  # (once)
    world.publish_app(off, "alice")
    assert not (root / "gallery/index.html").exists() and not (root / "gallery" / photo_path(p)).exists()
    assert "gallery/index.html" not in (root / "index.html").read_text()  # (no link to it)
    on = App(a.repo, world.fetcher)
    gallery.attach(on.host)
    world.publish_app(on, "alice")
    assert (root / "gallery/index.html").exists() and (root / "gallery" / photo_path(p)).exists()
    assert "gallery/index.html" in (root / "index.html").read_text()


def test_mentions_and_edited_comments(world):
    a, ga = setup(world, "alice")
    b, gb = setup(world, "bob")
    world.publish_app(b, "bob")
    a.follow(b.me, world.url("bob"))
    b.follow(a.me, world.url("alice"))
    p = ga.post("with @bob at the lake", [(png(8, 8), "image/png", "lake")])
    assert at_map(a.store.entity(p).record) == {"bob": b.me}
    assert ga.summary(a.store.entity(p))["at"] == {"bob": identity_text(b.me)}
    world.publish_app(a, "alice")
    b.sync()
    assert [(x.kind, x.target) for x in gb.notifications()] == [("mention", b.me)]
    assert b.notifications() == []  # (the feed's mentions are its own posts')
    c = gb.comment(p, "nice, @alice")
    gb.edit_comment(c, "very nice, @alice")
    world.publish_app(b, "bob")
    a.sync()
    [top] = ga.photo(p)["thread"]
    assert top["text"] == "very nice, @alice" and top["edited"] and top["at"] == {"alice": identity_text(a.me)}
    assert sorted(x.kind for x in ga.notifications()) == ["comment"]  # (one record: its first kind)
    with pytest.raises(ValueError):
        ga.edit_comment(c, "not mine")


def test_tags_and_search_of_the_held(world):
    a, g = setup(world)
    one = g.post("a #Sea and #sky", [(png(4, 4), "image/png", "1")])
    two = g.post("more #sea", [(png(4, 4), "image/png", "2")])
    a.post("a feed post #sea")
    assert [x["id"] for x in g.tagged("sea")["items"]] == [two, one]
    assert [x["id"] for x in g.tagged("#SKY")["items"]] == [one]
    page = g.tagged("sea", n=1)
    assert [x["id"] for x in page["items"]] == [two] and page["older"] is not None
    assert [x["id"] for x in g.tagged("sea", page["older"], n=1)["items"]] == [one]
    assert g.tags() == [{"tag": "sea", "n": 2}, {"tag": "sky", "n": 1}]
    assert g.search("sea") == {"items": [], "older": None}  # (no aggregator: nothing to search)


def test_picture_posts_to_a_circle(world):
    apps = {}
    for n in ("alice", "bob", "carol"):
        x, gx = setup(world, n)
        x.repo.dm.ensure_devkeys()
        apps[n] = (x, gx)
    (a, ga), (b, gb), (c, gc) = apps.values()
    pub = lambda: [world.publish_app(x, n) for n, (x, _) in apps.items()]
    pub()
    for x in (b, c):
        x.follow(a.me, world.url("alice"))
    a.follow(b.me, world.url("bob"))
    for x, _ in apps.values():
        x.sync()
    cid = a.repo.circles.create("Family")
    a.repo.circles.add(cid, [b.me])
    ga.post("public", [(png(4, 4), "image/png", "out")])
    p = ga.post("just us #home", [(png(6, 6), "image/png", "inside")], circle=cid)

    def rounds():
        for _ in range(3):
            pub()
            for x, _ in apps.values():
                x.sync()

    rounds()
    assert [x["caption"] for x in gb.feed()["items"]] == ["public"]  # (as the feed's Home: public)
    feed = gb.feed(circle=cid)
    assert [x["caption"] for x in feed["items"]] == ["just us #home"]
    s = feed["items"][0]
    assert s["circle"] == {"id": cid.hex(), "name": "Family"} and s["url"] is None and s["cover"]["sealed"]
    assert gb.cp.blob(s["cover"]["id"], fetch=True) == ga.cp.blob(s["cover"]["id"]) is not None
    assert gc.feed(circle=cid)["items"] == [] and gc.photo(p) is None  # (carol isn't in it)
    # comments and reactions stay in the circle
    k = gb.comment(p, "lovely, @alice")
    gb.react(p, "🎉")
    rounds()
    v = ga.photo(p)
    assert [t["text"] for t in v["thread"]] == ["lovely, @alice"] and v["reactions"][0]["key"] == "🎉"
    assert ga.circle_of(k) == cid and a.store.entity(k).record.get("type") != "gallery.comment@1"
    assert sorted(x.kind for x in ga.notifications()) == ["comment", "react"]
    note = ga.note(ga.notifications()[0])
    assert note["photo"]["id"] == p and note["photo"]["circle"] == cid.hex()
    ans = ga.comment(p, "thanks", reply_to=k)
    ga.edit(p, caption="just us, edited")
    rounds()
    assert gb.photo(p)["caption"] == "just us, edited" and gb.photo(p)["edited"]
    assert [r["id"] for r in gb.photo(p)["thread"][0]["replies"]] == [ans]
    assert "reply" in {x.kind for x in gb.notifications()}
    world.publish_app(a, "alice")
    site = "".join(v.decode() for v in ga.site_files().values())
    assert "just us" not in site and "lovely" not in site and "gallery/" + photo_path(p) not in ga.site_files()  # (never published)
    ga.delete(p)
    rounds()
    assert gb.feed(circle=cid)["items"] == []


def test_one_header_across_the_sites_sections(world):
    """Every page of the site, the feed's and the gallery's, has the same header: who it is,
    then a tab for each section (Posts, Articles once there are any, Pictures, Tags), the
    current one marked; the gallery's pages read the site's stylesheet, then their own."""
    a, g = setup(world)
    a.set_profile("Alice", "takes pictures")
    a.post("hello #sun")
    p = g.post("a wide one", [(png(40, 10), "image/png", "wide")])
    world.publish_app(a, "alice")
    root = world.hosts["alice"].root

    def tabs(path):
        html = (root / path).read_text()
        nav = html[html.index("<nav class=site"):html.index("</nav>", html.index("<nav class=site"))]
        return html, nav

    html, nav = tabs("index.html")
    assert 'href="index.html" aria-current=page>Posts</a>' in nav and "Articles" not in nav
    assert 'href="gallery/index.html">Pictures</a>' in nav and 'href="tags.html">Tags</a>' in nav
    assert "takes pictures" in html
    html, nav = tabs("gallery/index.html")
    assert 'href="../gallery/index.html" aria-current=page>Pictures</a>' in nav and 'href="../index.html">Posts</a>' in nav
    assert "takes pictures" in html and '<header class="site h-card">' in html
    assert html.index('href="../style.css"') < html.index('href="../gallery/style.css"')
    _, nav = tabs("gallery/" + photo_path(p))
    assert 'href="../../gallery/index.html" aria-current=page>Pictures</a>' in nav
    _, nav = tabs("tags.html")
    assert 'aria-current=page>Tags</a>' in nav
    _, nav = tabs("tag/sun.html")
    assert 'href="../tags.html" aria-current=page>Tags</a>' in nav

    art = a.article("A long read", "Words.\n\n## And more")
    world.publish_app(a, "alice")
    for path in ("index.html", "tags.html", "gallery/index.html"):
        assert ">Articles</a>" in tabs(path)[1], path
    html, nav = tabs("articles.html")
    assert 'href="articles.html" aria-current=page>Articles</a>' in nav and "A long read" in html
    _, nav = tabs(post_path(art))
    assert 'aria-current=page>Articles</a>' in nav
    a.post("not an article")
    world.publish_app(a, "alice")
    assert "not an article" not in tabs("articles.html")[0]


def test_hiding_a_comment_on_my_picture_post(world):
    """The same hide as a reply's (design C.AP.9): a presentation record of mine about the
    comment, "hidden"; my gallery pages leave it (and its answers) out."""
    a, ga = setup(world, "alice")
    b, gb = setup(world, "bob")
    p = ga.post("sunset", [(png(8, 8), "image/png", "the sun")])
    world.publish_app(a, "alice")
    b.follow(a.me, world.url("alice"))
    b.sync()
    c, ok = gb.comment(p, "spam spam"), gb.comment(p, "lovely")
    world.publish_app(b, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    answer = ga.comment(p, "thanks", reply_to=c)
    with pytest.raises(ValueError):
        ga.hide_comment(answer)  # (my own)
    ga.hide_comment(c)
    world.publish_app(a, "alice")
    page = (world.hosts["alice"].root / "gallery" / photo_path(p)).read_text()
    assert "spam spam" not in page and "thanks" not in page and "lovely" in page
    assert a.hidden_marks()[c] == {"value": True, "public": True}
    v = ga.photo(p, skip=lambda eid: eid == c)  # (the app's view: the profile's skip leaves out what I hid)
    assert [x["text"] for x in v["thread"]] == ["lovely"]
    ga.hide_comment(c, on=False)
    world.publish_app(a, "alice")
    assert "spam spam" in (world.hosts["alice"].root / "gallery" / photo_path(p)).read_text()
    with pytest.raises(ValueError):
        gb.hide_comment(ok)  # (not bob's picture post)


def test_a_tags_pictures_have_pages_of_their_own(world):
    """gallery/tag/<tag>.html: my picture posts with a #tag, as the app's /app/gallery/tag/<tag>, newest
    first, its older pages cut where the site's tag pages are; gallery/tags.html lists them."""
    a, g = setup(world)
    a.post("a feed post #sea")  # (the feed's: not the gallery's)
    first = g.post("one #sea", [(png(4, 4), "image/png", "first")])
    g.post("other #sky", [(png(4, 4), "image/png", "sky")])
    world.publish_app(a, "alice")
    root = world.hosts["alice"].root
    page = (root / "gallery/tag/sea.html").read_text()
    assert "<h2>#sea</h2>" in page and 'alt="first"' in page and 'alt="sky"' not in page and "a feed post" not in page
    assert 'href="../tags.html" aria-current=page>Tags</a>' in page and "aria-current=page>Pictures</a>" in page
    tags = (root / "gallery/tags.html").read_text()
    assert '<a href="tag/sea.html">#sea</a> (1)' in tags and '<a href="tag/sky.html">#sky</a> (1)' in tags
    assert 'href="tags.html">Tags</a>' in (root / "gallery/index.html").read_text()

    n, older = 0, []
    while not older and n < 800:  # (until an older page: its cuts are content-defined, ~1 in 16)
        for i in range(n, n + 40):
            g.post(f"more #sea {i}", [(png(4, 4), "image/png", f"sea {i}")])
        n += 40
        world.publish_app(a, "alice")
        older = sorted((root / "gallery/tag/sea").glob("*.html"))
    assert older
    seen = (root / "gallery/tag/sea.html").read_text() + "".join(x.read_text() for x in older)
    assert all(f'alt="sea {i}"' in seen for i in range(n)) and 'alt="first"' in seen
    head = (root / "gallery/tag/sea.html").read_text()
    assert 'rel=next href="../tag/sea/' in head and f'alt="sea {n - 1}"' in head

    g.delete(first)
    world.publish_app(a, "alice")
    assert 'alt="first"' not in "".join(x.read_text() for x in (root / "gallery/tag").rglob("*.html"))
