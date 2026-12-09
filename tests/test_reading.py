"""What a device reads (design C.X.4): each reader declares whom it needs
read and what it reads of anyone; the core merges them into one
subscription per person and keeps the store's in line."""

from coulomb import reading
from coulomb.reading import Want
from coulomb.repo import Locked
from coulomb.sync import ALL, Selection, subscriptions
from microblog.app import App

A, B = Selection("time", b"a"), Selection("time", b"b")


class Fake:
    def __init__(self, wants=None, of=None, locked=False):
        self._wants, self._of, self.locked, self.kept = wants or {}, of or {}, locked, 0

    def wants(self):
        if self.locked:
            raise Locked("locked")
        return self._wants

    def of(self, iid):
        if self.locked:
            raise Locked("locked")
        return self._of.get(iid, [])

    def upkeep(self):
        self.kept += 1

    def after_publish(self):
        pass


def test_plans_merge():
    x, y, z = b"x" * 33, b"y" * 33, b"z" * 33
    one = Fake({x: Want(["https://x/"], [B], private=False), y: Want(["https://y/"], [A], quiet=True)},
               of={z: [A]})
    two = Fake({x: Want([], [A], quiet=True), y: Want([], [B], quiet=True), z: Want(["https://z/"])},
               of={x: [B], y: [ALL]})
    got, locked = reading.plan([one, two])
    assert not locked
    assert got[x] == Want(["https://x/"], [A, B], private=False, quiet=False)  # (public if any; loud if any)
    assert got[y] == Want(["https://y/"], [ALL], private=True, quiet=True)  # (everything covers the rest)
    assert got[z] == Want(["https://z/"], [A], private=True, quiet=False)  # (what anyone reads of anyone)
    two.locked = True
    got, locked = reading.plan([one, two])
    assert locked and set(got) == {x, y}


def test_the_store_kept_in_line(world):
    alice, bob, carol = (world.identity(n) for n in ("alice", "bob", "carol"))
    for r, n in ((bob, "bob"), (carol, "carol")):
        world.build_publish(r, n)
    app = App(alice, world.fetcher)
    chat = Fake({carol.iid: Want([world.url("carol")], quiet=True)}, of={bob.iid: [A]})
    app.host.add(chat)

    # a follow is subscribed with every reader's selections at once (not at the next sync)
    app.follow(bob.iid, world.url("bob"), recent_days=30, public=True)
    subs = subscriptions(alice.store)
    assert A in subs[bob.iid]["selections"] and not subs[bob.iid]["private"] and set(subs) == {bob.iid, carol.iid}
    app.sync()  # (what only a read tells: a welcome's tag, once bob's identity is read)
    before = subscriptions(alice.store)
    assert set(before) == {bob.iid, carol.iid} and before[carol.iid]["private"] and chat.kept >= 1
    world.fetcher.log.clear()
    app.sync()
    assert subscriptions(alice.store) == before
    assert not any(u.startswith(world.url("carol")) for u in world.fetcher.log)  # (quiet: not read)
    assert any(u.startswith(world.url("bob")) for u in world.fetcher.log)

    # unfollowed, but another reader still needs them: read privately, for that only
    chat._wants[bob.iid] = Want([world.url("bob")])
    app.unfollow(bob.iid)
    subs = subscriptions(alice.store)
    assert subs[bob.iid]["private"] and A in subs[bob.iid]["selections"]

    # a reader locked out: what it declared is kept, nothing dropped
    chat.locked = True
    app.sync()
    assert set(subscriptions(alice.store)) == {bob.iid, carol.iid}
    chat.locked = False
    chat._wants = {}
    app.sync()
    assert subscriptions(alice.store) == {}
