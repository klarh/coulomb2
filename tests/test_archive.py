"""Archives (coulomb_app.archive): an account exported by one version and
imported as a new account by another, with what pointed between accounts
mapped to where it moved: at once if the other moved first, later
(`relink`) if not."""

from types import SimpleNamespace

import pytest

from coulomb.ids import identity_text
from coulomb_app import archive
from microblog.app import App
from microblog.schema import first_oid
from tests.test_media import png


def account(world, name, display):
    a = App(world.identity(name), world.fetcher)
    a.set_profile(display, f"{display}'s bio")
    return a


def P(app):
    return SimpleNamespace(app=app, repo=app.repo)


def round_trip(content, passphrase="correct horse"):
    return archive.unseal(archive.seal(content, passphrase), passphrase)


def test_the_file_is_sealed_with_a_passphrase():
    data = archive.seal({"format": archive.FORMAT, "x": 1}, "a long passphrase")
    assert b"a long passphrase" not in data and b'"x"' not in data
    assert archive.unseal(data, "a long passphrase")["x"] == 1
    with pytest.raises(archive.ArchiveError, match="wrong passphrase"):
        archive.unseal(data, "another passphrase")
    with pytest.raises(archive.ArchiveError, match="at least 8"):
        archive.seal({}, "short")
    with pytest.raises(archive.ArchiveError, match="not a coulomb archive"):
        archive.unseal(b"garbage", "a long passphrase")


def test_moving_two_accounts_that_point_at_each_other(world):
    alice, bob = account(world, "alice", "Alice"), account(world, "bob", "Bob")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    p = alice.post("hello world #moving", images=[(png(), "", "a dot")])
    alice.post("replying to myself", reply_to=p)
    alice.post("quoting myself", quote=p)
    alice.react(p, "🎉")
    alice.save_draft("not yet", reply_to=p)
    world.publish_app(alice, "alice")
    bob.sync()
    r = bob.post("hi alice", reply_to=p)
    bob.like(p)
    old_a, old_b = round_trip(archive.export(P(alice))), round_trip(archive.export(P(bob)))
    assert [x["text"] for x in old_a["posts"]] == ["hello world #moving", "replying to myself", "quoting myself"]
    assert old_b["follows"] == [{"identity": identity_text(alice.me), "location": world.url("alice"), "muted": False}]

    # the new version: bob moves first; what points at alice waits for her
    bob2 = account(world, "bob2", "New")
    got_b = archive.import_(P(bob2), old_b)
    assert got_b["posts"] == 1 and got_b["pending"] == 3  # (the reply's target, the like, the follow)
    assert bob2.profile_of(bob2.me)["name"] == "Bob"
    reply2 = got_b["moved"][r]
    assert first_oid(bob2.store.entity(reply2).record, "reply") is None  # (alice hasn't moved: it waits)
    with pytest.raises(archive.ArchiveError, match="imported here already"):
        archive.import_(P(bob2), old_b)

    # alice moves, knowing where bob went
    alice2 = account(world, "alice2", "New")
    got_a = archive.import_(P(alice2), old_a, known=got_b["moved"])
    assert got_a["posts"] == 3 and got_a["reacts"] == 1 and got_a["drafts"] == 1 and got_a["pending"] == 0
    p2 = got_a["moved"][p]
    assert got_a["moved"][alice.me] == alice2.me
    posts = {e: alice2.store.entity(e) for k, e in got_a["moved"].items() if k != alice.me}
    assert {x.record["text"] for x in posts.values()} == {"hello world #moving", "replying to myself", "quoting myself"}
    first = posts[p2]
    assert first.created == old_a["posts"][0]["at"]  # (when it was first made)
    assert first.record["embeds"][0]["alt"] == "a dot" and alice2.blob(first.record["embeds"][0]["id"])
    replies = [e for e in posts.values() if first_oid(e.record, "reply") == p2]
    quotes = [e for e in posts.values() if first_oid(e.record, "quote") == p2]
    assert len(replies) == 1 and len(quotes) == 1
    assert alice2.drafts()[0][1]["reply_to"] == p2

    # bob's waiting links follow alice now
    done = archive.relink(P(bob2), got_a["moved"], locate=lambda iid: world.url("alice2"))
    assert done == 3
    assert first_oid(bob2.store.entity(reply2).record, "reply") == p2
    assert alice2.me in bob2.following()
    assert archive.relink(P(bob2), got_a["moved"]) == 0  # (nothing left)
    assert archive.moved(bob2.repo)[r] == reply2


def test_message_history_moves_under_the_new_ids(world):
    from coulomb_app.archive import _Map, _messages
    from tests.test_dm import deliver, friends, note, texts

    rs = friends(world, "alice", "bob")
    a, b = rs["alice"], rs["bob"]
    a.dm.send(b.iid, note("hi bob"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    items = [x for x in reversed(a.dm.items.newest(100)) if x["inner"]["type"] == "coulomb.note@1"
             or x["inner"].get("text")]
    new = world.identity("alice-new")
    m = _Map({b.iid: b.iid})
    m.mine[a.iid] = new.iid
    assert _messages(new.dm, items, m) == len(items) > 0
    assert texts(new, b.iid) == ["hi bob"]
    assert _messages(new.dm, items, m) == 0  # (once)
