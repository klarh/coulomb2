"""MLS groups through the Messenger (design C.B.9): a sequencer orders the
commits; Welcomes go over the pairwise sessions (and reach our own other
devices); messages are published under each epoch's exporter tag; removal,
concurrent commits, junk entries and a sequencer that breaks its chain."""

import pytest

from coulomb.crypto import SigningKey
from coulomb.dm import DMError
from coulomb.services import LocalNet, Sequencer, call
from coulomb.sync import ALL

from .test_dm import deliver, friends, note, published
from .test_multidevice import join

SEQ = "https://seq.example/"


def setup(world, *names):
    r = friends(world, *names)
    net = LocalNet()
    seq = Sequencer(SigningKey.generate(), clock=world.clock)
    net.services[SEQ] = seq
    for x in r.values():
        x.dm.net = net
    a = r[names[0]]
    a.set_services([{"kind": "sequencer", "url": SEQ, "key": seq.key.public}])
    world.build_publish(a, names[0])
    return r, net, seq


def got(repo, *peers):
    return [x["inner"]["text"] for x in repo.dm.receive(list(peers)) if x["inner"]["type"] == "note"]


def test_mls_group_messages_and_removal(world):
    r, _net, seq = setup(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    gid = a.dm.create_mls_group([b.iid, c.iid], "trio")
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid])
    c.dm.receive([a.iid])
    groups = [x.dm.mls_groups() for x in (a, b, c)]
    assert all(len(g) == 1 and g[0]["id"] == gid and g[0]["name"] == "trio" for g in groups)
    assert len({g[0]["code"] for g in groups}) == 1  # the same epoch authenticator
    assert not any(x["inner"].get("welcome") for x in b.dm.st["history"])  # no group secrets kept in history

    a.dm.send_mls(gid, note("hello, trio"))
    deliver(world, a, "alice", b, c)
    assert got(b, a.iid) == ["hello, trio"] and got(c, a.iid) == ["hello, trio"]
    b.dm.send_mls(gid, note("hi from bob"))
    deliver(world, b, "bob", a, c)
    assert got(a, b.iid) == ["hi from bob"] and got(c, b.iid) == ["hi from bob"]
    assert [x["inner"]["text"] for x in c.dm.conversation(gid)] == ["hello, trio", "hi from bob"]
    assert b"hello, trio" not in published(world, "alice") and gid.encode() not in published(world, "alice")
    raw = repr(seq.state).encode()
    assert b"trio" not in raw and a.iid not in raw  # the sequencer sees ciphertext and a group id

    # bob removes carol: from the next epoch on she reads nothing, and isn't listening for the new tags
    b.dm.mls_remove(gid, c.iid)
    a.dm.sync_mls(gid)
    assert c.dm.sync_mls(gid) == 1 and c.dm.mls_groups() == []
    a.dm.send_mls(gid, note("just us"))
    deliver(world, a, "alice", b, c)
    assert got(b, a.iid) == ["just us"] and got(c, a.iid) == []
    assert c.iid not in a.dm.mls_groups()[0]["members"]
    assert a.dm.mls_groups()[0]["code"] == b.dm.mls_groups()[0]["code"]


def test_concurrent_commits_junk_and_a_broken_sequencer(world):
    r, net, seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    g = b.dm.st["mls"][gid]
    gid_b = bytes.fromhex(gid)
    # junk from someone holding the posting key (a removed member, say): everyone skips it
    call(net, g["seq"], "post", {"group": gid_b, "after": g["head"], "data": b"junk"},
         (SigningKey(g["post"]), world.clock()))
    # alice commits; bob, a step behind, commits too: his first try conflicts, he applies hers and retries
    a.dm.mls_update(gid)
    head = b.dm.st["mls"][gid]["head"]
    b.dm.mls_update(gid)
    assert b.dm.st["mls"][gid]["head"] == head + 3  # junk, alice's commit, his
    a.dm.sync_mls(gid)
    assert a.dm.mls_groups()[0]["code"] == b.dm.mls_groups()[0]["code"]
    assert a.dm.mls_groups()[0]["epoch"] == 3
    # the sequencer can't refuse a stale commit silently, nor rewrite history unnoticed
    with pytest.raises(DMError, match="conflict"):
        b.dm._seq_call(g, "post", {"group": gid_b, "after": 0, "data": b"x"})
    a.dm.mls_update(gid)
    e = seq.state["groups"][gid]["entries"][-1]
    e["data"] = e["data"][:-1] + bytes([e["data"][-1] ^ 1])
    with pytest.raises(DMError, match="isn't consistent"):
        b.dm.sync_mls(gid)
    assert any("hash chain" in f["what"] for f in b.dm.st["flags"])


def test_own_other_devices_join_and_need_a_sequencer(world):
    r, net, _seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    with pytest.raises(DMError, match="sequencer"):
        b.dm.create_mls_group([a.iid])  # bob lists no sequencer
    phone = join(world, a, "phone")
    phone.pull(world.fetcher)
    phone.dm.net = net
    phone.follow(b.iid, [world.url("bob")], [ALL])
    phone.sync(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    phone.pull(world.fetcher)
    phone.dm.receive([b.iid])
    b.dm.receive([a.iid])
    assert len(a.dm.mls_groups()[0]["members"]) == 2 and phone.dm.mls_groups()[0]["id"] == gid
    b.dm.send_mls(gid, note("to all three devices"))
    deliver(world, b, "bob", a, phone)
    assert got(a, b.iid) == got(phone, b.iid) == ["to all three devices"]
    phone.dm.send_mls(gid, note("from the phone"))
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    world.build_publish(a, "alice")
    b.sync(world.fetcher)
    assert got(b, a.iid) == ["from the phone"]
    assert got(a, b.iid) == ["from the phone"]  # our own other device's message, read from our repo
