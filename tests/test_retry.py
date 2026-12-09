"""An inbox that's listed but out of reach (design C.B.9): the message waits
and is tried again at each sync; "live preferred" publishes it after 10
minutes (marked), "live required" keeps waiting. Each try keeps the
message's ref, so one that got through after all is read once."""

from chat.history import of as history
from coulomb.dm import RETRY_EVERY_MS, RETRY_MS, WAITING

from .test_dm import note
from .test_services import INBOX, sealed_count, setup


def test_delivered_when_the_inbox_is_back(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    net.services[INBOX] = None
    before = sealed_count(a)
    mid = a.dm.send(b.iid, note("hold on"))
    assert a.items.last()["via"] == WAITING and [w["id"] for w in a.dm.waiting()] == [mid]
    assert a.dm.retry_outbox() == {"sent": 0, "published": 0, "waiting": 1}  # (too soon to try again)
    net.services[INBOX] = inbox
    world.clock.t += RETRY_EVERY_MS
    a.dm.sync([b.iid])  # the sync's upkeep tries again
    assert a.dm.waiting() == [] and a.items.last()["via"] == "inbox"
    assert sealed_count(a) == before  # never published
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["hold on"]
    assert a.dm.unsend(mid) is False  # (already fetched)


def test_published_after_ten_minutes(world):
    r, net, _inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    net.services[INBOX] = None
    mid = a.dm.send(b.iid, note("eventually"))
    world.clock.t += RETRY_MS - 1000  # (the test clock ticks at each read)
    assert a.dm.retry_outbox()["waiting"] == 1
    world.clock.t += 1000
    assert a.dm.retry_outbox()["published"] == 1
    x = a.items.last()
    assert x["id"] == mid and "unreachable" in x["via"]
    world.build_publish(a, "alice")
    b.sync(world.fetcher)
    got = b.dm.receive([a.iid])
    assert [(y["inner"]["text"], y["ref"]) for y in got] == [("eventually", mid)]  # the same ref as when sent


def test_required_waits_as_long_as_it_takes(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.set_delivery(b.iid, "required")
    net.services[INBOX] = None
    before = sealed_count(a)
    a.dm.send(b.iid, note("only by inbox"))
    world.clock.t += 5 * RETRY_MS
    assert a.dm.retry_outbox() == {"sent": 0, "published": 0, "waiting": 1} and sealed_count(a) == before
    net.services[INBOX] = inbox
    assert a.dm.retry_outbox(force=True)["sent"] == 1
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["only by inbox"]


def test_a_try_that_got_through_after_all_is_read_once(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]

    class LostAnswer:  # the inbox takes it, but the answer never comes back
        def __getattr__(self, k):
            return getattr(inbox, k)

        def handle(self, body):
            inbox.handle(body)
            raise OSError("connection reset")

    net.services[INBOX] = LostAnswer()
    a.dm.send(b.iid, note("twice on the wire"))
    net.services[INBOX] = inbox
    assert a.dm.retry_outbox(force=True)["sent"] == 1
    assert len(inbox.items(b.iid)) == 2
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["twice on the wire"]
