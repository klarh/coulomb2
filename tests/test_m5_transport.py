"""M5: incremental trees, packs/catalogs, GC, publish targets, hints, lookup, audit."""

import hashlib
import shutil
import subprocess
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from coulomb import layout, tree
from coulomb.checkpoint import make_checkpoint
from coulomb.codec import decode, encode
from coulomb.hints import HintServer, handle_hint, make_hint, send_hint
from coulomb.ids import ckey
from coulomb.index import links_prefix
from coulomb.pack import CATALOG, COMMIT_BLOCK, read_catalog
from coulomb.repo import Repo
from coulomb.store import Store
from coulomb.sync import (
    ABSENT,
    ALL,
    DELETED,
    LIVE,
    NOT_COVERED,
    UNAVAILABLE,
    Selection,
    audit_source,
    follow,
    lookup,
    sync_source,
)
from coulomb.transport import GitTarget, S3Target, sigv4_headers

from .conftest import POST

# --- incremental trees -----------------------------------------------------------------------

ops = st.lists(st.tuples(st.integers(0, 400), st.one_of(st.none(), st.integers(-(2**63), 2**63 - 1))), max_size=60)


@settings(max_examples=150, deadline=None)
@given(st.sets(st.integers(0, 400), max_size=250), ops, st.sampled_from([2, 3, 5, 32]))
def test_update_equals_build(initial, changes, q):
    s = tree.MemoryNodes()
    ents = {ckey(k): k for k in initial}
    root = tree.build(sorted(ents.items()), s.put, q)
    ch = {}
    for k, v in changes:
        ch[ckey(k)] = tree.MISSING if v is None else v
    root2 = tree.update(root, ch, s.fetch, s.put, q)
    for k, v in ch.items():
        if v is tree.MISSING:
            ents.pop(k, None)
        else:
            ents[k] = v
    assert root2 == tree.build(sorted(ents.items()), s.put, q)


def test_store_incremental_roots_match_full_build(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    ids = [alice.create({"type": POST, "text": f"p{i}", "links": [["tag", f"t{i % 3}"]]}) for i in range(60)]
    alice.build()
    for i in range(0, 60, 4):
        alice.edit(ids[i], {"type": POST, "text": "edited", "links": [["tag", "t9"]]})
    for i in range(1, 60, 7):
        alice.delete(ids[i])
    alice.create({"type": POST, "text": "late"})
    x = bob.create({"type": POST, "text": "hi", "links": [["reply", ids[2]]]})
    world.build_publish(bob, "bob")
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    alice.sync(world.fetcher)
    r = alice.build()
    st_ = alice.store
    for m in st_.rules:
        own = [(k, decode(v)) for k, v in st_.q("SELECT key, value FROM emissions WHERE map=? AND own=1 ORDER BY key", m)]
        assert r.roots[m] == tree.build(own, tree.MemoryNodes().put)
        assert r.full_checkpoint["roots"][m] == tree.build(st_.range(m), tree.MemoryNodes().put)
    assert st_.entity(x).src is not None


# --- packs -------------------------------------------------------------------------------------


def _laptop(world, alice):
    laptop = Repo.join(world.tmp / "devices" / "laptop", alice.iid, alice.envelope_bytes, "laptop", clock=world.clock)
    lwid = alice.grant_writer(laptop.writer_request())
    world.publish(alice, "alice")
    laptop.refresh_identity(world.fetcher)
    laptop.store.set_config("coalesce", False)  # a commit per write: many commits, for the commit packs
    return laptop, lwid


def test_commit_range_packs_for_history_catchup(world):
    alice = world.identity("alice")
    laptop, lwid = _laptop(world, alice)
    n = 2 * COMMIT_BLOCK + 10
    for i in range(n):
        laptop.create({"type": POST, "text": f"l{i}"})
    world.publish(laptop, "alice")
    # a second builder device (no packs yet) vs one after alice publishes packs
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    cat = read_catalog((world.hosts["alice"].root / CATALOG).read_bytes())
    assert len([e for e in cat if e.get("writer") == lwid]) == 2  # only full aligned blocks
    auditor = Store()
    from coulomb.sync import fetch_catalog, fetch_identity, pull_writer

    world.fetcher.log.clear()
    auth, base = fetch_identity(auditor, alice.iid, [world.url("alice")], world.fetcher)
    rep = pull_writer(auditor, auth, lwid, base, world.fetcher, fetch_values=False,
                      catalog=fetch_catalog(world.fetcher, base))
    assert rep["packs"] == 2 and rep["new"] == n
    commit_gets = [u for u in world.fetcher.log if "/c/" in u]
    assert len(commit_gets) == 10  # only the unpacked tail


def test_bad_pack_falls_back(world):
    alice = world.identity("alice")
    laptop, lwid = _laptop(world, alice)
    for i in range(COMMIT_BLOCK + 3):
        laptop.create({"type": POST, "text": f"l{i}"})
    world.publish(laptop, "alice")
    alice.pull(world.fetcher)
    world.build_publish(alice, "alice")
    host = world.hosts["alice"].root
    for p in (host / "coulomb" / "p").glob("*.cbor"):
        if p.name != "catalog.cbor":
            p.write_bytes(b"garbage")
    s = Store()
    from coulomb.sync import fetch_catalog, fetch_identity, pull_writer

    auth, base = fetch_identity(s, alice.iid, [world.url("alice")], world.fetcher)
    rep = pull_writer(s, auth, lwid, base, world.fetcher, False, fetch_catalog(world.fetcher, base))
    assert rep["packs"] == 0 and rep["new"] == COMMIT_BLOCK + 3


def test_view_packs_cold_start_and_delta(world):
    bob = world.identity("bob")
    for i in range(300):
        bob.create({"type": POST, "text": f"post number {i}"})
    world.build_publish(bob, "bob")

    def cold(use_packs):
        s = Store()
        follow(s, bob.iid, [world.url("bob")], [ALL])
        world.fetcher.log.clear()
        rep = sync_source(s, bob.iid, world.fetcher, use_packs=use_packs)
        return s, rep, len(world.fetcher.log)

    s1, r1, n1 = cold(False)
    s2, r2, n2 = cold(True)
    assert len(r1.added) == len(r2.added) == 300
    # identity + head + catalog + packs (node snapshot + record chunks), and no
    # individual node/object fetches at all
    assert n2 == 3 + r2.packs and n2 < n1 / 10
    assert not any("/o/" in u or "/n/" in u for u in world.fetcher.log)
    # incremental: the next checkpoint is covered by a delta, or by a fresh
    # snapshot if the delta would be large relative to it (small repos)
    for i in range(2):
        bob.create({"type": POST, "text": f"more {i}"})
    world.build_publish(bob, "bob")
    cat = read_catalog((world.hosts["bob"].root / CATALOG).read_bytes())
    assert {"snapshot", "records"} <= {e["kind"] for e in cat if e.get("view") == "mine"}
    world.fetcher.log.clear()
    r3 = sync_source(s2, bob.iid, world.fetcher)
    # one node delta/snapshot + the changed record chunk(s): each new record
    # changes its chunk, or splits it in two if the record id is a boundary
    assert len(r3.added) == 2 and 2 <= r3.packs <= 1 + 2 * 2
    assert not any("/o/" in u or "/n/" in u for u in world.fetcher.log)


def test_erasure_repacks(world):
    bob = world.identity("bob")
    secret = b"very secret words"
    p = bob.create({"type": POST, "text": secret.decode()})
    for i in range(20):
        bob.create({"type": POST, "text": f"filler {i}"})
    world.build_publish(bob, "bob")
    host = world.hosts["bob"].root
    packs = lambda: [f for f in (host / "coulomb" / "p").glob("*.cbor") if f.name != "catalog.cbor"]
    raw = lambda f: zlib.decompress(f.read_bytes())  # packs are compressed
    assert any(secret in raw(f) for f in packs())
    bob.delete(p)
    out = world.build_publish(bob, "bob")
    assert out.erased == [p]
    assert not any(secret in raw(f) for f in packs())  # old pack deleted, not mutated
    assert not any(secret in f.read_bytes() for f in host.rglob("*") if f.is_file())


def test_node_retention_and_gc(world):
    bob = world.identity("bob")
    host = world.hosts["bob"].root
    roots = []
    for i in range(8):
        bob.create({"type": POST, "text": f"p{i}"})
        r = world.build_publish(bob, "bob")
        roots.append(r.checkpoint["roots"]["archive"])
    hosted = lambda d: (host / layout.node(d)).exists()
    retained = set()
    for cp in bob.store.recent_checkpoints(bob.iid, "mine", 3):
        for r in cp["roots"].values():
            retained |= tree.all_nodes(r, bob.store.fetch_node)
    assert all(hosted(d) for d in retained)  # retention window fully hosted
    stale = [r for r in roots[:-3] if r not in retained]  # (identical nodes may be shared)
    assert stale and not any(hosted(r) for r in stale)  # older nodes collected
    # build() already collected them locally (reference counts, O(garbage))
    assert not any(bob.store.has_node(r) for r in stale)
    assert bob.gc() == 0
    bob.create({"type": POST, "text": "after gc"})
    world.build_publish(bob, "bob")  # incremental build still works
    assert audit_source(bob.iid, [world.url("bob")], world.fetcher).ok


# --- publish targets -------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_target_commits_only_on_change(world, tmp_path):
    repo_dir = tmp_path / "pages"
    repo_dir.mkdir()
    git = ["git", "-C", str(repo_dir), "-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    subprocess.run([*git[:3], "init", "-q"], check=True)
    subprocess.run([*git[:3], "config", "user.email", "t@example.invalid"], check=True)
    subprocess.run([*git[:3], "config", "user.name", "t"], check=True)
    bob = world.identity("bob")
    bob.create({"type": POST, "text": "x"})
    bob.build()
    bob.publish(GitTarget(repo_dir))
    bob.publish(GitTarget(repo_dir))  # no-op: no new commit
    log = subprocess.run([*git[:3], "log", "--oneline"], capture_output=True, text=True, check=True).stdout
    assert len(log.strip().splitlines()) == 1


def test_sigv4_matches_aws_documentation_example():
    # "GET Object" example from the AWS S3 SigV4 header-auth documentation
    h = sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"},
                      hashlib.sha256(b"").hexdigest(), "us-east-1", "s3", "AKIAIOSFODNN7EXAMPLE",
                      "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "20130524T000000Z")
    assert h["authorization"].endswith("f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")


def test_s3_target_requests(world):
    seen = []

    class H(BaseHTTPRequestHandler):
        def _ok(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.append((self.command, self.path, dict(self.headers), self.rfile.read(n)))
            self.send_response(200)
            self.end_headers()

        do_PUT = do_DELETE = _ok

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        target = S3Target(f"http://127.0.0.1:{srv.server_address[1]}", "bucket", "AK", "SK", prefix="site/")
        bob = world.identity("bob")
        p = bob.create({"type": POST, "text": "x"})
        bob.build()
        out = bob.publish(target)
        assert out["written"] and len(seen) == len(out["written"])
        heads = {path: {k.lower(): v for k, v in hdrs.items()} for m, path, hdrs, _ in seen}
        assert heads["/bucket/site/coulomb/views/mine/head.cbor"]["cache-control"] == "no-cache"
        node_path = next(k for k in heads if "/coulomb/n/" in k)
        assert "immutable" in heads[node_path]["cache-control"]
        assert all(h["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/") for h in heads.values())
        assert seen[-1][1].endswith("views/mine/head.cbor")  # head written last
        seen.clear()
        bob.delete(p)
        bob.build()
        bob.publish(target)
        assert ("DELETE", "/bucket/site/" + layout.obj(p)) in [(m, path) for m, path, *_ in seen]
    finally:
        srv.shutdown()


# --- hints ---------------------------------------------------------------------------------------


def test_push_hints_trigger_verified_sync(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    p = alice.create({"type": POST, "text": "hello"})
    world.build_publish(alice, "alice")
    alice.follow(bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    srv = HintServer().start()
    handle = lambda: handle_hint(alice.store, srv.queue.get(timeout=5), world.fetcher)
    try:
        bob.create({"type": POST, "text": "re", "links": [["reply", p]]})
        world.build_publish(bob, "bob")
        assert bob.notify([srv.url]) == 1
        assert len(handle().added) == 1
        assert bob.notify([srv.url]) == 1
        assert handle() is None  # stale hint: ignored, no sync
        assert not send_hint(srv.url, b"\xff not a hint")
        assert srv.queue.empty()
        forged = make_hint(bob.iid, "mine", 999, ["https://evil.example/"])
        send_hint(srv.url, forged)  # claims a newer seq: only triggers an ordinary verified sync
        assert handle().unchanged
    finally:
        srv.stop()


# --- lookup / audit -----------------------------------------------------------------------------


def test_lookup_five_way(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    live = bob.create({"type": POST, "text": "live"})
    gone = bob.create({"type": POST, "text": "gone"})
    lost = bob.create({"type": POST, "text": "lost"})
    world.build_publish(bob, "bob")
    bob.delete(gone)
    world.build_publish(bob, "bob")
    (world.hosts["bob"].root / layout.obj(lost)).unlink()
    for p in (world.hosts["bob"].root / "coulomb" / "p").glob("*.cbor"):  # (and any pack of it)
        if p.name != "catalog.cbor":
            p.unlink()
    st_ = alice.store
    locs = [world.url("bob")]
    assert lookup(st_, live, world.fetcher, locs).record["text"] == "live"
    assert lookup(st_, live, world.fetcher, locs).status == LIVE
    assert lookup(st_, gone, world.fetcher, locs).status == DELETED
    assert lookup(st_, lost, world.fetcher, locs).status == UNAVAILABLE
    never = bob.iid + alice.create({"type": POST, "text": "not bob's"})[33:]
    assert lookup(st_, never, world.fetcher, locs).status == ABSENT
    assert lookup(st_, alice.create({"type": POST, "text": "x"}), world.fetcher, locs).status == NOT_COVERED


def test_audit_detects_dishonest_index(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    p = alice.create({"type": POST, "text": "hello"})
    for i in range(10):
        bob.create({"type": POST, "text": f"re {i}", "links": [["reply", p]]})
    world.build_publish(bob, "bob")
    assert audit_source(bob.iid, [world.url("bob")], world.fetcher).ok
    # Bob's (authorized but dishonest) builder signs a links index missing one reply
    rows = bob.store.range("links", owner=bob.iid)[1:]
    st_ = bob.store
    bad_links = tree.build(rows, st_.put_node)
    cp, d = st_.latest_checkpoint(bob.iid)
    from coulomb.checkpoint import frontier_of

    bad = make_checkpoint(bob.authority, "mine", cp["seq"] + 1, d, cp["rule"], frontier_of(cp), [],
                          {**cp["roots"], "links": bad_links}, world.clock(), bob._key("publisher"))
    for n in tree.all_nodes(bad_links, st_.fetch_node):
        world.hosts["bob"].put(layout.node(n), st_.fetch_node(n))
    world.hosts["bob"].put(layout.view_head("mine"), encode(bad))
    # a selective client can't tell (it delegates completeness)...
    s = Store()
    follow(s, bob.iid, [world.url("bob")], [Selection("links", links_prefix("reply", alice.iid))])
    assert len(sync_source(s, bob.iid, world.fetcher).added) == 9
    # ...an auditor replaying history can
    rep = audit_source(bob.iid, [world.url("bob")], world.fetcher)
    assert not rep.ok and rep.mismatched == ["links"]


def test_pool_retries_on_a_new_connection_when_idle_ones_were_closed():
    """A bucket closes kept-open connections it thinks idle: every one the pool holds, at once.
    The retry mustn't take another of them (that was "Remote end closed connection without
    response" while editing a post), and one idle too long isn't tried at all."""
    import http.server
    import socket
    import threading
    import time

    from coulomb.transport import _Pool

    socks: list[socket.socket] = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            socks.append(self.connection)

        def do_GET(self):
            if self.path == "/slow":
                time.sleep(0.3)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        pool = _Pool("http", f"127.0.0.1:{srv.server_address[1]}")
        # two kept open at once (each request slow), both idle afterwards
        ts = [threading.Thread(target=pool.request, args=("GET", "/slow", {}, None, 5)) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert len(pool.idle) == 2
        for s in socks:  # (the bucket closes them all)
            s.shutdown(socket.SHUT_RDWR)
        time.sleep(0.1)
        assert pool.request("GET", "/b", {}, None, 5) == (200, b"ok")

        # idle past IDLE_S: not tried, a new one instead
        old = pool.idle[0][0]
        pool.idle = [(old, time.monotonic() - pool.IDLE_S - 1)]
        assert pool.request("GET", "/c", {}, None, 5) == (200, b"ok")
        assert old.sock is None  # (closed, not used)
    finally:
        srv.shutdown()
