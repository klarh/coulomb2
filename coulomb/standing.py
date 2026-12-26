"""Who counts in a room (design C.O, C.SQ): its owners, admins and moderators,
who's banned and what's hidden, from the moderation records people publish.

A room's records are public records in their authors' repositories (or
sealed in a circle, C.G), linked to the room. Every reader works out the
same standing from them, so nobody has to be trusted to enforce it:

    chat.mod@1    {?"location", ?"admin": true, "links": [["room", r], ["chat-mod", iid]]}
    chat.unmod@1  {"links": [["room", r], ["chat-unmod", iid]]}
    chat.ban@1    {"links": [["room", r], ["chat-ban", iid]]}
    chat.hide@1   {"links": [["room", r], ["chat-hide", item]]}
    chat.member@1 {"location", "links": [["room", r], ["chat-member", iid]]}

The team grows by itself: the owners (a room's owner; a circle's admins)
name admins, admins name admins, and every moderator names moderators. A
naming counts while whoever made it counts, so taking someone off the team
takes off whoever only they named. Undoing one's own naming is deleting it;
an admin takes a moderator off the team (and an owner, an admin) with an
`unmod`, whoever named them. A ban counts from a moderator against someone
off the team, from an admin against a moderator, and from an owner against
an admin; the banned don't count as moderators. A hide counts from any
moderator. Owners can't be taken off or banned.

`chat.unmod@1` and the `admin` field are newer than the rest: an app from
before them reads an admin as a moderator, and doesn't read an unmod at all.
"""

from __future__ import annotations

ROOM = "chat.room@1"
MOD, UNMOD, HIDE, BAN, MEMBER = "chat.mod@1", "chat.unmod@1", "chat.hide@1", "chat.ban@1", "chat.member@1"
KINDS = {MOD: ("mod", "chat-mod"), UNMOD: ("unmod", "chat-unmod"), HIDE: ("hide", "chat-hide"),
         BAN: ("ban", "chat-ban"), MEMBER: ("member", "chat-member")}  # (type: (kind, its link))
STANDING_KINDS = ("mod", "unmod", "ban")  # (what `decide` reads; hides only need the team)


def room_of(record: dict) -> bytes | None:
    """The room a record is in (its `room` link), or None."""
    return next((t for rel, t in record.get("links") or [] if rel == "room" and isinstance(t, bytes)), None)


def entries(record: dict, by: bytes) -> list[tuple[str, bytes, dict]]:
    """A moderation record's [(kind, target, {"by", "target", "loc", "admin"})], one per target."""
    kind_rel = KINDS.get(record.get("type"))
    if kind_rel is None:
        return []
    kind, rel = kind_rel
    loc = record.get("location")
    loc = loc if isinstance(loc, str) else None
    admin = kind == "mod" and record.get("admin") is True
    targets = dict.fromkeys(t for x, t in record.get("links") or [] if x == rel and isinstance(t, bytes))
    return [(kind, t, {"by": by, "target": t, "loc": loc, "admin": admin}) for t in targets]


def decide(top, found) -> dict:
    """The standing of a room whose owners are `top`, from its moderation entries `found`
    ([{"kind", "by", "target", "loc", "admin"}]): {"admins": {iid: site}, "mods": {iid: site}
    (admins among them, owners first), "banned": {iid}}. Sites are None where no naming
    gave one (an owner's: the reader knows it already)."""
    top = set(top)
    names = [v for v in found if v["kind"] == "mod"]
    unmods = [v for v in found if v["kind"] == "unmod"]
    bans = [v for v in found if v["kind"] == "ban"]

    def closure(start: dict, admin_only: bool, out_of: set) -> dict:
        got, grew = dict(start), True
        while grew:
            grew = False
            for v in names:
                t = v["target"]
                if v["by"] in got and t not in got and t not in out_of and (v["admin"] or not admin_only):
                    got[t] = v["loc"]
                    grew = True
        return got

    owners = {i: None for i in sorted(top)}
    gone_admin: set = set()
    gone_mod: set = set()
    for _ in range(8):  # (a fixed point: each round only takes away what the last one gave)
        admins = closure(owners, True, gone_admin)
        mods = closure(admins, False, gone_mod)
        banned = {v["target"] for v in bans
                  if v["target"] not in top and v["by"] in mods
                  and (v["target"] not in mods or v["by"] in admins)
                  and (v["target"] not in admins or v["by"] in top)}
        off_admin = {v["target"] for v in unmods if v["by"] in top and v["target"] not in top}
        off_mod = {v["target"] for v in unmods if v["by"] in admins and v["target"] not in top
                   and (v["target"] not in admins or v["by"] in top)}
        nxt_admin, nxt_mod = (off_admin | banned) - top, (off_mod | off_admin | banned) - top
        if nxt_admin == gone_admin and nxt_mod == gone_mod:
            break
        gone_admin, gone_mod = nxt_admin, nxt_mod
    return {"admins": admins, "mods": mods, "banned": banned}


def square_standing(rng, entity, rid: bytes) -> dict:
    """A square's standing from the moderation records held (any part's reading of it: the
    microblog's mb.square@1, the gallery's): {"admins": [[iid, site]], "mods": [[iid, site]]
    (admins among them), "banned": [iid], "hidden": [item]}. `rng(lo, hi)`: the `time` index's
    keys in [lo, hi); `entity(eid)`: what the store holds. Moderation records are few, so
    they're read by type, not through an index."""
    from .ids import entity_of_key, owner_of, prefix_range
    from .index import time_prefix

    found = []
    for t in KINDS:
        for k in rng(*prefix_range(time_prefix(t))):
            e = entity(entity_of_key(k))
            if e is not None and e.live and e.record and room_of(e.record) == rid:
                found += [{"kind": kind, **v} for kind, _t, v in entries(e.record, e.owner)]
    got = decide({owner_of(rid)}, [v for v in found if v["kind"] in STANDING_KINDS])
    team = set(got["mods"])
    hidden = sorted({v["target"] for v in found if v["kind"] == "hide" and v["by"] in team})
    return {"admins": [[i, loc] for i, loc in got["admins"].items()],
            "mods": [[i, loc] for i, loc in got["mods"].items()], "banned": sorted(got["banned"]),
            "hidden": hidden}
