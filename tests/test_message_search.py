"""Searching messages on the device (an index rule of chat's history): found by words
and their beginnings, as they read now (edited, deleted), with the words
kept only as keyed hashes; history from before the index is caught up."""

from chat.history import of as history
from coulomb.words import matches, query_terms, word_keys, words

from .test_dm import deliver, friends, note


def test_words():
    assert words("Café at 5pm, OK?") == ["cafe", "at", "5pm", "ok"]
    assert "mee" in word_keys("meeting") and "meeting" in word_keys("meeting")
    assert matches(query_terms("MEET caf"), "see you at the café meeting")
    assert not matches(query_terms("meet tea"), "see you at the café meeting")
    assert matches(query_terms("東京"), "明日東京へ行く")  # (no spaces: pairs of characters)


def test_search_on_the_device(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.send(b.iid, note("Lunch at the café on Friday?"))
    a.dm.send(b.iid, note("the meeting moved to Monday"))
    a.dm.send(b.iid, note("a typo: the meating"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])

    def found(q):
        return [x["inner"]["text"] for x in history(b).search(q)[0]]

    assert found("cafe fri") == ["Lunch at the café on Friday?"]
    assert found("monday") == ["the meeting moved to Monday"]
    assert found("tuesday") == []
    assert [x["inner"]["text"] for x in history(a).search("lunch")[0]] == ["Lunch at the café on Friday?"]  # (sent too)

    # as it reads now: an edit is found by its new words, not its old; a deletion isn't found
    typo = next(x for x in history(a).messages(b.iid) if "meating" in x["inner"].get("text", ""))
    a.dm.edit(b.iid, typo["ref"], {"text": "a typo: the meeting, Thursday"})
    lunch = next(x for x in history(a).messages(b.iid) if "Lunch" in x["inner"].get("text", ""))
    a.dm.retract(b.iid, lunch["ref"])
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    assert found("thursday") == ["a typo: the meeting, Thursday"]
    assert found("meating") == []
    assert found("lunch") == []
    assert sorted(found("meeting")) == ["a typo: the meeting, Thursday", "the meeting moved to Monday"]

    # a page at a time
    first, more = history(b).search("meeting", limit=1)
    rest, _ = history(b).search("meeting", limit=5, before=more)
    assert len(first) == 1 and more and len(rest) == 1 and rest[0]["id"] != first[0]["id"]

    # the index keeps no words, only keyed hashes (under the items file's own key)
    def keys(repo):
        return [k for (k,) in repo.items.db.execute("SELECT key FROM imap WHERE map='chat.words'")]

    ks = keys(b)
    assert ks and not any(w.encode() in k for k in ks for w in ("mon", "meet", "lunch"))
    assert set(ks).isdisjoint(keys(a))  # (each device its own)

    # what's indexed again (a new revision, or the policy widened): caught up a batch at a time
    eng = history(b).engine
    eng.clear_index("chat.words")
    assert keys(b) == [] and found("monday") == []
    eng.rebuild("chat.words")
    assert history(b).upkeep(1) > 0
    assert history(b).upkeep() == 0
    assert found("monday") == ["the meeting moved to Monday"]
