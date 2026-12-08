"""Search on this device (design C.B.7): messages, circle posts and the
rooms it's in, each from an index this device keeps of what it holds
(nothing it holds is searchable anywhere else: messages and circles are
sealed end to end).

  * messages: the history's own index (`coulomb.dmlog`);
  * circle posts and rooms: `coulomb.wordindex`, fed from the store's
    change log (a consumer: what changed since the last round), and from
    what was there before, a batch a round.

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
in the index's file: it's this device's, not the identity's.
"""

from __future__ import annotations

import os
import time

from coulomb import hpke
from coulomb.box import SEALED
from coulomb.codec import decode, encode
from coulomb.ids import (
    b32,
    entity_of_key,
    identity_text,
    object_text,
    prefix_range,
    unb32,
)
from coulomb.index import time_prefix
from coulomb.wordindex import WordIndex
from coulomb.words import matches, query_terms

from .rooms import SAY, _room_of

CONSUMER = "search"
KINDS = {"circles": 1, "rooms": 2}
DEFAULT = {"messages": True, "circles": True, "rooms": True, "days": None, "max_mb": 200,
           "remote": None,  # (another device that searches for this one: its wid, as text)
           "answer": True}  # (search for the identity's other devices trusted with the box)
ASK_INFO = b"coulomb-search/v1"
TEXT_MAX = 600  # characters of a result sent back
DAYS = (None, 365, 90, 30)  # (choices: everything, a year, ...)
MAX_MB = (None, 1000, 200, 50, 10)
ROW_BYTES = 40  # (about what a word row costs, with its share of the b-tree)
FEED_MAX = 2000
BACKLOG = 500
DAY_MS = 86_400_000


def _text(inner: dict) -> str:
    t = inner.get("text")
    return t if isinstance(t, str) else ""


class Search:
    default = DEFAULT  # (a device may start smaller: the browser device's state is uploaded)

    def __init__(self, chat):
        self.chat, self.repo = chat, chat.repo
        self._ix: WordIndex | None = None
        self._answers = {}  # (ask id -> its answer, until taken)

    # --- the index and its policy ---------------------------------------------------------

    @property
    def usable(self) -> bool:
        repo = self.repo
        return not repo.box_refused() and repo.private_unlocked

    @property
    def ix(self) -> WordIndex:
        if self._ix is not None and self._ix.path and not self._ix.path.exists():
            self.close()  # (dropped with the private tier: C.K.2)
        if self._ix is None:
            repo = self.repo
            path = repo.private_path("search.sqlite") if repo.path is not None else None
            self._ix = WordIndex(path, repo.dm.st["hk"], repo.private_vault)
        return self._ix

    def close(self):
        if self._ix is not None:
            self._ix.close()
            self._ix = None

    def policy(self) -> dict:
        if not self.usable:
            return dict(self.default)
        return {**self.default, **(self.ix.get("policy") or {})}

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
        for k, allowed in (("days", DAYS), ("max_mb", MAX_MB)):
            if new[k] is not None:
                new[k] = int(new[k])
                if new[k] <= 0:
                    raise ValueError(f"{k}: a positive number, or none")
        ix, log = self.ix, self.repo.dm.log
        ix.set("policy", new)
        if (new["max_mb"] or 0) > (old["max_mb"] or 0) or new["max_mb"] is None or \
                (new["days"] or 10**9) > (old["days"] or 10**9):
            ix.set("size_floor", 0)  # (room again: index back down to the new limit)
            self._rewalk()
        if not new["messages"]:
            log.unindex_all()
        elif not old["messages"]:
            self._rewalk()
        for name, kind in KINDS.items():
            if not new[name]:
                ix.drop_kind(kind)
            elif not old[name]:
                self._rewalk()
        self.upkeep()
        return new

    def _rewalk(self):
        """Walk what's held again (for what's wanted now and wasn't)."""
        self.ix.set("back", {})
        log = self.repo.dm.log
        log._set_below(log.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM items").fetchone()[0])

    def floor(self, policy: dict | None = None) -> int:
        """The time below which nothing is indexed: `days` back, or what the size limit left."""
        p = policy or self.policy()
        by_days = int(self.repo.clock()) - p["days"] * DAY_MS if p["days"] else 0
        return max(by_days, self.ix.get("size_floor", 0))

    def usage(self) -> dict:
        """{"bytes" (about), "policy"}."""
        if not self.usable:
            return {"bytes": 0, "policy": self.policy()}
        return {"bytes": (self.ix.rows() + self.repo.dm.log.index_rows()) * ROW_BYTES, "policy": self.policy()}

    # --- keeping it -----------------------------------------------------------------------

    def upkeep(self, budget_s: float = 0.5):
        """(After each sync.) What changed, then some of what was there
        before, then the size limit."""
        if not self.usable:
            return
        p = self.policy()
        log, floor = self.repo.dm.log, self.floor(p)
        log.indexing, log.floor = p["messages"], floor
        if floor:
            log.unindex_before(floor)
            self.ix.drop_before(floor)
        self._feed(p, floor)
        deadline = time.monotonic() + budget_s
        if p["messages"]:
            while log.index_backlog(BACKLOG) and time.monotonic() < deadline:
                pass
        while self._backlog(p, floor) and time.monotonic() < deadline:
            pass
        self._limit(p)

    def _wanted(self, e, p: dict) -> tuple[int, int, str] | None:
        """(kind, at, text) of a record to index, or None."""
        if not (e and e.live and e.record):
            return None
        if e.type == SEALED and p["circles"] and "circle" in (e.record.get("seal") or {}):
            got = self.repo.circles.find(e.id)
            return (KINDS["circles"], e.created or 0, _text(got[1]["inner"])) if got else None
        if e.type == SAY and p["rooms"]:
            rid = _room_of(e.record)
            if rid is not None and rid in self.chat.rooms.joined():
                return KINDS["rooms"], e.created or 0, _text(e.record)
        return None

    def _index(self, eid: bytes, p: dict, floor: int):
        got = self._wanted(self.repo.store.entity(eid), p)
        if got is None or got[1] < floor or not got[2]:
            self.ix.drop(eid)
        else:
            self.ix.put(got[0], eid, got[1], got[2])

    def _feed(self, p: dict, floor: int):
        st = self.repo.store
        rev = st.consumer_rev(CONSUMER)
        if rev is None:  # (the first round: what's held is walked by `_backlog`)
            with st.tx():
                st.set_consumer_rev(CONSUMER, st.change_seq())
            return
        if not (p["circles"] or p["rooms"]):
            with st.tx():
                st.set_consumer_rev(CONSUMER, st.change_seq())  # (nothing to index: don't hold the log back)
            return
        while True:
            rows = st.q("SELECT rev, key FROM changes WHERE rev>? AND kind='entity' ORDER BY rev LIMIT ?", rev,
                        FEED_MAX)
            for eid in dict.fromkeys(k for _, k in rows):
                self._index(eid, p, floor)
            if len(rows) < FEED_MAX:
                break
            rev = rows[-1][0]
        with st.tx():
            st.set_consumer_rev(CONSUMER, st.change_seq())

    def _backlog(self, p: dict, floor: int) -> bool:
        """Index a batch of records held from before; whether more are left."""
        back = self.ix.get("back") or {}
        types = ([SEALED] if p["circles"] else []) + ([SAY] if p["rooms"] else [])
        for t in types:
            done = back.get(t)
            if done is True:
                continue
            lo, hi = prefix_range(time_prefix(t))
            got = self.repo.store.range("time", done + b"\0" if done else lo, hi, limit=BACKLOG)
            for k, _ in got:
                self._index(entity_of_key(k), p, floor)
            back[t] = got[-1][0] if len(got) == BACKLOG else True
            self.ix.set("back", back)
            return True
        return False

    def _limit(self, p: dict):
        """Over `max_mb`: the oldest leave (both indexes, by time) until it fits."""
        if not p["max_mb"]:
            return
        log, ix = self.repo.dm.log, self.ix
        budget = p["max_mb"] * 1_000_000
        for _ in range(64):
            if (ix.rows() + log.index_rows()) * ROW_BYTES <= budget:
                return
            cands = [a for a in (log.oldest_indexed(BACKLOG), ix.oldest(BACKLOG)) if a is not None]
            if not cands:
                return
            floor = min(cands) + 1
            ix.set("size_floor", max(floor, ix.get("size_floor", 0)))
            log.unindex_before(floor)
            ix.drop_before(floor)
            log.floor = max(log.floor, floor)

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
        nonce = os.urandom(16)
        info = ASK_INFO + self.repo.iid + wid + nonce
        enc, ct = hpke.seal(dbox, encode(note), info=info)
        return encode({"enc": enc, "ct": ct, "nonce": nonce})

    def _open(self, data: bytes) -> dict | None:
        try:
            box = decode(data)
            info = ASK_INFO + self.repo.iid + self.repo.keys["wid"] + box["nonce"]
            return decode(hpke.open(self.repo.keys["dbox"], box["enc"], box["ct"], info=info))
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
        """Messages, circle posts and room messages with every word of `q`,
        as they read now, newest first: ([{"source": "message" | "circle" |
        "room", "place", "at", "text", "from", ...}], the `before` for more)."""
        if not self.usable or not query_terms(q):
            return [], None
        p = self.policy()
        out: list[dict] = []
        more = False
        if p["messages"]:
            got, nxt = self.repo.dm.search(q, limit, before)
            out += [{**x, "source": "message", "text": _text(x["inner"])} for x in got]
            more = nxt is not None
        kinds = [k for name, k in KINDS.items() if p[name]]
        if kinds:
            got, nxt = self._records(q, kinds, limit, before)
            out += got
            more = more or nxt is not None
        out.sort(key=lambda x: x["place"], reverse=True)
        if len(out) > limit:
            out, more = out[:limit], True
        return out, (out[-1]["place"] if more and out else None)

    def _records(self, q: str, kinds: list[int], limit: int, before) -> tuple[list[dict], tuple | None]:
        terms = query_terms(q)
        out: list[dict] = []
        cursor = before
        while len(out) < limit:
            rows = self.ix.search(terms, kinds, limit * 2, cursor)
            if not rows:
                return out, None
            for place, kind, eid in rows:
                cursor = place
                x = self._check(kind, eid)
                if x is not None and matches(terms, x["text"]):
                    out.append({**x, "place": place})
                    if len(out) == limit:
                        return out, cursor
        return out, cursor

    def _check(self, kind: int, eid: bytes) -> dict | None:
        """The record as it reads now (opened, not deleted, not hidden)."""
        if kind == KINDS["circles"]:
            got = self.repo.circles.find(eid)
            if got is None:
                return None
            cid, rec = got
            c = next((c for c in self.repo.circles.list() if c["cid"] == cid), None)
            if c is None or c["status"] != "in":
                return None
            return {"source": "circle", "circle": cid, "circle_kind": c["kind"], "circle_name": c["name"],
                    "id": eid, "from": rec["author"], "at": rec["created"], "text": _text(rec["inner"])}
        e = self.repo.store.entity(eid)
        rid = _room_of(e.record) if e is not None and e.live and e.record else None
        m = self.chat.rooms.message(rid, eid) if rid is not None and rid in self.chat.rooms.joined() else None
        if m is None:
            return None
        room = self.chat.rooms.room(rid) or {}
        return {"source": "room", "room": rid, "room_name": room.get("name", ""), "id": eid, "from": m["from"],
                "at": m["at"], "text": m["text"]}
