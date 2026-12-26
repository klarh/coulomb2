"""Group chats on circles (design C.C.6, C.G): a circle's chat is rooms in
the circle's scope. Its records are the rooms' own (chat.say@1,
chat.react@1, chat.room@1, chat.hide@1, chat.ban@1, chat.mod@1, C.O), each
sealed to the circle (one AEAD, up to 500 members, no sessions between
devices), their links inside the seal. The same room rules build them as
build the public rooms (`chat.rooms.rules`, over the `Sealed` scope: maps
"circle.room.*").

Every circle has a default room, whose id is the circle's own. More rooms
are chat.room@1 records sealed to the circle (a room's id is that record's;
every member sees them); a private room is a circle of its own whose roster
names this one as its parent (C.G.3). Moderation in a circle's rooms is by
the circle's admins (and whoever they name), and a room's creator.

A group's id is "circle-" + the circle's id; a named room's, the circle's
group id + "." + the room's id. Records from before C.G (microblog.message@1
and chat.reaction@1 sealed to the circle) are read as the default room's.
"""

from __future__ import annotations

from coulomb import mentions as core_mentions
from coulomb import square_refs
from coulomb.circle import ADMINS, CircleError
from coulomb.circle import APP as CIRCLE
from coulomb.derive import Items
from coulomb.dm import REACTION_MAX
from coulomb.ids import identity_text, owner_of

from .rooms import BAN, HIDE, MENTION_RE, MOD, ROOM, SAY, UNMOD, _Rec, _room_of
from .rooms import REACT as ROOM_REACT

PREFIX = "circle-"
MESSAGE = "microblog.message@1"  # (chat.app's: a message as the other groups hold it)
REACT = "chat.reaction@1"  # (before C.G: {"to": message entity id, "key"})
DEFAULT_NAME = "General"


def circle_of(gid) -> bytes | None:
    if isinstance(gid, str) and gid.startswith(PREFIX):
        try:
            cid = bytes.fromhex(gid[len(PREFIX):].split(".", 1)[0])
        except ValueError:
            return None
        return cid if len(cid) == 16 else None
    return None


def room_of(gid) -> bytes | None:
    """The room a circle group id names: the circle's own id for its default room."""
    cid = circle_of(gid)
    if cid is None:
        return None
    _, _, rest = gid[len(PREFIX):].partition(".")
    if not rest:
        return cid
    try:
        return bytes.fromhex(rest)
    except ValueError:
        return None


def room_gid(cid: bytes, rid: bytes) -> str:
    return PREFIX + cid.hex() + ("" if rid == cid else "." + rid.hex())


def as_room_record(cid: bytes, inner: dict) -> dict:
    """A circle record in the rooms' vocabulary (records from before C.G: the default room's)."""
    t = inner.get("type")
    if t == MESSAGE:
        rec = {"type": SAY, "text": inner.get("text", ""), "links": [["room", cid]]}
        if inner.get("embeds"):
            rec["embeds"] = inner["embeds"]
        if isinstance(inner.get("reply"), bytes):
            rec["links"].append(["chat-reply", inner["reply"]])
        return rec
    if t == REACT:
        to = inner.get("to")
        return {"type": ROOM_REACT, "key": inner.get("key"),
                "links": [["room", cid]] + ([["chat-react", to]] if isinstance(to, bytes) else [])}
    return inner


class Sealed:
    """The circles' scope (C.G.1) for the room rules: records opened from my
    circles (the core's private items, app "circle"), each room's records
    those of its circle."""

    prefix = "circle.room"
    domain = Items(CIRCLE)

    def __init__(self, me: bytes):
        self.me = me

    @staticmethod
    def view_of(x: dict) -> dict:
        """An opened circle item's record, in the rooms' vocabulary."""
        return as_room_record(x["circle"], x["inner"])

    def view(self, ctx, key) -> _Rec | None:
        x = ctx.item(key) if isinstance(key, bytes) else None
        if x is None or not isinstance(x.get("inner"), dict):
            return None
        edited = x.get("edited") if x.get("edited") not in (None, x["at"]) else None
        return _Rec(x["id"], x["from"], x["at"], edited, as_room_record(x["circle"], x["inner"]), x["circle"])

    def room(self, ctx, r: _Rec) -> bytes | None:
        rid = _room_of(r.record)
        if rid is None:
            return None
        if rid == r.circle:
            return rid
        t = self.view(ctx, rid)
        return rid if t is not None and t.circle == r.circle and t.type == ROOM else None

    def owners(self, ctx, rid: bytes) -> set:
        admins = ctx.config(ADMINS) or {}
        if rid.hex() in admins:
            return set(admins[rid.hex()])
        t = self.view(ctx, rid)
        if t is None or t.type != ROOM:
            return set()
        return set(admins.get(t.circle.hex(), [])) | {t.owner}

    def _plain(self, r: _Rec) -> dict:
        rec = r.record
        reply = next((t for rel, t in rec.get("links") or [] if rel == "chat-reply"), None)
        inner = {"type": MESSAGE, "text": str(rec.get("text", ""))}
        said = [x for x in rec.get("links") or [] if isinstance(x, list) and x and x[0] == core_mentions.REL]
        if said:  # (whom its @handles mean)
            inner["links"], inner["handles"] = said, rec.get("handles") or {}
        if rec.get(square_refs.FIELD):  # (which squares its +names mean)
            inner[square_refs.FIELD] = rec[square_refs.FIELD]
        if rec.get("embeds"):
            inner["embeds"] = rec["embeds"]
        if isinstance(reply, bytes):
            inner["reply"] = reply
        return {"id": r.id, "ref": r.id, "from": r.owner, "at": r.created, "inner": inner, "edited": r.edited,
                "deleted": False, "reactions": {}, "room": _room_of(rec), "circle": r.circle}

    def shown(self, ctx, r: _Rec) -> dict:
        y = self._plain(r)
        reply = y["inner"].get("reply")
        y["mine"] = r.owner == self.me
        y["to_me"] = self.me in core_mentions.at_map(y["inner"]).values() or \
            identity_text(self.me) in MENTION_RE.findall(y["inner"]["text"]) or (
            reply is not None and owner_of(reply) == self.me)
        if reply is not None:
            t = self.view(ctx, reply)
            if t is not None and t.circle == r.circle and t.type == SAY:
                y["reply_to"] = self._plain(t)
        return y

    def extra(self, eng, record):
        P = self.prefix

        @eng.index(f"{P}.unread", self.domain)
        def unread(ctx, key):
            r, rid = record(ctx, key, SAY)
            if r is None or r.owner == self.me or ctx.get(f"{P}.banned@1", (rid, r.owner)) or \
                    ctx.get(f"{P}.hidden@1", (rid, r.id)):
                return []
            return [((rid, r.created, r.id), None)]

        @eng.index(f"{P}.rooms", self.domain)
        def rooms(ctx, key):
            r = self.view(ctx, key)
            if r is None or r.type != ROOM:
                return []
            return [((r.circle, r.created, r.id), {"id": r.id, "by": r.owner, "at": r.created,
                                                   "name": str(r.record.get("name", ""))[:100],
                                                   "about": str(r.record.get("about", ""))[:1000]})]


class CircleChats:
    def __init__(self, chat):
        self.chat = chat

    @property
    def circles(self):
        return self.chat.repo.circles

    @property
    def history(self):
        return self.chat.history

    def _c(self, gid: str) -> bytes:
        cid = circle_of(gid)
        if cid is None or not any(c["cid"] == cid and c["status"] == "in" for c in self.circles.list()):
            raise ValueError("no such group, or you're no longer in it")
        return cid

    def _room(self, gid: str) -> tuple[bytes, bytes]:
        """(circle, room) of a group id: a room of a circle I'm in."""
        cid, rid = self._c(gid), room_of(gid)
        if rid is None or (rid != cid and self.history.circle_room(cid, rid) is None):
            raise ValueError("no such room in this circle")
        return cid, rid

    def joined(self) -> list[dict]:
        return [c for c in self.circles.list() if c["kind"] in ("chat", "room") and c["status"] == "in"]

    # --- groups -----------------------------------------------------------------------------

    def group(self, gid: str) -> dict:
        cid, rid = self._room(gid)
        r = self.circles.roster(cid)
        top = r.get("parent") or cid  # (the circle whose rooms these are: a private room's parent)
        try:
            top_kind = self.circles.roster(top)["kind"] if top != cid else r["kind"]
        except (CircleError, KeyError, ValueError):
            top_kind = None
        g = {"id": gid, "name": r["name"], "members": r["members"], "kind": "circle", "schedule": "epoch", "code": None,
             "admins": r["admins"], "rotate": r["rotate"], "circle": PREFIX + cid.hex(),
             "parent": PREFIX + r["parent"].hex() if r.get("parent") else None, "root": PREFIX + top.hex(),
             "room": bool(r.get("parent")),
             "space": top_kind == "posts"}  # (a space's chat and rooms, shown in the space)
        if rid != cid:
            room = self.history.circle_room(cid, rid)
            g |= {"name": room["name"], "about": room["about"], "room": True}
        return g

    def groups(self) -> list[dict]:
        """Messages' groups: group chats and their rooms (a space's rooms stay in the space)."""
        out = []
        spaces = {c["cid"] for c in self.circles.list() if c["kind"] == "posts"}
        for c in self.joined():
            if c.get("parent") in spaces:
                continue
            for room in self.rooms(PREFIX + c["cid"].hex(), private=False):
                gid = room["id"]
                x = self.latest(gid)
                last = "" if x is None else str(x["inner"].get("text", "")) or (
                    "an image" if x["inner"].get("embeds") else "")
                out.append({**self.group(gid), "at": x["at"] if x else 0, "last": last, "unread": self.unread(gid)})
        return out

    def create(self, name: str, iids: list[bytes]) -> str:
        cid = self.circles.create(name, kind="chat")
        try:
            self.circles.add(cid, iids, admin=True)  # (as in other groups: anyone in it may add and remove)
        except CircleError as e:
            raise ValueError(str(e)) from None
        return PREFIX + cid.hex()

    def add(self, gid: str, iid: bytes):
        try:
            self.circles.add(self._c(gid), [iid], admin=True)
        except CircleError as e:
            raise ValueError(str(e)) from None

    def remove(self, gid: str, iid: bytes):
        try:
            self.circles.remove(self._c(gid), [iid])
        except CircleError as e:
            raise ValueError(str(e)) from None

    def leave(self, gid: str):
        cid = self._c(gid)
        try:
            self.circles.leave(cid)
        except CircleError as e:
            raise ValueError(str(e)) from None
        self.circles.forget(cid)

    # --- rooms in a circle (C.G.3) --------------------------------------------------------------

    def rooms(self, gid: str, private: bool = True) -> list[dict]:
        """A circle's rooms: [{"id": group id, "name", "about", "private"}], its
        default room first; then the rooms every member sees; then
        (`private`) the private rooms I'm in."""
        cid = self._c(gid)
        r = self.circles.roster(cid)
        out = [{"id": PREFIX + cid.hex(), "name": r["name"], "about": "", "private": bool(r.get("parent"))}]
        out += [{"id": room_gid(cid, x["id"]), "name": x["name"], "about": x["about"], "private": False}
                for x in self.history.circle_rooms(cid)]
        if private:
            out += [{"id": PREFIX + c["cid"].hex(), "name": c["name"], "about": "", "private": True}
                    for c in self.joined() if c.get("parent") == cid]
        return out

    def create_room(self, gid: str, name: str, about: str = "", private: bool = False,
                    iids: list[bytes] | None = None) -> str:
        """A room in a circle (its group id). Every member sees a room, unless
        `private`: then it's a circle of its own (C.G.3), with me and `iids`
        (members of this circle), its own keys."""
        cid = self._c(gid)
        name = name.strip()[:100]
        if not name:
            raise ValueError("name the room")
        if not private:
            rid = self.circles.seal(cid, {"type": ROOM, "name": name, "about": about.strip()[:1000]})
            return room_gid(cid, rid)
        inside = set(self.circles.roster(cid)["members"])
        iids = [i for i in dict.fromkeys(iids or []) if i != self.chat.me]
        if any(i not in inside for i in iids):
            raise ValueError("a private room's members are the circle's")
        sub = self.circles.create(name, kind="room", parent=cid)
        if iids:
            try:
                self.circles.add(sub, iids, admin=True)
            except CircleError as e:
                raise ValueError(str(e)) from None
        return PREFIX + sub.hex()

    # --- messages ---------------------------------------------------------------------------

    def items(self, gid: str) -> list[dict]:
        """Every message, folded as `chat.history` folds a conversation's."""
        return [x for x in self.page(gid, None)[0] if "notice" not in x]

    def page(self, gid: str, limit: int | None = 50, before: tuple | None = None,
             after: tuple | None = None) -> tuple[list[dict], bool]:
        """(the newest `limit` messages older than `before` ((at, id)), with
        their reactions and the joins and leaves in their span, oldest first;
        whether older messages exist)."""
        cid, rid = self._room(gid)
        shown, more = self.history.circle_page(rid, limit, before, after)
        shown = [x for x in shown if not x.get("hidden")]
        if shown and rid == cid:
            lo, hi = (shown[0]["at"] if more else 0), (before[0] if before else None)
            shown += [n for n in self.notices(gid) if n["at"] >= lo and (hi is None or n["at"] < hi)]
        return sorted(shown, key=lambda x: x["at"]), more

    def notices(self, gid: str) -> list[dict]:
        """Who joined and left, as the other groups' notices."""
        return [{"id": b"n%d" % i, "at": x["at"], "notice": self.chat._members_notice(x)}
                for i, x in enumerate(self.circles.changes(self._c(gid)))]

    def latest(self, gid: str) -> dict | None:
        return self.history.circle_latest(self._room(gid)[1])

    def find(self, gid: str, ref: bytes) -> dict | None:
        cid, rid = self._room(gid)
        x = self.history.circle_find(cid, ref)
        return x if x is not None and x.get("room") in (rid, None) else None

    def send(self, gid: str, message: dict) -> bytes:
        cid, rid = self._room(gid)
        return self.circles.seal(cid, self._say(rid, message))

    @staticmethod
    def _say(rid: bytes, message: dict) -> dict:
        rec = {"type": SAY, "text": message.get("text", ""), "links": [["room", rid]]}
        if message.get("embeds"):
            rec["embeds"] = message["embeds"]
        if isinstance(message.get("reply"), bytes):
            rec["links"].append(["chat-reply", message["reply"]])
        # (whom its @handles mean: chat.app's `mentioned`)
        rec = core_mentions.attach(rec, core_mentions.targets(message), message.get("handles"))
        return square_refs.attach(rec, square_refs.of(message))

    def edit(self, gid: str, ref: bytes, fields: dict) -> bytes:
        cid, rid = self._room(gid)
        x = self.find(gid, ref)
        if x is None or x["from"] != self.chat.me:
            raise ValueError("can only edit your own messages")
        return self.circles.edit(cid, ref, self._say(x.get("room") or rid, {**x["inner"], **fields}))

    def delete(self, gid: str, ref: bytes):
        x = self.find(gid, ref)
        if x is None or x["from"] != self.chat.me:
            raise ValueError("can only delete your own messages")
        self.chat.repo.delete(ref)
        for emb in x["inner"].get("embeds") or []:
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                self.chat.repo.erase_blob(emb["id"])

    def react(self, gid: str, ref: bytes, key: str, on: bool):
        cid, rid = self._room(gid)
        if not (isinstance(key, str) and 0 < len(key) <= REACTION_MAX):
            raise ValueError("not a reaction")
        mine = [r["id"] for r in self.history.circle_reactions(rid, ref)
                if r["from"] == self.chat.me and r["key"] == key]
        if on:
            return mine[0] if mine else self.circles.seal(
                cid, {"type": ROOM_REACT, "key": key, "links": [["room", rid], ["chat-react", ref]]})
        for eid in mine:
            self.chat.repo.delete(eid)
        return None

    # --- moderation (the circle's admins, the people they name, a room's creator) --------------

    def moderate(self, gid: str, kind: str, target: bytes, on: bool = True):
        """Hide a message, ban someone from a room, name a moderator (the circle's admins and its
        moderators: coulomb.standing), or (as an admin) take one off the team: chat.hide@1 /
        chat.ban@1 / chat.mod@1 / chat.unmod@1 sealed to the circle."""
        cid, rid = self._room(gid)
        type_, rel = {"hide": (HIDE, "chat-hide"), "ban": (BAN, "chat-ban"), "mod": (MOD, "chat-mod"),
                      "unmod": (UNMOD, "chat-unmod")}[kind]
        mine = [v["id"] for v in self.history.circle_mods(rid, kind, target) if v["by"] == self.chat.me]
        if on:
            return mine[0] if mine else self.circles.seal(cid, {"type": type_, "links": [["room", rid], [rel, target]]})
        for eid in mine:
            self.chat.repo.delete(eid)
        return None

    # --- read marks (this device's) -----------------------------------------------------------

    def mark_read(self, gid: str):
        x = self.latest(gid)
        self.history.set_read_mark(gid, x["at"] if x else 0)

    def unread(self, gid: str) -> int:
        return self.history.circle_unread(self._room(gid)[1], gid)

    def mark(self) -> tuple:
        # (any change to the store: a circle's records, or their edits; cheap, if sometimes early)
        return (len(self.joined()), self.chat.repo.store.change_seq())

    def peers(self) -> set[bytes]:
        out = set()
        for c in self.joined():
            out |= set(self.circles.roster(c["cid"])["members"])
        return out
