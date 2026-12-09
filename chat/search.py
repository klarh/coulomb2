"""Search on this device (design C.B.7): messages, circle records and the
rooms it's in, each from an index this device keeps of what it holds
(nothing it holds is searchable anywhere else: messages and circles are
sealed end to end). The indexes are background rules of chat's engine
(`chat.history`: chat.words, circle.words, room.words), in the items'
file; this module keeps the device's choice of what they hold, and asks
them.

Another of the identity's devices can search for this one (`ask`,
`answer`): a phone with a small index asks a laptop that keeps everything.
The search goes sealed to that device's delivery key, through the
identity's inbox service (`relay`: it sees two of the identity's devices
pass a sealed note), and the answer comes back sealed the same way. A
device answers only the identity's devices trusted with the box, and only
if it chose to (`answer`).

What's indexed is this device's choice (`policy`), since what fits differs
from phone to laptop: which of the three, how far back (`days`), and how
much room it may take (`max_mb`). Past that, the oldest leave first, and
nothing older is indexed again until the limit moves. The choice is kept
in the items' file: it's this device's, not the identity's.
"""

from __future__ import annotations

import os
import sqlite3
import time

from coulomb.box import open_on_device, seal_to_device
from coulomb.codec import decode, encode
from coulomb.circle import APP as CIRCLE
from coulomb.ids import b32, identity_text, object_text, unb32
from coulomb.words import matches, query_terms

from .history import WORDS
from .rooms import _room_of

POLICY = "chat.search.device"  # items config: what this device chose (`DEFAULT`'s keys) and "size_floor"
DEFAULT = {"messages": True, "circles": True, "rooms": True, "days": None, "max_mb": 200,
           "remote": None,  # (another device that searches for this one: its wid, as text)
           "answer": True}  # (search for the identity's other devices trusted with the box)
TEXT_MAX = 600  # characters of a result sent back
DAYS = (None, 365, 90, 30)  # (choices: everything, a year, ...)
MAX_MB = (None, 1000, 200, 50, 10)
ROW_BYTES = 40  # (about what a word row costs, with its share of the b-tree)
BACKLOG = 500  # (index entries built at most per step of `upkeep`; records dropped per step of the size limit)
DAY_MS = 86_400_000


def _text(inner: dict) -> str:
    t = inner.get("text")
    return t if isinstance(t, str) else ""


class Search:
    default = DEFAULT  # (a device may start smaller: the browser device's state is uploaded)

    def __init__(self, chat):
        self.chat, self.repo = chat, chat.repo
        self._answers = {}  # (ask id -> its answer, until taken)

    # --- the policy ----------------------------------------------------------------------

    @property
    def usable(self) -> bool:
        repo = self.repo
        return not repo.box_refused() and repo.private_unlocked

    def close(self):
        pass

    def _kept(self) -> dict:
        items = self.repo.items
        got = items.config(POLICY)
        if got is None:
            got = self._carried() or {}
            items.set_config(POLICY, got)
            st = self.repo.store
            if st.consumer_rev("search") is not None:  # (the older index's place in the log: it held back pruning)
                with st.tx():
                    st.drop_consumer("search")
        return got

    def _carried(self) -> dict | None:
        """The policy kept by an older device in `search.sqlite` (its index goes: built again by rules)."""
        repo = self.repo
        if repo.path is None:
            return None
        path = repo.private_path("search.sqlite")
        if not path.exists():
            return None
        out = {}
        try:
            db = sqlite3.connect(str(path))
            try:
                for k, v in db.execute("SELECT k, v FROM meta WHERE k IN ('policy', 'size_floor')"):
                    got = decode(v)
                    if k == "policy" and isinstance(got, dict):
                        out.update({x: got[x] for x in DEFAULT if x in got})
                    elif k == "size_floor" and isinstance(got, int):
                        out["size_floor"] = got
            finally:
                db.close()
        except sqlite3.Error:
            pass
        for f in path.parent.glob("search.sqlite*"):
            f.unlink()
        return out

    def policy(self) -> dict:
        if not self.usable:
            return dict(self.default)
        return {**self.default, **{k: v for k, v in self._kept().items() if k in DEFAULT}}

    def _size_floor(self) -> int:
        return int(self._kept().get("size_floor", 0))

    def _keep(self, **changes):
        self.repo.items.set_config(POLICY, {**self._kept(), **changes})

    def set_policy(self, **changes) -> dict:
        """Change what this device indexes; what's no longer wanted leaves now."""
        if not self.usable:
            raise ValueError("this device doesn't hold the messages")
        old = self.policy()
        new = {**old, **{k: v for k, v in changes.items() if k in DEFAULT}}
        for k in ("messages", "circles", "rooms", "answer"):
            new[k] = bool(new[k])
        if new["remote"] is not None and new["remote"] not in {d["wid"] for d in self.hosts()}:
            raise ValueError("not one of your devices that can read messages")
        for k in ("days", "max_mb"):
            if new[k] is not None:
                new[k] = int(new[k])
                if new[k] <= 0:
                    raise ValueError(f"{k}: a positive number, or none")
        size_floor = self._size_floor()
        if (new["max_mb"] or 0) > (old["max_mb"] or 0) or new["max_mb"] is None or \
                (new["days"] or 10**9) > (old["days"] or 10**9):
            size_floor = 0  # (room again: index back down to the new limit)
        self._keep(**new, size_floor=size_floor)
        self.upkeep()
        return new

    def floor(self, policy: dict | None = None) -> int:
        """The time below which nothing is indexed: `days` back, or what the size limit left."""
        p = policy or self.policy()
        by_days = int(self.repo.clock()) - p["days"] * DAY_MS if p["days"] else 0
        return max(by_days, self._size_floor())

    def _apply(self, p: dict):
        self.chat.history.set_search(self.floor(p), **{k: p[k] for k in WORDS})

    def usage(self) -> dict:
        """{"bytes" (about), "policy"}."""
        if not self.usable:
            return {"bytes": 0, "policy": self.policy()}
        return {"bytes": self.chat.history.index_rows() * ROW_BYTES, "policy": self.policy()}

    # --- keeping it -----------------------------------------------------------------------

    def upkeep(self, budget_s: float = 0.5):
        """(After each sync.) The policy applied, then some of what waits to
        be indexed, then the size limit."""
        if not self.usable:
            return
        p = self.policy()
        history = self.chat.history
        self._apply(p)
        deadline = time.monotonic() + budget_s
        while history.upkeep(BACKLOG) and time.monotonic() < deadline:
            pass
        self._limit(p)

    def _limit(self, p: dict):
        """Over `max_mb`: the oldest leave (every source, by time) until it fits."""
        if not p["max_mb"]:
            return
        history = self.chat.history
        budget = p["max_mb"] * 1_000_000
        for _ in range(64):
            if history.index_rows() * ROW_BYTES <= budget:
                return
            nth = history.nth_oldest(BACKLOG)
            if nth is None:
                return
            self._keep(size_floor=max(nth + 1, self._size_floor()))
            self._apply(p)

    # --- searching ------------------------------------------------------------------------

    def results(self, q: str, limit: int = 20, before: tuple[int, bytes] | None = None) \
            -> tuple[list[dict], tuple[int, bytes] | None]:
        """`find`, as the UI shows it (and another device can be sent):
        [{"kind": "person" | "group" | "circle" | "room", "id" (what opens
        it, as text), "name", "text", "at", "mine", "place" ((at, key): its
        place in this order), "open" (its place in its chat, as text, or
        None)}]."""
        got, more = self.find(q, limit, before)
        chat = self.chat
        names = {c["peer"]: c["name"] for c in chat.conversations()} | {g["id"]: g["name"] for g in chat.groups()}
        out = []
        for x in got:
            r = {"text": x["text"][:TEXT_MAX], "at": x["at"], "mine": x["from"] == self.repo.iid,
                 "place": list(x["place"]), "open": f"{x['at']}.{x['id'].hex()}"}
            if x["source"] == "message":
                conv = x["conv"]
                r |= {"kind": "person" if isinstance(conv, bytes) else "group",
                      "id": identity_text(conv) if isinstance(conv, bytes) else conv, "name": names.get(conv, "")}
            elif x["source"] == "circle" and x["circle_kind"] == "chat":
                r |= {"kind": "group", "id": "circle-" + x["circle"].hex(), "name": x["circle_name"]}
            elif x["source"] == "circle":
                r |= {"kind": "circle", "id": x["circle"].hex(), "name": x["circle_name"], "open": None}
            else:
                r |= {"kind": "room", "id": object_text(x["room"]), "name": x["room_name"]}
            out.append(r)
        return out, more

    # --- searching on another device ------------------------------------------------------

    def hosts(self) -> list[dict]:
        """The identity's other active devices trusted with the box (that can
        search for this one): [{"wid" (text), "label"}]."""
        me = self.repo.keys.get("wid")
        return [{"wid": b32(w), "label": g.get("label", "")} for w, g in self.repo.authority.writers.items()
                if w != me and g.get("end") is None and g.get("box", True) is not False]

    def _inbox(self) -> dict | None:
        return self.repo.authority.service("inbox")

    def _seal_to(self, wid: bytes, note: dict) -> bytes | None:
        dbox = self.repo._device_dboxes(trusted=True).get(wid)
        if dbox is None:
            return None
        return encode(seal_to_device("search", self.repo.iid, wid, dbox, note))

    def _open(self, data: bytes) -> dict | None:
        try:
            return open_on_device("search", self.repo.iid, self.repo.keys["wid"], self.repo.keys["dbox"], decode(data))
        except Exception:  # noqa: BLE001 -- (anything that doesn't open: dropped)
            return None

    def ask(self, q: str, limit: int = 20, before: tuple[int, bytes] | None = None) -> bytes:
        """Ask the device this one searches on (`remote`); returns the ask's
        id, for `answer_to`. Raises ValueError if it can't be asked."""
        p, inbox = self.policy(), self._inbox()
        if not p["remote"] or inbox is None:
            raise ValueError("no device to search on")
        to, rid = unb32(p["remote"]), os.urandom(16)
        data = self._seal_to(to, {"t": "ask", "id": rid, "q": q[:200], "limit": min(int(limit), 50),
                                  "before": list(before) if before else None})
        if data is None:
            raise ValueError("that device's keys aren't here yet")
        self.repo.dm._own(inbox, "relay", {"to": to, "data": data})
        return rid

    def collect(self) -> int:
        """Notes from the identity's other devices: asks are answered (if this
        device answers), answers kept for `answer_to`. Returns how many came."""
        inbox = self._inbox()
        if inbox is None or not self.usable:
            return 0
        notes = self.repo.dm._own(inbox, "collect")
        trusted = {unb32(d["wid"]) for d in self.hosts()}
        for n in notes:
            if n.get("from") not in trusted:
                continue  # (a device not trusted with the box searches nothing here)
            note = self._open(n.get("data") or b"")
            if not isinstance(note, dict):
                continue
            if note.get("t") == "answer" and isinstance(note.get("id"), bytes):
                self._answers[note["id"]] = note
            elif note.get("t") == "ask" and self.policy()["answer"]:
                self._answer(n["from"], note)
        return len(notes)

    def _answer(self, to: bytes, note: dict):
        before = note.get("before")
        try:
            got, more = self.results(str(note.get("q", "")), int(note.get("limit") or 20),
                                     (int(before[0]), bytes(before[1])) if before else None)
        except (ValueError, TypeError, IndexError):
            got, more = [], None
        data = self._seal_to(to, {"t": "answer", "id": note.get("id"), "results": got,
                                  "more": list(more) if more else None})
        if data is not None:
            self.repo.dm._own(self._inbox(), "relay", {"to": to, "data": data})

    def answer_to(self, rid: bytes) -> dict | None:
        """{"results", "more"} for an ask, once its answer came (`collect`)."""
        got = self._answers.pop(rid, None)
        if got is None:
            return None
        return {"results": got.get("results") or [], "more": tuple(got["more"]) if got.get("more") else None}

    def find(self, q: str, limit: int = 20, before: tuple[int, bytes] | None = None) \
            -> tuple[list[dict], tuple[int, bytes] | None]:
        """Messages, circle records and room messages with every word of `q`,
        as they read now, newest first: ([{"source": "message" | "circle" |
        "room", "place", "at", "text", "from", ...}], the `before` for more)."""
        terms = query_terms(q)
        if not self.usable or not terms:
            return [], None
        p, history = self.policy(), self.chat.history
        checks = {}
        if p["messages"]:
            hit = history.message_hit(terms)

            def message(at, hid, v, has):
                x = hit(at, hid, v, has)
                return x and {**x, "source": "message", "text": _text(x["inner"])}

            checks[WORDS["messages"]] = message
        if p["circles"]:
            checks[WORDS["circles"]] = self._circle_hit(terms)
        if p["rooms"]:
            checks[WORDS["rooms"]] = self._room_hit(terms)
        return history.search_words(terms, checks, limit, before)

    def _circle_hit(self, terms):
        items = self.repo.items
        circles = {c["cid"]: c for c in self.repo.circles.list()}

        def check(at, hid, _v, has):
            x = items.get_hashed(hid, CIRCLE)
            c = circles.get(x["circle"]) if x is not None else None
            if c is None or c["status"] != "in" or not has(x["id"]) or not matches(terms, _text(x["inner"])):
                return None
            return {"source": "circle", "circle": c["cid"], "circle_kind": c["kind"], "circle_name": c["name"],
                    "id": x["id"], "from": x["from"], "at": x["at"], "text": _text(x["inner"])}

        return check

    def _room_hit(self, terms):
        rooms = self.chat.rooms
        joined = rooms.joined()

        def check(at, hid, eid, has):
            e = self.repo.store.entity(eid) if isinstance(eid, bytes) else None
            rid = _room_of(e.record) if e is not None and e.live and e.record else None
            m = rooms.message(rid, eid) if rid in joined and has(eid) else None
            if m is None or not matches(terms, m["text"]):
                return None
            room = rooms.room(rid) or {}
            return {"source": "room", "room": rid, "room_name": room.get("name", ""), "id": eid,
                    "from": m["from"], "at": m["at"], "text": m["text"]}

        return check
