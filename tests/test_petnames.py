"""Petnames and the short ID tag (design C.N.1): what I call someone, kept in my own box and
never published, shown wherever the app shows them (social, chat, gallery, circles, squares);
and a name that reads as someone else's I know, shown with its short tag."""

import html
import re

import pytest

from coulomb.ids import parse_identity
from coulomb.mentions import short_id
from coulomb.petnames import clean

from .test_hosted import PNG, Server, _three

BASE_APPS = ("social", "chat", "gallery")


def test_a_petname_is_mine_alone_and_names_read_alike_are_tagged(world):
    from microblog.app import App

    alice, bob, carol, dave = (world.identity(n) for n in ("alice", "bob", "carol", "dave"))
    a = App(alice).host
    pets = a.petnames
    assert pets.all() == {} and a.shown(bob.iid, "Bob") == "Bob"
    pets.set(bob.iid, "  Bobby \n the builder ")
    assert pets.get(bob.iid) == "Bobby the builder" and a.shown(bob.iid, "Bob") == "Bobby the builder"
    pets.set(bob.iid, "Bobby")  # (edited in place: one record)
    assert pets.all() == {bob.iid: "Bobby"}
    with pytest.raises(ValueError, match="someone else"):
        pets.set(carol.iid, "bobby")  # (reads as another of mine)
    with pytest.raises(ValueError, match="you"):
        pets.set(alice.iid, "me")
    for bad in ("", " ", "x" * 65, "a\u202eb"):
        with pytest.raises(ValueError):
            clean(bad)

    # a stranger whose name reads as one I know (as I call them, or as they call themselves): tagged
    assert a.shown(dave.iid, "Bobby") == f"Bobby ({short_id(dave.iid)})"
    assert a.shown(dave.iid, "B0bby") == f"B0bby ({short_id(dave.iid)})"  # (a zero: reads the same)
    assert a.shown(dave.iid, "Βob") == f"Βob ({short_id(dave.iid)})"  # (a Greek Β among Latin letters)
    assert a.shown(dave.iid, "Dave") == "Dave"
    assert a.shown(bob.iid, "Bob") == "Bobby"  # (a petname: never tagged)
    assert a.shown(alice.iid, "Alice") == "Alice"  # (me as I call myself)
    pets.set(bob.iid, None)
    assert pets.all() == {} and a.shown(bob.iid, "Bob") == "Bob"
    a.personal = False  # (an app nobody reads as theirs, a server's directory: as they call themselves)
    pets.set(bob.iid, "Bobby")
    assert a.shown(bob.iid, "Bob") == "Bob"


def test_petnames_stay_off_the_site(world):
    from microblog.app import App

    alice, bob = world.identity("alice"), world.identity("bob")
    a = App(alice)
    a.set_profile("Alice")
    a.host.petnames.set(bob.iid, "my secret name for bob")
    world.publish_app(a, "alice")
    site = b"".join(f.read_bytes() for f in world.hosts["alice"].root.rglob("*") if f.is_file())
    assert b"Alice" in site and b"my secret name" not in site  # (sealed in the own box)
    assert a.host.petnames.get(bob.iid) == "my secret name for bob"


@pytest.fixture
def three(tmp_path):
    s = Server(tmp_path, apps=BASE_APPS)
    bs, ids = _three(s)
    yield s, bs, ids
    s.web.stop()


def test_a_petname_is_shown_in_every_projection(three):
    s, bs, ids = three
    a, b = bs["alice"], bs["bob"]
    acct = s.web.accounts["alice"]
    bob_name = acct.run(lambda: acct.p.profile_of(ids["bob"])["name"])

    # named from bob's page: the form, then the name everywhere
    _, page = a.get("/app/people/" + ids["bob"])
    assert "<dt>You call them</dt>" in page and "<dt>Their name</dt>" not in page
    _, page = a.post("/app/petname", identity=ids["bob"], name="Bobby", back="/app/people/" + ids["bob"])
    assert "<h2>Bobby</h2>" in page and f"<dt>Their name</dt><dd>{bob_name}</dd>" in page
    assert "value='Bobby'" in page
    assert acct.run(lambda: acct.p.petname(ids["bob"])) == "Bobby"

    # social: bob's post on alice's home
    b.post("/app/post", text="social hello", back="/app/")
    s.web.sync_all(wait=True)
    _, page = a.get("/app/")
    card = re.search(r'<article class="card[^"]*" id="p-[^"]+">(?:(?!</article>).)*social hello', page, re.DOTALL).group(0)
    assert "Bobby" in card

    # chat: the list of chats, the conversation, its info page
    b.post("/app/send", identity=ids["alice"], text="chat hello", back="/app/messages")
    acct.pool.submit(lambda: None).result()
    _, page = a.get("/app/messages")
    assert "Bobby" in page and "chat hello" in page
    _, page = a.get("/app/info/person/" + ids["bob"])
    assert "<h2>Bobby" in page and "<dt>You call them</dt>" in page

    # gallery: bob's picture, and his page there
    b.post("/app/gallery/post", text="gallery hello", alt="a dot", files=[("d.png", PNG)])
    s.web.sync_all(wait=True)
    _, page = a.get("/app/gallery/people/" + ids["bob"])
    assert "<h2>Bobby</h2>" in page and "<dt>You call them</dt>" in page
    pid = re.search(r"/app/gallery/p/([^'\"?]+)", page).group(1)
    _, page = a.get("/app/gallery/p/" + pid)
    assert "gallery hello" in page and "Bobby" in page

    # what @ offers while writing: as I call them, inserting what they call themselves
    got = acct.run(lambda: acct.p.app.mention_options("bob"))
    assert [o["name"] for o in got if o["identity"] == parse_identity(ids["bob"])] == ["Bobby"]
    assert all("Bobby" not in o["insert"] for o in got)

    # a circle: bob's post in it
    _, page = a.post("/app/circles/create", name="Friends", back="/app/circles")
    cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
    a.post("/app/circles/add", id=cid, pick=ids["bob"], history="1", back=f"/app/circle/{cid}/members")
    s.web.sync_all(wait=True)
    b.post("/app/post", text="circle hello", circle=cid, back=f"/app/circle/{cid}")
    s.web.sync_all(wait=True)
    _, page = a.get(f"/app/circle/{cid}")
    card = re.search(r'<article class="card[^"]*" id="p-[^"]+">(?:(?!</article>).)*circle hello', page, re.DOTALL).group(0)
    assert "Bobby" in card
    _, page = a.get(f"/app/circle/{cid}/members")
    assert "Bobby" in page

    # a square: bob's post in it
    _, page = a.post("/app/squares/create", name="Garden", about="", listed="1", back="/app/spaces")
    sid = re.search(r"/app/square/(c1o[a-z2-7.]+)/people", page).group(1)
    _, page = b.get("/app/spaces")
    code = html.unescape(re.search(r"name=code value='([^']+)'", page).group(1))
    b.post("/app/squares/join", code=code, back="/app/spaces")
    b.post("/app/post", text="square hello", square=sid, back=f"/app/square/{sid}")
    s.web.sync_all(wait=True)
    s.web.sync_all(wait=True)
    _, page = a.get(f"/app/square/{sid}")
    card = re.search(r'<article class="card[^"]*" id="p-[^"]+">(?:(?!</article>).)*square hello', page, re.DOTALL).group(0)
    assert "Bobby" in card

    # never on what's published
    from coulomb.serve import respond
    for path in ("/s/alice/", "/s/bob/"):
        assert b"Bobby" not in respond(s.roles, "GET", path)[2]

    # cleared: as bob calls himself again
    a.post("/app/petname", identity=ids["bob"], name="", back="/app/people/" + ids["bob"])
    assert acct.run(lambda: acct.p.petname(ids["bob"])) is None
    _, page = a.get("/app/")
    assert "Bobby" not in page


def test_someone_taking_a_friends_name_is_tagged(three):
    s, bs, ids = three
    a, c = bs["alice"], bs["carol"]
    acct, carol = s.web.accounts["alice"], s.web.accounts["carol"]
    bob_name = acct.run(lambda: acct.p.profile_of(ids["bob"])["name"])
    carol.run(lambda: carol.p.set_profile(name=bob_name))  # (carol calls herself what bob does)
    c.post("/app/post", text="it's me, honest", back="/app/")
    s.web.sync_all(wait=True)
    _, page = a.get("/app/")
    card = re.search(r'<article class="card[^"]*" id="p-[^"]+">(?:(?!</article>).)*it&#x27;s me', page, re.DOTALL).group(0)
    carol_tag = short_id(parse_identity(ids["carol"]))
    assert f"{bob_name} ({carol_tag})" in card  # (two I know read the same: both tagged)
    a.post("/app/petname", identity=ids["bob"], name="Bobby", back="/app/")
    _, page = a.get("/app/")
    assert f"{bob_name} ({carol_tag})" in page  # (still: she reads as bob's own name)
