"""Writes that survive a crash or a power cut. A file is written beside its
place, flushed to the disk, renamed over it, and then its directory is
flushed, so after a crash it's either the old file or the new one, whole --
never an empty or half-written one. Without the flushes a filesystem may
make the rename durable before the data, and the index (which SQLite
flushes at each commit) would point at a file that's empty.

`write_atomic` does one file. `write_all` does a transaction's files: each
flushed, then each directory once -- or, for many files on Linux, all of
them written, one flush of the whole filesystem (`syncfs`), all renamed,
one more: two flushes, however many files. (`syncfs` also flushes whatever
else is waiting to be written on that filesystem, so it's kept for big
batches, where it's far cheaper than a flush per file.)

Bytes that can be computed again (memo values) are written the same way,
without the flushes: their readers check them.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

SYNCFS_AT = 24  # (files in one batch from which a whole-filesystem flush is cheaper than one per file)


def _syncfs_fn():
    import sys

    if not sys.platform.startswith("linux"):
        return None
    try:
        import ctypes

        fn = ctypes.CDLL(None, use_errno=True).syncfs
    except (ImportError, OSError, AttributeError):
        return None
    fn.argtypes = [ctypes.c_int]
    return fn


_syncfs = _syncfs_fn()


def _sync_fs_of(d: Path) -> bool:
    """Flush the whole filesystem `d` is on. False: couldn't (flush each file instead)."""
    while not d.is_dir() and d != d.parent:
        d = d.parent
    fd = os.open(str(d), os.O_RDONLY)
    try:
        return _syncfs(fd) == 0
    finally:
        os.close(fd)


def _flush_dir(d: Path):
    """Make a directory's entries (a rename, a new file, a removal) durable. (Not on Windows, which can't open one.)"""
    if os.name == "nt":
        return
    try:
        fd = os.open(str(d), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # (some filesystems don't flush directories: nothing more to do)
    finally:
        os.close(fd)


def _write_tmp(p: Path, data: bytes, mode: int, flush: bool) -> Path:
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)  # (the mode from the start)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)  # (a .tmp left by a crash kept its old mode)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        if flush:
            os.fsync(fd)
    finally:
        os.close(fd)
    return tmp


def write_atomic(path, data: bytes, mode: int = 0o600):
    """Write a file whole, durably (see the module)."""
    p = Path(path)
    os.replace(_write_tmp(p, data, mode, True), p)
    _flush_dir(p.parent)


def write_all(files: dict, mode: int = 0o600, derived=frozenset()):
    """A transaction's files ({path: bytes, or None to remove}), each whole;
    durable when this returns, but those in `derived` (see the module)."""
    files = {Path(p): d for p, d in files.items()}
    derived = {Path(p) for p in derived}
    kept = [p for p in files if p not in derived]
    batch = _syncfs is not None and len(kept) >= SYNCFS_AT
    renames = []
    for p, data in files.items():
        if data is not None:
            p.parent.mkdir(parents=True, exist_ok=True)
            renames.append((_write_tmp(p, data, mode, flush=not batch and p not in derived), p))
    if batch and not _sync_fs_of(kept[0].parent):
        batch = False
        for tmp, p in renames:
            if p not in derived:
                _fsync_path(tmp)
    for tmp, p in renames:
        os.replace(tmp, p)
    for p, data in files.items():
        if data is None:
            try:
                p.unlink()
            except FileNotFoundError:
                pass
    if not kept:
        return
    if batch and _sync_fs_of(kept[0].parent):
        return
    for d in {p.parent for p in kept}:
        _flush_dir(d)


def _fsync_path(p: Path):
    fd = os.open(str(p), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class locked:  # (used as `with locked(path):`)
    """A read-modify-write of `path` by one process (and thread) at a time:
    an exclusive lock on `path`.lock, which the kernel drops if the process dies."""

    _threads: ClassVar[dict] = {}  # (path: a lock for this process's threads)

    def __init__(self, path):
        import threading

        self.path = Path(str(path) + ".lock")
        self._t = locked._threads.setdefault(str(self.path), threading.Lock())
        self._fd = -1

    def __enter__(self):
        import fcntl

        self._t.acquire()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except BaseException:
            if self._fd >= 0:
                os.close(self._fd)
            self._t.release()
            raise
        return self

    def __exit__(self, *exc):
        os.close(self._fd)  # (and the lock with it)
        self._t.release()
