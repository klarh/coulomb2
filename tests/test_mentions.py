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
