"""Messaging that recovers from what goes wrong in daily use: nothing is
dropped silently (a message that can't be opened is shown as such and asked
for again), a device that was offline across many group commits reads every
epoch's messages, a device restored from an old backup notices it can't follow
its group and is added again, a Welcome that couldn't be opened is answered by
adding the device again, resets that cross recover both sides, and a device
away a long time looks back to its last sync."""

import copy

from chat.history import of as history
from coulomb import mls
from coulomb.dm import MLS_REJOIN, REJOIN_GRACE_MS, RESET, UNOPENED, WEEK_MS

from .test_dm import deliver, friends, note
from .test_mls_groups import got, setup


def kinds(repo, conv):
    return [x["inner"]["type"] for x in history(repo).messages(conv)]


def talk(world, a, b):
    """A message each way, so both sessions are answered (a message on a session never
    answered carries what starts it, and opens even on a device that lost its sessions)."""
    a.dm.send(b.iid, note("one"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    b.dm.send(a.iid, note("two"))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])


def test_offline_across_many_commits_reads_every_epoch(world):
    r, _net, _seq = setup(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    gid = a.dm.create_mls_group([b.iid, c.iid], "trio")
    deliver(world, a, "alice", b, c)
    for x, others in ((b, [a.iid, c.iid]), (c, [a.iid, b.iid]), (a, [b.iid, c.iid]), (b, [a.iid, c.iid])):
        x.dm.sync(others)
    for g in (a, b, c):
        g.dm.st["mls"][gid]["relay"] = False  # only what's published: the relay keeps a week at most
    start = c.dm.mls_groups()[0]["epoch"]

    # carol is offline while alice and bob post, with a commit between each message
    sent = []
    for i in range(2 * mls.KEEP_EPOCHS):
        a.dm.send_mls(gid, note(f"m{i}"))
        sent.append(f"m{i}")
        a.dm.mls_update(gid)
    world.build_publish(a, "alice")
    assert a.dm.mls_groups()[0]["epoch"] - start > mls.KEEP_EPOCHS

    # back online: she catches up commit by commit and reads each epoch's messages before forgetting it
    seen = []
    for _ in range(3):
        c.sync(world.fetcher)
        seen += got(c, a.iid, b.iid)
    assert seen == sent
    assert c.dm.unopened() == []
    assert len(c.dm.st["mls"][gid]["state"]["epochs"]) <= mls.KEEP_EPOCHS  # pruned once read through


def test_a_device_restored_from_an_old_state_is_added_again(world):
    r, _net, _seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])
    a.dm.send_mls(gid, note("before"))
    deliver(world, a, "alice", b)
    assert got(b, a.iid) == ["before"]

    # bob's device keeps a copy of its state, commits a new leaf key, then is restored from the copy
    old = copy.deepcopy(b.dm.st["mls"][gid])
    b.dm.mls_update(gid)
    a.dm.sync_mls(gid)
    a.dm.mls_update(gid)  # a later epoch, built on bob's commit
    b.dm.st["mls"][gid] = old
    a.dm.send_mls(gid, note("while stuck"))
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    assert b.dm.st["mls"][gid].get("stuck")  # it can't apply its own commit, and the group moved on
    assert b.dm.health(gid)["state"] == "stuck"

    # its request reaches alice's device, which removes and adds it again; the new Welcome replaces the state
    deliver(world, b, "bob", a)
    a.dm.sync([b.iid])
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    assert not b.dm.st["mls"][gid].get("stuck")
    a.dm.sync_mls(gid)  # (bob's device replaced its first leaf key)
    assert a.dm.mls_groups()[0]["code"] == b.dm.mls_groups()[0]["code"]
    # what alice sent while bob was stuck is sent again, and kept as the original
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    texts = [x["inner"]["text"] for x in history(b).messages(gid) if x["inner"]["type"] == "note"]
    assert texts == ["before", "while stuck"]
    a.dm.send_mls(gid, note("after"))
    deliver(world, a, "alice", b)
    assert got(b, a.iid) == ["after"]
    assert b.dm.health(gid)["state"] == "ok"
    e = a.dm.mls_groups()[0]["epoch"]
    for _ in range(2):  # settled: not added again
        world.clock.t += REJOIN_GRACE_MS + 1
        a.dm.sync([b.iid])
        b.dm.sync([a.iid])
    assert a.dm.mls_groups()[0]["epoch"] == e


def test_a_welcome_that_couldnt_be_opened(world):
    r, _net, _seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    talk(world, a, b)
    b.dm.st["sessions"] = {}  # bob's device lost its sessions: the Welcome won't open
    gid = a.dm.create_mls_group([b.iid])
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    assert b.dm.mls_groups() == []
    assert UNOPENED in kinds(b, a.iid)  # shown, and named in the reset bob's device sends
    deliver(world, b, "bob", a)
    a.dm.sync([b.iid])  # alice's device adds bob's again
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    assert [g["id"] for g in b.dm.mls_groups()] == [gid]
    assert b.dm.unopened() == [] and UNOPENED not in kinds(b, a.iid)  # (a stand-in took its place)
    assert not any("welcome" in f["what"] for f in b.dm.st.get("flags", []))
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])
    a.dm.send_mls(gid, note("hello"))
    deliver(world, a, "alice", b)
    assert got(b, a.iid) == ["hello"]


def test_resets_that_cross(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    talk(world, a, b)

    # each sends, then both lose their sessions before reading: both reset, the resets cross
    a.dm.send(b.iid, note("from alice"))
    b.dm.send(a.iid, note("from bob"))
    a.dm.st["sessions"], b.dm.st["sessions"] = {}, {}
    world.build_publish(a, "alice")
    world.build_publish(b, "bob")
    for _ in range(4):
        a.sync(world.fetcher)
        b.sync(world.fetcher)
        a.dm.receive([b.iid])
        b.dm.receive([a.iid])
        world.build_publish(a, "alice")
        world.build_publish(b, "bob")
    ta = [x["inner"].get("text") for x in history(a).messages(b.iid) if x["inner"]["type"] == "note"]
    tb = [x["inner"].get("text") for x in history(b).messages(a.iid) if x["inner"]["type"] == "note"]
    assert sorted(ta) == sorted(tb) == ["from alice", "from bob", "one", "two"]
    assert a.dm.unopened() == b.dm.unopened() == []
    assert RESET in kinds(a, b.iid) and RESET in kinds(b, a.iid)
    a.dm.send(b.iid, note("fine now"))
    deliver(world, a, "alice", b)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["fine now"]


def test_giving_up_on_a_message(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    talk(world, a, b)
    b.dm.st["sessions"] = {}
    a.dm.send(b.iid, note("lost"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    [x] = b.dm.unopened(a.iid)
    assert b.dm.health(a.iid) == {"state": "waiting", "unopened": 1}
    b.dm.receive([a.iid])  # tried again: still not opened, still shown once
    assert kinds(b, a.iid).count(UNOPENED) == 1
    assert b.dm.dismiss_unopened(x["id"])
    assert UNOPENED not in kinds(b, a.iid) and b.dm.unopened() == []
    b.dm.receive([a.iid])
    assert UNOPENED not in kinds(b, a.iid)  # not tried again
    assert b.dm.health(a.iid)["state"] == "ok"


def test_a_device_away_for_weeks_looks_back_to_its_last_sync(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.send(b.iid, note("one"))
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    world.clock.t += WEEK_MS
    a.dm.send(b.iid, note("a week later"))  # bob is away from now on
    world.build_publish(a, "alice")
    world.clock.t += 8 * WEEK_MS
    assert b.dm._weeks() >= 9
    b.sync(world.fetcher)
    assert [x["inner"]["text"] for x in b.dm.sync([a.iid]) if x["inner"]["type"] == "note"] == ["a week later"]
    assert b.dm.st.get("away")
    assert b.dm._weeks() == 4  # (back to the usual look-back once caught up)


def test_one_re_add_for_a_stuck_device_in_a_bigger_group(world):
    r, _net, _seq = setup(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    gid = a.dm.create_mls_group([b.iid, c.iid])
    deliver(world, a, "alice", b, c)
    for x, others in ((b, [a.iid, c.iid]), (c, [a.iid, b.iid]), (a, [b.iid, c.iid]), (b, [a.iid, c.iid])):
        x.dm.sync(others)
    old = copy.deepcopy(b.dm.st["mls"][gid])
    b.dm.mls_update(gid)
    a.dm.sync_mls(gid)
    a.dm.mls_update(gid)
    b.dm.st["mls"][gid] = old
    b.dm.sync([a.iid, c.iid])
    assert b.dm.health(gid)["state"] == "stuck"
    world.build_publish(b, "bob")
    a.sync(world.fetcher)
    c.sync(world.fetcher)
    a.dm.sync([b.iid, c.iid])  # the group's first device re-adds bob's at once
    after = a.dm.mls_groups()[0]["epoch"]
    c.dm.sync([a.iid, b.iid])
    assert any(x["inner"]["type"] == MLS_REJOIN for x in c.items.newest(50))  # (she has the request too)
    world.clock.t += 2 * 60 * 60 * 1000  # past carol's grace: she sees it was done, and doesn't repeat it
    c.dm.sync([a.iid, b.iid])
    a.dm.sync([b.iid, c.iid])
    assert a.dm.mls_groups()[0]["epoch"] == after
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid, c.iid])
    assert b.dm.health(gid)["state"] == "ok"
