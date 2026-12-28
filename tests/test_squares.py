"""Squares (design C.SQ): open communities. A square is a public room whose
posts are the microblog's, each on its author's site with a `room` link;
its team grows by itself (moderators name moderators, coulomb.standing),
and what the team hides or bans is left out wherever its posts show."""

import posixpath
import re
from urllib.parse import quote

import pytest

from chat import attach
from chat.rooms import RoomError
from coulomb import square_refs
from coulomb.crypto import SigningKey
from coulomb.ids import object_text
from coulomb.services import LocalNet, Sequencer
from coulomb.standing import decide
from coulomb_app.webpage import square_href
from microblog.app import App
from microblog.text import render_text

SEQ = "https://seq.example/"


# --- who counts (coulomb.standing) -----------------------------------------------------------


def _name(by, target, admin=False):
    return {"kind": "mod", "by": by, "target": target, "loc": None, "admin": admin}


def _v(kind, by, target):
    return {"kind": kind, "by": by, "target": target, "loc": None, "admin": False}


def test_moderators_name_moderators_and_go_with_whoever_named_them():
    o, a, b, c, d = b"o", b"a", b"b", b"c", b"d"
    found = [_name(o, a), _name(a, b), _name(b, c), _name(d, b)]  # (d isn't on the team: its naming doesn't count)
    got = decide({o}, found)
    assert set(got["mods"]) == {o, a, b, c} and set(got["admins"]) == {o}
    # a takes back its naming of b: b goes, and c with it (named only by b)
    got = decide({o}, [x for x in found if x["target"] != b or x["by"] != a])
    assert set(got["mods"]) == {o, a}
    # named twice: one naming is enough
    assert set(decide({o}, [*found, _name(a, c)])["mods"]) == {o, a, b, c}


def test_admins_take_moderators_off_and_bans_go_by_rank():
    o, a, m, n, x = b"o", b"a", b"m", b"n", b"x"
    found = [_name(o, a, admin=True), _name(a, m), _name(m, n)]
    got = decide({o}, found)
    assert set(got["admins"]) == {o, a} and set(got["mods"]) == {o, a, m, n}
    # an admin takes m off the team, whoever named them; n goes too
    assert set(decide({o}, [*found, _v("unmod", a, m)])["mods"]) == {o, a}
    # a moderator's unmod doesn't count, nor an admin's against an admin (only the owner's)
    assert set(decide({o}, [*found, _v("unmod", m, n)])["mods"]) == {o, a, m, n}
    assert set(decide({o}, [*found, _name(o, x, admin=True), _v("unmod", a, x)])["admins"]) == {o, a, x}
    assert set(decide({o}, [*found, _v("unmod", o, a)])["admins"]) == {o}
    # bans: a moderator bans someone off the team; banning a moderator takes an admin, an admin the owner
    assert decide({o}, [*found, _v("ban", n, x)])["banned"] == {x}
    assert decide({o}, [*found, _v("ban", n, m)])["banned"] == set()
    got = decide({o}, [*found, _v("ban", a, m)])
    assert got["banned"] == {m} and set(got["mods"]) == {o, a}  # (n was m's: gone too)
    assert decide({o}, [*found, _v("ban", a, o)])["banned"] == set()  # (the owner can't be banned)
    assert decide({o}, [*found, _v("ban", o, a)])["banned"] == {a}


# --- squares over rooms ---------------------------------------------------------------------


@pytest.fixture
def town(world):
    net = LocalNet()
    seq = Sequencer(SigningKey.generate(), clock=world.clock)
    net.services[SEQ] = seq
    people = {}
    for name in ("alice", "bob", "carol", "dave"):
        app = App(world.identity(name), world.fetcher)
        app.set_profile(name.title())
        chat = attach(app)
        app.repo.dm.net = net
        world.build_publish(app.repo, name)
        people[name] = (app, chat)
    alice = people["alice"][0]
    alice.repo.set_services([{"kind": "sequencer", "url": SEQ, "key": seq.key.public}])
    world.build_publish(alice.repo, "alice")
    return world, people


def publish(world, people, *names):
    for name in names:
        app, chat = people[name]
        world.build_publish(app.repo, name)
        chat.rooms.announce()


def feed(app, rid):
    return [c["text"] for c in app.view(["square", object_text(rid)])["cards"]]


def test_a_squares_posts_from_people_not_followed(town):
    world, people = town
    (alice, ac), (bob, bc), (carol, _), _ = people.values()
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    publish(world, people, "alice")
    for name in ("bob", "carol"):
        app, chat = people[name]
        chat.rooms.join(ac.rooms.code(rid))
        app.sync()
    assert bc.rooms.is_square(rid) and bc.rooms.squares() == [rid]
    with pytest.raises(ValueError, match="join it first"):
        people["dave"][0].post("not in it", square=rid)

    tomatoes = bob.post("my tomatoes are in #garden", square=rid)
    publish(world, people, "bob")
    carol.sync()
    assert feed(carol, rid) == ["my tomatoes are in #garden"] and bob.me not in carol.following()
    assert carol.view(["home"])["cards"] == []  # (Home is whom I follow: the square's posts stay in it)
    card = carol.view(["post", object_text(tomatoes)])["focus"]
    assert card["square"] == {"id": object_text(rid), "name": "Gardening", "mod": False, "hidden": False,
                              "at": world.url("alice")}

    # a reply stays in the square; a reaction too: everyone in it reads them
    reply = carol.post("what kind?", reply_to=tomatoes)
    carol.react(tomatoes, "🍅")
    carol.like(tomatoes)
    publish(world, people, "carol")
    for app in (alice, bob):
        app.sync()
    v = alice.view(["square", object_text(rid)])
    assert [c["text"] for c in v["cards"]] == ["my tomatoes are in #garden"]
    assert v["threads"][0]["replies"][0]["card"]["text"] == "what kind?"
    assert v["cards"][0]["counts"]["react"] == {"❤️": 1, "🍅": 1}
    assert carol.store.entity(reply).record["links"].count(["room", rid]) == 1
    assert [n["kind"] for n in bob.view(["notifications"])["notes"]][:1] in (["reply"], ["react"])

    # an article in the square, and an edit: pointed at again, read again
    alice.article("Composting", "start with leaves", square=rid)
    bob.edit_post(tomatoes, "my tomatoes are in! #garden")
    publish(world, people, "alice", "bob")
    carol.sync()
    assert feed(carol, rid) == ["start with leaves", "my tomatoes are in! #garden"]
    with pytest.raises(ValueError, match="square"):
        carol.post("elsewhere", reply_to=tomatoes, square=b"\x01" * 33)


def test_the_team_grows_by_itself_and_its_hides_and_bans_apply(town):
    world, people = town
    (alice, ac), (bob, bc), (carol, cc), (dave, dc) = people.values()
    rid = ac.rooms.create("Gardening", square=True)
    publish(world, people, "alice")
    for name in ("bob", "carol", "dave"):
        app, chat = people[name]
        chat.rooms.join(ac.rooms.code(rid))
        app.sync()
    for name, app in (("bob", bob), ("carol", carol), ("dave", dave)):
        app.post(f"hello from {name}", square=rid)
    publish(world, people, "bob", "carol", "dave")
    for app in people.values():
        app[0].sync()

    with pytest.raises(RoomError, match="moderators"):
        bc.rooms.set_mod(rid, carol.me)
    ac.rooms.set_mod(rid, bob.me)  # (the owner names bob; bob names carol: moderators name moderators)
    publish(world, people, "alice")
    bob.sync()
    with pytest.raises(RoomError, match="admins"):
        bc.rooms.set_mod(rid, carol.me, admin=True)
    bc.rooms.set_mod(rid, carol.me)
    publish(world, people, "bob")
    for app, _ in people.values():
        app.sync()
    assert set(dc.rooms.mods(rid)) == {alice.me, bob.me, carol.me}
    assert dave.view(["square", object_text(rid)])["square"]["mod"] is False

    # carol hides dave's post: gone for everyone; the team sees it, marked
    daves = next(c for c in alice.view(["square", object_text(rid)])["cards"] if c["text"] == "hello from dave")
    cc.rooms.hide(rid, dave.posts_by(dave.me)[0])
    publish(world, people, "carol")
    for app, _ in people.values():
        app.sync()
    assert feed(dave, rid) == ["hello from carol", "hello from bob"]
    team = alice.view(["square", object_text(rid)])["cards"]
    assert [c["square"]["hidden"] for c in team] == [True, False, False] and team[0]["id"] == daves["id"]

    # dave is banned: his replies are left out under anyone's post, on its page and in counts
    bobs = bob.posts_by(bob.me)[0]
    cc.rooms.hide(rid, dave.posts_by(dave.me)[0], False)
    dave.post("buy my stuff", reply_to=bobs)
    publish(world, people, "carol", "dave")
    bob.sync()
    assert bob.card(bobs)["counts"]["reply"] == 1
    cc.rooms.ban(rid, dave.me)
    publish(world, people, "carol")
    bob.sync()
    assert bob.card(bobs)["counts"]["reply"] == 0 and bob.view(["post", object_text(bobs)])["replies"] == []
    assert "hello from dave" not in feed(bob, rid)

    # the owner takes bob off the team: carol, whom only bob named, goes with him
    ac.rooms.set_mod(rid, bob.me, False)
    publish(world, people, "alice")
    for app, _ in people.values():
        app.sync()
    assert set(dc.rooms.mods(rid)) == {alice.me} and "hello from dave" in feed(dave, rid)


def test_an_admin_takes_a_moderator_off_whoever_named_them(town):
    world, people = town
    (alice, ac), (bob, bc), (carol, cc), (dave, _) = people.values()
    rid = ac.rooms.create("Birds", square=True)
    publish(world, people, "alice")
    for name in ("bob", "carol", "dave"):
        app, chat = people[name]
        chat.rooms.join(ac.rooms.code(rid))
        app.sync()
        app.post(f"{name} was here", square=rid)
        publish(world, people, name)
    for app, _ in people.values():
        app.sync()
    ac.rooms.set_mod(rid, bob.me, admin=True)  # (an admin: the owner's stand-in)
    publish(world, people, "alice")
    bob.sync()
    bc.rooms.set_mod(rid, carol.me)
    publish(world, people, "bob")
    carol.sync()
    cc.rooms.set_mod(rid, dave.me)
    publish(world, people, "carol")
    for app, _ in people.values():
        app.sync()
    assert set(ac.rooms.mods(rid)) == {alice.me, bob.me, carol.me, dave.me} and set(ac.rooms.admins(rid)) == {alice.me, bob.me}
    with pytest.raises(RoomError, match="owner"):
        bc.rooms.set_mod(rid, alice.me, False)
    bc.rooms.set_mod(rid, dave.me, False)  # (named by carol, not bob: an unmod takes him off)
    publish(world, people, "bob")
    alice.sync()
    assert set(ac.rooms.mods(rid)) == {alice.me, bob.me, carol.me}
    assert alice.view(["square", object_text(rid)])["square"]["admin"] is True


def test_a_square_with_no_sequencer(town):
    """Made on a static host: read from its people's sites, as a room with no sequencer; posting
    takes being in it (added by someone in it)."""
    world, people = town
    _, (bob, bc), (carol, cc), _ = people.values()
    rid = bc.rooms.create("Porch", square=True)
    publish(world, people, "bob")
    cc.rooms.join(bc.rooms.code(rid))
    carol.sync()
    bc.rooms.add(rid, carol.me, world.url("carol"))
    bob.post("sit a while", square=rid)
    publish(world, people, "bob")
    carol.sync()
    carol.post("thanks", square=rid)
    publish(world, people, "carol")
    bob.sync()
    assert feed(bob, rid) == ["thanks", "sit a while"] and feed(carol, rid) == ["thanks", "sit a while"]


# --- circles: the same team keeps a circle's feed (C.SQ's parity with circles) ----------------


def test_a_circles_team_hides_posts_and_replies(world):
    from chat import attach as attach_chat

    apps = {n: App(world.identity(n), world.fetcher) for n in ("alice", "bob", "carol")}
    chats = {}
    for n, a in apps.items():
        a.set_profile(n.title())
        a.repo.dm.ensure_devkeys()
        chats[n] = attach_chat(a)
    for n, a in apps.items():
        world.publish_app(a, n)
    a, b, c = apps.values()
    for x, y in ((a, "bob"), (a, "carol"), (b, "alice"), (c, "alice")):
        x.follow(apps[y].me, world.url(y))
    for x in apps.values():
        x.sync()
    cid = a.repo.circles.create("Book club")
    a.repo.circles.add(cid, [b.me, c.me])
    world.rounds(apps)
    pid = c.post("chapter 3 spoilers", circle=cid)
    keep = b.post("chapter 3 thoughts", circle=cid)
    world.rounds(apps)
    reply = c.post("more spoilers", reply_to=keep)
    world.rounds(apps)
    with pytest.raises(ValueError, match="admins and moderators"):
        b.circle_posts.hide(pid)
    # the admin names bob a moderator, in the circle's chat; bob hides carol's post and reply
    chats["alice"].circle_chats.moderate("circle-" + cid.hex(), "mod", b.me)
    world.rounds(apps)
    assert b.view(["circle", cid.hex()])["cards"][0]["circle"]["mod"] is True
    b.circle_posts.hide(pid)
    b.circle_posts.hide(reply)
    world.rounds(apps)
    assert [x["text"] for x in c.view(["circle", cid.hex()])["cards"]] == ["chapter 3 thoughts"]
    assert c.view(["post", object_text(keep)])["tree"] == []
    team = a.view(["circle", cid.hex()])["cards"]  # (the team sees what it hid, marked)
    assert [(x["text"], x["circle"]["hidden"]) for x in team] == [("chapter 3 thoughts", False),
                                                                    ("chapter 3 spoilers", True)]
    b.circle_posts.hide(pid, False)
    world.rounds(apps)
    assert [x["text"] for x in c.view(["circle", cid.hex()])["cards"]] == ["chapter 3 thoughts", "chapter 3 spoilers"]


# --- the web app: squares beside circles ---------------------------------------------------------


def test_squares_on_the_web(tmp_path):
    import html
    import re

    from .test_hosted import Browser, Server, card_of

    server = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        _squares_on_the_web(server, html, re, Browser, card_of)
    finally:
        server.web.stop()


def _squares_on_the_web(server, html, re, Browser, card_of):

    bs = {n: Browser(server) for n in ("alice", "bob", "carol")}
    for n, b in bs.items():
        b.post("/app/signup", name=n, password="correct horse " + n)
    a, b, c = bs.values()
    _, page = a.post("/app/squares/create", name="Gardening", about="dirt and seeds", listed="1", back="/app/spaces")
    sid = re.search(r"/app/square/(c1o[a-z2-7.]+)/people", page).group(1)
    assert "<span class=space-title>▢ Gardening</span>" in page and re.search(r"class='space c\d sq on'", page)
    assert "dirt and seeds" in page and "Post in Gardening" in page
    _, page = b.get("/app/spaces")
    assert "<h2>Circles</h2>" in page and "<h2>Squares</h2>" in page and "▢ Gardening" in page
    code = html.unescape(re.search(r"name=code value='([^']+)'", page).group(1))
    for x in (b, c):
        _, page = x.post("/app/squares/join", code=code, back="/app/spaces")
    assert f"/app/square/{sid}" in page and "▢ Gardening" in page
    b.post("/app/post", text="my tomatoes are in", square=sid, back=f"/app/square/{sid}")
    server.web.sync_all(wait=True)
    server.web.sync_all(wait=True)

    _, page = c.get(f"/app/square/{sid}")
    assert "my tomatoes are in" in page
    pid = re.search(r'<article class="card[^"]*" id="p-([^"]+)"', page).group(1)
    link = re.search(rf'href="(/app/square/{sid}\?at=[^"]+)">▢ Gardening', card_of(page, pid)).group(1)
    assert "Hide for everyone" not in page
    d = Browser(server)  # (someone not in it, from the post's link: it's read for them, to look at)
    d.post("/app/signup", name="dave", password="correct horse dave")
    _, seen = d.get(html.unescape(link))
    assert "my tomatoes are in" in seen and ">Join</button>" in seen and "Post in Gardening" not in seen
    _, seen = d.get(f"/app/square/{sid}")  # (looked at: read until joined, or a week)
    assert "my tomatoes are in" in seen
    d.post("/app/post", text="sneaky", square=sid, back=f"/app/square/{sid}")
    assert "sneaky" not in d.get(f"/app/square/{sid}")[1]
    assert "my tomatoes are in" not in c.get("/app/")[1]  # (carol doesn't follow bob: it stays in the square)
    assert "Gardening" not in c.get("/app/messages")[1].split("<main")[1]  # (its chat is in the square)
    side = re.search(r"<header class='site app'[^>]*>.*?</header>", page, re.DOTALL).group(0)
    assert f"/app/rooms/{sid}" in side and f"/app/square/{sid}/people" in side

    # the owner's team: hide for everyone, and name bob a moderator from the people page
    _, page = a.get(f"/app/square/{sid}")
    assert "Hide for everyone" in card_of(page, pid) and "Ban" in card_of(page, pid)
    shown, menu = card_of(page, pid).split("<details class=more>")  # (moderation: behind ⋯, not by Reply)
    assert "Hide for everyone" in menu and ">Ban</button>" in menu and "Report" in menu
    assert "Quote" in shown and "Repost" in shown and "Ban" not in shown and "Hide" not in shown
    a.post("/app/squares/hide", square=sid, id=pid, on="1", back=f"/app/square/{sid}")
    _, page = a.get(f"/app/square/{sid}")
    assert "hidden by its team" in card_of(page, pid) and "Show again" in card_of(page, pid)
    server.web.sync_all(wait=True)
    assert "my tomatoes are in" not in c.get(f"/app/square/{sid}")[1]
    _, page = a.get(f"/app/square/{sid}/people")
    assert "Make moderator" in page and "Its address, to share" in page
    assert f"sq/{sid}.html'>On your site</a>" in page  # (the owner's square: pages on her site)
    _, page = b.get(f"/app/square/{sid}/people")
    assert "Show it on your site" in page
    b.post("/app/squares/show", square=sid, back=f"/app/square/{sid}/people")
    assert f"sq/{sid}.html'>On your site</a>" in b.get(f"/app/square/{sid}/people")[1]
    _, page = a.get(f"/app/square/{sid}/people")
    bob_id = re.search(r"/app/people/(c1i[a-z2-7]+)'>bob</a>", page).group(1)
    a.post("/app/squares/mod", square=sid, identity=bob_id, on="1", back=f"/app/square/{sid}/people")
    server.web.sync_all(wait=True)
    _, page = b.get(f"/app/square/{sid}/people")
    assert "Take off the team" not in page.split("bob</a>")[0] and "moderator" in page
    _, page = b.get(f"/app/square/{sid}")
    assert "hidden by its team" in page  # (bob is on the team now: he sees what it hid)

    # +name: suggested as it's typed, and linked to the square in what's posted
    import json
    assert json.loads(c.post("/app/mentions", q="+gar")[1]) == [
        {"name": "Gardening", "shown": "+gardening", "insert": "+gardening "}]
    assert json.loads(c.post("/app/mentions", q="+zz")[1]) == []
    assert f'href="/app/square/{sid}?at=' in c.post("/app/preview", text="come to +gardening", **{"as": "post"})[1]
    c.post("/app/post", text="come to +gardening", back="/app/")
    _, page = c.get("/app/")
    assert re.search(rf'<a class=square-ref href="/app/square/{sid}\?at=[^"]+">\+gardening</a>', page)

    # a picture post's caption too; and on a tag's page, a picture post opens the gallery's page for it
    from .test_hosted import PNG
    c.post("/app/gallery/post", text="my plot +gardening #plots", alt="dirt", files=[("dot.png", PNG)])
    _, page = c.get("/app/gallery")
    pic = re.search(r"href='/app/gallery/p/([^'?]+)'", page).group(1)
    _, page = c.get(f"/app/gallery/p/{pic}")
    assert re.search(rf'<a class=square-ref href="/app/square/{sid}\?at=[^"]+">\+gardening</a>', page)
    assert c.get(f"/app/post/{pic}")[1] == page

    # a square's post's #tag: the square's posts with it
    c.post("/app/post", text="#seeds sown", square=sid, back=f"/app/square/{sid}")
    _, page = c.get(f"/app/square/{sid}")
    assert f"href=\"/app/square/{sid}/tag/seeds\"" in page
    _, page = c.get(f"/app/square/{sid}/tag/seeds")
    assert "<h2>#seeds</h2>" in page and "</a> sown" in page and "my tomatoes" not in page

    # the square's own pictures: its Gallery, with its feed, chat and people
    _, page = c.get(f"/app/gallery/square/{sid}")
    assert f"href=/app/gallery/square/{sid}" in page and "Post in Gardening" in page  # (its menu; its composer)
    c.post("/app/gallery/post", text="in the square", alt="seeds", square=sid, files=[("dot.png", PNG)])
    _, page = c.get(f"/app/gallery/square/{sid}")
    sqpic = re.search(r"href='/app/gallery/p/([^'?]+)'", page).group(1)
    _, page = c.get(f"/app/gallery/p/{sqpic}")
    assert f"href='/app/gallery/square/{sid}'>▢ Gardening</a>" in page
    server.web.sync_all(wait=True)
    server.web.sync_all(wait=True)
    _, page = a.get(f"/app/gallery/p/{sqpic}")  # (its owner: the team's buttons)
    assert "Hide for everyone" in page and ">Ban</button>" in page
    menu = page.split("<details class=more>")[1].split("</details>")[0]  # (the picture's: behind ⋯)
    assert "Hide for everyone" in menu and ">Ban</button>" in menu
    a.post("/app/squares/hide", square=sid, id=sqpic, on="1", back=f"/app/gallery/p/{sqpic}")
    assert "hidden by its team" in a.get(f"/app/gallery/p/{sqpic}")[1]
    server.web.sync_all(wait=True)
    assert "seeds" not in d.get(f"/app/gallery/square/{sid}")[1]  # (someone looking: what it hid is left out)
    _, page = d.get(f"/app/gallery/square/{sid}")
    assert ">Join</button>" in page and "Post in Gardening" not in page


def test_looking_at_a_square_without_joining_it(town):
    from chat import rooms as rooms_mod

    world, people = town
    (_alice, ac), (bob, bc), _, (dave, dc) = people.values()
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    tomatoes = bob.post("my tomatoes are in", square=rid)
    publish(world, people, "bob")

    assert dc.rooms.peek(ac.rooms.code(rid)) == rid
    dave.sync()
    assert feed(dave, rid) == ["my tomatoes are in"]  # (read as if in it)
    assert dc.rooms.squares() == [] and rid not in dc.rooms.joined()  # (not in it: not among my spaces)
    with pytest.raises(ValueError, match="join the square first"):
        dave.post("me too", square=rid)
    with pytest.raises(ValueError, match="join the square first"):
        dave.post("what kind?", reply_to=tomatoes)
    with pytest.raises(ValueError, match="join the square first"):
        dave.react(tomatoes, "🍅")

    # a week not looked at: no longer read
    world.clock.t += rooms_mod.PEEK_FOR_MS + 1
    assert dc.rooms.peeking() == {}
    assert dc.rooms.peek(ac.rooms.code(rid)) == rid  # (looked at again)
    dc.rooms.join(ac.rooms.code(rid))  # (joined: in it, no longer only looked at)
    assert dc.rooms.peeking() == {} and dc.rooms.squares() == [rid]
    dave.post("me too", square=rid)


# --- a square's pages on sites: read with no app ------------------------------------------------


def site_page(world, name, path):
    p = world.hosts[name].root / path
    return p.read_text() if p.exists() else None


def test_a_square_has_pages_on_the_sites_that_show_it(town):
    world, people = town
    (alice, ac), (bob, _bc), (carol, _cc), _ = people.values()
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    alice.show_square(rid)
    publish(world, people, "alice")
    for name in ("bob", "carol"):
        people[name][1].rooms.join(ac.rooms.code(rid))
        people[name][0].sync()
    tomatoes = bob.post("my tomatoes are in", square=rid)
    beans = carol.post("beans!", square=rid)
    publish(world, people, "bob", "carol")
    carol.sync()
    carol.post("what kind?", reply_to=tomatoes)
    publish(world, people, "carol")
    alice.sync()
    world.publish_app(alice, "alice")

    sid = object_text(rid)
    page = site_page(world, "alice", f"sq/{sid}.html")
    assert "my tomatoes are in" in page and "beans!" in page and "what kind?" in page  # (threads, as the feed's)
    assert "dirt and seeds" in page and f"#{sid}" in page  # (its address, to join it in an app)
    assert page.index("beans!") < page.index("my tomatoes are in")  # (newest first)
    month = next(iter((world.hosts["alice"].root / "sq" / sid).iterdir())).name
    assert "beans!" in site_page(world, "alice", f"sq/{sid}/{month}")
    for path in (f"sq/{sid}.html", f"sq/{sid}/{month}"):  # (its pages' own links lead somewhere on the site)
        here = site_page(world, "alice", path)
        base = path.rsplit("/", 1)[0] + "/"
        for href in re.findall(r'(?:href|src)="([^"#:]+)"', here):
            target = posixpath.normpath(base + href)
            assert (world.hosts["alice"].root / target).exists(), (path, href)
        assert ('href="../style.css"' if path.count("/") == 1 else 'href="../../style.css"') in here
    assert f'href="sq/{sid}.html"' in site_page(world, "alice", "squares.html")
    assert 'href="squares.html"' in site_page(world, "alice", "index.html")  # (a Squares tab)

    # on bob's site, his post says which square, linked to the page of the site that shows it
    world.publish_app(bob, "bob")
    post = site_page(world, "bob", f"post/{object_text(tomatoes)}.html")
    assert f"{world.url('alice')}sq/{sid}.html" in post and "Gardening" in post
    assert site_page(world, "bob", f"sq/{sid}.html") is None  # (bob doesn't show it)

    # the team hides beans: gone from the page
    ac.rooms.hide(rid, beans)
    world.publish_app(alice, "alice")
    assert "beans!" not in site_page(world, "alice", f"sq/{sid}.html")

    alice.show_square(rid, False)
    world.publish_app(alice, "alice")
    assert site_page(world, "alice", f"sq/{sid}.html") is None and 'href="squares.html"' not in \
        site_page(world, "alice", "index.html")


# --- +name: a text names a square, as @handle names a person -------------------------------------


def test_a_post_names_a_square_with_a_plus(town):
    world, people = town
    (alice, ac), (bob, bc), (_carol, cc), _ = people.values()
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    alice.show_square(rid)
    other = cc.rooms.create("Book Club", square=True)
    publish(world, people, "alice", "carol")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()

    eid = bob.post("come to +Gardening! not +bookclub, nor C++ or +1")
    rec = bob.store.entity(eid).record
    assert rec["squares"] == {"gardening": [rid, world.url("alice")]}  # (one it knows; the other it doesn't)
    world.publish_app(bob, "bob")
    page = site_page(world, "bob", f"post/{object_text(eid)}.html")
    assert f'<a class=square-ref href="{world.url("alice")}sq/{object_text(rid)}.html">+Gardening</a>' in page
    assert "+bookclub" in page and "sq/" + object_text(other) not in page
    card = bob.view(["post", object_text(eid)])["focus"]
    assert card["squares"] == {"gardening": [object_text(rid), world.url("alice")]}

    # an edit keeps what a name meant; [text](+name) shows its own text
    bc.rooms.peek(cc.rooms.code(other))
    bob.sync()
    bob.edit_post(eid, "come to [the garden](+gardening), and +book-club")
    rec = bob.store.entity(eid).record
    assert rec["squares"] == {"gardening": [rid, world.url("alice")], "bookclub": [other, world.url("carol")]}
    world.publish_app(bob, "bob")
    page = site_page(world, "bob", f"post/{object_text(eid)}.html")
    assert ">the garden</a>" in page and f'{world.url("carol")}sq/{object_text(other)}.html">+book-club</a>' in page

    # on alice's site, which shows the square: its page there
    mine = alice.post("come to +gardening")
    world.publish_app(alice, "alice")
    page = site_page(world, "alice", f"post/{object_text(mine)}.html")
    assert f'href="../sq/{object_text(rid)}.html">+gardening</a>' in page

    # a chat message says it the same way: a room's (its square's chat) and a message's
    said = bc.rooms.say(rid, "more at +bookclub")
    msg = next(m for m in bc.rooms.messages(rid) if m["id"] == said)
    assert msg["squares"] == {"bookclub": [object_text(other), world.url("carol")]}
    # (messages and groups go the same way: `mentioned`, which an edit keeps what they meant by)
    rec = bc.mentioned({"type": "x", "text": "see +gardening"}, "see +gardening")
    assert square_refs.of(rec) == {"gardening": (rid, world.url("alice"))}
    assert square_refs.of(bc.mentioned(rec, "see +gardening")) == square_refs.of(rec)
    html = render_text("see +gardening", at_href=square_refs.href(None, square_refs.shown(rec), square_href))
    assert f'href="/app/square/{object_text(rid)}?at={quote(world.url("alice"), safe="")}">+gardening</a>' in html

    # one my sequencer lists counts too, once its list is read
    dave, dc = people["dave"]
    assert "squares" not in dave.store.entity(dave.post("+gardening?")).record
    dave.repo.set_services(alice.repo.authority.services)
    dc.rooms.listed()
    assert square_refs.of(dave.store.entity(dave.post("+gardening!")).record) == {"gardening": (rid, world.url("alice"))}

    # two squares answering to one name: neither is meant
    ac.rooms.create("gardening!", square=True)
    assert "squares" not in alice.store.entity(alice.post("see +gardening")).record


def test_a_gallerys_pages_link_names_people_and_tags(town):
    """The gallery's own pages link a caption's and a comment's +names, @mentions and #tags as the
    site's posts do; the site's tag pages, which list picture posts too, link them to theirs."""
    import gallery
    from gallery import photo_path

    from .test_look import png

    world, people = town
    (alice, ac), (bob, _bc), _, _ = people.values()
    ga, gb = gallery.attach(alice.host), gallery.attach(bob.host)
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    alice.show_square(rid)
    publish(world, people, "bob")
    alice.follow(bob.me, world.url("bob"))
    bob.follow(alice.me, world.url("alice"))
    pic = ga.post("my plot with @bob, +gardening #plots", [(png(4, 4), "image/png", "dirt")])
    world.publish_app(alice, "alice")
    bob.sync()
    gb.comment(pic, "lovely, @alice")
    world.publish_app(bob, "bob")
    alice.sync()
    world.publish_app(alice, "alice")

    page = site_page(world, "alice", "gallery/" + photo_path(pic))
    cap = page[page.index("<div class=caption>"):]
    assert f'href="{world.url("bob")}">@bob</a>' in cap
    assert f'<a class=square-ref href="../../sq/{object_text(rid)}.html">+gardening</a>' in cap  # (shown here)
    assert '<a class=tag href="../../gallery/tag/plots.html">#plots</a>' in cap  # (the gallery's, as the app's)
    assert 'href="../../index.html">@alice</a>' in page.split("class=comments")[1]  # (my own: my front page)
    assert ">Squares</a>" in page[:page.index("<main")]  # (the site's tabs, Squares among them)
    tag = site_page(world, "alice", "tag/plots.html")
    assert f'href="../gallery/{photo_path(pic)}"' in tag and f"post/{object_text(pic)}" not in tag


def test_picture_posts_in_a_square(town):
    """The gallery in a square, as its feed: picture posts with a room link, read from its people,
    their comments and reactions in it too; posting takes joining; what its team hid or its
    banned posted is left out, wherever its pictures show (its team sees what it hid, marked)."""
    import gallery
    from gallery.schema import COMMENT, REACT

    from .test_look import png

    world, people = town
    (alice, ac), (bob, _bc), (carol, _cc), (dave, _) = people.values()
    g = {n: gallery.attach(people[n][0].host) for n in people}
    rid = ac.rooms.create("Gardening", "dirt and seeds", square=True)
    publish(world, people, "alice")
    for name in ("bob", "carol"):
        people[name][1].rooms.join(ac.rooms.code(rid))
        people[name][0].sync()
    pic = lambda: [(png(4, 4), "image/png", "a plot")]

    with pytest.raises(ValueError, match="join"):
        g["dave"].post("not in it", pic(), square=rid)
    tomatoes = g["bob"].post("my tomatoes", pic(), square=rid)
    g["carol"].post("beans", pic(), square=rid)
    elsewhere = g["bob"].post("not in the square", pic())
    publish(world, people, "bob", "carol")
    for name in ("alice", "bob", "carol"):
        people[name][0].sync()
    feed = lambda n, **kw: [x["caption"] for x in g[n].feed(square=rid, **kw)["items"]]
    assert feed("alice") == ["beans", "my tomatoes"] and "not in the square" not in feed("alice")
    assert g["alice"].photo(tomatoes)["square"]["name"] == "Gardening"

    note = g["alice"].comment(tomatoes, "lovely")
    g["alice"].react(tomatoes, "🍅")
    held = lambda eid: alice.store.entity(eid).record
    assert held(note)["type"] == COMMENT and ["room", rid] in held(note)["links"]
    react = next(e for e in g["alice"]._linking("gallery.react", tomatoes, REACT))
    assert ["room", rid] in react.record["links"]
    people["dave"][1].rooms.peek(ac.rooms.code(rid))  # (looking, not joined: reading, not posting)
    dave.sync()
    assert "my tomatoes" in [x["caption"] for x in g["dave"].feed(square=rid)["items"]]
    with pytest.raises(ValueError, match="join"):
        g["dave"].comment(tomatoes, "hi")
    with pytest.raises(ValueError, match="join"):
        g["dave"].react(tomatoes, "👀")

    # its team: alice (its owner) hides bob's, bans carol
    ac.rooms.hide(rid, tomatoes)
    ac.rooms.ban(rid, carol.me)
    publish(world, people, "alice")
    bob.sync()
    assert feed("bob") == []  # (hidden; carol banned)
    assert feed("alice") == ["my tomatoes"] and g["alice"].photo(tomatoes)["square"]["hidden"]  # (marked)
    bob.follow(carol.me, world.url("carol"))
    bob.sync()
    home = [x["caption"] for x in g["bob"].feed()["items"]]
    assert "beans" not in home and "not in the square" in home  # (Home too leaves it out)
    assert elsewhere


    # on the sites: the square's pictures on a site that shows it, as its feed is (and Pictures beside it)
    from gallery import photo_path

    ac.rooms.hide(rid, tomatoes, False)
    mine = g["alice"].post("my own plot", pic(), square=rid)
    alice.show_square(rid)
    alice.sync()  # (its people's sites noted: their pictures' pages)
    world.publish_app(alice, "alice")
    world.publish_app(bob, "bob")
    sid = object_text(rid)
    page = site_page(world, "alice", f"gallery/sq/{sid}.html")
    assert f'href="../../sq/{sid}.html">Gardening</a>' in page
    assert f'href="../../gallery/{photo_path(mine)}"' in page and 'alt="a plot"' in page  # (mine: its picture)
    assert f'href="{world.url("bob")}gallery/{photo_path(tomatoes)}"' in page  # (bob's: on his site, elsewhere)
    assert "my tomatoes" in page and "beans" not in page  # (carol's banned)
    assert f'href="../gallery/sq/{sid}.html">Pictures</a>' in site_page(world, "alice", f"sq/{sid}.html")
    assert f'href="../sq/{sid}.html">▢ Gardening</a>' in site_page(world, "alice", f"gallery/{photo_path(mine)}")
    theirs = site_page(world, "bob", f"gallery/{photo_path(tomatoes)}")  # (bob doesn't show it: its owner's site)
    assert f'href="{world.url("alice")}sq/{sid}.html">▢ Gardening</a>' in theirs


def test_a_squares_tags_and_articles(town):
    """As a circle's: a square's posts with a #tag, and its articles, each a view of its own."""
    world, people = town
    (_alice, ac), (bob, bc), _, _ = people.values()
    rid = ac.rooms.create("Gardening", square=True)
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    bob.post("my #tomatoes are in", square=rid)
    bob.post("and #beans", square=rid)
    bob.post("#tomatoes elsewhere")
    bob.article("Growing tomatoes", "Words.", square=rid)
    sid = object_text(rid)
    texts = lambda *r: [c.get("title") or c["text"] for c in bob.view(["square", sid, *r])["cards"]]
    assert texts("tag", "tomatoes") == ["my #tomatoes are in"]
    assert texts("articles") == ["Growing tomatoes"]
    v = bob.view(["square", sid])
    assert v["square"]["articles"] and len(v["cards"]) == 3
    assert bob.view(["square", sid, "tag", "Tomatoes"])["heading"] == "#tomatoes"


def test_a_squares_site_pages_go_back_in_parts(town, monkeypatch):
    """A square's pages on a site keep everything: its newest, then each month's, a month in parts
    (counted from its start, so a full part never changes), for its feed and its pictures alike."""
    import gallery
    import gallery.part
    import microblog.views
    from gallery import photo_path
    from microblog import rank

    from .test_look import png

    monkeypatch.setattr(microblog.views, "SQ_MONTH_PART", 2)
    monkeypatch.setattr(gallery.part, "SQ_PICTURES", 2)
    world, people = town
    alice, ac = people["alice"]
    g = gallery.attach(alice.host)
    rid = ac.rooms.create("Gardening", square=True)
    posts = [alice.post(f"post {i}", square=rid) for i in range(5)]
    pics = [g.post(f"picture {i}", [(png(4, 4), "image/png", "a plot")], square=rid) for i in range(5)]
    alice.show_square(rid)
    world.publish_app(alice, "alice")
    sid, m = object_text(rid), rank.month_of(alice.store.entity(posts[0]).created)
    for pre, show in (("", lambda x: f"post {x}<"), ("gallery/", lambda x: f'gallery/{photo_path(pics[x])}"')):
        part = lambda i, _pre=pre: site_page(world, "alice", f"{_pre}sq/{sid}/{m}{f'-{i}' if i else ''}.html")
        assert show(0) in part(1) and show(1) in part(1) and show(2) not in part(1)
        assert show(2) in part(2) and show(3) in part(2)
        assert show(4) in part(0) and show(3) not in part(0)  # (its newest part: 1..n)
        assert f"{m}-1.html" in part(0) and "aria-current=page>newest" in part(0)
