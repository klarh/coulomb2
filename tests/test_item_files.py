"""Private items' files are the truth (design C.X.2): the database is an
index built from them, a crash mid-commit is reconciled at the next open,
and the files say nothing in the clear."""

import os

import pytest

from coulomb.codec import encode
from coulomb.derive import Engine
from coulomb.derive import Items as ItemsOf
from coulomb.items import Items, drop, files_of, reseal
from coulomb.vault import Vault

SECRET = "zebra-secret"


def note(items, thread, text, at, iid=None):
    iid = iid or os.urandom(16)
    items.add({"id": iid, "at": at, "from": b"alice", "inner": {"type": "note", "text": text}}, "notes", thread)
    return iid


def texts(items, thread):
    return [x["inner"].get("text") for x in reversed(items.in_thread(thread, 100))]


def engine(store, items):
    eng = Engine(store, ns="t", book=items.book(), items=items)

    @eng.index("by_thread", ItemsOf("notes"))
    def by_thread(ctx, iid):
        x = ctx.item(iid)
        return [((x["at"], iid), x["inner"]["text"])] if x else []

    return eng


@pytest.fixture
def vault():
    return Vault(os.urandom(32))


def test_the_index_is_built_again_from_the_files(world, tmp_path, vault):
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    a = note(items, "with bob", f"{SECRET} one", 10)
    note(items, "with bob", "two", 20)
    note(items, "with carol", "three", 30)
    items.update({**items.get(a), "inner": {"type": "note", "text": "one, edited"}})
    items.set_backed([a])
    items.mark("seen", b"e1")
    items.mark("chat.read", "with bob", (20).to_bytes(8, "big"))
    items.set_config("policy", {"days": 30})
    gone = note(items, "with carol", "gone", 40)
    items.mark("seen", b"e2")
    items.remove(gone)
    items.unmark("seen", b"e2")
    h = items.h("anything")
    store = world.identity("alice").store
    eng = engine(store, items)
    eng.build()
    built = [v for _, v in eng.scan("by_thread")]
    assert built == ["one, edited", "two", "three"]
    items.close()

    # the database deleted: everything back from the files, the keyed hashes the same
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, vault)
    assert items.h("anything") == h
    assert texts(items, "with bob") == ["one, edited", "two"] and texts(items, "with carol") == ["three"]
    assert items.get(gone) is None and items.unbacked(10) and a not in [x["id"] for x in items.unbacked(10)]
    assert items.marked("seen", b"e1") and not items.marked("seen", b"e2")
    assert items.mark_value("chat.read", "with bob") == (20).to_bytes(8, "big")
    assert items.config("policy") == {"days": 30}
    assert [x["inner"]["text"] for x in items.newest(10)] == ["three", "two", "one, edited"]  # (the order kept)
    eng = engine(store, items)  # (its maps were in the database: built again by its rules)
    eng.build()
    assert [v for _, v in eng.scan("by_thread")] == built

    # nothing in the clear in the files: not the text, the threads, the ids
    raw = b"".join(f.read_bytes() for f in files_of(path).rglob("*") if f.is_file())
    for clear in (SECRET.encode(), b"with bob", b"with carol", b"days", a):
        assert clear not in raw


def test_a_commit_cut_short(tmp_path, vault):
    """Files are written before the index, after an intent file naming them:
    whatever a crash left, the next open brings the index in line with the files."""
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    keep = note(items, "t", "kept", 10)
    lost = note(items, "t", "deleted, not indexed", 20)
    items.close()
    # as if a commit wrote its files (a new item; one removed) and stopped before the index
    new, d = os.urandom(16), files_of(path)
    items = Items(path, vault)
    hid_new, hid_lost = items.h(new), items.h(lost)
    data = items._item_file(hid_new, "notes", items.h("t"), 99, False,
                            {"id": new, "at": 30, "from": b"alice", "inner": {"type": "note", "text": "written"}})
    items.close()
    rel_new, rel_lost = f"i/{hid_new[:1].hex()}/{hid_new.hex()}", f"i/{hid_lost[:1].hex()}/{hid_lost.hex()}"
    (d / rel_new).parent.mkdir(parents=True, exist_ok=True)
    (d / rel_new).write_bytes(data)
    (d / rel_lost).unlink()
    (d / "pending").write_bytes(encode([rel_new, rel_lost]))

    items = Items(path, vault)
    assert texts(items, "t") == ["kept", "written"] and items.get(keep) and items.get(lost) is None
    assert not (d / "pending").exists()


def test_a_rollback_writes_no_files(tmp_path, vault):
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    before = sorted(p.relative_to(files_of(path)) for p in files_of(path).rglob("*"))
    with pytest.raises(RuntimeError), items.tx():
        note(items, "t", "never", 10)
        items.mark("seen", b"x")
        raise RuntimeError("stop")
    assert sorted(p.relative_to(files_of(path)) for p in files_of(path).rglob("*")) == before
    assert texts(items, "t") == [] and not items.marked("seen", b"x")


def test_kept_before_the_files(tmp_path, vault):
    """An items database from before its files: written out once, then the truth."""
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    note(items, "t", "old", 10)
    items.mark("seen", b"e")
    items.close()
    import shutil

    shutil.rmtree(files_of(path))
    Items(path, vault).close()  # (written out)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, vault)
    assert texts(items, "t") == ["old"] and items.marked("seen", b"e")


def test_resealed_files_rebuild(tmp_path, vault):
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    note(items, "t", "sealed", 10)
    items.set_config("c", 1)
    items.checkpoint()
    items.close()
    new = Vault(os.urandom(32))
    reseal(path, vault, new)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, new)
    assert texts(items, "t") == ["sealed"] and items.config("c") == 1
    items.close()
    drop(path)
    assert not path.exists() and not files_of(path).exists()


def test_a_damaged_file_doesnt_stop_the_rest(tmp_path, vault):
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    note(items, "t", "fine", 10)
    bad = note(items, "t", "cut short", 20)
    hid = items.h(bad)
    items.close()
    f = files_of(path) / f"i/{hid[:1].hex()}/{hid.hex()}"
    f.write_bytes(b"")  # (as a disk that kept the rename and lost the data would)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, vault)
    assert texts(items, "t") == ["fine"] and items.damaged == [f.relative_to(files_of(path)).as_posix()]
    assert f.exists()  # (left as it is)


def test_a_lost_memo_value_is_computed_again(world):
    """Memo values are derived, so not flushed to the disk: one lost (or cut short) is computed again."""

    store = world.identity("alice").store
    eng = Engine(store, ns="t")
    calls = []

    @eng.rule("big@1")
    def big(ctx, n):
        calls.append(n)
        return "x" * 5000 * n  # (big enough to be kept as a file)

    assert eng.get("big@1", 1) == "x" * 5000
    paths = list(store.cache.list("memo/"))
    assert paths
    for p in paths:
        store.cache.put(p, b"", derived=True)  # (as a crash would have left it)
    eng2 = Engine(store, ns="t")
    eng2.rule("big@1")(big)
    assert eng2.get("big@1", 1) == "x" * 5000 and calls == [1, 1]
    eng3 = Engine(store, ns="t")
    eng3.rule("big@1")(big)
    assert eng3.get("big@1", 1) == "x" * 5000 and calls == [1, 1]  # (kept again)


def test_state_is_sealed_and_named_by_a_keyed_hash(tmp_path, vault):
    """Items.state: a device's private state (a room's log, its read mark),
    nothing of it in the clear -- not the value, not the key."""
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    items.set_state("chat.room", b"room-id-" + SECRET.encode(), {"seen": [SECRET]})
    items.mark("chat.read", "with bob", f"{SECRET} at".encode())
    assert items.state("chat.room", b"room-id-" + SECRET.encode()) == {"seen": [SECRET]}
    items.checkpoint()
    items.close()
    raw = b"".join(f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    assert SECRET.encode() not in raw and b"room-id-" not in raw
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    items = Items(path, vault)  # (from the files)
    assert items.state("chat.room", b"room-id-" + SECRET.encode()) == {"seen": [SECRET]}
    assert items.mark_value("chat.read", "with bob") == f"{SECRET} at".encode()
    items.set_state("chat.room", b"room-id-" + SECRET.encode(), None)
    assert items.state("chat.room", b"room-id-" + SECRET.encode(), "gone") == "gone"


def test_mark_values_from_before_are_sealed(tmp_path, vault):
    path = tmp_path / "items.sqlite"
    items = Items(path, vault)
    items.mark("chat.read", "t", b"clear value")
    items.mark("seen", b"e")
    h = items.h("t")
    items.close()
    # as kept before: the value in the clear, in the index and in its file
    import sqlite3

    db = sqlite3.connect(path)
    db.execute("DELETE FROM meta WHERE k='marks'")
    db.execute("UPDATE marks SET v=? WHERE h=?", (b"clear value", h))
    db.commit()
    db.close()
    f = files_of(path) / "m" / "chat.read" / h.hex()
    f.write_bytes(b"=clear value")
    items = Items(path, vault)
    assert items.mark_value("chat.read", "t") == b"clear value" and items.marked("seen", b"e")
    items.checkpoint()
    items.close()
    raw = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert b"clear value" not in raw
    new = Vault(os.urandom(32))
    reseal(path, vault, new)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"items.sqlite{suffix}").unlink(missing_ok=True)
    assert Items(path, new).mark_value("chat.read", "t") == b"clear value"
