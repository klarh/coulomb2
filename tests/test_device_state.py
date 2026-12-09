"""Device state that no file of the repository says -- what's been
syndicated, a follow's window, a room's read mark -- is kept in files of
the device's own, so rebuilding the index from the files keeps it."""

from coulomb.codec import encode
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
    assert st.get_meta("microblog.window:00") is None and st.state_raw("microblog.window:00") is not None
