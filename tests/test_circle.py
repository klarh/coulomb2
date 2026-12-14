"""Circles (design C.C): sealed audiences with admins, without a live service."""

import pytest

from coulomb import circle
from coulomb.circle import CircleError

from .test_dm import friends, published


def sync(world, names, repos):
    for n in names:
        world.build_publish(repos[n], n)
    for _ in range(2):  # (a step can lead to another: an admin acting on a leave)
        for r in repos.values():
            r.sync(world.fetcher)
            r.circles.refresh()
        for n, r in repos.items():
            world.build_publish(r, n)


def texts(repo, cid):
    return [x["inner"]["text"] for x in repo.circles.records(cid, "note")]


def note(text):
    return {"type": "note", "text": text}


@pytest.fixture
def fam(world):
    r = friends(world, "alice", "bob", "carol", "dave")
    return r


def test_members_read_outsiders_dont(world, fam):
    a, b, c, d = fam["alice"], fam["bob"], fam["carol"], fam["dave"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    a.circles.seal(cid, note("dinner at six"))
    sync(world, ["alice"], fam)
    assert b.circles.roster(cid)["members"] == sorted([a.iid, b.iid, c.iid])
    assert b.circles.roster(cid)["admins"] == [a.iid] and not b.circles.roster(cid)["me_admin"]
    b.circles.seal(cid, note("bringing pie"))
    sync(world, ["bob"], fam)
    for r in (a, b, c):
        assert texts(r, cid) == ["dinner at six", "bringing pie"]
    assert d.circles.list() == []  # dave reads everyone's repos, and finds nothing
    for n in ("alice", "bob"):
        blob = published(world, n)
        assert b"dinner at six" not in blob and b"bringing pie" not in blob and b"family" not in blob
    with pytest.raises(CircleError):
        b.circles.add(cid, [d.iid])  # members aren't admins


def test_removed_members_lose_new_posts(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    a.circles.seal(cid, note("before"))
    sync(world, ["alice"], fam)
    a.circles.remove(cid, [c.iid])
    a.circles.seal(cid, note("after"))
    sync(world, ["alice"], fam)
    assert texts(b, cid) == ["before", "after"]
    assert c.circles.roster(cid)["status"] == "removed" and texts(c, cid) == ["before"]
    assert c.iid not in b.circles.roster(cid)["members"]
    # carol still holds the old key: what she seals under it isn't read as new
    c.circles.st["circles"][cid.hex()]["status"] = "in"
    world.clock.t += 2 * circle.LATE_MS
    c.circles.seal(cid, note("sneaky"))
    sync(world, ["carol"], fam)
    assert "sneaky" not in texts(b, cid)


def test_history_for_newcomers(world, fam):
    a, b, c, d = fam["alice"], fam["bob"], fam["carol"], fam["dave"]
    cid = a.circles.create("family")
    a.circles.seal(cid, note("old news"))
    a.circles.add(cid, [b.iid])
    a.circles.add(cid, [c.iid], history=False)
    a.circles.seal(cid, note("new news"))
    sync(world, ["alice"], fam)
    assert texts(b, cid) == ["old news", "new news"]
    assert texts(c, cid) == ["new news"]
    a.circles.add(cid, [d.iid], admin=True)
    sync(world, ["alice"], fam)
    assert d.circles.roster(cid)["me_admin"] and texts(d, cid) == ["old news", "new news"]


def test_concurrent_admin_changes_converge(world, fam):
    a, b, c, d = fam["alice"], fam["bob"], fam["carol"], fam["dave"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid], admin=True)
    sync(world, ["alice"], fam)
    a.circles.add(cid, [c.iid])  # at the same time
    b.circles.add(cid, [d.iid])
    sync(world, ["alice", "bob"], fam)
    sync(world, ["alice", "bob"], fam)
    want = sorted([a.iid, b.iid, c.iid, d.iid])
    for r in (a, b, c, d):
        assert r.circles.roster(cid)["members"] == want
        assert r.circles.roster(cid)["status"] == "in"
    heads = {r.circles.st["circles"][cid.hex()]["head"] for r in (a, b, c, d)}
    assert len(heads) == 1
    d.circles.seal(cid, note("hi all"))
    sync(world, ["dave"], fam)
    assert all(texts(r, cid) == ["hi all"] for r in (a, b, c))


def test_a_member_cant_change_the_roster(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    sync(world, ["alice"], fam)
    cb = b.circles.st["circles"][cid.hex()]
    roster = b.circles._roster(cb)
    forged = {**roster, "members": roster["members"] + [b.circles._entry(c.iid, False)]}
    b.circles._step(cb, forged, True, [], {})  # bob isn't an admin: a "change" step of his is invalid
    sync(world, ["bob"], fam)
    assert a.circles.roster(cid)["members"] == sorted([a.iid, b.iid])
    assert c.circles.list() == []
    # nor can he pass a change off as a key rotation
    b.circles._advance(cb, a.circles.st["circles"][cid.hex()]["head"], 1, a.circles._key(
        a.circles.st["circles"][cid.hex()]), None, roster, 0, None)
    b.circles._step(cb, forged, False, [], {})
    sync(world, ["bob"], fam)
    assert a.circles.roster(cid)["members"] == sorted([a.iid, b.iid])


def test_rotate_and_leave(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    sync(world, ["alice"], fam)
    b.circles.rotate(cid)  # any member may
    b.circles.seal(cid, note("fresh key"))
    sync(world, ["bob"], fam)
    assert texts(a, cid) == texts(c, cid) == ["fresh key"]
    assert {r.circles.roster(cid)["epoch"] for r in (a, b, c)} == {2}
    c.circles.leave(cid)
    assert c.circles.roster(cid)["status"] == "left"
    sync(world, ["carol"], fam)  # alice (the admin) removes her
    assert a.circles.roster(cid)["members"] == b.circles.roster(cid)["members"] == sorted([a.iid, b.iid])
    with pytest.raises(CircleError):
        a.circles.leave(cid)  # the last admin, with others still in


def test_edits_deletes_and_find(world, fam):
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    eid = a.circles.seal(cid, note("typo"))
    sync(world, ["alice"], fam)
    a.circles.edit(cid, eid, note("fixed"))
    sync(world, ["alice"], fam)
    assert texts(b, cid) == ["fixed"]
    assert b.circles.find(eid)[0] == cid and b.circles.find(eid)[1]["inner"]["text"] == "fixed"
    a.delete(eid)
    sync(world, ["alice"], fam)
    assert texts(b, cid) == [] and b.circles.find(eid) is None


def test_large_steps_split_their_wraps(world, fam, monkeypatch):
    monkeypatch.setattr(circle, "WRAPS_PER_RECORD", 3)
    a, b, c, d = fam["alice"], fam["bob"], fam["carol"], fam["dave"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid, d.iid])  # 4 members, 4 wraps: a step and a part
    a.circles.seal(cid, note("hello"))
    sync(world, ["alice"], fam)
    assert all(texts(r, cid) == ["hello"] for r in (b, c, d))


def test_other_devices_and_state_rebuild(world, fam):
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    a.circles.seal(cid, note("one"))
    sync(world, ["alice"], fam)
    # a device that lost its circle state rebuilds it from welcomes and steps
    b.circles._st = {"circles": {}, "welcomes": {}}
    b.circles.refresh()
    assert texts(b, cid) == ["one"]
    a.circles._st = None  # (reloaded from its file)
    assert a.circles.roster(cid)["members"] == sorted([a.iid, b.iid])


def test_a_new_box_key_brings_a_new_circle_key(world, fam):
    from .test_dm import rotate_box

    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    sync(world, ["alice"], fam)
    rotate_box(b)  # (as when a device is revoked)
    sync(world, ["bob"], fam)
    assert {r.circles.roster(cid)["epoch"] for r in (a, b, c)} == {2}
    b.circles.seal(cid, note("new key"))
    sync(world, ["bob"], fam)
    assert texts(a, cid) == texts(c, cid) == ["new key"]


def test_keys_change_on_schedule_and_tags_only_with_membership(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("chat", kind="chat")
    assert a.circles.roster(cid)["rotate"] == 0  # (C.G.4: off unless asked for)
    a.circles.set_rotation(cid, circle.DAY_MS)
    a.circles.add(cid, [b.iid, c.iid])
    a.circles.seal(cid, note("day one"))
    sync(world, ["alice"], fam)
    tags_before = {s.prefix for s in b.circles.of(a.iid)}
    world.clock.t += 2 * circle.DAY_MS  # due for everyone: whoever syncs first changes it
    sync(world, [], fam)
    sync(world, [], fam)
    epochs = {r.circles.roster(cid)["epoch"] for r in (a, b, c)}
    assert len(epochs) == 1 and epochs.pop() >= 2
    b.circles.seal(cid, note("day three"))
    sync(world, ["bob"], fam)
    assert texts(a, cid) == texts(c, cid) == ["day one", "day three"]
    assert tags_before <= {s.prefix for s in b.circles.of(a.iid)}
    content = lambda r: {s.prefix for s in r.circles.of(a.iid)}
    n = len(content(b))
    a.circles.set_rotation(cid, 0)  # an admin turns it off (a change: new tags)
    sync(world, ["alice"], fam)
    assert b.circles.roster(cid)["rotate"] == 0 and len(content(b)) > n
    world.clock.t += 30 * circle.DAY_MS
    e = b.circles.roster(cid)["epoch"]
    sync(world, [], fam)
    assert b.circles.roster(cid)["epoch"] == e


def test_wraps_are_named_and_old_unnamed_steps_still_open(world, fam, monkeypatch):
    import os
    import random

    from coulomb import hpke

    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    sync(world, ["alice"], fam)
    step = next(s for s in a.circles._scan(a.circles._c(cid), a.circles._c(cid)["keys"][a.circles._c(cid)["head"].hex()]["prev"])[0])
    assert sorted(w[2] for w in step.wraps) == sorted([a.iid, b.iid, c.iid])  # one each, by name: no padding

    def legacy(to, k, info):  # (as steps were made before C.G.4)
        ws = [list(hpke.seal(pub, k, info=info)) for _iid, pub, _n in to]
        ws += [[os.urandom(hpke.ENC_LEN), os.urandom(48)] for _ in range(8 - len(ws))]
        random.shuffle(ws)
        return ws

    monkeypatch.setattr(circle, "_wraps", legacy)
    a.circles.rotate(cid)
    a.circles.seal(cid, note("under an old-style step"))
    sync(world, ["alice"], fam)
    assert texts(b, cid) == texts(c, cid) == ["under an old-style step"]


def test_forgotten_keys_close_old_records(world, fam):
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family", forget=2 * circle.DAY_MS)
    a.circles.add(cid, [b.iid])
    a.circles.seal(cid, note("old"))
    sync(world, ["alice"], fam)
    assert b.circles.roster(cid)["forget"] == 2 * circle.DAY_MS and texts(b, cid) == ["old"]
    for _ in range(circle.WATCH + 1):  # (the last few epochs stay for forks)
        a.circles.rotate(cid)
    a.circles.add(cid, [c.iid])
    a.circles.seal(cid, note("new"))
    sync(world, ["alice"], fam)
    assert texts(b, cid) == texts(c, cid) == ["old", "new"]  # (within the window: kept)
    world.clock.t += 4 * circle.DAY_MS
    sync(world, [], fam)
    for r in (a, b, c):
        assert texts(r, cid) == ["new"]
    a.circles.set_forget(cid, 0)  # (an admin turns it off: keys kept from now on)
    sync(world, ["alice"], fam)
    assert b.circles.roster(cid)["forget"] == 0


def test_links_ride_inside_the_seal(world, fam):
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid])
    a.circles.seal(cid, {"type": "note", "text": "x", "links": [["room", cid]]})
    with pytest.raises(CircleError):
        a.circles.seal(cid, {"type": "note", "links": "room"})
    sync(world, ["alice"], fam)
    assert b.circles.records(cid, "note")[0]["inner"]["links"] == [["room", cid]]
    assert b"room" not in published(world, "alice").replace(b"rooms", b"")  # (nothing of them in the clear)
