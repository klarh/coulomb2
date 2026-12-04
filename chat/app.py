"""Messages: one-to-one conversations and groups, end-to-end encrypted
(design C.B.7, C.B.9, C.V), over the core's `coulomb.dm` Messenger.

    chat = Chat(repo, people)     # people: the social side (follows, names)
    chat.send_message(bob, "hi")
    chat.receive()                # (or as part of the social side's sync)

Public rooms (readable by anyone, in one agreed order) are `Chat.rooms`
(`chat.rooms`).

The chat side keeps no follow graph of its own: who may message me is who
I follow (that's how their messages reach me), and names are their
profiles. `people` provides both (`following()`, `name(iid)`); the
microblog App is one. Chat is a projection of that App
(`microblog.App.add`): each sync reads what messaging needs of everyone
(`selections`), plus group members I don't follow (`people_to_read`), then
calls `after_sync`.

Groups work with no live service (static tier, C.L.0) and, with a
sequencer among my services, as MLS groups.
"""

from __future__ import annotations

from typing import Protocol

from coulomb.dm import GROUP, MLS_MEMBERS, MLS_WELCOME, RESET, DMError
from coulomb.repo import Repo
from coulomb.sync import Selection

# a message's inner record: {"text", ?"reply": ref} (design C.V). (Its name is
# from when messages were part of microblog: it's on the wire, so it stays.)
MESSAGE = "microblog.message@1"
SETTINGS = "chat.settings@1"  # {"message_backup"} in the box
OLD_SETTINGS = "microblog.settings@1"  # (where message_backup was kept before)


class People(Protocol):
    def following(self) -> dict[bytes, list[str]]: ...

    def name(self, iid: bytes) -> str: ...


class Chat:
    def __init__(self, repo: Repo, people: People, fetcher=None):
        from .rooms import Rooms

        self.repo, self.people, self.me = repo, people, repo.iid
        self.fetcher = fetcher if fetcher is not None else getattr(people, "fetcher", None)
        self.rooms = Rooms(self)

    # --- as a projection (what the social side's sync asks) ---------------------------------

    def selections(self, iid: bytes) -> list[Selection]:
        """What to read of someone for messaging (their device keys, our
        pairs' and groups' tags) and for the public rooms I'm in."""
        return self.repo.dm.selections(iid) + self.rooms.selections(iid)

    def people_to_read(self) -> dict[bytes, list[str]]:
        """Group members and people in my rooms (and where they are), read
        privately for that only when I don't follow them."""
        out = self.rooms.people_to_read()
        out.update({i: w for i, w in self.repo.dm.contacts().items() if i != self.me})
        return out

    def quiet(self) -> set[bytes]:
        """People read only when there's something new of theirs (a room's log says so)."""
        return self.rooms.quiet()

    def after_sync(self):
        self.receive()
        if self.fetcher is not None:
            self.rooms.read_logs(self.fetcher)

    def after_publish(self):
        self.repo.dm.wake_pending()  # (best effort: a wake-up makes them sync sooner)
        self.rooms.announce()

    # --- settings ---------------------------------------------------------------------------

    def _box(self, type_: str) -> list[tuple[bytes, dict]]:
        """Box items of a type ([] on a device that doesn't hold the box key yet)."""
        if self.repo.authority.box is None:
            return []
        return self.repo.box.items(type_)

    def settings(self) -> dict:
        """Identity-wide, in the box (every device sees them): {"message_backup",
        "rooms_in_list": "all" | "to_me" (rooms show in the list of chats only
        when something new is a reply to me or mentions me)}."""
        items = self._box(SETTINGS)
        if items:
            got = items[-1][1]
        else:
            old = self._box(OLD_SETTINGS)
            got = {"message_backup": bool(old and old[-1][1].get("message_backup"))}
        return {"message_backup": bool(got.get("message_backup")),
                "rooms_in_list": "to_me" if got.get("rooms_in_list") == "to_me" else "all"}

    def _set(self, **kw):
        new = {**self.settings(), **kw, "type": SETTINGS}
        items = self._box(SETTINGS)
        if items:
            self.repo.box.edit(items[-1][0], new)
        else:
            self.repo.box.put(new)

    def set_message_backup(self, on: bool):
        """Keep message history in the box too (C.B.7): every device of yours
        can read it, including ones added later, at the cost of forward
        secrecy for that history."""
        self._set(message_backup=bool(on))
        if on:
            self.repo.dm.backup()

    def set_rooms_in_list(self, mode: str):
        if mode not in ("all", "to_me"):
            raise ValueError("rooms in the list: all, or to_me")
        self._set(rooms_in_list=mode)

    # --- every chat, in one list ------------------------------------------------------------

    def chats(self, kind: str | None = None) -> list[dict]:
        """Conversations, groups and rooms, most recent activity first:
        [{"kind": "person" | "group" | "room", "id", "name", "at", "last",
        "new", "to_me", "private", ...}]. `kind`: only those. Rooms follow the
        "rooms_in_list" setting (unless `kind` is "room")."""
        out = []
        if kind in (None, "person"):
            out += [{"kind": "person", "id": c["peer"], "name": c["name"], "at": c["at"], "last": c["last"],
                     "new": c["unread"], "to_me": c["unread"], "private": True, "request": c["request"]}
                    for c in self.conversations()]
        if kind in (None, "group"):
            out += [{"kind": "group", "id": g["id"], "name": g["name"], "at": g["at"], "last": g["last"],
                     "new": g["unread"], "to_me": g["unread"], "private": True, "members": len(g["members"])}
                    for g in self.groups()]
        if kind in (None, "room"):
            only_to_me = kind is None and self.settings()["rooms_in_list"] == "to_me"
            for rid in self.rooms.joined():
                rec = self.rooms.room(rid) or {}
                x = self.rooms.summary(rid) if rec else {"at": 0, "last": "", "new": 0, "to_me": 0}
                if only_to_me and not x["to_me"]:
                    continue
                out.append({"kind": "room", "id": rid, "name": rec.get("name", ""), "private": False, **x})
        return sorted(out, key=lambda c: -c["at"])

    # --- one-to-one (C.B.7) -----------------------------------------------------------------

    def receive(self) -> list[dict]:
        """Messaging's upkeep (`Messenger.sync`): new messages from the people
        I follow (who may message me), my other devices' messages to them,
        and my groups. What it couldn't do is in `repo.dm.problems`."""
        return self.repo.dm.sync(self.people.following(), backup=self.settings()["message_backup"])

    def peers(self) -> set[bytes]:
        """Everyone I'm in a conversation or a group with."""
        dm = self.repo.dm
        out = {c for c, _ in dm.conversations() if isinstance(c, bytes)}
        for g in dm.all_groups():
            out |= {m for m in g["members"] if isinstance(m, bytes)}
        return out - {self.repo.iid}

    def mark(self) -> tuple:
        """Changes when anything arrives (a message, a reaction, an edit, a room's pointer)."""
        dm = self.repo.dm
        return (len(dm.st.get("seen", ())), len(dm.st.get("history", ())),
                tuple(self.rooms._log(rid)["seq"] for rid in sorted(self.rooms.joined())))

    @staticmethod
    def _message(text: str, reply: bytes | None = None) -> dict:
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        return {"type": MESSAGE, "text": text[:4000]} | ({"reply": reply} if reply else {})

    def send_message(self, iid: bytes, text: str, reply: bytes | None = None) -> bytes:
        """Message someone (`reply`: the ref of a message in the conversation)."""
        msg = self._message(text, reply)
        if iid not in self.people.following():
            raise ValueError("follow them first: that's how messages from them reach you")
        if reply:
            self.repo.dm._target(iid, reply)
        return self.repo.dm.send(iid, msg)

    def react_message(self, conv, ref: bytes, key: str, on: bool = True) -> bytes:
        """React to a message (conv: a peer's identity or a group id)."""
        try:
            return self.repo.dm.react(conv, ref, key.strip(), on)
        except DMError as e:
            raise ValueError(str(e)) from None

    def edit_message(self, conv, ref: bytes, text: str) -> bytes:
        text = text.strip()
        if not text:
            raise ValueError("empty message (delete it instead)")
        try:
            return self.repo.dm.edit(conv, ref, {"text": text[:4000]})
        except DMError as e:
            raise ValueError(str(e)) from None

    def delete_message(self, conv, ref: bytes) -> bytes:
        try:
            return self.repo.dm.retract(conv, ref)
        except DMError as e:
            raise ValueError(str(e)) from None

    def mark_read(self, conv):
        self.repo.dm.mark_read(conv)

    def _shown(self, x: dict) -> dict:
        """A message (folded by `Messenger.messages`) as the app shows it."""
        def preview(y):
            return "message deleted" if y.get("deleted") else str(y["inner"].get("text", ""))[:200]

        out = {"id": x["id"], "ref": x.get("ref"), "mine": x["from"] == self.me, "at": x["at"], "from": x["from"],
               "text": preview(x) if x.get("deleted") else str(x["inner"].get("text", "")),
               "edited": x.get("edited"), "deleted": bool(x.get("deleted")),
               "reactions": {k: {"n": len(v), "mine": self.me in v, "names": [self.people.name(i) or "someone" for i in v]}
                             for k, v in x["reactions"].items()},
               "reply": None}
        r = x.get("reply_to")
        if r is not None:
            out["reply"] = {"ref": r.get("ref"), "name": "You" if r["from"] == self.me else self.people.name(r["from"]),
                            "text": preview(r)}
        elif isinstance(x["inner"].get("reply"), bytes):
            out["reply"] = {"ref": x["inner"]["reply"], "name": "", "text": "a message not on this device"}
        return out

    def _last(self, items: list[dict]) -> str:
        msgs = [x for x in items if x["inner"]["type"] == MESSAGE]
        return ("message deleted" if msgs[-1].get("deleted") else msgs[-1]["inner"].get("text", "")) if msgs else ""

    def conversations(self) -> list[dict]:
        """[{"peer", "name", "at", "last", "unread"}], newest first (1:1 conversations)."""
        out = []
        for conv, at in self.repo.dm.conversations():
            if not isinstance(conv, bytes):
                continue
            items = self.repo.dm.messages(conv)
            out.append({"peer": conv, "name": self.people.name(conv) or "", "at": at, "last": self._last(items),
                        "unread": self.repo.dm.unread(conv),
                        "request": any(x.get("request") for x in items) and conv not in self.people.following()})
        return out

    def conversation(self, iid: bytes) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "edited", "deleted", "reactions",
        "reply", "via", "request"} or {"notice"}], oldest first."""
        out = []
        for x in self.repo.dm.messages(iid):
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append({**self._shown(x), "via": x.get("via", "published"), "request": bool(x.get("request"))})
            elif t == RESET:
                who = "you" if x["from"] == self.me else (self.people.name(iid) or "they")
                out.append({"id": x["id"], "at": x["at"], "notice": f"a device of {who} started a new session; "
                            "messages sent just before may not have reached it"})
            elif t == "coulomb.report@1":  # (C.A.6: to a labeler or moderator)
                who = "You" if x["from"] == self.me else (self.people.name(iid) or "They")
                what = "an account" if len(x["inner"].get("subject") or b"") <= 33 else "a post"
                note = f": {x['inner']['note']}" if x["inner"].get("note") else ""
                out.append({"id": x["id"], "at": x["at"],
                            "notice": f"{who} reported {what} ({x['inner'].get('reason', '')}){note}"})
            elif t == "coulomb.dm-device@1":
                out.append({"id": x["id"], "at": x["at"],
                            "notice": f"{self.people.name(iid) or 'they'} added a device ({x['inner'].get('label', '')})"})
            elif t in (GROUP, MLS_WELCOME):
                continue
        return out

    # --- groups (MLS, C.B.9) ----------------------------------------------------------------

    def can_create_groups(self) -> bool:
        """Groups always work. With a sequencer among my services, mine are
        MLS groups; without one, static-tier groups (no live service)."""
        return True

    def group_kind(self) -> str:
        """What a group I start now is: "mls" (I list a sequencer) or "static"."""
        return "mls" if self.repo.authority.service("sequencer") is not None else "static"

    def groups(self) -> list[dict]:
        """[{"id", "name", "members": [iid], "at", "last", "unread", "code"}], newest first."""
        out = []
        for g in self.repo.dm.all_groups():
            items = self.repo.dm.messages(g["id"])
            out.append({**g, "at": max((x["at"] for x in items), default=0), "last": self._last(items),
                        "unread": self.repo.dm.unread(g["id"])})
        return sorted(out, key=lambda g: -g["at"])

    def group(self, gid: str) -> dict:
        g = next((x for x in self.repo.dm.all_groups() if x["id"] == gid), None)
        if g is None:
            raise ValueError("no such group (or you're no longer in it)")
        return g

    def create_group(self, name: str, iids: list[bytes]) -> str:
        """A group with me and `iids` (people I follow, so their devices are known)."""
        iids = [i for i in dict.fromkeys(iids) if i != self.me]
        if not iids:
            raise ValueError("choose who's in the group")
        try:
            return self.repo.dm.new_group(iids, name.strip()[:80])
        except DMError as e:
            raise ValueError(str(e)) from None

    def send_group(self, gid: str, text: str, reply: bytes | None = None) -> bytes:
        msg = self._message(text, reply)
        self.group(gid)
        if reply:
            self.repo.dm._target(gid, reply)
        return self.repo.dm.send_to(gid, msg)

    def group_add(self, gid: str, iid: bytes):
        self.group(gid)
        self.repo.dm.group_add(gid, iid)

    def group_remove(self, gid: str, iid: bytes):
        self.group(gid)
        self.repo.dm.group_remove(gid, iid)

    def leave_group(self, gid: str):
        self.group(gid)
        self.repo.dm.group_leave(gid)

    def group_messages(self, gid: str) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "from", "edited", "deleted",
        "reactions", "reply"} or {"id", "at", "notice"}], oldest first."""
        out = []
        for x in self.repo.dm.messages(gid):
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append(self._shown(x))
            elif t == MLS_MEMBERS:
                out.append({"id": x["id"], "at": x["at"], "notice": self._members_notice(x["inner"])})
        return out

    def _members_notice(self, inner: dict) -> str:
        def names(ids):
            return ", ".join(self.people.name(i) or "someone" for i in ids if i != self.me)

        added, removed = inner.get("added", []), inner.get("removed", [])
        parts = []
        if self.me in added:
            parts.append("you joined" + (f", with {names(added)}" if names(added) else ""))
        elif added:
            parts.append(f"{names(added)} joined")
        if self.me in removed:
            parts.append("you're no longer in the group")
        elif removed:
            parts.append(f"{names(removed)} left")
        return "; ".join(parts).capitalize()

