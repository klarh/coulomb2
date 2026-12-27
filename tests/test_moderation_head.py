"""The moderation log's head, published (design: the moderation log): signed, kept by anyone,
and checked later from the entries' hashes alone, so a log rewritten since is caught, with the
two signed heads as evidence; over the host's ops, and `coulomb-serve check-log`."""

import hashlib

import pytest

from coulomb.codec import decode, encode
from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV
from coulomb.moderation import NS, Moderation, ModerationError, check_head
from coulomb.services import call

from .test_host import BASE, Server


def log(mod, what):
    """One more entry (a grant, its note saying `what`)."""
    mod.grant(None, hashlib.sha256(str(what).encode()).digest(), "moderator", note=str(what))


def rewrite(mod):
    """What a server rewriting its own log would do: the first entry changed, and every one after
    signed and chained again, with a head to match."""
    prev = bytes(32)
    for k, e in list(mod.kv.scanc(NS, "log/")):
        body = {x: v for x, v in e.items() if x != "sig"}
        body["prev"] = prev
        if body["seq"] == 1:
            body["reason"] = "nothing to see"
        e = mod.key.sign_struct("moderation-log", body)
        mod.kv.putc(NS, k, e)
        prev = hashlib.sha256(encode(e)).digest()
    seq = mod.kv.getc(NS, "loghead")["seq"]
    mod.kv.putc(NS, "loghead", {"seq": seq, "hash": prev, "acc": mod._acc_upto(seq)})
    mod.kv.delete(NS, "headsig")


def make(world):
    return Moderation(SigningKey.generate(), MemoryKV(world.clock), world.clock)


def test_a_later_head_extends_the_one_kept(world):
    mod = make(world)
    key = mod.key.public
    first = mod.head()
    assert first["seq"] == 0 and mod.head() == first  # (signed once a head)
    kept = check_head(key, first, None, mod.hashes)
    log(mod, "https://x.example/")
    for i in range(3):
        log(mod, i)
    later = mod.head()
    assert later["seq"] == mod.verify_log()[1] > 0 and mod.verify_log()[0]
    kept = check_head(key, later, kept, lambda after: mod.hashes(after)[:2])  # (a page at a time)
    assert kept == later
    with pytest.raises(ModerationError, match="signed"):
        check_head(SigningKey.generate().public, later, None, mod.hashes)

    # a rewrite of an entry kept already: the next head can't extend the one kept
    rewrite(mod)
    log(mod, "https://y.example/")
    assert mod.verify_log()[0]  # (the server can't tell, signed and chained anew)
    with pytest.raises(ModerationError, match="rewritten"):
        check_head(key, mod.head(), kept, mod.hashes)
    with pytest.raises(ModerationError, match="went back"):
        check_head(key, first, kept, mod.hashes)


def test_a_log_from_before_gets_its_head(world):
    mod = make(world)
    for i in range(3):
        log(mod, i)
    head = mod.kv.getc(NS, "loghead")
    mod.kv.putc(NS, "loghead", {"seq": head["seq"], "hash": head["hash"]})  # (no accumulator yet)
    assert mod.head()["acc"] == head["acc"]
    log(mod, "https://x.example/more")
    assert mod.verify_log()[0] and mod.kv.getc(NS, "loghead")["acc"] == mod.head()["acc"]
    assert all(len(h) == 32 for h in mod.hashes(0)) and mod.hashes(0)[0] == hashlib.sha256(
        encode(next(iter(mod.kv.scanc(NS, "log/")))[1])).digest()


def test_anyone_asks_the_host_for_the_head(world, tmp_path, monkeypatch):
    srv = Server(world)
    host = srv.host
    log(host.mod, "https://x.example/")
    svc = {"url": BASE + "host/", "key": host.key.public}
    head = call(srv.net, svc, "log_head")
    assert head == host.mod.head() and head["seq"] >= 1
    assert call(srv.net, svc, "log_hashes", {"after": 0}) == host.mod.hashes(0)

    from coulomb import serve, transport

    info = serve.server_info(srv.roles, BASE)

    def fetch(method, url, headers=None, body=None, **kw):
        if method == "GET":
            import json
            return 200, {}, json.dumps(info).encode()
        return 200, {}, srv.net(url, body)

    monkeypatch.setattr(transport, "public_fetch", fetch)
    kept = tmp_path / "kept.head"
    assert serve.check_log(["check-log", BASE, str(kept)]) == 0
    assert decode(kept.read_bytes())["head"]["seq"] == head["seq"]
    log(host.mod, "https://x.example/2")
    assert serve.check_log(["check-log", BASE, str(kept)]) == 0
    rewrite(host.mod)
    log(host.mod, "https://x.example/3")
    assert serve.check_log(["check-log", BASE, str(kept)]) == 1
