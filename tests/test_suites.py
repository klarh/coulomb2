"""Encryption suites (coulomb.suites): what's sealed with suite 1 opens
forever, a suite this code doesn't know fails clearly (and doesn't stop
anyone being verified), devices list their suites, and conversations keep
the suite they started with."""

from pathlib import Path

import pytest

from coulomb import box, circle, hpke, mls, ratchet, suites
from coulomb.codec import decode
from coulomb.vault import Vault

from .test_dm import deliver, friends, note

V = decode((Path(__file__).parent / "vectors" / "suite1.cbor").read_bytes())


def test_suite_1_recording_opens():
    """tests/vectors/suite1.cbor was sealed once (tests/vectors_suite1.py):
    if this fails, suite 1's code changed, and everything sealed with it
    would stop opening. Change a suite by adding one, never by editing it."""
    assert V["suite"] == 1
    h = V["hpke"]
    assert hpke.open(h["sk"], h["enc"], h["ct"], info=h["info"], aad=h["aad"]) == h["pt"]
    b = V["box"]
    assert b["record"]["suite"] == 1
    assert box.open_record(b["iid"], b["record"], {n: (x, t) for n, x, t in b["keyring"]}) == V["inner"]
    o = V["own"]
    assert box.open_own(o["iid"], o["record"], {o["kid"]: o["key"]}) == V["inner"]
    c = V["circle"]
    assert circle.open_sealed(c["k"], c["author"], c["record"]) == V["inner"]
    assert box.open_blob(V["blob"]["ct"], V["blob"]["key"]) == V["blob"]["data"]
    v = V["vault"]
    assert Vault(v["master"]).unseal(v["sealed"], v["aad"]) == v["data"]
    r = V["ratchet"]
    s = ratchet.respond(r["ik_b"], r["spk"], r["pq"], r["init"], b"B" * 16)
    assert ratchet.decrypt(s, r["header"], r["ct"], r["ad"])[1] == r["pt"]
    m = V["mls"]
    st = mls.join(m["welcome"], {mls.kp_id(hpke.xwing_public(m["kp"])): (m["kp"], hpke.xwing_public(m["kp"]))})
    assert mls.decrypt(st, m["msg"], m["aad"])[2] == m["pt"]


def test_an_unknown_suite_says_so():
    b = V["box"]
    ring = {n: (x, t) for n, x, t in b["keyring"]}
    with pytest.raises(box.BoxError, match="newer than this version"):
        box.open_record(b["iid"], {**b["record"], "suite": 2}, ring)
    with pytest.raises(box.BoxError, match="isn't one this version"):
        box.open_record(b["iid"], {**b["record"], "suite": "x"}, ring)
    c = V["circle"]
    assert circle.open_sealed(c["k"], c["author"], {**c["record"], "suite": 9}) is None
    entry, _ = box.new_box_key(1)
    with pytest.raises(box.BoxError, match="newer than this version"):
        box.seal_record(b["iid"], {**entry, "suite": 2}, bytes(16), V["inner"])


def test_choosing_a_suite():
    assert suites.mine() == [1] and suites.CURRENT == 1
    assert suites.listed(None) == [1] and suites.listed({"suites": [2, 1]}) == [2, 1]
    assert suites.choose([[1], [2, 1]]) == 1
    with pytest.raises(suites.UnsupportedSuite, match="someone needs to update"):
        suites.choose([[1], [2]])


def test_someone_on_a_newer_suite_is_still_verified():
    """Who someone is doesn't depend on knowing their cryptography: an
    identity whose box key is a later suite verifies (sealing to it fails)."""
    from coulomb.identity import IdentityError, check_box_key

    check_box_key({"n": 1, "suite": 2, "pub": bytes(1500), "tag": bytes(40)})
    check_box_key({"n": 1, "suite": 1, "pub": bytes(1216), "tag": bytes(32)})
    with pytest.raises(IdentityError):
        check_box_key({"n": 1, "suite": 1, "pub": bytes(1500), "tag": bytes(32)})


def test_devices_list_their_suites_and_conversations_keep_theirs(world):
    r = friends(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    assert all(dk["suites"] == [1] for dk in a.dm.devkeys(b.iid).values())
    eid = a.dm.send(b.iid, note("hi"))
    assert a.get(eid).record["suite"] == 1
    gid = a.dm.create_group([b.iid, c.iid], "trip")
    assert a.dm.st["groups"][gid]["suite"] == 1
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid, c.iid])
    assert b.dm.st["groups"][gid]["suite"] == 1  # (the group as it was announced)
