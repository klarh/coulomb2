"""The gallery (design C.H.6): my pictures as a grid, its own projection of the same
records, with its own look keys."""

import gallery
from microblog.app import App
from microblog.views import post_path

from .test_look import png
from .test_multidevice import join, site_on_host


def setup(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    g = gallery.attach(a.host)
    return a, g


def test_the_gallery_shows_my_pictures(world):
    a, g = setup(world)
    a.post("no picture here")
    wide = a.post("a wide one", images=[(png(40, 10), "image/png", "wide")])
    two = a.post("two", images=[(png(4, 4), "image/png", "one"), (png(4, 8), "image/png", "two", {"role": "cover"})])
    art = a.article("Trip", "Words\n\n![in the text](embed:0)", images=[(png(6, 6), "image/png", "inline",
                                                                         {"role": "inline"})])
    world.publish_app(a, "alice")
    html = (world.hosts["alice"].root / "gallery/index.html").read_text()
    assert html.count('class="tile') == 3
    assert "g-span-2x1" in html and post_path(wide) in html  # (guessed from its shape)
    assert 'alt="two"' in html and 'alt="one"' not in html and "<span class=n>2</span>" in html  # (its cover)
    assert "<span class=t>Trip</span>" in html and post_path(art) in html  # (only inline: still shown)
    assert "no picture here" not in html
    assert (world.hosts["alice"].root / "gallery/style.css").exists()
    assert "gallery/index.html" in (world.hosts["alice"].root / "index.html").read_text()  # (the posts link here)
    tiles = g.tiles()["tiles"]
    assert [t["post"] for t in tiles] == [post_path(art), post_path(two), post_path(wide)]


def test_gallery_hints_and_presentation(world):
    a, g = setup(world)
    p = a.post("pics", images=[(png(4, 4), "image/png", "a"), (png(4, 4), "image/png", "b", {"focus": [100, 0]})],
               hints={"gallery.stack": False, "gallery.span": "2x2"})
    world.publish_app(a, "alice")
    html = (world.hosts["alice"].root / "gallery/index.html").read_text()
    assert html.count('class="tile g-span-2x2"') == 2 and "g-focus-r-t" in html
    a.present(p, {"gallery.stack": True}, images=[{"fit": "original"}, {}])
    world.publish_app(a, "alice")
    html = (world.hosts["alice"].root / "gallery/index.html").read_text()
    assert html.count('class="tile') == 1 and "g-fit-original" in html
    a.edit_post(p, hints={})
    a.present(p)
    a.repo.delete(p)
    world.publish_app(a, "alice")
    assert "No pictures yet." in (world.hosts["alice"].root / "gallery/index.html").read_text()


def test_the_gallery_pages_like_the_feed(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    g = a.host.add(gallery.Gallery(a.host))
    g.engine = gallery.part.make_engine(a.store, a.me, page_target=2)
    for i in range(12):
        a.post(f"p{i}", images=[(png(2 + i, 2), "image/png", f"pic {i}")])
    world.publish_app(a, "alice")
    files = g.site_files()
    pages = [p for p in files if p.startswith("gallery/page/")]
    assert len(pages) >= 2
    shown = "".join(v.decode() for p, v in files.items() if p.startswith("gallery/page/"))
    assert all(f'alt="pic {i}"' in shown for i in range(12))


def test_a_shallow_phone_renders_the_same_gallery(world):
    lap, _ = setup(world)
    host = world.host("alice")
    for i in range(10):
        lap.post(f"post {i}", images=[(png(3, 3), "image/png", f"pic {i}")] if i % 3 == 0 else ())
    lap.repo.sync_publish(world.fetcher, host, render=lambda _r: lap.host.render(), backoff=0)
    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    gallery.attach(papp.host)
    papp.sync()
    papp.post("from the phone", images=[(png(5, 2), "image/png", "phone pic")], hints={"gallery.span": "2x1"})
    phone.sync_publish(world.fetcher, host, render=lambda _r: papp.host.render(), backoff=0)
    lap.repo.refresh(world.fetcher)
    lap.sync()
    lap.host.render()
    got = site_on_host(world, "alice")
    want = {**lap.site_files(), **lap.host.part(gallery.Gallery).site_files()}
    bad = sorted(p for p in set(got) | set(want) if got.get(p) != want.get(p))
    assert not bad, bad
