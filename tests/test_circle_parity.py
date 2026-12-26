"""Circles get what public posts get (design C.C.6, C.G.2): link posts, looks and render
features, how a member shows a post, hiding replies and comments, notifications, tags,
articles, drafts and the archive, all kept inside the circle."""

import urllib.parse

import pytest

from coulomb.ids import object_text, prefix_range
from coulomb.index import links_prefix
from coulomb_app import archive
from microblog import linkcard, schema, syndication
from tests.test_archive import P
from tests.test_hosted import Browser, Server
from tests.test_link_posts import HTML, PAGE

from .test_circle_posts import four  # noqa: F401 -- (fixture)

CARD = {"title": "Some notes", "site": "A blog", "description": "What I think"}


def circle(world, apps, *who):
    a = apps["alice"]
    cid = a.repo.circles.create("Family")
    a.repo.circles.add(cid, [apps[n].me for n in who])
    world.rounds(apps)
    return cid


def site_of(world, name) -> bytes:
    return b"".join(p.read_bytes() for p in (world.tmp / "hosts" / name).rglob("*") if p.is_file())


def test_link_posts_in_a_circle(four, monkeypatch):  # noqa: F811
    world, apps = four
    a, b, c, d = apps.values()
    sent = []
    monkeypatch.setattr(syndication, "http_request", lambda *x, **k: sent.append(x) or (202, b""))
    cid = circle(world, apps, "bob", "carol")
    a.post("public, about the page", web=("quote", PAGE), card=CARD)
    q = a.post("family: worth a read", web=("quote", PAGE + "?utm_source=x"), card=CARD, circle=cid)
    r = b.post("I disagree", web=("reply", PAGE), card=CARD, circle=cid)
    with pytest.raises(ValueError):  # (a like or a repost is for the page to hear: public only)
        b.post("", web=("like", PAGE), circle=cid)
    with pytest.raises(ValueError):  # (a reply to a circle's post is about it alone)
        b.post("x", reply_to=q, web=("reply", PAGE))
    world.rounds(apps)

    card = c.view(["circle", cid.hex()])["cards"]
    got = {x["id"]: x for x in card}
    assert got[object_text(q)]["web"] == {"rel": "quote", "url": PAGE, "card": CARD}
    assert got[object_text(r)]["web"]["rel"] == "reply"

    # the link page: the circle's posts on it, only to members; the public one never lists them
    assert [x["text"] for x in c.about_link(PAGE, circle=cid)] == ["I disagree", "family: worth a read"]
    assert [x["text"] for x in b.about_link(PAGE)] == ["public, about the page"]
    with pytest.raises(ValueError):
        d.about_link(PAGE, circle=cid)
    assert len(list(a.store.range("links", *prefix_range(links_prefix("quote-url", PAGE))))) == 1  # (the public one)

    # an edit keeps its page; nothing about it leaves the circle: no webmention, no page, no index
    a.edit_post(q, "family: really worth a read")
    world.rounds(apps)
    assert c.view(["circle", cid.hex()])["cards"][-1]["web"]["url"] == PAGE
    a.set_syndication(mentions=True)
    world.publish_app(a, "alice")
    a.syndicate(log=lambda m: None)
    assert sent == []
    assert b"family" not in site_of(world, "alice") and b"I disagree" not in site_of(world, "bob")


def test_looks_render_features_and_presenting_in_a_circle(four):  # noqa: F811
    world, apps = four
    a, b, _, _ = apps.values()
    cid = circle(world, apps, "bob")
    art = a.article("Our trip", "# Day one\n\n" + "words " * 400, circle=cid)
    p = a.post("$x^2$ and a hint", hints={"microblog.collapse": "always"}, circle=cid)
    world.rounds(apps)
    cards = {x["id"]: x for x in b.view(["circle", cid.hex()])["cards"]}
    assert cards[object_text(art)]["kind"] == "article" and cards[object_text(art)]["look"]["post"]
    assert cards[object_text(p)]["look"]["post"]["microblog.collapse"] == "always"
    assert "features" in cards[object_text(p)]

    # how bob shows alice's post (the curator layer): sealed in the circle, his app only
    b.present(p, {"microblog.collapse": "never"})
    world.rounds(apps)
    assert {x["id"]: x for x in b.view(["circle", cid.hex()])["cards"]}[object_text(p)]["look"]["post"][
        "microblog.collapse"] == "never"
    assert {x["id"]: x for x in a.view(["circle", cid.hex()])["cards"]}[object_text(p)]["look"]["post"][
        "microblog.collapse"] == "always"
    assert b.circle_posts.presentation_of(p)[1] == cid
    assert b"never" not in site_of(world, "bob")
    b.present(p)  # (back to the author's)
    assert b.circle_posts.presentation_of(p) is None

    # the reader's look applies to a circle's posts too
    b.set_reader_look({"microblog.collapse": "never"})
    assert {x["id"]: x for x in b.view(["circle", cid.hex()])["cards"]}[object_text(p)]["look"]["post"][
        "microblog.collapse"] == "never"


def test_hiding_a_reply_in_a_circle(four):  # noqa: F811
    world, apps = four
    a, b, c, _ = apps.values()
    cid = circle(world, apps, "bob", "carol")
    p = a.post("plans for sunday", circle=cid)
    world.rounds(apps)
    r1 = c.post("spam spam", reply_to=p)
    under = b.post("under the spam", reply_to=r1)
    r2 = b.post("I'll bring bread", reply_to=p)
    world.rounds(apps)
    with pytest.raises(ValueError):
        b.hide_reply(r1)  # (not his post)

    a.hide_reply(r1)  # (sealed in the circle: every member's app leaves it out)
    world.rounds(apps)
    for x in (a, b, c):
        t = x.view(["post", object_text(p)])
        assert [n["card"]["text"] for n in t["tree"]] == ["I'll bring bread"]
        assert t["focus"]["counts"]["reply"] == 1 and t["focus"]["thread"] == 1
    assert [x["text"] for x in a.view(["post", object_text(p)])["hidden"]] == ["spam spam"]
    assert a.view(["post", object_text(p)])["hidden"][0]["public"] is True
    assert b.view(["post", object_text(p)])["hidden"] == []  # (his to see only as missing)
    assert a.hidden_marks()[r1]["circle"] == cid
    assert b"spam" not in site_of(world, "alice") and under

    a.hide_reply(r1, on=False)
    a.hide_reply(r2, public=False)  # (my app only)
    world.rounds(apps)
    assert [n["card"]["text"] for n in a.view(["post", object_text(p)])["tree"]] == ["spam spam"]
    assert sorted(n["card"]["text"] for n in b.view(["post", object_text(p)])["tree"]) == \
        ["I'll bring bread", "spam spam"]
    assert a.view(["post", object_text(p)])["hidden"][0]["public"] is False


def test_notifications_from_circles(four):  # noqa: F811
    world, apps = four
    a, b, c, d = apps.values()
    cid = circle(world, apps, "bob", "carol")
    p = a.post("plans for sunday", circle=cid)
    world.rounds(apps)
    c.post("count me in", reply_to=p)
    b.react(p, "🎉")
    b.post("quoting it", quote=p)
    hid = c.post("@Alice look", circle=cid)
    world.rounds(apps)
    kinds = sorted(n.kind for n in a.notifications())
    assert kinds == ["mention", "quote", "react", "reply"]
    notes = a.view(["notifications"])["notes"]
    assert all({k: n["circle"][k] for k in ("id", "name")} == {"id": cid.hex(), "name": "Family"} for n in notes)
    assert {n["kind"]: n for n in notes}["reply"]["card"]["text"] == "count me in"
    assert {n["kind"]: n for n in notes}["react"]["key"] == "🎉"
    assert a.unseen() == 0  # (looking marked them seen)
    r = c.post("one more", reply_to=p)
    world.rounds(apps)
    assert a.unseen() == 1
    a.hide_reply(r)
    assert a.unseen() == 0 and hid
    assert d.notifications() == []


def test_tags_articles_and_drafts_in_a_circle(four):  # noqa: F811
    world, apps = four
    a, b, _, d = apps.values()
    cid = circle(world, apps, "bob")
    a.post("dinner #sunday", circle=cid)
    a.post("public #sunday")
    a.article("Our trip", "a long story", circle=cid)
    world.rounds(apps)
    v = b.view(["circle", cid.hex(), "tag", "sunday"])
    assert [x["text"] for x in v["cards"]] == ["dinner #sunday"] and v["heading"] == "#sunday"
    assert v["circle"]["articles"] is True
    assert [x["title"] for x in b.view(["circle", cid.hex(), "articles"])["cards"]] == ["Our trip"]
    assert "Our trip" in [x.get("title") for x in b.view(["circle", cid.hex()])["cards"]]

    a.set_articles_in_posts(False)  # (apart: as on Home, the circle's feed leaves them to Articles)
    world.rounds(apps)
    assert "Our trip" not in [x.get("title") for x in b.view(["circle", cid.hex()])["cards"]]
    assert [x["title"] for x in b.view(["circle", cid.hex(), "articles"])["cards"]] == ["Our trip"]

    dr = a.save_draft("for the family", link=PAGE, circle=cid)
    assert a.drafts()[0] == (dr, {"type": "microblog.draft@1", "text": "for the family", "link": PAGE,
                                  "link_as": "quote", "circle": cid})
    with pytest.raises(ValueError):
        d.save_draft("x", circle=cid)  # (not a circle of his)


def test_gallery_comments_hidden_in_a_circle(four):  # noqa: F811
    from gallery import attach

    from .test_media import png

    world, apps = four
    cid = circle(world, apps, "bob", "carol")
    g = {n: attach(apps[n].host) for n in ("alice", "bob", "carol")}
    ph = g["alice"].post("our table", [(png(), "", "a dot")], circle=cid)
    world.rounds(apps)
    bad = g["carol"].comment(ph, "spam")
    g["bob"].comment(ph, "lovely")
    world.rounds(apps)
    g["alice"].hide_comment(bad)
    world.rounds(apps)
    for n in ("alice", "bob", "carol"):
        got = g[n].photo(ph)
        assert [x["text"] for x in got["thread"]] == ["lovely"] and got["comments"] == 1
    g["alice"].hide_comment(bad, on=False)
    world.rounds(apps)
    assert sorted(x["text"] for x in g["bob"].photo(ph)["thread"]) == ["lovely", "spam"]


def test_the_archive_keeps_circle_links_reactions_and_drafts(four):  # noqa: F811
    world, apps = four
    a, b, *_ = apps.values()
    cid = circle(world, apps, "bob")
    p = b.post("from bob", circle=cid)
    world.rounds(apps)
    a.post("about it", web=("quote", PAGE), card=CARD, circle=cid)
    a.post("public about it", web=("reply", PAGE), card=CARD)
    a.react(p, "🎉")
    a.save_draft("later", circle=cid)
    got = archive.export(P(a))
    links = {x["text"]: x.get("link") for x in got["posts"]}
    assert links["about it"] == {"as": "quote", "url": PAGE, "card": CARD}
    assert links["public about it"]["as"] == "reply"
    assert {"target": object_text(p), "key": "🎉", "circle": cid.hex()}.items() <= \
        next(x for x in got["reacts"] if x.get("circle")).items()
    assert got["drafts"] == [{"text": "later", "circle": cid.hex()}]


# --- the web app ---------------------------------------------------------------------------------

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(linkcard, "CARDS", linkcard.Cards(lambda url: HTML))
    s = Server(tmp_path)
    yield s
    s.web.stop()


def test_the_link_button_tags_and_articles_in_a_circle_on_the_web(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
    acct = server.web.accounts["alice"]
    cid = acct.run(lambda: acct.p.circle_create("Family"))
    _, page = b.get(f"/app/circle/{cid}")
    assert "name=link_on" in page  # (the Link button, in the circle too)
    b.post("/app/post", text="family read #books", link_on="1", link=PAGE, link_as="quote", circle=cid,
           back=f"/app/circle/{cid}")
    posts = acct.run(lambda: acct.p.view(["circle", cid])["cards"])
    assert posts[0]["web"]["card"]["title"] == "Some notes" and posts[0]["circle"]["id"] == cid
    assert acct.run(lambda: acct.p.app.about_link(PAGE)) == []  # (the public link page: not there)

    _, page = b.get(f"/app/circle/{cid}")
    about = "/app/link?u=" + urllib.parse.quote(PAGE, safe="") + f"&amp;circle={cid}"
    assert about in page and f"/app/circle/{cid}/tag/books" in page
    _, linked = b.get(about.replace("&amp;", "&"))
    assert "family read" in linked and f"name=circle value='{cid}'" in linked
    _, public = b.get("/app/link?u=" + urllib.parse.quote(PAGE, safe=""))
    assert "family read" not in public
    _, tagged = b.get(f"/app/circle/{cid}/tag/books")
    assert "family read" in tagged and "#books" in tagged
    _, other = b.get("/app/link?u=" + urllib.parse.quote(PAGE, safe="") + "&circle=" + "0" * 32)
    assert "Not a circle of yours" in other
    assert schema.web_of({"links": [["quote-url", PAGE]]})["url"] == PAGE


def test_a_shared_link_can_go_to_a_circle(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
    acct = server.web.accounts["alice"]
    cid = acct.run(lambda: acct.p.circle_create("Family"))
    q = urllib.parse.urlencode({"url": PAGE, "text": "so good"})
    _, page = b.get("/app/share?" + q)  # (the public box, and each circle with what was shared)
    to = "/app/link?u=" + urllib.parse.quote(PAGE, safe="") + f"&circle={cid}&t=so%20good"
    assert f"href='{to}'>🔒 Family</a>" in page
    _, page = b.get(to)
    assert f"name=circle value='{cid}'" in page and ">so good</textarea>" in page
