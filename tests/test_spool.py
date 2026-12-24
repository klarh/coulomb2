"""Writes to the sites' bucket through a spool on the server's disk (coulomb.spool):
read at once, uploaded in the background in an order readers of the bucket can rely on,
and nothing lost to a bucket that's down or a server that stops."""

from __future__ import annotations

import time

from coulomb import metrics, serve
from coulomb.kv import MemoryKV
from coulomb.services import now_ms
from coulomb.spool import Spool
from coulomb.transport import S3Target

from .test_at_home import _bucket_server
from .test_backup import _repo
from .test_hosted import PNG, Browser, FakeS3


def _keys(s3, method):
    return [p for m, p in s3.requests if m == method]


def test_a_publish_waits_for_the_disk_not_the_bucket(tmp_path, monkeypatch):
    s3 = FakeS3()
    d = tmp_path / "d"
    srv = _bucket_server(d, s3, monkeypatch)
    try:
        spool = srv.roles["/host"].bucket.spool
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        srv.web.sync_all(wait=True)
        s3.delay = 0.1  # (a slow bucket: it doesn't hold the post up)
        s3.requests.clear()
        t = time.time()
        alice.post("/app/post", text="spooled", files=[("d.png", PNG)], alt="a dot", back="/app/")
        assert time.time() - t < 2  # (some 20 files: 2 s and more, one by one, straight to the bucket)
        host = srv.roles["/host"]
        assert b"spooled" in host._file("alice", "index.html")  # (read from the spool)
        assert not any(b"spooled" in v[0] for v in s3.objects.values())
        assert spool.pending() > 0
        assert spool.drain(30)
        assert any(v[0] == PNG for v in s3.objects.values())
        puts = _keys(s3, "PUT")
        head = max(i for i, p in enumerate(puts) if p.endswith("/coulomb/views/mine/head.cbor"))
        content = [i for i, p in enumerate(puts) if "/coulomb/o/" in p or "/coulomb/p/" in p and "catalog" not in p]
        assert content and max(content) < head  # (the head after what it names)
        assert list((d / "spool").iterdir()) == []
    finally:
        srv.web.stop()


def test_deletes_go_in_one_request_and_purges_after_uploads(tmp_path):
    s3 = FakeS3()
    kv = MemoryKV(now_ms)
    purged = []
    spool = Spool(kv, tmp_path / "spool", S3Target(s3.url, "b", "AK", "SK", prefix="p/"), upload=False,
                  purge=lambda kind, what: purged.append((kind, what, dict(s3.objects))))
    b = spool.view().under("alice/")
    for i in range(5):
        b.put(f"coulomb/o/aa/{i}", b"x%d" % i)
    spool.upload_once()
    s3.requests.clear()
    for i in range(5):
        b.delete(f"coulomb/o/aa/{i}")
    b.put("index.html", b"<p>new")
    spool.defer("urls", ["https://sites.test/alice/index.html"])
    assert b.get("index.html") == b"<p>new" and b.get("coulomb/o/aa/1") is None  # (as written, before upload)
    spool.upload_once()
    assert [m for m, _ in s3.requests] == ["PUT", "POST"]  # (the page, then five deletions in one)
    assert not any("/coulomb/o/" in k for k in s3.objects)
    assert purged and purged[0][:2] == ("urls", ["https://sites.test/alice/index.html"])
    assert purged[0][2]["/b/p/alice/index.html"][0] == b"<p>new"  # (purged once it was there)


def test_a_bucket_thats_down(tmp_path, monkeypatch):
    s3 = FakeS3()
    srv = _bucket_server(tmp_path / "d", s3, monkeypatch)
    try:
        spool = srv.roles["/host"].bucket.spool
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        srv.web.sync_all(wait=True)
        s3.fail = True
        alice.post("/app/post", text="while it is down", back="/app/")
        assert b"while it is down" in srv.roles["/host"]._file("alice", "index.html")
        assert not spool.drain(2) and spool.pending()
        failed = sum(v for n, _, v in metrics.snapshot()["counters"] if n == "spool.failed_windows")
        assert failed >= 1
        s3.fail = False
        assert spool.drain(30)
        assert any(b"while it is down" in v[0] for v in s3.objects.values())
    finally:
        srv.web.stop()


def test_a_restart_uploads_what_was_waiting(tmp_path):
    s3 = FakeS3()
    kv = MemoryKV(now_ms)
    bucket = S3Target(s3.url, "b", "AK", "SK", prefix="p/")
    first = Spool(kv, tmp_path / "spool", bucket, upload=False)  # (stopped before it uploaded)
    first.view().under("alice/").put("coulomb/o/aa/x", b"kept")
    first.view().under("alice/").put("index.html", b"page")
    assert not s3.objects
    again = Spool(kv, tmp_path / "spool", bucket)
    try:
        assert again.drain(10)
        assert s3.objects["/b/p/alice/coulomb/o/aa/x"][0] == b"kept"
        assert s3.objects["/b/p/alice/index.html"][0] == b"page"
    finally:
        again.stop()


def test_a_live_backup_has_the_spool(tmp_path, monkeypatch):
    """What's still waiting to be uploaded is in a live backup; restored with no bucket, it
    goes into the store."""
    s3 = FakeS3()
    old = tmp_path / "old"
    srv = _bucket_server(old, s3, monkeypatch)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        srv.web.sync_all(wait=True)
        s3.fail = True  # (nothing goes out: it all waits in the spool)
        alice.post("/app/post", text="only in the spool", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all()
        assert srv.roles["/host"].bucket.spool.pending()
        out = tmp_path / "live.tar.gz"
        assert serve.data(["backup", str(out), "--dev", str(old), "--live", "--sites-s3", f"{s3.url}/b/p"]) == 0
    finally:
        srv.web.stop()
    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    from .test_backup import disk_server

    srv = disk_server(new)
    try:
        assert b"only in the spool" in serve.respond(srv.roles, "GET", "/s/alice/")[2]
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        assert "only in the spool" in alice.get("/app/")[1]
        assert _repo(new / "web", "alice")
    finally:
        srv.web.stop()


def test_stats(tmp_path, monkeypatch, capsys):
    s3 = FakeS3()
    d = tmp_path / "d"
    srv = _bucket_server(d, s3, monkeypatch)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        alice.post("/app/post", text="counted", back="/app/")
        srv.web.sync_all(wait=True)
        metrics.write(srv.roles["/host"].kv)
    finally:
        srv.web.stop()
    assert serve.stats(["stats", "--dev", str(d)]) == 0
    out = capsys.readouterr().out
    assert "bucket op=PUT" in out and "publish.push" in out and "request area=app/post" in out
    assert "spool.pending" in out
    assert serve.stats(["stats", "--dev", str(d), "--prometheus"]) == 0
    prom = capsys.readouterr().out
    assert 'coulomb_bucket_seconds_bucket{le="+Inf",op="PUT"}' in prom


def test_metrics_stay_finite():
    """However many requests, and whatever paths they name: a fixed number of series."""
    from coulomb.serve import _area

    metrics.reset()
    for i in range(5000):
        metrics.observe("t", 1, x=i)
        metrics.count("c", x=i)
    s = metrics.snapshot()
    # (only its own: other tests' threads may still be measuring)
    assert len([h for h in s["hists"] if h[0] == "t"]) == len([c for c in s["counters"] if c[0] == "c"]) \
        == metrics.MAX_SERIES + 1
    assert {_area({"/host": 1}, f"/{w}/{i}") for w in ("zz", "app", "host", "s") for i in range(50)} == {
        "other", "app/other", "host", "s"}
    metrics.reset()


def test_service_ops_counted_by_op_and_where_from():
    """Each call to a role, by its op (one the role has, or "other") and by where it came from:
    this server's own accounts, in-process (no headers), or the network."""
    from coulomb.crypto import SigningKey
    from coulomb.kv import MemoryKV
    from coulomb.serve import make_roles, respond
    from coulomb.services import encode, now_ms

    roles = make_roles(SigningKey.generate(), MemoryKV(now_ms), None, roles=("inbox", "prekeys"))
    metrics.reset()
    asks = [("/inbox", "fetch", None), ("/inbox", "fetch", None), ("/inbox", "fetch", {}), ("/prekeys", "count", {}),
            ("/inbox", "anything a client says", None)]
    for path, op, headers in asks:
        status, _, _ = respond(roles, "POST", path, encode({"op": op, "args": {}}), headers)
        assert status == 200  # (an error, in the answer: unsigned)
    got = {tuple(sorted(lb.items())): v for n, lb, v in metrics.snapshot()["counters"] if n == "service.op"}
    assert got == {(("op", "fetch"), ("role", "inbox"), ("via", "here")): 2,
                   (("op", "fetch"), ("role", "inbox"), ("via", "net")): 1,
                   (("op", "count"), ("role", "prekeys"), ("via", "net")): 1,
                   (("op", "other"), ("role", "inbox"), ("via", "here")): 1}
    metrics.reset()
