"""The personal box (design C.B.2–C.B.5): sealed records only the identity's
devices can open; keyrings delivered on grant and re-delivered when the box
key rotates (revoking a device, recovery); nothing published changes but
the sealed record itself."""

import pytest

from coulomb.box import SEALED, BoxError, open_own, open_record
from coulomb.repo import Repo, RepoError
from microblog.app import App

from .test_multidevice import join


def test_put_read_edit_delete(world):
    alice = world.identity("alice")
    eid = alice.box.put({"type": "coulomb.follow@1", "who": b"bob", "at": "https://bob.example/"})
    assert alice.box.items() == [(eid, {"type": "coulomb.follow@1", "who": b"bob", "at": "https://bob.example/"})]
    rec = alice.get(eid).record
    assert rec["type"] == SEALED and b"bob.example" not in alice.store.get_object(alice.get(eid).entry["v"])
    alice.box.edit(eid, {"type": "coulomb.follow@1", "who": b"bob", "at": "https://bob.example/new/"})
    assert alice.box.items("coulomb.follow@1")[0][1]["at"] == "https://bob.example/new/"
    alice.box.delete(eid)
    assert alice.box.items() == []
    # another identity's keys can't open it; a copy under another identity doesn't open either
    bob = world.identity("bob")
    with pytest.raises(BoxError):
        open_record(alice.iid, rec, bob.box_keyring())
    with pytest.raises(BoxError):
        open_record(bob.iid, rec, alice.box_keyring())
    with pytest.raises(RepoError, match="no links"):
        alice.create({"type": SEALED, "links": []})


def test_keyrings_follow_devices(world):
    alice = world.identity("alice")
    world.publish(alice, "alice")
    first = alice.box.put({"type": "note", "text": "before the phone"})
    phone = join(world, alice, "phone")
    phone.pull(world.fetcher)
    assert phone.box_keyring() == alice.box_keyring()  # delivered on grant, sealed to the phone's dbox
    assert [i for _, i in phone.box.items()] == [{"type": "note", "text": "before the phone"}]

    laptop = join(world, alice, "laptop")
    laptop.pull(world.fetcher)
    lwid = laptop.keys["wid"]
    alice.pull(world.fetcher)
    alice.revoke_device(phone.keys["wid"])  # the box key rotates: n = 2
    assert alice.authority.box["n"] == 2
    after = alice.box.put({"type": "note", "text": "after revoking"})
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    laptop.pull(world.fetcher)
    assert sorted(laptop.box_keyring()) == [1, 2]  # the remaining device got the new key
    assert {i["text"] for _, i in laptop.box.items()} == {"before the phone", "after revoking"}
    assert lwid == laptop.keys["wid"]
    # the revoked phone keeps what it could read, and nothing sealed since
    phone.pull(world.fetcher)
    assert sorted(phone.box_keyring()) == [1]
    assert [i["text"] for e, i in phone.box.items()] == ["before the phone"]
    assert first and after


def test_recovery_rotates_and_a_new_device_starts_a_new_box(world):
    alice = world.identity("alice")
    world.publish(alice, "alice")
    alice.box.put({"type": "note", "text": "old"})
    world.build_publish(alice, "alice")
    new = Repo.join(world.tmp / "devices" / "new", alice.iid, alice.envelope_bytes, "new", clock=world.clock)
    new.bootstrap(world.fetcher, full=True)
    new.take_over([alice.recovery[0]], "new")  # every device lost (and no box backup key)
    assert new.authority.box["n"] == 2 and sorted(new.box_keyring()) == [2]
    assert new.box.items() == []  # the old box can't be read: C.B.2's backup key is what would keep it
    new.box.put({"type": "note", "text": "fresh"})
    assert [i["text"] for _, i in new.box.items()] == ["fresh"]


def test_box_backup_key_survives_losing_every_device(world):
    alice = world.identity("alice")
    alice.box.put({"type": "note", "text": "kept"})
    seed = alice.set_box_backup()
    assert alice.box_backup() is not None and len(alice._backup_records()) == 1
    phone = join(world, alice, "phone")
    alice.pull(world.fetcher)
    alice.revoke_device(phone.keys["wid"])  # n = 2: sealed to the backup key too, replacing the last one
    alice.box.put({"type": "note", "text": "after the rotation"})
    assert len(alice._backup_records()) == 1 and alice._backup_records()[0][1]["n"] == 2
    world.build_publish(alice, "alice")
    assert seed not in b"".join(p.read_bytes() for p in (world.tmp / "hosts" / "alice").rglob("*") if p.is_file())

    # every device lost: a new one takes over with the recovery key, then opens the old box with the backup key
    new = Repo.join(world.tmp / "devices" / "new", alice.iid, alice.envelope_bytes, "new", clock=world.clock)
    new.bootstrap(world.fetcher, full=True)
    new.take_over([alice.recovery[0]], "new")
    assert new.box.items() == []
    with pytest.raises(RepoError, match="backup key"):
        new.restore_box(bytes(32))
    assert new.restore_box(seed) == 2 and sorted(new.box_keyring()) == [1, 2, 3]
    assert {i.get("text") for _, i in new.box.items("note")} == {"kept", "after the rotation"}
    assert new._backup_records()[-1][1]["n"] == 3  # the new key is sealed to the backup key as well
    # the backup key controls nothing: it's no recovery key
    assert new.recovery_policy(seed) is None
    new.remove_box_backup()
    assert new.box_backup() is None and new._backup_records() == []



def test_sealing_changes_no_published_page(world):
    """C.B.5: the boundary. A box write publishes the sealed record and the
    protocol files that carry it, never a page of the site."""
    alice = world.identity("alice")
    app = App(alice, world.fetcher)
    app.set_profile("Alice")
    app.post("hello")
    app.render()
    world.build_publish(alice, "alice")
    alice.box.put({"type": "coulomb.follow@1", "who": b"secret friend"})
    assert app.render() == {}  # no page of the site changes
    before = {p: p.read_bytes() for p in (world.tmp / "hosts" / "alice").rglob("*") if p.is_file()}
    world.build_publish(alice, "alice")
    after = {p: p.read_bytes() for p in (world.tmp / "hosts" / "alice").rglob("*") if p.is_file()}
    changed = [str(p.relative_to(world.tmp / "hosts" / "alice")) for p in after if before.get(p) != after[p]]
    assert changed and not [c for c in changed if c.endswith((".html", ".xml"))]
    assert not any(b"secret friend" in d for d in after.values())


def test_own_box_follows_devices_without_the_box_key(world):
    """The own box (C.L.7): every device of the identity reads it with the own
    keys alone (a hosted server's device won't hold the box key); a revoked
    device gets no key made after it."""
    alice = world.identity("alice")
    world.publish(alice, "alice")
    first = alice.own_box.put({"type": "note", "text": "before the phone"})
    rec = alice.get(first).record
    assert rec["type"] == SEALED and "own" in rec["seal"] and alice.box.items() == []  # (not the box's)
    phone = join(world, alice, "phone")
    phone.pull(world.fetcher)
    assert phone.own_keyring() == alice.own_keyring()
    own_ring = {i: k for i, (k, _) in phone.own_keyring().items()}
    assert open_own(alice.iid, rec, own_ring)["text"] == "before the phone"  # (the own keys alone open it)
    assert [i["text"] for _, i in phone.own_box.items()] == ["before the phone"]
    phone.own_box.put({"type": "note", "text": "from the phone"})
    phone.build()
    world.publish(phone, "alice")

    laptop = join(world, alice, "laptop")
    laptop.pull(world.fetcher)
    alice.pull(world.fetcher)
    alice.revoke_device(phone.keys["wid"])  # (the own box gets a new key too)
    assert len(alice.own_keyring()) == 2
    alice.own_box.put({"type": "note", "text": "after revoking"})
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    laptop.pull(world.fetcher)
    assert {i["text"] for _, i in laptop.own_box.items()} == {"before the phone", "from the phone", "after revoking"}
    phone.pull(world.fetcher)
    assert len(phone.own_keyring()) == 1
    assert {i["text"] for _, i in phone.own_box.items()} == {"before the phone", "from the phone"}


def test_follows_and_settings_move_to_the_own_box(world):
    """An identity from before the own box: its admin device makes one, and the
    microblog's and chat's records move there from the box."""
    repo = world.identity("alice")
    repo.keys["own"] = []  # (as made before the own box)
    bob = world.identity("bob")
    repo.box.put({"type": "coulomb.follow@1", "follow": bob.iid, "locations": [world.url("bob")]})
    repo.box.put({"type": "microblog.mute@1", "who": b"\x01" * 33})
    repo.box.put({"type": "chat.settings@1", "message_backup": True})
    note = repo.box.put({"type": "note", "text": "stays in the box"})
    app = App(repo, world.fetcher)
    assert app.following() == {bob.iid: [world.url("bob")]} and app.muted() == {b"\x01" * 33}
    from chat.app import Chat

    assert Chat(repo, app).settings()["message_backup"] is True
    assert repo.own_keyring() and [e for e, _ in repo.box.items()] == [note]
    assert {i["type"] for _, i in repo.own_box.items()} == {"coulomb.follow@1", "microblog.mute@1", "chat.settings@1"}
