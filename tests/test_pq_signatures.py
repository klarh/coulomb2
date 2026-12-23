"""Post-quantum signatures (coulomb.mldsa, crypto's algorithm 2, suites'
SIGN_PRESETS): ML-DSA-65 checked against the native implementation both
ways; hybrid keys and what each may sign with Ed25519 alone (the mask in the
key); identities, joining devices, an existing identity moving to another
kind; nothing an Ed25519-only forger could pass off where the hybrid is due;
messages, groups and circles under each kind; the server's key."""

import hashlib
import os

import pytest

from coulomb import circle, mldsa, suites
from coulomb.crypto import (
    SIG_ED25519,
    SIG_HYBRID,
    CryptoError,
    SigningKey,
    _sig_message,
    key_file,
    key_spec,
    verify,
    verify_struct,
)
from coulomb.identity import IdentityError, make_authority, make_envelope, verify_identity
from coulomb.repo import Repo, RepoError
from coulomb.sync import ALL

from .test_dm import deliver, friends, note, texts

native = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.mldsa")

POST = "coulomb.microblog.post@1"


def post_texts(repo, iid):
    out = set()
    for (x,) in repo.store.q("SELECT id FROM entities"):
        e = repo.store.entity(x)
        if e is not None and e.record.get("type") == POST and x.startswith(iid):
            out.add(e.record["text"])
    return out


# --- ML-DSA-65 ----------------------------------------------------------------------------


def test_mldsa_pure_and_native_agree():
    for _ in range(3):
        seed, msg, ctx = os.urandom(32), os.urandom(200), b"coulomb"
        pk = mldsa._py_public(seed)
        assert pk == mldsa._public(seed) and len(pk) == mldsa.PK_LEN == 1952
        sig = mldsa._py_sign(seed, msg, ctx)
        assert len(sig) == mldsa.SIG_LEN == 3309
        assert mldsa._verifyf(pk, msg, sig, ctx)  # native accepts the pure signature
        nsig = mldsa._signf(seed, msg, ctx)
        assert mldsa._py_verify(pk, msg, nsig, ctx)  # and the pure path the native one
        assert not mldsa._py_verify(pk, msg + b"!", nsig, ctx)
        assert not mldsa._py_verify(pk, msg, nsig, b"other context")
        bad = bytearray(nsig)
        bad[100] ^= 1
        assert not mldsa._py_verify(pk, msg, bytes(bad), ctx) and not mldsa.verify(pk, msg, bytes(bad), ctx)


def test_mldsa_is_stable():
    """A fixed seed makes the same key and (deterministic signing) the same
    signature in every release: what's signed must verify forever."""
    seed = bytes(range(32))
    pk = mldsa._py_public(seed)
    sig = mldsa._py_sign(seed, b"coulomb", b"", rnd=bytes(32))
    assert mldsa.verify(pk, b"coulomb", sig)
    assert hashlib.sha256(pk).hexdigest()[:16] == PK_SHA and hashlib.sha256(sig).hexdigest()[:16] == SIG_SHA


PK_SHA, SIG_SHA = "d666806e11cee19a", "bf56c8834fbe5780"  # (the signature checked by the native verifier when made)


def test_mldsa_hints_are_strict():
    seed = os.urandom(32)
    pk, sig = mldsa.public(seed), mldsa.sign(seed, b"m")
    hint = bytearray(sig)
    hint[-1] = 255  # a hint count beyond omega
    assert not mldsa.verify(pk, b"m", bytes(hint))
    assert not mldsa.verify(pk[:-1], b"m", sig) and not mldsa.verify(pk, b"m", sig[:-1])


# --- hybrid keys --------------------------------------------------------------------------


def test_hybrid_keys_and_their_light_domains():
    light = suites.sign_spec("standard")[1]
    k = SigningKey.generate(SIG_HYBRID, light)
    assert len(k.public) == 1 + 4 + 32 + 1952 and key_spec(k.public) == (SIG_HYBRID, light)
    body = {"x": 1}
    c, cp = k.sign("commit", body), k.sign("checkpoint", body)
    assert c[0] == SIG_ED25519 and len(c) == 65 and verify(k.public, "commit", body, c)
    assert cp[0] == SIG_HYBRID and len(cp) == 1 + 64 + 3309 and verify(k.public, "checkpoint", body, cp)
    assert not verify(k.public, "checkpoint", {"x": 2}, cp)
    # Ed25519 alone, where the hybrid is due: refused
    ed_only = bytes([SIG_ED25519]) + k._sk.sign(_sig_message("checkpoint", body))
    assert not verify(k.public, "checkpoint", body, ed_only)
    # a hybrid signature's halves don't stand alone: the Ed25519 half signs another message
    assert not verify(k.ed_public, "checkpoint", body, bytes([SIG_ED25519]) + cp[1:65])
    # the ML-DSA half alone, with a forged Ed25519 half: refused
    forged = cp[:1] + os.urandom(64) + cp[65:]
    assert not verify(k.public, "checkpoint", body, forged)
    # identity records are never light
    with pytest.raises(CryptoError, match="always take the hybrid"):
        SigningKey(k.seed, SIG_HYBRID, {"authority"})
    strict = SigningKey(k.seed, SIG_HYBRID)
    assert strict.public != k.public and strict.sign("commit", body)[0] == SIG_HYBRID
    assert not verify(strict.public, "commit", body, c)  # the mask is the key's: another mask, another key
    assert SigningKey.like(k.seed, k.public).public == k.public
    with pytest.raises(CryptoError):
        SigningKey.like(os.urandom(32), k.public)


def test_keys_from_files():
    for k in (SigningKey.generate(), SigningKey.generate(*suites.sign_spec("standard")),
              SigningKey.generate(*suites.sign_spec("all"))):
        data = key_file(k)
        assert len(data) == (32 if k.alg == SIG_ED25519 else 37)
        assert SigningKey.from_file(data).public == k.public
    with pytest.raises(CryptoError):
        SigningKey.from_file(b"x" * 33)


def test_unknown_algorithms_say_to_update():
    with pytest.raises(CryptoError, match="newer than this version"):
        SigningKey(os.urandom(32), 9)
    assert not verify(bytes([9]) + bytes(40), "commit", {}, bytes([9]) + bytes(70))
    from coulomb.crypto import check_pubkey

    with pytest.raises(CryptoError, match="update to read it"):
        check_pubkey(bytes([7]) + bytes(40))
    with pytest.raises(CryptoError, match="doesn't know"):  # a mask bit no domain has yet
        check_pubkey(bytes([SIG_HYBRID]) + b"\xff\xff\xff\xff" + bytes(32 + 1952))


# --- identities ---------------------------------------------------------------------------


def _sig_alg(world, repo, name):
    """(commit signature's algorithm, checkpoint signature's) as published."""
    world.build_publish(repo, name)
    head = repo.store.head_seq(repo.iid, repo.keys["wid"])
    from coulomb.codec import decode

    c = decode(repo.store.commit_body(repo.iid, repo.keys["wid"], head))
    cp, _ = repo.store.latest_checkpoint(repo.iid, "mine")
    return c["sig"][0], cp["sig"][0]


@pytest.mark.parametrize("preset,expect", [("classic", (1, 1)), ("standard", (1, 2)), ("all", (2, 2))])
def test_each_kind_of_identity(world, preset, expect):
    a = world.identity("alice", signing=preset)
    alg = 1 if preset == "classic" else 2
    auth = a.authority
    assert key_spec(auth.controller)[0] == alg and a.signing == preset
    assert all(key_spec(k)[0] == alg for k in auth.publishers)
    from coulomb.identity import policy_leaves

    shares = [f["share"] for f in policy_leaves(a.recovery_policy(a.recovery[0].seed)) if "share" in f]
    assert shares and all(key_spec(k)[0] == alg for k in shares)
    a.create({"type": POST, "text": "hello"})
    assert _sig_alg(world, a, "alice") == expect
    # a reader verifies all of it
    b = world.identity("bob", signing="classic")
    b.follow(a.iid, [world.url("alice")], [ALL])
    b.sync(world.fetcher)
    assert post_texts(b, a.iid) == {"hello"}


def test_new_devices_make_the_identitys_kind_of_keys(world):
    a = world.identity("alice", signing="all")
    d = Repo.join(world.tmp / "devices" / "phone", a.iid, a.envelope_bytes, "phone", clock=world.clock)
    assert d.signing == "all" and key_spec(d.writer_key.public) == (SIG_HYBRID, frozenset())
    a.grant_device(d.device_request())
    world.publish(a, "alice")
    d.refresh_identity(world.fetcher)
    d.pull(world.fetcher)
    d.create({"type": POST, "text": "from the phone"})
    world.publish(d, "alice")
    a.pull(world.fetcher)
    assert post_texts(a, a.iid) == {"from the phone"}


def test_an_identity_moves_to_another_kind(world):
    a = world.identity("alice", signing="classic", recovery=2, threshold=2)
    b = world.identity("bob")
    a.create({"type": POST, "text": "before"})
    world.build_publish(a, "alice")
    b.follow(a.iid, [world.url("alice")], [ALL])
    b.sync(world.fetcher)
    old_wid, old_dev = a.keys["wid"], a.device_key
    with pytest.raises(Exception, match="satisfy"):
        a.set_signing("standard", [a.recovery[0]])
    new = a.set_signing("standard", [a.recovery[0], a.recovery[1]])
    auth = a.authority
    assert a.signing == "standard" and auth.gen == 1 and len(new) == 2
    assert key_spec(auth.controller)[0] == SIG_HYBRID and all(k.alg == SIG_HYBRID for k in new)
    assert auth.writers[old_wid]["end"] is not None and old_dev not in auth.publishers
    assert key_spec(a.device_key)[0] == SIG_HYBRID and a.device_key in auth.publishers and a.is_admin
    assert a.recovery_signer(new[0].seed).public == new[0].public  # the new recovery keys work
    with pytest.raises(RepoError, match="already used"):
        a.recovery_signer(a.recovery[0].seed)
    a.create({"type": POST, "text": "after"})
    assert _sig_alg(world, a, "alice") == (1, 2)
    b.sync(world.fetcher)
    assert post_texts(b, a.iid) == {"before", "after"}
    # and back, with the new keys
    a.set_signing("classic", new)
    assert a.signing == "classic" and key_spec(a.authority.controller)[0] == SIG_ED25519


def test_no_ed25519_forgery_where_the_hybrid_is_due(world):
    """Someone who can forge any Ed25519 signature (a classical break of the
    curve) but not ML-DSA: whatever a standard identity's keys must sign with
    the hybrid, a forged Ed25519 signature doesn't pass."""
    a = world.identity("alice", signing="standard")
    cur = a.authority
    env = a.store.envelope(a.iid)

    class EdOnly:  # the forger: the controller's Ed25519 half, nothing of its ML-DSA half
        def __init__(self, k):
            self.k, self.public = k, k.public

        def sign(self, domain, body):
            return bytes([SIG_ED25519]) + self.k._sk.sign(_sig_message(domain, body))

        def sign_struct(self, domain, body, field="sig"):
            return {**body, field: self.sign(domain, body)}

    ctl = EdOnly(a._key("controller"))
    evil = SigningKey.generate()
    auth = make_authority(a.iid, cur.gen, cur.rev + 1, cur.locations, cur.writers,
                          {evil.public: ["*"]}, cur.digest, a.clock(), ctl, box=cur.box)
    with pytest.raises(IdentityError, match="authority signature"):
        verify_identity(make_envelope(env["genesis"], env["chain"], auth), a.iid)
    # nor a checkpoint, from the publisher's Ed25519 half
    from coulomb.checkpoint import CheckpointError, verify_checkpoint

    world.build_publish(a, "alice")
    cp, _ = a.store.latest_checkpoint(a.iid, "mine")
    body = {k: v for k, v in cp.items() if k != "sig"}
    forged = {**body, "sig": EdOnly(a._key("publisher")).sign("checkpoint", body)}
    with pytest.raises(CheckpointError, match="signature"):
        verify_checkpoint(forged, a.authority)
    assert verify_checkpoint(cp, a.authority)


# --- messages, groups, circles ------------------------------------------------------------


@pytest.mark.parametrize("preset", ["classic", "standard", "all"])
def test_messages_and_circles_under_each_kind(world, preset, monkeypatch):
    monkeypatch.setattr(suites, "SIGN_DEFAULT", preset)
    r = friends(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    assert a.signing == preset
    a.dm.send(b.iid, note("hi bob"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    assert texts(b, a.iid) == ["hi bob"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid, c.iid])
    a.circles.seal(cid, {"type": "note", "text": "dinner at six"})
    from .test_circle import sync, texts as ctexts

    sync(world, ["alice"], r)
    b.circles.seal(cid, {"type": "note", "text": "bringing pie"})
    sync(world, ["bob"], r)
    for x in (a, b, c):
        assert ctexts(x, cid) == ["dinner at six", "bringing pie"]
    # the circle's steps and records ride in commits, signed as every other commit is
    from coulomb.codec import decode

    head = a.store.head_seq(a.iid, a.keys["wid"])
    sig = decode(a.store.commit_body(a.iid, a.keys["wid"], head))["sig"]
    assert sig[0] == (SIG_HYBRID if preset == "all" else SIG_ED25519)


def test_group_messages_under_all(world, monkeypatch):
    monkeypatch.setattr(suites, "SIGN_DEFAULT", "all")
    from .test_mls_groups import got, setup

    r, net, seq = setup(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    gid = a.dm.create_mls_group([b.iid], "pals")
    deliver(world, a, "alice", b)
    b.dm.sync([a.iid])
    a.dm.sync([b.iid])
    a.dm.send_mls(gid, note("hello pals"))
    deliver(world, a, "alice", b)
    assert got(b, a.iid) == ["hello pals"]


# --- the server's key ---------------------------------------------------------------------


def test_server_keys(tmp_path):
    from coulomb.serve import load_key

    k = load_key(str(tmp_path / "new.key"))
    assert suites.sign_preset(k.spec) == suites.SIGN_DEFAULT and len((tmp_path / "new.key").read_bytes()) == 37
    assert load_key(str(tmp_path / "new.key")).public == k.public
    old = tmp_path / "old.key"
    old.write_bytes(os.urandom(32))  # (a key from before: Ed25519)
    assert load_key(str(old)).alg == SIG_ED25519 and load_key(str(old), "classic").alg == SIG_ED25519
    with pytest.raises(SystemExit, match="another public key"):
        load_key(str(old), "all")
    assert load_key(str(tmp_path / "c.key"), "classic").alg == SIG_ED25519
    assert verify_struct(k.public, "service-response", k.sign_struct("service-response", {"a": 1}))


def test_the_command_line(tmp_path, capsys):
    from coulomb import cli as ccli
    from microblog import cli as mcli

    site = tmp_path / "site"
    loc, d = f"file://{site}/", str(tmp_path / "lap")

    def run(main, *argv):
        main(list(argv))
        return capsys.readouterr()

    run(mcli.main, "-C", d, "init", "--name", "Alice", "--location", loc, "--signing", "classic")
    run(mcli.main, "-C", d, "post", "before")
    assert "signatures classic" in run(ccli.main, "-C", d, "whoami").out
    assert run(ccli.main, "-C", d, "signing").out.strip() == "classic"
    err = run(ccli.main, "-C", d, "signing", "standard", str(tmp_path / "lap" / "recovery-0.key")).err
    assert "signatures are now standard" in err and "recovery-g1-*.key" in err
    assert "signatures standard" in run(ccli.main, "-C", d, "whoami").out
    run(mcli.main, "-C", d, "post", "after")
    assert "wrote" in run(mcli.main, "-C", d, "publish", str(site)).out
    home = (site / "index.html").read_text()
    assert "before" in home and "after" in home


def test_the_apps_setting(tmp_path):
    from .test_app_social import setup, site_text

    gh, net, lap, a, rec = setup(tmp_path)
    assert lap.whoami(a)["signing"] == suites.SIGN_DEFAULT
    lap.post(a, "before")
    lap.flush()
    got = lap.set_signing(a, "all", rec)
    assert got["signing"] == "all" and lap.whoami(a)["signing"] == "all" and got["recovery"][0] != rec
    with pytest.raises(Exception, match="already used"):  # the key used is spent
        lap.set_signing(a, "classic", rec)
    with pytest.raises(ValueError):
        lap.set_signing(a, "strongest", got["recovery"][0])
    lap.post(a, "after")
    assert lap.flush()[a]["published"]
    assert "before" in site_text(gh) and "after" in site_text(gh)
