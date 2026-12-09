"""Device state that no file of the repository says -- what's been
syndicated, a follow's window, a room's read mark -- is kept in files of
the device's own, so rebuilding the index from the files keeps it."""

import os

from coulomb.codec import encode
from coulomb.sync import ALL, follow, subscriptions, sync_source
from coulomb.vault import Vault
from microblog.app import App


def test_device_state_survives_a_rebuilt_index(world):
    alice = world.identity("alice")
    app = App(alice, world.fetcher)
    app.post("before syndication")
    app.set_syndication(mentions=True)
    upto = alice.store.state("syndication.sent_upto")
    assert upto
    alice.store.set_state("chat.room.read:ab", {"seq": 3, "seen": [], "at": 5})
    alice.rebuild_index()
    assert alice.store.state("syndication.sent_upto") == upto  # (not 0: the past isn't sent again)
    assert alice.store.state("chat.room.read:ab") == {"seq": 3, "seen": [], "at": 5}
    alice.store.set_state("chat.room.read:ab", None)
    assert alice.store.state("chat.room.read:ab") is None


def test_state_kept_in_meta_before_moves(world):
    st = world.identity("alice").store
    st.db.execute("INSERT INTO meta VALUES(?,?)", ("microblog.window:00", encode(30)))
    assert st.state("microblog.window:00") == 30
    assert st.get_meta("microblog.window:00") is None and st.state("microblog.window:00") == 30


def test_device_state_is_sealed(world):
    """With the device's vault, nothing of its state is in the clear: not the
    values, not the names (an id in one: whom a follow's window is for)."""
    alice = world.identity("alice", vault=Vault(os.urandom(32)))
    st, who = alice.store, "a1b2c3d4" * 4
    st.cache.put("device/microblog.window%3A" + who, encode(7))  # (as kept before: in the clear)
    assert st.state("microblog.window:" + who) == 7  # (moved: sealed)
    st.set_state("syndication.feed", "secret-digest")
    follow(st, b"\x01" * 32, ["https://bob.example/"], [ALL], private=True)
    raw = b"".join(f.read_bytes() + str(f).encode() for f in (alice.path / "cache").rglob("*") if f.is_file())
    for clear in (who.encode(), b"window", b"secret-digest", b"bob.example", b"\x01" * 32):
        assert clear not in raw
    assert st.state("microblog.window:" + who) == 7 and st.state("syndication.feed") == "secret-digest"


def test_a_private_follow_stays_private_through_a_rebuilt_index(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    world.build_publish(bob, "bob")
    follow(alice.store, bob.iid, [world.url("bob")], [ALL], private=True)
    sync_source(alice.store, bob.iid, world.fetcher)
    alice.rebuild_index()
    assert subscriptions(alice.store)[bob.iid]["private"]
