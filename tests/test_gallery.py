"""The gallery (design C.H.6): a projection of its own, with its own picture posts,
comments and reactions; its pages at gallery/; the app's Gallery tab reads its views."""

import pytest

import gallery
from coulomb.ids import object_text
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
    assert not a.notifications()  # (the microblog doesn't see the gallery's comments)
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
