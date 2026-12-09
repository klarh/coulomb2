"""The sequencer relay (design C.L.1, layer 3): group messages through the
group's sequencer, read without fetching every member's site; published too
by default (an archive, and the fallback), deduplicated on reading."""

from chat.history import of as history
from coulomb.box import SEALED
from coulomb.ids import prefix_range
from coulomb.index import time_prefix
from coulomb.services import Sequencer

from .test_dm import deliver, note
from .test_mls_groups import setup


def sealed(repo):
    return len(repo.store.range("time", *prefix_range(time_prefix(SEALED)), owner=repo.iid))


def texts(repo, gid):
    return [x["inner"]["text"] for x in history(repo).messages(gid) if x["inner"]["type"] == "note"]


def group(world, *names):
    r, net, seq = setup(world, *names)
    first, *rest = (r[n] for n in names)
    gid = first.dm.create_mls_group([x.iid for x in rest], "relayed")
    deliver(world, first, names[0], *rest)
    for x in rest:
        x.dm.sync([first.iid])
    first.dm.sync([x.iid for x in rest])
    return r, net, seq, gid


def test_relayed_without_publishing(world):
    r, _net, seq, gid = group(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.set_group_archive(False)
    before = sealed(a)
    a.dm.send_mls(gid, note("straight through"))
    assert sealed(a) == before  # nothing published: no archive, no public tag
    got = b.dm.sync([a.iid])  # bob reads it without fetching alice's site
    assert [(x["inner"]["text"], x["via"], x["from"]) for x in got] == [("straight through", "relay", a.iid)]
    raw = repr(seq.kv.data).encode()
    assert a.iid not in raw and b.iid not in raw and b"straight through" not in raw  # never who, never what
    assert a.items.last()["via"] == "relay"


def test_relayed_and_archived_read_once(world):
    r, _net, _seq, gid = group(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.send_mls(gid, note("both ways"))  # the default: relayed and published
    assert [x["inner"]["text"] for x in b.dm.sync([a.iid])] == ["both ways"]
    deliver(world, a, "alice", b)
    assert b.dm.sync([a.iid]) == [] and texts(b, gid) == ["both ways"]  # the published copy: skipped


def test_without_a_relay_it_publishes(world, monkeypatch):
    monkeypatch.setattr(Sequencer, "ops", {k: v for k, v in Sequencer.ops.items() if k not in ("relay", "relayed")})
    r, _net, _seq, gid = group(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.set_group_archive(False)  # (no relay: it's published anyway)
    a.dm.send_mls(gid, note("the old way"))
    assert a.dm.st["mls"][gid]["relay"] is False and a.items.last()["via"] == "published"
    deliver(world, a, "alice", b)
    assert [x["inner"]["text"] for x in b.dm.sync([a.iid])] == ["the old way"]


def test_a_message_from_an_epoch_not_yet_applied_waits(world):
    r, _net, _seq, gid = group(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.mls_update(gid)  # a new epoch bob hasn't applied
    a.dm.send_mls(gid, note("in the new epoch"))
    g = b.dm.st["mls"][gid]
    assert b.dm._receive_relay(gid, g) == [] and g.get("relay_after", "") == ""  # not skipped: kept for later
    assert [x["inner"]["text"] for x in b.dm.sync([a.iid])] == ["in the new epoch"]


def test_removed_members_read_and_post_nothing(world):
    r, _net, _seq, gid = group(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    for x in (b, c):
        x.dm.sync([a.iid, b.iid, c.iid])
    a.dm.mls_remove(gid, c.iid)
    old = dict(c.dm.st["mls"][gid])
    c.dm.sync([a.iid, b.iid])
    assert c.dm.mls_groups() == []
    a.dm.send_mls(gid, note("after carol"))
    assert "after carol" in [x["inner"].get("text") for x in b.dm.sync([a.iid, c.iid])]
    assert c.dm.sync([a.iid, b.iid]) == []
    # her old posting key no longer posts
    assert not c.dm._relay({**old, "relay": True}, {"tag": b"x", "seal": {}, "nonce": b"y"})
