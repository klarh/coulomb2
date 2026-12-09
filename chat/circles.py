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
            raise ValueError("no such group, or you're no longer in it")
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
        out, h = [], self.chat.history
        for c in self.joined():
            gid = PREFIX + c["cid"].hex()
            x = h.circle_latest(c["cid"])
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

    # --- messages ---------------------------------------------------------------------------

    def items(self, gid: str) -> list[dict]:
        """Every message, folded as `chat.history` folds a conversation's."""
        return [x for x in self.page(gid, None)[0] if "notice" not in x]

    def page(self, gid: str, limit: int | None = 50, before: tuple | None = None,
             after: tuple | None = None) -> tuple[list[dict], bool]:
        """(the newest `limit` messages older than `before` ((at, id)), with
        their reactions and the joins and leaves in their span, oldest first;
        whether older messages exist)."""
        shown, more = self.chat.history.circle_page(self._c(gid), limit, before, after)
        if shown:
            lo, hi = (shown[0]["at"] if more else 0), (before[0] if before else None)
            shown += [n for n in self.notices(gid) if n["at"] >= lo and (hi is None or n["at"] < hi)]
        return sorted(shown, key=lambda x: x["at"]), more

    def notices(self, gid: str) -> list[dict]:
        """Who joined and left, as the other groups' notices."""
        return [{"id": b"n%d" % i, "at": x["at"], "notice": self.chat._members_notice(x)}
                for i, x in enumerate(self.circles.changes(self._c(gid)))]

    def find(self, gid: str, ref: bytes) -> dict | None:
        return self.chat.history.circle_find(self._c(gid), ref)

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
        mine = [r["id"] for r in self.chat.history.circle_reactions(cid, ref)
                if r["from"] == self.chat.me and r["key"] == key]
        if on:
            return mine[0] if mine else self.circles.seal(cid, {"type": REACT, "to": ref, "key": key})
        for eid in mine:
            self.chat.repo.delete(eid)
        return None

    # --- read marks (this device's) -----------------------------------------------------------

    def mark_read(self, gid: str):
        x = self.chat.history.circle_latest(self._c(gid))
        self.chat.history.set_read_mark(gid, x["at"] if x else 0)

    def unread(self, gid: str) -> int:
        return self.chat.history.circle_unread(self._c(gid), gid)

    def mark(self) -> tuple:
        # (any change to the store: a circle's records, or their edits; cheap, if sometimes early)
        return (len(self.joined()), self.chat.repo.store.change_seq())

    def peers(self) -> set[bytes]:
        out = set()
        for c in self.joined():
            out |= set(self.circles.roster(c["cid"])["members"])
        return out
