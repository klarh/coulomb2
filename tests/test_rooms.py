"""Public rooms (design C.O): messages are public records in their authors'
repositories; the room's sequencer keeps one order of pointers to them.
Readers verify each message against its author's site, read only what
links to the room, and read a participant only when the log says they
said something."""

import pytest

from chat import attach
from chat.rooms import RoomError
from coulomb.crypto import SigningKey
from coulomb.ids import identity_text
from coulomb.services import LocalNet, Sequencer
from microblog.app import App

SEQ = "https://seq.example/"


@pytest.fixture
def lobby(world):
    net = LocalNet()
    seq = Sequencer(SigningKey.generate(), clock=world.clock)
    net.services[SEQ] = seq
    people = {}
    for name in ("alice", "bob", "carol"):
        app = App(world.identity(name), world.fetcher)
        app.set_profile(name.title())
        chat = attach(app)
        app.repo.dm.net = net
        world.build_publish(app.repo, name)
        people[name] = (app, chat)
    alice = people["alice"][0]
    alice.repo.set_services([{"kind": "sequencer", "url": SEQ, "key": seq.key.public}])
    world.build_publish(alice.repo, "alice")
    return world, people, seq


def publish(world, people, name):
    app, chat = people[name]
    world.build_publish(app.repo, name)
    chat.rooms.announce()


def texts(chat, rid):
    return [m["text"] for m in chat.rooms.messages(rid)]


def test_a_room_in_one_order_from_its_authors_sites(lobby):
    world, people, _ = lobby
    (alice, ac), (bob, bc), (carol, cc) = people["alice"], people["bob"], people["carol"]
    rid = ac.rooms.create("Lobby", "say hi")
    ac.rooms.say(rid, "welcome")
    publish(world, people, "alice")

    code = ac.rooms.code(rid)
    assert code == world.url("alice") + "#" + code.split("#")[1]
    assert bc.rooms.join(code) == rid
    with pytest.raises(RoomError, match="read yet"):
        bc.rooms.say(rid, "too soon")
    bob.sync()  # the owner's site (the room), then the log
    assert bc.rooms.room(rid)["name"] == "Lobby" and texts(bc, rid) == ["welcome"]
    bc.rooms.say(rid, "hi all")
    publish(world, people, "bob")

    cc.rooms.join(code)
    carol.sync()  # bob is new to carol: subscribed (privately) and read in the same sync
    assert texts(cc, rid) == ["welcome", "hi all"]
    assert bob.me not in carol.following()
    alice.sync()
    assert texts(ac, rid) == ["welcome", "hi all"]

    # replies, reactions, edits and deletions are records too
    hi = ac.rooms.messages(rid)[1]["id"]
    welcome = ac.rooms.messages(rid)[0]["id"]
    cc.rooms.say(rid, "hello bob", reply=hi)
    cc.rooms.react(rid, welcome, "🎉")
    publish(world, people, "carol")
    bc.rooms.edit(hi, "hi everyone")
    publish(world, people, "bob")
    for app in (alice, bob):
        app.sync()
    msgs = ac.rooms.messages(rid)
    assert [m["text"] for m in msgs] == ["welcome", "hi everyone", "hello bob"]
    assert msgs[1]["edited"] and msgs[2]["reply"] == hi and msgs[0]["reactions"] == {"🎉": [carol.me]}
    assert bc.rooms.messages(rid)[0]["reactions"] == {"🎉": [carol.me]}
    with pytest.raises(RoomError, match="your own"):
        ac.rooms.edit(hi, "not mine")
    bc.rooms.delete(hi)
    publish(world, people, "bob")
    carol.sync()
    assert texts(cc, rid) == ["welcome", "hello bob"]

    # nothing new from bob: carol's next sync doesn't read his site at all
    alice_says = ac.rooms.say(rid, "one more")
    publish(world, people, "alice")
    world.fetcher.log.clear()
    carol.sync()
    assert texts(cc, rid)[-1] == "one more" and alice_says == cc.rooms.messages(rid)[-1]["id"]

    # read by the page, newest first, in the room's order
    page, more = cc.rooms.page(rid, 2)
    assert [m["text"] for m in page] == ["hello bob", "one more"] and more
    older, more = cc.rooms.page(rid, 2, before=(page[0]["at"], page[0]["id"]))
    assert [m["text"] for m in older] == ["welcome"] and not more
    assert older[0]["reactions"] == {"🎉": [carol.me]}
    assert not any(u.startswith(world.url("bob")) for u in world.fetcher.log)

    # leaving: no longer read
    cc.rooms.leave(rid)
    carol.sync()
    assert cc.rooms.joined() == {} and bob.me not in {i for i in carol.store.q("SELECT id FROM subs")}


def test_a_room_with_no_sequencer_from_its_peoples_sites(lobby):
    """Someone with no sequencer (a site on a static host) makes a public room all the same:
    read from the sites of the people in it, whoever someone in it added, in its messages'
    own order; saying something takes being in it, and a ban takes out whoever they added."""
    world, people, _ = lobby
    (alice, ac), (bob, bc), (carol, cc) = people["alice"], people["bob"], people["carol"]
    rid = bc.rooms.create("Porch", "no server here", listed=True)
    assert "sequencer" not in bc.rooms.room(rid) and bc.rooms.room(rid)["listed"] is False
    bc.rooms.say(rid, "welcome")
    publish(world, people, "bob")
    for app, chat in ((alice, ac), (carol, cc)):
        chat.rooms.join(bc.rooms.code(rid))
        app.sync()
    assert texts(ac, rid) == ["welcome"] and texts(cc, rid) == ["welcome"]
    with pytest.raises(RoomError, match="add you"):
        ac.rooms.say(rid, "can I?")
    with pytest.raises(RoomError, match="only someone in the room"):
        ac.rooms.add(rid, carol.me, world.url("carol"))

    bc.rooms.add(rid, alice.me, world.url("alice"))
    publish(world, people, "bob")
    alice.sync()
    ac.rooms.say(rid, "thanks bob")
    ac.rooms.add(rid, carol.me, world.url("carol"))  # (anyone in it adds someone)
    publish(world, people, "alice")
    carol.sync()
    hi = cc.rooms.say(rid, "hi both")
    cc.rooms.react(rid, cc.rooms.messages(rid)[0]["id"], "👋")
    publish(world, people, "carol")
    for app in (alice, bob, carol):
        app.sync()
    for chat in (ac, bc, cc):
        assert texts(chat, rid) == ["welcome", "thanks bob", "hi both"]
        assert set(chat.rooms.members(rid)) == {alice.me, bob.me, carol.me}
    assert bc.rooms.messages(rid)[0]["reactions"] == {"👋": [carol.me]}
    assert bc.rooms.summary(rid)["new"] == 2

    # the owner bans carol: she isn't read, nor is anyone only she added
    bc.rooms.ban(rid, carol.me)
    publish(world, people, "bob")
    alice.sync()
    cc.rooms.edit(hi, "edited after")
    publish(world, people, "carol")
    world.fetcher.log.clear()
    alice.sync()
    assert texts(ac, rid) == ["welcome", "thanks bob"] and carol.me not in ac.rooms.members(rid)
    assert not any(u.startswith(world.url("carol")) for u in world.fetcher.log)
    with pytest.raises(RoomError, match="anyone can say"):
        people["alice"][1].rooms.add(ac.rooms.create("Lobby"), carol.me, world.url("carol"))


def test_a_pointer_proves_nothing(lobby):
    """A pointer to a record its author never published (or someone else's
    name on it) shows nothing; a sequencer that breaks its chain is caught."""
    world, people, seq = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    unpublished = bc.rooms.say(rid, "never published")
    bc.rooms.announce()  # (pointed at before it's on bob's site)
    alice.sync()
    assert texts(ac, rid) == []
    from coulomb.services import call

    call(bob.repo.dm.net, {"url": SEQ, "key": seq.key.public}, "room_post",
         {"room": rid, "item": unpublished, "loc": world.url("alice")})  # (bob's item, "at alice's site")
    alice.sync()
    assert texts(ac, rid) == []
    world.build_publish(bob.repo, "bob")
    alice.sync()
    assert texts(ac, rid) == ["never published"]

    # the sequencer rewrites history: the reader stops reading its log at the break
    # (what's on the participants' sites still shows: the log only orders it)
    k = max(k for k, _ in seq.kv.scanc(seq.NS, "RE/"))
    e = seq.kv.getc(seq.NS, k)
    ac.rooms.say(rid, "after")
    publish(world, people, "alice")
    k2 = max(k for k, _ in seq.kv.scanc(seq.NS, "RE/"))
    forged = seq.key.sign_struct("room-entry", {**{x: v for x, v in seq.kv.getc(seq.NS, k2).items() if x != "sig"},
                                                "chain": e["chain"]})
    seq.kv.putc(seq.NS, k2, forged)
    bob.sync()
    assert any("doesn't follow on" in p for p in bc.rooms.problems)
    assert bc.rooms._log(rid)["seq"] == 3  # (the room itself, two messages: not past the break)


def test_moderation(lobby):
    world, people, _ = lobby
    (alice, ac), (bob, bc), (carol, cc) = people["alice"], people["bob"], people["carol"]
    rid = ac.rooms.create("Lobby")
    publish(world, people, "alice")
    for app, chat, name in ((bob, bc, "bob"), (carol, cc, "carol")):
        chat.rooms.join(ac.rooms.code(rid))
        app.sync()
    spam = cc.rooms.say(rid, "buy my stuff")
    publish(world, people, "carol")
    bc.rooms.say(rid, "hi")
    publish(world, people, "bob")
    alice.sync()
    with pytest.raises(RoomError, match="moderators"):
        bc.rooms.hide(rid, spam)
    with pytest.raises(RoomError, match="moderators"):
        bc.rooms.set_mod(rid, carol.me)

    # the owner makes bob a moderator; bob hides carol's message, then bans her
    ac.rooms.set_mod(rid, bob.me)
    publish(world, people, "alice")
    bob.sync()
    assert bc.rooms.is_mod(rid) and not cc.rooms.is_mod(rid)
    bc.rooms.hide(rid, spam)
    publish(world, people, "bob")
    for app in (alice, carol):
        app.sync()
    assert texts(ac, rid) == ["hi"] and texts(cc, rid) == ["hi"]  # (carol too: a moderator hid it)
    assert [m["hidden"] for m in ac.rooms.messages(rid, hidden=True)] == [True, False]
    bc.rooms.ban(rid, carol.me)
    with pytest.raises(RoomError, match="owner can't"):
        bc.rooms.ban(rid, alice.me)
    publish(world, people, "bob")
    alice.sync()
    cc.rooms.say(rid, "still here")
    publish(world, people, "carol")
    world.fetcher.log.clear()
    alice.sync()
    assert texts(ac, rid) == ["hi"] and carol.me in ac.rooms.moderation(rid)[1]
    assert not any(u.startswith(world.url("carol")) for u in world.fetcher.log)  # (not read at all)
    # a moderator can't ban the owner's other moderators; the owner can undo a ban
    ac.rooms.ban(rid, carol.me, False)
    bc.rooms.ban(rid, carol.me, False)
    publish(world, people, "alice")
    publish(world, people, "bob")
    alice.sync()
    assert texts(ac, rid) == ["hi", "still here"]
    # a moderator no more: bob's hiding doesn't count
    ac.rooms.set_mod(rid, bob.me, False)
    publish(world, people, "alice")
    alice.sync()
    assert texts(ac, rid) == ["buy my stuff", "hi", "still here"]


def test_the_rooms_a_sequencer_lists(lobby):
    world, people, _ = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    bob.repo.set_services(alice.repo.authority.services)
    world.build_publish(bob.repo, "bob")
    lobby_id = ac.rooms.create("Lobby", "say hi")
    ac.rooms.create("Secret", listed=False)
    publish(world, people, "alice")
    got = bc.rooms.listed()
    assert [(r["name"], r["about"], r["owner"]) for r in got] == [("Lobby", "say hi", alice.me)]
    assert bc.rooms.join(got[0]["code"]) == lobby_id
    bob.sync()  # (after a point lookup of alice's identity, which keeps no copy of it)
    assert bc.rooms.room(lobby_id)["name"] == "Lobby"
    # a pointer naming someone's room "at" another site (or a room that isn't) isn't listed
    from coulomb.ids import object_id
    from coulomb.services import call

    seq = alice.repo.authority.service("sequencer")
    nothing = object_id(bob.me, "record", b"no such room")
    call(bob.repo.dm.net, seq, "room_post", {"room": nothing, "item": nothing, "loc": world.url("bob")})
    call(bob.repo.dm.net, seq, "room_post", {"room": lobby_id, "item": lobby_id, "loc": world.url("bob")})
    world.clock.t += 4_000_000  # (past how long checked names are kept)
    got = bc.rooms.listed()  # (a wrong site for the lobby doesn't hide it; the room that isn't, isn't listed)
    assert [(r["name"], r["code"]) for r in got] == [("Lobby", ac.rooms.code(lobby_id))]


def test_whats_new_and_one_list(lobby):
    world, people, _ = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    hello = ac.rooms.say(rid, "hello")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    assert bc.rooms.summary(rid) == {"at": bc.rooms.messages(rid)[0]["at"], "last": "hello", "new": 1, "to_me": 0,
                                     "last_id": bc.rooms.messages(rid)[0]["id"]}
    bc.rooms.mark_read(rid)
    assert bc.rooms.summary(rid)["new"] == 0
    mine = bc.rooms.say(rid, "hi")
    publish(world, people, "bob")
    alice.sync()
    ac.rooms.say(rid, "chatter")
    ac.rooms.say(rid, "welcome bob", reply=mine)
    ac.rooms.say(rid, f"@{identity_text(bob.me)} see above")
    publish(world, people, "alice")
    bob.sync()
    assert {k: bc.rooms.summary(rid)[k] for k in ("new", "to_me")} == {"new": 3, "to_me": 2}
    assert [c["kind"] for c in bc.chats()] == ["room"]
    bc.set_rooms_in_list("to_me")
    assert [c["name"] for c in bc.chats()] == ["Lobby"]  # (something for bob)
    bc.rooms.mark_read(rid)
    assert bc.chats() == [] and [c["name"] for c in bc.chats("room")] == ["Lobby"]
    assert hello in {m["id"] for m in bc.rooms.messages(rid)}


def _rebuilt(eng):
    """Every rule the engine recomputes from now on, sorted (`recomputed` is per refresh)."""
    seen, refresh = [], eng.refresh

    def counting():
        seen.extend(eng.recomputed)
        refresh()

    eng.refresh = counting
    return lambda: sorted(r for r, _ in seen + eng.recomputed if r.startswith("room."))


def test_a_room_is_built_incrementally(lobby):
    """What a room shows is built by rules (C.X.5): a new message, or a
    reaction to one, rebuilds its own entries and nothing else of the room."""
    world, people, _ = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    for i in range(5):
        bc.rooms.say(rid, f"m{i}")
    publish(world, people, "bob")
    alice.sync()
    assert texts(ac, rid) == [f"m{i}" for i in range(5)]

    rebuilt = _rebuilt(ac.rooms.engine)
    bc.rooms.say(rid, "one more")
    publish(world, people, "bob")
    alice.sync()
    assert texts(ac, rid)[-1] == "one more"
    # (its own entries, and the room's order: the log has a new pointer)
    assert rebuilt() == ["room.hidden@1", "room.mod", "room.msg", "room.order@1", "room.react"]
    target = ac.rooms.messages(rid)[0]["id"]
    rebuilt = _rebuilt(ac.rooms.engine)
    ac.rooms.react(rid, target, "👍")
    assert ac.rooms.messages(rid)[0]["reactions"] == {"👍": [alice.me]}
    # the reaction's own entries, the one message it's aimed at, and whether its author is banned (new here)
    assert rebuilt() == ["room.banned@1", "room.mod", "room.msg", "room.msg", "room.react"]
    assert ac.rooms.summary(rid)["new"] == 6
    ac.rooms.mark_read(rid)
    assert ac.rooms.summary(rid)["new"] == 0
    rebuilt = _rebuilt(ac.rooms.engine)
    for _ in range(3):
        ac.rooms.summary(rid)
    assert rebuilt() == []  # (the room, its log and its read mark unchanged: the summary as it was)


def test_a_room_left_keeps_no_entries(lobby):
    """The rules build only the rooms I'm in: leaving drops a room's entries
    (and its search words); joining again builds them from what's held."""
    world, people, _ = lobby
    (alice, ac), (bob, bc) = people["alice"], people["bob"]
    rid = ac.rooms.create("Lobby")
    publish(world, people, "alice")
    bc.rooms.join(ac.rooms.code(rid))
    bob.sync()
    bc.rooms.say(rid, "zebras welcome")
    publish(world, people, "bob")
    bob.sync()
    eng = bc.rooms.engine
    assert [v["text"] for _, v in eng.scan("room.msg", (rid,))] == ["zebras welcome"]
    bc.rooms.leave(rid)
    eng = bc.rooms.engine
    assert eng.scan("room.msg", (rid,)) == [] and eng.scan("room.mod", (rid,)) == []
    bc.rooms.join(ac.rooms.code(rid))
    assert [v["text"] for _, v in bc.rooms.engine.scan("room.msg", (rid,))] == ["zebras welcome"]
