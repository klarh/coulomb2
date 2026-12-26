"""Public rooms (design C.O): conversations anyone can read, in one agreed
order, with nothing encrypted.

Everything said is a public record in its author's own repository, linked
to the room, so it is published, verified, edited and deleted like any
record:

    chat.room@1   {"name", "about", ?"sequencer": {"url", "key"}, "listed"}   (the owner's)
    chat.say@1    {"text", ?"embeds": [{"id", "mime", "alt"}], "links": [["room", room], ?["chat-reply", say]]}
    chat.react@1  {"key", "links": [["room", room], ["chat-react", say]]}

Moderation is records too, read and verified like the rest (who counts:
coulomb.standing):

    chat.mod@1    {"location", ?"admin", "links": [["room", room], ["chat-mod", iid]]}  (a moderator's)
    chat.unmod@1  {"links": [["room", room], ["chat-unmod", iid]]}                   (an admin's)
    chat.hide@1   {"links": [["room", room], ["chat-hide", item]]}                   (a moderator's)
    chat.ban@1    {"links": [["room", room], ["chat-ban", iid]]}                     (ditto)
    chat.member@1 {"location", "links": [["room", room], ["chat-member", iid]]}      (anyone in the room's)

The team grows by itself: the owner and admins name admins, every moderator
names moderators, and a naming counts while whoever made it does. A hidden
message isn't shown (moderators see it, marked); a banned person's messages
and reactions aren't, and their site isn't read. The owner can't be banned;
a moderator bans only people off the team, an admin moderators too.

A square (design C.SQ) is a room whose record says `"square": true`: an open
community, its posts the microblog's (linked to the room the same way), its
chat the room's messages. The same records moderate both.

A room with no sequencer (made by someone who has none: a site on a static
host) is read from the sites of the people in it alone: the owner, the
moderators, and whoever someone already in it added (chat.member@1, with
their site), each read every time; its order is its messages' own times.
Saying something there takes being in it.

A sequenced room's sequencer keeps the order: a signed, hash-chained log of
pointers ("item X, its author's site is Y"), which also tells readers who
is in the room and wakes them. A pointer proves nothing by itself: readers
fetch the record from its author's site, verified, reading only what
links to the room. The log is only an index -- anyone who knows the
participants can read the room from their sites alone.

Joined rooms are kept in the personal box (private, every device knows).
What a device has read of each room's log is a cache in its store.

What a room shows is built by rules in chat's sealed engine (C.X.5), over
every record linked to a room:

    room.mod      (room, "mod"|"hide"|"ban", target, id)   moderation records
    room.react    (room, target, at, id)                   reactions
    room.msg      (room, at, id) -> message                each message not of the banned, with its
                                                           reactions (not the banned's) and whether it's hidden
    room.mods@1   room -> [[iid, site]]                    the owner, and the moderators the owner named
    room.banned@1 (room, iid) -> bool
    room.hidden@1 (room, message) -> bool

    room.order@1   (room) -> [[item, place]]   the sequencer's order, from this device's copy of the log
    room.summary@1 (room) -> {"at", "last", "last_id", "new", "to_me"}   with this device's read mark

The log and the read mark are this device's private state (`Items.state`):
the rules read them (`Ctx.state`), so a summary is computed again only when
the room, its log or its mark changes. Which rooms I'm in is the rules'
input too (`JOINED_ROOMS`).
"""

from __future__ import annotations

import re
import sys
from typing import TYPE_CHECKING

from coulomb import mentions as core_mentions
from coulomb import square_refs
from coulomb.derive import Engine, Entities
from coulomb.dm import REACTION_MAX
from coulomb.ids import (
    identity_text,
    object_text,
    owner_of,
    parse_object,
)
from coulomb.index import links_prefix, time_prefix
from coulomb.reading import Want
from coulomb.services import ServiceError, call, check_room_entry
from coulomb.standing import (  # (the room records' types: chat's names for them)
    BAN,
    HIDE,
    KINDS,
    MEMBER,
    MOD,
    ROOM,
    STANDING_KINDS,
    UNMOD,
    decide,
    entries,
)
from coulomb.sync import Selection, fetch_object_any, subscriptions, sync_source
from coulomb.transport import FetchError

if TYPE_CHECKING:
    from .app import Chat

SAY, REACT = "chat.say@1", "chat.react@1"
MENTION_RE = re.compile(r"@(c1i[a-z2-7]{20,})")
LISTED_FOR_MS = 3_600_000  # a listed room's verified name and about, kept this long
JOINED = "chat.joined@1"  # {"room", "location"} in the box: the owner's site
JOINED_ROOMS = "chat.rooms.joined"  # items config: the rooms read here (the box's, and those peeked at), sorted
PEEKING = "chat.rooms.peeking"  # items config: [[room, its owner's site, when last looked at (ms)]]: rooms read
# here without joining them (a square looked at: design C.SQ), this device's alone
PEEK_FOR_MS = 7 * 86_400_000  # a room looked at is read this long after the last look
PEEKS_MOST = 20  # rooms looked at, at most (the oldest go)
PEEK_ENTRIES = 200  # a room looked at is read from this many of its log's newest pointers
TEXT_MAX = 4000
KEEP = 2000  # pointers a device keeps of each room
PENDING_MS = 86_400_000  # a pointer to what isn't on its author's site yet: read them again this long
SITES = 3  # sites kept per participant (a pointer can name a wrong one: the identity check rejects it)


class RoomError(ValueError):
    pass


def _said(e, me: bytes) -> dict:
    """A message as a room shows it (what doesn't depend on who reads, or when)."""
    return _shown_public(_Rec.of_entity(e), me)


class _Rec:
    """A record as a scope's room rules see it: a public entity, or a record
    opened from a circle (C.G.1), alike."""

    __slots__ = ("circle", "created", "edited", "id", "owner", "record", "type")

    def __init__(self, id, owner, created, edited, record, circle=None):
        self.id, self.owner, self.created, self.edited, self.record = id, owner, created, edited, record
        self.type, self.circle = record.get("type"), circle

    @classmethod
    def of_entity(cls, e) -> _Rec:
        return cls(e.id, e.owner, e.created or 0, e.entry.get("m") != e.entry.get("c"), e.record)


def _shown_public(r: _Rec, me: bytes) -> dict:
    reply = next((t for rel, t in r.record.get("links") or [] if rel == "chat-reply"), None)
    text = str(r.record.get("text", ""))
    embeds = [m for m in r.record.get("embeds") or [] if isinstance(m, dict) and isinstance(m.get("id"), bytes)]
    at = core_mentions.at_map(r.record, text)  # (whom its @handles mean: as posts')
    return {"id": r.id, "from": r.owner, "at": r.created, "text": text,
            "images": [{"id": m["id"], "mime": str(m.get("mime") or ""), "alt": str(m.get("alt") or "")}
                       for m in embeds],
            "edited": r.edited, "reply": reply, "mine": r.owner == me, "handles": {h: identity_text(i) for h, i in at.items()},
            "squares": square_refs.shown(r.record),
            "to_me": me in at.values() or identity_text(me) in MENTION_RE.findall(text)
            or (reply is not None and owner_of(reply) == me)}


_MOD_KINDS = KINDS


class Public:
    """The public scope (C.G.1): rooms' records in the clear, linked to rooms I'm in."""

    prefix = "room"
    domain = Entities("links", links_prefix("room"))

    def __init__(self, me: bytes):
        self.me = me

    def view(self, ctx, key) -> _Rec | None:
        e = ctx.entity(key)
        return _Rec.of_entity(e) if e is not None and e.live and e.record else None

    def room(self, ctx, r: _Rec) -> bytes | None:
        rid = _room_of(r.record)
        return rid if rid is not None and rid in (ctx.config(JOINED_ROOMS) or ()) else None

    def owners(self, ctx, rid: bytes) -> set:
        return {owner_of(rid)}

    def shown(self, ctx, r: _Rec) -> dict:
        return _shown_public(r, self.me)


def rules(eng: Engine, me: bytes, scope=None):
    """A room's rules (C.O), over one scope's records (C.G.1): the public
    scope's (`Public`, maps "room.*") or the circles' (`chat.circles.Sealed`,
    maps "circle.room.*"). The same rules: what differs is where records come
    from, which rooms they're in and who owns a room."""
    scope = scope or Public(me)
    P = scope.prefix
    src = scope.domain

    def record(ctx, key, *types):
        """A room's record of one of `types`, and its room (one the scope says I'm in)."""
        r = scope.view(ctx, key)
        if r is None or r.type not in types:
            return None, None
        rid = scope.room(ctx, r)
        return (r, rid) if rid is not None else (None, None)

    @eng.index(f"{P}.mod", src, revision=1)
    def mod(ctx, key):
        r, rid = record(ctx, key, *_MOD_KINDS)
        if r is None:
            return []
        return [((rid, kind, t, r.id), {"id": r.id, "kind": kind, **v}) for kind, t, v in entries(r.record, r.owner)]

    @eng.rule(f"{P}.standing@1")
    def standing(ctx, rid):
        """{"admins": [[iid, site]], "mods": [[iid, site]] (admins among them), "banned": [iid]}
        (coulomb.standing)."""
        found = [v for k in STANDING_KINDS for _, v in ctx.scan(f"{P}.mod", (rid, k))]
        got = decide(scope.owners(ctx, rid), found)
        return {"admins": [[i, loc] for i, loc in got["admins"].items()],
                "mods": [[i, loc] for i, loc in got["mods"].items()], "banned": sorted(got["banned"])}

    @eng.rule(f"{P}.mods@1")
    def mods(ctx, rid):
        """[[iid, site]]: the owner(s) and the moderators (admins among them)."""
        return ctx.get(f"{P}.standing@1", rid)["mods"]

    @eng.rule(f"{P}.banned@1")
    def banned(ctx, key):
        rid, iid = key
        return iid in set(ctx.get(f"{P}.standing@1", rid)["banned"])

    @eng.rule(f"{P}.members@1")
    def members(ctx, rid):
        """[[iid, site]]: who's in a room with no sequencer -- the owner and moderators, and whoever
        someone already in it added (and so on), not the banned."""
        top = {i: loc for i, loc in ctx.get(f"{P}.mods@1", rid)}
        added: dict[bytes, list] = {}
        for _, v in ctx.scan(f"{P}.mod", (rid, "member")):
            added.setdefault(v["by"], []).append(v)
        out, todo = dict(top), list(top)
        while todo:
            for v in added.get(todo.pop(), ()):
                t = v["target"]
                if t not in out and v["loc"] and not ctx.get(f"{P}.banned@1", (rid, t)):
                    out[t] = v["loc"]
                    todo.append(t)
        return [[i, loc] for i, loc in out.items()]

    @eng.rule(f"{P}.hidden@1")
    def hidden(ctx, key):
        rid, mid = key
        named = {i for i, _ in ctx.get(f"{P}.mods@1", rid)}
        return any(v["by"] in named for _, v in ctx.scan(f"{P}.mod", (rid, "hide", mid)))

    @eng.index(f"{P}.react", src)
    def react(ctx, key):
        r, rid = record(ctx, key, REACT)
        if r is None:
            return []
        k = r.record.get("key")
        if not (isinstance(k, str) and 0 < len(k) <= REACTION_MAX):
            return []
        targets = dict.fromkeys(t for x, t in r.record.get("links") or [] if x == "chat-react" and isinstance(t, bytes))
        return [((rid, t, r.created, r.id), {"id": r.id, "from": r.owner, "key": k}) for t in targets]

    @eng.index(f"{P}.msg", src)
    def msg(ctx, key):
        r, rid = record(ctx, key, SAY)
        if r is None or ctx.get(f"{P}.banned@1", (rid, r.owner)):
            return []
        y = scope.shown(ctx, r)
        reactions: dict[str, list] = {}
        for _, x in ctx.scan(f"{P}.react", (rid, r.id)):
            who = reactions.setdefault(x["key"], [])
            if x["from"] not in who and not ctx.get(f"{P}.banned@1", (rid, x["from"])):
                who.append(x["from"])
        y["reactions"] = {k: v for k, v in reactions.items() if v}
        y["hidden"] = ctx.get(f"{P}.hidden@1", (rid, r.id))
        return [((rid, r.created, r.id), y)]

    if hasattr(scope, "extra"):
        scope.extra(eng, record)
        return

    @eng.rule("room.order@1")
    def order(ctx, rid):
        """[[item, its place in the sequencer's order]] (its first: an edit is pointed at again): from my copy of the log."""
        got: dict[bytes, int] = {}
        for seq, item, _ in (ctx.state(LOG, rid) or {}).get("items", []):
            got.setdefault(item, seq)
        return [[i, n] for i, n in got.items()]

    @eng.rule("room.summary@1")
    def summary(ctx, rid):
        """The latest message, and how many are new since this device's read
        mark (of them, replies to me and mentions)."""
        mark = ctx.state(READ, rid) or {"seq": 0, "seen": [], "at": 0}
        seen, places = set(mark["seen"]), dict(ctx.get("room.order@1", rid))
        newest, new, to_me = None, 0, 0
        for _, m in ctx.scan("room.msg", (rid,), after=(mark.get("at", 0),), reverse=True):
            if m["hidden"]:
                continue
            newest = newest or m
            seq = places.get(m["id"])
            if not m["mine"] and m["id"] not in seen and (seq is None or seq > mark["seq"]):
                new += 1
                to_me += bool(m["to_me"])
        if newest is None:  # (nothing since the mark: the latest is older)
            newest = next((m for _, m in ctx.scan("room.msg", (rid,), reverse=True, limit=64) if not m["hidden"]),
                          None)
        return {"at": newest["at"] if newest else 0, "last": newest["text"] if newest else "",
                "last_id": newest["id"] if newest else None, "new": new, "to_me": to_me}


class Rooms:
    def __init__(self, chat: Chat):
        self.chat, self.repo, self.store, self.me = chat, chat.repo, chat.repo.store, chat.repo.iid
        self.problems: list[str] = []
        self._cache = None  # (`_readers`)
        self._moved = False  # (`_kept`)

    # --- what this device keeps of its rooms: private (the private tier's items, sealed) ---

    def _kept(self):
        """The private tier's items (raises `Locked` while it is). Rooms' logs,
        read marks and outbox, from when they were the store's device state,
        are moved there the first time."""
        items = self.repo.items
        if not self._moved:
            self._moved = True
            st = self.store
            q = st.state("chat.rooms.outbox")
            if q:
                items.set_config(OUTBOX, [*(items.config(OUTBOX) or []), *q])
            st.set_state("chat.rooms.outbox", None)
            for rid in self.joined():
                for old, set_ in ((_log_key(rid), LOG), (_read_key(rid), READ)):
                    v = st.state(old)
                    if v is not None:
                        items.set_state(set_, rid, v)
                        st.set_state(old, None)
        return items

    def _log_of(self, rid: bytes):
        return self._kept().state(LOG, rid)

    def _set_log(self, rid: bytes, log: dict):
        self._kept().set_state(LOG, rid, log)

    # --- making, joining, leaving -----------------------------------------------------------

    def create(self, name: str, about: str = "", listed: bool = True, square: bool = False) -> bytes:
        """A public room, ordered by my sequencer if I have one (else read from its people's
        sites: `members`); I'm in it. `listed`: in the sequencer's list of rooms (unlisted,
        it's found by its address only; anyone can still read it). `square`: an open community
        (design C.SQ): posts are put in it as well as messages."""
        seq = self.repo.authority.service("sequencer")
        name = " ".join(name.split())[:80]
        if not name:
            raise RoomError("give the square a name" if square else "give the room a name")
        rid = self.repo.create({"type": ROOM, "name": name, "about": about.strip()[:500],
                                **({"sequencer": {"url": seq["url"], "key": seq["key"]}} if seq else {}),
                                "listed": bool(listed) and seq is not None, **({"square": True} if square else {})})
        self._remember(rid, self.repo.authority.locations[0])
        self._queue(rid, rid)  # (the room itself: the sequencer learns where my site is, for its list)
        return rid

    def code(self, rid: bytes) -> str:
        """What to share: the owner's site and the room (`join` takes it)."""
        return f"{self.reading().get(rid) or ''}#{object_text(rid)}"

    @staticmethod
    def parse_code(code: str) -> tuple[bytes, str]:
        loc, sep, rid = code.strip().rpartition("#")
        try:
            room = parse_object(rid)
        except ValueError:
            raise RoomError("that isn't a room's address") from None
        if not sep or not loc.startswith(("https://", "http://")):
            raise RoomError("a room's address is its owner's site, then #, then the room")
        return room, loc if loc.endswith("/") else loc + "/"

    def join(self, code: str) -> bytes:
        rid, loc = self.parse_code(code)
        if rid not in self.joined():
            self._remember(rid, loc)
        self.unpeek(rid)
        return rid

    def peek(self, code: str) -> bytes:
        """Read a room without joining it (a square looked at: design C.SQ): this device reads it
        as it reads those it's in, from its log's newest pointers, until it's joined or not looked
        at for a while (PEEK_FOR_MS). Nothing is said to its sequencer or written anywhere."""
        rid, loc = self.parse_code(code)
        if rid in self.joined():
            return rid
        kept = [x for x in self._peeks() if x[0] != rid]
        self._kept().set_config(PEEKING, [*kept, [rid, loc, self.repo.clock()]][-PEEKS_MOST:])
        self._cache = None
        self._note_joined()
        return rid

    def unpeek(self, rid: bytes):
        kept = self._peeks()
        if any(x[0] == rid for x in kept):
            self._kept().set_config(PEEKING, [x for x in kept if x[0] != rid] or None)
            if rid not in self.joined():
                self._kept().set_state(LOG, rid, None)
            self._cache = None
            self._note_joined()

    def _peeks(self) -> list:
        """The rooms looked at, not too long ago (what was read of those that were, let go)."""
        items = self._kept()
        now, kept, gone = self.repo.clock(), [], False
        for x in items.config(PEEKING) or []:
            if isinstance(x, list) and len(x) == 3 and isinstance(x[0], bytes) and isinstance(x[1], str) \
                    and isinstance(x[2], int) and now - x[2] < PEEK_FOR_MS:
                kept.append(x)
            else:
                gone = True
                if isinstance(x, list) and x and isinstance(x[0], bytes) and x[0] not in self.joined():
                    items.set_state(LOG, x[0], None)
        if gone:
            items.set_config(PEEKING, kept or None)
            self._cache = None
        return kept

    def peeking(self) -> dict[bytes, str]:
        """{room: its owner's site} of the rooms looked at and not joined."""
        joined = self.joined()
        return {rid: loc for rid, loc, _ in self._peeks() if rid not in joined}

    def known_squares(self) -> dict[bytes, tuple[str, str]]:
        """The squares a +name can mean (coulomb.square_refs): {room: (its name, its owner's
        site)}: those I'm in or look at, once read, and those my sequencer lists, as last checked."""
        out = {}
        for rid, x in self.store.get_meta("chat.rooms.listed") or []:
            if isinstance(rid, bytes) and isinstance(x, dict) and x.get("ok") and x.get("square") \
                    and isinstance(x.get("loc"), str):
                out[rid] = (str(x.get("name") or ""), x["loc"])
        for rid, loc in self.reading().items():
            rec = self.room(rid)
            if rec and rec.get("square"):
                out[rid] = (str(rec.get("name") or ""), loc)
        return out

    def reading(self) -> dict[bytes, str]:
        """{room: its owner's site} of every room read here: those I'm in, and those looked at."""
        return {**self.peeking(), **self.joined()}

    def _remember(self, rid: bytes, loc: str):
        if self.repo.authority.box is None:
            raise RoomError("this device can't keep your rooms yet: it has no box key")
        self.repo.box.put({"type": JOINED, "room": rid, "location": loc})
        self._note_joined()

    def leave(self, rid: bytes):
        for eid, r in self._box():
            if r.get("room") == rid:
                self.repo.box.delete(eid)
        items = self._kept()
        items.set_state(LOG, rid, None)
        items.set_state(READ, rid, None)
        self._note_joined()

    def _box(self) -> list[tuple[bytes, dict]]:
        return self.repo.box.items(JOINED) if self.repo.authority.box is not None else []

    def joined(self) -> dict[bytes, str]:
        """{room: its owner's site}."""
        out = {}
        for _, r in self._box():
            if isinstance(r.get("room"), bytes) and isinstance(r.get("location"), str):
                out[r["room"]] = r["location"]
        return out

    # --- the room record and its log ---------------------------------------------------------

    def room(self, rid: bytes) -> dict | None:
        """The room's record ({"name", "about", "sequencer"}), once read (None before)."""
        e = self.store.entity(rid)
        rec = e.record if e is not None and e.live else None
        return rec if rec and rec.get("type") == ROOM else None

    def _log(self, rid: bytes) -> dict:
        return self._log_of(rid) or {"seq": 0, "chain": None, "items": [], "people": [], "pending": []}

    def people(self, rid: bytes) -> dict[bytes, list[str]]:
        """Who has said something in the room (as far as this device has read), and their sites;
        a room with no sequencer: who's in it."""
        out = {i: locs for i, locs in self._log(rid)["people"]}
        if self.sequenced(rid) is False:
            for i, loc in self.members(rid).items():
                out.setdefault(i, [loc] if loc else [])
        return out

    def sequenced(self, rid: bytes) -> bool | None:
        """Whether the room has a sequencer (None: not read yet)."""
        room = self.room(rid)
        return None if room is None else isinstance(room.get("sequencer"), dict)

    def members(self, rid: bytes) -> dict[bytes, str | None]:
        """Who's in a room with no sequencer: {iid: their site}."""
        out = dict(self.engine.get("room.members@1", rid))
        out[owner_of(rid)] = self.reading().get(rid)
        return out

    def add(self, rid: bytes, iid: bytes, location: str):
        """(Someone in a room with no sequencer.) Add someone, by their site: everyone reading the
        room reads them from then on."""
        from coulomb.identity import valid_location

        self._member(rid)
        if self.sequenced(rid):
            raise RoomError("anyone can say something in this room")
        if self.me not in self.members(rid):
            raise RoomError("only someone in the room can add people")
        location = location if location.endswith("/") else location + "/"
        if not valid_location(location):
            raise RoomError("their site address (https://…/)")
        if iid in self.members(rid):
            return
        self._set(rid, MEMBER, "chat-member", iid, True, location=location)

    # --- moderation ---------------------------------------------------------------------------

    @property
    def engine(self) -> Engine:
        """Chat's engine, its indexes up to date (the room rules are among its rules)."""
        self._note_joined()
        return self.chat.history.built()

    def _note_joined(self):
        """The rooms I'm in, for the rules (the box says: another device may have joined or left one)."""
        self._kept().set_config(JOINED_ROOMS, sorted(self.reading()))

    def mods(self, rid: bytes) -> dict[bytes, str | None]:
        """The owner, the admins and the moderators (coulomb.standing): {iid: their site}."""
        out = dict(self.engine.get("room.mods@1", rid))
        out[owner_of(rid)] = self.reading().get(rid)
        return out

    def admins(self, rid: bytes) -> dict[bytes, str | None]:
        """The owner and the admins: {iid: their site}."""
        out = dict(self.engine.get("room.standing@1", rid)["admins"])
        out[owner_of(rid)] = self.reading().get(rid)
        return out

    def is_square(self, rid: bytes) -> bool:
        return bool((self.room(rid) or {}).get("square"))

    def squares(self) -> list[bytes]:
        """The squares I'm in (those whose record is read)."""
        return [rid for rid in self.joined() if self.is_square(rid)]

    def moderation(self, rid: bytes) -> tuple[set[bytes], set[bytes]]:
        """(hidden messages, banned people), as the owner and moderators say."""
        eng = self.engine
        banned = {v["target"] for _, v in eng.scan("room.mod", (rid, "ban"))}
        hidden = {v["target"] for _, v in eng.scan("room.mod", (rid, "hide"))}
        return ({t for t in hidden if eng.get("room.hidden@1", (rid, t))},
                {t for t in banned if eng.get("room.banned@1", (rid, t))})

    def is_mod(self, rid: bytes) -> bool:
        return self.me in self.mods(rid)

    def is_admin(self, rid: bytes) -> bool:
        return self.me in self.admins(rid)

    def _need_mod(self, rid: bytes, owner: bool = False, admin: bool = False):
        self._member(rid)
        if owner and self.me != owner_of(rid):
            raise RoomError("only the room's owner can do that")
        if admin and not self.is_admin(rid):
            raise RoomError("only the room's owner and admins can do that")
        if not self.is_mod(rid):
            raise RoomError("only the room's moderators can")

    def _set(self, rid: bytes, type_: str, rel: str, target: bytes, on: bool, **fields):
        kind = _MOD_KINDS[type_][0]
        mine = [v for _, v in self.engine.scan("room.mod", (rid, kind, target)) if v["by"] == self.me]
        if on and mine and kind == "mod" and any(v["admin"] != bool(fields.get("admin")) for v in mine):
            self._set(rid, type_, rel, target, False)  # (an admin made a moderator, or the other way)
            mine = []
        if on and not mine:
            eid = self.repo.create({"type": type_, **fields, "links": [[rel, target], ["room", rid]]})
            self._queue(rid, eid)
        elif not on:
            with self.repo.batch():
                for v in mine:
                    self.repo.delete(v["id"])
            for v in mine:
                self._queue(rid, v["id"])

    def hide(self, rid: bytes, msg: bytes, on: bool = True):
        self._need_mod(rid)
        if not on and not any(v["by"] == self.me for _, v in self.engine.scan("room.mod", (rid, "hide", msg))):
            raise RoomError("only whoever on the team hid it can show it again")
        self._set(rid, HIDE, "chat-hide", msg, on)

    def ban(self, rid: bytes, iid: bytes, on: bool = True):
        self._need_mod(rid)
        if iid == owner_of(rid):
            raise RoomError("the room's owner can't be banned")
        if on and iid in self.admins(rid) and self.me != owner_of(rid):
            raise RoomError("only the owner can ban an admin")
        if on and iid in self.mods(rid) and not self.is_admin(rid):
            raise RoomError("only the owner and admins can ban a moderator")
        self._set(rid, BAN, "chat-ban", iid, on)

    def set_mod(self, rid: bytes, iid: bytes, on: bool = True, admin: bool = False):
        """(A moderator.) Make someone in the room a moderator (`admin`: an admin, as the
        owner and admins can), or take them off the team: my naming of them goes, and, as an
        admin, an `unmod` takes them off whoever named them (an admin, only the owner can).
        Whoever only they named goes with them (coulomb.standing)."""
        self._need_mod(rid, admin=admin)
        if iid == owner_of(rid):
            raise RoomError("that's the room's owner")
        if on:
            locs = self.people(rid).get(iid) or ([self.mods(rid)[iid]] if self.mods(rid).get(iid) else None)
            if not locs:
                raise RoomError("only someone who has said something in the room")
            self._set(rid, UNMOD, "chat-unmod", iid, False)
            self._set(rid, MOD, "chat-mod", iid, True, location=locs[0], **({"admin": True} if admin else {}))
            return
        self._set(rid, MOD, "chat-mod", iid, False)
        if iid in self.mods(rid) and self.is_admin(rid):
            if iid in self.admins(rid) and self.me != owner_of(rid):
                raise RoomError("only the owner can take an admin off the team")
            self._set(rid, UNMOD, "chat-unmod", iid, True)

    def note(self, rid: bytes, eid: bytes):
        """Something of mine put in a room by another part (a post in a square): the room's
        sequencer hears of it after it's published (`announce`), as of a message."""
        if rid in self.joined():
            self._queue(rid, eid)

    # --- the rooms a sequencer lists ----------------------------------------------------------

    def listed(self, sequencer: dict | None = None, fetcher=None) -> list[dict]:
        """The rooms my sequencer (or `sequencer`) lists, each checked against
        its owner's site: [{"room", "code", "name", "about", "owner", "at",
        "head"}], most recently active first; rooms whose owner didn't list
        them, or that aren't there, are left out. Checked names are kept
        for a while."""
        from coulomb.sync import LIVE, lookup

        seq = sequencer or self.repo.authority.service("sequencer")
        if seq is None:
            return []
        got = call(self.repo.dm._net(), seq, "room_list", {})
        cache = {r: v for r, v in self.store.get_meta("chat.rooms.listed") or []}
        now, out, keep = self.repo.clock(), [], []
        for x in got if isinstance(got, list) else []:
            rid, locs = x.get("room"), x.get("locs")
            if not (isinstance(rid, bytes) and isinstance(locs, list) and locs
                    and all(isinstance(u, str) for u in locs)):
                continue
            hit = cache.get(rid)
            if hit is None or now - hit["checked"] > LISTED_FOR_MS or hit["locs"] != locs:
                rec, loc = (self.room(rid), self.joined()[rid]) if rid in self.joined() else (None, None)
                for u in locs if rec is None else ():
                    res = lookup(self.store, rid, fetcher or self.chat.fetcher, [u])
                    if res.status == LIVE:
                        rec, loc = res.record, u
                        break
                ok = bool(rec) and rec.get("type") == ROOM and rec.get("listed", True) is not False \
                    and rec.get("sequencer", {}).get("key") == seq["key"]
                hit = {"locs": locs, "checked": now, "ok": ok, "loc": loc if ok else None,
                       "name": str(rec.get("name", "")) if ok else "", "about": str(rec.get("about", "")) if ok else "",
                       "square": bool(rec.get("square")) if ok else False}
            keep.append([rid, hit])
            if hit["ok"]:
                out.append({"room": rid, "code": f"{hit['loc']}#{object_text(rid)}", "name": hit["name"],
                            "about": hit["about"], "owner": owner_of(rid), "at": x.get("at", 0),
                            "head": x.get("head", 0), "square": bool(hit.get("square"))})
        self.store.set_meta("chat.rooms.listed", keep)
        return out

    # --- writing (pointers go out after the record is published: `announce`) ------------------

    def say(self, rid: bytes, text: str, reply: bytes | None = None, images=()) -> bytes:
        """`images`: [(bytes, alt)], public like the room (blobs of mine, as a post's)."""
        text = text.strip()
        if not text and not images:
            raise RoomError("empty message")
        self._speaker(rid)
        links = [["room", rid]] + ([["chat-reply", reply]] if reply else [])
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt}
                  for data, mime, alt in self.chat.cleaned(images)]
        rec = {"type": SAY, "text": text[:TEXT_MAX], "links": links} | ({"embeds": embeds} if embeds else {})
        eid = self.repo.create(self.chat.mentioned(rec, rec["text"], self.people(rid)))
        self._queue(rid, eid)
        return eid

    def edit(self, eid: bytes, text: str) -> bytes:
        """(Pointed at again, so readers know to read it again.)"""
        e = self._own(eid)
        text = text.strip()
        if not text and not e.record.get("embeds"):
            raise RoomError("empty message: delete it instead")
        rid = _room_of(e.record)
        out = self.repo.edit(eid, self.chat.mentioned({**e.record, "text": text[:TEXT_MAX]}, text[:TEXT_MAX],
                                                      self.people(rid) if rid else None))
        self._queue(_room_of(e.record), eid)
        return out

    def delete(self, eid: bytes):
        e = self._own(eid)
        self.repo.delete(eid)
        self._queue(_room_of(e.record), eid)

    def react(self, rid: bytes, target: bytes, key: str, on: bool = True) -> bytes | None:
        key = " ".join(str(key).split())
        if not 0 < len(key) <= REACTION_MAX:
            raise RoomError("a reaction is an emoji")
        self._speaker(rid)
        mine = [v["id"] for _, v in self.engine.scan("room.react", (rid, target))
                if v["from"] == self.me and v["key"] == key]
        if on:
            if mine:
                return mine[0]
            eid = self.repo.create({"type": REACT, "key": key,
                                    "links": [["chat-react", target], ["room", rid]]})
            self._queue(rid, eid)
            return eid
        with self.repo.batch():
            for eid in mine:
                self.repo.delete(eid)
        for eid in mine:
            self._queue(rid, eid)
        return None

    def _member(self, rid: bytes):
        if rid not in self.joined():
            raise RoomError("join the room first")
        if self.room(rid) is None:
            raise RoomError("the room hasn't been read yet: try again in a moment")

    def _speaker(self, rid: bytes):
        """(Saying something.) In a room with no sequencer, only its people are read."""
        self._member(rid)
        if self.sequenced(rid) is False and self.me not in self.members(rid):
            raise RoomError("ask someone in the room to add you")

    def _own(self, eid: bytes):
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != SAY:
            raise RoomError("can only change your own messages")
        return e

    def _queue(self, rid: bytes, eid: bytes):
        items = self._kept()
        items.set_config(OUTBOX, [*(items.config(OUTBOX) or []), [rid, eid]])

    def announce(self):
        """Tell each room's sequencer about what I said (after it's
        published: readers fetch it from my site). Kept for next time if
        a sequencer can't be reached."""
        items = self._kept()
        q = items.config(OUTBOX) or []
        if not q:
            return
        left = []
        loc = self.repo.authority.locations[0]
        for rid, eid in q:
            room = self.room(rid)
            if room is None or rid not in self.joined() or not isinstance(room.get("sequencer"), dict):
                continue  # (a room with no sequencer: what's on my site is all there is)
            try:
                call(self.repo.dm._net(), room["sequencer"], "room_post", {"room": rid, "item": eid, "loc": loc})
            except (ServiceError, FetchError, OSError) as e:
                left.append([rid, eid])
                self._problem(f"room {room.get('name')!r}: {e}")
        items.set_config(OUTBOX, left)

    # --- reading -------------------------------------------------------------------------------

    def selections(self, iid: bytes) -> list[Selection]:
        """What to read of someone: the rooms they're in (as far as I know),
        and, of a room's owner, their rooms' records."""
        owners, readable = self._readers()
        out = [Selection("time", time_prefix(ROOM))] if iid in owners else []
        return out + [Selection("links", links_prefix("room", rid)) for rid in readable.get(iid, ())]

    def _readers(self) -> tuple[set[bytes], dict[bytes, list[bytes]]]:
        """(the owners of my rooms, {iid: the rooms to read them for}), as of
        the store's last change (asked of everyone read, each sync)."""
        seq = self.store.change_seq()  # (the joined rooms are box records: a change is in the log)
        if self._cache is not None and self._cache[0] == seq and self._cache[1] == self._logs(self._cache[2]):
            return self._cache[3]
        joined = self.reading()
        readable: dict[bytes, list[bytes]] = {}
        for rid in joined:
            for i in self._readable(rid):
                readable.setdefault(i, []).append(rid)
        got = ({owner_of(r) for r in joined}, readable)
        self._cache = (seq, self._logs(list(joined)), list(joined), got)
        return got

    def _logs(self, rids: list[bytes]) -> list:
        """The rooms' logs as kept (the items' marks aren't in the store's change log)."""
        items = self._kept()
        return [items.mark_value(LOG, r) for r in rids]

    def _readable(self, rid: bytes) -> dict[bytes, list[str]]:
        """Who to read for a room: the owner, the moderators, everyone in its log but the banned."""
        out = {i: list(locs) for i, locs in self.people(rid).items()}
        for i in self.moderation(rid)[1]:
            out.pop(i, None)
        for i, loc in self.mods(rid).items():
            out.setdefault(i, [loc] if loc else [])
        return out

    def wants(self) -> dict[bytes, Want]:
        """Whom to read for my rooms: owners and moderators always (what
        they say about a room counts however old it is), everyone else in a
        room's log only when the log says they said something (`quiet`)."""
        out: dict[bytes, Want] = {}
        for rid, loc in self.reading().items():
            loud = set(self.mods(rid)) | (set(self.members(rid)) if self.sequenced(rid) is False else set())
            out.setdefault(owner_of(rid), Want([loc]))
            for iid, locs in self._readable(rid).items():
                if not locs:
                    continue
                w = out.setdefault(iid, Want(list(locs), quiet=iid not in loud))
                w.quiet = w.quiet and iid not in loud
        out.pop(self.me, None)
        return out

    def read_logs(self, fetcher) -> set[bytes]:
        """New pointers of every joined room; reads the authors who have
        something new (those already subscribed). Returns everyone new to a
        room (to subscribe, then read)."""
        new_people: set[bytes] = set()
        dirty: set[bytes] = set()
        reading = self.reading()
        for rid in reading:
            room = self.room(rid)
            if room is None or not isinstance(room.get("sequencer"), dict):
                continue  # (no log: its people are read every time, `wants`)
            try:
                added = self._read_log(rid, room)
            except (ServiceError, FetchError, OSError) as e:
                self._problem(f"room {room.get('name')!r}: {e}")
                added = set()
            new_people |= added
            dirty |= {owner_of(i) for i, _ in self._log(rid)["pending"]}
        subs = subscriptions(self.store)
        banned = {i for rid in reading for i in self.moderation(rid)[1]}
        for iid in dirty - new_people - banned - {self.me}:
            if iid in subs:
                try:
                    sync_source(self.store, iid, fetcher)
                except Exception as e:  # noqa: BLE001 -- one participant's site failing doesn't stop the rest
                    self._problem(f"reading {object_text(iid)[:16]}…: {e}")
        now = self.repo.clock()
        for rid in reading:  # what's read now (or too old to wait for) isn't pending any more
            log = self._log(rid)
            left = [[i, at] for i, at in log["pending"]
                    if self.store.entity(i) is None and now - at < PENDING_MS and owner_of(i) != self.me]
            if left != log["pending"]:
                log["pending"] = left
                self._set_log(rid, log)
        return new_people

    def _read_log(self, rid: bytes, room: dict) -> set[bytes]:
        """Reads the log's new entries into the store's copy: each pointer
        is pending until its record is read. Returns who's new to the room.
        An entry that doesn't follow on stops the reading (what came before
        it is kept)."""
        log = self._log(rid)
        key = room["sequencer"]["key"]
        got = call(self.repo.dm._net(), room["sequencer"], "room_read", {"room": rid, "after": log["seq"]})
        if log["seq"] == 0 and rid not in self.joined() and isinstance(got.get("head"), int) \
                and got["head"] - (got.get("base") or 0) > PEEK_ENTRIES:  # (looked at: from its newest)
            got = call(self.repo.dm._net(), room["sequencer"], "room_read",
                       {"room": rid, "after": got["head"] - PEEK_ENTRIES})
        entries = got.get("entries") or []
        if not entries:
            return set()
        if entries[0].get("seq") != log["seq"] + 1:  # older pointers were dropped: start from what's kept
            log["seq"], log["chain"] = entries[0].get("seq", 1) - 1, None
        people = dict(log["people"])
        added: set[bytes] = set()
        broken = None
        for e in entries:
            if not check_room_entry(key, rid, log["seq"], log["chain"], e):
                broken = "the room's sequencer sent an entry that doesn't follow on: not read further"
                break
            log["seq"], log["chain"] = e["seq"], e["chain"]
            who = owner_of(e["item"])
            log["items"].append([e["seq"], e["item"], e["at"]])
            log["pending"].append([e["item"], e["at"]])
            locs = people.get(who)
            if locs is None:
                people[who] = [e["loc"]]
                added.add(who)
            elif e["loc"] not in locs and len(locs) < SITES:
                locs.append(e["loc"])
        log["items"] = log["items"][-KEEP:]
        log["pending"] = log["pending"][-KEEP:]
        log["people"] = [[i, locs] for i, locs in people.items()]
        self._set_log(rid, log)
        if broken:
            raise ServiceError(broken)
        return added

    def messages(self, rid: bytes, hidden: bool = False) -> list[dict]:
        """Every message (what a view shows comes from `page`)."""
        return self.page(rid, None, None, hidden)[0]

    def _newest(self, rid: bytes, hidden: bool = False, before: tuple | None = None, after: tuple | None = None):
        """The room's built messages, newest first (from `before` down to
        `after`, both (at, id)); hidden ones only if `hidden`."""
        eng, bound = self.engine, tuple(before) if before else None
        while True:
            got = eng.scan("room.msg", (rid,), before=bound, after=tuple(after) if after else None,
                           reverse=True, limit=64)
            for _, m in got:
                if hidden or not m["hidden"]:
                    yield m
            if len(got) < 64:
                return
            bound = (got[-1][1]["at"], got[-1][1]["id"])

    def page(self, rid: bytes, limit: int | None = 50, before: tuple | None = None,
             hidden: bool = False, after: tuple | None = None) -> tuple[list[dict], bool]:
        """([{"id", "from", "at", "text", "edited", "reply", "reactions": {key:
        [iid]}, "mine", "hidden", "new", "to_me", "images", "link"}]: the newest
        `limit` messages older than `before` ((at, id)) -- or all from `after`
        on -- in the room's order (as the sequencer ordered them, then any it
        didn't list); whether older ones exist). Only records held and
        verified (from their authors' sites); none of the banned, and no
        hidden ones (`hidden`: those too, marked -- for moderators)."""
        says, more = [], False
        for m in self._newest(rid, hidden, before, after):
            says.append(m)
            if limit is not None and len(says) > limit:
                more = True
                break
        says = says[:limit] if limit is not None else says
        if after is not None and not more:
            more = next(self._newest(rid, hidden, before=after), None) is not None
        order, mark = self._order(rid), self._mark(rid)
        big = 1 << 62
        says.sort(key=lambda m: (order.get(m["id"], big), m["at"]))
        return [self._shown(m, order, mark) for m in says], more

    def _order(self, rid: bytes) -> dict[bytes, int]:
        """{item: its place in the room's order} (its first: an edit is pointed at again)."""
        return dict(self.engine.get("room.order@1", rid))

    def _mark(self, rid: bytes) -> dict:
        m = self._kept().state(READ, rid) or {"seq": 0, "seen": [], "at": 0}
        return {**m, "seen": set(m["seen"])}

    def _shown(self, m: dict, order: dict, mark: dict) -> dict:
        """A built message, with what's this device's: whether it's new, and its link's card."""
        seq = order.get(m["id"])
        new = not m["mine"] and m["id"] not in mark["seen"] and (seq is None or seq > mark["seq"])
        return {**m, "new": new, "link": self.chat.link_card(m["text"])}

    def message(self, rid: bytes, mid: bytes, hidden: bool = False) -> dict | None:
        """One message of the room by its id, or None."""
        e = self.store.entity(mid)
        if not (e and e.live and e.record and e.type == SAY and _room_of(e.record) == rid):
            return None
        m = self.engine.lookup("room.msg", (rid, e.created or 0, mid))
        if m is None or (m["hidden"] and not hidden):
            return None
        return self._shown(m, self._order(rid), self._mark(rid))

    def image(self, rid: bytes, msg: bytes, oid: bytes) -> tuple[bytes, str] | None:
        """(data, mime) of an image said in the room: from its author's site
        (checked against its id), as they told the room."""
        from coulomb.media import IMAGE_MAX

        m = self.message(rid, msg, hidden=self.is_mod(rid))
        img = next((i for i in (m or {}).get("images", []) if i["id"] == oid), None)
        if img is None or owner_of(oid) != m["from"]:
            return None
        data = self.store.get_object(oid)
        if data is None and self.chat.fetcher is not None:
            data = fetch_object_any(self.chat.fetcher, self.people(rid).get(m["from"], []), oid, "blob", IMAGE_MAX)
        return (data, img["mime"]) if data is not None else None

    # --- what's new -------------------------------------------------------------------------------

    def _since_read(self, rid: bytes):
        """The messages since the room was last read here (newest first), and
        the newest one; read down to the last read mark's time only."""
        mark, order = self._mark(rid), self._order(rid)
        newest = next(self._newest(rid), None)
        out = [self._shown(m, order, mark) for m in self._newest(rid, after=(mark.get("at", 0),))]
        return out, newest and self._shown(newest, order, mark)

    def mark_read(self, rid: bytes):
        """Everything in the room so far is read (on this device)."""
        new, newest = self._since_read(rid)
        old = self._kept().state(READ, rid) or {"seen": []}
        seen = [*old["seen"], *(m["id"] for m in new if m["new"])][-KEEP:]
        self._kept().set_state(READ, rid, {"seq": self._log(rid)["seq"], "seen": seen,
                                           "at": newest["at"] if newest else 0})

    def summary(self, rid: bytes) -> dict:
        """{"at", "last", "last_id", "new", "to_me"}: the latest message, and how
        many are new since I last read the room (of them, replies to me and mentions)."""
        return self.engine.get("room.summary@1", rid)

    def _problem(self, text: str):
        self.problems = [*self.problems[-9:], text]
        print(f"chat: {text}", file=sys.stderr, flush=True)


def _room_of(record: dict) -> bytes | None:
    return next((t for rel, t in record.get("links") or [] if rel == "room" and isinstance(t, bytes)), None)


LOG, READ = "chat.room.log", "chat.room.read"  # (items' sets: a room's log and read mark, by the room's keyed hash)
OUTBOX = "chat.rooms.outbox"  # (items config: what I said, for the rooms' sequencers to hear of)


def _read_key(rid: bytes) -> str:
    """(Older: the store's device state.)"""
    return "chat.room.read:" + rid.hex()


def _log_key(rid: bytes) -> str:
    """(Older: the store's device state.)"""
    return "chat.room:" + rid.hex()
