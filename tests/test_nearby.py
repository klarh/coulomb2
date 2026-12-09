"""A part with a live service of its own (design C.X.11): nearby, through a
presence service that keeps short-lived signed statements -- never the
sites -- and answers only those who've said where they are."""

import pytest

from coulomb.app import App
from coulomb.crypto import SigningKey
from coulomb.services import LocalNet, ServiceError, call
from nearby import attach
from nearby.geo import around, encode
from nearby.service import Presence

URL = "https://presence.example/"
PARIS, NEAR_PARIS, LYON = (48.8566, 2.3522), (48.87, 2.36), (45.764, 4.8357)


@pytest.fixture
def town(world):
    net, svc = LocalNet(), Presence(SigningKey.generate(), world.fetcher, clock=world.clock)
    net.services[URL] = svc
    service = {"url": URL, "key": svc.key.public}
    out = {}
    for name in ("alice", "bob", "carol"):
        repo = world.identity(name)
        world.build_publish(repo, name)
        app = App(repo, world.fetcher)
        repo.dm.net = net
        out[name] = attach(app, service)
    return world, out, svc


def test_whos_near(town):
    world, n, _ = town
    with pytest.raises(ServiceError, match="where you are first"):
        n["alice"].around(*PARIS)  # (only those who say where they are may ask)
    n["alice"].share(*PARIS, hours=1)
    n["bob"].share(*NEAR_PARIS, hours=1)
    n["carol"].share(*LYON, hours=1)
    got = n["bob"].around(*NEAR_PARIS)
    assert [(r["identity"], r["km"]) for r in got] == [(n["alice"].app.me, 2.0)]  # (in bands; not carol, far away)
    assert all(world.tmp.joinpath("hosts", name).exists() for name in ("alice", "bob"))
    for name in ("alice", "bob"):  # (nothing of it on their sites)
        site = b"".join(f.read_bytes() for f in world.tmp.joinpath("hosts", name).rglob("*") if f.is_file())
        assert b"nearby" not in site and encode(*PARIS, 5).encode() not in site

    n["alice"].stop()
    assert n["bob"].around(*NEAR_PARIS) == []
    n["alice"].share(*PARIS, hours=1)
    world.clock.t += 2 * 3_600_000  # (past what they said: gone)
    n["bob"].share(*NEAR_PARIS, hours=1)
    assert n["bob"].around(*NEAR_PARIS) == []


def test_the_service_cant_make_one_up(town):
    _, n, svc = town
    n["alice"].share(*PARIS, hours=1)
    n["bob"].share(*NEAR_PARIS, hours=1)
    cell = encode(*PARIS, 5)
    key = f"{cell}/{n['alice'].app.me.hex()}"
    v = svc.kv.getc("cells", key)
    v["st"]["body"]["lat"] = 4887  # (moved her next door)
    svc.kv.putc("cells", key, v, 3_600_000)
    assert n["bob"].around(*NEAR_PARIS) == []  # (her signature doesn't hold: dropped)


def test_statements_are_checked_by_the_service(town):
    _, n, _ = town
    from coulomb import ephemeral

    repo = n["alice"].app.repo
    bad = ephemeral.statement(repo, "nearby.at@1", {"cell": "u09tv", "lat": 100, "lon": 100}, 3_600_000)
    with pytest.raises(ServiceError, match="not a good statement"):  # (the cell isn't the point's)
        call(n["alice"].app.net, n["alice"].service, "announce",
             {"locations": list(repo.authority.locations), "statement": bad}, repo.signer())
    with pytest.raises(ephemeral.StatementError):
        ephemeral.statement(repo, "nearby.at@1", {}, 48 * 3_600_000)  # (a statement is short-lived)


def test_cells_around():
    c = encode(*PARIS, 5)
    got = around(c)
    assert len(got) == 9 and c in got and all(len(x) == 5 for x in got)


def test_identities_list_a_parts_service(world):
    """An identity may list a part's own kind of service; a server serves
    it by name."""
    from coulomb.kv import MemoryKV
    from coulomb.serve import make_roles

    alice = world.identity("alice")
    alice.set_services([{"kind": "nearby.presence", "url": URL, "key": SigningKey.generate().public}])
    assert alice.authority.services[0]["kind"] == "nearby.presence"
    roles = make_roles(SigningKey.generate(), MemoryKV(world.clock), world.fetcher, roles=("nearby.presence",))
    assert isinstance(roles["/nearby.presence"], Presence)
    with pytest.raises(ValueError):
        make_roles(SigningKey.generate(), MemoryKV(world.clock), world.fetcher, roles=("nothing.here",))
