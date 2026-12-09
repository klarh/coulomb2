"""Wake-ups (design C.L.1, layer 1): a stateless push service, and who wakes
whom: a contact after publishing to us (static tier, no other service), our
inbox at a delivery, a group's sequencer at a commit. Never required:
without it devices poll (C.L.0)."""

import pytest

from chat.history import of as history
from coulomb.crypto import SigningKey
from coulomb.services import WAKE_EVERY_MS, LocalNet, Push, ServiceError, call

from .test_dm import friends, note
from .test_mls_groups import setup as group_setup
from .test_services import setup as inbox_setup

PUSH = "https://push.example/push/"


def push_service(world, net):
    def sleep(s):
        world.clock.t += int(s * 1000)

    p = Push(SigningKey.generate(), clock=world.clock, net=net, sleep=sleep)
    net.services[PUSH] = p
    return p


def use_push(p, *repos):
    for r in repos:
        r.dm.set_push({"url": PUSH, "key": p.key.public})


def test_tokens_wakes_and_waits(world):
    net = LocalNet()
    p = push_service(world, net)
    svc = {"url": PUSH, "key": p.key.public}
    box = bytes(range(16))
    tok = call(net, svc, "register", {"channel": {"kind": "mailbox", "id": box}})
    assert box not in tok  # sealed: whoever holds it can wake, but learns nothing
    assert call(net, svc, "wait", {"id": box, "timeout": 0}) is False
    assert call(net, svc, "wake", {"token": tok}) is True
    assert call(net, svc, "wake", {"token": tok}) is True  # (a mailbox just stays flagged)
    assert call(net, svc, "wait", {"id": box, "timeout": 0}) is True
    assert call(net, svc, "wait", {"id": box, "timeout": 1000}) is False  # (waited a second: nothing)
    assert call(net, svc, "wake", {"token": tok}) is True  # right after: still counts
    assert call(net, svc, "wait", {"id": box, "timeout": 0}) is True
    # channels that cost something per delivery merge wake-ups that come close together
    hook = call(net, svc, "register", {"channel": {"kind": "webhook", "url": "https://hook.example/"}})
    sent = []
    p.dispatch["webhook"] = sent.append
    assert call(net, svc, "wake", {"token": hook}) is True and call(net, svc, "wake", {"token": hook}) is False
    world.clock.t += WAKE_EVERY_MS
    assert call(net, svc, "wake", {"token": hook}) is True and len(sent) == 2
    with pytest.raises(ServiceError, match="not a token"):
        call(net, svc, "wake", {"token": tok[:-1] + bytes([tok[-1] ^ 1])})
    with pytest.raises(ServiceError, match="bad channel"):
        call(net, svc, "register", {"channel": {"kind": "webhook", "url": "http://plain.example/"}})
    other = Push(SigningKey.generate(), clock=world.clock)
    net.services["https://other/"] = other
    with pytest.raises(ServiceError, match="not a token"):
        call(net, {"url": "https://other/", "key": other.key.public}, "wake", {"token": tok})


def test_contacts_wake_each_other_on_static_hosting(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    net = LocalNet()
    for x in (a, b):
        x.dm.net = net
    p = push_service(world, net)
    use_push(p, b)  # only bob uses one (alice polls)
    b.dm.send(a.iid, note("wake me when you answer"))  # carries bob's wake token
    world.build_publish(b, "bob")
    a.sync(world.fetcher)
    a.dm.receive([b.iid])
    assert b.iid.hex() in a.dm.st["wakes"] and "_wake" not in repr(a.items.newest(10_000))
    a.dm.send(b.iid, note("answered"))
    assert not b.dm.wait(0)  # not yet: alice hasn't published
    world.build_publish(a, "alice")
    assert a.dm.wake_pending() == 1 and b.dm.wait(0)
    b.sync(world.fetcher)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["answered"]
    assert a.dm.wake_pending() == 0  # nothing new


def test_inbox_and_sequencer_wake_their_devices(world):
    r, net, inbox, _ = inbox_setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    inbox.net = net  # (how it reaches the push service: HTTP when deployed)
    p = push_service(world, net)
    use_push(p, b)
    assert b.dm.watch() == 1  # its inbox
    assert b.dm.watch() == 0  # renewed only after a day
    a.dm.send(b.iid, note("by inbox"))
    assert b.dm.wait(0)

    r, net, seq = group_setup(world, "carol", "dave")
    c, d = r["carol"], r["dave"]
    seq.net = net
    p = push_service(world, net)
    use_push(p, d)
    gid = c.dm.create_mls_group([d.iid])
    world.build_publish(c, "carol")
    d.sync(world.fetcher)
    d.dm.sync([c.iid])  # joins; its upkeep registers the wake token with the sequencer
    assert gid in d.dm.st["push"]["watched"]
    d.dm.wait(0)
    c.dm.mls_update(gid)  # a commit: the sequencer wakes dave
    assert d.dm.wait(0)
    c.dm.send_mls(gid, note("group news"))  # a message: carol wakes dave once it's published (if she knows him)
    world.build_publish(c, "carol")
    c.dm.wake_pending()
    d.sync(world.fetcher)
    assert "group news" in [x["inner"].get("text") for x in d.dm.receive([c.iid])]


def test_a_device_on_a_platform_channel(world):
    """dm.set_channel: woken through APNs, FCM or Web Push instead of a mailbox;
    the inbox (and contacts) get the new token."""
    r, net, inbox, _ = inbox_setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    inbox.net = net
    p = push_service(world, net)
    sent = []

    class Fake:
        kind = "fcm"
        valid = staticmethod(lambda ch: isinstance(ch.get("token"), str))
        send = staticmethod(sent.append)

    p.add(Fake())
    use_push(p, b)
    with pytest.raises(ServiceError, match="bad channel"):
        b.dm.set_channel({"kind": "apns", "token": "ab" * 32})  # (not configured on this push service)
    b.dm.set_channel({"kind": "fcm", "token": "phone-1"})
    assert b.dm.watch() == 1  # (the new token, to the inbox)
    a.dm.send(b.iid, note("to the phone"))
    assert sent == [{"kind": "fcm", "token": "phone-1"}] and not b.dm.wait(0)
    b.dm.set_channel(None)  # (the mailbox again)
    assert b.dm.watch() == 1
    world.clock.t += WAKE_EVERY_MS
    a.dm.send(b.iid, note("to the mailbox"))
    assert b.dm.wait(0) and len(sent) == 1
