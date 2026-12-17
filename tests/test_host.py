"""The content host (design C.L.1, layer 3): sites claimed by invite,
published through device-signed batches and a compare-and-swap head,
served at once at GET /s/<name>/, writable only by the identity's devices."""

import typing

import pytest

from coulomb import layout
from coulomb.crypto import SigningKey
from coulomb.host import Host, HostTarget, parse_invite, resolve_invite
from coulomb.kv import MemoryKV, open_kv
from coulomb.serve import invite_for, make_roles, respond
from coulomb.services import LocalNet, ServiceError, call
from coulomb.sync import ALL

from .test_dm import note

BASE = "https://svc.example/"


class Server:
    """The roles of one server, reachable by POST (LocalNet) and GET (fetcher)."""

    def __init__(self, world, kv=None, **host):
        self.key = SigningKey.generate()
        self.roles = make_roles(self.key, kv or MemoryKV(world.clock), world.fetcher, open=True, clock=world.clock,
                                public_url=BASE, **host)
        self.net = LocalNet({BASE + p.strip("/") + "/": s for p, s in self.roles.items()})
        self.host: Host = self.roles["/host"]
        self.world = world
        world.fetcher = Fetcher(self, world.fetcher)

    def invite(self, name=None):
        return resolve_invite(parse_invite(invite_for(self.roles, BASE, name)), self.world.fetcher)


class Fetcher:
    def __init__(self, server, inner):
        self.server, self.inner, self.log = server, inner, inner.log

    @property
    def mapping(self):
        return self.inner.mapping

    def get(self, url, mutable=False):
        if url.startswith(BASE):
            status, _, out = respond(self.server.roles, "GET", "/" + url[len(BASE):])
            return out if status == 200 else None
        return self.inner.get(url, mutable)


def target(srv, repo, inv=None, name=None):
    name = name or (inv or {}).get("name")
    return HostTarget({"url": BASE + "host/", "key": srv.key.public}, BASE + f"s/{name}/",
                      lambda: (SigningKey(repo.keys["publisher"]), repo.iid, repo.keys["wid"], repo.clock()), srv.net,
                      code=inv and inv["code"], name=name)


def hosted(world, srv, name, **kw):
    from coulomb.repo import Repo

    inv = srv.invite(name)
    repo, _ = Repo.new(world.tmp / "devices" / name, [BASE + f"s/{name}/"], clock=world.clock, **kw)
    repo.dm.ensure_devkeys()
    t = target(srv, repo, inv)
    repo.build()
    repo.publish(t)
    return repo, t


def test_invite_publish_and_read(world):
    srv = Server(world)
    inv = srv.invite("alice")
    assert inv["roles"]["inbox"] == BASE + "inbox/" and inv["url"] == BASE + "host/"
    a, _ = hosted(world, srv, "alice")
    status, headers, _ = respond(srv.roles, "GET", "/s/alice/" + layout.IDENTITY)
    assert status == 200 and headers["Cache-Control"] == "no-cache" and headers["Access-Control-Allow-Origin"] == "*"
    assert [s["name"] for s in srv.host.sites()] == ["alice"] and srv.host.sites()[0]["published"]
    # someone else follows alice straight from the host
    b = world.identity("bob")
    b.dm.ensure_devkeys()
    world.build_publish(b, "bob")
    b.follow(a.iid, [BASE + "s/alice/"], [ALL], private=True)
    b.sync(world.fetcher)
    assert b.store.envelope(a.iid) is not None
    # an invite fixed to a name that's been taken meanwhile is refused; an invite is used once
    svc = {"url": BASE + "host/", "key": srv.key.public}
    bob = (SigningKey(b.keys["publisher"]), b.iid, b.keys["wid"])
    with pytest.raises(ServiceError, match="taken"):
        call(srv.net, svc, "claim", {"device": bob[0].public, "code": inv["code"]}, (*bob, world.clock()))
    inv = srv.invite("bob")
    call(srv.net, svc, "claim", {"device": bob[0].public, "code": inv["code"]}, (*bob, world.clock()))
    c = world.identity("carol")
    carol = (SigningKey(c.keys["publisher"]), c.iid, c.keys["wid"], world.clock())
    with pytest.raises(ServiceError, match="isn't valid"):
        call(srv.net, svc, "claim", {"device": carol[0].public, "code": inv["code"]}, carol)


def test_messages_through_a_hosted_site(world):
    srv = Server(world)
    a, ta = hosted(world, srv, "alice")
    b, _ = hosted(world, srv, "bob")
    a.follow(b.iid, [BASE + "s/bob/"], [ALL], private=True)
    b.follow(a.iid, [BASE + "s/alice/"], [ALL], private=True)
    a.sync(world.fetcher)
    b.sync(world.fetcher)
    a.dm.send(b.iid, note("hosted hello"))
    a.build()
    a.publish(ta)
    b.sync(world.fetcher)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["hosted hello"]


def test_only_the_identity_writes(world):
    srv = Server(world)
    a, ta = hosted(world, srv, "alice")
    b, _ = hosted(world, srv, "bob")
    # bob's device, claiming to write alice's site: refused
    svc = {"url": BASE + "host/", "key": srv.key.public}
    with pytest.raises(ServiceError, match="not signed by an active device"):
        call(srv.net, svc, "apply", {"ops": [["put", "index.html", b"defaced"]]},
             (SigningKey(b.keys["publisher"]), a.iid, b.keys["wid"], world.clock()))
    # nor can a stale identity file roll alice back, or be deleted
    old = srv.host.kv.get("site/alice", layout.IDENTITY)
    a.set_services([{"kind": "inbox", "url": BASE + "inbox/", "key": srv.key.public}])
    a.build()
    a.publish(ta)
    assert srv.host.kv.get("site/alice", layout.IDENTITY) != old
    with pytest.raises(ServiceError, match="doesn't verify"):
        ta._call("apply", {"ops": [["put", layout.IDENTITY, old]]})
    with pytest.raises(ServiceError, match="can't be deleted"):
        ta._call("apply", {"ops": [["delete", layout.IDENTITY]]})
    with pytest.raises(ServiceError, match="bad operations"):
        ta._call("apply", {"ops": [["put", "../escape", b"x"]]})


def test_names_quota_head_cas_and_drop(world, tmp_path):
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock), quota=200_000)
    a, ta = hosted(world, srv, "alice")
    # the name is the invite's; one site per identity; taken names stay taken
    with pytest.raises(ValueError, match="taken"):
        srv.host.invite("alice")
    assert ta.claim()["name"] == "alice"  # (again: harmless)
    # compare-and-swap
    assert ta.put_if("x/head.cbor", b"1", None) and not ta.put_if("x/head.cbor", b"2", None)
    assert ta.put_if("x/head.cbor", b"2", b"1") and ta.read("x/head.cbor") == b"2"
    # quota
    with pytest.raises(ServiceError, match="full"):
        ta._call("apply", {"ops": [["put", "big.bin", bytes(300_000)]]})
    # an operator drops the site: the name and the identity are free again
    assert srv.host.drop("alice") and respond(srv.roles, "GET", "/s/alice/" + layout.IDENTITY)[0] == 404
    inv = srv.invite("alice")
    assert target(srv, a, inv).claim()["location"] == BASE + "s/alice/"


def test_open_signup_and_unnamed_invites(world):
    srv = Server(world, open_signup=True)
    from coulomb.repo import Repo

    r, _ = Repo.new(world.tmp / "devices" / "x", [BASE + "s/xavier/"], clock=world.clock)
    assert target(srv, r, None, "xavier").claim()["name"] == "xavier"  # no invite needed
    closed = Server(world)
    inv = closed.invite()  # any free name
    assert inv["name"] is None
    r2, _ = Repo.new(world.tmp / "devices" / "y", [BASE + "s/yolanda/"], clock=world.clock)
    assert target(closed, r2, inv, "yolanda").claim()["name"] == "yolanda"
    r3, _ = Repo.new(world.tmp / "devices" / "z", [BASE + "s/zed/"], clock=world.clock)
    with pytest.raises(ServiceError, match="isn't valid"):
        target(closed, r3, None, "zed").claim()


def test_http_serving(world):
    import io

    from coulomb.serve import wsgi_app

    srv = Server(world)
    hosted(world, srv, "alice")
    app = wsgi_app(srv.roles)
    got = []

    def start(status, headers):
        got.append((status, dict(headers)))

    body = b"".join(app({"REQUEST_METHOD": "GET", "PATH_INFO": "/s/alice/" + layout.IDENTITY,
                         "wsgi.input": io.BytesIO()}, start))
    assert got[-1][0] == "200 OK" and body
    app({"REQUEST_METHOD": "OPTIONS", "PATH_INFO": "/host", "wsgi.input": io.BytesIO()}, start)
    assert got[-1][0] == "204 No Content" and got[-1][1]["Access-Control-Allow-Origin"] == "*"
    app({"REQUEST_METHOD": "POST", "PATH_INFO": "/s/alice/x", "CONTENT_LENGTH": "0", "wsgi.input": io.BytesIO()},
        start)
    assert got[-1][0] == "405 Method Not Allowed"


def test_friends_set_up_from_invites_in_the_app(tmp_path):
    """The dev-server flow: the operator prints invites; each friend pastes
    one into the app and has a site, an inbox, prekeys, a sequencer and push."""
    from coulomb.kv import MemoryKV
    from coulomb.services import now_ms
    from coulomb_app.controller import Client

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            status, _, out = respond(roles, "GET", "/" + url[len(BASE):]) if url.startswith(BASE) else (404, {}, b"")
            return out if status == 200 else None

    key = SigningKey.generate()
    roles = make_roles(key, MemoryKV(now_ms), Web(), open=True, public_url=BASE)
    net = LocalNet({BASE + p.strip("/") + "/": s for p, s in roles.items()})

    clients, invites = {}, {}
    for name in ("alice", "bob"):
        c = Client(tmp_path / name, Web())
        c.service_net = net
        invites[name] = invite_for(roles, BASE, name)
        made = c.create_from_invite(name.title(), invites[name])
        assert made["location"] == BASE + f"s/{name}/"
        clients[name] = (c, made["id"])
    (alice, a), (bob, b) = clients["alice"], clients["bob"]
    eve = Client(tmp_path / "eve", Web())
    eve.service_net = net
    with pytest.raises(ServiceError, match="isn't valid|taken"):  # an invite works once
        eve.create_from_invite("Eve", invites["alice"])
    assert not eve.ids()  # nothing left behind
    assert {s["kind"] for s in alice.services(a)["services"]} == {"inbox", "prekeys", "sequencer"}
    assert alice.services(a)["push"]["url"] == BASE + "push/"
    for c, p in ((alice, a), (bob, b)):
        c.sync(p)
        c.flush()
    assert {s["name"] for s in roles["/host"].sites() if s["published"]} == {"alice", "bob"}
    alice.post(a, "hello from the host")
    alice.flush()
    bob.follow(b, alice.whoami(a)["identity"], BASE + "s/alice/")
    bob.sync(b)
    assert "hello from the host" in str(bob.timeline(b))
    alice.follow(a, bob.whoami(b)["identity"], BASE + "s/bob/")
    alice.sync(a)
    bob.send_message(b, alice.whoami(a)["identity"], "by alice's inbox on the server")
    alice.sync(a)
    assert [m["text"] for m in alice.conversation(a, bob.whoami(b)["identity"])] == ["by alice's inbox on the server"]


def test_a_copy_of_the_sites_as_files(world, tmp_path):
    """--sites-copy: every site as plain files in a folder, kept up to date as they're written,
    filled at startup with what was there before, and gone with a dropped site."""
    kv = open_kv(f"sqlite:///{tmp_path}/host.db", world.clock)
    srv = Server(world, kv=kv, copy=tmp_path / "copy")
    _, ta = hosted(world, srv, "alice")
    top = tmp_path / "copy" / "alice"
    assert (top / layout.IDENTITY).read_bytes() == srv.host._file("alice", layout.IDENTITY)
    ta.put("hello.html", b"<p>hi")
    ta.finish()
    assert (top / "hello.html").read_bytes() == b"<p>hi"
    ta.delete("hello.html")
    ta.finish()
    assert not (top / "hello.html").exists()
    # turned on later (or files that went astray): filled from what the host holds
    (top / layout.IDENTITY).unlink()
    (top / "stale.html").write_bytes(b"old")
    srv.host.copy_all()
    assert (top / layout.IDENTITY).exists() and not (top / "stale.html").exists()
    with pytest.raises(ValueError):
        srv.host.copy._path("alice", "../bob/x")
    srv.host.drop("alice")
    assert not top.exists()


def test_a_sites_byte_count_holds_with_writers_at_once(world, tmp_path, monkeypatch):
    """Two writes to one site at once (two processes, or two devices): neither's bytes are lost
    from the count the quota reads."""
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock))
    _, ta = hosted(world, srv, "alice")
    h = srv.host
    before = h.kv.getc(h.NS, "site/alice")["bytes"]
    real, once = h._done, []

    def interleaved(name, site, *a):  # (another writer finishes in between this one's read and its record)
        if not once:
            once.append(1)
            real(name, {"_delta": 1000})
        real(name, site, *a)

    monkeypatch.setattr(h, "_done", interleaved)
    ta._call("apply", {"ops": [["put", "x.bin", bytes(500)]]})
    assert h.kv.getc(h.NS, "site/alice")["bytes"] == before + 1000 + 500
