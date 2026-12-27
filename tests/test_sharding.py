"""Several workers on one store (sharding, stage 1: coulomb.placement,
coulomb.router): each account held by one worker at a time, requests sent
to it, wake-ups between them."""

import asyncio
import threading

import pytest

from coulomb.crypto import SigningKey
from coulomb.kv import open_kv
from coulomb.loopback import LoopFetcher
from coulomb.placement import (
    FENCE_S,
    LEASE_S,
    Bus,
    NotOwner,
    Placement,
    live_workers,
    owner_of,
)
from coulomb.serve import make_roles
from coulomb.services import now_ms
from coulomb_app.hosted import Web

from .test_hosted import BASE, Browser, follow_by_name


@pytest.fixture
def kv(tmp_path):
    t = [1_000_000]
    store = open_kv(f"sqlite:///{tmp_path}/state.db", lambda: t[0])
    store.t = t
    return store


def test_one_worker_holds_an_account(kv, tmp_path):
    now = [0.0]
    a = Placement(kv, "a", "unix:/a", tmp_path / "locks", clock=lambda: now[0])
    b = Placement(kv, "b", "unix:/b", tmp_path / "locks", clock=lambda: now[0])
    assert set(live_workers(kv)) == {"a", "b"}
    a.claim("alice")
    a.claim("alice")  # (again: still its own)
    assert owner_of(kv, "alice") == "a" and kv.getc("place", "a/alice")["epoch"] == 1
    with pytest.raises(NotOwner) as e:
        b.claim("alice")
    assert e.value.owner == "a"
    a.release("alice")  # (unloaded there: anyone's next)
    assert owner_of(kv, "alice") is None
    b.claim("alice")
    assert owner_of(kv, "alice") == "b" and kv.getc("place", "a/alice")["epoch"] == 3

    # a worker whose heartbeat lapses is fenced off before its lease is gone, and then it's free
    a.claim("carol")
    now[0] += FENCE_S
    assert not a.ok()
    with pytest.raises(NotOwner):
        a.claim("dave")  # (it takes nothing new)
    kv.t[0] += LEASE_S * 1000
    b.beat()
    assert set(live_workers(kv)) == {"b"} and owner_of(kv, "carol") is None
    with pytest.raises(NotOwner) as e:  # (but its process still has the account open: the lock says so)
        b.claim("carol")
    assert e.value.owner is None
    a.release("carol")
    b.claim("carol")
    assert owner_of(kv, "carol") == "b"


def test_claims_at_once_one_wins(kv, tmp_path):
    workers = [Placement(kv, f"w{i}", f"unix:/{i}", tmp_path / "locks") for i in range(4)]
    won, start = [], threading.Barrier(len(workers))

    def go(p):
        start.wait()
        try:
            p.claim("alice")
            won.append(p.worker)
        except NotOwner:
            pass

    ts = [threading.Thread(target=go, args=(p,)) for p in workers]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(won) == 1 and owner_of(kv, "alice") == won[0]


def test_wake_ups_between_workers(kv):
    ms = [5_000_000]
    a, b = Bus(kv, "a", clock=lambda: ms[0]), Bus(kv, "b", clock=lambda: ms[0])
    a.publish("site", "alice")
    ms[0] += 10
    assert b.poll() == [("site", "alice")] and a.poll() == []  # (not its own)
    assert b.poll() == []  # (once)
    ms[0] += 1000
    b.publish("mailbox", "00ff")
    ms[0] += 1
    assert a.poll() == [("mailbox", "00ff")]


# --- two web front ends on one store and one folder, and a router between them --------------------


class Worker:
    def __init__(self, wid, key, kv, base):
        fetcher = LoopFetcher({}, BASE)
        self.roles = make_roles(key, kv, fetcher, open=True, public_url=BASE, open_signup=True)
        fetcher.roles = self.roles
        self.web = Web(self.roles, BASE, base, background=False,
                       placement=Placement(kv, wid, f"unix:/{wid}", base / "_owners"), bus=Bus(kv, wid))


class Cluster:
    """What the router does, in process: a request to the account's holder,
    or the next worker; a 421 sent on to the one it names."""

    def __init__(self, tmp_path):
        self.kv = open_kv(f"sqlite:///{tmp_path}/state.db", now_ms)
        key = SigningKey.generate()
        self.workers = {w: Worker(w, key, self.kv, tmp_path / "web") for w in ("1", "2")}
        self.roles, self.web, self.turn, self.seen = self.workers["1"].roles, self, 0, []

    def handle(self, method, path, body, headers):
        from coulomb.router import _account

        owner = owner_of(self.kv, _account(headers.get("cookie", "").encode()) or "")
        if owner is None:
            self.turn += 1
            owner = "12"[self.turn % 2]
        for _ in range(2):
            self.seen.append(owner)
            status, h, out = self.workers[owner].web.handle(method, path, body, headers)
            if status != 421:
                return status, h, out
            owner = h["X-Coulomb-Owner"]
        return 503, {}, b""

    def __getattr__(self, k):  # (the rest: any worker's)
        return getattr(self.workers["1"].web, k)

    def stop(self):
        for w in self.workers.values():
            w.web.stop()


def test_accounts_on_two_workers(tmp_path):
    c = Cluster(tmp_path)
    try:
        alice, bob = Browser(c), Browser(c)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        held = {n: owner_of(c.kv, n) for n in ("alice", "bob")}
        assert set(held.values()) == {"1", "2"}, (held, c.seen)  # (one each, in turn)
        assert alice.cookie.split("=", 1)[1].startswith("alice.")
        for n, w in held.items():
            assert n in c.workers[w].web.accounts and n not in c.workers["12"[w == "1"]].web.accounts

        # a request that lands at the other worker is sent on to the one that holds the account
        other = "12"[held["alice"] == "1"]
        status, h, _ = c.workers[other].web.handle("GET", "/app/", b"", {"cookie": alice.cookie})
        assert status == 421 and h["X-Coulomb-Owner"] == held["alice"]
        assert "alice" not in c.workers[other].web.accounts  # (nothing opened there)

        # following across workers: bob's post wakes alice's worker through the store
        follow_by_name(alice, "bob")
        bob.post("/app/post", text="from the other worker")
        a_web = c.workers[held["alice"]].web
        a_web.sync_due()  # (reads the wake-up)
        assert a_web.accounts["alice"].woken or a_web.accounts["alice"].syncing
        c.workers[held["alice"]].web.sync_all(wait=True)
        assert "from the other worker" in alice.get("/app/")[1]

        # signed out: let go, and the next sign-in may land anywhere
        alice.post("/app/logout")
        assert owner_of(c.kv, "alice") is None
        _, page = alice.post("/app/login", name="alice", password="correct horse")
        assert "Sign out" in page and owner_of(c.kv, "alice") in ("1", "2")

        # a cookie from before (the token alone) still works, and is given anew
        token = alice.cookie.split("=", 1)[1].split(".", 1)[1]
        old = Browser(c)
        old.cookie = f"coulomb_session={token}"
        _, page = old.get("/app/")
        assert "Sign out" in page and old.cookie.split("=", 1)[1] == f"alice.{token}"
    finally:
        c.stop()


def test_the_sign_in_limit_holds_across_workers(tmp_path):
    from coulomb_app import hosted

    c = Cluster(tmp_path)
    try:
        Browser(c).post("/app/signup", name="alice", password="correct horse")
        b = Browser(c)
        b.post("/app/logout")
        pages = [b.post("/app/login", name="alice", password="wrong")[1] for _ in range(hosted.TOO_MANY + 2)]
        assert sum("Too many tries" in p for p in pages) == 2  # (whichever worker each landed at)
        assert set(c.seen) == {"1", "2"}
    finally:
        c.stop()


def test_the_router_sends_requests_to_the_holder(kv, tmp_path):
    """The real router, over sockets, to two tiny workers."""
    from coulomb.router import Router

    got = []

    async def worker(name, path, reply):
        async def h(r, w):
            head = await r.readuntil(b"\r\n\r\n")
            got.append((name, head))
            w.write(reply(head))
            await w.drain()
            w.close()
        return await asyncio.start_unix_server(h, path)

    def ok(name):
        return lambda head: b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n" + name.encode()

    def to_a(head):
        return b"HTTP/1.0 421 Misdirected\r\nX-Coulomb-Owner: a\r\nContent-Length: 0\r\n\r\n"

    a_sock, b_sock = str(tmp_path / "a.sock"), str(tmp_path / "b.sock")
    for w, s in (("a", a_sock), ("b", b_sock)):
        kv.putc("place", "w/" + w, {"address": "unix:" + s, "sites": None}, 60_000)
    kv.putc("place", "a/alice", {"owner": "a", "epoch": 1})

    async def main():
        servers = [await worker("a", a_sock, ok("a")), await worker("b", b_sock, to_a)]
        r = Router(kv)
        r._choose = lambda ids: "b" if "b" in ids else ids[0]  # (a request for nobody's: to b, which says "a")
        srv = await asyncio.start_server(r.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]

        async def ask(cookie):
            rd, wr = await asyncio.open_connection("127.0.0.1", port)
            wr.write(b"GET /app/ HTTP/1.1\r\nHost: x\r\nCookie: " + cookie + b"\r\nX-Forwarded-For: 6.6.6.6\r\n\r\n")
            out = await rd.read()
            wr.close()
            return out

        held = await ask(b"coulomb_session=alice.tok")
        anyone = [await ask(b"coulomb_session=nobody.tok") for _ in range(2)]
        srv.close()
        for s in servers:
            s.close()
        return held, anyone

    held, anyone = asyncio.run(main())
    assert held.endswith(b"a")  # (alice's: to the worker holding her)
    assert all(x.endswith(b"a") for x in anyone)  # (b said "a has it": sent on there)
    assert got[0][0] == "a" and b"X-Forwarded-For: 127.0.0.1" in got[0][1] and b"6.6.6.6" not in got[0][1]
    assert [n for n, _ in got] == ["a", "b", "a", "b", "a"]  # (alice's straight to a; the others via b)


def test_one_worker_holds_the_aggregation_roles(kv, tmp_path):
    """--workers with aggregation: one worker holds them (as it holds an account) and runs them;
    the others answer their requests 421 with the holder; another takes over when it stops."""
    from types import SimpleNamespace

    from coulomb.serve import AggHolder, _agg_elsewhere

    now = [0.0]
    started = []

    def worker(name):
        place = Placement(kv, name, "unix:/" + name, tmp_path / "locks", clock=lambda: now[0])
        agg = SimpleNamespace(start=lambda: started.append(name))
        return place, AggHolder(place, agg), {"/query": SimpleNamespace(kind="query", agg=agg),
                                              "/cache": SimpleNamespace(kind="cache", agg=agg)}

    pa, ha, ra = worker("a")
    _pb, hb, rb = worker("b")
    assert ha.tick() and not hb.tick() and started == ["a"]  # (a got there first: only a runs them)
    assert _agg_elsewhere(ra, "/query") is None and _agg_elsewhere(rb, "/app/") is None
    status, headers, _ = _agg_elsewhere(rb, "/query")
    assert status == 421 and headers["X-Coulomb-Owner"] == "a"
    assert _agg_elsewhere(rb, "/c/abc/x.cbor")[0] == 421

    # a stops: its lease lapses; b takes them and starts them
    pa.release("~aggregate")
    assert hb.tick() and started == ["a", "b"] and _agg_elsewhere(rb, "/query") is None
    assert hb.tick() and started == ["a", "b"]  # (once)


def test_the_router_sends_aggregation_to_its_holder(kv, tmp_path):
    from coulomb.router import Router

    kv.putc("place", "w/a", {"address": "unix:/a", "sites": None}, 60_000)
    kv.putc("place", "w/b", {"address": "unix:/b", "sites": None}, 60_000)
    kv.putc("place", "a/~aggregate", {"owner": "b", "epoch": 1})
    r = Router(kv)
    r._choose = lambda ids: "a"
    assert r.pick("~aggregate") == ("b", "unix:/b") and r.pick(None) == ("a", "unix:/a")

    # over sockets: /query to b, whatever the cookie says; /app/ to anyone
    got = []

    async def main():
        async def worker(name, path):
            async def h(rd, wr):
                got.append((name, (await rd.readuntil(b"\r\n\r\n")).split(b" ")[1]))
                wr.write(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n")
                await wr.drain()
                wr.close()
            return await asyncio.start_unix_server(h, path)

        socks = {w: str(tmp_path / f"{w}.sock") for w in "ab"}
        for w, s in socks.items():
            kv.putc("place", "w/" + w, {"address": "unix:" + s, "sites": None}, 60_000)
        servers = [await worker(w, s) for w, s in socks.items()]
        srv = await asyncio.start_server(r.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        for path in (b"/query", b"/app/", b"/c/x/y"):
            rd, wr = await asyncio.open_connection("127.0.0.1", port)
            wr.write(b"GET " + path + b" HTTP/1.1\r\nHost: x\r\nCookie: coulomb_session=nobody.t\r\n\r\n")
            await rd.read()
            wr.close()
        srv.close()
        for s in servers:
            s.close()

    asyncio.run(main())
    assert got == [("b", b"/query"), ("a", b"/app/"), ("b", b"/c/x/y")]
