"""MLS groups through the Messenger (design C.B.9): a sequencer orders the
commits; Welcomes go over the pairwise sessions (or, for our own devices
only, the box); messages are published under each epoch's exporter tag.
Upkeep happens in `Messenger.sync`: members' new devices join, revoked ones
are removed, leaving is carried out, fresh members replace their first leaf
key. Removal, concurrent commits, junk entries, a posting key that changes
with each epoch, and a sequencer that breaks its chain."""

import copy

import pytest

from chat.history import of as history
from coulomb import mls
from coulomb.crypto import SigningKey
from coulomb.dm import GROUP_GRACE_MS, DMError
from coulomb.repo import Repo
from coulomb.services import LocalNet, Sequencer
from coulomb.sync import ALL

from .test_dm import deliver, friends, note, published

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


def new_device(world, net, owner, name, label, *peers):
    """A device granted by `owner`, following `peers` [(repo, name)], with
    its device keys published (and `owner` caught up on them)."""
    d = Repo.join(world.tmp / "devices" / label, owner.iid, owner.envelope_bytes, label, clock=world.clock)
    owner.grant_device(d.device_request())
    world.publish(owner, name)
    d.refresh_identity(world.fetcher)
    d.pull(world.fetcher)
    d.dm.net = net
    for p, pname in peers:
        d.follow(p.iid, [world.url(pname)], [ALL], private=True)
    d.sync(world.fetcher)
    d.dm.ensure_devkeys()
    world.build_publish(d, name)
    owner.pull(world.fetcher)
    world.build_publish(owner, name)
    return d


def got(repo, *peers):
    return [x["inner"]["text"] for x in repo.dm.sync(list(peers)) if x["inner"]["type"] == "note"]


def members(repo):
    return len(repo.dm.mls_groups()[0]["members"]) if repo.dm.mls_groups() else 0


def leaves(repo, gid):
    return len(mls.members(repo.dm.st["mls"][gid]["state"]))


def test_mls_group_messages_and_removal(world):
    r, _net, seq = setup(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    gid = a.dm.create_mls_group([b.iid, c.iid], "trio")
    deliver(world, a, "alice", b, c)
    b.dm.sync([a.iid, c.iid])  # joins, then replaces its first leaf key (a commit)
    c.dm.sync([a.iid, b.iid])
    a.dm.sync([b.iid, c.iid])
    b.dm.sync([a.iid, c.iid])  # (carol's commit came after bob's sync)
    groups = [x.dm.mls_groups() for x in (a, b, c)]
    assert all(len(g) == 1 and g[0]["id"] == gid and g[0]["name"] == "trio" for g in groups)
    assert len({(g[0]["code"], g[0]["epoch"]) for g in groups}) == 1 and groups[0][0]["epoch"] == 3
    assert not any(x["inner"].get("welcome") for x in b.items.newest(10_000))  # no group secrets kept in history

    a.dm.send_mls(gid, note("hello, trio"))
    deliver(world, a, "alice", b, c)
    assert got(b, a.iid) == ["hello, trio"] and got(c, a.iid) == ["hello, trio"]
    b.dm.send_mls(gid, note("hi from bob"))
    deliver(world, b, "bob", a, c)
    assert got(a, b.iid) == ["hi from bob"] and got(c, b.iid) == ["hi from bob"]
    conv = history(c).messages(gid)
    assert [x["inner"]["text"] for x in conv if x["inner"]["type"] == "note"] == ["hello, trio", "hi from bob"]
    assert conv[0]["inner"]["type"] == "coulomb.mls-members@1" and c.iid in conv[0]["inner"]["added"]
    assert b"hello, trio" not in published(world, "alice") and gid.encode() not in published(world, "alice")
    raw = repr(seq.kv.data).encode()
    assert b"trio" not in raw and a.iid not in raw  # the sequencer sees ciphertext and a group id

    # bob removes carol: from the next epoch on she reads nothing, and can't post to the sequencer either
    before = copy.deepcopy(c.dm.st["mls"][gid])
    b.dm.mls_remove(gid, c.iid)
    a.dm.sync_mls(gid)
    assert c.dm.sync_mls(gid) == 1 and c.dm.mls_groups() == []
    with pytest.raises(DMError, match="signature"):
        c.dm._seq_call(before, "post", {"group": bytes.fromhex(gid), "after": 99, "data": b"spam"})
    a.dm.send_mls(gid, note("just us"))
    deliver(world, a, "alice", b, c)
    assert got(b, a.iid) == ["just us"] and got(c, a.iid) == []
    assert c.iid not in a.dm.mls_groups()[0]["members"]
    assert a.dm.mls_groups()[0]["code"] == b.dm.mls_groups()[0]["code"]


def test_concurrent_commits_junk_and_a_broken_sequencer(world):
    r, _net, seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    g = b.dm.st["mls"][gid]
    gid_b = bytes.fromhex(gid)
    # junk from a member: everyone skips it
    b.dm._seq_call(g, "post", {"group": gid_b, "after": g["head"], "data": b"junk"})
    # alice commits; bob, a step behind, commits too: his first try conflicts, he applies hers and retries
    a.dm.mls_update(gid)
    head = b.dm.st["mls"][gid]["head"]
    b.dm.mls_update(gid)
    assert b.dm.st["mls"][gid]["head"] == head + 3  # junk, alice's commit, his
    a.dm.sync_mls(gid)
    assert a.dm.mls_groups()[0]["code"] == b.dm.mls_groups()[0]["code"]
    assert a.dm.mls_groups()[0]["epoch"] == 3
    with pytest.raises(DMError, match="conflict"):
        b.dm._seq_call(g, "post", {"group": gid_b, "after": 0, "data": b"x"})
    # the sequencer can't rewrite history unnoticed
    a.dm.mls_update(gid)
    k, e = seq.entries(bytes.fromhex(gid))[-1]
    seq.kv.putc(seq.NS, k, {**e, "data": e["data"][:-1] + bytes([e["data"][-1] ^ 1])})
    with pytest.raises(DMError, match="isn't consistent"):
        b.dm.sync_mls(gid)
    assert any("hash chain" in f["what"] for f in b.dm.st["flags"])
    assert b.dm.sync([a.iid]) == [] and any("isn't consistent" in p for p in b.dm.problems)  # sync goes on


def test_devices_join_and_leave_groups_by_themselves(world):
    r, net, _seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    with pytest.raises(DMError, match="sequencer"):
        b.dm.create_mls_group([a.iid])  # bob lists no sequencer
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])

    # alice gets a phone: her laptop (her first device in the group) adds it at its next sync, through the box
    phone = new_device(world, net, a, "alice", "aphone", (b, "bob"))
    assert leaves(a, gid) == 2
    a.dm.sync([b.iid])
    assert leaves(a, gid) == 3
    world.build_publish(a, "alice")
    phone.pull(world.fetcher)
    phone.dm.sync([b.iid])
    assert phone.dm.mls_groups()[0]["id"] == gid
    b.sync(world.fetcher)
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])
    assert len({x.dm.mls_groups()[0]["code"] for x in (a, b, phone)}) == 1
    b.dm.send_mls(gid, note("to all three devices"))
    deliver(world, b, "bob", a, phone)
    assert got(a, b.iid) == got(phone, b.iid) == ["to all three devices"]

    # bob gets a tablet; alice isn't first for bob's devices, but is the group's first device: she adds it
    tablet = new_device(world, net, b, "bob", "btablet", (a, "alice"))
    a.sync(world.fetcher)
    a.dm.sync([b.iid])
    assert leaves(a, gid) == 4
    deliver(world, a, "alice", b, tablet)
    tablet.dm.sync([a.iid])
    assert tablet.dm.mls_groups()[0]["id"] == gid

    # a device of bob's that isn't first waits out the grace period before doing alice's upkeep
    laptop2 = new_device(world, net, a, "alice", "alaptop2", (b, "bob"))
    b.sync(world.fetcher)
    tablet.sync(world.fetcher)
    tablet.dm.sync([a.iid])
    assert leaves(tablet, gid) == 4
    world.clock.t += GROUP_GRACE_MS + 1
    tablet.dm.sync([a.iid])
    assert leaves(tablet, gid) == 5
    assert laptop2  # (it joins once it reads the welcome)

    # alice revokes her phone: her laptop removes it from the group at its next sync
    a.pull(world.fetcher)
    a.revoke_device(phone.keys["wid"])
    a.dm.sync([b.iid])
    assert leaves(a, gid) == 4
    assert phone.keys["wid"] not in {x["wid"] for x in mls.members(a.dm.st["mls"][gid]["state"])}

    # bob leaves (with every device of his): his devices stop at once, alice carries it out
    b.dm.mls_leave(gid)
    assert b.dm.mls_groups() == []
    tablet.dm.sync([a.iid])
    assert tablet.dm.mls_groups() == []
    a.dm.sync([b.iid])
    assert a.dm.mls_groups()[0]["members"] == [a.iid] and leaves(a, gid) == 2
    a.dm.send_mls(gid, note("after bob left"))
    deliver(world, a, "alice", b)
    assert got(b, a.iid) == []
