"""With the sites in a bucket (readers read it directly, not through this server), a
withheld file is taken out of the bucket and kept in the store: the author still has it,
backups still have it, and lifting the decision puts it back where readers read."""

import hashlib
import tarfile

import pytest

from coulomb import serve
from coulomb.ids import object_text, parse_object

from .test_at_home import _bucket_server
from .test_hosted import PNG, Browser, FakeS3, Server


def _in_bucket(s3, name, path):
    return f"/b/p/{name}/{path}" in s3.objects


@pytest.fixture
def bucketed(tmp_path):
    from coulomb.transport import S3Target

    s3 = FakeS3()
    s = Server(tmp_path, sites_url="https://sites.test/", bucket=S3Target(s3.url, "b", "AK", "SK", prefix="p/"))
    a = Browser(s)
    a.post("/app/signup", name="alice", password="correct horse")
    a.post("/app/post", text="hello world", back="/app/")
    a.post("/app/post", text="the bad post", files=[("dot.png", PNG)], back="/app/")
    s.web.sync_all(wait=True)
    yield s, a, s3
    s.web.stop()
    s3.srv.shutdown()


def _paths(s):
    host = s.roles["/host"]
    return host._paths("alice")


def _page(s, text):
    host = s.roles["/host"]
    return next(p for p in _paths(s) if p.startswith("post/") and text.encode() in (host._file("alice", p) or b""))


def test_withheld_files_leave_the_bucket(bucketed):
    s, a, s3 = bucketed
    host, mod = s.roles["/host"], s.roles["/host"].mod
    bad, good = _page(s, "the bad post"), _page(s, "hello world")
    image = next(p for p in _paths(s) if p.startswith("coulomb/o/") and host._file("alice", p) == PNG)
    assert all(_in_bucket(s3, "alice", p) for p in (bad, good, image, "index.html"))

    did = mod.act(None, "withhold", "object", parse_object(bad[len("post/"):-len(".html")]), "Rule 3")
    withheld = [p for p in _paths(s) if host.withheld("alice", p)]
    assert {bad, image, "index.html"} <= set(withheld)
    assert not any(_in_bucket(s3, "alice", p) for p in withheld)  # (readers can't get them)
    assert _in_bucket(s3, "alice", good)
    assert host._file("alice", image) == PNG and host.serve("alice/" + image)[0] == 451  # (kept; not served)
    # a page made again with it in never stays in the bucket; one without it goes there
    a.post("/app/post", text="a new one", back="/app/")
    s.web.sync_all(wait=True)
    assert not any(_in_bucket(s3, "alice", p) for p in _paths(s) if host.withheld("alice", p))
    assert _in_bucket(s3, "alice", _page(s, "a new one"))

    mod.lift(None, did, "appeal upheld")
    assert all(_in_bucket(s3, "alice", p) for p in (bad, image, "index.html"))
    assert s3.objects[f"/b/p/alice/{image}"][0] == PNG and s3.objects[f"/b/p/alice/{image}"][2] == "image/png"
    assert not list(host.kv.scan("held/alice"))


def test_withholding_a_hash_and_deleting(bucketed):
    s, a, s3 = bucketed
    host, mod = s.roles["/host"], s.roles["/host"].mod
    image = next(p for p in _paths(s) if p.startswith("coulomb/o/") and host._file("alice", p) == PNG)
    did = mod.act(None, "withhold", "hash", hashlib.sha256(PNG).digest(), "known image")
    assert not _in_bucket(s3, "alice", image) and host._file("alice", image) == PNG
    mod.lift(None, did, "a mistake")
    assert _in_bucket(s3, "alice", image)
    did = mod.act(None, "withhold", "hash", hashlib.sha256(PNG).digest(), "known image")
    # the author deletes the post: the kept copy goes too
    pid = object_text(parse_object(_page(s, "the bad post")[len("post/"):-len(".html")]))
    a.post("/app/delete", id=pid, back="/app/")
    s.web.sync_all(wait=True)
    assert host.kv.get("held/alice", image) is None and not _in_bucket(s3, "alice", image)


def test_mod_act_from_the_command_line(tmp_path, monkeypatch):
    s3 = FakeS3()
    d = tmp_path / "srv"
    srv = _bucket_server(d, s3, monkeypatch)
    try:
        a = Browser(srv)
        a.post("/app/signup", name="alice", password="correct horse")
        a.post("/app/post", text="the bad post", files=[("dot.png", PNG)], back="/app/")
        srv.web.sync_all(wait=True)
        host = srv.roles["/host"]
        bad = _page(srv, "the bad post")
        image = next(p for p in _paths(srv) if p.startswith("coulomb/o/") and host._file("alice", p) == PNG)
    finally:
        srv.web.stop()
    oid = bad[len("post/"):-len(".html")]
    # without the bucket: refused, rather than a decision readers of the bucket never see
    assert serve.admin(["mod", "act", "withhold", oid, "--reason", "Rule 3", "--dev", str(d)]) == 2
    assert _in_bucket(s3, "alice", image)
    assert serve.admin(["mod", "act", "withhold", oid, "--reason", "Rule 3", "--dev", str(d),
                        "--sites-s3", f"{s3.url}/b/p"]) == 0
    assert not _in_bucket(s3, "alice", image) and not _in_bucket(s3, "alice", bad)

    # a deep backup has it; restored into a bucket, it stays out of it
    deep = tmp_path / "deep.tar.gz"
    assert serve.data(["backup", str(deep), "--dev", str(d), "--sites-s3", f"{s3.url}/b/p", "--deep"]) == 0
    with tarfile.open(deep) as t:
        assert any(t.extractfile(n).read() == PNG for n in t.getnames() if n.startswith("bucket/"))
    s3b = FakeS3()
    new = tmp_path / "new"
    assert serve.data(["restore", str(deep), "--dev", str(new), "--sites-s3", f"{s3b.url}/b/p"]) == 0
    assert not _in_bucket(s3b, "alice", image) and _in_bucket(s3b, "alice", "index.html") is False
    assert any(k.startswith("/b/p/alice/") for k in s3b.objects)
    srv = _bucket_server(new, s3b, monkeypatch)
    try:
        host = srv.roles["/host"]
        did = host.mod.decisions()[0]["id"]
        host.mod.lift(None, did, "appeal upheld")
        assert host.bucket.spool.drain()  # (uploaded in the background)
        assert s3b.objects[f"/b/p/alice/{image}"][0] == PNG and _in_bucket(s3b, "alice", bad)
    finally:
        srv.web.stop()
        s3.srv.shutdown()
        s3b.srv.shutdown()


class _BucketReader:
    """A reader of the bucket alone (no server): what `sync` fetches from a site's address."""

    def __init__(self, s3):
        self.s3 = s3

    def get(self, url, mutable=False):
        got = self.s3.objects.get("/b/p/" + url)
        return got[0] if got else None


def test_a_withheld_records_pack_has_a_stand_in(bucketed):
    """Older records are only in packs: withholding one record keeps the rest readable from
    the bucket, through a stand-in pack the bucket's catalog names in its place."""
    from coulomb import layout
    from coulomb.pack import CATALOG, make_catalog, make_pack, pack_path, read_catalog
    from coulomb.sync import packed_record

    s, _a, s3 = bucketed
    host, mod = s.roles["/host"], s.roles["/host"].mod
    bad = parse_object(_page(s, "the bad post")[len("post/"):-len(".html")])
    good = parse_object(_page(s, "hello world")[len("post/"):-len(".html")])
    recs = {o: host._file("alice", layout.obj(o)) for o in (bad, good)}
    d, pack = make_pack([("record", r) for r in recs.values()])
    entry = {"d": d, "size": len(pack), "view": "mine", "kind": "records", "first": min(recs), "last": max(recs)}
    site = host.kv.getc(host.NS, "site/alice")
    for path, data in ((pack_path(d), pack), (CATALOG, make_catalog([entry]))):
        host._write("alice", site, path, data)
        host._screen("alice", site, path, data)
    host._done("alice", site)
    assert packed_record(_BucketReader(s3), "alice/", good) == recs[good]

    did = mod.act(None, "withhold", "object", bad, "Rule 3")
    assert not _in_bucket(s3, "alice", pack_path(d))
    (pub,) = read_catalog(s3.objects["/b/p/alice/" + CATALOG][0])
    assert pub["d"] != d and _in_bucket(s3, "alice", pack_path(pub["d"]))
    reader = _BucketReader(s3)
    assert packed_record(reader, "alice/", good) == recs[good]  # (the rest of the pack: still there)
    assert packed_record(reader, "alice/", bad) is None
    assert host.serve("alice/" + pack_path(pub["d"]))[0] == 200  # (the server serves what the bucket has)
    assert read_catalog(host.serve("alice/" + CATALOG)[2])[0]["d"] == pub["d"]
    assert read_catalog(host.kv.get("site/alice", CATALOG))[0]["d"] == d  # (the store keeps what was written)

    # the site writes its catalog again: the bucket's copy still names the stand-in
    host._write("alice", site, CATALOG, make_catalog([entry]))
    assert read_catalog(s3.objects["/b/p/alice/" + CATALOG][0])[0]["d"] == pub["d"]

    mod.lift(None, did, "appeal upheld")
    assert _in_bucket(s3, "alice", pack_path(d)) and not _in_bucket(s3, "alice", pack_path(pub["d"]))
    assert read_catalog(s3.objects["/b/p/alice/" + CATALOG][0])[0]["d"] == d
    assert packed_record(_BucketReader(s3), "alice/", bad) == recs[bad]
    assert not list(host.kv.scan("standfor/alice")) and not list(host.kv.scan("standin/alice"))


def test_a_stand_in_goes_with_its_pack(bucketed):
    from coulomb import layout
    from coulomb.pack import CATALOG, make_catalog, make_pack, pack_path, read_catalog

    s, _a, s3 = bucketed
    host, mod = s.roles["/host"], s.roles["/host"].mod
    bad = parse_object(_page(s, "the bad post")[len("post/"):-len(".html")])
    good = parse_object(_page(s, "hello world")[len("post/"):-len(".html")])
    # (a blob of its own beside the records, so its stand-in is no pack the site wrote itself: when the
    # two posts went out in two rounds, the site's first pack held "hello world" alone, the same bytes)
    d, pack = make_pack([("record", host._file("alice", layout.obj(o))) for o in (bad, good)]
                        + [("blob", b"only in this test's pack")])
    entry = {"d": d, "size": len(pack), "view": "mine", "kind": "records", "first": min(bad, good), "last": max(bad, good)}
    site = host.kv.getc(host.NS, "site/alice")
    for path, data in ((pack_path(d), pack), (CATALOG, make_catalog([entry]))):
        host._write("alice", site, path, data)
        host._screen("alice", site, path, data)
    mod.act(None, "withhold", "object", bad, "Rule 3")
    (pub,) = read_catalog(s3.objects["/b/p/alice/" + CATALOG][0])
    assert _in_bucket(s3, "alice", pack_path(pub["d"]))
    host._write("alice", site, pack_path(d), None)  # (the site replaces the pack: its stand-in goes too)
    host._screen("alice", site, pack_path(d), None)
    assert not _in_bucket(s3, "alice", pack_path(pub["d"]))
    assert host.kv.get("standfor/alice", pack_path(d)) is None  # (the site's own snapshot pack keeps its own)
    assert host.kv.get("standin/alice", pack_path(pub["d"])) is None


def test_the_buckets_files_read_back_are_kept_a_while():
    from coulomb.host import ReadCache

    c = ReadCache(limit=10, file_max=4)
    c.put(("a", "1"), b"xxx")
    c.put(("a", "2"), b"yyy")
    c.put(("a", "big"), b"zzzzz")  # (too big to keep)
    assert c.get(("a", "1")) == b"xxx" and c.get(("a", "big")) is None
    c.put(("a", "3"), b"www")
    c.put(("a", "4"), b"vvv")  # (over the limit: the least recently read goes)
    assert c.get(("a", "2")) is None and c.get(("a", "1")) == b"xxx" and c.bytes == 9
    gen = c.gen
    c.drop(("a", "1"))
    c.put(("a", "1"), b"old", gen)  # (read before it was dropped: not put back)
    assert c.get(("a", "1")) is None and c.bytes == 6


def test_a_file_read_again_isnt_fetched_again(bucketed):
    s, _a, s3 = bucketed
    host = s.roles["/host"]
    path = _page(s, "hello world")
    host._recent.drop(("alice", path))

    def gets():
        return sum(1 for m, p in s3.requests if m == "GET" and p.endswith(path))

    before = gets()
    data = host._file("alice", path)
    assert host._file("alice", path) == data and gets() == before + 1
