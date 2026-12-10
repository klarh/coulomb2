"""Posts to circles (design C.C.6): the microblog's records, sealed to a
circle with `repo.circles` instead of published in the clear.

A circle post is an ordinary post record (text, links, embeds) inside a
circle record; its images are sealed blobs whose keys ride in the embeds.
Replies, reactions and quotes of a circle post stay in its circle, and it
can't be reposted. Nothing here enters the derived site: cards are built
from the circle records the core opened (`coulomb.items`, app "circle"),
in the same shape `App.card` gives, through these build rules of a sealed
engine of the microblog's own (C.X):

    mb.cpost    (created, id)            top-level posts, every circle's
    mb.cpost.by (circle, created, id)    ... and one circle's
    mb.creply   (parent, created, id)    replies
    mb.creact   (target, id)             reactions
    mb.cblob    (image, id)              the keys of posts' sealed images
"""

from __future__ import annotations

from coulomb import media
from coulomb.box import BoxError, open_blob
from coulomb.circle import APP as CIRCLE
from coulomb.circle import _record
from coulomb.derive import Engine, Items
from coulomb.ids import (
    ckey,
    identity_text,
    object_text,
    owner_of,
    parse_object,
    split_oid,
    unckey,
)
from coulomb.mentions import at_map

from . import render, schema
from .render import FEED_DEPTH, FEED_WIDTH, HEART, TREE_DEPTH
from .schema import POST, REACT, first_oid, link_targets

BLOB_SLACK = 1 << 20  # (a sealed image is a little larger than the image: padding and the tag)
NS = "microblog"


def rules(eng: Engine):
    circle = Items(CIRCLE)

    def post(ctx, iid):
        x = ctx.item(iid)
        return x if x is not None and x["inner"]["type"] == POST else None

    @eng.index("mb.cpost", circle)
    def top(ctx, iid):
        x = post(ctx, iid)
        if x is None or first_oid(x["inner"], "reply") is not None:
            return []
        return [((x["at"], iid), {"id": iid, "cid": x["circle"], "created": x["at"]})]

    @eng.index("mb.cpost.by", circle)
    def top_by(ctx, iid):
        x = post(ctx, iid)
        if x is None or first_oid(x["inner"], "reply") is not None:
            return []
        return [((x["circle"], x["at"], iid), {"id": iid, "cid": x["circle"], "created": x["at"]})]

    @eng.index("mb.creply", circle)
    def reply(ctx, iid):
        x = post(ctx, iid)
        parent = first_oid(x["inner"], "reply") if x is not None else None
        return [((parent, x["at"], iid), {"id": iid})] if parent is not None else []

    @eng.index("mb.creact", circle)
    def react(ctx, iid):
        x = ctx.item(iid)
        if x is None or x["inner"]["type"] != REACT:
            return []
        return [((t, iid), {"id": iid}) for t in dict.fromkeys(link_targets(x["inner"], "react"))]

    @eng.index("mb.cblob", circle)
    def blob(ctx, iid):
        x = post(ctx, iid)
        out = {}
        for emb in (x["inner"].get("embeds") or []) if x is not None else ():
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes) and isinstance(emb.get("key"), bytes):
                out[emb["id"]] = emb["key"]
        return [((oid, iid), {"key": k}) for oid, k in out.items()]


class _Posts:
    """idx["posts"]: a circle post (in a posts circle) by its id, as `Circles.records` gives it, plus "cid"."""

    def __init__(self, items, names):
        self.items, self.names, self._seen = items, names, {}

    def get(self, eid, default=None):
        if eid not in self._seen:
            x = self.items.get(eid, CIRCLE)
            self._seen[eid] = {**_record(x), "cid": x["circle"]} if (
                x is not None and x["inner"]["type"] == POST and x["circle"] in self.names) else None
        got = self._seen[eid]
        return default if got is None else got

    def __getitem__(self, eid):
        got = self.get(eid)
        if got is None:
            raise KeyError(eid)
        return got

    def __contains__(self, eid) -> bool:
        return self.get(eid) is not None


class _Replies:
    def __init__(self, eng, posts):
        self.eng, self.posts = eng, posts

    def get(self, eid, default=None):
        got = [v["id"] for _, v in self.eng.scan("mb.creply", (eid,)) if v["id"] in self.posts]
        return got or default


class _Reacts:
    def __init__(self, eng, items, names):
        self.eng, self.items, self.names = eng, items, names

    def get(self, eid, default=None):
        out = []
        for _, v in self.eng.scan("mb.creact", (eid,)):
            x = self.items.get(v["id"], CIRCLE)
            if x is not None and x["circle"] in self.names:
                out.append({**_record(x), "cid": x["circle"]})
        return out or default


class Index(dict):
    """What `card`, `thread` and `rows` read: {"posts", "replies", "reacts",
    "names"}, each looked up in the built maps as it's asked (a page costs
    what it shows)."""

    def __init__(self, eng, items, names: dict):
        posts = _Posts(items, names)
        super().__init__(posts=posts, replies=_Replies(eng, posts), reacts=_Reacts(eng, items, names), names=names)
        self.eng = eng


class CirclePosts:
    def __init__(self, app):
        self.app = app
        self._keys: dict[bytes, bytes] = {}  # sealed image blob id -> key (of posts written here)
        self._eng: Engine | None = None
        self._items = None

    @property
    def engine(self) -> Engine:
        """The microblog's sealed engine over circle records (made again when the items are)."""
        items = self.app.repo.items
        if self._eng is None or self._items is not items:
            eng = Engine(self.app.store, ns=NS, book=items.book(), items=items)
            rules(eng)
            self._eng, self._items = eng, items
        return self._eng

    def built(self) -> Engine:
        self.app.repo.circles.opened()
        eng = self.engine
        eng.build()
        return eng

    @property
    def circles(self):
        return self.app.repo.circles

    def joined(self) -> list[dict]:
        """Circles for posts that I'm in: [{"cid", "name", ...}]."""
        return [c for c in self.circles.list() if c["status"] == "in" and c["kind"] == "posts"]

    def of(self, eid: bytes | None) -> bytes | None:
        """The circle a record is sealed to (None: a public one, or unknown)."""
        if eid is None:
            return None
        got = self.circles.find(eid)
        return got[0] if got else None

    # --- writing -----------------------------------------------------------------------

    def post(self, cid: bytes, text: str, reply_to, root, quote, mentions, cleaned, at=None) -> bytes:
        embeds = []
        for data, mime, alt in cleaned:
            oid, key = self.app.repo.put_sealed_blob(data)
            self._keys[oid] = key
            embeds.append({"id": oid, "key": key, "mime": mime, "alt": alt})
        return self.circles.seal(cid, schema.post(text, reply_to, root, quote, mentions, embeds, at))

    def at(self, cid: bytes, eid: bytes) -> dict:
        """A circle post's {handle: identity} (what its @mentions meant)."""
        rec = self._record(cid, eid)
        return at_map(rec["inner"]) if rec else {}

    def edit(self, cid: bytes, eid: bytes, text: str, mentions, at=None) -> bytes:
        rec = self._record(cid, eid)
        if rec is None or rec["author"] != self.app.me or rec["inner"]["type"] != POST:
            raise ValueError("can only edit your own posts")
        old = rec["inner"]
        if not text.strip() and not old.get("embeds") and first_oid(old, "quote") is None:
            raise ValueError("empty post")
        return self.circles.edit(cid, eid, schema.post(text, first_oid(old, "reply"), first_oid(old, "root"),
                                                       first_oid(old, "quote"), mentions, old.get("embeds") or (), at))

    def delete(self, cid: bytes, eid: bytes):
        rec = self._record(cid, eid)
        self.app.repo.delete(eid)
        for emb in (rec or {}).get("inner", {}).get("embeds") or []:
            if isinstance(emb.get("id"), bytes):
                self.app.repo.erase_blob(emb["id"])

    def react(self, cid: bytes, target: bytes, key: str, on: bool) -> bytes | None:
        rec = schema.react(target, key)
        mine = [r["id"] for r in self.index()["reacts"].get(target, [])
                if r["cid"] == cid and r["author"] == self.app.me and r["inner"].get("key") == rec["key"]]
        if on:
            return mine[0] if mine else self.circles.seal(cid, rec)
        with self.app.repo.batch():
            for eid in mine:
                self.app.repo.delete(eid)
        return None

    def _record(self, cid: bytes, eid: bytes) -> dict | None:
        got = self.circles.find(eid)
        return got[1] if got is not None and got[0] == cid else None

    # --- reading -------------------------------------------------------------------------

    def index(self) -> Index:
        """Every circle post and reaction I can read, looked up as asked:
        {"posts": {eid: rec}, "replies": {parent: [eid]}, "reacts": {target:
        [rec]}, "names": {cid: name}} (rec: `Circles.records`' item plus "cid")."""
        names = {c["cid"]: c["name"] for c in self.circles.list() if c["kind"] == "posts"}
        return Index(self.built(), self.app.repo.items, names)

    def card(self, eid: bytes, idx: dict, nested: bool = False, viewer: bytes | None = None) -> dict:
        app, me = self.app, viewer or self.app.me
        r = idx["posts"].get(eid)
        if r is None:
            return {"id": object_text(eid), "owner": identity_text(owner_of(eid)), "state": "missing",
                    "mine": owner_of(eid) == me, "url": None}
        inner, author = r["inner"], r["author"]
        parent = first_oid(inner, "reply")
        quote = first_oid(inner, "quote")
        av = app._avatar_id(author)
        out = {"id": object_text(eid), "owner": identity_text(author), "state": "ok", "mine": author == me,
               "url": None, "kind": "post", "name": app.name(author), "created": r["created"] or 0,
               "avatar": object_text(av) if av else None,
               "edited": r.get("edited") not in (None, r["created"]), "text": inner.get("text") or "",
               "tags": [], "at": {h: identity_text(i) for h, i in at_map(inner).items()},
               "reply_to": object_text(parent) if parent else None,
               "reply_name": app.name(owner_of(parent)) if parent else None,
               "embeds": [{"id": object_text(m["id"]), "alt": m.get("alt") or "", "mime": m.get("mime"),
                           "held": True} for m in inner.get("embeds") or [] if isinstance(m.get("id"), bytes)],
               "quote": self.card(quote, idx, True, viewer) if quote and not nested and quote in idx["posts"]
               else None,
               "circle": {"id": r["cid"].hex(), "name": idx["names"].get(r["cid"], "")}}
        if not nested:
            who: dict[str, set] = {}
            for x in idx["reacts"].get(eid, []):
                k = schema.reaction_key(x["inner"].get("key"))
                if k is not None:
                    who.setdefault(k, set()).add(x["author"])
            kids = idx["replies"].get(eid, [])
            out["counts"] = {"reply": len(kids), "repost": 0, "like": len(who.get(HEART, ())),
                             "react": {k: len(v) for k, v in sorted(who.items(), key=lambda kv: (-len(kv[1]), kv[0]))}}
            out["thread"] = self._size(eid, idx)
            out["my_reactions"] = sorted(k for k, v in who.items() if me in v)
            out["liked"] = HEART in out["my_reactions"]
            out["reposted"] = False
        return out

    def _size(self, eid: bytes, idx: dict, depth: int = 0) -> int:
        kids = idx["replies"].get(eid, [])
        return len(kids) + (sum(self._size(k, idx, depth + 1) for k in kids) if depth < 50 else 0)

    def rows(self, idx: dict, cid: bytes | None = None, before: bytes | None = None,
             n: int = 50) -> list[tuple[bytes, bytes]]:
        """Top-level posts (of one circle, or all), newest first, as (key, eid)
        rows that sort with Home's: the key is (created, owner, digest)."""
        eng, names = idx.eng, idx["names"]
        m, prefix = ("mb.cpost.by", (cid,)) if cid is not None else ("mb.cpost", ())
        bound = (unckey(before)[0] + 1,) if before is not None else None
        out = []
        while len(out) <= n:
            got = eng.scan(m, prefix, before=bound, reverse=True, limit=2 * n + 2)
            for _, v in got:
                k = ckey(v["created"] or 0, *split_oid(v["id"]))
                if v["cid"] in names and (before is None or k < before):
                    out.append((k, v["id"]))
            if len(got) < 2 * n + 2:
                break
            bound = got[-1][0]
        return sorted(out, reverse=True)[:n + 1]

    def thread(self, eid: bytes, idx: dict, viewer=None, muted=frozenset()) -> dict:
        """{"focus", "ancestors", "replies", "tree"} of a circle post (as `App.view`'s)."""
        chain, cur = [], idx["posts"].get(eid)
        while cur is not None and len(chain) < 50:
            parent = first_oid(cur["inner"], "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = idx["posts"].get(parent)
        kids = self._kids(eid, idx)
        return {"focus": self.card(eid, idx, viewer=viewer),
                "ancestors": [self.card(e, idx, viewer=viewer) for e in reversed(chain)],
                "replies": [self.card(e, idx, viewer=viewer) for e in kids],
                "tree": self._tree(kids, idx, 0, viewer, muted)}

    def _kids(self, eid: bytes, idx: dict) -> list[bytes]:
        return sorted(idx["replies"].get(eid, []), key=lambda e: (idx["posts"][e]["created"] or 0, e))

    def _tree(self, ids, idx, level, viewer, muted, depth=TREE_DEPTH, width=None) -> list[dict]:
        """(As App._tree.)"""
        out = []
        for r in render.newest([r for r in ids if owner_of(r) not in muted], width):
            kids = [k for k in self._kids(r, idx) if owner_of(k) not in muted]
            deeper = level + 1 < depth
            out.append({"card": self.card(r, idx, viewer=viewer),
                        "replies": self._tree(kids, idx, level + 1, viewer, muted, depth, width) if deeper else [],
                        "more": bool(kids) and not deeper,
                        "rest": max(0, len(kids) - width) if deeper and width else 0})
        return out

    def threads(self, cards: list[dict], idx: dict, muted: set, viewer: bytes | None = None) -> list[dict]:
        """A circle's feed as threads (render.threaded)."""
        def tree_of(c):
            kids = [k for k in self._kids(parse_object(c["id"]), idx) if owner_of(k) not in muted]
            return (self._tree(kids, idx, 0, viewer, muted, FEED_DEPTH, FEED_WIDTH), max(0, len(kids) - FEED_WIDTH))
        return render.threaded(cards, tree_of)

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """A sealed image of a circle post, opened (None: not one we know)."""
        key = self._keys.get(oid)
        if key is None:
            got = self.built().scan("mb.cblob", (oid,), limit=1)
            if not got:
                return None
            key = got[0][1]["key"]
        ct = self.app.store.get_object(oid)
        if ct is None and fetch:
            from coulomb.sync import fetch_object_any, subscriptions

            sub = subscriptions(self.app.store).get(split_oid(oid)[0])
            bases = list(sub["locations"]) if sub else []
            ct = fetch_object_any(self.app._fetcher(), bases, oid, "blob", media.IMAGE_MAX + BLOB_SLACK) \
                if bases else None
            if ct is not None:
                self.app.store.put_object(oid, "sealed", ct)  # (private media, `coulomb.keep`)
        if ct is None:
            return None
        try:
            return open_blob(ct, key)
        except BoxError:  # (altered, or not that image)
            return None
