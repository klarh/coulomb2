"""Live services (design C.B.9): the inbox (sealed sender, tokens, message
requests, unsend, deletion after every device fetched, fallback to the
static tier), one-time prekeys, witnesses; signed requests and answers."""

import pytest

from chat.history import of as history
from coulomb import layout
from coulomb.codec import encode
from coulomb.crypto import SigningKey
from coulomb.dm import DMError
from coulomb.identity import IdentityError, make_authority
from coulomb.repo import Repo
from coulomb.services import (
    Inbox,
    LocalNet,
    Prekeys,
    ServiceError,
    Witness,
    call,
    signed,
    witnessed,
)
from coulomb.sync import ALL

from .test_dm import friends, note, texts

INBOX, PREKEYS = "https://inbox.bob.example/", "https://prekeys.bob.example/"


def with_services(world, repo, name, net, inbox=True, prekeys=False):
    svcs = []
    if inbox:
        s = Inbox(SigningKey.generate(), world.fetcher, clock=world.clock, tenants=[(repo.iid, [world.url(name)])])
        net.services[INBOX] = s
        svcs.append({"kind": "inbox", "url": INBOX, "key": s.key.public})
    if prekeys:
        p = Prekeys(SigningKey.generate(), world.fetcher, clock=world.clock, tenants=[(repo.iid, [world.url(name)])])
        net.services[PREKEYS] = p
        svcs.append({"kind": "prekeys", "url": PREKEYS, "key": p.key.public})
    repo.set_services(svcs)
    world.build_publish(repo, name)
    return net.services.get(INBOX), net.services.get(PREKEYS)


def setup(world, *names, **kw):
    r = friends(world, *names)
    net = LocalNet()
    for x in r.values():
        x.dm.net = net
    inbox, prekeys = with_services(world, r["bob"], "bob", net, **kw)
    for n, x in r.items():
        if n != "bob":
            x.sync(world.fetcher)
    return r, net, inbox, prekeys


def sealed_count(repo):
    from coulomb.box import SEALED
    from coulomb.ids import prefix_range
    from coulomb.index import time_prefix

    return len(repo.store.range("time", *prefix_range(time_prefix(SEALED)), owner=repo.iid))


def test_inbox_delivery_without_publishing(world):
    r, _net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    before = sealed_count(a)
    mid = a.dm.send(b.iid, note("off the record"))
    assert sealed_count(a) == before  # nothing published: no archive, no public tag
    assert a.items.last()["via"] == "inbox"
    item = next(iter(inbox.items(b.iid).values()))
    assert a.iid not in item["data"] and b"off the record" not in item["data"]  # sealed sender
    assert item["request"]  # no token yet: alice is a stranger to bob's inbox

    got = b.dm.receive([a.iid])
    assert [x["inner"]["text"] for x in got] == ["off the record"] and got[0]["id"] == mid
    assert inbox.items(b.iid) == {}  # every device of bob's fetched it: deleted

    # bob replies (alice has no inbox: published); it carries a token for bob's inbox
    b.dm.send(a.iid, note("noted"))
    world.build_publish(b, "bob")
    a.sync(world.fetcher)
    a.dm.receive([b.iid])
    assert b.iid.hex() in a.dm.st["tokens_in"]
    a.dm.send(b.iid, note("with a token"))
    assert not next(iter(inbox.items(b.iid).values()))["request"]
    b.dm.receive([a.iid])
    assert texts(b, a.iid) == texts(a, b.iid) == ["off the record", "noted", "with a token"]


def test_inbox_waits_for_every_device_then_deletes(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    phone = Repo.join(world.tmp / "devices" / "bphone", b.iid, b.envelope_bytes, "phone", clock=world.clock)
    b.grant_device(phone.device_request())
    world.publish(b, "bob")
    phone.refresh_identity(world.fetcher)
    phone.pull(world.fetcher)
    phone.dm.net = net
    phone.follow(a.iid, [world.url("alice")], [ALL], private=True)
    phone.sync(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "bob")
    b.pull(world.fetcher)
    world.build_publish(b, "bob")
    a.sync(world.fetcher)
    assert len(a.dm.devkeys(b.iid)) == 2
    a.dm.send(b.iid, note("for both"))
    b.dm.receive([a.iid])
    assert len(inbox.items(b.iid)) == 1  # the phone hasn't fetched it yet
    assert [x["inner"]["text"] for x in phone.dm.receive([a.iid])] == ["for both"]
    assert inbox.items(b.iid) == {}


def test_fallback_required_and_unsend(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    net.services[INBOX] = None  # unreachable
    a.dm.send(b.iid, note("published instead"))
    a.dm.retry_outbox()  # (it waits for their inbox first: see tests/test_retry.py)
    world.clock.t += 10 * 60 * 1000
    assert a.dm.retry_outbox() == {"sent": 0, "published": 1, "waiting": 0}
    assert "unreachable" in a.items.last()["via"]
    world.build_publish(a, "alice")
    b.sync(world.fetcher)
    a.dm.set_delivery(b.iid, "required")
    held = a.dm.send(b.iid, note("must go live"))  # waits, never published
    assert a.dm.unsend(held) and a.dm.waiting() == []
    net.services[INBOX] = inbox
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["published instead"]
    mid = a.dm.send(b.iid, note("oops"))
    assert a.dm.unsend(mid) and inbox.items(b.iid) == {}
    assert b.dm.receive([a.iid]) == []
    with pytest.raises(DMError, match="no inbox"):
        b.dm.set_delivery(a.iid, "required")
        b.dm.send(a.iid, note("x"))


def test_message_requests_from_strangers(world):
    r, _net, inbox, _ = setup(world, "bob", "carol")
    b, c = r["bob"], r["carol"]
    b.store.db.execute("DELETE FROM subs")  # bob doesn't follow carol (carol follows bob)
    c.dm.send(b.iid, note("hello, we haven't met"))
    got = b.dm.receive([])
    assert [(x["inner"]["text"], x.get("request")) for x in got] == [("hello, we haven't met", True)]
    assert got[0]["conv"] == c.iid
    raw = repr(inbox.kv.data).encode()
    assert c.iid not in raw  # the inbox never learned who wrote


def test_one_time_prekeys(world):
    r, _net, _, prekeys = setup(world, "alice", "bob", "carol", inbox=False, prekeys=True)
    a, b, c = r["alice"], r["bob"], r["carol"]
    assert b.dm.replenish_prekeys() == 20 and len(b.dm.st["otk"]) == 20
    eid = a.dm.send(b.iid, note("first message, full forward secrecy"))
    world.build_publish(a, "alice")
    b.sync(world.fetcher)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["first message, full forward secrecy"]
    assert len(b.dm.st["otk"]) == 19 and len(prekeys.keys(b.iid, b.keys["wid"])) == 19
    assert a.get(eid)

    # a lying service hands the same key out again: the second session can't start, and bob is told
    k, v = prekeys.keys(b.iid, b.keys["wid"])[0]
    prekeys.kv.putc(prekeys.ns(b.iid), k + "~", v)  # a copy, handed out right after the original
    c.dm.send(b.iid, note("one"))
    world.build_publish(c, "carol")
    b.sync(world.fetcher)
    b.dm.receive([c.iid])
    c.dm.st["sessions"] = {}  # carol starts over: a fresh claim gets the duplicated key
    c.dm.send(b.iid, note("two"))
    world.build_publish(c, "carol")
    b.sync(world.fetcher)
    b.dm.receive([c.iid])
    assert any("used twice" in f["what"] for f in b.dm.st.get("flags", []))


def test_witnesses(world):
    alice = world.identity("alice")
    world.publish(alice, "alice")
    net = LocalNet()
    ws = []
    for i in range(3):
        w = Witness(SigningKey.generate(), world.fetcher, clock=world.clock)
        net.services[f"https://w{i}.example/"] = w
        ws.append({"url": f"https://w{i}.example/", "key": w.key.public})
    auth = alice.authority
    assert len(witnessed(net, ws, auth, world.url("alice"), 2)) == 3
    old = (world.tmp / "hosts" / "alice" / layout.IDENTITY).read_bytes()
    alice.set_locations([world.url("alice")])  # a new revision
    world.publish(alice, "alice")
    with pytest.raises(ServiceError, match="witnesses"):
        witnessed(net, ws, auth, world.url("alice"), 2)  # we hold a stale copy: they saw newer
    assert len(witnessed(net, ws, alice.authority, world.url("alice"), 3)) == 3
    (world.tmp / "hosts" / "alice" / layout.IDENTITY).write_bytes(old)  # the location rolls back
    with pytest.raises(ServiceError, match="0 of the 1"):
        witnessed(net, ws, alice.authority, world.url("alice"), 1)


def test_requests_and_answers_are_signed(world):
    r, net, inbox, _ = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    svc = b.authority.service("inbox")
    dev = SigningKey(b.keys["publisher"])
    body = encode(signed(dev, b.iid, b.keys["wid"], "fetch", {}, world.clock()))
    assert b"error" not in inbox.handle(body)[:12]
    assert b"replayed" in inbox.handle(body)
    other = SigningKey(a.keys["publisher"])
    assert b"signature" in inbox.handle(encode(signed(other, b.iid, b.keys["wid"], "fetch", {}, world.clock())))
    assert b"not an active device" in inbox.handle(encode(signed(other, b.iid, a.keys["wid"], "fetch", {},
                                                                  world.clock())))
    with pytest.raises(ServiceError, match="signed by the service"):
        call(net, {**svc, "key": SigningKey.generate().public}, "fetch", {}, (dev, b.iid, b.keys["wid"], world.clock()))
    with pytest.raises(IdentityError, match="bad service"):
        from coulomb.identity import verify_identity

        env = dict(b.store.envelope(b.iid))
        bad = make_authority(b.iid, 0, 99, b.authority.locations, b.authority.writers, b.authority.publishers,
                             b.authority.digest, world.clock(), SigningKey(b.keys["controller"]), box=b.authority.box,
                             services=[{"kind": "mailbox", "url": INBOX, "key": dev.public}])
        verify_identity({**env, "auth": bad}, b.iid)
