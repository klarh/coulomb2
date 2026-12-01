"""MLS groups (design C.B.9), the pure layer: TreeKEM commits with adds and
removes from any member, Welcomes, the key schedule's agreement, application
messages, and what a removed member or a tampered commit gets."""

import os
import random

import pytest

from coulomb import hpke, mls
from coulomb.crypto import SigningKey


class Device:
    def __init__(self, iid: bytes):
        self.iid, self.key, self.wid = iid, SigningKey.generate(), os.urandom(16)
        self.kp = hpke.xwing_generate()
        self.st = None

    def package(self) -> dict:
        dk = self.key.sign_struct("devkeys", {"wid": self.wid, "kp": hpke.xwing_public(self.kp)})
        return {"iid": self.iid, "device": self.key.public, "devkeys": dk}

    def kps(self):
        pub = hpke.xwing_public(self.kp)
        return {mls.kp_id(pub): (self.kp, pub)}


def founder():
    d = Device(b"I" * 16)
    leaf = {"pub": hpke.xwing_public(d.kp), "sig": d.key.public, "iid": d.iid, "wid": d.wid}
    d.st = mls.create(b"G" * 16, leaf, d.kp)
    return d


def apply(devs, by, msg):
    """Every member but the committer processes the commit (the sequencer's order)."""
    for d in devs:
        if d is not by and d.st is not None and not d.st.get("removed"):
            d.st = mls.process(d.st, msg)


def agree(devs):
    live = [d for d in devs if d.st and not d.st.get("removed")]
    assert len({(d.st["epoch"], d.st["auth"]) for d in live}) == 1
    return live


def test_group_lifecycle():
    a = founder()
    devs = [a]
    # a adds three devices at once
    news = [Device(os.urandom(16)) for _ in range(3)]
    a.st, msg, welcome = mls.commit(a.st, a.key, adds=[d.package() for d in news])
    for d in news:
        d.st = mls.join(welcome, d.kps())
    devs += news
    agree(devs)
    assert len(mls.members(a.st)) == 4
    # every member commits in turn, adding more: each Welcome works, all agree on every epoch
    rnd = random.Random(3)
    for _ in range(6):
        by = rnd.choice(devs)
        n = Device(os.urandom(16))
        by.st, msg, welcome = mls.commit(by.st, by.key, adds=[n.package()])
        apply(devs, by, msg)
        n.st = mls.join(welcome, n.kps())
        devs.append(n)
        agree(devs)
    assert len(mls.members(a.st)) == 10 and len(a.st["nodes"]) == 31  # 16 leaves
    # messages from anyone open for everyone else, in any order
    sender = devs[4]
    msgs = []
    for i in range(5):
        sender.st, m = mls.encrypt(sender.st, sender.key, b"m%d" % i, b"aad")
        msgs.append(m)
    for d in devs:
        if d is sender:
            assert mls.decrypt(d.st, msgs[0], b"aad") is None  # our own
            continue
        got = []
        for m in rnd.sample(msgs, len(msgs)):
            d.st, leaf, pt = mls.decrypt(d.st, m, b"aad")
            assert leaf == sender.st["me"]
            got.append(pt)
        assert sorted(got) == [b"m%d" % i for i in range(5)]
        assert mls.decrypt(d.st, msgs[0], b"aad") is None  # read once
    sender.st, m = mls.encrypt(sender.st, sender.key, b"fresh")
    with pytest.raises(mls.MLSError):
        mls.decrypt(devs[1].st, {**m, "ct": m["ct"][:-1] + bytes([m["ct"][-1] ^ 1])})
    assert mls.decrypt(devs[1].st, m)[2] == b"fresh"  # the failed try changed nothing
    # remove two: they can't follow the next epoch; the rest agree on a new one
    gone = [devs[2], devs[7]]
    by = devs[5]
    old_auth = by.st["auth"]
    by.st, msg, _ = mls.commit(by.st, by.key, removes=[g.st["me"] for g in gone])
    apply(devs, by, msg)
    assert all(g.st["removed"] for g in gone)
    live = agree(devs)
    assert len(live) == 8 and by.st["auth"] != old_auth
    by.st, m = mls.encrypt(by.st, by.key, b"after")
    assert mls.decrypt(gone[0].st, m) is None  # an epoch it never got
    # the next commit, by someone else, heals and keeps working
    live[0].st, msg, _ = mls.commit(live[0].st, live[0].key)
    apply(live, live[0], msg)
    agree(live)


def test_bad_commits_are_skipped_by_everyone():
    a = founder()
    b, c = Device(b"B" * 16), Device(b"C" * 16)
    a.st, _, w = mls.commit(a.st, a.key, adds=[b.package(), c.package()])
    b.st, c.st = mls.join(w, b.kps()), mls.join(w, c.kps())
    st0 = b.st
    _, msg, _ = mls.commit(a.st, a.key)
    with pytest.raises(mls.MLSError):
        mls.process(b.st, {**msg, "ct": msg["ct"][:-1] + bytes([msg["ct"][-1] ^ 1])})
    with pytest.raises(mls.MLSError):
        mls.process(b.st, {**msg, "epoch": 0})
    assert b.st == st0  # nothing changed
    # a commit signed by someone outside the group
    outsider = SigningKey.generate()
    with pytest.raises(mls.MLSError):
        _, forged, _ = mls.commit(a.st, outsider)
        mls.process(b.st, forged)
    # a key package that doesn't verify
    bad = Device(b"D" * 16).package()
    bad["devkeys"] = {**bad["devkeys"], "wid": os.urandom(16)}
    with pytest.raises(mls.MLSError):
        mls.commit(a.st, a.key, adds=[bad])
    # a Welcome for someone else
    assert mls.join(w, Device(b"E" * 16).kps()) is None


def test_tags_change_each_epoch():
    a = founder()
    b = Device(b"B" * 16)
    t0 = mls.tag(a.st, 0, 100)
    a.st, _, w = mls.commit(a.st, a.key, adds=[b.package()])
    b.st = mls.join(w, b.kps())
    assert mls.tag(a.st, 1, 100) == mls.tag(b.st, 1, 100) != t0
    assert mls.tag(b.st, 0, 100) is None  # b never held epoch 0
    assert mls.tag(a.st, 1, 101) != mls.tag(a.st, 1, 100)


def test_leaving_is_a_proposal_the_next_commit_carries_out():
    from coulomb import chacha
    from coulomb.codec import encode

    a = founder()
    b1, b2, c = Device(b"B" * 16), Device(b"B" * 16), Device(b"C" * 16)
    a.st, _, w = mls.commit(a.st, a.key, adds=[b1.package(), b2.package(), c.package()])
    for d in (b1, b2, c):
        d.st = mls.join(w, d.kps())
    devs = [a, b1, b2, c]
    prop = mls.propose_leave(b1.st, b1.key)  # b leaves, with both its devices
    for d in devs:
        d.st = mls.process(d.st, prop)
    assert mls.leaving(a.st) == sorted([b1.st["me"], b2.st["me"]]) and a.st["epoch"] == 1
    c.st, msg, _ = mls.commit(c.st, c.key)  # any commit carries it out
    apply(devs, c, msg)
    assert b1.st["removed"] and b2.st["removed"] and mls.leaving(a.st) == []
    agree(devs)
    # a member may propose only its own identity's leaving
    st = a.st
    content = {"gid": st["gid"], "epoch": st["epoch"], "sender": st["me"], "propose": {"leave": [c.st["me"]]}}
    framed = {"content": content, "sig": a.key.sign("mls-commit", content)}
    n12 = bytes(12)
    bad = {"epoch": st["epoch"], "nonce": n12,
           "ct": chacha.seal(st["hs"], n12, encode({"framed": framed}), st["gid"] + st["epoch"].to_bytes(4, "big"))}
    with pytest.raises(mls.MLSError, match="own identity"):
        mls.process(c.st, bad)
