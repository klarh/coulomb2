"""Durable writes (coulomb.durable) and the store's files in transactions."""

import os

import pytest

from coulomb import durable
from coulomb.files import DirFiles


@pytest.mark.parametrize("n", [3, durable.SYNCFS_AT + 5])  # (flushed one by one; as one batch)
def test_write_all(tmp_path, n):
    old = tmp_path / "a" / "old"
    old.parent.mkdir()
    old.write_bytes(b"x")
    files = {tmp_path / "a" / f"f{i}": os.urandom(10) for i in range(n)}
    durable.write_all({**files, old: None, tmp_path / "gone": None}, 0o640)
    for p, data in files.items():
        assert p.read_bytes() == data and p.stat().st_mode & 0o777 == 0o640
    assert not old.exists() and not list(tmp_path.rglob("*.tmp"))


def test_a_transaction_is_written_at_its_commit_or_not_at_all(tmp_path):
    f = DirFiles(tmp_path)
    f.put("kept", b"1")
    f.hold()
    f.put("a/new", b"2")
    f.delete("kept")
    assert f.get("a/new") == b"2" and f.get("kept") is None and not f.exists("kept")
    assert sorted(f.list()) == ["a/new"]
    assert not (tmp_path / "a" / "new").exists() and (tmp_path / "kept").exists()  # (not on the disk yet)
    f.release()
    assert (tmp_path / "a" / "new").read_bytes() == b"2" and not (tmp_path / "kept").exists()
    f.hold()
    f.put("never", b"3")
    f.release(commit=False)
    assert f.get("never") is None and not (tmp_path / "never").exists()


def test_a_store_rollback_leaves_no_files(world):
    alice = world.identity("alice")
    store = alice.store
    before = sorted(store.files.list())
    with pytest.raises(RuntimeError), store.tx():
        store.write_file("coulomb/x", b"never")
        raise RuntimeError("stop")
    assert sorted(store.files.list()) == before and store.read_file("coulomb/x") is None
