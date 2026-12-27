"""M1: identity envelopes, recovery, rollback/conflict, writers, revocation, forks."""

import os

import pytest

from coulomb import layout
from coulomb.codec import encode
from coulomb.crypto import SigningKey
from coulomb.identity import (
    ConflictError,
    IdentityError,
    RollbackError,
    describe_policy,
    identity_id,
    make_authority,
    make_envelope,
    make_genesis,
    make_recovery,
    make_writer_grant,
    open_policy,
    policy_digest,
    policy_warnings,
    share,
    threshold,
    verify_identity,
)
from coulomb.repo import Repo, RepoError
from coulomb.writer import (
    CommitError,
    accepted_limit,
    check_commit,
    make_commit,
    op_create,
)

from .conftest import POST

LOC = ["https://x.example/"]


def _identity(k=2, n=3):
    rec = [SigningKey.generate() for _ in range(n)]
    ctl = SigningKey.generate()
    g = make_genesis(threshold(k, [share(r.public) for r in rec]), ctl.public, LOC, 1, [r.seed for r in rec])
    return g, identity_id(g), rec, ctl


def _event(g, iid, signers, new, nxt_keys=None, n=1, prev=None, policy=None):
    rec_policy = policy or open_policy(g["sealed"], signers[0].seed)
    nxt_keys = nxt_keys or [SigningKey.generate()]
    nxt = threshold(1, [share(k.public) for k in nxt_keys])
    return make_recovery(iid, n, prev or iid, rec_policy, new.public, nxt, [k.seed for k in nxt_keys], 5, signers)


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
    assert "next" in g and "recovery" not in g and rec[0].public not in encode(g)  # the policy stays private
    new = SigningKey.generate()
    auth = make_authority(iid, 1, 1, LOC, {}, {}, None, 5, new)
    one = _event(g, iid, [rec[0]], new)
    with pytest.raises(IdentityError, match="satisfy"):
        verify_identity(make_envelope(g, [one], auth), iid)
    dup = {**one, "sigs": one["sigs"] * 2}
    with pytest.raises(IdentityError, match="satisfy"):
        verify_identity(make_envelope(g, [dup], auth), iid)
    two = _event(g, iid, [rec[0], rec[2]], new)
    v = verify_identity(make_envelope(g, [two], auth), iid)
    assert v.gen == 1 and v.controller == new.public and v.chain
    # the old controller can no longer sign generation 1
    stale = make_authority(iid, 1, 2, LOC, {}, {}, None, 6, ctl)
    with pytest.raises(IdentityError):
        verify_identity(make_envelope(g, [two], stale), iid)
    # a policy that wasn't committed to is refused
    fake = threshold(1, [share(new.public)])
    forged = make_recovery(iid, 1, iid, fake, new.public, fake, [], 5, [new])
    with pytest.raises(IdentityError, match="commitment"):
        verify_identity(make_envelope(g, [forged], auth), iid)


def test_policies_are_single_use_and_conflicts_are_seen():
    g, iid, rec, _ctl = _identity(k=1, n=2)
    a, b = SigningKey.generate(), SigningKey.generate()
    nxt = SigningKey.generate()
    ev1 = _event(g, iid, [rec[0]], a, [nxt])
    v1 = verify_identity(make_envelope(g, [ev1], make_authority(iid, 1, 0, LOC, {}, {}, None, 5, a)), iid)
    # rec[1] belonged to the spent policy: it can't sign event 2 (that needs the NEXT policy's key)
    with pytest.raises(IdentityError):
        verify_identity(make_envelope(g, [ev1, _event(g, iid, [rec[1]], b, n=2, prev=v1.chain,
                                                      policy=ev1["policy"])],
                                      make_authority(iid, 2, 0, LOC, {}, {}, None, 6, b)), iid)
    ev2 = make_recovery(iid, 2, v1.chain, open_policy(ev1["sealed"], nxt.seed), b.public,
                        threshold(1, [share(SigningKey.generate().public)]), [], 6, [nxt])
    v2 = verify_identity(make_envelope(g, [ev1, ev2], make_authority(iid, 2, 0, LOC, {}, {}, None, 6, b)), iid, v1.seen)
    assert v2.gen == 2
    # someone who found rec[1] later makes a sibling of event 1: readers who saw ours call it a conflict
    from coulomb.identity import recovery_digest
    evil, evil_next = SigningKey.generate(), SigningKey.generate()
    sib = _event(g, iid, [rec[1]], evil, [evil_next])
    sib2 = make_recovery(iid, 2, recovery_digest(sib), open_policy(sib["sealed"], evil_next.seed), evil.public,
                         threshold(1, [share(evil.public)]), [], 7, [evil_next])
    forked = make_envelope(g, [sib, sib2], make_authority(iid, 2, 9, LOC, {}, {}, None, 7, evil))
    with pytest.raises(ConflictError):
        verify_identity(forked, iid, v1.seen)
    assert verify_identity(forked, iid).gen == 2  # first contact can't tell: that's what locations are for


def test_location_factors():
    keys = [SigningKey.generate() for _ in range(3)]
    sites = ["https://mspells.example/", "https://klarh.example/"]
    policy = threshold(2, [threshold(2, [share(k.public) for k in keys]),
                           threshold(2, [{"location": u} for u in sites])])
    sites_needed = " + publishing to mspells.example + publishing to klarh.example"
    assert describe_policy(policy) == [f"recovery key {a} + recovery key {b}{sites_needed}"
                                       for a, b in ((1, 2), (1, 3), (2, 3))]
    assert policy_warnings(policy) == []
    assert policy_warnings(threshold(1, [share(keys[0].public)]))  # one key alone
    assert policy_warnings(threshold(1, [share(keys[0].public), {"location": sites[0]}]))  # hosting alone
    ctl, new = SigningKey.generate(), SigningKey.generate()
    g = make_genesis(policy, ctl.public, LOC, 1, [k.seed for k in keys])
    iid = identity_id(g)
    ev = make_recovery(iid, 1, iid, policy, new.public, policy, [k.seed for k in keys], 5, keys[:2])
    env = make_envelope(g, [ev], make_authority(iid, 1, 0, LOC, {}, {}, None, 5, new))
    from coulomb.identity import recovery_digest
    d = recovery_digest(ev)
    with pytest.raises(IdentityError, match="satisfy"):  # shares alone aren't enough
        verify_identity(env, iid)
    with pytest.raises(IdentityError, match="satisfy"):  # one of the two sites
        verify_identity(env, iid, served={sites[0]: [d]})
    with pytest.raises(IdentityError, match="satisfy"):  # a site serving something else doesn't count
        verify_identity(env, iid, served={sites[0]: [d], sites[1]: [b"x" * 32]})
    assert verify_identity(env, iid, served={sites[0]: [d], sites[1]: [d]}).gen == 1
    assert policy_digest(policy) == g["next"]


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
    with pytest.raises(Exception, match="satisfy"):
        alice.recover([alice.recovery[0]])
    new = alice.recover([alice.recovery[0], alice.recovery[1]])
    assert alice.authority.gen == 1 and len(new) == 3
    with pytest.raises(RepoError, match="already used"):  # the policy is spent
        alice.recovery_signer(alice.recovery[2].seed)
    assert alice.recovery_signer(new[2].seed)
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


def test_recovery_must_appear_at_every_factor_location(world):
    """C.P.3 end to end: a recovery counts only where the policy's locations
    serve it; a location serving a different recovery is a dispute."""
    from coulomb.repo import recovery_policy
    from coulomb.sync import fetch_identity

    second = world.url("alice-mirror")
    alice = world.identity("alice", recovery=3, threshold=2, recovery_locations=[world.url("alice"), second])
    world.host("alice-mirror")
    world.publish(alice, "alice")
    world.publish(alice, "alice-mirror")
    bob = world.identity("bob")
    first = fetch_identity(bob.store, alice.iid, [world.url("alice")], world.fetcher)[0]
    assert first.gen == 0

    alice.recover(alice.recovery[:2])
    world.publish(alice, "alice")  # but not yet the mirror
    with pytest.raises(Exception, match="satisfy"):
        fetch_identity(bob.store, alice.iid, [world.url("alice")], world.fetcher)
    world.publish(alice, "alice-mirror")
    assert fetch_identity(bob.store, alice.iid, [world.url("alice")], world.fetcher)[0].gen == 1

    # a first-contact reader, while the mirror serves a different recovery: disputed
    carol = world.identity("carol")
    env = alice.store.envelope(alice.iid)
    policy = open_policy(env["genesis"]["sealed"], alice.recovery[1].seed)
    evil = SigningKey.generate()
    forged = make_recovery(alice.iid, 1, alice.iid, policy, evil.public, policy, [], 9, alice.recovery[1:])
    world.hosts["alice-mirror"].put(layout.IDENTITY, encode(make_envelope(
        env["genesis"], [forged], make_authority(alice.iid, 1, 0, env["auth"]["locations"], {}, {}, None, 9, evil))))
    with pytest.raises(Exception, match="disputed"):
        fetch_identity(carol.store, alice.iid, [world.url("alice")], world.fetcher)
    world.hosts["alice-mirror"].put(layout.IDENTITY, b"\xa0")  # unreadable: just not counted
    with pytest.raises(Exception, match="satisfy"):
        fetch_identity(carol.store, alice.iid, [world.url("alice")], world.fetcher)
    with pytest.raises(RepoError):
        recovery_policy([b"\1" * 32], 2)


def test_self_recovery_is_unchecked_and_the_original_key_overrides_it():
    """C.P.7: the controller alone replaces a lost recovery key; readers accept it, marked
    unchecked, and a recovery with the replaced key (the original) overrides it, even for a
    reader who saw the self-recovery and more after it -- but a thief's chain can't override
    the owner's once a reader has that."""
    from coulomb.identity import make_self_recovery, recovery_digest

    g, iid, rec, ctl = _identity(k=1, n=1)
    a0 = verify_identity(make_envelope(g, None, make_authority(iid, 0, 3, LOC, {}, {}, None, 1, ctl)), iid)
    assert a0.unchecked == () and a0.anchor is None

    thief, thief_rec = SigningKey.generate(), SigningKey.generate()
    nxt = threshold(1, [share(thief_rec.public)])
    s1 = make_self_recovery(iid, 1, iid, thief.public, nxt, [thief_rec.seed], 9, ctl)
    with pytest.raises(IdentityError, match="signed by the controller"):  # (not the controller's)
        bad = make_self_recovery(iid, 1, iid, thief.public, nxt, [thief_rec.seed], 9, SigningKey.generate())
        verify_identity(make_envelope(g, [bad], make_authority(iid, 1, 0, LOC, {}, {}, None, 9, thief)), iid)
    v1 = verify_identity(make_envelope(g, [s1], make_authority(iid, 1, 0, LOC, {}, {}, None, 9, thief)), iid, a0.seen)
    assert v1.gen == 1 and [u["n"] for u in v1.unchecked] == [1] and v1.anchor == (1, iid)
    assert open_policy(s1["sealed"], thief_rec.seed) == nxt  # (its new key opens the next policy)
    # ...and a proper recovery with its new key: still descended from the unchecked step
    t2 = SigningKey.generate()
    ev2 = make_recovery(iid, 2, recovery_digest(s1), nxt, t2.public, threshold(1, [share(SigningKey.generate().public)]),
                        [], 10, [thief_rec])
    v2 = verify_identity(make_envelope(g, [s1, ev2], make_authority(iid, 2, 4, LOC, {}, {}, None, 10, t2)), iid, v1.seen)
    assert v2.gen == 2 and len(v2.unchecked) == 1 and v2.anchor == (1, iid)

    # the owner, with the original key: a recovery at position 1 overrides (a lower generation even)
    owner = SigningKey.generate()
    o1 = _event(g, iid, [rec[0]], owner)
    back = make_envelope(g, [o1], make_authority(iid, 1, 0, LOC, {}, {}, None, 11, owner))
    with pytest.raises(IdentityError):  # (no anchor: refused, as before)
        verify_identity(back, iid, v2.seen[:5])
    v3 = verify_identity(back, iid, v2.seen)
    assert v3.gen == 1 and v3.unchecked == () and v3.anchor is None
    # the thief's chain again: a conflict for a reader who has the owner's
    with pytest.raises(ConflictError):
        verify_identity(make_envelope(g, [s1, ev2], make_authority(iid, 2, 5, LOC, {}, {}, None, 12, t2)), iid, v3.seen)
    # a self-recovery can't override anything: only a recovery meeting the replaced commitment
    s1b = make_self_recovery(iid, 1, iid, SigningKey.generate().public, nxt, [thief_rec.seed], 13, ctl)
    with pytest.raises(ConflictError):
        verify_identity(make_envelope(g, [s1b], make_authority(iid, 1, 0, LOC, {}, {}, None, 13, thief)), iid, v1.seen)


def test_repo_self_recovery_and_new_shapes(world):
    alice = world.identity("alice")
    alice.create({"type": POST, "text": "before"})
    keys = alice.self_recover(shares=2)
    assert alice.authority.gen == 1 and len(keys) == 2 and len(alice.authority.unchecked) == 1
    with pytest.raises(RepoError, match="already used"):  # (the original commitment is gone)
        alice.recovery_signer(alice.recovery[0].seed)
    for k in keys:  # (either one)
        assert alice.recovery_signer(k.seed)
    new = alice.recover([alice.recovery_signer(keys[1].seed)], shares=1)  # (back to one key)
    assert len(new) == 1 and alice.authority.gen == 2 and len(alice.authority.unchecked) == 1
    alice.grant_publisher(SigningKey.generate().public, ["mine"])  # the new controller works


def test_devices_warn_when_a_factor_location_stops_serving(world):
    """The owner's devices check the recovery factor locations (C.P.3) once a day as they publish,
    and say which no longer serve the identity: rotate the policy without it."""
    second = world.url("alice-mirror")
    alice = world.identity("alice", recovery=2, threshold=1, recovery_locations=[world.url("alice"), second])
    assert alice.factor_locations() == sorted([world.url("alice"), second])  # (the unused policy's: this device's)
    world.host("alice-mirror")
    world.publish(alice, "alice")
    assert {p["location"]: p["why"] for p in alice.check_factors(world.fetcher)} == {second: "serves nothing"}
    assert alice.factor_problems() == [f"{second.split('/')[2]} no longer serves your identity (serves nothing): "
                                       "rotate your recovery policy without it."]
    world.publish(alice, "alice-mirror")
    assert alice.maybe_check_factors(world.fetcher) != []  # (checked today: the problems kept, no fetch)
    assert alice.maybe_check_factors(world.fetcher, every_ms=0) == [] and alice.factor_problems() == []

    alice.recover(alice.recovery[:1])  # (the next policy keeps its locations)
    world.publish(alice, "alice")
    assert [p["why"] for p in alice.check_factors(world.fetcher)] == ["serves an older copy"]
    world.publish(alice, "alice-mirror")
    assert alice.check_factors(world.fetcher) == []
    world.hosts["alice-mirror"].put(layout.IDENTITY, b"\xa0")
    assert [p["why"] for p in alice.check_factors(world.fetcher)] == ["serves nothing"]  # (unreadable)
    other = world.identity("bob")
    world.hosts["alice-mirror"].put(layout.IDENTITY, encode(other.store.envelope(other.iid)))
    assert [p["why"] for p in alice.check_factors(world.fetcher)] == ["serves another identity"]
    assert world.identity("carol").factor_locations() == []  # (none: nothing to fetch)


def test_the_sign_in_settings_say_when_a_factor_location_stops_serving(tmp_path):
    from .test_hosted import Browser, Server

    s = Server(tmp_path)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        acct = s.web.accounts["alice"]
        _, page = a.get("/app/settings/sign-in")
        assert "no longer serves" not in page
        acct.run(lambda: acct.p.repo.store.set_meta("factors_checked", {"at": 1, "problems": [
            {"location": "https://mirror.example/alice/", "why": "unreachable"}]}))
        _, page = a.get("/app/settings/sign-in")
        assert "<p class=err>mirror.example no longer serves your identity (unreachable)" in page
    finally:
        s.web.stop()
