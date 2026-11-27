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

    def put(self, path: str, data: bytes) -> bool:
        """Write; returns False (and does nothing) if identical bytes are there."""
        raise NotImplementedError

    def delete(self, path: str) -> bool:
        raise NotImplementedError

    def exists(self, path: str) -> bool:
        return self.get(path) is not None

    def list(self, prefix: str = "") -> Iterator[str]:
        raise NotImplementedError


class MemFiles(Files):
    def __init__(self):
        self.data: dict[str, bytes] = {}

    def get(self, path):
        return self.data.get(path)

    def put(self, path, data):
        if self.data.get(path) == data:
            return False
        self.data[path] = bytes(data)
        return True

    def delete(self, path):
        return self.data.pop(path, None) is not None

    def exists(self, path):
        return path in self.data

    def list(self, prefix=""):
        return iter(sorted(p for p in self.data if p.startswith(prefix)))


class DirFiles(Files):
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, path: str) -> Path:
        if path.startswith("/") or ".." in path.split("/"):
            raise ValueError(f"bad path {path!r}")
        return self.root / path

    def get(self, path):
        try:
            return self._p(path).read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            return None

    def put(self, path, data):
        p = self._p(path)
        try:
            st = p.stat()
            if st.st_size == len(data) and p.read_bytes() == data:
                return False
        except FileNotFoundError:
            p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        return True

    def delete(self, path):
        try:
            self._p(path).unlink()
            return True
        except FileNotFoundError:
            return False

    def exists(self, path):
        return self._p(path).is_file()

    def list(self, prefix=""):
        base = self.root
        start = base / prefix.rsplit("/", 1)[0] if "/" in prefix else base  # walk only below the prefix's directory
        for dirpath, _dirs, names in os.walk(start):
            for n in names:
                if n.endswith(".tmp"):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, n), base).replace(os.sep, "/")
                if rel.startswith(prefix):
                    yield rel
