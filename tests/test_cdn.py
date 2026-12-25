"""A purging CDN in front of the content host (design C.L.3, item 7): the host
keeps what it serves at the edge (s-maxage) and purges exactly what each write
batch and each moderation decision changed; readers' head fetches share
windows of a few seconds, so a cache can answer them."""

import json

from coulomb import cdn, layout, transport
from coulomb.serve import respond

from .test_dm import note
from .test_host import BASE, Server, hosted


class Recorder:
    def __init__(self):
        self.urls, self.prefixes = [], []

    def purge(self, urls):
        self.urls += urls

    def purge_prefix(self, url):
        self.prefixes.append(url)


def site(world):
    rec = Recorder()
    srv = Server(world, cdn=cdn.Purges(rec, background=False))
    repo, t = hosted(world, srv, "alice")
    return srv, repo, t, rec


def test_writes_purge_what_changed(world):
    srv, _repo, t, rec = site(world)
    assert not any(layout.is_mutable(u) for u in rec.urls)  # (heads: a few seconds at the edge, never purged)
    assert not any("/coulomb/" in u for u in rec.urls)  # (new content-addressed files were never cached)
    rec.urls.clear()
    t.put("index.html", b"<p>hello")
    t.put("feed/2.html", b"<p>older")
    t.delete("feed/3.html")
    t.finish()
    base = BASE + "s/alice/"
    assert rec.urls == [base + "index.html", base, base + "feed/2.html", base + "feed/3.html"]

    _, headers, _ = respond(srv.roles, "GET", "/s/alice/index.html")
    assert headers["Cache-Control"] == "public, max-age=60, s-maxage=31536000"  # (browsers as before)
    _, headers, _ = respond(srv.roles, "GET", "/s/alice/" + layout.IDENTITY)
    assert headers["Cache-Control"] == f"public, max-age=0, s-maxage={layout.EDGE_HEAD_S}"


def test_moderation_and_drop_purge(world):
    srv, repo, t, rec = site(world)
    oid = repo.create(note("not allowed here"))
    repo.build()
    repo.publish(t)
    rec.urls.clear()
    mod = srv.host.mod
    mod.act(None, "withhold", "object", oid, "Rule 3")
    assert BASE + "s/alice/" + layout.obj(oid) in rec.urls  # (or the edge keeps serving what's withheld)
    mod.act(None, "suspend", "identity", repo.iid, "Rule 1")
    assert rec.prefixes == [BASE + "s/alice/"]
    srv.host.drop("alice")
    assert rec.prefixes == [BASE + "s/alice/"] * 2


def test_without_a_cdn_nothing_changes(world):
    srv = Server(world)
    hosted(world, srv, "alice")
    _, headers, _ = respond(srv.roles, "GET", "/s/alice/" + layout.IDENTITY)
    assert headers["Cache-Control"] == "no-cache"


def test_cloudflare_and_bunny_calls():
    sent = []

    def request(method, url, headers, body, timeout):
        sent.append((url, headers, body))
        return 200, b"{}"

    cf = cdn.from_spec("cloudflare:z1", "tok", request)
    cf.purge([f"https://s.example/a/{i}" for i in range(31)])
    cf.purge_prefix("https://s.example/a/")
    assert [json.loads(b) for _, _, b in sent] == [
        {"files": [f"https://s.example/a/{i}" for i in range(30)]}, {"files": ["https://s.example/a/30"]},
        {"prefixes": ["s.example/a/"]}]
    assert sent[0][0].endswith("/zones/z1/purge_cache") and sent[0][1]["Authorization"] == "Bearer tok"
    sent.clear()
    b = cdn.from_spec("bunny", "key", request)
    b.purge_prefix("https://s.example/a/")
    assert sent[0][0] == "https://api.bunny.net/purge?url=https%3A%2F%2Fs.example%2Fa%2F%2A&async=true"
    assert sent[0][1]["AccessKey"] == "key"


def test_purges_coalesce_and_never_fail_a_write():
    rec = Recorder()
    p = cdn.Purges(rec)
    p.urls(["https://s/a/1", "https://s/a/1", "https://s/b/1"])
    p.prefix("https://s/b/")
    p.flush()
    assert rec.prefixes == ["https://s/b/"] and rec.urls == ["https://s/a/1"]  # (covered by its prefix)

    class Down:
        def purge(self, urls):
            raise cdn.PurgeError("HTTP 503")

    logged = []
    q = cdn.Purges(Down(), background=False, log=logged.append)
    q.urls(["https://s/a/1"])
    assert logged and "503" in logged[0]

    many = Recorder()
    q = cdn.Purges(many, background=False)
    q._add([f"https://s/site{i % 3}/p{i}" for i in range(cdn.QUEUE_MAX + 1)], ())
    assert sorted(many.prefixes) == ["https://s/site0/", "https://s/site1/", "https://s/site2/"] and not many.urls


def test_head_fetches_share_windows(monkeypatch):
    got = []
    monkeypatch.setattr(transport, "http_fetch", lambda m, url, *a, **k: got.append(url) or (200, {}, b""))
    monkeypatch.setattr(transport.time, "time", lambda: 1_000_007.3)
    f = transport.HttpFetcher()
    f.get("https://s/a/head.cbor", mutable=True)
    f.get("https://s/a/page.html")
    window = layout.EDGE_HEAD_S * 1000
    assert got == [f"https://s/a/head.cbor?_={1_000_007_300 // window * window}", "https://s/a/page.html"]
