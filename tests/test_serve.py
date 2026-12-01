"""Deploying the live services (design C.L.2): the key-value store behind
them, one server serving many identities that enroll themselves, several
processes sharing one store, restarts, and the WSGI app."""

import io

import pytest

from coulomb.codec import decode, encode
from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV, open_kv
from coulomb.serve import make_roles, wsgi_app
from coulomb.services import LocalNet, Sequencer, ServiceError, call, signed_by

from .test_dm import friends, note

SVC = "https://svc.example/"


@pytest.fixture(params=["memory", "sqlite"])
def kv(request, tmp_path):
    t = [1000]
    store = MemoryKV(lambda: t[0]) if request.param == "memory" else open_kv(f"sqlite:///{tmp_path}/kv.db",
                                                                             lambda: t[0])
    store.t = t
    return store


def test_kv_operations(kv):
    kv.put("a", "x/1", b"one")
    kv.putc("a", "x/2", {"n": 2})
    kv.put("a", "y", b"other")
    kv.put("b", "x/1", b"elsewhere")
    assert kv.get("a", "x/1") == b"one" and kv.getc("a", "x/2") == {"n": 2} and kv.get("a", "nope") is None
    assert [k for k, _ in kv.scan("a", "x/")] == ["x/1", "x/2"] and kv.count("a", "x/") == 2
    assert [k for k, _ in kv.scan("a", "x/", after="x/1")] == ["x/2"]
    assert [k for k, _ in kv.scan("a", limit=1)] == ["x/1"]
    assert not kv.add("a", "x/1", b"again") and kv.get("a", "x/1") == b"one"
    assert kv.delete("a", "x/1") and not kv.delete("a", "x/1")
    kv.put("a", "brief", b"soon gone", ttl_ms=50)
    assert kv.get("a", "brief") == b"soon gone"
    kv.t[0] += 51
    assert kv.get("a", "brief") is None and kv.count("a", "brief") == 0 and not kv.delete("a", "brief")
    assert kv.add("a", "brief", b"back")  # an expired key is absent


def test_two_processes_share_one_store(tmp_path):
    """Two server processes on one SQLite file: a sequencer's next entry is
    claimed atomically, so racing posts can't both win."""
    t = [10_000]
    kv1, kv2 = (open_kv(f"sqlite:///{tmp_path}/s.db", lambda: t[0]) for _ in range(2))
    key = SigningKey.generate()
    s1, s2 = Sequencer(key, kv1, lambda: t[0]), Sequencer(key, kv2, lambda: t[0])
    net = LocalNet({"https://one/": s1, "https://two/": s2})
    post = SigningKey.generate()
    gid = bytes(16)
    one, two = {"url": "https://one/", "key": key.public}, {"url": "https://two/", "key": key.public}
    call(net, one, "create", {"group": gid, "key": post.public}, (post, t[0]))
    assert call(net, two, "post", {"group": gid, "after": 0, "data": b"a"}, (post, t[0]))["seq"] == 1
    with pytest.raises(ServiceError, match="conflict"):
        call(net, one, "post", {"group": gid, "after": 0, "data": b"b"}, (post, t[0]))
    assert [e["data"] for e in call(net, one, "fetch", {"group": gid, "after": 0}, (post, t[0]))] == [b"a"]
    # a request replayed to the other process is refused too (nonces are in the store)
    body = encode(signed_by(post, "fetch", {"group": gid, "after": 0}, t[0]))
    assert b"error" not in s1.handle(body)[:12] and b"replayed" in s2.handle(body)


def test_one_server_many_identities_enrolling_themselves(world, tmp_path):
    r = friends(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    key = SigningKey.generate()
    roles = make_roles(key, open_kv(f"sqlite:///{tmp_path}/srv.db", world.clock), world.fetcher,
                       ("inbox", "prekeys"), open=True, clock=world.clock)
    net = LocalNet({SVC + path.strip("/") + "/": svc for path, svc in roles.items()})
    for name, x in (("alice", a), ("bob", b)):  # carol lists no services
        x.dm.net = net
        x.set_services([{"kind": "inbox", "url": SVC + "inbox/", "key": key.public},
                        {"kind": "prekeys", "url": SVC + "prekeys/", "key": key.public}])
        world.build_publish(x, name)
    c.dm.net = net
    for x in (a, b, c):
        x.sync(world.fetcher)
    # each enrolls on first use (stocking prekeys), with no operator step
    assert a.dm.replenish_prekeys() == 20 and b.dm.replenish_prekeys() == 20
    inbox = roles["/inbox"]
    assert {k for k, _ in inbox.kv.scan("tenants")} == {a.iid.hex(), b.iid.hex()}
    a.dm.send(b.iid, note("to bob, by his inbox"))
    c.dm.send(a.iid, note("to alice, by hers"))
    assert inbox.items(b.iid) and inbox.items(a.iid)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["to bob, by his inbox"]
    assert [x["inner"]["text"] for x in a.dm.receive([b.iid, c.iid])] == ["to alice, by hers"]
    assert inbox.items(a.iid) == {} == inbox.items(b.iid)

    # an identity that doesn't list the server can't enroll; a closed server takes none
    dev = (SigningKey(c.keys["publisher"]), c.iid, c.keys["wid"], world.clock())
    with pytest.raises(ServiceError, match="doesn't list this service"):
        call(net, {"url": SVC + "inbox/", "key": key.public}, "enroll", {"locations": [world.url("carol")]}, dev)
    closed = make_roles(key, MemoryKV(world.clock), world.fetcher, ("inbox",), clock=world.clock)["/inbox"]
    with pytest.raises(ServiceError, match="doesn't take new identities"):
        call(LocalNet({"u": closed}), {"url": "u", "key": key.public}, "enroll",
             {"locations": [world.url("alice")]}, (SigningKey(a.keys["publisher"]), a.iid, a.keys["wid"], world.clock()))

    # a restart (a new process on the same store) keeps tenants and waiting items
    a.dm.send(b.iid, note("across a restart"))
    again = make_roles(key, open_kv(f"sqlite:///{tmp_path}/srv.db", world.clock), world.fetcher,
                       ("inbox", "prekeys"), open=True, clock=world.clock)
    net.services.update({SVC + path.strip("/") + "/": svc for path, svc in again.items()})
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["across a restart"]


def test_wsgi_app_routes_roles(world):
    key = SigningKey.generate()
    roles = make_roles(key, MemoryKV(world.clock), world.fetcher, ("sequencer", "witness"), clock=world.clock)
    app = wsgi_app(roles)
    post = SigningKey.generate()
    body = encode(signed_by(post, "create", {"group": bytes(16), "key": post.public}, world.clock()))
    status = []

    def start(s, headers):
        status.append(s)

    out = b"".join(app({"REQUEST_METHOD": "POST", "PATH_INFO": "/sequencer", "CONTENT_LENGTH": str(len(body)),
                        "wsgi.input": io.BytesIO(body)}, start))
    assert status[-1] == "200 OK" and decode(out)["result"] == {"seq": 0, "chain": bytes(32)}
    app({"REQUEST_METHOD": "POST", "PATH_INFO": "/inbox", "CONTENT_LENGTH": "0", "wsgi.input": io.BytesIO()}, start)
    assert status[-1] == "404 Not Found"  # not a role of this server
    app({"REQUEST_METHOD": "GET", "PATH_INFO": "/sequencer"}, start)
    assert status[-1] == "405 Method Not Allowed"
