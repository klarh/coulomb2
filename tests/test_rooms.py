"""Public rooms (design C.O): messages are public records in their authors'
repositories; the room's sequencer keeps one order of pointers to them.
Readers verify each message against its author's site, read only what
links to the room, and read a participant only when the log says they
said something."""

import pytest

from chat import attach
from chat.rooms import RoomError
from coulomb.crypto import SigningKey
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
    with pytest.raises(RoomError, match="sequencer"):
        bc.rooms.create("no sequencer")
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
    assert not any(u.startswith(world.url("bob")) for u in world.fetcher.log)

    # leaving: no longer read
    cc.rooms.leave(rid)
    carol.sync()
    assert cc.rooms.joined() == {} and bob.me not in {i for i in carol.store.q("SELECT id FROM subs")}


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
    k = max(k for k, _ in seq.kv.scanc(seq.NS, "R/") if "/e/" in k)
    e = seq.kv.getc(seq.NS, k)
    ac.rooms.say(rid, "after")
    publish(world, people, "alice")
    k2 = max(k for k, _ in seq.kv.scanc(seq.NS, "R/") if "/e/" in k)
    forged = seq.key.sign_struct("room-entry", {**{x: v for x, v in seq.kv.getc(seq.NS, k2).items() if x != "sig"},
                                                "chain": e["chain"]})
    seq.kv.putc(seq.NS, k2, forged)
    bob.sync()
    assert any("doesn't follow on" in p for p in bc.rooms.problems)
    assert bc.rooms._log(rid)["seq"] == 2  # (not past the break)
