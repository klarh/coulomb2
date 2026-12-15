"""A server's accounts don't keep a copy of what's big of what they've published (images,
packs, the rendered site): the host has it (`Store.leave_at_home`), and the bucket is the
only copy when there is one. Backups are
shallow or deep (`backup --deep`), and an account's file is whole all the same."""

from __future__ import annotations

import re
import sqlite3
import tarfile
import urllib.parse

from coulomb import layout, serve
from coulomb.codec import decode
from coulomb.ids import owner_of, parse_object
from coulomb.store import Store

from .test_backup import _repo, disk_server
from .test_hosted import PNG, Browser, FakeS3, follow_by_name


def _kept(repo):
    """What the repository still has in its folder of what it leaves at home once published."""
    files, st = repo / "files", Store(str(repo / "index.sqlite"))
    try:
        return [p.relative_to(files).as_posix() for p in files.rglob("*")
                if p.is_file() and not p.name.endswith(".tmp") and st.may_leave(p.relative_to(files).as_posix())]
    finally:
        st.db.close()


def _image(page):
    """A page's first image, through /app/media/."""
    return re.search(r"/app/media/[^'\"]+", page).group(0)


def _bucket_image(page, s3):
    """A page's first image at the sites' address, read the way a browser would: from the bucket."""
    url = re.search(r"<img[^>]+src=[\"'](https://sites\.test/[^\"']+)", page).group(1)
    return s3.objects["/b/p/" + url[len("https://sites.test/"):]][0]


def test_an_account_leaves_what_it_published_at_home(tmp_path):
    d = tmp_path / "d"
    srv = disk_server(d)
    try:
        alice, bob = Browser(srv), Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(bob, "alice")
        alice.post("/app/post", text="a picture", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        repo = _repo(d / "web", "alice")
        assert _kept(repo) == []  # (nothing of its own published but heads and the like)
        db = sqlite3.connect(repo / "index.sqlite")
        home = [p for (p,) in db.execute("SELECT path FROM at_home")]
        db.close()
        assert any(p.startswith(layout.ROOT + "o/") for p in home) and any(not p.startswith(layout.ROOT) for p in home)
        page = alice.get("/app/")[1]
        assert "a picture" in page and alice.get(_image(page))[1] == PNG  # (read from home)
        alice.post("/app/post", text="and another", back="/app/")
        srv.web.sync_all(wait=True)
        page = bob.get("/app/")[1]
        assert "a picture" in page and "and another" in page
        assert bob.get(_image(page))[1] == PNG
        bob_files = _repo(d / "web", "bob") / "files"
        assert not any(p.read_bytes() == PNG for p in bob_files.rglob("*") if p.is_file())  # (same server: no copy)
    finally:
        srv.web.stop()
    srv = disk_server(d)  # (opened again: still read from home)
    try:
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        page = alice.get("/app/")[1]
        assert "a picture" in page and alice.get(_image(page))[1] == PNG

        # deleted: gone from home too
        img = parse_object(urllib.parse.unquote(_image(page).rsplit("/", 1)[1]))
        host = srv.roles["/host"]
        assert host.own_file("alice", owner_of(img), layout.obj(img)) == PNG
        ids = re.findall(r"name=id value='([^']+)'", page)
        for pid in dict.fromkeys(ids):
            alice.post("/app/delete", id=pid, back="/app/")
        srv.web.sync_all(wait=True)
        assert "a picture" not in alice.get("/app/")[1]
        assert host.own_file("alice", owner_of(img), layout.obj(img)) is None
    finally:
        srv.web.stop()


def _bucket_server(d, s3, monkeypatch):
    monkeypatch.setenv("COULOMB_S3_KEY", "AK")
    monkeypatch.setenv("COULOMB_S3_SECRET", "SK")
    return disk_server(d, *_bucket(s3))


def _bucket(s3):
    return ["--sites-s3", f"{s3.url}/b/p", "--sites-url", "https://sites.test/"]


def test_a_deep_backup_has_the_buckets_files(tmp_path, monkeypatch):
    s3 = FakeS3()
    old = tmp_path / "old"
    srv = _bucket_server(old, s3, monkeypatch)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        alice.post("/app/post", text="in the bucket", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        assert _kept(_repo(old / "web", "alice")) == []
        assert any(v[0] == PNG for v in s3.objects.values())  # (the only copy)
    finally:
        srv.web.stop()
    shallow, deep = tmp_path / "shallow.tar.gz", tmp_path / "deep.tar.gz"
    assert serve.data(["backup", str(shallow), "--dev", str(old), "--sites-s3", f"{s3.url}/b/p"]) == 0
    assert serve.data(["backup", str(deep), "--dev", str(old), "--sites-s3", f"{s3.url}/b/p", "--deep"]) == 0
    with tarfile.open(shallow) as t:
        assert not any(n.startswith("bucket/") for n in t.getnames())
    with tarfile.open(deep) as t:
        names = t.getnames()
        assert any(n.startswith("bucket/alice/coulomb/o/") for n in names)
        assert any(t.extractfile(n).read() == PNG for n in names if n.startswith("bucket/"))

    # into a server without a bucket: the sites' files go into its store
    new = tmp_path / "new"
    assert serve.data(["restore", str(deep), "--dev", str(new)]) == 0
    srv = disk_server(new)
    try:
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        page = alice.get("/app/")[1]
        assert "in the bucket" in page and alice.get(_image(page))[1] == PNG
        assert b"in the bucket" in serve.respond(srv.roles, "GET", "/s/alice/")[2]
    finally:
        srv.web.stop()

    # into another bucket
    s3b = FakeS3()
    assert serve.data(["restore", str(deep), "--dev", str(tmp_path / "new2"), "--sites-s3", f"{s3b.url}/b/p"]) == 0
    assert any(v[0] == PNG for v in s3b.objects.values())
    srv = _bucket_server(tmp_path / "new2", s3b, monkeypatch)
    try:
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        page = alice.get("/app/")[1]
        assert "in the bucket" in page and _bucket_image(page, s3b) == PNG
    finally:
        srv.web.stop()


def test_an_accounts_file_is_whole(tmp_path, monkeypatch):
    """export-archives, with the server stopped: what's at home comes from the bucket."""
    s3 = FakeS3()
    old = tmp_path / "old"
    srv = _bucket_server(old, s3, monkeypatch)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        alice.post("/app/post", text="moving", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
    finally:
        srv.web.stop()
    out = tmp_path / "out"
    assert serve.data(["export-archives", str(out), "--dev", str(old), "--sites-s3", f"{s3.url}/b/p"]) == 0
    content = decode(decode((out / "alice.account").read_bytes())["plain"])
    files = content["account"]["files"]
    assert any(v == PNG for k, v in files.items() if "/files/coulomb/o/" in k)
    index = next(v for k, v in files.items() if k.endswith("device/index.sqlite"))
    (tmp_path / "i.sqlite").write_bytes(index)
    assert sqlite3.connect(tmp_path / "i.sqlite").execute("SELECT COUNT(*) FROM at_home").fetchone()[0] == 0


def test_a_live_backup_has_what_was_left_at_home_meanwhile(tmp_path, monkeypatch):
    """Published and left at home after the store was copied, before the account was: the
    store's copy doesn't have it, so the backup has it with the account."""
    from coulomb import backup

    old, out = tmp_path / "old", tmp_path / "live.tar.gz"
    srv = disk_server(old)
    alice = Browser(srv)
    alice.post("/app/signup", name="alice", password="correct horse")
    alice.post("/app/post", text="before", back="/app/")
    srv.web.sync_all(wait=True)

    def meanwhile():
        alice.post("/app/post", text="meanwhile", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        assert _kept(_repo(old / "web", "alice")) == []  # (left at home already)

    monkeypatch.setattr(backup, "_after_store", meanwhile)
    assert serve.data(["backup", str(out), "--dev", str(old), "--live"]) == 0
    srv.web.stop()
    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    srv = disk_server(new)
    try:
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        page = alice.get("/app/")[1]
        assert "meanwhile" in page and alice.get(_image(page))[1] == PNG
        srv.web.sync_all(wait=True)  # (and its site has it again)
        img = parse_object(urllib.parse.unquote(_image(page).rsplit("/", 1)[1]))
        assert srv.roles["/host"].own_file("alice", owner_of(img), layout.obj(img)) == PNG
    finally:
        srv.web.stop()


def test_withheld_stays_hidden_but_from_its_owner(tmp_path):
    """Moderation withholds an image left at home: its owner's account still reads it (her
    file has it), nobody else does -- not other accounts here, not the site's readers."""
    d = tmp_path / "d"
    srv = disk_server(d)
    try:
        alice, bob = Browser(srv), Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(bob, "alice")
        alice.post("/app/post", text="a picture", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        page = alice.get("/app/")[1]
        media = _image(page)
        img = parse_object(urllib.parse.unquote(media.rsplit("/", 1)[1]))
        host = srv.roles["/host"]
        host.mod.act(None, "withhold", "object", img, "Rule 3")
        assert Browser(srv).get("/s/alice/" + layout.obj(img))[0] == 451
        acct = srv.web.accounts["alice"]  # (her account reads it: her own, for her file)
        assert acct.run(lambda: acct.p.repo.store.get_object(img)) == PNG
        status, body = bob.get(media)
        assert status != 200 and body != PNG
        assert not any(p.read_bytes() == PNG for p in (_repo(d / "web", "bob") / "files").rglob("*") if p.is_file())
        # the bypass is the account's own site's only
        assert host.own_file("bob", owner_of(img), layout.obj(img)) is None
        assert srv.web._client("bob").home_files(owner_of(img))(layout.obj(img)) is None
        assert host.own_file("alice", owner_of(img), layout.obj(img)) == PNG
    finally:
        srv.web.stop()


def test_a_live_restore_sends_only_what_its_site_lacks(tmp_path, monkeypatch):
    """Restored from a live backup, an account sends its site only what the store's copy
    didn't have yet -- not everything again, and nothing of what's at home."""
    from coulomb import backup
    from coulomb.host import HostTarget

    old, out = tmp_path / "old", tmp_path / "live.tar.gz"
    srv = disk_server(old)
    alice = Browser(srv)
    alice.post("/app/signup", name="alice", password="correct horse")
    for i in range(6):
        alice.post("/app/post", text=f"before {i}", files=[("d.png", PNG)] if i == 0 else None, alt="x", back="/app/")
    srv.web.sync_all(wait=True)

    def meanwhile():
        alice.post("/app/post", text="meanwhile", back="/app/")
        srv.web.sync_all(wait=True)

    monkeypatch.setattr(backup, "_after_store", meanwhile)
    assert serve.data(["backup", str(out), "--dev", str(old), "--live"]) == 0
    srv.web.stop()
    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    sent = []
    real = HostTarget.put
    monkeypatch.setattr(HostTarget, "put", lambda self, path, data: (sent.append(path), real(self, path, data))[1])
    srv = disk_server(new)
    try:
        alice = Browser(srv)
        alice.post("/app/login", name="alice", password="correct horse")
        srv.web.sync_all(wait=True)
        assert sent and len(sent) < 40, sent  # (not the whole site again)
        page = alice.get("/app/")[1]
        assert "meanwhile" in page and "before 0" in Browser(srv).get("/s/alice/")[1] + page
        import sys
        print("SENT", sent, file=sys.stderr)
        assert b"meanwhile" in serve.respond(srv.roles, "GET", "/s/alice/")[2]
        assert alice.get(_image(page))[1] == PNG
    finally:
        srv.web.stop()


def test_browsers_load_images_from_the_sites_address(tmp_path):
    """Sites in a bucket: pages show public images straight from the sites' address (the
    bucket, or the CDN), allowed by the page's CSP; what's withheld, sealed or not published
    there yet goes through /app/media/ as before."""
    from coulomb.serve import respond
    from coulomb.transport import S3Target

    from .test_hosted import Server

    s3 = FakeS3()
    srv = Server(tmp_path, sites_url="https://sites.test/", bucket=S3Target(s3.url, "b", "AK", "SK", prefix="p/"))
    try:
        alice, bob = Browser(srv), Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(bob, "alice")
        alice.post("/app/post", text="a picture", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        _, headers, body = respond(srv.roles, "GET", "/app/", b"", {"cookie": bob.cookie}, srv.web)
        page = body.decode()
        src = re.search(r"<img[^>]+src=[\"'](https://sites\.test/[^\"']+)", page)
        assert src and src.group(1).startswith("https://sites.test/alice/coulomb/o/")
        assert "img-src 'self' data: blob: https://sites.test;" in headers["Content-Security-Policy"]
        key = "/b/p/" + src.group(1)[len("https://sites.test/"):]
        assert s3.objects[key][0] == PNG and s3.objects[key][2] == "image/png"
        # withheld: not from the bucket's address (and not shown to others at all)
        alice_page = alice.get("/app/")[1]
        assert src.group(1) in alice_page  # (her own too)
        host = srv.roles["/host"]
        name, path = "alice", src.group(1)[len("https://sites.test/alice/"):]
        assert host.has_file(name, path)
        oid = next(parse_object(urllib.parse.unquote(m)) for m in re.findall(r"/app/post/([^'\"#?/]+)", alice_page))
        host.mod.act(None, "withhold", "object", oid, "Rule 3")
        assert host.withheld(name, path)
        assert src.group(1) not in alice.get("/app/")[1] and src.group(1) not in bob.get("/app/")[1]
    finally:
        srv.web.stop()
        s3.srv.shutdown()


def test_without_a_sites_address_images_go_through_the_server(tmp_path):
    from coulomb.serve import respond

    from .test_hosted import Server

    srv = Server(tmp_path)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        alice.post("/app/post", text="a picture", files=[("d.png", PNG)], alt="a dot", back="/app/")
        srv.web.sync_all(wait=True)
        _, headers, body = respond(srv.roles, "GET", "/app/", b"", {"cookie": alice.cookie}, srv.web)
        assert "/app/media/" in body.decode() and "img-src 'self' data: blob:;" in headers["Content-Security-Policy"]
    finally:
        srv.web.stop()


def test_publishing_after_the_page(tmp_path):
    """A server publishes an action's changes after its page is served (publish_delay): the
    page shows them at once; the site has them a moment later, several actions in a round;
    and stopping the server publishes what's still to go."""
    import time

    from coulomb import metrics
    from coulomb.serve import respond

    from .test_hosted import Server

    class Later(Server):
        def _web(self):
            from coulomb_app.hosted import Web

            return Web(self.roles, self.public, self.tmp / "web", self.remember, background=False, apps=self.apps,
                       publish_delay=self.delay)

    Later.delay = 1.0
    srv = Later(tmp_path)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        time.sleep(0.5)
        before = sum(v for n, _, v in metrics.snapshot()["counters"] if n == "publish.rounds")
        for i in range(3):
            _, page = alice.post("/app/post", text=f"quick {i}", back="/app/")
            assert f"quick {i}" in page  # (its own page has it at once)
        assert b"quick 2" not in respond(srv.roles, "GET", "/s/alice/")[2]  # (not published yet)
        deadline = time.time() + 10
        while b"quick 2" not in respond(srv.roles, "GET", "/s/alice/")[2] and time.time() < deadline:
            time.sleep(0.05)
        host = srv.roles["/host"]  # (every post's page: the front page may hold only the newest, by its paging)
        posts = b"".join(host._file("alice", p) for p in host._paths("alice") if p.startswith("post/"))
        assert all(f"quick {i}".encode() in posts for i in range(3))
        rounds = sum(v for n, _, v in metrics.snapshot()["counters"] if n == "publish.rounds") - before
        assert 1 <= rounds <= 2  # (the three in one round, or two)
    finally:
        srv.web.stop()

    Later.delay = 60  # (stopped before it's due: published as it stops)
    srv = Later(tmp_path / "b")
    alice = Browser(srv)
    alice.post("/app/signup", name="alice", password="correct horse")
    alice.post("/app/post", text="just before the restart", back="/app/")
    assert b"just before the restart" not in respond(srv.roles, "GET", "/s/alice/")[2]
    srv.web.stop()
    assert b"just before the restart" in respond(srv.roles, "GET", "/s/alice/")[2]
