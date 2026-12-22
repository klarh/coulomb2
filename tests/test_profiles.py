"""Profiles are the core's (coulomb.profiles): any part reads what people
are called and how they look, with no microblog needed."""

import pytest

from coulomb import media
from coulomb.app import App
from coulomb.profiles import PICTURE_MAX
from tests.test_media import jpeg


def test_a_profile_and_its_picture(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    a, b = App(alice, world.fetcher), App(bob, world.fetcher)
    a.profiles.set("Alice", "hello", picture=jpeg())
    mine = a.profiles.get()
    assert mine["name"] == "Alice" and mine["bio"] == "hello" and mine["picture"]
    assert b"secret" not in a.store.get_object(mine["picture"])  # (stripped like any upload)
    world.build_publish(alice, "alice")

    assert b.profiles.get(alice.iid) == {"name": None, "bio": "", "picture": None, "index": True}  # (not read)
    b.follows.follow(alice.iid, world.url("alice"))
    b.sync()
    got = b.profiles.get(alice.iid)
    assert b.name(alice.iid) == "Alice" and got["picture"] == mine["picture"]
    assert b.store.get_object(got["picture"]) is None  # (fetched when it's first shown)
    assert b.profiles.picture(alice.iid) == a.store.get_object(mine["picture"])
    assert b.store.get_object(got["picture"]) is not None

    eid = a.profiles.entity().id
    a.profiles.set(bio="bye", remove_picture=True)
    assert a.profiles.entity().id == eid  # (edited in place)
    assert a.profiles.get() == {"name": "Alice", "bio": "bye", "picture": None, "index": True}


def test_limits(world):
    a = App(world.identity("alice"), world.fetcher)
    for bad in ({"name": "  "}, {"name": "x" * 65}, {"name": "A", "bio": "x" * 501}):
        with pytest.raises(ValueError):
            a.profiles.set(**bad)
    with pytest.raises(media.MediaError):
        a.profiles.set("A", picture=b"\xff\xd8\xff" + bytes(PICTURE_MAX))
    with pytest.raises(media.MediaError):
        a.profiles.set("A", picture=b"<svg onload=alert(1)>")
    assert a.profiles.entity() is None
