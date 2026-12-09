"""Keys released only for a while (design C.X.12): a story's image is a
sealed blob on its owner's site; its key is handed by the owner's release
service to the readers named, until a time, then forgotten."""

import pytest

from coulomb.app import App
from coulomb.crypto import SigningKey
from coulomb.release import KeyRelease, open_released, seal
from coulomb.services import LocalNet, ServiceError

URL = "https://release.example/"
HOUR = 3_600_000


@pytest.fixture
def story(world):
    net = LocalNet()
    svc = KeyRelease(SigningKey.generate(), world.fetcher, clock=world.clock, open=True)
    net.services[URL] = svc
    apps = {}
    for name in ("alice", "bob", "carol"):
        repo = world.identity(name)
        repo.dm.net = net
        apps[name] = App(repo, world.fetcher)
    alice = apps["alice"].repo
    alice.set_services([{"kind": "release", "url": URL, "key": svc.key.public}])
    world.build_publish(alice, "alice")
    for name in ("bob", "carol"):
        world.build_publish(apps[name].repo, name)
        apps[name].follows.follow(alice.iid, world.url("alice"), public=False)
    until = alice.clock() + 24 * HOUR
    emb = seal(alice, b"a picture, for today", [apps["bob"].me], until, mime="image/png")
    alice.create({"type": "story@1", "embeds": [emb], "expires": until})
    world.build_publish(alice, "alice")
    return world, apps, emb, svc


def test_only_those_named_until_then(story):
    world, apps, emb, _ = story
    assert "key" not in emb  # (not in the record: only the service has it)
    site = b"".join(f.read_bytes() for f in (world.tmp / "hosts" / "alice").rglob("*") if f.is_file())
    assert b"a picture, for today" not in site  # (the site, and every mirror of it, holds noise)
    assert open_released(apps["bob"], emb) == b"a picture, for today"
    assert open_released(apps["carol"], emb) is None  # (not named)
    assert open_released(apps["alice"], emb) == b"a picture, for today"  # (the owner's other devices)
    world.clock.t += 25 * HOUR
    assert open_released(apps["bob"], emb) is None  # (past its time: the key is gone)


def test_the_owner_may_forget_it_sooner(story):
    _, apps, emb, svc = story
    from coulomb.services import call

    alice = apps["alice"].repo
    call(alice.dm.net, {"url": URL, "key": svc.key.public}, "revoke", {"id": emb["release"]["id"]}, alice.signer())
    assert open_released(apps["bob"], emb) is None


def test_bad_deposits(story):
    _, apps, _, svc = story
    from coulomb.services import call

    alice = apps["alice"].repo
    with pytest.raises(ServiceError):  # (held at most 30 days)
        call(alice.dm.net, {"url": URL, "key": svc.key.public}, "deposit",
             {"id": b"x" * 16, "key": b"k" * 32, "readers": [], "until": alice.clock() + 31 * 24 * HOUR},
             alice.signer())
    with pytest.raises(ServiceError):  # (only the identity's own devices deposit)
        bob = apps["bob"].repo
        call(bob.dm.net, {"url": URL, "key": svc.key.public}, "deposit",
             {"id": b"x" * 16, "key": b"k" * 32, "readers": [], "until": bob.clock() + HOUR}, bob.signer())
