"""Posts to circles (design C.C.6): the microblog's records, sealed to a
circle with `repo.circles` instead of published in the clear.

A circle post is an ordinary post record (text, links, embeds) inside a
circle record; its images are sealed blobs whose keys ride in the embeds.
Replies, reactions and quotes of a circle post stay in its circle, and it
can't be reposted. Nothing here enters the derived site: cards are built
from the opened records, in memory, in the same shape `App.card` gives.
"""

from __future__ import annotations

from coulomb.box import BoxError, open_blob
from coulomb.ids import ckey, identity_text, object_text, owner_of, split_oid
from coulomb.mentions import at_map

from . import media, schema
from .render import HEART, TREE_DEPTH
from .schema import POST, REACT, first_oid, link_targets

BLOB_SLACK = 1 << 20  # (a sealed image is a little larger than the image: padding and the tag)


class CirclePosts:
    def __init__(self, app):
        self.app = app
        self._keys: dict[bytes, bytes] = {}  # sealed image blob id -> key (from posts seen)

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
        mine = [r["id"] for r in self.circles.records(cid, REACT)
                if r["author"] == self.app.me and target in link_targets(r["inner"], "react")
                and r["inner"].get("key") == rec["key"]]
        if on:
            return mine[0] if mine else self.circles.seal(cid, rec)
        with self.app.repo.batch():
            for eid in mine:
                self.app.repo.delete(eid)
        return None

    def _record(self, cid: bytes, eid: bytes) -> dict | None:
        return next((r for r in self.circles.records(cid) if r["id"] == eid), None)

    # --- reading -------------------------------------------------------------------------

    def index(self) -> dict:
        """Every circle post and reaction I can read: {"posts": {eid: rec},
        "replies": {parent: [eid]}, "reacts": {target: [rec]}, "names": {cid: name}}
        (rec: `Circles.records`' item plus "cid")."""
        posts, replies, reacts, names = {}, {}, {}, {}
        for c in self.circles.list():
            if c["kind"] != "posts":
                continue
            names[c["cid"]] = c["name"]
            for r in self.circles.records(c["cid"]):
                r = {**r, "cid": c["cid"]}
                t = r["inner"]["type"]
                if t == POST:
                    posts[r["id"]] = r
                    for emb in r["inner"].get("embeds") or []:
                        if isinstance(emb.get("id"), bytes) and isinstance(emb.get("key"), bytes):
                            self._keys[emb["id"]] = emb["key"]
                elif t == REACT:
                    for tgt in link_targets(r["inner"], "react"):
                        reacts.setdefault(tgt, []).append(r)
        for eid, r in posts.items():
            parent = first_oid(r["inner"], "reply")
            if parent is not None:
                replies.setdefault(parent, []).append(eid)
        return {"posts": posts, "replies": replies, "reacts": reacts, "names": names}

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
            out["reposted"] = out["bookmarked"] = False
        return out

    def _size(self, eid: bytes, idx: dict, depth: int = 0) -> int:
        kids = idx["replies"].get(eid, [])
        return len(kids) + (sum(self._size(k, idx, depth + 1) for k in kids) if depth < 50 else 0)

    def rows(self, idx: dict, cid: bytes | None = None, before: bytes | None = None,
             n: int = 50) -> list[tuple[bytes, bytes]]:
        """Top-level posts (of one circle, or all), newest first, as (key, eid)
        rows that sort with Home's: the key is (created, owner, digest)."""
        out = []
        for eid, r in idx["posts"].items():
            if first_oid(r["inner"], "reply") is not None or (cid is not None and r["cid"] != cid):
                continue
            k = ckey(r["created"] or 0, *split_oid(eid))
            if before is None or k < before:
                out.append((k, eid))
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

    def _tree(self, ids, idx, level, viewer, muted) -> list[dict]:
        out = []
        for r in ids:
            if owner_of(r) in muted:
                continue
            kids = self._kids(r, idx)
            deeper = level + 1 < TREE_DEPTH
            out.append({"card": self.card(r, idx, viewer=viewer),
                        "replies": self._tree(kids, idx, level + 1, viewer, muted) if deeper else [],
                        "more": bool(kids) and not deeper})
        return out

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """A sealed image of a circle post, opened (None: not one we know)."""
        key = self._keys.get(oid)
        if key is None:
            self.index()
            key = self._keys.get(oid)
            if key is None:
                return None
        ct = self.app.store.get_object(oid)
        if ct is None and fetch:
            from coulomb.sync import fetch_object_any, subscriptions

            sub = subscriptions(self.app.store).get(split_oid(oid)[0])
            bases = list(sub["locations"]) if sub else []
            ct = fetch_object_any(self.app._fetcher(), bases, oid, "blob", media.IMAGE_MAX + BLOB_SLACK) \
                if bases else None
            if ct is not None:
                self.app.store.put_object(oid, "blob", ct)
        if ct is None:
            return None
        try:
            return open_blob(ct, key)
        except BoxError:  # (altered, or not that image)
            return None
