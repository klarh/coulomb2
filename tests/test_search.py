"""Full-text search for a query service (coulomb/search.py, design C.A.3):
pointers only, a token index without the text, and caps the operator sets
on storage, on fetching from authors and on queries."""

import os

import pytest

from coulomb import aggregate as ag
from coulomb.crypto import SigningKey
from coulomb.search import SearchError, SearchIndex
from coulomb.services import ServiceError, call

from .conftest import POST
from .test_aggregate import Net, _agg

DAY = 86_400_000


def ids(n):
    return [os.urandom(33) for _ in range(n)]


def test_terms_prefixes_and_paging():
    t = [10 * DAY]
    s = SearchIndex(clock=lambda: t[0])
    a, b, c = ids(3)
    owner = os.urandom(33)
    s.add(a, owner, t[0] - 3, "Hello wörld, #Coulomb")
    s.add(b, owner, t[0] - 2, "hello again")
    s.add(c, owner, t[0] - 1, "goodbye")
    assert [e for e, _, _ in s.search("hello", 10)[0]] == [b, a]
    assert [e for e, _, _ in s.search("world coulomb", 10)[0]] == [a]  # (every term; diacritics folded)
    assert [e for e, _, _ in s.search("coul", 10)[0]] == [a]  # (the last term: a prefix)
    assert s.search('hello OR "goodbye', 10)[0] == []  # (operators and quotes are just words: all must appear)
    assert s.search("!!!", 10) == ([], None)
    page, nxt = s.search("hello", 1)
    assert [e for e, _, _ in page] == [b] and nxt
    assert [e for e, _, _ in s.search("hello", 1, nxt)[0]] == [a]
    with pytest.raises(SearchError):
        s.search("x" * 300, 10)
    s.remove(a)
    assert [e for e, _, _ in s.search("hello", 10)[0]] == [b]
    s.forget_owner(owner)
    assert s.count() == 0 and s.search("hello", 10)[0] == []


def test_the_caps_hold():
    t = [100 * DAY]
    s = SearchIndex(days=7, max_posts=50, max_mb=0, clock=lambda: t[0])
    owner = os.urandom(33)
    for i, e in enumerate(ids(80)):
        s.add(e, owner, t[0] - (80 - i) * 1000, f"post number {i} " + "lorem ipsum " * 20)
    s.add(os.urandom(33), owner, t[0] - 8 * DAY, "too old")  # (outside the window: not even kept)
    assert s.count() == 80
    s.prune()
    assert s.count() == 50  # (max_posts: the oldest left)
    assert s.search("number 0", 10)[0] == [] and s.search("number 79", 10)[0]
    t[0] += 7 * DAY  # (they all age out of the window)
    assert s.search("number", 10)[0] == []
    s.prune()
    assert s.count() == 0

    # storage: a megabyte cap
    s = SearchIndex(max_mb=1, clock=lambda: t[0])
    for i, e in enumerate(ids(3000)):
        s.add(e, owner, t[0] - 3000 + i, " ".join(os.urandom(6).hex() for _ in range(40)))
    assert s.used_bytes() > 1024 * 1024
    s.prune()
    assert s.used_bytes() <= 1024 * 1024 and 0 < s.count() < 3000

    # queries: a rate limit
    s = SearchIndex(qps=3)
    for _ in range(3):
        s.limit()
    with pytest.raises(SearchError, match="busy"):
        s.limit()


def test_a_query_service_searches_its_members(world):
    alice, bob, carol = world.identity("alice"), world.identity("bob"), world.identity("carol")
    alice.set_aggregate("index")
    carol.set_aggregate("index")
    hello = alice.create({"type": POST, "text": "the quick brown fox"})
    for i in range(5):
        carol.create({"type": POST, "text": f"fox number {i}"})
    bob.create({"type": POST, "text": "a fox nobody may index"})
    alice.create({"type": "coulomb.profile@1", "name": "fox lover"})  # (not a post: not indexed)
    for name, r in (("alice", alice), ("bob", bob), ("carol", carol)):
        world.build_publish(r, name)
    search = SearchIndex(fetch_per_round=4, clock=lambda: world.clock.t)
    agg = _agg(world, ("alice", alice), ("bob", bob), ("carol", carol), search=search)
    net = Net()
    q = net.add("https://agg.example/query/", ag.Query(SigningKey.generate(), agg))
    agg.check_all()
    assert agg.run(search.count) == 4  # (a round's budget of fetches; the rest wait)
    agg.check_all()
    assert agg.run(search.count) == 6
    got = call(net, q, "search", {"q": "fox"})
    owners = {i["owner"] for i in got["items"]}
    assert len(got["items"]) == 6 and owners == {alice.iid, carol.iid}  # (bob didn't consent)
    assert call(net, q, "info", {})["search"]["days"] == 30

    # an edit is indexed again; a deletion leaves
    alice.edit(hello, {"type": POST, "text": "the slow red hen"})
    world.build_publish(alice, "alice")
    agg.check_all()
    assert hello not in [i["entity"] for i in call(net, q, "search", {"q": "quick"})["items"]]
    assert [i["entity"] for i in call(net, q, "search", {"q": "hen"})["items"]] == [hello]
    alice.delete(hello)
    world.build_publish(alice, "alice")
    agg.check_all()
    assert call(net, q, "search", {"q": "hen"})["items"] == []

    # withdrawing consent removes everything of theirs
    carol.set_aggregate(None)
    carol.create({"type": POST, "text": "bye"})
    world.build_publish(carol, "carol")
    from coulomb import sync

    world.clock.t += 2 * 3_600_000
    keep = sync.now_ms
    sync.now_ms = lambda: world.clock.t
    try:
        agg.check_all()
    finally:
        sync.now_ms = keep
    assert call(net, q, "search", {"q": "fox"})["items"] == [] and agg.run(search.count) == 0

    # a service without --search says so
    plain = net.add("https://other.example/query/", ag.Query(SigningKey.generate(), _agg(world, ("alice", alice))))
    with pytest.raises(ServiceError, match="doesn't search"):
        call(net, plain, "search", {"q": "fox"})
