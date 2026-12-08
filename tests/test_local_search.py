"""Search on the device beyond messages (chat.search): circle posts only
members can open, and the rooms it's in, indexed from the store as they
arrive; and what each device chooses to index (which, how far back, how
much room), with the oldest leaving first."""

from chat import attach
from chat import search as search_mod

from .test_circle_posts import four, round_  # noqa: F401 -- (fixture)
from .test_rooms import lobby, publish  # noqa: F401 -- (fixture)


def found(chat, q):
    return [(x["source"], x["text"]) for x in chat.search.find(q)[0]]


def test_circle_posts(four):  # noqa: F811
    world, apps = four
    a, b, _, d = apps.values()
    chats = {n: attach(x) for n, x in (("bob", b), ("dave", d))}
    cid = a.repo.circles.create("Family")
    a.repo.circles.add(cid, [b.me])
    pid = a.post("family dinner sunday", circle=cid)
    a.post("public dinner plans")
    round_(world, apps)

    bc = chats["bob"]
    assert found(bc, "dinner sun") == [("circle", "family dinner sunday")]
    got = bc.search.find("family")[0][0]
    assert got["circle"] == cid and got["circle_name"] == "Family" and got["from"] == a.me
    assert found(chats["dave"], "dinner") == []  # (not a member: nothing to open, nothing indexed)

    a.delete(pid)
    round_(world, apps)
    assert found(bc, "dinner") == []
    assert bc.search.ix.rows() == 0  # (it left the index too)


def test_rooms_and_what_a_device_indexes(lobby, monkeypatch):  # noqa: F811
    world, people, _ = lobby
    (_, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    ac.rooms.say(rid, "welcome to the lobby")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    assert found(bc, "welc") == [("room", "welcome to the lobby")]
    hit = bc.search.find("lobby")[0][0]
    assert hit["room"] == rid and hit["room_name"] == "Lobby"

    # an edit is found by its new words
    mid = ac.rooms.messages(rid)[0]["id"]
    ac.rooms.edit(mid, "welcome, everyone")
    publish(world, people, "alice")
    bob.sync()
    assert found(bc, "lobby") == [] and found(bc, "everyone") == [("room", "welcome, everyone")]

    # rooms off: gone from the index; on again: indexed from what's held
    bc.search.set_policy(rooms=False)
    assert bc.search.ix.rows() == 0 and found(bc, "everyone") == []
    bc.search.set_policy(rooms=True)
    assert found(bc, "everyone") == [("room", "welcome, everyone")]

    # how far back: older than `days` leaves
    world.clock.t += 40 * search_mod.DAY_MS
    ac.rooms.say(rid, "everyone, a new day")
    publish(world, people, "alice")
    bob.sync()
    assert len(found(bc, "everyone")) == 2
    bc.search.set_policy(days=30)
    assert found(bc, "everyone") == [("room", "everyone, a new day")]
    bc.search.set_policy(days=None)
    assert len(found(bc, "everyone")) == 2

    # how much room: past it, the oldest leave first
    for i in range(6):
        world.clock.t += search_mod.DAY_MS
        ac.rooms.say(rid, f"note {i}")
        publish(world, people, "alice")
    bob.sync()
    monkeypatch.setattr(search_mod, "ROW_BYTES", 50_000)  # (so a few rows fill a megabyte)
    monkeypatch.setattr(search_mod, "BACKLOG", 2)
    bc.search.set_policy(max_mb=1)
    assert bc.search.usage()["bytes"] <= 1_000_000
    kept = [t for _, t in found(bc, "note")]
    assert kept and "note 5" in kept and "note 0" not in kept
    assert bc.search.policy()["max_mb"] == 1
