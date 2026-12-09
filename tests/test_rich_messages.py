"""Replies, reactions, edits and deletions (design C.V): in messages (one to
one, by inbox, in MLS groups) and on public posts."""

import os

import pytest

from chat.history import of as history
from coulomb.dm import EDIT, RETRACT, DMError
from microblog.app import App
from microblog.views import post_path

from .test_dm import deliver, friends, note
from .test_mls_groups import setup as group_setup
from .test_services import setup as inbox_setup


def card(app, eid):
    app.engine.refresh()  # (as `App.view` does)
    return app.card(eid)


def notes(repo, conv):
    return [x for x in history(repo).messages(conv) if x["inner"]["type"] == "note"]


def test_replies_reactions_edits_and_deletions(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.send(b.iid, note("hi bob"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    ref = notes(b, a.iid)[0]["ref"]
    assert ref == notes(a, b.iid)[0]["ref"]  # one reference on both sides
    assert history(b).unread(a.iid) == 1
    history(b).mark_read(a.iid)
    assert history(b).unread(a.iid) == 0

    b.dm.react(a.iid, ref, "👍")
    b.dm.send(a.iid, {**note("hello"), "reply": ref})
    with pytest.raises(DMError, match="only the sender"):
        b.dm.edit(a.iid, ref, {"text": "not mine"})
    b.dm.send_to(a.iid, {"type": EDIT, "to": ref, "set": {"text": "forged"}})  # sent anyway: ignored
    b.dm.send_to(a.iid, {"type": RETRACT, "to": ref})  # likewise
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])
    first, reply = notes(a, b.iid)
    assert first["inner"]["text"] == "hi bob" and not first.get("deleted") and not first.get("edited")
    assert first["reactions"] == {"👍": [b.iid]}
    assert reply["reply_to"]["ref"] == ref and reply["inner"]["text"] == "hello"
    assert history(a).unread(b.iid) == 1  # the reply; reactions and edits aren't messages
    assert [c for c, _ in history(a).conversations()] == [b.iid]

    a.dm.edit(b.iid, ref, {"text": "hi Bob!", "type": "evil"})
    b.dm.react(a.iid, ref, "👍", on=False)
    b.dm.react(a.iid, ref, "🎉")
    deliver(world, a, "alice", b)
    deliver(world, b, "bob", a)
    b.dm.receive([a.iid])
    a.dm.receive([b.iid])
    for repo, peer in ((a, b.iid), (b, a.iid)):
        m = notes(repo, peer)[0]
        assert m["inner"] == {"type": "note", "text": "hi Bob!"} and m["edited"]
        assert m["reactions"] == {"🎉": [b.iid]}

    a.dm.retract(b.iid, ref)
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    gone = next(x for x in history(b).messages(a.iid) if x.get("ref") == ref)
    assert gone["deleted"] and "text" not in gone["inner"] and gone["reactions"] == {}
    assert "hi Bob" not in repr(b.items.newest(10_000)) and "hi bob" not in repr(b.items.newest(10_000))
    assert notes(b, a.iid)[1]["reply_to"]["deleted"]  # the reply now quotes a deleted message
    with pytest.raises(DMError, match="deleted"):
        b.dm.react(a.iid, ref, "👍")


def test_a_deletion_that_arrives_first_and_duplicates(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    ref = os.urandom(32)
    dm = b.dm
    dm._remember(b"r" * 16, a.iid, a.iid, b"w", 10, {"type": RETRACT, "to": ref}, ref=os.urandom(32))
    dm._remember(b"m" * 16, a.iid, a.iid, b"w", 5, note("secret"), ref=ref)
    x = next(x for x in b.items.newest(10_000) if x.get("ref") == ref)
    assert x["deleted"] and "text" not in x["inner"]
    # someone else's deletion of it doesn't count
    other = os.urandom(32)
    dm._remember(b"s" * 16, a.iid, b.iid, b"w", 11, {"type": RETRACT, "to": other}, ref=os.urandom(32))
    dm._remember(b"n" * 16, a.iid, a.iid, b"w", 6, note("kept"), ref=other)
    assert next(x for x in b.items.newest(10_000) if x.get("ref") == other)["inner"]["text"] == "kept"
    # the same message by another path (another id, the same ref) is kept once
    assert not dm._remember(b"o" * 16, a.iid, a.iid, b"w", 6, note("kept"), ref=other)


def test_references_match_across_delivery_paths(world):
    r, _net, inbox, _ = inbox_setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    mid = a.dm.send(b.iid, note("by inbox"))
    assert inbox.items(b.iid)
    b.dm.receive([a.iid])
    assert notes(b, a.iid)[0]["ref"] == mid == notes(a, b.iid)[0]["ref"]
    b.dm.react(a.iid, mid, "❤️")  # alice has no inbox: published
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])
    assert notes(a, b.iid)[0]["reactions"] == {"❤️": [b.iid]}


def test_in_mls_groups(world):
    r, _net, _seq = group_setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    gid = a.dm.create_mls_group([b.iid], "pair")
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])
    a.dm.send_mls(gid, note("group hi"))
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    ref = notes(b, gid)[0]["ref"]
    assert history(b).unread(gid) == 1
    b.dm.react(gid, ref, "🎉")
    b.dm.send_to(gid, {**note("indeed"), "reply": ref})
    deliver(world, b, "bob", a)
    a.dm.sync([b.iid])
    a.dm.edit(gid, ref, {"text": "group hello"})
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    for repo in (a, b):
        m, reply = notes(repo, gid)
        assert m["inner"]["text"] == "group hello" and m["reactions"] == {"🎉": [b.iid]}
        assert reply["reply_to"]["ref"] == ref


def test_reactions_and_edits_on_posts(world):
    alice = App(world.identity("alice"), world.fetcher)
    bob = App(world.identity("bob"), world.fetcher)
    alice.set_profile("Alice")
    bob.set_profile("Bob")
    p = alice.post("hello #one")
    r = alice.post("a reply to myself", reply_to=p)
    alice.build()
    alice.publish(world.host("alice"))
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    rid = bob.react(p, "🎉")
    assert bob.react(p, "🎉") == rid  # one per account, post and emoji
    bob.react(p, "👍")
    with pytest.raises(ValueError, match="short text"):
        bob.react(p, "x" * 40)
    with pytest.raises(ValueError, match="your own"):
        bob.edit_post(p, "mine now")
    bob.build()
    bob.publish(world.host("bob"))
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    assert [n.kind for n in alice.notifications()].count("react") == 2
    c = card(alice, p)
    assert c["counts"]["react"] == {"👍": 1, "🎉": 1} and c["my_reactions"] == []
    alice.react(p, "🎉")
    assert card(alice, p)["counts"]["react"] == {"🎉": 2, "👍": 1} and card(alice, p)["my_reactions"] == ["🎉"]

    alice.edit_post(p, "hello #two")
    alice.edit_post(r, "an edited reply")
    alice.build()
    alice.publish(world.host("alice"))
    page = (world.hosts["alice"].root / post_path(p)).read_text()
    assert "🎉 2" in page and "👍 1" in page and "edited" in page and "#two" in page
    assert card(alice, p)["tags"] == ["two"] and card(alice, r)["reply_to"] is not None
    assert card(alice, r)["text"] == "an edited reply"

    bob.react(p, "👍", on=False)
    bob.build()
    bob.publish(world.host("bob"))
    alice.sync()
    assert card(alice, p)["counts"]["react"] == {"🎉": 2}
