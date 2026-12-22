"""Rooms in circles (design C.G): a circle's chat is rooms in the circle's
scope, built by the same rules as public rooms; private rooms are circles of
their own; records from before C.G still read."""

import pytest

from chat import attach
from chat.circles import MESSAGE, REACT, circle_of, room_of

from .test_circle_posts import four  # noqa: F401 -- (the fixture)


def said(items):
    return [m["text"] for m in items if "text" in m]


@pytest.fixture
def trio(four):  # noqa: F811
    world, apps = four
    chats = {n: attach(x) for n, x in apps.items()}
    b, c = apps["bob"], apps["carol"]
    gid = chats["alice"].create_group("Trip", [b.me, c.me])
    world.rounds(apps)
    return world, apps, chats, gid


def test_named_rooms_every_member_sees(trio):
    world, apps, chats, gid = trio
    ca, cb, cc = chats["alice"], chats["bob"], chats["carol"]
    cid = circle_of(gid)
    rgid = cb.circle_chats.create_room(gid, "Food", "where we eat")
    assert circle_of(rgid) == cid and room_of(rgid) != cid
    cb.send_group(rgid, "tacos?")
    ca.send_group(gid, "in the default room")
    world.rounds(apps)
    assert [r["name"] for r in cc.circle_chats.rooms(gid)] == ["Trip", "Food"]
    assert said(cc.group_messages(rgid)) == ["tacos?"]
    assert said(cc.group_messages(gid)) == ["in the default room"]  # (rooms keep to themselves)
    assert {g["id"] for g in cc.groups()} >= {gid, rgid}
    assert cc.group(rgid)["name"] == "Food" and cc.group(rgid)["circle"] == gid
    ref = next(m for m in cc.group_messages(rgid) if "text" in m)["ref"]
    cc.react_message(rgid, ref, "👍")
    cc.send_group(rgid, "yes", reply=ref)
    world.rounds(apps)
    msgs = [m for m in ca.group_messages(rgid) if "text" in m]
    assert msgs[0]["reactions"]["👍"]["n"] == 1 and msgs[1]["reply"]["text"] == "tacos?"
    assert ca.circle_chats.unread(rgid) == 2
    ca.circle_chats.mark_read(rgid)
    assert ca.circle_chats.unread(rgid) == 0
    cb.edit_message(rgid, ref, "tacos!")
    world.rounds(apps)
    assert said(cc.group_messages(rgid))[0] == "tacos!"
    # nothing of it in anyone's published site
    for n in ("alice", "bob", "carol"):
        site = b"".join(p.read_bytes() for p in (world.tmp / "hosts" / n).rglob("*") if p.is_file())
        assert b"tacos" not in site and b"Food" not in site


def test_admins_moderate_a_circles_rooms(trio):
    world, apps, chats, gid = trio
    ca, cb, cc = chats["alice"], chats["bob"], chats["carol"]
    a = apps["alice"]
    # a circle chat's members are all its admins (as in other groups): make carol not one
    a.repo.circles.set_admin(circle_of(gid), apps["carol"].me, False)
    world.rounds(apps)
    cc.send_group(gid, "spam")
    world.rounds(apps)
    ref = next(m for m in cb.group_messages(gid) if "text" in m)["ref"]
    cc.circle_chats.moderate(gid, "hide", ref)  # (not an admin: no effect)
    world.rounds(apps)
    assert said(cb.group_messages(gid)) == ["spam"]
    ca.circle_chats.moderate(gid, "hide", ref)
    world.rounds(apps)
    assert said(cb.group_messages(gid)) == []
    ca.circle_chats.moderate(gid, "hide", ref, on=False)
    ca.circle_chats.moderate(gid, "ban", apps["carol"].me)
    world.rounds(apps)
    assert said(cb.group_messages(gid)) == []  # (banned: their messages aren't shown)
    cb.circle_chats.moderate(gid, "ban", apps["alice"].me)  # (an admin can't be banned)
    cb.send_group(gid, "still here")
    world.rounds(apps)
    assert said(ca.group_messages(gid)) == ["still here"]


def test_private_rooms_are_sub_circles(trio):
    world, apps, chats, gid = trio
    ca, cb, cc = chats["alice"], chats["bob"], chats["carol"]
    b, d = apps["bob"], apps["dave"]
    with pytest.raises(ValueError):
        ca.circle_chats.create_room(gid, "Secret", private=True, iids=[d.me])  # (not in the circle)
    pgid = ca.circle_chats.create_room(gid, "Gift", private=True, iids=[b.me])
    ca.send_group(pgid, "what do we get carol?")
    world.rounds(apps)
    assert said(cb.group_messages(pgid)) == ["what do we get carol?"]
    assert [r["name"] for r in cb.circle_chats.rooms(gid)] == ["Trip", "Gift"]
    assert [r["name"] for r in cc.circle_chats.rooms(gid)] == ["Trip"]  # (carol doesn't see it)
    with pytest.raises(ValueError):
        cc.group_messages(pgid)
    assert cb.group(pgid)["parent"] == gid


def test_records_from_before_rooms_still_read(trio):
    world, apps, chats, gid = trio
    ca, cb = chats["alice"], chats["bob"]
    cid = circle_of(gid)
    old = apps["alice"].repo.circles.seal(cid, {"type": MESSAGE, "text": "from before"})
    apps["bob"].repo.circles.seal(cid, {"type": REACT, "to": old, "key": "❤️"})
    world.rounds(apps)
    m = next(m for m in cb.group_messages(gid) if "text" in m)
    assert m["text"] == "from before" and m["reactions"]["❤️"]["n"] == 1
    cb.send_group(gid, "and after", reply=old)
    world.rounds(apps)
    assert [x["text"] for x in ca.group_messages(gid) if "text" in x] == ["from before", "and after"]
    ca.edit_message(gid, old, "from before, edited")
    world.rounds(apps)
    assert said(cb.group_messages(gid))[0] == "from before, edited"


def test_a_circles_messages_say_whom_they_mention(trio):
    """@handles in a circle's chat mean whom the sender meant, as in posts (chat.app.mentioned):
    an edit says it again, and the one mentioned sees it's for them."""
    world, apps, chats, gid = trio
    ca, cc = chats["alice"], chats["carol"]
    ca.send_group(gid, "@bob and @carol: plans?")
    world.rounds(apps)
    m = next(m for m in cc.group_messages(gid) if "text" in m)
    assert set(m["handles"]) == {"bob", "carol"}
    ca.edit_message(gid, m["ref"], "@bob: plans?")
    world.rounds(apps)
    m = next(m for m in cc.group_messages(gid) if "text" in m)
    assert m["text"] == "@bob: plans?" and set(m["handles"]) == {"bob"}
