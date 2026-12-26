"""Squares (design C.SQ): open communities, beside circles (closed ones).

A square is a public room (chat.rooms, C.O) whose record says it's a square.
Anyone can read it, anyone who joins can post in it, and its moderators keep
it: the room's records and team (coulomb.standing), its sequencer's order and
list, its chat (the room's messages). What a square adds is posts: a post,
an article or a reaction in a square is the microblog's ordinary public
record, on its author's site, with a `room` link to the square. So the
square's readers read it the way they read the room (chat reads, for a
joined room, whatever its people link to it), the square's moderators'
records apply to it, and it's also on its author's site like any post.

What this module keeps:

    mb.square@1  room -> {"admins", "mods", "banned", "hidden"}   (the public engine's: who
                 counts in a square, from the moderation records held, and what it hid)
    mb.sq        (room, top, created, id)   (an engine of its own, its work kept sealed like the
                 circles' feeds: posts and articles in squares; top: 1 for those starting a
                 thread, 0 for replies)

A square's feed is its threads, newest first; replies under them are the
microblog's replies, so a reply's page, counts and notifications are as for
any post. What the square's moderators hid, and what its banned wrote, is
left out wherever the square's posts show: its feed, a post's replies (on
my site's pages too), notifications. Its moderators see what they hid,
marked, to show it again.

Squares are public and chronological, as Home's pages are cut by time. A
square's posts by people I don't follow stay in the square: Home shows the
people I follow.
"""

from __future__ import annotations

from coulomb.derive import Ctx, Engine, Entities
from coulomb.ids import ckey, entity_of_key, owner_of, prefix_range, split_oid, unckey
from coulomb.index import links_prefix, time_prefix
from coulomb.standing import KINDS, ROOM, STANDING_KINDS, decide, entries, room_of

from .schema import WRITTEN, first_oid

DOMAIN = Entities("links", links_prefix("room"))  # (each record linked to a room)


NS = "microblog.squares"


def rules(eng: Engine):
    """The public engine's (views.make_engine): a square's standing. Moderation records are few,
    so it reads them by type from the store's `time` index (any room's), not through an index."""

    @eng.rule("mb.square@1")
    def standing(ctx: Ctx, rid: bytes):
        """Who counts in a square, and what its moderators hid: {"admins": [[iid, site]], "mods":
        [[iid, site]] (admins among them), "banned": [iid], "hidden": [item]}."""
        found = []
        for t in KINDS:
            for k, _ in ctx.range("time", *prefix_range(time_prefix(t))):
                e = ctx.entity(entity_of_key(k))
                if e is not None and e.live and e.record and room_of(e.record) == rid:
                    found += [{"kind": kind, **v} for kind, _t, v in entries(e.record, e.owner)]
        got = decide({owner_of(rid)}, [v for v in found if v["kind"] in STANDING_KINDS])
        team = set(got["mods"])
        hidden = sorted({v["target"] for v in found if v["kind"] == "hide" and v["by"] in team})
        return {"admins": [[i, loc] for i, loc in got["admins"].items()],
                "mods": [[i, loc] for i, loc in got["mods"].items()], "banned": sorted(got["banned"]),
                "hidden": hidden}


    @eng.index("mb.sq.site", DOMAIN)
    def threads(ctx: Ctx, eid: bytes):
        """(The public engine's: the pages of the squares a site shows.) Each post or article
        starting a thread in a square: (room, created, id)."""
        e = ctx.entity(eid)
        if e is None or not e.live or not e.record or e.record.get("type") not in WRITTEN:
            return []
        rid = room_of(e.record)
        if rid is None or first_oid(e.record, "reply") is not None:
            return []
        return [((rid, e.created or 0, eid), {"id": eid, "created": e.created or 0})]


def feed_rules(eng: Engine):
    @eng.index("mb.sq", DOMAIN)
    def posts(ctx: Ctx, eid: bytes):
        e = ctx.entity(eid)
        if e is None or not e.live or not e.record or e.record.get("type") not in WRITTEN:
            return []
        rid = room_of(e.record)
        if rid is None:
            return []
        top = int(first_oid(e.record, "reply") is None)
        return [((rid, top, e.created or 0, eid), {"id": eid, "by": e.owner, "created": e.created or 0})]


def moderated(ctx_or_engine, record: dict | None, eid: bytes) -> bool:
    """Whether a square's moderators left a record out: it's in a square that hid it, or whose
    team banned its author. (A rule's ctx, or the engine itself.)"""
    rid = room_of(record or {})
    if rid is None:
        return False
    s = ctx_or_engine.get("mb.square@1", rid)
    return eid in set(s["hidden"]) or owner_of(eid) in set(s["banned"])


class Squares:
    """The microblog's side of squares: what's held, as the app reads it."""

    def __init__(self, app):
        self.app = app
        self._eng: Engine | None = None
        self._items = None

    @property
    def engine(self) -> Engine:
        """The squares' feed engine (its work sealed in the private tier, as the circles' feeds')."""
        items = self.app.repo.items
        if self._eng is None or self._items is not items:
            eng = Engine(self.app.store, ns=NS, book=items.book(), items=items)
            feed_rules(eng)
            self._eng, self._items = eng, items
        return self._eng

    def built(self) -> Engine:
        eng = self.engine
        eng.build()
        return eng

    def room(self, rid: bytes) -> dict | None:
        """The square's record ({"name", "about", ...}), once read; None if it isn't one."""
        e = self.app.store.entity(rid)
        rec = e.record if e is not None and e.live else None
        return rec if rec and rec.get("type") == ROOM and rec.get("square") else None

    def of(self, eid: bytes | None) -> bytes | None:
        """The square a public record of the store is in, or None."""
        if eid is None:
            return None
        e = self.app.store.entity(eid)
        rid = room_of(e.record) if e is not None and e.record else None
        return rid if rid is not None and self.room(rid) is not None else None

    def standing(self, rid: bytes) -> dict:
        eng = self.app.engine
        eng.refresh()
        s = eng.get("mb.square@1", rid)
        return {"admins": {i: loc for i, loc in s["admins"]}, "mods": {i: loc for i, loc in s["mods"]},
                "banned": set(s["banned"]), "hidden": set(s["hidden"])}

    def moderated(self, eid: bytes, record: dict | None = None) -> bool:
        if record is None:
            e = self.app.store.entity(eid)
            record = e.record if e is not None else None
        eng = self.app.engine
        eng.refresh()
        return moderated(eng, record, eid)

    def rows(self, rid: bytes, before: bytes | None = None, n: int = 50, hidden: bool = False,
             muted=frozenset()) -> list[tuple[bytes, bytes]]:
        """A square's threads (posts and articles starting one), newest first, as (key, eid) rows
        that sort with Home's: (created, owner, digest); one more than `n` when there are more.
        Not what its moderators hid (`hidden`: those too, for its moderators) nor the banned's."""
        s = self.standing(rid)
        banned, gone = s["banned"], s["hidden"]
        eng = self.built()
        bound = (unckey(before)[0] + 1,) if before is not None else None
        out: list[tuple[bytes, bytes]] = []
        while len(out) <= n:
            got = eng.scan("mb.sq", (rid, 1), before=bound, reverse=True, limit=2 * n + 2)
            for _, v in got:
                eid = v["id"]
                k = ckey(v["created"], *split_oid(eid))
                if before is not None and k >= before:
                    continue
                if v["by"] in banned or v["by"] in muted or (eid in gone and not hidden):
                    continue
                e = self.app.store.entity(eid)
                if e is not None and e.live:
                    out.append((k, eid))
            if len(got) < 2 * n + 2:
                break
            bound = got[-1][0]
        return sorted(set(out), reverse=True)[:n + 1]
