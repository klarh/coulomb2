"""Public rooms (design C.O): conversations anyone can read, in one agreed
order, with nothing encrypted.

Everything said is a public record in its author's own repository, linked
to the room, so it is published, verified, edited and deleted like any
record:

    chat.room@1   {"name", "about", "sequencer": {"url", "key"}}   (the owner's)
    chat.say@1    {"text", "links": [["room", room], ?["chat-reply", say]]}
    chat.react@1  {"key", "links": [["room", room], ["chat-react", say]]}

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

import sys
from typing import TYPE_CHECKING

from coulomb.dm import REACTION_MAX
from coulomb.ids import entity_of_key, object_text, owner_of, parse_object, prefix_range
from coulomb.index import links_prefix, time_prefix
from coulomb.services import ServiceError, call, check_room_entry
from coulomb.sync import Selection, subscriptions, sync_source
from coulomb.transport import FetchError

if TYPE_CHECKING:
    from .app import Chat

ROOM, SAY, REACT = "chat.room@1", "chat.say@1", "chat.react@1"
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

    def create(self, name: str, about: str = "") -> bytes:
        """A public room, ordered by my sequencer; I'm in it."""
        seq = self.repo.authority.service("sequencer")
        if seq is None:
            raise RoomError("public rooms need a sequencer among your services")
        name = " ".join(name.split())[:80]
        if not name:
            raise RoomError("give the room a name")
        rid = self.repo.create({"type": ROOM, "name": name, "about": about.strip()[:500],
                                "sequencer": {"url": seq["url"], "key": seq["key"]}})
        self._remember(rid, self.repo.authority.locations[0])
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

    # --- writing (pointers go out after the record is published: `announce`) ------------------

    def say(self, rid: bytes, text: str, reply: bytes | None = None) -> bytes:
        text = text.strip()
        if not text:
            raise RoomError("empty message")
        self._member(rid)
        links = [["room", rid]] + ([["chat-reply", reply]] if reply else [])
        eid = self.repo.create({"type": SAY, "text": text[:TEXT_MAX], "links": links})
        self._queue(rid, eid)
        return eid

    def edit(self, eid: bytes, text: str) -> bytes:
        """(Pointed at again, so readers know to read it again.)"""
        e = self._own(eid)
        text = text.strip()
        if not text:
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
            if iid == owner_of(rid) or iid in self.people(rid):
                out.append(Selection("links", links_prefix("room", rid)))
        return out

    def people_to_read(self) -> dict[bytes, list[str]]:
        out: dict[bytes, list[str]] = {}
        for rid, loc in self.joined().items():
            out.setdefault(owner_of(rid), [loc])
            for iid, locs in self.people(rid).items():
                out.setdefault(iid, list(locs))
        out.pop(self.me, None)
        return out

    def quiet(self) -> set[bytes]:
        """People read for rooms only when the log says they said something."""
        return {i for rid in self.joined() for i in self.people(rid)} - {owner_of(r) for r in self.joined()}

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
        for iid in dirty - new_people - {self.me}:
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

    def messages(self, rid: bytes) -> list[dict]:
        """[{"id", "from", "at", "text", "edited", "reply", "reactions":
        {key: [iid]}, "mine"}] in the room's order: as the sequencer
        ordered them, then any it didn't list (newest last). Only records
        held and verified (from their authors' sites)."""
        order: dict[bytes, int] = {}
        for seq, item, _ in self._log(rid)["items"]:
            order.setdefault(item, seq)
        says, reacts = [], {}
        for k, _ in self.store.range("links", *prefix_range(links_prefix("room", rid))):
            e = self.store.entity(entity_of_key(k))
            if e is None or not e.live or not e.record:
                continue
            if e.type == SAY:
                says.append(e)
            elif e.type == REACT:
                for rel, t in e.record.get("links") or []:
                    if rel == "chat-react" and isinstance(t, bytes):
                        reacts.setdefault(t, {}).setdefault(str(e.record.get("key")), []).append(e.owner)
        big = 1 << 62
        says.sort(key=lambda e: (order.get(e.id, big), e.created or 0))
        out = []
        for e in says:
            reply = next((t for rel, t in e.record.get("links") or [] if rel == "chat-reply"), None)
            out.append({"id": e.id, "from": e.owner, "at": e.created or 0, "text": str(e.record.get("text", "")),
                        "edited": e.entry.get("m") != e.entry.get("c"), "reply": reply,
                        "reactions": reacts.get(e.id, {}), "mine": e.owner == self.me})
        return out

    def _problem(self, text: str):
        self.problems = [*self.problems[-9:], text]
        print(f"chat: {text}", file=sys.stderr, flush=True)


def _room_of(record: dict) -> bytes | None:
    return next((t for rel, t in record.get("links") or [] if rel == "room" and isinstance(t, bytes)), None)


def _log_key(rid: bytes) -> str:
    return "chat.room:" + rid.hex()
