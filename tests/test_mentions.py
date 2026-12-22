"""Mentions in the core (coulomb.mentions): any record type can mention."""

import pytest

from coulomb import mentions
from coulomb.ids import identity_text
from coulomb.repo import RepoError


def test_any_record_mentions_and_is_found(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    text = "hi @bob, and @" + identity_text(alice.iid)
    known = lambda: mentions.handles({bob.iid: ([world.url("bob")], "Bob B."), alice.iid: ([world.url("alice")], None)})
    who, at = mentions.resolve(text, known)
    assert who == [bob.iid, alice.iid] and at == {"bob": bob.iid}  # (@c1i… needs no entry)
    rec = mentions.attach({"type": "test.note@1", "text": text}, who, at)
    eid = alice.create(rec)
    alice.build()
    assert mentions.mentioning(alice.store, bob.iid) == [eid]
    assert mentions.at_map(alice.store.entity(eid).record) == {"bob": bob.iid, identity_text(alice.iid): alice.iid}


def test_names_resolve_only_when_unique():
    a, b = bytes([1] * 33), bytes([2] * 33)
    table = mentions.handles({a: (["https://h.example/s/sam/"], "Sam"), b: (["https://sam.example/"], "Robin")},
                             {"robin": b})
    assert table["sam"] == {a, b} and table["robin"] == {b}
    who, at = mentions.resolve("@sam @Robin @nobody", lambda: table)
    assert who == [b] and at == {"robin": b}
    who, at = mentions.resolve("@sam again", lambda: table, keep={"sam": a})  # (an edit keeps what it meant)
    assert at == {"sam": a}
    assert mentions.written("mail me@x.org, see https://x.org/@sam, ask @Sam") == ["sam"]


def test_repo_refuses_an_at_entry_without_its_mention(world):
    alice, bob = world.identity("alice"), world.identity("bob")
    with pytest.raises(RepoError, match="mention"):
        alice.create({"type": "test.note@1", "text": "@bob", "handles": {"bob": bob.iid}})
    with pytest.raises(RepoError, match="handle"):
        alice.create({"type": "test.note@1", "links": [["mention", bob.iid]], "handles": {"Bob": bob.iid}})


def _iid(n):
    return bytes([n] * 33)


def test_the_index_of_who_an_at_may_mean():
    """Suggestions (mentions.Index): by a handle's start or a name word's, those met first first;
    only handles that would link; a chat's members first, by name when they have no handle."""
    me, bob, rob, kim, ana = (_iid(n) for n in range(1, 6))
    names = {bob: "Bob Builder", rob: "Roberta Smith", kim: "Kim", ana: "Ana Bobson"}
    table = mentions.handles({bob: (["https://h.example/s/bob/"], None), rob: (["https://h.example/s/bobbie/"], None),
                              ana: (["https://h.example/s/ana/"], None), me: (["https://h.example/s/me/"], None)})
    ix = mentions.Index(table, me, names.get, follows={ana})
    assert [x["handle"] for x in ix.suggest("bo")] == ["ana", "bob", "bobbie"]  # (followed first; ana by her name)
    assert [x["handle"] for x in ix.suggest("rob")] == ["bobbie"] and ix.suggest("me") == []
    assert [x["handle"] for x in ix.suggest("")] == ["ana"]  # (a bare @: those first ones)
    zed = _iid(9)  # (a chat's members: kim by her name's handle; zed, nameless, by identity)
    got = ix.suggest("", among={kim: [], zed: []}, name_of=names.get)
    assert [x["insert"] for x in got] == ["@ana ", "@kim ", f"[someone](@{identity_text(zed)}) "]
    assert [x["handle"] for x in ix.suggest("ki", among={kim: []}, name_of=names.get)] == ["kim"]


def test_lookups_are_all_at_once_and_rated():
    """A text's handles elsewhere are looked up together (it waits on the slowest, not their
    sum); an account's lookups are rated (handles.Rate: a text's worth at once, then one a second)."""
    import threading

    from coulomb import handles

    gate, seen = threading.Barrier(3, timeout=5), []

    def lookup(h, budget):
        seen.append(h)
        gate.wait()  # (all three at once, or this times out)
        return _iid(len(h))

    who, at = mentions.resolve("@a@x.example @bb@x.example @ccc@x.example", dict, lookup=lookup)
    assert len(who) == 3 and set(at) == {"a@x.example", "bb@x.example", "ccc@x.example"}

    now = [0.0]
    rate = handles.Rate(1.0, 3, clock=lambda: now[0])
    assert [rate.take() for _ in range(4)] == [True, True, True, False]
    now[0] += 1.0
    assert rate.take() and not rate.take()

    calls = []
    checker = handles.Checker(lambda url, most: calls.append(url))
    rate = handles.Rate(1.0, 1, clock=lambda: now[0])
    assert checker.lookup("bob@x.example", rate=rate) is None and len(calls) >= 1
    n = len(calls)
    assert checker.lookup("bob@x.example", rate=rate) is None and len(calls) == n  # (remembered: free)
    assert checker.lookup("eve@x.example", rate=rate) is None and len(calls) == n  # (past the rate: not asked)
