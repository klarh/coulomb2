"""Posts to circles (design C.C.6) in the microblog: sealed posts, images,
replies and reactions, shown in Home and the circle's own timeline."""

import pytest

from coulomb.ids import object_text, parse_object
from microblog.app import App

from .test_media import png


@pytest.fixture
def four(world):
    apps = {n: App(world.identity(n), world.fetcher) for n in ("alice", "bob", "carol", "dave")}
    for n, a in apps.items():
        a.set_profile(n.title())
        a.repo.dm.ensure_devkeys()
    pub = lambda: [publish(world, a, n) for n, a in apps.items()]
    pub()
    url = world.url
    a, b, c, d = apps.values()
    a.follow(b.me, url("bob"))
    a.follow(c.me, url("carol"))
    for x in (b, c, d):
        x.follow(a.me, url("alice"))
    for x in apps.values():
        x.sync()
    return world, apps


def publish(world, app, name):
    app.build()
    return app.publish(world.host(name))


def round_(world, apps):
    for _ in range(2):
        for n, a in apps.items():
            publish(world, a, n)
        for a in apps.values():
            a.sync()


def test_circle_posts_end_to_end(four):
    world, apps = four
    a, b, c, d = apps.values()
    cid = a.repo.circles.create("Family")
    a.repo.circles.add(cid, [b.me, c.me])
    a.post("public hello")
    pid = a.post("family dinner sunday", images=[(png(), "", "the table")], circle=cid)
    round_(world, apps)

    assert [x.get("text") for x in b.view(["home"])["cards"]] == ["public hello"]  # (Home is public)
    card = b.view(["circle", cid.hex()])["cards"][0]
    assert card["circle"] == {"id": cid.hex(), "name": "Family"} and card["url"] is None
    img = parse_object(card["embeds"][0]["id"])
    assert b.blob(img, fetch=True) == a.blob(img) and b.blob(img) is not None
    assert a.view(["circle", cid.hex()])["cards"][0]["text"] == "family dinner sunday"

    # carol doesn't follow bob: she reads him for the circle; replies and reactions stay in it
    rid = c.post("count me in", reply_to=pid)
    b.react(pid, "🎉")
    b.like(pid)
    round_(world, apps)
    t = a.view(["post", object_text(pid)])
    assert [x["card"]["text"] for x in t["tree"]] == ["count me in"]
    assert t["focus"]["counts"]["react"] == {"❤️": 1, "🎉": 1} or t["focus"]["counts"]["react"] == {"🎉": 1, "❤️": 1}
    assert b.view(["post", object_text(rid)])["ancestors"][0]["text"] == "family dinner sunday"
    with pytest.raises(ValueError):
        b.repost(pid)
    with pytest.raises(ValueError):
        b.post("x", reply_to=pid, circle=b"\0" * 16)  # (a reply stays in its post's circle)
    q = b.post("quoting it", quote=pid)  # (so does a quote)
    assert b.circle_posts.of(q) == cid
    b.delete(q)

    # dave follows alice and reads everything she publishes: none of it
    assert [x.get("text") for x in d.view(["home"])["cards"]] == ["public hello"]
    site = b"".join(p.read_bytes() for p in (world.tmp / "hosts" / "alice").rglob("*") if p.is_file())
    assert b"family dinner" not in site and b"Family" not in site

    # edits and deletes
    a.edit_post(pid, "family dinner saturday")
    round_(world, apps)
    assert b.view(["circle", cid.hex()])["cards"][0]["text"] == "family dinner saturday"
    assert b.view(["circle", cid.hex()])["cards"][0]["edited"]
    c.delete(rid)
    round_(world, apps)
    assert a.view(["post", object_text(pid)])["tree"] == []


def test_group_chats_on_circles(four):
    from chat import attach
    from coulomb.circle import DAY_MS

    world, apps = four
    a, b, c, _d = apps.values()
    chats = {n: attach(x) for n, x in apps.items()}
    ca, cb, cc = chats["alice"], chats["bob"], chats["carol"]
    assert ca.group_kind() == "circle"
    gid = ca.create_group("Trip", [b.me, c.me])
    assert a.repo.circles.roster(bytes.fromhex(gid[7:]))["rotate"] == DAY_MS  # (a chat's key: daily)
    ref = ca.send_group(gid, "who's driving?", images=[(png(), "map")])
    round_(world, apps)
    msgs = cb.group_messages(gid)
    assert [m["text"] for m in msgs if "text" in m] == ["who's driving?"]
    assert any(m.get("notice", "").startswith("You joined") for m in msgs)
    m = next(m for m in msgs if "text" in m)
    assert cb.image(gid, m["ref"], 0)[0].startswith(b"\x89PNG")
    cc.send_group(gid, "me", reply=ref)
    cb.react_message(gid, ref, "👍")
    round_(world, apps)
    got = [m for m in ca.group_messages(gid) if "text" in m]
    assert got[1]["reply"]["text"] == "who's driving?" and got[0]["reactions"]["👍"]["n"] == 1
    assert ca.groups()[0]["unread"] == 1
    ca.mark_read(gid)
    assert ca.groups()[0]["unread"] == 0
    ca.edit_message(gid, ref, "who's driving saturday?")
    cc.delete_message(gid, got[1]["ref"])
    round_(world, apps)
    assert [m["text"] for m in cb.group_messages(gid) if "text" in m] == ["who's driving saturday?"]
    world.clock.t += 2 * DAY_MS  # (a day on: a new key; messages keep coming)
    round_(world, apps)
    cb.send_group(gid, "I can")
    round_(world, apps)
    assert [m["text"] for m in cc.group_messages(gid) if "text" in m][-1] == "I can"
    # read by the page, newest first: an old message keeps its reactions
    for i in range(3):
        cb.send_group(gid, f"later {i}")
    round_(world, apps)

    def said(items):
        return [m["text"] for m in items if "text" in m]

    page, more = ca.group_page(gid, 2)
    assert said(page) == ["later 1", "later 2"] and more
    seen = page
    while more:
        x = next(m for m in seen if "notice" not in m)
        seen, more = ca.group_page(gid, 2, before=(x["at"], x["id"]))
        page = seen + page
    assert said(page) == said(ca.group_messages(gid))
    assert next(m for m in page if m.get("text") == "who's driving saturday?")["reactions"]["👍"]["n"] == 1
    assert a.repo.circles.roster(bytes.fromhex(gid[7:]))["epoch"] >= 2
    cc.leave_group(gid)
    round_(world, apps)
    assert any(m.get("notice") == "Carol left" for m in ca.group_messages(gid))
