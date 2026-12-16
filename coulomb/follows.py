"""Following: whom an identity reads, the core's (design C.B.6, C.X.9).

A follow is either a public record in the repository (`coulomb.follow@1`
with a "follow" link: others see it, it's what makes "X followed you"
possible) or the same, sealed in the own box (C.L.7: who you follow stays
private, yet every device of yours knows). "Publish who I follow" is a
setting of the identity, in the own box, the default for new follows.

As a part of the app (`coulomb.app.App`) it's a reader: it wants each
account followed at its locations, and nothing of them by itself -- what's
read of someone followed is each part's (`of(iid)`: the microblog's posts,
messaging's device keys and tags).
"""

from __future__ import annotations

from .box import BoxError
from .ids import entity_of_key, prefix_range
from .index import links_prefix
from .reading import Want

FOLLOW = "coulomb.follow@1"  # public: {"links": [["follow", iid]], "locations"}; in the own box: {"follow", "locations"}
SETTINGS = "coulomb.follows@1"  # {"public": bool} in the own box
OLD_SETTINGS = "microblog.settings@1"  # (where "public_follows" was kept, when follows were the microblog's)


def record(iid: bytes, locations: list[str]) -> dict:
    """A public follow."""
    return {"type": FOLLOW, "links": [["follow", iid]], "locations": list(locations)}


def _locs(r: dict) -> list[str]:
    return [u for u in r.get("locations") or [] if isinstance(u, str)]


class Follows:
    def __init__(self, app):
        self.app = app
        self.repo = app.repo
        self.me = app.me

    # --- where they're kept -------------------------------------------------------------------

    def _box(self):
        return self.repo.mine_box((FOLLOW, SETTINGS))

    def _items(self, type_: str) -> list[tuple[bytes, dict]]:
        """Own-box items of a type ([] on a device that holds neither key yet)."""
        box = self._box()
        if box is self.repo.box and self.repo.authority.box is None:
            return []
        try:
            return box.items(type_)
        except BoxError:
            return []

    def _private(self) -> list[tuple[bytes, bytes, list[str]]]:
        return [(eid, r["follow"], _locs(r)) for eid, r in self._items(FOLLOW) if isinstance(r.get("follow"), bytes)]

    def _public(self) -> list[tuple[bytes, bytes, list[str]]]:
        store, out = self.repo.store, []
        for k, _ in store.range("links", *prefix_range(links_prefix("follow")), owner=self.me):
            e = store.entity(entity_of_key(k))
            if not (e and e.live and e.type == FOLLOW and e.record):
                continue
            for rel, t in e.record.get("links") or []:
                if rel == "follow" and isinstance(t, bytes) and t != self.me:
                    out.append((e.id, t, _locs(e.record)))
        return out

    # --- what they are ------------------------------------------------------------------------

    def following(self, public: bool | None = None) -> dict[bytes, list[str]]:
        """Accounts I follow -> locations (public=True/False: only those)."""
        out = {}
        if public is not False:
            out.update({iid: locs for _, iid, locs in self._public()})
        if public is not True:
            out.update({iid: locs for _, iid, locs in self._private()})
        out.pop(self.me, None)
        return out

    def of_one(self, iid: bytes) -> tuple[list[str], bool] | None:
        """Whether I follow `iid`: (locations, public) or None, as `following()` has it (the
        box's locations over a public record's), reading only that account's public follow
        records (an index range) and the box's follows -- no other account's records."""
        if iid == self.me:
            return None
        public = private = None
        store = self.repo.store
        for k, _ in store.range("links", *prefix_range(links_prefix("follow", iid)), owner=self.me):
            e = store.entity(entity_of_key(k))
            if e and e.live and e.type == FOLLOW and e.record and \
                    any(rel == "follow" and t == iid for rel, t in e.record.get("links") or []):
                public = _locs(e.record)
        for _, who, locs in self._private():
            if who == iid:
                private = locs
        if public is None and private is None:
            return None
        return (private if private is not None else public), public is not None

    def public(self) -> bool:
        """Whether new follows are public ("publish who I follow")."""
        items = self._items(SETTINGS)
        if items:
            return bool(items[-1][1].get("public"))
        old = self._items(OLD_SETTINGS)
        return bool(old and old[-1][1].get("public_follows"))

    # --- changing them ------------------------------------------------------------------------

    def follow(self, iid: bytes, location: str, public: bool | None = None):
        """Follow `iid` at `location` (public: the setting, by default), and read it at once."""
        if iid == self.me:
            raise ValueError("that's you")
        if not location.endswith("/"):
            location += "/"
        public = self.public() if public is None else public
        if iid not in self.following():
            if public:
                self.repo.create(record(iid, [location]))
            else:
                self._box().put({"type": FOLLOW, "follow": iid, "locations": [location]})
        self.app.subscribe()

    def unfollow(self, iid: bytes):
        with self.repo.batch():
            for eid, who, _ in self._public() + self._private():
                if who == iid:
                    self.repo.delete(eid)
        self.app.subscribe()  # (dropped, unless another part still reads them: then read for that only)

    def set_public(self, on: bool):
        """"Publish who I follow": move every follow to public records (on) or
        into the own box (off), and make it the default for new follows.
        Turning it off deletes the public records; copies others already
        fetched can't be recalled."""
        with self.repo.batch():
            if on:
                for eid, iid, locs in self._private():
                    self.repo.create(record(iid, locs))
                    self.repo.delete(eid)
            else:
                for eid, iid, locs in self._public():
                    self._box().put({"type": FOLLOW, "follow": iid, "locations": locs})
                    self.repo.delete(eid)
            items = self._items(SETTINGS)
            if items:
                self._box().edit(items[-1][0], {**items[-1][1], "public": bool(on)})
            else:
                self._box().put({"type": SETTINGS, "public": bool(on)})

    # --- as a reader (`coulomb.reading`) ------------------------------------------------------

    def wants(self) -> dict[bytes, Want]:
        """Each account followed, at its locations; private unless followed in public."""
        public = self.following(public=True)
        return {iid: Want(list(locs), private=iid not in public) for iid, locs in self.following().items()}

    @staticmethod
    def of(iid: bytes) -> list:
        return []

    def upkeep(self):
        pass
