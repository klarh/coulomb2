"""M1: identity envelopes, recovery, rollback/conflict, writers, revocation, forks."""

import os

import pytest

from coulomb.codec import encode
from coulomb.crypto import SigningKey
from coulomb.identity import (
    ConflictError,
    IdentityError,
    RollbackError,
    identity_id,
    make_authority,
    make_controller_cert,
    make_envelope,
    make_genesis,
    make_writer_grant,
    verify_identity,
)
from coulomb.repo import Repo, RepoError
from coulomb.writer import CommitError, accepted_limit, check_commit, make_commit, op_create

from .conftest import POST

LOC = ["https://x.example/"]


def _identity(k=2, n=3):
    rec = [SigningKey.generate() for _ in range(n)]
    ctl = SigningKey.generate()
    g = make_genesis([r.public for r in rec], k, ctl.public, LOC, 1)
    return g, identity_id(g), rec, ctl


def test_envelope_verifies_in_fixed_depth():
    g, iid, rec, ctl = _identity()
    auth = make_authority(iid, 0, 0, LOC, {}, {}, None, 1, ctl)
    v = verify_identity(encode(make_envelope(g, None, auth)), iid)
    assert v.gen == 0 and v.rev == 0 and v.controller == ctl.public


def test_wrong_identity_and_bad_signatures():
    g, iid, rec, ctl = _identity()
    other = SigningKey.generate()
    auth = make_authority(iid, 0, 0, LOC, {}, {}, None, 1, other)
    with pytest.raises(IdentityError):
        verify_identity(make_envelope(g, None, auth), iid)
    auth = make_authority(iid, 0, 0, LOC, {}, {}, None, 1, ctl)
    with pytest.raises(IdentityError):
        verify_identity(make_envelope(g, None, auth), identity_id({**g, "at": 2}))


def test_recovery_threshold():
    g, iid, rec, ctl = _identity(k=2, n=3)
    new = SigningKey.generate()
    one = make_controller_cert(iid, 1, new.public, 5, [(0, rec[0])])
    auth = make_authority(iid, 1, 1, LOC, {}, {}, None, 5, new)
    with pytest.raises(IdentityError, match="insufficient"):
        verify_identity(make_envelope(g, one, auth), iid)
    dup = make_controller_cert(iid, 1, new.public, 5, [(0, rec[0])])
    dup["sigs"] = dup["sigs"] * 2
    with pytest.raises(IdentityError, match="insufficient"):
        verify_identity(make_envelope(g, dup, auth), iid)
    two = make_controller_cert(iid, 1, new.public, 5, [(0, rec[0]), (2, rec[2])])
    v = verify_identity(make_envelope(g, two, auth), iid)
    assert v.gen == 1 and v.controller == new.public
    # the old controller can no longer sign generation 1
    stale = make_authority(iid, 1, 2, LOC, {}, {}, None, 6, ctl)
    with pytest.raises(IdentityError):
        verify_identity(make_envelope(g, two, stale), iid)


def test_rollback_and_conflict():
    g, iid, rec, ctl = _identity()
    a1 = verify_identity(make_envelope(g, None, make_authority(iid, 0, 1, LOC, {}, {}, None, 1, ctl)), iid)
    a0 = make_envelope(g, None, make_authority(iid, 0, 0, LOC, {}, {}, None, 1, ctl))
    with pytest.raises(RollbackError):
        verify_identity(a0, iid, a1.seen)
    fork = make_envelope(g, None, make_authority(iid, 0, 1, ["https://evil.example/"], {}, {}, None, 1, ctl))
    with pytest.raises(ConflictError):
        verify_identity(fork, iid, a1.seen)


def test_repo_recovery_flow(world):
    alice = world.identity("alice", recovery=3, threshold=2)
    alice.create({"type": POST, "text": "before"})
    alice.recover([(0, alice.recovery[0]), (1, alice.recovery[1])])
    assert alice.authority.gen == 1
    alice.grant_publisher(SigningKey.generate().public, ["mine"])  # new controller works
    assert alice.authority.rev == 2


def _writer_setup():
    g, iid, rec, ctl = _identity(k=1, n=1)
    wk = SigningKey.generate()
    wid = os.urandom(16)
    auth = verify_identity(
        make_envelope(g, None, make_authority(iid, 0, 0, LOC, {wid: make_writer_grant(wk.public, "p", 1)}, {}, None, 1, ctl)),
        iid,
    )
    return iid, wid, wk, auth, g, ctl


def test_commit_checks():
    iid, wid, wk, auth, g, ctl = _writer_setup()
    rid = iid + bytes(33)
    rid = rid[:33] + b"\x01" + rid[34:]
    c = make_commit(iid, wid, 1, None, 1, [op_create(rid, 1)], wk)
    check_commit(encode(c), auth)
    with pytest.raises(CommitError):
        check_commit({**c, "seq": 2}, auth)  # signature no longer matches
    bad = make_commit(iid, wid, 1, None, 1, [], SigningKey.generate())
    with pytest.raises(CommitError, match="signature"):
        check_commit(bad, auth)
    other_owner = identity_id({**g, "at": 99})
    foreign = other_owner + rid[33:]
    with pytest.raises(CommitError, match="another owner"):
        make_commit(iid, wid, 1, None, 1, [op_create(foreign, 1)], wk)
    with pytest.raises(CommitError, match="not granted"):
        check_commit(make_commit(iid, os.urandom(16), 1, None, 1, [], wk), auth)


def test_accepted_limit_terminal_and_fork():
    chain = {1: b"a", 2: b"b", 3: b"c", 4: b"d"}
    assert accepted_limit({"end": None}, chain, None) == 4
    assert accepted_limit({"end": None}, {1: b"a", 3: b"c"}, None) == 1  # gap
    assert accepted_limit({"end": [2, b"b"]}, chain, None) == 2
    assert accepted_limit({"end": "none"}, chain, None) == 0
    assert accepted_limit({"end": None}, chain, 3) == 2
    # terminal names a commit not on our chain: only the pre-fork part is safe
    assert accepted_limit({"end": [3, b"X"]}, chain, 3) == 2
    assert accepted_limit({"end": [3, b"X"]}, chain, None) == 0


def test_two_devices_independent_writers(world):
    alice = world.identity("alice")
    laptop = Repo.join(world.tmp / "devices" / "alice-laptop", alice.iid, alice.envelope_bytes, "laptop",
                       clock=world.clock)
    with pytest.raises(RepoError):
        laptop.create({"type": POST, "text": "too early"})
    alice.grant_writer(laptop.writer_request())
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    p1 = alice.create({"type": POST, "text": "from phone"})
    p2 = laptop.create({"type": POST, "text": "from laptop"})
    world.publish(laptop, "alice")  # laptop writes only its own writer paths + objects
    world.publish(alice, "alice")
    alice.pull(world.fetcher)
    alice.build()
    assert alice.get(p1).live and alice.get(p2).live
    # the laptop never published identity or views
    assert not any(p.endswith("identity.cbor") or "/views/" in p for p in world.hosts["alice"].writes[-3:])


def test_revocation_with_terminal_and_fork_detection(world):
    alice = world.identity("alice")
    laptop = Repo.join(world.tmp / "devices" / "alice-laptop", alice.iid, alice.envelope_bytes, "laptop",
                       clock=world.clock)
    lwid = alice.grant_writer(laptop.writer_request())
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    a = laptop.create({"type": POST, "text": "legit"})
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    alice.revoke_writer(lwid)  # terminal = laptop's commit 1
    world.publish(alice, "alice")
    # stolen laptop key keeps writing; commit 2 is past the terminal
    laptop.refresh_identity(world.fetcher)
    b = laptop.create({"type": POST, "text": "attacker"})
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    alice.build()
    assert alice.get(a).live
    assert alice.get(b) is None

    # equivocation: a second, different commit 1 signed by the same key
    st = alice.store
    c1 = make_commit(alice.iid, lwid, 1, None, 5, [], laptop.writer_key)
    c1, d = check_commit(c1, alice.authority)
    assert st.insert_commit(c1, d) == "fork"
    assert st.fork_seq(alice.iid, lwid) == 1
