"""A circle's log service (design C.G.5, step 5 of C.G.9): the sequencer's halves as one API,
which a circle may use for one order of its roster steps, word of who posted, and wake-ups;
never needed: a member who can't reach it reads everything from the sites (C.G.7)."""

import pytest

from coulomb.circle import log_scope, post_key
from coulomb.codec import decode
from coulomb.crypto import SigningKey
from coulomb.services import LocalNet, LogService, ServiceError, call

from .test_circle import note, sync, texts
from .test_dm import friends

LOG = "https://log.example/"


@pytest.fixture
def logged(world):
    r = friends(world, "alice", "bob", "carol", "dave")
    net = LocalNet()
    svc = LogService(SigningKey.generate(), clock=world.clock)
    net.services[LOG] = svc
    for x in r.values():
        x.dm.net = net
    return r, net, svc, {"url": LOG, "key": svc.key.public}


def test_the_log_api_takes_the_current_posting_key_and_orders_steps(world):
    svc, net = LogService(SigningKey.generate(), clock=world.clock), LocalNet()
    net.services[LOG] = svc
    where = {"url": LOG, "key": svc.key.public}
    k1, k2 = post_key(b"1" * 32), post_key(b"2" * 32)
    scope = log_scope(b"c" * 16)

    def go(op, args, k):
        return call(net, where, op, {"scope": scope, **args}, signer=(k, world.clock()))

    go("log_open", {"key": k1.public}, k1)
    go("log_open", {"key": k1.public}, k1)  # (twice: no error)
    go("log_append", {"data": b"an item"}, k1)
    assert go("log_append", {"data": b"step 1", "after": 0, "next": k2.public}, k1) == {"seq": 1}
    with pytest.raises(ServiceError, match="conflict"):
        go("log_append", {"data": b"a step at the same time", "after": 0, "next": k1.public}, k2)
    with pytest.raises(ServiceError, match="signature"):
        go("log_append", {"data": b"from someone removed"}, k1)  # (the old key reads, can't post)
    got = go("log_read", {"after": 0}, k1)
    assert [e["data"] for e in got["entries"]] == [b"step 1"] and [i["data"] for i in got["items"]] == [b"an item"]
    assert go("log_read", {"after": 1, "cursor": got["items"][-1]["cursor"]}, k2)["items"] == []
    with pytest.raises(ServiceError):
        go("log_read", {"after": 0}, post_key(b"3" * 32))  # (never one of its keys)


def test_a_circle_with_a_log(world, logged):
    fam, net, svc, where = logged
    a, b, c, d = fam["alice"], fam["bob"], fam["carol"], fam["dave"]
    cid = a.circles.create("family")
    a.circles.add(cid, [b.iid], admin=True)
    a.circles.set_log(cid, where)
    sync(world, ["alice"], fam)
    assert b.circles.log(cid) == where
    scope = log_scope(cid)
    assert svc.kv.getc(svc.NS, "g/" + scope.hex()) is not None  # (opened by whoever got there first)

    # two admins at once: the log's order decides, the same for everyone
    a.circles.add(cid, [c.iid])
    a.circles.after_publish()  # (alice reaches the log first)
    b.circles.add(cid, [d.iid])
    b.circles.after_publish()
    sync(world, ["alice", "bob"], fam)
    sync(world, ["alice", "bob"], fam)
    heads = {r.circles.st["circles"][cid.hex()]["head"] for r in (a, b, c, d)}
    assert len(heads) == 1
    want = sorted([a.iid, b.iid, c.iid, d.iid])
    for r in (a, b, c, d):
        assert r.circles.roster(cid)["members"] == want  # (bob's step, redone after alice's)
    order = [decode(e["data"])["h"] for _, e in svc.entries(scope)]
    first = a.circles.st["circles"][cid.hex()]["lg"]["order"]
    assert order and all(first[h.hex()] == i + 1 for i, h in enumerate(order))

    # word of a new post: who to read first
    d.circles.seal(cid, note("hi all"))
    world.build_publish(d, "dave")
    d.circles.after_publish()
    a.circles.refresh()
    assert a.circles.due() == [d.iid] and a.circles.due() == []
    sync(world, ["dave"], fam)
    assert texts(a, cid) == ["hi all"]

    # someone removed can't post to the log any more (their key is the old epoch's)
    a.circles.remove(cid, [d.iid])
    sync(world, ["alice"], fam)
    sync(world, ["alice"], fam)
    old = d.circles.st["circles"][cid.hex()]
    k = old["keys"][old["head"].hex()]["k"]
    with pytest.raises(ServiceError, match="signature"):
        call(net, where, "log_append", {"scope": scope, "data": b"spam"}, signer=(post_key(k), world.clock()))


def test_a_member_who_cant_reach_the_log_reads_it_all_from_the_sites(world, logged):
    fam, net, _svc, where = logged
    a, b, c = fam["alice"], fam["bob"], fam["carol"]
    cid = a.circles.create("family")
    a.circles.set_log(cid, where)
    a.circles.add(cid, [b.iid, c.iid])

    class Down:
        def __call__(self, url, body):
            from coulomb.transport import FetchError

            raise FetchError("unreachable")

    c.dm.net = Down()  # (carol: static hosting only, no live server)
    sync(world, ["alice"], fam)
    c.circles.seal(cid, note("from a static site"))
    b.circles.seal(cid, note("from a server"))
    sync(world, ["carol", "bob"], fam)
    for r in (a, b, c):
        assert sorted(texts(r, cid)) == ["from a server", "from a static site"]
    assert c.circles.st["circles"][cid.hex()]["lg"]["out"]  # (waiting for when it can be reached)
    c.dm.net = net
    c.circles.after_publish()
    assert c.circles.st["circles"][cid.hex()]["lg"]["out"] == []


def test_wake_ups_from_the_log(world, logged):
    fam, net, svc, where = logged
    a, b = fam["alice"], fam["bob"]
    cid = a.circles.create("family")
    a.circles.set_log(cid, where)
    a.circles.add(cid, [b.iid])
    sync(world, ["alice"], fam)
    woken = []
    monkey = svc._wake_all
    svc._wake_all = lambda ns, prefix: woken.append(prefix) or monkey(ns, prefix)
    b.dm.wake_ref = lambda: {"url": "https://push.example/", "key": b"k" * 32, "token": b"t" * 16}
    b.circles.refresh()
    assert svc.kv.scanc(svc.NS, "w/" + log_scope(cid).hex() + "/")  # (bob's token, with the scope)
    a.circles.seal(cid, note("wake up"))
    a.circles.after_publish()
    assert woken


def test_a_circles_log_from_the_web(tmp_path):
    import re

    from .test_hosted import Server, _three

    s = Server(tmp_path)
    try:
        bs, ids = _three(s)
        a, b = bs["alice"], bs["bob"]
        _, page = a.post("/app/circles/create", name="Friends", back="/app/circles")
        cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
        members = f"/app/circle/{cid}/members"
        a.post("/app/circles/add", id=cid, pick=ids["bob"], history="1", back=members)
        _, page = a.get(members)
        assert "Use this server's log" in page and "name=on value=1>" in page
        _, page = a.post("/app/circles/log", id=cid, on="1", back=members)
        assert "name=on value=1 checked>" in page
        acct = s.web.accounts["alice"]
        assert acct.run(lambda: acct.p.circle(cid))["log"]
        s.web.sync_all(wait=True)
        b.post("/app/post", text="through the log", circle=cid, back=f"/app/circle/{cid}")
        s.web.sync_all(wait=True)
        assert "through the log" in a.get(f"/app/circle/{cid}")[1]
        seq = s.roles["/sequencer"]
        assert any(k.startswith("g/") for k, _ in seq.kv.scanc(seq.NS, "g/"))  # (the circle's scope, opened)
        assert "Use this server's log" not in b.get(members)[1]  # (admins only)
    finally:
        s.web.stop()
