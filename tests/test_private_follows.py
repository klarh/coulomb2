"""Private by default (design C.B.6): follows, mutes and bookmarks live in the
personal box. Another device of the same identity knows them; nothing
published reveals them; "Publish who I follow" turns follows public."""

from microblog.app import App

from .test_multidevice import join


def published(world, name) -> bytes:
    return b"".join(p.read_bytes() for p in (world.tmp / "hosts" / name).rglob("*") if p.is_file())


def test_private_follow_reaches_my_devices_not_the_world(world):
    alice_repo = world.identity("alice")
    alice = App(alice_repo, world.fetcher)
    alice.set_profile("Alice")
    bob = App(world.identity("bob"), world.fetcher)
    bob.set_profile("Bob")
    bp = bob.post("hello from bob")
    world.build_publish(bob.repo, "bob")

    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    assert [e.id for e in alice.timeline()] == [bp]
    assert alice.following() == {bob.me: [world.url("bob")]} and alice.following(public=True) == {}
    world.build_publish(alice_repo, "alice")
    assert bob.me not in published(world, "alice")  # no public follow record names bob

    # alice's phone learns the follow from the box
    phone_repo = join(world, alice_repo, "phone")
    phone_repo.pull(world.fetcher)
    phone = App(phone_repo, world.fetcher)
    assert phone.following() == {bob.me: [world.url("bob")]}
    phone.sync()
    assert [e.id for e in phone.timeline()] == [bp]

    # "publish who I follow": now it's a public record (and bob can be told)
    alice.set_public_follows(True)
    assert alice.following(public=True) == {bob.me: [world.url("bob")]} and alice.settings()["public_follows"]
    world.build_publish(alice_repo, "alice")
    assert bob.me in published(world, "alice")
    alice.set_public_follows(False)
    assert alice.following(public=True) == {} and alice.following() == {bob.me: [world.url("bob")]}
    alice.unfollow(bob.me)
    assert alice.following() == {}


def test_mutes_and_bookmarks_are_private(world):
    alice = App(world.identity("alice"), world.fetcher)
    alice.set_profile("Alice")
    bob = App(world.identity("bob"), world.fetcher)
    bob.set_profile("Bob")
    bp = bob.post("noisy")
    world.build_publish(bob.repo, "bob")
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    mine = alice.post("mine")

    alice.mute(bob.me)
    assert [e.id for e in alice.timeline()] == [mine]
    assert bp not in [c["id"] for c in alice.view(["home"])["cards"]]
    alice.mute(bob.me, False)
    assert len(alice.timeline()) == 2

    alice.bookmark(bp)
    assert alice.bookmarks() == [bp]
    v = alice.view(["bookmarks"])
    assert [c["text"] for c in v["cards"]] == ["noisy"] and v["cards"][0]["bookmarked"]
    world.build_publish(alice.repo, "alice")
    assert bp not in published(world, "alice") and b"noisy" not in published(world, "alice")
    alice.bookmark(bp, False)
    assert alice.bookmarks() == []


def test_drafts_live_in_the_box(world):
    alice = App(world.identity("alice"), world.fetcher)
    alice.set_profile("Alice")
    p = alice.post("published")
    d = alice.save_draft("half a thought", reply_to=p)
    alice.save_draft("a whole thought", reply_to=p, draft=d)
    assert [(r["text"], r["reply_to"]) for _, r in alice.drafts()] == [("a whole thought", p)]
    world.build_publish(alice.repo, "alice")
    assert b"thought" not in published(world, "alice")
    alice.delete_draft(d)
    assert alice.drafts() == []
