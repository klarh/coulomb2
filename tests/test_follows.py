"""Following is the core's (`coulomb.follows`, design C.X.9): kept the same
whichever parts an app has."""

from coulomb.app import App
from coulomb.follows import FOLLOW, OLD_SETTINGS


def test_publish_who_i_follow_carries_over(world):
    """Set when follows were the microblog's (its settings record), it's
    read until changed; then the core's setting is kept."""
    alice, bob = world.identity("alice"), world.identity("bob")
    app = App(alice, world.fetcher)
    app.follows._box().put({"type": OLD_SETTINGS, "public_follows": True, "labeling": True})
    assert app.follows.public()
    app.follows.follow(bob.iid, world.url("bob"))  # (public, as the setting says)
    assert app.follows.following(public=True) == {bob.iid: [world.url("bob")]}
    app.follows.set_public(False)
    assert not app.follows.public() and app.follows.following(public=False) == {bob.iid: [world.url("bob")]}
    assert not app.follows.following(public=True)
    assert [r.get("labeling") for _, r in app.follows._items(OLD_SETTINGS)] == [True]  # (the microblog's own, left)
    assert [r["follow"] for _, r in app.follows._items(FOLLOW)] == [bob.iid]

