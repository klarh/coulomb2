"""Index rules (design C.X.1): indexes are built items. Their entries are
materialized per domain key, diffed, and feed invalidation like the core's
own maps, so indexes chain and views over them stay incremental."""

import pytest

from coulomb.derive import CycleError, Engine, Entities, Groups
from coulomb.ids import entity_of_key, prefix_range
from coulomb.index import time_prefix

from .conftest import POST


def _engine(repo):
    eng = Engine(repo.store)

    @eng.index("words", Entities("time", time_prefix(POST)))
    def words(ctx, eid):
        e = ctx.entity(eid)
        if e is None or not e.live:
            return []
        return [((w, e.created or 0, eid), {"w": w}) for w in sorted(set(e.record["text"].split()))]

    @eng.index("counts", Groups("words", lambda v: (v["w"],)))
    def counts(ctx, g):
        n = ctx.count_in("words", g)
        return [((n, g[0]), None)] if n else []

    @eng.rule("top@1")
    def top(ctx, k):
        return [unplace(p) for p, _ in ctx.scan("counts", reverse=True, limit=k)]

    return eng


def unplace(place):
    from coulomb.ids import unckey

    return unckey(place)


def test_entity_domain_and_group_chain(world):
    alice = world.identity("alice")
    a = alice.create({"type": POST, "text": "red green"})
    alice.create({"type": POST, "text": "red blue"})
    eng = _engine(alice)
    eng.build()
    assert [w for w, *_ in (unplace(p) for p, _ in eng.scan("words"))] == ["blue", "green", "red", "red"]
    assert eng.count("words", ("red",)) == 2
    assert eng.get("top@1", 1) == [(2, "red")]

    # an edit: only that post's entries change, and only the groups it touched
    alice.edit(a, {"type": POST, "text": "green green blue"})
    eng.build()
    assert {r for r, _ in eng.recomputed} == {"words", "counts"}
    assert sorted(k for r, k in eng.recomputed if r == "counts") == [("blue",), ("red",)]  # (green's entry kept its key and value)
    assert eng.count("words", ("red",)) == 1
    assert eng.get("top@1", 1) == [(2, "blue")]
    assert eng.recomputed[-1][0] == "top@1"

    # a deletion drops the domain key, its entries, and emptied groups' rows
    alice.delete(a)
    eng.build()
    assert eng.count("words", ("green",)) == 0
    assert [unplace(p) for p, _ in eng.scan("counts")] == [(1, "blue"), (1, "red")]
    assert eng.verify() == []


def test_unrelated_change_builds_nothing(world):
    alice = world.identity("alice")
    alice.create({"type": POST, "text": "one two"})
    eng = _engine(alice)
    eng.build()
    eng.get("top@1", 3)
    alice.create({"type": "coulomb.profile@1", "name": "Alice"})
    assert eng.build() == 0
    eng.get("top@1", 3)
    assert eng.recomputed == []


def test_revision_rebuilds_the_index(world):
    alice = world.identity("alice")
    for t in ("a b", "b c", "c d"):
        alice.create({"type": POST, "text": t})
    eng = _engine(alice)
    eng.build()
    eng2 = Engine(alice.store, ns="default")

    @eng2.index("words", Entities("time", time_prefix(POST)), revision=1)
    def words(ctx, eid):
        e = ctx.entity(eid)
        return [((e.record["text"].upper(), eid), {"w": "x"})] if e and e.live else []

    eng2.build()
    assert sorted(unplace(p)[0] for p, _ in eng2.scan("words")) == ["A B", "B C", "C D"]
    eng2.prune()
    assert eng2.rows("counts") == 0


def test_query_bounds_and_places(world):
    alice = world.identity("alice")
    for i in range(10):
        alice.create({"type": POST, "text": f"w{i % 2}"})
    eng = _engine(alice)
    eng.build()
    page = eng.scan("words", ("w0",), limit=2)
    assert len(page) == 2
    rest = eng.scan("words", ("w0",), after=page[-1][0] + b"\x00")
    assert len(page) + len(rest) == 5
    assert eng.scan("words", ("w0",), before=page[1][0]) == page[:1]
    assert eng.lookup("words", unplace(page[0][0]))["w"] == "w0"


def test_storage_policy(world):
    alice = world.identity("alice")
    ids = [alice.create({"type": POST, "text": f"t{i}"}) for i in range(4)]
    eng = _engine(alice)
    eng.build()
    eng.drop_entries("words", ids[:2])
    eng.build()
    assert eng.rows("words") == 2
    assert eng.count("counts") == 2
    eng.touch("words", ids[:1])
    eng.build()
    assert eng.rows("words") == 3


def test_duplicate_keys_and_cycles(world):
    alice = world.identity("alice")
    alice.create({"type": POST, "text": "x"})
    eng = Engine(alice.store)

    @eng.index("dup", Entities("time", time_prefix(POST)))
    def dup(ctx, eid):
        return [(("k",), 1), (("k",), 2)]

    with pytest.raises(ValueError):
        eng.build()

    eng = Engine(alice.store, ns="cyc")

    @eng.index("a", Entities("time", time_prefix(POST)))
    def a(ctx, eid):
        n = (ctx.lookup("b", ("g",)) or 0) + 1
        return [(("g", n), n)]

    @eng.index("b", Groups("a", lambda v: ("g",)))
    def b(ctx, g):
        return [(g, ctx.scan("a", g)[0][1])]

    with pytest.raises(CycleError):
        eng.build()


def test_range_reads_inside_index_rules(world):
    """An index rule reading a core map range is rebuilt when that range changes."""
    alice = world.identity("alice")
    eng = Engine(alice.store)
    p = alice.create({"type": POST, "text": "first"})

    @eng.index("latest", Entities("time", time_prefix(POST)))
    def latest(ctx, eid):
        rows = ctx.range("time", *prefix_range(time_prefix(POST)), reverse=True, limit=1)
        return [(("newest",), True)] if rows and entity_of_key(rows[0][0]) == eid else []

    eng.build()
    assert eng.rows("latest") == 1
    alice.create({"type": POST, "text": "second"})
    eng.build()
    assert eng.rows("latest") == 1  # the first post's entry went, the second's came
    assert {k for r, k in eng.recomputed} >= {p}


def test_two_domain_keys_one_entry(world):
    alice = world.identity("alice")
    alice.create({"type": POST, "text": "x"})
    alice.create({"type": POST, "text": "y"})
    eng = Engine(alice.store)

    @eng.index("same", Entities("time", time_prefix(POST)))
    def same(ctx, eid):
        return [(("k",), 1)]

    with pytest.raises(ValueError, match="two domain keys"):
        eng.build()
