"""Group chats on circles (design C.C.6): a chat group whose messages are
records sealed to a circle (one AEAD each, up to 500 members, no sessions
between devices), its key changing daily by default.

Messages, replies and images are as in other groups; an edit is an edit of
the message's own record and a delete deletes it (its sealed images too);
a reaction is a record of its own. A group's id is "circle-" + the circle's.
"""

from __future__ import annotations

from coulomb.circle import CircleError
from microblog.schema import REACTION_MAX

PREFIX = "circle-"
REACT = "chat.reaction@1"  # {"to": message entity id, "key"}


def circle_of(gid) -> bytes | None:
    if isinstance(gid, str) and gid.startswith(PREFIX):
        try:
            cid = bytes.fromhex(gid[len(PREFIX):])
        except ValueError:
            return None
        return cid if len(cid) == 16 else None
    return None


class CircleChats:
    def __init__(self, chat):
        self.chat = chat

    @property
    def circles(self):
        return self.chat.repo.circles

    def _c(self, gid: str) -> bytes:
        cid = circle_of(gid)
        if cid is None or not any(c["cid"] == cid and c["status"] == "in" for c in self.circles.list()):
            raise ValueError("no such group (or you're no longer in it)")
        return cid

    def joined(self) -> list[dict]:
        return [c for c in self.circles.list() if c["kind"] == "chat" and c["status"] == "in"]

    # --- groups -----------------------------------------------------------------------------

    def group(self, gid: str) -> dict:
        r = self.circles.roster(self._c(gid))
        return {"id": gid, "name": r["name"], "members": r["members"], "kind": "circle", "code": None,
                "admins": r["admins"], "rotate": r["rotate"],
                "space": r["kind"] == "posts"}  # (a circle's own chat, shown in its space)

    def groups(self) -> list[dict]:
        out = []
        for c in self.joined():
            gid = PREFIX + c["cid"].hex()
            items = self.items(gid)
            out.append({**self.group(gid), "at": max((x["at"] for x in items), default=0),
                        "last": self.chat._last(items), "unread": self.unread(gid)})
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

    # --- messages ---------------------------------------------------------------------------

    def items(self, gid: str) -> list[dict]:
        """Messages folded as `Messenger.messages` folds a conversation's."""
        from .app import MESSAGE

        out, by_ref, reacts = [], {}, []
        for r in self.circles.records(self._c(gid)):
            t = r["inner"]["type"]
            if t == MESSAGE:
                y = {"id": r["id"], "ref": r["id"], "from": r["author"], "at": r["created"] or 0,
                     "inner": r["inner"], "edited": r["edited"] if r["edited"] != r["created"] else None,
                     "deleted": False, "reactions": {}}
                out.append(y)
                by_ref[r["id"]] = y
            elif t == REACT:
                reacts.append(r)
        for r in reacts:
            y, key = by_ref.get(r["inner"].get("to")), r["inner"].get("key")
            if y and isinstance(key, str) and 0 < len(key) <= REACTION_MAX:
                who = y["reactions"].setdefault(key, [])
                if r["author"] not in who:
                    who.append(r["author"])
        for y in out:
            rp = y["inner"].get("reply")
            if isinstance(rp, bytes) and rp in by_ref:
                y["reply_to"] = by_ref[rp]
        return out

    def notices(self, gid: str) -> list[dict]:
        """Who joined and left, as the other groups' notices."""
        return [{"id": b"n%d" % i, "at": x["at"], "notice": self.chat._members_notice(x)}
                for i, x in enumerate(self.circles.changes(self._c(gid)))]

    def find(self, gid: str, ref: bytes) -> dict | None:
        return next((x for x in self.items(gid) if x["ref"] == ref), None)

    def send(self, gid: str, message: dict) -> bytes:
        return self.circles.seal(self._c(gid), message)

    def edit(self, gid: str, ref: bytes, text: str) -> bytes:
        x = self.find(gid, ref)
        if x is None or x["from"] != self.chat.me:
            raise ValueError("can only edit your own messages")
        return self.circles.edit(self._c(gid), ref, {**x["inner"], "text": text})

    def delete(self, gid: str, ref: bytes):
        x = self.find(gid, ref)
        if x is None or x["from"] != self.chat.me:
            raise ValueError("can only delete your own messages")
        self.chat.repo.delete(ref)
        for emb in x["inner"].get("embeds") or []:
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                self.chat.repo.erase_blob(emb["id"])

    def react(self, gid: str, ref: bytes, key: str, on: bool):
        cid = self._c(gid)
        if not (isinstance(key, str) and 0 < len(key) <= REACTION_MAX):
            raise ValueError("not a reaction")
        mine = [r["id"] for r in self.circles.records(cid, REACT)
                if r["author"] == self.chat.me and r["inner"].get("to") == ref and r["inner"].get("key") == key]
        if on:
            return mine[0] if mine else self.circles.seal(cid, {"type": REACT, "to": ref, "key": key})
        for eid in mine:
            self.chat.repo.delete(eid)
        return None

    # --- read marks (this device's) -----------------------------------------------------------

    def _reads(self) -> dict:
        return self.chat.repo.dm.st.setdefault("read", {})

    def mark_read(self, gid: str):
        at = max((x["at"] for x in self.items(gid)), default=0)
        if at > self._reads().get("g:" + gid, 0):
            self._reads()["g:" + gid] = at
            self.chat.repo.dm.save()

    def unread(self, gid: str) -> int:
        mark = self._reads().get("g:" + gid, 0)
        return sum(1 for x in self.items(gid) if x["at"] > mark and x["from"] != self.chat.me)

    def mark(self) -> tuple:
        out = []
        for c in self.joined():
            rs = self.circles.records(c["cid"])
            out.append((c["cid"], len(rs), max((r["edited"] or 0 for r in rs), default=0)))
        return tuple(out)

    def peers(self) -> set[bytes]:
        out = set()
        for c in self.joined():
            out |= set(self.circles.roster(c["cid"])["members"])
        return out
