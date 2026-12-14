"""Circles are core (design C.G.1, C.G.2): any projection works in any circle
its user is in, through the core's circle-scope maps, whatever the circle's
kind; the kind only says where an app lists it."""

from chat import attach
from chat.circles import circle_of
from coulomb.derive import Engine
from coulomb.ids import object_text
from coulomb.scope import Scoped
from coulomb.scope import rules as scope_rules

from .test_circle_posts import four  # noqa: F401 -- (the fixture)

SHOT = "photos.shot@1"  # (a projection no other part of coulomb knows)


def _scope(app) -> Scoped:
    """A sealed engine of a projection's own, with only the core's circle maps."""
    app.repo.circles.opened()
    eng = Engine(app.store, ns="photos", book=app.repo.items.book(), items=app.repo.items)
    scope_rules(eng)
    eng.build()
    return Scoped(eng)


def test_any_projection_gets_a_circle_scope_from_the_core(four):  # noqa: F811
    world, apps = four
    a, b, c, d = apps.values()
    cid = a.repo.circles.create("Climbing")
    a.repo.circles.add(cid, [b.me, c.me])
    world.rounds(apps)
    shot = b.repo.circles.seal(cid, {"type": SHOT, "caption": "the overhang", "links": [["tag", "bouldering"]]})
    fave = c.repo.circles.seal(cid, {"type": "photos.fave@1", "links": [["fave", shot]]})
    world.rounds(apps)

    s = _scope(a)
    assert [(v["id"], v["from"], v["circle"]) for v in s.latest(SHOT)] == [(shot, b.me, cid)]
    assert [v["id"] for v in s.latest(SHOT, cid)] == [shot]
    assert [v["id"] for v in s.linking("fave", shot)] == [fave]
    assert [v["id"] for v in s.linking("tag", "bouldering", SHOT)] == [shot]
    assert s.linking("fave", shot, SHOT) == []
    assert _scope(d).latest(SHOT) == []  # (not a member: nothing opens)
    for n in ("alice", "bob", "carol"):
        site = b"".join(p.read_bytes() for p in (world.tmp / "hosts" / n).rglob("*") if p.is_file())
        assert b"overhang" not in site and b"bouldering" not in site


def test_kind_says_where_a_circle_is_listed_not_what_it_holds(four):  # noqa: F811
    world, apps = four
    a, b, c, _d = apps.values()
    chats = {n: attach(x) for n, x in apps.items()}
    gid = chats["alice"].create_group("Trip", [b.me, c.me])  # (a group chat: kind "chat")
    cid = circle_of(gid)
    world.rounds(apps)

    # it's listed in Messages, not on the Circles page...
    assert cid in {x["cid"] for x in chats["bob"].circle_chats.joined()}
    assert next(x for x in b.repo.circles.list() if x["cid"] == cid)["kind"] == "chat"  # (the Circles page lists "posts")
    # ...and still holds posts, which the microblog reads like a space's
    pid = b.post("photos from the trip", circle=cid)
    chats["carol"].send_group(gid, "nice")
    world.rounds(apps)
    assert cid in {x["cid"] for x in c.circle_posts.joined()}
    assert [x["text"] for x in c.view(["circle", cid.hex()])["cards"]] == ["photos from the trip"]
    assert c.view(["circle", cid.hex()])["cards"][0]["circle"]["name"] == "Trip"
    r = a.post("me too", reply_to=pid)
    a.react(pid, "🎉")
    world.rounds(apps)
    t = c.view(["post", object_text(pid)])
    assert [x["card"]["text"] for x in t["tree"]] == ["me too"] and t["focus"]["counts"]["react"] == {"🎉": 1}
    assert b.circle_posts.of(r) == cid
    assert [m["text"] for m in chats["alice"].group_messages(gid) if "text" in m] == ["nice"]  # (posts aren't messages)

    # a space's chat, the other way round
    sid = a.repo.circles.create("Family")
    a.repo.circles.add(sid, [b.me])
    world.rounds(apps)
    sgid = "circle-" + sid.hex()
    chats["bob"].send_group(sgid, "dinner?")
    world.rounds(apps)
    assert [m["text"] for m in chats["alice"].group_messages(sgid) if "text" in m] == ["dinner?"]
    assert chats["alice"].group(sgid)["space"]

