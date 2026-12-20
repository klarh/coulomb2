"""Picture posts to circles (design C.C.6, C.G.1): the gallery's records sealed to a circle
with `repo.circles` instead of published in the clear, as the microblog's circle posts are.

A circle picture post is an ordinary picture post record (caption, pictures, links) inside a
circle record; its pictures are sealed blobs whose keys ride in the embeds. Comments on it and
reactions to it (and to its comments) stay in its circle. Nothing here enters the published
gallery: the views read the core's circle scope (`coulomb.scope`: the records of every circle
I'm in, opened, and their private links and blob keys) through a sealed engine of the
gallery's own, and give entities shaped like the held ones (`Sealed`), so the gallery's views
draw them the same way, with "circle" set.
"""

from __future__ import annotations

from coulomb import media
from coulomb.box import BoxError, open_blob
from coulomb.circle import APP as CIRCLE
from coulomb.circle import _record
from coulomb.derive import Engine
from coulomb.ids import ckey, owner_of, split_oid
from coulomb.scope import Scoped
from coulomb.scope import rules as scope_rules

from .schema import PHOTO

BLOB_SLACK = 1 << 20  # (a sealed picture is a little larger than the picture: padding and the tag)
NS = "gallery"


class Sealed:
    """A circle record I can read, opened: what the gallery's views read of an entity."""

    live = True
    stranger = False

    def __init__(self, r: dict, cid: bytes):
        self.id, self.owner, self.record = r["id"], r["author"], r["inner"]
        self.created, self.circle = r["created"] or 0, cid
        self.entry = {"c": r["created"], "m": r.get("edited") or r["created"]}


class GalleryCircles:
    def __init__(self, gallery):
        self.g = gallery
        self._keys: dict[bytes, bytes] = {}  # sealed picture blob id -> key (of posts written here)
        self._eng: Engine | None = None
        self._items = None

    @property
    def circles(self):
        return self.g.repo.circles

    @property
    def engine(self) -> Engine:
        """The gallery's sealed engine over circle records (made again when the items are)."""
        items = self.g.repo.items
        if self._eng is None or self._items is not items:
            eng = Engine(self.g.store, ns=NS, book=items.book(), items=items)
            scope_rules(eng)
            self._eng, self._items = eng, items
        return self._eng

    def scoped(self) -> Scoped:
        self.circles.opened()
        eng = self.engine
        eng.build()
        return Scoped(eng)

    def joined(self) -> list[dict]:
        """Circles I'm in (any kind: all can hold picture posts): [{"cid", "name", ...}]."""
        return [c for c in self.circles.list() if c["status"] == "in"]

    def names(self) -> dict[bytes, str]:
        return {c["cid"]: c["name"] for c in self.joined()}

    def of(self, eid: bytes | None) -> bytes | None:
        """The circle a record is sealed to (None: a public one, or unknown)."""
        if eid is None:
            return None
        got = self.circles.find(eid)
        return got[0] if got else None

    def entity(self, eid: bytes) -> Sealed | None:
        got = self.circles.find(eid)
        if got is None or got[0] not in self.names():
            return None
        return Sealed(got[1], got[0])

    # --- writing ---------------------------------------------------------------------------

    def embeds(self, cleaned) -> list[dict]:
        out = []
        for data, mime, alt, look in cleaned:
            oid, key = self.g.repo.put_sealed_blob(data)
            self._keys[oid] = key
            out.append({"id": oid, "key": key, "mime": mime, "alt": alt, **look})
        return out

    def seal(self, cid: bytes, inner: dict) -> bytes:
        if cid not in self.names():
            raise ValueError("not a circle you're in")
        return self.circles.seal(cid, inner)

    def edit(self, cid: bytes, eid: bytes, inner: dict) -> bytes:
        return self.circles.edit(cid, eid, inner)

    def delete(self, eid: bytes):
        got = self.circles.find(eid)
        self.g.repo.delete(eid)
        for emb in (got[1]["inner"].get("embeds") or []) if got else ():
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                self.g.repo.erase_blob(emb["id"])

    # --- reading ---------------------------------------------------------------------------

    def _sealed(self, ids, names) -> list[Sealed]:
        out = []
        for v in ids:
            if v["circle"] not in names:
                continue
            x = self.g.repo.items.get(v["id"], CIRCLE)
            if x is not None:
                out.append(Sealed(_record(x), x["circle"]))
        return out

    def linking(self, rel: str, target, type_: str | None = None) -> list[Sealed]:
        """Records in my circles with a `rel` link to `target`, oldest first."""
        return self._sealed(self.scoped().linking(rel, target, type_), self.names())

    def linking_mine(self, rel: str, type_: str) -> list[tuple[bytes, Sealed]]:
        """(target, record) for others' records in my circles with a `rel` link to something
        of mine (or to me): the circles' side of the notifications."""
        sc, names, me = self.scoped(), self.names(), self.g.me
        out, seen = [], set()
        for _, v in sc.eng.scan(f"{sc.p}.links", (rel,)):
            if v["type"] != type_ or v["from"] == me or v["id"] in seen:
                continue
            seen.add(v["id"])
            for s in self._sealed([v], names):
                tgt = next((x[1] for x in s.record.get("links") or [] if isinstance(x, list) and len(x) == 2
                            and x[0] == rel and isinstance(x[1], bytes) and x[1][:len(me)] == me), None)
                if tgt is not None:
                    out.append((tgt, s))
        return out

    def presented(self, eid: bytes, by: bytes, cid: bytes) -> dict:
        """`by`'s newest presentation record about `eid`, sealed in circle `cid` ({"hints",
        "embeds"}, cleaned; {} if none): how `by` shows it (the curator layer), kept in the circle."""
        from microblog import look as look_mod
        from microblog.schema import PRESENTATION

        for v in reversed(self.scoped().linking("style", eid, PRESENTATION)):
            if v["from"] != by or v["circle"] != cid:
                continue
            x = self.g.repo.items.get(v["id"], CIRCLE)
            if x is not None and isinstance(x.get("inner"), dict):
                embs = x["inner"].get("embeds_look")
                return {"hints": look_mod.clean_hints(x["inner"].get("hints")),
                        "embeds": [look_mod.embed_look(e) if isinstance(e, dict) else {}
                                   for e in (embs if isinstance(embs, list) else [])[:16]]}
        return {}

    def hidden_by(self, eid: bytes, by: bytes, cid: bytes) -> bool:
        """Whether `by` hid `eid` in circle `cid` (a picture post's author hiding a comment on
        it: every member's app leaves it out, as the author's gallery pages would)."""
        return (self.presented(eid, by, cid).get("hints") or {}).get("hidden") in (True, "all")

    def rows(self, cid: bytes | None = None, before: bytes | None = None, n: int = 30,
             owner: bytes | None = None) -> list[tuple[bytes, Sealed]]:
        """Picture posts in my circles (one circle's, or all; `owner`: one person's), newest
        first, as (key, record) rows that sort with the held ones' time keys (created, owner,
        digest), older than `before`."""
        sc, names = self.scoped(), self.names()
        at = None
        if before is not None:
            from coulomb.ids import unckey

            at = unckey(before)[0] + 1
        out: list[tuple[bytes, Sealed]] = []
        while True:
            got = sc.latest(PHOTO, cid, at, limit=2 * n + 2)
            for v in got:
                if v["circle"] not in names or (owner is not None and v["from"] != owner):
                    continue
                k = ckey(v["at"] or 0, *split_oid(v["id"]))
                if before is None or k < before:
                    out += [(k, s) for s in self._sealed([v], names)]
            if len(got) < 2 * n + 2 or len(out) > n:
                break
            at = got[-1]["at"]
        return sorted(out, key=lambda r: r[0], reverse=True)[:n + 1]

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """A sealed picture of a circle post, opened (None: not one I can open)."""
        key = self._keys.get(oid)
        if key is None:
            key = self.scoped().blob_key(oid)
            if key is None:
                return None
        st = self.g.store
        ct = st.get_object(oid)
        if ct is None and fetch:
            from coulomb.sync import fetch_object_any, subscriptions

            sub = subscriptions(st).get(split_oid(oid)[0])
            bases = list(sub["locations"]) if sub else []
            ct = fetch_object_any(self.g.host.reader(), bases, oid, "blob", media.IMAGE_MAX + BLOB_SLACK) \
                if bases else None
            if ct is not None:
                st.put_object(oid, "sealed", ct)  # (private media, `coulomb.keep`)
        if ct is None:
            return None
        try:
            return open_blob(ct, key)
        except BoxError:  # (altered, or not that picture)
            return None

    def sealed_image(self, oid: bytes) -> bool:
        """Whether a picture is a circle post's (its address is the app's, never a site's)."""
        return oid in self._keys or owner_of(oid) is not None and self.scoped().blob_key(oid) is not None
