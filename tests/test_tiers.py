"""Who holds which secret (design C.K): vault tiers within a device, devices
not trusted with the box, and box rotation by a trusted device when the
admin can't read the box."""

import os

import pytest

from chat.history import of as history
from coulomb.codec import decode, encode
from coulomb.repo import Locked, Repo
from coulomb.vault import Vault, VaultError

from .test_multidevice import join


def vaults():
    return Vault(os.urandom(32)), Vault(os.urandom(32)), Vault(os.urandom(32))


def test_three_tiers_each_under_its_own_vault(world):
    every, private, ctl = vaults()
    asked = []

    def controller():
        asked.append(1)
        return ctl

    world.host("alice")
    alice, _ = Repo.new(world.tmp / "devices" / "alice", [world.url("alice")], clock=world.clock, vault=every,
                        private_vault=private, controller_vault=controller)
    p = alice.path
    day = decode(every.unseal((p / "keys.sealed").read_bytes(), b"coulomb/keys"))
    assert not {"box", "dbox", "controller"} & set(day) and day["has_controller"] and day["dbox_pub"]
    assert set(decode(private.unseal((p / "private" / "keys.sealed").read_bytes(), b"coulomb/keys-private"))) == {
        "box", "dbox"}
    assert decode(ctl.unseal((p / "controller.sealed").read_bytes(), b"coulomb/keys-controller"))["controller"]
    alice.box.put({"type": "note", "text": "private"})
    world.publish(alice, "alice")

    # opened later with only the everyday tier: posting and the own box work, the box waits
    again = Repo.open(p, clock=world.clock, vault=every, private_vault=None, controller_vault=controller)
    assert not again.private_unlocked
    again.own_box.put({"type": "note", "text": "a setting"})
    again.create({"type": "note", "text": "a post"})
    with pytest.raises(Locked):
        again.box.items()
    with pytest.raises(Locked):
        again.dm.st  # noqa: B018
    with pytest.raises(VaultError):
        again.unlock_private(every)
    assert again.unlock_private(private)
    assert [i["text"] for _, i in again.box.items()] == ["private"]
    assert again.lock_private() and "box" not in again.keys
    with pytest.raises(Locked):
        again.box.items()

    # the controller opens for each use only: routine authority changes go by the admin cert
    asked.clear()
    phone = Repo.join(world.tmp / "devices" / "phone", again.iid, again.envelope_bytes, "phone", clock=world.clock)
    again.grant_device(phone.device_request())
    assert asked == [] and again.is_admin
    again.issue_admin(phone.device_request())
    assert asked == [1] and "controller" not in again.keys  # (opened for that, not kept)


def test_keys_from_before_the_tiers_move_over(world):
    every, private, _ = vaults()
    world.host("alice")
    alice, _ = Repo.new(world.tmp / "devices" / "alice", [world.url("alice")], clock=world.clock, vault=every)
    alice.box.put({"type": "note", "text": "kept"})
    alice.dm.st["probe"] = 1
    alice.dm.save()
    alice.circles.save()
    p = alice.path
    # as written before: every key in keys.sealed, messaging files beside it
    (p / "keys.sealed").write_bytes(every.seal(encode(
        {k: v for k, v in alice.keys.items() if k not in ("dbox_pub", "has_controller")}), b"coulomb/keys"))
    for name in ("dm.sealed", "circles.sealed", "dm.sqlite"):
        if (p / "private" / name).exists():
            (p / "private" / name).replace(p / name)
    (p / "private" / "keys.sealed").unlink()
    (p / "controller.sealed").unlink()

    locked = Repo.open(p, clock=world.clock, vault=every, private_vault=None)
    assert locked.private_unlocked and [i["text"] for _, i in locked.box.items()] == ["kept"]  # (as before)
    assert (p / "private" / "dm.sealed").exists() and not (p / "dm.sealed").exists()

    moved = Repo.open(p, clock=world.clock, vault=every, private_vault=private)
    assert moved.dm.st["probe"] == 1 and [i["text"] for _, i in moved.box.items()] == ["kept"]
    assert "box" not in decode(every.unseal((p / "keys.sealed").read_bytes(), b"coulomb/keys"))
    private.unseal((p / "private" / "dm.sealed").read_bytes(), b"coulomb/dm")  # (re-sealed under its own vault)
    assert moved.lock_private() and not moved.private_missing


def test_a_device_not_trusted_with_the_box(world):
    alice = world.identity("alice")
    alice.box.put({"type": "note", "text": "box"})
    alice.own_box.put({"type": "note", "text": "own"})
    world.publish(alice, "alice")
    d = Repo.join(world.tmp / "devices" / "server", alice.iid, alice.envelope_bytes, "server", clock=world.clock)
    alice.grant_device(d.device_request(), box=False)
    alice.dm.ensure_devkeys()
    world.publish(alice, "alice")
    d.refresh_identity(world.fetcher)
    d.pull(world.fetcher)
    assert not d.box_trusted() and d.box_keyring() == {}
    assert [i["text"] for _, i in d.own_box.items()] == ["own"]
    assert d.dm.ensure_devkeys() is None  # (no messaging keys: nobody's DMs reach it)
    from coulomb.circle import CircleError

    with pytest.raises(CircleError):
        d.circles.create("friends")
    d.dm.st["probe"] = 1
    d.dm.save()
    d.items.newest(1)  # (the history, opened: in memory)
    d.circles.save()
    assert not [f for f in d.private_dir.glob("*") if f.name.startswith(("dm.", "circles."))]  # (kept nowhere)
    assert set(alice.dm.devkeys(alice.iid)) == {alice.keys["wid"]}


def test_an_admin_without_the_box_has_a_trusted_device_replace_it(world):
    """The hosted shape (C.L.7): the server's device is the admin but stops
    holding the box; the browser's device (trusted, not an admin) proposes
    each new box key and the admin adopts it."""
    server = world.identity("alice")
    server.box.put({"type": "note", "text": "from before"})
    world.publish(server, "alice")
    browser = join(world, server, "browser")
    browser.pull(world.fetcher)
    old_n = server.authority.box["n"]

    server.dm.st["probe"] = 1
    server.dm.save()
    held = lambda: [f.name for f in server.private_dir.glob("dm.*")]
    assert held()
    server.set_device_box(server.keys["wid"], False)  # the switch-over
    assert server.authority.box.get("stale") and "box" not in server.keys
    assert not held() and "probe" not in server.dm.st
    world.publish(server, "alice")

    browser.refresh_identity(world.fetcher)
    browser.pull(world.fetcher)
    assert browser.box_upkeep()  # proposes
    browser.build()
    world.publish(browser, "alice")

    server.pull(world.fetcher)
    assert server.box_upkeep()  # adopts
    assert server.authority.box["n"] == old_n + 1 and not server.authority.box.get("stale")
    world.publish(server, "alice")

    browser.refresh_identity(world.fetcher)
    browser.pull(world.fetcher)
    assert browser.box_upkeep()  # takes its key
    assert browser.authority.box["n"] in browser.box_keyring()
    browser.box.put({"type": "note", "text": "after"})
    assert {i["text"] for _, i in browser.box.items()} == {"from before", "after"}
    assert not server.box_trusted() and server.box_keyring() == {}

    # a device the server grants gets the box keyring from the browser
    browser.build()
    world.publish(browser, "alice")
    server.pull(world.fetcher)
    phone = join(world, server, "phone")
    phone.pull(world.fetcher)
    assert phone.box_keyring() == {}
    browser.refresh_identity(world.fetcher)
    browser.pull(world.fetcher)
    assert browser.box_upkeep()  # delivers
    browser.build()
    world.publish(browser, "alice")
    phone.pull(world.fetcher)
    assert {i["text"] for _, i in phone.box.items()} == {"from before", "after"}

    # revoking a trusted device without the box: stale again, replaced the same way
    server.pull(world.fetcher)
    server.revoke_device(phone.keys["wid"])
    assert server.authority.box.get("stale")


def test_a_device_restored_without_its_messages(world):
    """Restored from a backup that left out private/ (C.K.4): it says so; set
    up again, it has a new delivery key and the box's keys come from
    another device. Alone, it can start a new box instead."""
    import shutil

    every, private, _ = vaults()
    world.host("alice")
    alice, _ = Repo.new(world.tmp / "devices" / "alice", [world.url("alice")], clock=world.clock, vault=every,
                        private_vault=private)
    alice.box.put({"type": "note", "text": "kept"})
    world.publish(alice, "alice")
    pv, pp = Vault(os.urandom(32)), Vault(os.urandom(32))
    phone = Repo.join(world.tmp / "devices" / "phone", alice.iid, alice.envelope_bytes, "phone", clock=world.clock,
                      vault=pv, private_vault=pp)
    alice.grant_device(phone.device_request())
    world.publish(alice, "alice")
    phone.refresh_identity(world.fetcher)
    phone.pull(world.fetcher)
    alice.box_upkeep()
    world.publish(alice, "alice")
    phone.refresh_identity(world.fetcher)
    phone.pull(world.fetcher)
    assert [i["text"] for _, i in phone.box.items()] == ["kept"]

    # the phone, restored elsewhere: its private/ wasn't in the backup
    p, old_dbox = phone.path, phone._dbox_pub()
    phone.store.close()
    shutil.rmtree(p / "private")
    restored = Repo.open(p, clock=world.clock, vault=pv, private_vault=None)
    assert restored.private_missing
    assert restored.restart_private(Vault(os.urandom(32))) is True  # (alice can send the keys)
    assert not restored.private_missing and restored._dbox_pub() != old_dbox
    restored.build()
    world.publish(restored, "alice")
    alice.pull(world.fetcher)
    alice.box_upkeep()  # (delivers the keyring to its new delivery key)
    world.publish(alice, "alice")
    restored.pull(world.fetcher)
    assert [i["text"] for _, i in restored.box.items()] == ["kept"]

    # alone: alice restored too, the phone revoked; no device holds the box
    alice.revoke_device(restored.keys["wid"])
    world.publish(alice, "alice")
    a, n = alice.path, alice.authority.box["n"]
    alice.store.close()
    shutil.rmtree(a / "private")
    lone = Repo.open(a, clock=world.clock, vault=every, private_vault=None)
    assert lone.private_missing and lone.restart_private(Vault(os.urandom(32))) is False
    lone.start_new_box()
    assert lone.authority.box["n"] > n and lone.authority.box["n"] in lone.box_keyring()
    lone.box.put({"type": "note", "text": "new"})
    assert [i["text"] for _, i in lone.box.items()] == ["new"]
