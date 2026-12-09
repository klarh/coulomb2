"""Search on the device beyond messages (chat.search): circle chats only
members can open (chat's own: not the microblog's circle posts), and the rooms it's in, indexed by rules of chat's engine
as they arrive; and what each device chooses to index (which, how far back, how
much room), with the oldest leaving first."""

from chat import attach
from chat import search as search_mod

from .test_circle_posts import four  # noqa: F401 -- (fixture)
from .test_rooms import lobby, publish  # noqa: F401 -- (fixture)


def found(chat, q):
    return [(x["source"], x["text"]) for x in chat.search.find(q)[0]]


def test_circle_chats(four):  # noqa: F811
    world, apps = four
    a, b, _, d = apps.values()
    chats = {n: attach(x) for n, x in (("alice", a), ("bob", b), ("dave", d))}
    cid = a.repo.circles.create("Family", kind="chat")
    a.repo.circles.add(cid, [b.me])
    world.rounds(apps)
    gid = "circle-" + cid.hex()
    ref = chats["alice"].send_group(gid, "family dinner sunday")
    a.post("dinner, as a circle post", circle=cid)  # (the microblog's: not chat's to find)
    a.post("public dinner plans")
    world.rounds(apps)

    bc = chats["bob"]
    assert found(bc, "dinner") == [("circle", "family dinner sunday")]
    got = bc.search.find("family")[0][0]
    assert got["circle"] == cid and got["circle_name"] == "Family" and got["from"] == a.me
    assert found(chats["dave"], "dinner") == []  # (not a member: nothing to open, nothing indexed)

    chats["alice"].delete_message(gid, ref)
    world.rounds(apps)
    assert found(bc, "dinner") == []
    assert bc.history.engine.rows("circle.words") == 0  # (it left the index too)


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
    assert bc.history.engine.rows("room.words") == 0 and found(bc, "everyone") == []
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


def test_one_order_across_sources(lobby):  # noqa: F811
    """Room messages and circle records come back in one order, newest
    first, a page at a time."""
    world, people, _ = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    for x in (alice, bob):
        x.repo.dm.ensure_devkeys()
    publish(world, people, "alice")
    publish(world, people, "bob")
    alice.follow(bob.me, world.url("bob"))
    bob.follow(alice.me, world.url("alice"))
    alice.sync()
    bob.sync()
    cid = alice.repo.circles.create("Family", kind="chat")
    alice.repo.circles.add(cid, [bob.me])
    for i in range(3):
        world.clock.t += 1000
        ac.rooms.say(rid, f"picnic room {i}")
        world.clock.t += 1000
        ac.send_group("circle-" + cid.hex(), f"picnic circle {i}")
    publish(world, people, "alice")
    bob.sync()
    bob.repo.circles.refresh()
    want = [f"picnic {k} {i}" for i in (2, 1, 0) for k in ("circle", "room")]
    assert [t for _, t in found(bc, "picnic")] == want
    seen, before = [], None
    while True:
        got, before = bc.search.find("picnic", limit=4, before=before)
        seen += [x["text"] for x in got]
        if before is None:
            break
    assert seen == want
    bc.search.set_policy(circles=False)
    assert [t for _, t in found(bc, "picnic")] == [f"picnic room {i}" for i in (2, 1, 0)]


def test_the_policy_of_an_older_device(world):
    """An older device kept its policy in `search.sqlite`: it carries over (the file goes)."""
    import sqlite3

    from coulomb.codec import encode
    from microblog.app import App

    app = App(world.identity("alice"), world.fetcher)
    repo, chat = app.repo, attach(app)
    path = repo.private_path("search.sqlite")
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v BLOB)")
    db.execute("INSERT INTO meta VALUES('policy', ?)", (encode({"rooms": False, "days": 90}),))
    db.commit()
    db.close()
    repo.store.set_consumer_rev("search", 0)
    p = chat.search.policy()
    assert p["rooms"] is False and p["days"] == 90 and p["circles"] is True
    assert not path.exists() and repo.store.consumer_rev("search") is None  # (nothing held back any more)
