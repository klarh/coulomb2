"""What a device keeps (design C.X.8): one policy per device, by kind of
content -- private or public, text or media -- and by age or size."""

import os

from coulomb import keep
from coulomb.ids import object_id
from coulomb.items import Items, files_of
from coulomb.keep import DAY_MS, MB
from coulomb.sync import ALL
from coulomb.vault import Vault
from microblog.app import App

from .test_dm import _gap_round, deliver, friends, note, texts
from .test_multidevice import join


def put(items, text, at, size=100):
    items.add({"id": os.urandom(16), "at": at, "from": b"bob", "inner": {"type": "note", "text": text + "x" * size}},
              "notes", "t")


def kept(items):
    return [x["inner"]["text"].rstrip("x") for x in reversed(items.in_thread("t", 100))]


def test_private_text_by_age_and_size(world, tmp_path):
    store, now = world.identity("alice").store, 100 * DAY_MS
    path = tmp_path / "items.sqlite"
    items = Items(path, Vault(os.urandom(32)))
    for i in range(10):
        put(items, f"m{i}", now - (10 - i) * DAY_MS, 400_000)  # (one each day: 0.4 MB each)
    keep.set_policy(store, private_text={"days": 5})
    assert keep.keep_private(store, items, now) == (5, 0)
    assert kept(items) == ["m5", "m6", "m7", "m8", "m9"]
    put(items, "late", now - 7 * DAY_MS)  # (older than this device keeps: not taken in again)
    assert "late" not in kept(items)
    keep.set_policy(store, private_text={"days": None, "mb": 1})  # (by size: the newest that fit)
    keep.keep_private(store, items, now)
    assert kept(items) == ["m8", "m9"]
    items.close()
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, items.vault)  # (from the files: the floor, the sizes)
    assert kept(items) == ["m8", "m9"] and items.floor() > 0
    put(items, "older", now - 3 * DAY_MS)
    assert "older" not in kept(items)
    keep.set_policy(store, private_text={"mb": None})  # (no limit: older items may come in again)
    keep.keep_private(store, items, now)
    put(items, "older", now - 3 * DAY_MS)
    assert kept(items) == ["older", "m8", "m9"]
    assert len(list(files_of(path).glob("i/*/*"))) == 3


def test_images_by_kind_age_and_size(world):
    alice = world.identity("alice")
    st, t0 = alice.store, world.clock.t
    other = world.identity("bob").iid

    def image(owner, kind, mb, days_ago):
        world.clock.t = t0 - days_ago * DAY_MS
        oid = object_id(owner, "blob", os.urandom(16))
        st.put_object(oid, kind, os.urandom(int(mb * MB)))
        return oid

    with st.tx():
        old_public, new_public = image(other, "blob", 0.2, 40), image(other, "blob", 0.2, 1)
        big_public = image(other, "blob", 1.5, 2)
        old_sealed, new_sealed = image(other, "sealed", 0.1, 40), image(other, "sealed", 0.1, 1)
        mine = image(alice.iid, "blob", 0.1, 400)
    world.clock.t = t0
    journal = st.journal_paths(None)
    keep.set_policy(st, public_media={"days": 30, "mb": 1}, private_media={"days": 30})
    assert keep.keep_public(st, t0) == 2  # (the old one by age; then the big one, past 1 MB)
    assert st.get_object(old_public) is None and st.get_object(big_public) is None
    assert st.get_object(new_public) is not None and st.get_object(old_sealed) is not None
    assert keep.keep_private(st, alice.items, t0) == (0, 1)
    assert st.get_object(old_sealed) is None and st.get_object(new_sealed) is not None
    assert st.get_object(mine) is not None  # (our own site's: never)
    assert st.journal_paths(None) == journal  # (dropped here only: not from any site)


def test_a_follow_reads_the_policy_window(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    app = App(alice, world.fetcher)
    assert app.selections(bob.iid) == [ALL]
    keep.set_policy(alice.store, public_text={"days": 30})
    sels = app.selections(bob.iid)
    assert sels != [ALL] and any(s.start for s in sels if getattr(s, "start", None))
    alice.store.set_state("microblog.window:" + bob.iid.hex(), 3)  # (a follow's own window comes first)
    assert app.selections(bob.iid) != sels


def test_our_devices_fill_only_what_this_device_keeps(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    for i in range(6):
        world.clock.t += 10 * DAY_MS
        b.dm.send(a.iid, note(f"day {i}"))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])
    phone = join(world, a, "phone")
    phone.pull(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    keep.set_policy(phone.store, private_text={"days": 25})
    phone.dm.keep()
    phone.dm.want_history(0, world.clock.t + 1)
    phone.dm.fill_gaps()
    assert phone.dm.st["ask"]["lo"] == phone.items.floor() > 0  # (asked only for what it keeps: nothing older sent)
    for _ in range(5):
        _gap_round(world, a, phone)
        if not phone.dm.st.get("gaps"):
            break
    assert not phone.dm.st.get("gaps") and texts(phone, b.iid) == ["day 3", "day 4", "day 5"]


def test_set_on_the_device(tmp_path):
    """The app's settings: a kind's limits, what it takes now, applied at once."""
    import typing

    from coulomb_app.controller import Client

    from .test_add_device import FakeGitHub, Net, github

    gh = FakeGitHub(repo="alice/site")
    loc = "https://alice.github.io/site/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    c = Client(tmp_path / "laptop", Web(), Net(gh))
    a = c.create("Alice", loc, [github(gh)])["id"]
    got = c.storage(a)
    assert got["policy"]["private_text"] == {"days": None, "mb": None}
    names = [k["name"] for k in got["kinds"]]
    assert set(got["bytes"]) == set(names) and got["bytes"]["public_text"] is None
    assert {"private_text", "private_media", "public_media", "public_text"} <= set(names)  # (the core's; the microblog's)
    got = c.set_storage(a, "private_text", 90, 500)
    assert got["policy"]["private_text"] == {"days": 90, "mb": 500}
    assert c.storage(a)["policy"]["private_text"] == {"days": 90, "mb": 500}  # (kept: device state)


def test_a_part_declares_its_own_kind(world):
    """A part's kind of stored objects (stories' videos, say) is limited
    like the core's: by age, then size, the oldest dropped first."""
    import pytest

    from coulomb.app import App as Host

    app = Host(world.identity("alice"), world.fetcher)

    class Stories:
        @staticmethod
        def keep_kinds():
            return [keep.Kind("story_media", "Stories", False, objects="story")]

    app.add(Stories())
    st, t0 = app.store, 100 * DAY_MS
    bob = world.identity("bob")
    old, new = object_id(bob.iid, "blob", os.urandom(16)), object_id(bob.iid, "blob", os.urandom(16))
    st.clock = lambda: t0 - 40 * DAY_MS
    st.put_object(old, "story", b"o" * 1000)
    st.clock = lambda: t0
    st.put_object(new, "story", b"n" * 1000)
    assert keep.usage(st, None)["story_media"] == 2000
    keep.set_policy(st, story_media={"days": 30})
    assert keep.keep_public(st, t0) == 1 and st.get_object(old) is None and st.get_object(new) is not None
    with pytest.raises(ValueError):
        keep.set_policy(st, nonsense={"days": 1})
    with pytest.raises(ValueError):
        keep.register(st, keep.Kind("private_text", "Mine now", False))  # (the core's)
