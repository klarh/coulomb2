"""How things look (design C.H): image sizes, hints and the cascade (reader > curator >
author > defaults > guesses, with caps on others' items), articles and their collapsing,
render features (headings, images in the text, footnotes, math), presentation records,
and a shallow device rendering the same site."""

import struct
import zlib

import pytest

from coulomb import media
from microblog import look, render, tex
from microblog.app import App
from microblog.text import first_paragraph, render_text, syntax_in
from microblog.views import post_path

from .test_multidevice import differing, join, site_on_host


def png(w, h):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def page(world, name, path):
    return (world.hosts[name].root / path).read_text()


# --- image sizes ---------------------------------------------------------------------------------

def test_dimensions_from_the_header():
    assert media.dimensions(png(40, 20)) == (40, 20)
    assert media.dimensions(b"GIF89a" + struct.pack("<HH", 7, 9) + b"\x00" * 8) == (7, 9)
    vp8x = b"RIFF" + b"\x00" * 4 + b"WEBPVP8X" + struct.pack("<I", 10) + b"\x00" * 4 \
        + (99).to_bytes(3, "little") + (49).to_bytes(3, "little")
    assert media.dimensions(vp8x) == (100, 50)
    sof = b"\xff\xd8" + b"\xff\xc0" + struct.pack(">HBHH", 11, 8, 30, 60) + b"\x00" * 6
    assert media.dimensions(sof) == (60, 30)
    assert media.dimensions(b"not an image") is None


def test_a_post_keeps_its_images_size_and_look(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    p = a.post("a picture", images=[(png(40, 20), "image/png", "a bar", {"fit": "square", "focus": [0, 10]})])
    emb = a.store.entity(p).record["embeds"][0]
    assert (emb["w"], emb["h"], emb["fit"], emb["focus"]) == (40, 20, "square", [0, 10])
    world.publish_app(a, "alice")
    html = page(world, "alice", post_path(p))
    assert 'class="embed u-photo l-fit-square l-focus-l-t"' in html and "width=40 height=20" in html
    a.edit_post(p, images=[{"fit": "16:9"}])
    world.publish_app(a, "alice")
    assert "l-fit-16x9" in page(world, "alice", post_path(p))
    with pytest.raises(ValueError):
        a.edit_post(p, images=[{"fit": "huge"}])
    with pytest.raises(ValueError):
        a.edit_post(p, images=[])  # (one look for each image)


# --- hints and the cascade -----------------------------------------------------------------------

def test_hints_are_checked_and_cleaned():
    assert look.check_hints({"weight": "glance", "x.y": [1, 2]}) == {"weight": "glance", "x.y": [1, 2]}
    for bad in ({"Bad Key": 1}, {"k": {"nested": 1}}, {"k": "v" * 65}, {f"k{i}": 1 for i in range(33)}):
        with pytest.raises(ValueError):
            look.check_hints(bad)
    assert look.clean_hints({"weight": "note", "Bad Key": 1, "k": {"x": 1}}) == {"weight": "note"}
    assert look.clean_hints("junk") == {}


def test_the_cascade_and_its_caps():
    rec = {"type": "coulomb.microblog.post@1", "text": "a long enough text " * 20,
           "hints": {"feature": True, "weight": "glance", "unknown.key": "kept, unused"}}
    mine = look.card_look(rec, True)["post"]
    assert mine["feature"] is True and mine["weight"] == "glance"
    theirs = look.card_look(rec, False)["post"]
    assert theirs["feature"] is False and theirs["weight"] == "glance"  # (a cap: not featured on my pages)
    curated = look.card_look(rec, False, {"hints": {"feature": True, "weight": "note"}})["post"]
    assert curated["feature"] is True and curated["weight"] == "note"  # (the curator is the shower)
    read = look.card_look(rec, False, {"hints": {"weight": "note"}}, reader={"weight": "article"})["post"]
    assert read["weight"] == "article"
    assert look.card_look({"type": "coulomb.microblog.post@1", "text": "short"}, True)["post"]["weight"] == "glance"
    assert look.card_look({"type": "coulomb.microblog.post@1", "text": "x"}, True,
                          defaults={"weight": "note"})["post"]["weight"] == "note"
    assert look.card_look({"type": "coulomb.microblog.post@1", "text": "x"}, False,
                          defaults={"weight": "note"})["post"]["weight"] == "glance"  # (defaults: mine only)
    assert look.card_look({"type": "coulomb.microblog.article@1", "text": "x"}, True)["post"]["weight"] == "article"


# --- articles and render features ----------------------------------------------------------------

ARTICLE = """Opening paragraph with a note[^1] and $x^2$.

## A heading

![the bar](embed:0)

$$\\frac{1}{2}$$

[^1]: The note."""


def test_an_article_collapses_in_the_feed_and_is_whole_on_its_page(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    art = a.article("My essay", ARTICLE, images=[(png(40, 20), "image/png", "a bar"),
                                                  (png(8, 8), "image/png", "left over")])
    rec = a.store.entity(art).record
    assert ["syntax", "headings"] in rec["links"] and ["media", "image"] in rec["links"]
    world.publish_app(a, "alice")
    feed = page(world, "alice", "index.html")
    assert "My essay" in feed and "Read more" in feed and "Opening paragraph" in feed
    assert "A heading" not in feed and "The note" not in feed and "short" in feed
    whole = page(world, "alice", post_path(art))
    assert "A heading</h3>" in whole
    assert "<math" in whole and "<mfrac>" in whole and "class=notes" in whole and "The note" in whole
    assert "<figure class=inline>" in whole and "the bar" in whole and "left over" in whole
    assert "Read more" not in whole.split("<template class=summary>")[0]  # (the list's card: for site.js)
    assert "<title>My essay</title>" in page(world, "alice", "feed.xml")
    c = a.card(art)
    assert c["kind"] == "article" and c["title"] == "My essay" and "math" in c["syntax"]


def test_collapse_follows_the_look(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    art = a.article("Short one", "Only a paragraph.", hints={"microblog.collapse": "never"})
    long_post = a.post("A post\n\nwith a second paragraph", hints={"microblog.collapse": "always"})
    world.publish_app(a, "alice")
    root = world.hosts["alice"].root
    feed = "".join(p.read_text() for p in [root / "index.html", *(root / "page").glob("*.html")])
    assert "Only a paragraph." in feed and "Read more" in feed and "second paragraph" not in feed
    assert not render.collapsed(a.card(art), False) and render.collapsed(a.card(long_post), False)
    assert not render.collapsed(a.card(long_post), True)  # (whole on its own page)
    a.set_reader_look({"microblog.collapse": "never"})
    assert a.card(long_post)["look"]["post"]["microblog.collapse"] == "never"
    assert a.card(art)["look"]["post"]["microblog.collapse"] == "never"


def test_features_can_be_turned_off(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    p = a.post("## not a heading here\n\nand $x$")
    world.publish_app(a, "alice")
    assert "not a heading here</h3>" in page(world, "alice", post_path(p))
    a.set_look(features_off=["headings", "math"])
    world.publish_app(a, "alice")
    html = page(world, "alice", post_path(p))
    assert "## not a heading here" in html and "<math" not in html and "$x$" in html
    with pytest.raises(ValueError):
        a.set_look(features_off=["sparkles"])


def test_unknown_syntax_shows_as_text():
    assert render_text("## heading") == "<p>## heading</p>"  # (no features: as before)
    assert "<h3" in render_text("## heading", features={"headings"})
    assert sorted(syntax_in("## h\n\nsome $x$ and[^a]\n\n[^a]: n")) == ["footnotes", "headings", "math"]
    assert first_paragraph("## Title\n\n![x](embed:0)\n\nThe start.\n\nMore.") == "The start."


def test_mathml():
    out = tex.to_mathml("\\frac12 + \\alpha_i^2")
    assert out.startswith("<math") and "<mfrac><mn>1</mn><mn>2</mn></mfrac>" in out and "α" in out
    assert "merror" in tex.to_mathml("\\nosuchcommand{")
    assert 'display="block"' in tex.to_mathml("x", display=True)
    assert "<script" not in tex.to_mathml("\\text{<script>}")


# --- presentation records (the curator layer) ----------------------------------------------------

def test_presentation_records_change_my_pages_only(world):
    a, b = App(world.identity("alice"), world.fetcher), App(world.identity("bob"), world.fetcher)
    a.set_profile("Alice")
    b.set_profile("Bob")
    bp = b.post("bob's", hints={"feature": True}, images=[(png(4, 4), "image/png", "dot")])
    world.publish_app(b, "bob")
    a.follow(b.me, world.url("bob"))
    a.sync()
    assert a.card(bp)["look"]["post"]["feature"] is False  # (capped)
    pid = a.present(bp, {"feature": True}, images=[{"fit": "square"}])
    c = a.card(bp)
    assert c["look"]["post"]["feature"] is True and c["look"]["embeds"][0]["fit"] == "square"
    assert a.present(bp, {"weight": "note"}) == pid  # (one record per item)
    assert a.card(bp)["look"]["post"]["feature"] is False
    ap = a.post("mine")
    a.present(ap, {"feature": True})
    world.publish_app(a, "alice")
    assert "l-feature" in page(world, "alice", post_path(ap))
    assert a.present(ap) is None and a.card(ap)["look"]["post"]["feature"] is False
    assert b.card(bp)["look"]["post"]["feature"] is True  # (bob's own pages: his hint)


def test_look_defaults_apply_to_my_items(world):
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice")
    p = a.post("x")
    a.set_look(defaults={"weight": "note"})
    assert a.settings()["look"]["defaults"] == {"weight": "note"}
    assert a.card(p)["look"]["post"]["weight"] == "note"
    a.set_look(defaults={})
    assert a.card(p)["look"]["post"]["weight"] == "glance"


# --- a shallow phone renders the same site -------------------------------------------------------

def test_shallow_phone_renders_looks_like_the_full_site(world):
    lap = App(world.identity("alice"), world.fetcher)
    lap.set_profile("Alice")
    host = world.host("alice")
    posts = [lap.post(f"post {i}") for i in range(20)]
    lap.repo.sync_publish(world.fetcher, host, render=lambda _r: lap.render(), backoff=0)
    phone = join(world, lap.repo, "phone")
    phone.bootstrap(world.fetcher)
    papp = App(phone, world.fetcher)
    papp.sync()
    steps = [
        lambda: papp.article("An essay", ARTICLE, images=[(png(4, 4), "image/png", "dot")]),
        lambda: papp.post("hinted", hints={"weight": "note"}),
        lambda: papp.present(posts[-1], {"feature": True}),
        lambda: papp.edit_post(posts[-2], hints={"microblog.collapse": "always"}, text="a\n\nb"),
        lambda: papp.present(posts[-1]),
        lambda: papp.set_look(features_off=["math"]),
    ]
    for i, step in enumerate(steps):
        step()
        phone.sync_publish(world.fetcher, host, render=lambda _r: papp.render(), backoff=0)
        lap.repo.refresh(world.fetcher)
        lap.sync()
        lap.render()
        got, want = site_on_host(world, "alice"), lap.site_files()
        bad = differing(got, want)
        assert not bad, (i, bad)
