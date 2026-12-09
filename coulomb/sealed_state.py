"""State a device keeps in its private tier (design C.K.4), and the list of
what that tier holds.

A part's state (messaging's, circles') is one file, `private/<name>.sealed`
under the private vault (`<name>.cbor` in plaintext, for development).
It's read once the private tier is open (`Locked` before), written only
when it changed, and never on a device not trusted with the box (C.K.2:
that state is the trusted devices' only).

`PRIVATE_FILES` is everything the tier may hold beside its keys, for the
code that moves, reseals or drops it all (`Repo`).
"""

from __future__ import annotations

from collections.abc import Callable

from .codec import decode, encode

STATES = {"dm": b"coulomb/dm", "circles": b"coulomb/circles"}  # name -> the seal's associated data
DATABASES = ("items.sqlite", "dm.sqlite", "search.sqlite")  # (each row sealed by its owner; moved with -wal and -shm)
PRIVATE_FILES = (*(f"{n}.{x}" for n in STATES for x in ("sealed", "cbor")), *DATABASES)


class SealedState:
    def __init__(self, repo, name: str, default: Callable[[], dict]):
        self.repo, self.name, self.aad, self.default = repo, name, STATES[name], default
        self._saved: bytes | None = None

    def _files(self):
        if self.repo.path is None:
            return None
        return self.repo.private_path(self.name + ".sealed"), self.repo.private_path(self.name + ".cbor")

    def load(self) -> dict:
        """The state as kept (or the default). Raises Locked while the private tier is."""
        vault = self.repo.private_vault
        f, data = self._files(), None
        if f and f[0].exists():
            data = decode(vault.unseal(f[0].read_bytes(), self.aad))
        elif f and f[1].exists():
            data = decode(f[1].read_bytes())
        return data or self.default()

    def save(self, st: dict) -> bool:
        """Keep `st`, if it changed since it was last kept here. Whether it wrote."""
        from .vault import write_atomic

        f = self._files()
        if f is None or self.repo.box_refused():
            return False
        data = encode(st)
        if data == self._saved:
            return False
        vault = self.repo.private_vault
        if vault is None:
            write_atomic(f[1], data)
        else:
            write_atomic(f[0], vault.seal(data, self.aad))
            if f[1].exists():
                f[1].unlink()
        self._saved = data
        return True

    def forget(self):
        """(The private tier locked.) What was last written is forgotten too."""
        self._saved = None
