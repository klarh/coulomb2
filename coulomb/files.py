"""Content storage: plain files at their published paths.

A device's content lives in a directory laid out exactly like a published
location (`coulomb/…` for its own identity, `coulomb/src/<id>/…` for imported
evidence, plus any rendered site files). It is a *partial clone*: any subset
is valid, everything is content-addressed or signed, and anything missing can
be fetched from a location with the same path. SQLite (`store.py`) only
indexes these files and can be rebuilt from them.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator


class Files:
    """Minimal file-store interface (paths are '/'-separated, relative)."""

    def get(self, path: str) -> bytes | None:
        raise NotImplementedError

    def put(self, path: str, data: bytes, derived: bool = False) -> bool:
        """Write; returns False (and does nothing) if identical bytes are there.
        `derived`: bytes that can be computed again (a memo), so not worth a
        flush to the disk: whoever reads them checks them."""
        raise NotImplementedError

    def delete(self, path: str, derived: bool = False) -> bool:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        return self.get(path) is not None

    def list(self, prefix: str = "") -> Iterator[str]:
        raise NotImplementedError

    def hold(self):
        """(A transaction begins.) Writes from now are made durable together, at `release`."""

    def release(self, commit: bool = True):
        """(The transaction ends.) What was written while held, made durable -- or, not committed, dropped."""


class MemFiles(Files):
    def __init__(self):
        self.data: dict[str, bytes] = {}

    def get(self, path):
        return self.data.get(path)

    def put(self, path, data, derived=False):
        if self.data.get(path) == data:
            return False
        self.data[path] = bytes(data)
        return True

    def delete(self, path, derived=False):
        return self.data.pop(path, None) is not None

    def exists(self, path):
        return path in self.data

    def list(self, prefix=""):
        return iter(sorted(p for p in self.data if p.startswith(prefix)))


class DirFiles(Files):
    """Files in a directory, each written whole and durably (`coulomb.durable`).
    While held (a store transaction) writes are kept here, seen by this
    store's reads, and written together when it commits -- before the index
    that points at them -- or not at all if it rolls back."""

    def __init__(self, root: str | Path, mode: int = 0o644):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self._held = 0
        self._tx: dict[str, tuple[bytes | None, bool]] = {}  # (path: (bytes or None: removed, derived))

    def hold(self):
        self._held += 1

    def release(self, commit: bool = True):
        self._held -= 1
        if self._held == 0:
            ops, self._tx = self._tx, {}
            if commit and ops:
                self._write({path: d for path, (d, _) in ops.items()}, {path for path, (_, dv) in ops.items() if dv})

    def _write(self, ops: dict, derived=()):
        from .durable import write_all

        write_all({self._p(path): d for path, d in ops.items()}, self.mode, {self._p(path) for path in derived})

    def _p(self, path: str) -> Path:
        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError(f"bad path {path!r}")
        return self.root / path

    def get(self, path):
        if path in self._tx:
            return self._tx[path][0]
        try:
            return self._p(path).read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    def put(self, path, data, derived=False):
        p = self._p(path)
        if path in self._tx:
            if self._tx[path][0] == data:
                return False
        else:
            try:
                if p.stat().st_size == len(data) and p.read_bytes() == data:
                    return False
            except FileNotFoundError:
                pass
        if self._held:
            self._tx[path] = (bytes(data), derived)
        else:
            self._write({path: bytes(data)}, {path} if derived else ())
        return True

    def delete(self, path, derived=False):
        if self.get(path) is None:
            return False
        if self._held:
            self._tx[path] = (None, derived)
        else:
            self._write({path: None}, {path} if derived else ())
        return True

    def exists(self, path):
        if path in self._tx:
            return self._tx[path][0] is not None
        return self._p(path).is_file()

    def list(self, prefix=""):
        base = self.root
        start = base / prefix.rsplit("/", 1)[0] if "/" in prefix else base  # walk only below the prefix's directory
        for dirpath, _dirs, names in os.walk(start):
            for n in names:
                if n.endswith(".tmp"):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, n), base).replace(os.sep, "/")
                if rel.startswith(prefix) and (rel not in self._tx or self._tx[rel][0] is not None):
                    yield rel
        for rel, (d, _) in list(self._tx.items()):  # (written in this transaction, not on the disk yet)
            if d is not None and rel.startswith(prefix) and not self._p(rel).is_file():
                yield rel
