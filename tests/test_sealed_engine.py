"""A sealed engine (design C.X.3): rules over private items and the public
store, its work kept in the items' file -- keyed, sealed, and still
incremental."""

import os

import pytest

from coulomb.derive import Engine, Groups
from coulomb.derive import Items as ItemsOf
from coulomb.ids import entity_of_key, prefix_range
from coulomb.index import time_prefix
from coulomb.items import Items, reseal
from coulomb.store import PurityError
from coulomb.vault import Vault

from .conftest import POST

SECRET = "zebra-secret"


def _engine(store, items, ns="priv"):
    eng = Engine(store, ns=ns, book=items.book(), items=items)

    @eng.index("notes.by_thread", ItemsOf("notes"))
    def by_thread(ctx, iid):
        x = ctx.item(iid)
        return [((x["thread"], x["at"], iid), {"text": x["text"]})] if x else []

    @eng.index("notes.threads", Groups("notes.by_thread", lambda v: (v["t"],)))
    def threads(ctx, g):
        return [((g[0],), ctx.count_in("notes.by_thread", g))]

    @eng.rule("notes.latest_public@1")
    def latest_public(ctx, n):
        rows = ctx.range("time", *prefix_range(time_prefix(POST)), reverse=True, limit=n)
        return [ctx.entity(entity_of_key(k)).record["text"] for k, _ in rows]

    @eng.rule("notes.who@1")
    def who(ctx, iid):
        a = ctx.identity(iid)
        return None if a is None else list(a.locations)

    return eng


def _fix_threads(eng):
    """(`by_thread` entries carry their thread, so `threads` can group them.)"""
    ix = eng.indexes["notes.by_thread"]
    fn = ix.fn

    def by_thread(ctx, iid):
        return [(k, {**v, "t": k[0]}) for k, v in fn(ctx, iid)]

    ix.fn = by_thread
    eng.rules["notes.by_thread"] = (by_thread, 0)
    return eng


def _note(items, thread, text, at):
    iid = os.urandom(16)
    items.add({"id": iid, "at": at, "inner": {"type": "note"}, "thread": thread, "text": text}, "notes", thread)
    return iid


def test_sealed_rules_over_items_and_the_public_store(world, tmp_path):
    alice = world.identity("alice")
    vault = Vault(os.urandom(32))
    items = Items(tmp_path / "items.sqlite", vault)
    eng = _fix_threads(_engine(alice.store, items))
    a = _note(items, "with bob", f"{SECRET} one", 10)
    _note(items, "with bob", "two", 20)
    _note(items, "with carol", "three", 30)
    alice.create({"type": POST, "text": "public one"})
    eng.build()
    assert [v["text"] for _, v in eng.scan("notes.by_thread", ("with bob",))] == [f"{SECRET} one", "two"]
    assert eng.lookup("notes.threads", ("with bob",)) == 2
    assert eng.get("notes.latest_public@1", 1) == ["public one"]
    assert eng.get("notes.who@1", alice.iid) == list(alice.authority.locations)

    # incremental: a new item touches its own entries and its group, nothing else
    _note(items, "with carol", "four", 40)
    eng.build()
    assert sorted(r for r, _ in eng.recomputed) == ["notes.by_thread", "notes.threads"]
    assert eng.lookup("notes.threads", ("with carol",)) == 2
    # a public post reaches the sealed range dependency (its bounds are sealed)
    eng.get("notes.latest_public@1", 1)
    alice.create({"type": POST, "text": "public two"})
    eng.refresh()
    assert eng.get("notes.latest_public@1", 1) == ["public two"]
    assert eng.recomputed == [("notes.latest_public@1", 1)]
    # ... and an unrelated public change doesn't
    alice.create({"type": "coulomb.profile@1", "name": "A"})
    eng.refresh()
    eng.get("notes.latest_public@1", 1)
    assert eng.recomputed == []
    # an identity's change reaches what read it
    alice.set_locations(["https://elsewhere.example/"])
    eng.refresh()
    assert eng.get("notes.who@1", alice.iid) == ["https://elsewhere.example/"]
    assert eng.recomputed == [("notes.who@1", alice.iid)]
    # a removed item leaves, with its group's count
    items.remove(a)
    eng.build()
    assert eng.lookup("notes.threads", ("with bob",)) == 1
    assert eng.verify() == []

    # the file says nothing in the clear: not the text, the threads, the public text or ids read
    raw = (tmp_path / "items.sqlite").read_bytes() + b"".join(
        f.read_bytes() for f in tmp_path.glob("items.sqlite-wal"))
    for clear in (SECRET.encode(), b"with bob", b"with carol", b"public one", alice.iid, a):
        assert clear not in raw

    # sealed under a new vault, everything still reads (and nothing rebuilds)
    items.checkpoint()
    items.close()
    new = Vault(os.urandom(32))
    reseal(tmp_path / "items.sqlite", vault, new)
    items = Items(tmp_path / "items.sqlite", new)
    eng = _fix_threads(_engine(alice.store, items))
    assert eng.build() == 0
    assert [v["text"] for _, v in eng.scan("notes.by_thread", ("with carol",))] == ["three", "four"]
    assert eng.get("notes.latest_public@1", 1) == ["public two"] and eng.recomputed == []


def test_rules_read_items_only_through_ctx(world, tmp_path):
    alice = world.identity("alice")
    items = Items(None)
    eng = Engine(alice.store, ns="p", book=items.book(), items=items)

    @eng.index("bad", ItemsOf("notes"))
    def bad(ctx, iid):
        return [((iid,), items.get(iid))]

    _note(items, "t", "x", 1)
    with pytest.raises(PurityError):
        eng.build()


def test_an_items_domain_needs_items(world):
    eng = Engine(world.identity("alice").store)
    with pytest.raises(ValueError):
        eng.index("x", ItemsOf("notes"))(lambda ctx, k: [])


def test_order_by_time_inside_sealed_maps(world, tmp_path):
    items = Items(None)
    eng = _fix_threads(_engine(world.identity("alice").store, items))
    for at in (50, 10, 40, 20, 30):
        _note(items, "t", str(at), at)
    eng.build()
    assert [v["text"] for _, v in eng.scan("notes.by_thread", ("t",))] == ["10", "20", "30", "40", "50"]
    assert [v["text"] for _, v in eng.scan("notes.by_thread", ("t",), after=(20,), before=(40,))] == ["20", "30"]
    assert [v["text"] for _, v in eng.scan("notes.by_thread", ("t",), reverse=True, limit=2)] == ["50", "40"]
    assert eng.count("notes.by_thread", ("t",), after=(31,)) == 2


def test_a_sealed_engine_holds_nothing_back_and_catches_up(world):
    """Its place in the public store's log holds back pruning only so far:
    past that, what read the store is checked again."""
    from coulomb import store as store_mod

    alice = world.identity("alice")
    items = Items(None)
    eng = _engine(alice.store, items)
    assert alice.store.q1("SELECT weak FROM consumers WHERE name='priv'") == (1,)
    seq = alice.store.change_seq()
    alice.create({"type": POST, "text": "held"})
    alice.store.prune_changes()
    assert alice.store.oldest_change() is not None and alice.store.oldest_change() <= seq + 1  # (held back)
    old, store_mod.WEAK_KEEP = store_mod.WEAK_KEEP, 0
    try:
        alice.store.prune_changes()
        assert alice.store.oldest_change() is None  # (but only so far)
    finally:
        store_mod.WEAK_KEEP = old
    alice.create({"type": POST, "text": "first"})
    eng.refresh()
    assert eng.get("notes.latest_public@1", 1) == ["first"]
    alice.create({"type": POST, "text": "second"})
    alice.store.db.execute("DELETE FROM changes")  # (as if every consumer had read it)
    eng.refresh()
    assert eng.get("notes.latest_public@1", 1) == ["second"]
    eng.refresh()
    eng.get("notes.latest_public@1", 1)
    assert eng.recomputed == []
