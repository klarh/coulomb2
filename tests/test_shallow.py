"""Shallow and decentralized writers (rule @3): folding on top of a signed
checkpoint, bootstrapping without history, writer recovery, inboxes, writer
hints, retirement, clock skew, and scoped grants."""

import shutil

from hypothesis import given, settings
from hypothesis import strategies as hst

from coulomb import layout
from coulomb.fold import AcceptedOp, fold
from coulomb.hints import make_hint, parse_hint
from coulomb.ids import b32, ckey, record_id
from coulomb.index import time_prefix
from coulomb.repo import Repo, WriterStateError
from coulomb.sync import Selection, audit_source

POST = "coulomb.microblog.post@1"


class Counting:
    """A fetcher that records every URL it is asked for."""

    def __init__(self, inner):
        self.inner, self.urls = inner, []

    def get(self, url, mutable=False):
        self.urls.append(url)
        return self.inner.get(url, mutable)


def device(world, owner, name, inbox=None, scope=None, clock=None):
    d = Repo.join(world.tmp / "devices" / name, owner.iid, owner.envelope_bytes, name, clock=clock or world.clock)
    owner.grant_writer(d.writer_request(inbox), scope=scope)
    world.publish(owner, "alice")
    d.refresh_identity(world.fetcher)
    return d


def post(text, nonce=None):
    r = {"type": POST, "text": text}
    if nonce is not None:
        r["nonce"] = nonce
    return r


# --- 1, 2: the archive entry is a sufficient statistic --------------------------------------

_ops = hst.lists(hst.tuples(hst.sampled_from(["create", "edit", "delete"]), hst.integers(0, 6),
                            hst.sampled_from([b"a", b"b"]), hst.integers(0, 3), hst.booleans()), max_size=12)


@settings(max_examples=300, deadline=None)
@given(_ops)
def test_fold_on_top_of_a_checkpoint_entry(spec):
    ops = []
    for i, (kind, at, w, val, _below) in enumerate(spec):
        op = {"op": kind, "at": at}
        if kind != "delete":
            op["v"] = b"E" if kind == "create" else bytes([val])
        ops.append(AcceptedOp(op, w, bytes([i, val])))
    below = [o for o, s in zip(ops, spec) if s[4]]
    above = [o for o, s in zip(ops, spec) if not s[4]]
    base = fold(below)
    if base is None and any(o.op["op"] == "edit" for o in below):
        return  # orphan edits below a frontier: builders never cover them
    assert fold(above, base) == fold(ops)


def test_orphan_edit_is_not_covered_until_its_create(world):
    alice = world.identity("alice")
    laptop = device(world, alice, "laptop")
    rec = post("from the laptop", nonce=b"\x07" * 16)
    eid = laptop.create(rec)  # not uploaded yet
    assert eid == record_id(alice.iid, rec)
    awid = alice.keys["wid"]
    base = {w: s for w, s, _ in alice.build().checkpoint["frontier"]}[awid]  # (the grant's keyring record)
    alice.edit(eid, post("edited on alice's device"))  # alice's builder hasn't seen the create
    cp = alice.build().checkpoint
    assert {w: s for w, s, _ in cp["frontier"]}[awid] == base  # the edit is held back
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    cp = alice.build().checkpoint
    assert {w: s for w, s, _ in cp["frontier"]}[awid] == base + 1
    assert alice.get(eid).record["text"] == "edited on alice's device"


# --- 3, 9: a shallow writer edits an old post with O(log N) fetches --------------------------


def test_shallow_writer_bootstrap_edit_and_refresh(world):
    alice = world.identity("alice")
    posts = [alice.create(post(f"p{i}")) for i in range(300)]
    world.build_publish(alice, "alice")
    phone = device(world, alice, "phone")
    world.build_publish(alice, "alice")  # the grant delivered a keyring record: cover it
    recent = Selection("time", time_prefix(POST), start=ckey(POST, world.clock.t - 20))
    f = Counting(world.fetcher)
    phone.bootstrap(f, selections=[recent])
    assert not [u for u in f.urls if "/w/" in u and "/c/" in u]  # no history replayed
    held = {e for (e,) in phone.store.q("SELECT id FROM entities")}
    assert posts[-1] in held and posts[0] not in held and len(held) < 40

    f.urls.clear()
    phone.edit(posts[5], post("edited on the phone"))  # an old post: one verified lookup
    assert len(f.urls) < 15, f.urls
    assert phone.get(posts[5]).record["text"] == "edited on the phone"
    world.publish(phone, "alice")
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    assert alice.get(posts[5]).record["text"] == "edited on the phone"

    # the anchor moves forward by the archive diff; held entries follow it
    alice.edit(posts[-1], post("edited on alice's device"))
    new = alice.create(post("newest"))
    world.build_publish(alice, "alice")
    f.urls.clear()
    out = phone.refresh(f)
    assert out["moved"]
    assert phone.get(posts[-1]).record["text"] == "edited on alice's device"
    assert phone.get(new).live and phone.get(posts[5]).record["text"] == "edited on the phone"
    assert len(f.urls) < 60, len(f.urls)

    # the shallow index is rebuildable offline from its partial clone
    before = dict(phone.store.q("SELECT id, entry FROM entities"))
    phone.rebuild_index()
    after = dict(phone.store.q("SELECT id, entry FROM entities"))
    assert all(after.get(e) == v for e, v in before.items())
    assert phone.get(posts[5]).record["text"] == "edited on the phone"
    assert phone.get(new).live
    phone.create(post("after rebuild"))
    world.publish(phone, "alice")
    alice.pull(world.fetcher)
    assert alice.build().checkpoint


def test_edit_from_a_slow_clock_still_wins(world):
    from tests.conftest import Clock

    alice = world.identity("alice")
    p = alice.create(post("v1"))
    world.build_publish(alice, "alice")
    phone = device(world, alice, "phone", clock=Clock(world.clock.t - 10_000_000))  # hours behind
    phone.bootstrap(world.fetcher)
    phone.edit(p, post("v2 from the phone"))
    world.publish(phone, "alice")
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    assert alice.get(p).record["text"] == "v2 from the phone"


# --- 4: a writer that lost its local state never forks itself --------------------------------


def test_writer_recovers_its_chain_instead_of_forking(world):
    alice = world.identity("alice")
    phone = device(world, alice, "phone")
    phone.create(post("one"))
    world.publish(phone, "alice")
    path = phone.path
    shutil.rmtree(path / "files")
    (path / "index.sqlite").unlink()
    phone = Repo.open(path, clock=world.clock)  # keys and writer.cbor survived; the index didn't
    try:
        phone.create(post("two"))
        raise AssertionError("signed a seq it already used")
    except WriterStateError:
        pass
    phone.recover_writer(world.fetcher)
    phone.create(post("two"))
    world.publish(phone, "alice")
    alice.pull(world.fetcher)
    assert not alice.store.fork_seq(alice.iid, phone.keys["wid"])
    assert len([e for e in alice.build().changed_entities if alice.get(e).type == POST]) == 2

    # a signed commit that was never published: refuse rather than fork
    phone.create(post("three, never uploaded"))
    shutil.rmtree(path / "files")
    (path / "index.sqlite").unlink()
    phone = Repo.open(path, clock=world.clock)
    try:
        phone.recover_writer(world.fetcher)
        raise AssertionError("recovered past an unpublished signed commit")
    except WriterStateError:
        pass


# --- 5, 6, 10: inboxes, writer hints, trimming -----------------------------------------------


def test_inbox_writer_hint_and_trim(world):
    alice = world.identity("alice")
    others = [device(world, alice, f"dev{i}") for i in range(3)]
    for d in others:
        d.create(post("hi"))
        world.publish(d, "alice")
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    inbox = world.host("phone-inbox")
    phone = device(world, alice, "phone", inbox=[world.url("phone-inbox")])
    phone.bootstrap(world.fetcher)
    p = phone.create(post("from the phone"))
    phone.publish(inbox)
    sent = sorted(str(x.relative_to(inbox.root)) for x in inbox.root.rglob("*") if x.is_file())
    assert all(s.startswith(("coulomb/w/", "coulomb/o/")) for s in sent), sent  # only its own files
    assert any(s.endswith("head.cbor") for s in sent)

    hint = parse_hint(make_hint(alice.iid, "mine", phone.store.head_seq(alice.iid, phone.keys["wid"]),
                                [world.url("phone-inbox")], writer=phone.keys["wid"]))
    f = Counting(world.fetcher)
    rep = alice.handle_hint(hint, f)
    assert rep["new"] == 1
    heads = [u for u in f.urls if u.endswith("head.cbor") and "/w/" in u]
    assert heads and all(b32(phone.keys["wid"]) in u for u in heads)  # only the hinted writer
    assert alice.handle_hint(hint, f) is None  # nothing new: ignored

    assert phone.trim_inbox(inbox, world.fetcher) == 0  # not covered yet: keep everything
    world.build_publish(alice, "alice")
    assert alice.get(p).live
    assert phone.trim_inbox(inbox, world.fetcher) >= 2
    left = sorted(str(x.relative_to(inbox.root)) for x in inbox.root.rglob("*") if x.is_file())
    assert left == [s for s in sent if s.endswith("head.cbor")]
    # the location now serves what the phone uploaded (republished by the builder)
    assert (world.hosts["alice"].root / layout.obj(p)).exists()


# --- 7: retired writers leave the authority and frontier ---------------------------------------


def test_retired_writers_leave_authority_and_frontier(world):
    alice = world.identity("alice")
    laptop = device(world, alice, "laptop")
    lp = laptop.create(post("laptop post"))
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    lwid = laptop.keys["wid"]
    alice.revoke_writer(lwid)
    world.build_publish(alice, "alice")
    assert alice.retire_writers() == [lwid]
    assert lwid not in alice.authority.writers
    cp = alice.build().checkpoint
    assert lwid not in {w for w, _, _ in cp["frontier"]}
    assert alice.get(lp).live
    a = alice.create(post("after retirement"))
    world.build_publish(alice, "alice")
    assert alice.get(lp).live and alice.get(a).live
    assert audit_source(alice.iid, [world.url("alice")], world.fetcher).ok
    alice.rebuild_index()
    assert alice.get(lp).live


# --- 8: a builder without history -------------------------------------------------------------


def test_cold_builder_from_checkpoint(world):
    from coulomb.crypto import SigningKey

    alice = world.identity("alice")
    posts = [alice.create(post(f"p{i}")) for i in range(150)]
    alice.delete(posts[3])
    world.build_publish(alice, "alice")
    ci = Repo.join(world.tmp / "devices" / "ci", alice.iid, alice.envelope_bytes, "ci", clock=world.clock)
    key = SigningKey(SigningKey.generate().seed, *alice.sign_spec)  # (the identity's kind of key)
    alice.grant_publisher(key.public)
    world.publish(alice, "alice")
    ci.keys["publisher"] = key.seed
    f = Counting(world.fetcher)
    host = world.host("alice")
    rep = ci.bootstrap(f, full=True, targets=[host.name])
    assert rep["entities"] == 150 and not [u for u in f.urls if "/c/" in u]  # no commit history
    assert ci.store.covered(alice.iid) == alice.store.covered(alice.iid)

    alice.create(post("new"))
    alice.delete(posts[7])
    world.publish(alice, "alice")  # alice's writer files only; alice no longer builds
    ci.pull(world.fetcher)
    r = ci.build()
    assert r.checkpoint["seq"] == alice.store.latest_checkpoint(alice.iid)[0]["seq"] + 1
    assert posts[7] in r.erased and ci.get(posts[7]).entry["s"] == "del"
    out = ci.publish(host)
    assert layout.obj(posts[7]) in out["deleted"]
    assert len(out["written"]) < 40, len(out["written"])  # not a re-upload of everything
    assert audit_source(alice.iid, [world.url("alice")], world.fetcher).ok


# --- 11: scoped writers ------------------------------------------------------------------------


def test_scoped_writer_grant(world):
    alice = world.identity("alice")
    keep = alice.create(post("keep me"))
    world.build_publish(alice, "alice")
    web = device(world, alice, "web", scope={"types": ["coulomb.microblog.*"], "delete": False})
    web.bootstrap(world.fetcher)
    ok = web.create(post("posted from the web"))
    bad = web.create({"type": "coulomb.profile@1", "name": "Mallory"})
    web.delete(keep)
    world.publish(web, "alice")
    alice.pull(world.fetcher)
    r = world.build_publish(alice, "alice")
    assert alice.get(ok).live
    assert alice.get(bad) is None and alice.get(keep).live
    wid = web.keys["wid"]
    assert {w: s for w, s, _ in r.checkpoint["frontier"]}[wid] == 1  # covered (one commit), without effect
    alice.rebuild_index()
    assert alice.get(bad) is None and alice.get(keep).live and alice.get(ok).live
    # retiring the scoped writer doesn't turn its rejected ops back on
    alice.revoke_writer(wid)
    world.build_publish(alice, "alice")
    assert alice.retire_writers() == [wid]
    alice.store.refold(alice.iid, [bad, keep])
    assert alice.get(bad) is None and alice.get(keep).live
