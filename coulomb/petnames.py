"""Petnames and the short ID tag: what I call someone, and telling apart two people who read the
same (design C.N.1).

A petname is mine alone: sealed in the own box (`coulomb.petname@1`: {"who": iid, "name"}), so
every device of mine knows it and nobody else does. It's never published: the site's pages draw
people as they call themselves; only what the app shows me uses it (`App.shown`).

Where someone's name reads as another's I know (`handles.skeleton`: case, accents and
look-alikes folded), the name is shown with their short ID tag (`mentions.short_id`), so a
stranger calling themselves after a friend can't pass as them. A petname is never tagged: I
chose it, and two of mine can't read the same.
"""

from __future__ import annotations

import unicodedata

from .box import BoxError
from .handles import scripts, skeleton
from .mentions import short_id

PETNAME = "coulomb.petname@1"  # in the own box: {"who": iid, "name": str}
PETNAME_MAX = 64  # characters


def clean(name: str) -> str:
    """A petname as kept: trimmed, one line, no control characters. Raises ValueError."""
    name = " ".join((name or "").split())
    if not name:
        raise ValueError("a name can't be empty")
    if len(name) > PETNAME_MAX:
        raise ValueError(f"a name can be at most {PETNAME_MAX} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Co", "Cs") for c in name):
        raise ValueError("a name can't hold control characters")
    return name


def tagged(name: str, iid: bytes) -> str:
    return f"{name} ({short_id(iid)})"


class Petnames:
    def __init__(self, app):
        self.app = app
        self.repo = app.repo
        self.me = app.me
        self._all: tuple | None = None  # (store's change seq, {iid: name})
        self._index: tuple | None = None  # (change seq, {skeleton: {iid}})

    def _box(self):
        return self.repo.mine_box()

    def _items(self) -> list[tuple[bytes, dict]]:
        box = self._box()
        if box is self.repo.box and self.repo.authority.box is None:
            return []
        try:
            return [(eid, r) for eid, r in box.items(PETNAME) if isinstance(r.get("who"), bytes)]
        except BoxError:
            return []

    def all(self) -> dict[bytes, str]:
        """{iid: what I call them} (the newest, where two devices set one at once)."""
        seq = self.repo.store.change_seq()
        if self._all is None or self._all[0] != seq:
            got = {}
            for _, r in self._items():
                if isinstance(r.get("name"), str) and r["name"]:
                    got[r["who"]] = r["name"]
            self._all = (seq, got)
        return self._all[1]

    def get(self, iid: bytes) -> str | None:
        return self.all().get(iid)

    def set(self, iid: bytes, name: str | None):
        """Call `iid` `name` (None: by their own name again). Refused for myself, or when another
        of my petnames reads the same."""
        if iid == self.me:
            raise ValueError("that's you: your name is in your profile")
        if name is not None:
            name = clean(name)
            sk = skeleton(name)
            other = next((i for i, n in self.all().items() if i != iid and skeleton(n) == sk), None)
            if other is not None:
                raise ValueError(f"you call someone else {self.all()[other]} already")
        mine = [eid for eid, r in self._items() if r["who"] == iid]
        box = self._box()
        with self.repo.batch():
            if name is not None and mine:
                box.edit(mine[-1], {"type": PETNAME, "who": iid, "name": name})
                mine = mine[:-1]
            elif name is not None:
                box.put({"type": PETNAME, "who": iid, "name": name})
            for eid in mine:
                box.delete(eid)

    # --- how people are shown ----------------------------------------------------------------

    def _known(self) -> dict[str, set[bytes]]:
        """{skeleton of a name: who I know reads so}: everyone I've a petname for, I follow, or a
        part knows (`known_people`: chat's conversations), and me."""
        seq = self.repo.store.change_seq()
        if self._index is None or self._index[0] != seq:
            pets = self.all()
            people = {self.me, *pets, *self.app.follows.following()}
            for p in self.app.parts:
                if hasattr(p, "known_people"):
                    people |= set(p.known_people())
            index: dict[str, set[bytes]] = {}
            for iid in people:  # (by what I call them and by their own name: a stranger taking either is tagged)
                for name in {pets.get(iid), self.app.profiles.name(iid)} - {None, ""}:
                    index.setdefault(skeleton(name), set()).add(iid)
            self._index = (seq, index)
        return self._index[1]

    def shown(self, iid: bytes, name: str | None) -> str:
        """What the app shows for `iid`, whose own name (or the app's stand-in for it) is `name`:
        my petname for them; else `name`, with their short tag when it reads as someone else's I
        know, or mixes scripts (a Cyrillic "а" among Latin letters)."""
        if iid == self.me:
            return name or ""
        pet = self.get(iid)
        if pet:
            return pet
        if not name:
            return name or ""
        others = self._known().get(skeleton(name), set()) - {iid}
        return tagged(name, iid) if others or len(scripts(name)) > 1 else name
