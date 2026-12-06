"""Public rooms (design C.O): conversations anyone can read, in one agreed
order, with nothing encrypted.

Everything said is a public record in its author's own repository, linked
to the room, so it is published, verified, edited and deleted like any
record:

    chat.room@1   {"name", "about", "sequencer": {"url", "key"}, "listed"}   (the owner's)
    chat.say@1    {"text", ?"embeds": [{"id", "mime", "alt"}], "links": [["room", room], ?["chat-reply", say]]}
    chat.react@1  {"key", "links": [["room", room], ["chat-react", say]]}

Moderation is records too, read and verified like the rest:

    chat.mod@1    {"location", "links": [["room", room], ["chat-mod", iid]]}    (the owner's only)
    chat.hide@1   {"links": [["room", room], ["chat-hide", say]]}               (the owner's or a moderator's)
    chat.ban@1    {"links": [["room", room], ["chat-ban", iid]]}                (ditto)

A hidden message isn't shown (moderators see it, marked); a banned
person's messages and reactions aren't, and their site isn't read. The
owner can't be banned; a moderator can't ban a moderator (only the owner can).

The room's sequencer keeps the order: a signed, hash-chained log of
pointers ("item X, its author's site is Y"), which also tells readers who
is in the room and wakes them. A pointer proves nothing by itself: readers
fetch the record from its author's site, verified, reading only what
links to the room. The log is only an index -- anyone who knows the
participants can read the room from their sites alone.

Joined rooms are kept in the personal box (private, every device knows).
What a device has read of each room's log is a cache in its store.
"""

from __future__ import annotations

import re
import sys
from typing import TYPE_CHECKING

from coulomb.dm import REACTION_MAX
from coulomb.ids import (
    ckey,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    parse_object,
    prefix_range,
)
from coulomb.index import link_target_elems, links_prefix, time_prefix
from coulomb.services import ServiceError, call, check_room_entry
from coulomb.sync import Selection, fetch_object_any, subscriptions, sync_source
from coulomb.transport import FetchError

if TYPE_CHECKING:
    from .app import Chat

ROOM, SAY, REACT = "chat.room@1", "chat.say@1", "chat.react@1"
MOD, HIDE, BAN = "chat.mod@1", "chat.hide@1", "chat.ban@1"
MENTION_RE = re.compile(r"@(c1i[a-z2-7]{20,})")
LISTED_FOR_MS = 3_600_000  # a listed room's verified name and about, kept this long
JOINED = "chat.joined@1"  # {"room", "location"} in the box: the owner's site
TEXT_MAX = 4000
KEEP = 2000  # pointers a device keeps of each room
PENDING_MS = 86_400_000  # a pointer to what isn't on its author's site yet: read them again this long
SITES = 3  # sites kept per participant (a pointer can name a wrong one: the identity check rejects it)


class RoomError(ValueError):
    pass


class Rooms:
    def __init__(self, chat: Chat):
        self.chat, self.repo, self.store, self.me = chat, chat.repo, chat.repo.store, chat.repo.iid
        self.problems: list[str] = []

    # --- making, joining, leaving -----------------------------------------------------------

    def create(self, name: str, about: str = "", listed: bool = True) -> bytes:
        """A public room, ordered by my sequencer; I'm in it. `listed`: in the
        sequencer's list of rooms (unlisted, it's found by its address only;
        anyone can still read it)."""
        seq = self.repo.authority.service("sequencer")
        if seq is None:
            raise RoomError("public rooms need a sequencer among your services")
        name = " ".join(name.split())[:80]
        if not name:
            raise RoomError("give the room a name")
        rid = self.repo.create({"type": ROOM, "name": name, "about": about.strip()[:500],
                                "sequencer": {"url": seq["url"], "key": seq["key"]}, "listed": bool(listed)})
        self._remember(rid, self.repo.authority.locations[0])
        self._queue(rid, rid)  # (the room itself: the sequencer learns where my site is, for its list)
        return rid

    def code(self, rid: bytes) -> str:
        """What to share: the owner's site and the room (`join` takes it)."""
        return f"{self.joined().get(rid) or ''}#{object_text(rid)}"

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
        return rid

    def _remember(self, rid: bytes, loc: str):
        if self.repo.authority.box is None:
            raise RoomError("this device can't keep your rooms yet (it has no box key)")
        self.repo.box.put({"type": JOINED, "room": rid, "location": loc})

    def leave(self, rid: bytes):
        for eid, r in self._box():
            if r.get("room") == rid:
                self.repo.box.delete(eid)
        self.store.set_meta(_log_key(rid), None)
        self.store.set_meta(_read_key(rid), None)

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
        return self.store.get_meta(_log_key(rid)) or {"seq": 0, "chain": None, "items": [], "people": [],
                                                        "pending": []}

    def people(self, rid: bytes) -> dict[bytes, list[str]]:
        """Who has said something in the room (as far as this device has read), and their sites."""
        return {i: locs for i, locs in self._log(rid)["people"]}

    # --- moderation ---------------------------------------------------------------------------

    def _records(self, rid: bytes, type_: str, rel: str) -> list[tuple[object, bytes]]:
        """[(entity, target)] of the room's records of a type (its `rel` link's target)."""
        out = []
        for k, _ in self.store.range("links", *prefix_range(links_prefix(rel))):
            e = self.store.entity(entity_of_key(k))
            if e is None or not e.live or not e.record or e.type != type_:
                continue
            links = e.record.get("links") or []
            if ["room", rid] not in links:
                continue
            out += [(e, t) for r, t in links if r == rel and isinstance(t, bytes)]
        return out

    def mods(self, rid: bytes) -> dict[bytes, str | None]:
        """The owner and the moderators the owner named: {iid: their site}."""
        owner = owner_of(rid)
        out: dict[bytes, str | None] = {owner: self.joined().get(rid)}
        for e, t in self._records(rid, MOD, "chat-mod"):
            if e.owner == owner and t != owner:
                loc = e.record.get("location")
                out[t] = loc if isinstance(loc, str) else None
        return out

    def moderation(self, rid: bytes) -> tuple[set[bytes], set[bytes]]:
        """(hidden messages, banned people), as the owner and moderators say."""
        owner, mods = owner_of(rid), self.mods(rid)
        banned = set()
        for e, t in self._records(rid, BAN, "chat-ban"):
            if e.owner in mods and t != owner and (e.owner == owner or t not in mods):
                banned.add(t)
        hidden = {t for e, t in self._records(rid, HIDE, "chat-hide") if e.owner in mods}
        return hidden, banned

    def is_mod(self, rid: bytes) -> bool:
        return self.me in self.mods(rid)

    def _need_mod(self, rid: bytes, owner: bool = False):
        self._member(rid)
        if owner and self.me != owner_of(rid) or not self.is_mod(rid):
            raise RoomError("only the room's owner can do that" if owner else "only the room's moderators can")

    def _set(self, rid: bytes, type_: str, rel: str, target: bytes, on: bool, **fields):
        mine = [e for e, t in self._records(rid, type_, rel) if e.owner == self.me and t == target]
        if on and not mine:
            eid = self.repo.create({"type": type_, **fields, "links": [[rel, target], ["room", rid]]})
            self._queue(rid, eid)
        elif not on:
            with self.repo.batch():
                for e in mine:
                    self.repo.delete(e.id)
            for e in mine:
                self._queue(rid, e.id)

    def hide(self, rid: bytes, msg: bytes, on: bool = True):
        self._need_mod(rid)
        self._set(rid, HIDE, "chat-hide", msg, on)

    def ban(self, rid: bytes, iid: bytes, on: bool = True):
        self._need_mod(rid)
        if iid == owner_of(rid):
            raise RoomError("the room's owner can't be banned")
        if on and iid in self.mods(rid) and self.me != owner_of(rid):
            raise RoomError("only the owner can ban a moderator")
        self._set(rid, BAN, "chat-ban", iid, on)

    def set_mod(self, rid: bytes, iid: bytes, on: bool = True):
        """(The owner.) Make someone in the room a moderator, or not."""
        self._need_mod(rid, owner=True)
        if iid == self.me:
            raise RoomError("you're the owner")
        locs = self.people(rid).get(iid)
        if on and not locs:
            raise RoomError("only someone who has said something in the room")
        self._set(rid, MOD, "chat-mod", iid, on, **({"location": locs[0]} if on else {}))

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
                       "name": str(rec.get("name", "")) if ok else "", "about": str(rec.get("about", "")) if ok else ""}
            keep.append([rid, hit])
            if hit["ok"]:
                out.append({"room": rid, "code": f"{hit['loc']}#{object_text(rid)}", "name": hit["name"],
                            "about": hit["about"], "owner": owner_of(rid), "at": x.get("at", 0),
                            "head": x.get("head", 0)})
        self.store.set_meta("chat.rooms.listed", keep)
        return out

    # --- writing (pointers go out after the record is published: `announce`) ------------------

    def say(self, rid: bytes, text: str, reply: bytes | None = None, images=()) -> bytes:
        """`images`: [(bytes, alt)], public like the room (blobs of mine, as a post's)."""
        text = text.strip()
        if not text and not images:
            raise RoomError("empty message")
        self._member(rid)
        links = [["room", rid]] + ([["chat-reply", reply]] if reply else [])
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt}
                  for data, mime, alt in self.chat.cleaned(images)]
        eid = self.repo.create({"type": SAY, "text": text[:TEXT_MAX], "links": links}
                               | ({"embeds": embeds} if embeds else {}))
        self._queue(rid, eid)
        return eid

    def edit(self, eid: bytes, text: str) -> bytes:
        """(Pointed at again, so readers know to read it again.)"""
        e = self._own(eid)
        text = text.strip()
        if not text and not e.record.get("embeds"):
            raise RoomError("empty message (delete it instead)")
        out = self.repo.edit(eid, {**e.record, "text": text[:TEXT_MAX]})
        self._queue(_room_of(e.record), eid)
        return out

    def delete(self, eid: bytes):
        e = self._own(eid)
        self.repo.delete(eid)
        self._queue(_room_of(e.record), eid)

    def react(self, rid: bytes, target: bytes, key: str, on: bool = True) -> bytes | None:
        key = " ".join(str(key).split())
        if not 0 < len(key) <= REACTION_MAX:
            raise RoomError("a reaction is a short text (an emoji)")
        self._member(rid)
        mine = [e for e in self._mine(links_prefix("chat-react", target)) if (e.record or {}).get("key") == key]
        if on:
            if mine:
                return mine[0].id
            eid = self.repo.create({"type": REACT, "key": key,
                                    "links": [["chat-react", target], ["room", rid]]})
            self._queue(rid, eid)
            return eid
        with self.repo.batch():
            for e in mine:
                self.repo.delete(e.id)
        for e in mine:
            self._queue(rid, e.id)
        return None

    def _member(self, rid: bytes):
        if rid not in self.joined():
            raise RoomError("join the room first")
        if self.room(rid) is None:
            raise RoomError("the room hasn't been read yet: try again in a moment")

    def _own(self, eid: bytes):
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != SAY:
            raise RoomError("can only change your own messages")
        return e

    def _mine(self, prefix: bytes):
        out = []
        for k, _ in self.store.range("links", *prefix_range(prefix), owner=self.me):
            e = self.store.entity(entity_of_key(k))
            if e and e.live:
                out.append(e)
        return out

    def _queue(self, rid: bytes, eid: bytes):
        q = self.store.get_meta("chat.rooms.outbox") or []
        self.store.set_meta("chat.rooms.outbox", [*q, [rid, eid]])

    def announce(self):
        """Tell each room's sequencer about what I said (after it's
        published: readers fetch it from my site). Kept for next time if
        a sequencer can't be reached."""
        q = self.store.get_meta("chat.rooms.outbox") or []
        left = []
        loc = self.repo.authority.locations[0]
        for rid, eid in q:
            room = self.room(rid)
            if room is None or rid not in self.joined():
                continue
            try:
                call(self.repo.dm._net(), room["sequencer"], "room_post", {"room": rid, "item": eid, "loc": loc})
            except (ServiceError, FetchError, OSError) as e:
                left.append([rid, eid])
                self._problem(f"room {room.get('name')!r}: {e}")
        self.store.set_meta("chat.rooms.outbox", left)

    # --- reading -------------------------------------------------------------------------------

    def selections(self, iid: bytes) -> list[Selection]:
        """What to read of someone: the rooms they're in (as far as I know),
        and, of a room's owner, their rooms' records."""
        out = []
        joined = self.joined()
        if iid in {owner_of(r) for r in joined}:
            out.append(Selection("time", time_prefix(ROOM)))
        for rid in joined:
            if iid in self._readable(rid):
                out.append(Selection("links", links_prefix("room", rid)))
        return out

    def _readable(self, rid: bytes) -> dict[bytes, list[str]]:
        """Who to read for a room: the owner, the moderators, everyone in its log but the banned."""
        out = {i: list(locs) for i, locs in self.people(rid).items()}
        for i in self.moderation(rid)[1]:
            out.pop(i, None)
        for i, loc in self.mods(rid).items():
            out.setdefault(i, [loc] if loc else [])
        return out

    def people_to_read(self) -> dict[bytes, list[str]]:
        out: dict[bytes, list[str]] = {}
        for rid, loc in self.joined().items():
            out.setdefault(owner_of(rid), [loc])
            for iid, locs in self._readable(rid).items():
                if locs:
                    out.setdefault(iid, list(locs))
        out.pop(self.me, None)
        return out

    def quiet(self) -> set[bytes]:
        """People read for rooms only when the log says they said something
        (not the owners and moderators: what they say about the room counts
        however old it is)."""
        joined = self.joined()
        loud = {i for rid in joined for i in self.mods(rid)}
        return {i for rid in joined for i in self.people(rid)} - loud

    def read_logs(self, fetcher) -> set[bytes]:
        """New pointers of every joined room; reads the authors who have
        something new (those already subscribed). Returns everyone new to a
        room (to subscribe, then read)."""
        new_people: set[bytes] = set()
        dirty: set[bytes] = set()
        for rid in self.joined():
            room = self.room(rid)
            if room is None:
                continue
            try:
                added = self._read_log(rid, room)
            except (ServiceError, FetchError, OSError) as e:
                self._problem(f"room {room.get('name')!r}: {e}")
                added = set()
            new_people |= added
            dirty |= {owner_of(i) for i, _ in self._log(rid)["pending"]}
        subs = subscriptions(self.store)
        banned = {i for rid in self.joined() for i in self.moderation(rid)[1]}
        for iid in dirty - new_people - banned - {self.me}:
            if iid in subs:
                try:
                    sync_source(self.store, iid, fetcher)
                except Exception as e:  # noqa: BLE001 -- one participant's site failing doesn't stop the rest
                    self._problem(f"reading {object_text(iid)[:16]}…: {e}")
        now = self.repo.clock()
        for rid in self.joined():  # what's read now (or too old to wait for) isn't pending any more
            log = self._log(rid)
            left = [[i, at] for i, at in log["pending"]
                    if self.store.entity(i) is None and now - at < PENDING_MS and owner_of(i) != self.me]
            if left != log["pending"]:
                log["pending"] = left
                self.store.set_meta(_log_key(rid), log)
        return new_people

    def _read_log(self, rid: bytes, room: dict) -> set[bytes]:
        """Reads the log's new entries into the store's copy: each pointer
        is pending until its record is read. Returns who's new to the room.
        An entry that doesn't follow on stops the reading (what came before
        it is kept)."""
        log = self._log(rid)
        key = room["sequencer"]["key"]
        got = call(self.repo.dm._net(), room["sequencer"], "room_read", {"room": rid, "after": log["seq"]})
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
        self.store.set_meta(_log_key(rid), log)
        if broken:
            raise ServiceError(broken)
        return added

    def messages(self, rid: bytes, hidden: bool = False) -> list[dict]:
        """Every message (what a view shows comes from `page`)."""
        return self.page(rid, None, None, hidden)[0]

    def _newest(self, rid: bytes, before: tuple[int, bytes] | None = None):
        """The room's records held here, newest first (older than `before`:
        (created, id)), read lazily from the links index."""
        prefix = links_prefix("room", rid)
        lo, hi = prefix_range(prefix)
        if before is not None:
            hi = min(hi, ckey("room", *link_target_elems(rid), before[0] + 1))
        while True:
            got = self.store.range("links", lo, hi, limit=64, reverse=True)
            for k, _ in got:
                e = self.store.entity(entity_of_key(k))
                if e is not None and e.live and e.record and (before is None or (e.created or 0, e.id) < before):
                    yield e
            if len(got) < 64:
                return
            hi = got[-1][0]

    def page(self, rid: bytes, limit: int | None = 50, before: tuple | None = None,
             hidden: bool = False, after: tuple | None = None) -> tuple[list[dict], bool]:
        """([{"id", "from", "at", "text", "edited", "reply", "reactions": {key:
        [iid]}, "mine", "hidden", "new", "to_me"}]: the newest `limit` messages
        older than `before` ((at, id)), in the room's order (as the sequencer
        ordered them, then any it didn't list); whether older ones exist).
        Only records held and verified (from their authors' sites); none of
        the banned, and no hidden ones (`hidden`: those too, marked -- for
        moderators). Read from the newest record down: a reaction is newer
        than what it's aimed at."""
        gone, banned = self.moderation(rid)
        says, reacts, older = [], {}, False
        for e in self._newest(rid):
            if after is not None and (e.created or 0, e.id) < tuple(after):
                older = e.type == SAY or any(x.type == SAY for x in self._newest(rid, (e.created or 0, e.id)))
                break
            if e.owner in banned:
                continue
            if e.type == REACT:
                for rel, t in e.record.get("links") or []:
                    if rel == "chat-react" and isinstance(t, bytes):
                        who = reacts.setdefault(t, {}).setdefault(str(e.record.get("key")), [])
                        if e.owner not in who:
                            who.insert(0, e.owner)
            elif e.type == SAY and (hidden or e.id not in gone) and (
                    before is None or (e.created or 0, e.id) < tuple(before)):
                says.append(e)
                if limit is not None and len(says) > limit:
                    break
        more = older or (limit is not None and len(says) > limit)
        says = says[:limit] if limit is not None else says
        order = self._order(rid)
        big = 1 << 62
        says.sort(key=lambda e: (order.get(e.id, big), e.created or 0))
        mark = self._mark(rid)
        return [self._said(e, order, mark, reacts.get(e.id, {}), gone) for e in says], more

    def _order(self, rid: bytes) -> dict[bytes, int]:
        """{item: its place in the room's order} (its first: an edit is pointed at again)."""
        order: dict[bytes, int] = {}
        for seq, item, _ in self._log(rid)["items"]:
            order.setdefault(item, seq)
        return order

    def _mark(self, rid: bytes) -> dict:
        m = self.store.get_meta(_read_key(rid)) or {"seq": 0, "seen": [], "at": 0}
        return {**m, "seen": set(m["seen"])}

    def _said(self, e, order: dict, mark: dict, reactions: dict, gone) -> dict:
        reply = next((t for rel, t in e.record.get("links") or [] if rel == "chat-reply"), None)
        text = str(e.record.get("text", ""))
        seq = order.get(e.id)
        new = e.owner != self.me and e.id not in mark["seen"] and (seq is None or seq > mark["seq"])
        embeds = [m for m in e.record.get("embeds") or [] if isinstance(m, dict) and isinstance(m.get("id"), bytes)]
        return {"id": e.id, "from": e.owner, "at": e.created or 0, "text": text,
                "images": [{"id": m["id"], "mime": str(m.get("mime") or ""), "alt": str(m.get("alt") or "")}
                           for m in embeds], "link": self.chat.link_card(text),
                "edited": e.entry.get("m") != e.entry.get("c"), "reply": reply,
                "reactions": reactions, "mine": e.owner == self.me, "hidden": e.id in gone,
                "new": new, "to_me": identity_text(self.me) in MENTION_RE.findall(text) or (
                    reply is not None and owner_of(reply) == self.me)}

    def message(self, rid: bytes, mid: bytes, hidden: bool = False) -> dict | None:
        """One message of the room by its id (without its reactions), or None."""
        e = self.store.entity(mid)
        gone, banned = self.moderation(rid)
        if not (e and e.live and e.record and e.type == SAY and _room_of(e.record) == rid) or e.owner in banned \
                or (e.id in gone and not hidden):
            return None
        order = self._order(rid)
        return self._said(e, order, self._mark(rid), {}, gone)

    def image(self, rid: bytes, msg: bytes, oid: bytes) -> tuple[bytes, str] | None:
        """(data, mime) of an image said in the room: from its author's site
        (checked against its id), as they told the room."""
        from microblog.media import IMAGE_MAX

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
        gone, banned = self.moderation(rid)
        mark, order = self._mark(rid), self._order(rid)
        newest, out = None, []
        for e in self._newest(rid):
            if e.type != SAY or e.owner in banned or e.id in gone:
                continue
            m = self._said(e, order, mark, {}, gone)
            newest = newest or m
            if m["at"] < mark.get("at", 0):
                break
            out.append(m)
        return out, newest

    def mark_read(self, rid: bytes):
        """Everything in the room so far is read (on this device)."""
        new, newest = self._since_read(rid)
        old = self.store.get_meta(_read_key(rid)) or {"seen": []}
        seen = [*old["seen"], *(m["id"] for m in new if m["new"])][-KEEP:]
        self.store.set_meta(_read_key(rid), {"seq": self._log(rid)["seq"], "seen": seen,
                                             "at": newest["at"] if newest else 0})

    def summary(self, rid: bytes) -> dict:
        """{"at", "last", "last_id", "new", "to_me"}: the latest message, and how
        many are new since I last read the room (of them, replies to me and mentions)."""
        new, newest = self._since_read(rid)
        return {"at": newest["at"] if newest else 0, "last": newest["text"] if newest else "",
                "last_id": newest["id"] if newest else None,
                "new": sum(1 for m in new if m["new"]), "to_me": sum(1 for m in new if m["new"] and m["to_me"])}

    def _problem(self, text: str):
        self.problems = [*self.problems[-9:], text]
        print(f"chat: {text}", file=sys.stderr, flush=True)


def _room_of(record: dict) -> bytes | None:
    return next((t for rel, t in record.get("links") or [] if rel == "room" and isinstance(t, bytes)), None)


def _read_key(rid: bytes) -> str:
    return "chat.room.read:" + rid.hex()


def _log_key(rid: bytes) -> str:
    return "chat.room:" + rid.hex()
