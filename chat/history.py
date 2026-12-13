"""Chat's history as build rules (design C.X.5): what the core's private
items of messaging (`coulomb.items`, app "dm") mean, as indexes a sealed
engine keeps in the items' own file.

    chat.ref      (conv, ref, at, id)        each item with a ref
    chat.ctl      (conv, target, at, id)     reactions, edits and deletions, by target
    chat.msg      (conv, at, id) -> folded   each shown item, with its edits, reactions,
                                             deletion and the message it replies to
    chat.silent   (conv, at, id) -> item     items kept, not shown (group set-up...)
    chat.content  (conv, at, id)             shown messages (not notices)
    chat.unread   (conv, at, id)             others' messages, not deleted
    chat.last     (conv, at, id)             every item: a conversation's latest time
    chat.listed   (conv, at, id)             what moves a conversation up the list
    chat.threads  (at, conv)                 one row per conversation, at its newest listed item
    chat.requests (conv, at, id)             messages from people not followed
    chat.words    (word prefix, at, id)      search: each message's text as it reads now

and of circle chats (C.C.6), over the circle records the core opened (app "circle"):

    circle.react  (circle, target, at, id)   reactions
    circle.msg    (circle, at, id) -> shown  each message, with its reactions and what it replies to
    circle.unread (circle, at, id)           others' messages
    circle.words  (word prefix, at, id)      search: circle chats' messages (chat's own: not other parts' circle records)

and the search of rooms (their rules: `chat.rooms`):

    room.words    (word prefix, at, id) -> id   each message's text, as the room shows it

What a view shows comes from queries of these maps (`page`, `unread`,
`conversations`, `search`): each reads what it returns, however long the
history. Read marks are this device's, kept as a set in the items file.

Search (C.B.7) follows the device's policy (`set_search`): which of
messages, circle records and rooms are indexed, and the time below which
nothing is (`floor`). The word rules read it lazily, so a change moves only
the entries it concerns.
"""

from __future__ import annotations

from coulomb.circle import APP as CIRCLE
from coulomb.derive import Engine, Entities, Groups, Items
from coulomb.dm import (
    APP,
    CIRCLE_INVITE,
    CONTROL,
    CONTROL_ROW,
    EDIT,
    FIXED,
    GROUP,
    MLS_REJOIN,
    MLS_WELCOME,
    NOT_CONTENT,
    REACT,
    REACTION_MAX,
    RESEND,
    RESET,
    RETRACT,
    SHOWN,
    SILENT,
    item_kind,
)
from coulomb.ids import ckey, entity_of_key, prefix_range, unckey
from coulomb.index import links_prefix, time_prefix
from coulomb.items import scrub
from coulomb.words import PREFIX, checked, matches, query_terms, word_keys

from .app import MESSAGE
from .circles import REACT as CIRCLE_REACT
from .rooms import SAY, _room_of
from .rooms import rules as room_rules

NS = "chat"
NOT_LISTED = (RESET, RESEND, MLS_REJOIN, GROUP, MLS_WELCOME, CIRCLE_INVITE, *CONTROL)
READ = "chat.read"  # the set of read marks: conversation -> at (8 bytes)
SEARCH = "chat.search"  # config: {"messages", "circles", "rooms": indexed?, "floor"}
WORDS = {"messages": "chat.words", "circles": "circle.words", "rooms": "room.words"}  # (search: each source's map)
BUILD = 500  # background index memos a query builds at most first (search: new messages)


def item_text(x: dict) -> str:
    """The searchable text of an item (a message's, as folded)."""
    t = (x.get("inner") or {}).get("text")
    return t if isinstance(t, str) else ""


# --- the rules ----------------------------------------------------------------------------------


def fold(ctx, x: dict, replies: bool = True) -> dict:
    """An item with the reactions, edits and deletions aimed at it applied
    (and, `replies`, the item it replies to, folded itself)."""
    y = {**x, "reactions": {}}
    ref = x.get("ref")
    if ref is not None:
        reacts, edits, gone = {}, [], []
        for _, c in ctx.scan("chat.ctl", (x["conv"], ref)):
            t, inner = c["inner"]["type"], c["inner"]
            if t == REACT:
                key = inner.get("key")
                if isinstance(key, str) and 0 < len(key) <= REACTION_MAX:
                    k = (c["from"], key)
                    if k not in reacts or (c["at"], c["id"]) > reacts[k][:2]:
                        reacts[k] = (c["at"], c["id"], inner.get("on", True) is not False)
            elif t == EDIT:
                edits.append(c)
            elif t == RETRACT:
                gone.append(c)
        for c in edits:  # (in time order)
            fields = c["inner"].get("set")
            if y["from"] == c["from"] and not y.get("deleted") and isinstance(fields, dict):
                y["inner"] = {**y["inner"], **{k: v for k, v in fields.items() if k not in FIXED}}
                y["edited"] = c["at"]
        for c in gone:
            if y["from"] == c["from"]:
                scrub(y, c["at"])
        for (who, key), (_, _, on) in sorted(reacts.items(), key=lambda kv: kv[1][:2]):
            if on and not y.get("deleted"):
                y["reactions"].setdefault(key, []).append(who)
    if replies:
        r = y["inner"].get("reply")
        if isinstance(r, bytes):
            t = by_ref(ctx, x["conv"], r)
            if t is not None and item_kind(t) == SHOWN:
                y["reply_to"] = fold(ctx, t, False)
    return y


def by_ref(ctx, conv, ref: bytes) -> dict | None:
    rows = ctx.scan("chat.ref", (conv, ref), limit=1)
    return ctx.item(rows[0][1]["id"]) if rows else None


def rules(eng: Engine, me: bytes):
    dm = Items(APP)

    def item(ctx, iid):
        x = ctx.item(iid)
        return x if x is not None and "conv" in x else None

    @eng.index("chat.ref", dm)
    def ref_(ctx, iid):
        x = item(ctx, iid)
        if x is None or x.get("ref") is None:
            return []
        return [((x["conv"], x["ref"], x["at"], iid), {"id": iid})]

    @eng.index("chat.ctl", dm)
    def ctl(ctx, iid):
        x = item(ctx, iid)
        if x is None or item_kind(x) != CONTROL_ROW:
            return []
        return [((x["conv"], x["inner"]["to"], x["at"], iid),
                 {"id": iid, "from": x["from"], "at": x["at"], "inner": x["inner"]})]

    @eng.index("chat.msg", dm)
    def msg(ctx, iid):
        x = item(ctx, iid)
        if x is None or item_kind(x) != SHOWN:
            return []
        return [((x["conv"], x["at"], iid), fold(ctx, x))]

    @eng.index("chat.silent", dm)
    def silent(ctx, iid):
        x = item(ctx, iid)
        if x is None or item_kind(x) != SILENT:
            return []
        return [((x["conv"], x["at"], iid), {**x, "reactions": {}})]

    def content(x):
        return x is not None and item_kind(x) == SHOWN and x["inner"]["type"] not in NOT_CONTENT

    @eng.index("chat.content", dm)
    def content_(ctx, iid):
        x = item(ctx, iid)
        return [((x["conv"], x["at"], iid), None)] if content(x) else []

    @eng.index("chat.unread", dm)
    def unread(ctx, iid):
        x = item(ctx, iid)
        if not content(x) or not x.get("from") or x["from"] == me or x.get("deleted"):
            return []
        return [((x["conv"], x["at"], iid), None)]

    @eng.index("chat.last", dm)
    def last(ctx, iid):
        x = item(ctx, iid)
        return [((x["conv"], x["at"], iid), None)] if x is not None else []

    @eng.index("chat.listed", dm)
    def listed(ctx, iid):
        x = item(ctx, iid)
        if x is None or x["inner"]["type"] in NOT_LISTED:
            return []
        return [((x["conv"], x["at"], iid), {"conv": x["conv"], "at": x["at"]})]

    @eng.index("chat.threads", Groups("chat.listed", lambda v: (v["conv"],)))
    def threads(ctx, g):
        rows = ctx.scan("chat.listed", g, reverse=True, limit=1)
        if not rows:
            return []
        at = rows[0][1]["at"]
        return [((at, g[0]), {"conv": g[0], "at": at})]

    @eng.index("chat.requests", dm)
    def requests(ctx, iid):
        x = item(ctx, iid)
        return [((x["conv"], x["at"], iid), None)] if x is not None and x.get("request") else []

    @eng.index("chat.words", dm, background=True)
    def words(ctx, iid):
        p = _policy(ctx.config(SEARCH, None, lazy=True))
        x = item(ctx, iid)
        if not p["messages"] or not content(x) or x.get("deleted") or x["at"] < p.get("floor", 0):
            return []
        y = ctx.lookup("chat.msg", (x["conv"], x["at"], iid))
        if y is None or y.get("deleted"):
            return []
        return [((k, x["at"], iid), None) for k in sorted(word_keys(item_text(y)))]


def _policy(p: dict | None) -> dict:
    """The search policy as kept (an older one said only "on", of messages)."""
    p = p or {}
    return {"messages": bool(p.get("messages", p.get("on", True))), "circles": bool(p.get("circles", True)),
            "rooms": bool(p.get("rooms", True)), "floor": int(p.get("floor", 0))}


def search_rules(eng: Engine):
    @eng.index("circle.words", Items(CIRCLE), revision=1, background=True)  # (1: chat's messages only)
    def circle_words(ctx, iid):
        p = _policy(ctx.config(SEARCH, None, lazy=True))
        x = ctx.item(iid)
        text = x["inner"].get("text") if x is not None and x["inner"].get("type") == MESSAGE else None
        if not p["circles"] or not isinstance(text, str) or x["at"] < p["floor"]:
            return []
        return [((k, x["at"], iid), None) for k in sorted(word_keys(text))]

    @eng.index("room.words", Entities("links", links_prefix("room")), background=True)
    def room_words(ctx, eid):
        p = _policy(ctx.config(SEARCH, None, lazy=True))
        e = ctx.entity(eid)
        if not p["rooms"] or e is None or not e.live or e.type != SAY or not e.record or (e.created or 0) < p["floor"]:
            return []
        rid = _room_of(e.record)
        y = ctx.lookup("room.msg", (rid, e.created or 0, eid)) if rid is not None else None
        if y is None:
            return []
        return [((k, y["at"], eid), eid) for k in sorted(word_keys(y["text"]))]


def circle_shown(x: dict) -> dict:
    """An opened circle record as a chat shows it (folded as `page`'s items)."""
    return {"id": x["id"], "ref": x["id"], "from": x["from"], "at": x["at"], "inner": x["inner"],
            "edited": x.get("edited") if x.get("edited") != x["at"] else None, "deleted": False, "reactions": {}}


def circle_rules(eng: Engine, me: bytes):
    circle = Items(CIRCLE)

    @eng.index("circle.react", circle)
    def react(ctx, iid):
        x = ctx.item(iid)
        if x is None or x["inner"]["type"] != CIRCLE_REACT:
            return []
        to, key = x["inner"].get("to"), x["inner"].get("key")
        if not isinstance(to, bytes) or not (isinstance(key, str) and 0 < len(key) <= REACTION_MAX):
            return []
        return [((x["circle"], to, x["at"], iid), {"id": iid, "from": x["from"], "key": key})]

    @eng.index("circle.msg", circle)
    def msg(ctx, iid):
        x = ctx.item(iid)
        if x is None or x["inner"]["type"] != MESSAGE:
            return []
        y = circle_shown(x)
        for _, r in ctx.scan("circle.react", (x["circle"], iid)):
            who = y["reactions"].setdefault(r["key"], [])
            if r["from"] not in who:
                who.append(r["from"])
        rp = x["inner"].get("reply")
        if isinstance(rp, bytes):
            t = ctx.item(rp)
            if t is not None and t.get("circle") == x["circle"]:
                y["reply_to"] = circle_shown(t)
        return [((x["circle"], x["at"], iid), y)]

    @eng.index("circle.unread", circle)
    def unread(ctx, iid):
        x = ctx.item(iid)
        if x is None or x["inner"]["type"] != MESSAGE or x["from"] == me:
            return []
        return [((x["circle"], x["at"], iid), None)]


# --- one per repository -------------------------------------------------------------------------

def of(repo) -> History:
    """The history of `repo` (one object per repository: its state is in the items file).
    Kept on the repository itself: a table keyed weakly by it, whose value holds it, would
    never let either go."""
    h = getattr(repo, "_chat_history", None)
    if h is None:
        h = repo._chat_history = History(repo)
    return h


class History:
    def __init__(self, repo):
        self.repo = repo
        self._eng: Engine | None = None
        self._items = None

    @property
    def items(self):
        return self.repo.items

    @property
    def engine(self) -> Engine:
        """The private engine over the items (made again when they are: the private tier locked and opened)."""
        items = self.repo.items
        if self._eng is None or self._items is not items:
            eng = Engine(self.repo.store, ns=NS, book=items.book(), items=items)
            rules(eng, self.repo.iid)
            circle_rules(eng, self.repo.iid)
            room_rules(eng, self.repo.iid)
            search_rules(eng)
            self._eng, self._items = eng, items
            self._move_reads()
        return self._eng

    def built(self, budget: int = 0) -> Engine:
        """The engine, its indexes up to date (background ones: `budget` memos of them):
        circle records opened first (the core's, `Circles.opened`)."""
        eng = self.engine
        self.repo.circles.opened()
        eng.build(budget)
        return eng

    def version(self) -> int:
        """Changes when anything in the history does."""
        return self.items.change_seq()

    # --- pages ------------------------------------------------------------------------------

    def page(self, conv, limit: int | None = 50, before: tuple | None = None,
             after: tuple | None = None) -> tuple[list[dict], bool]:
        """(The newest `limit` shown items of `conv` older than `before` ((at,
        id) of an item: the oldest shown so far), none older than `after` (to
        refresh what's shown), oldest first, each folded: "edited" (time of
        the last edit), "deleted", "reactions" ({key: [identity]}) and
        "reply_to" (the item replied to, if held); whether older ones exist.)
        Costs what the page holds, however long the conversation."""
        eng = self.built()
        rows = eng.scan("chat.msg", (conv,), after=tuple(after) if after else None,
                        before=tuple(before) if before else None, reverse=True,
                        limit=None if limit is None else limit + 1)
        more = limit is not None and len(rows) > limit
        rows = rows[:limit] if limit is not None else rows
        if after is not None and not more:
            more = bool(eng.scan("chat.msg", (conv,), before=tuple(after), limit=1))
        items = [v for _, v in reversed(rows)]
        return self._with_devices(conv, items, before), more

    def messages(self, conv) -> list[dict]:
        """The whole conversation: `page`'s items and those kept only (group
        set-up...), oldest first."""
        eng = self.built()
        rows = eng.scan("chat.msg", (conv,)) + eng.scan("chat.silent", (conv,))
        rows.sort(key=lambda r: r[0])
        return self._with_devices(conv, [v for _, v in rows], None)

    def _with_devices(self, conv, items: list[dict], before) -> list[dict]:
        """Notices of devices the peer added within the span of `items`."""
        if not isinstance(conv, bytes) or not items:
            return items
        auth = self.repo.dm.authority(conv)
        lo, hi = items[0]["at"], before[0] if before is not None else None
        extra = []
        for wid, g in (auth.writers.items() if auth else ()):
            at = g.get("at", 0)
            if at > lo and (hi is None or at <= hi):
                extra.append({"id": wid, "conv": conv, "from": conv, "wid": wid, "at": at, "reactions": {},
                              "inner": {"type": "coulomb.dm-device@1", "label": g.get("label", "")}})
        if not extra:
            return items
        return sorted(items + extra, key=lambda x: x["at"])

    def find(self, conv, ref: bytes) -> dict | None:
        """One item of `conv` by its ref, folded (None: not held, or a reaction, edit or deletion)."""
        eng = self.built()
        rows = eng.scan("chat.ref", (conv, ref), limit=1)
        if not rows:
            return None
        x = self.items.get(rows[0][1]["id"], APP)
        if x is None:
            return None
        key = (conv, x["at"], x["id"])
        return eng.lookup("chat.msg", key) or eng.lookup("chat.silent", key)

    def latest(self, conv) -> dict | None:
        """The newest message of `conv` (not a notice), folded."""
        eng = self.built()
        rows = eng.scan("chat.content", (conv,), reverse=True, limit=1)
        return eng.lookup("chat.msg", rows[0][0]) if rows else None  # (the same key in both)

    def latest_at(self, conv) -> int:
        """The time of the newest item of `conv` (of any kind)."""
        rows = self.built().scan("chat.last", (conv,), reverse=True, limit=1)
        return unckey(rows[0][0])[1] if rows else 0

    def conversations(self) -> list[tuple[object, int]]:
        """[(peer or group id, latest at)], newest first."""
        return [(v["conv"], v["at"]) for _, v in self.built().scan("chat.threads", reverse=True)]

    def request(self, conv) -> bool:
        """Did a message of `conv` come as a request (from someone not followed)?"""
        return bool(self.built().scan("chat.requests", (conv,), limit=1))

    # --- circle chats ----------------------------------------------------------------------

    def circle_page(self, cid: bytes, limit: int | None = 50, before: tuple | None = None,
                    after: tuple | None = None) -> tuple[list[dict], bool]:
        """`page`, of a circle's chat."""
        eng = self.built()
        rows = eng.scan("circle.msg", (cid,), after=tuple(after) if after else None,
                        before=tuple(before) if before else None, reverse=True,
                        limit=None if limit is None else limit + 1)
        more = limit is not None and len(rows) > limit
        rows = rows[:limit] if limit is not None else rows
        if after is not None and not more:
            more = bool(eng.scan("circle.msg", (cid,), before=tuple(after), limit=1))
        return [v for _, v in reversed(rows)], more

    def circle_latest(self, cid: bytes) -> dict | None:
        rows = self.built().scan("circle.msg", (cid,), reverse=True, limit=1)
        return rows[0][1] if rows else None

    def circle_find(self, cid: bytes, eid: bytes) -> dict | None:
        """One record of a circle by its id (its reactions too, if it's a message)."""
        eng = self.built()
        x = self.items.get(eid, CIRCLE)
        if x is None or x["circle"] != cid:
            return None
        return eng.lookup("circle.msg", (cid, x["at"], eid)) or circle_shown(x)

    def circle_unread(self, cid: bytes, key) -> int:
        return self.built().count("circle.unread", (cid,), after=(self.read_mark(key) + 1,))

    def circle_reactions(self, cid: bytes, eid: bytes) -> list[dict]:
        """[{"id", "from", "key"}] aimed at a record of the circle."""
        return [v for _, v in self.built().scan("circle.react", (cid, eid))]

    # --- read marks (this device's) ------------------------------------------------------------

    def read_mark(self, key) -> int:
        self.engine  # noqa: B018 -- (marks from before moved first)
        v = self.items.mark_value(READ, key)
        return int.from_bytes(v, "big") if v else 0

    def set_read_mark(self, key, at: int) -> bool:
        if at <= self.read_mark(key):
            return False
        self.items.mark(READ, key, int(at).to_bytes(8, "big"))
        return True

    def _move_reads(self):
        """(Read marks from before: in messaging's sealed state.)"""
        dm = self.repo.dm
        reads = dm.st.pop("read", None)
        if not reads:
            return
        for k, at in reads.items():
            key = k[2:] if k.startswith("g:") else bytes.fromhex(k)
            self.set_read_mark(key, at)
        dm.save()

    def mark_read(self, conv, at: int | None = None):
        """Everything in `conv` up to `at` (default: all of it) is read, on this device."""
        self.set_read_mark(conv, self.latest_at(conv) if at is None else at)

    def unread(self, conv) -> int:
        """Messages from others in `conv` newer than this device's read mark."""
        return self.built().count("chat.unread", (conv,), after=(self.read_mark(conv) + 1,))

    # --- search ---------------------------------------------------------------------------

    def search_policy(self) -> dict:
        return _policy(self.items.config(SEARCH))

    def _ids(self, source: str, lo: int | None = None, hi: int | None = None) -> tuple[list, bool]:
        """(the domain keys of a source's words at times in [lo, hi), whether they're keyed hashes)."""
        if source == "rooms":
            lo_k = ckey(SAY, lo) if lo else prefix_range(time_prefix(SAY))[0]
            hi_k = ckey(SAY, hi) if hi is not None else prefix_range(time_prefix(SAY))[1]
            return [entity_of_key(k) for k, _ in self.repo.store.range("time", lo_k, hi_k)], False
        return self.items.hashed_ids(APP if source == "messages" else CIRCLE, lo=lo, hi=hi), True

    def set_search(self, floor: int, **sources: bool):
        """What's indexed: `sources` (messages, circles, rooms: each on or
        off) at or after `floor`. Entries no longer wanted leave now; those
        wanted again are built a batch at a time (`upkeep`)."""
        eng = self.engine
        old = self.search_policy()
        new = {**old, **{k: bool(v) for k, v in sources.items() if k in WORDS}, "floor": int(floor)}
        if new == old:
            return
        self.items.set_config(SEARCH, new)
        for source, map_ in WORDS.items():
            if not new[source]:
                if old[source]:
                    eng.clear_index(map_)
                continue
            if not old[source]:
                keys, hashed = self._ids(source, lo=new["floor"])
                eng.touch(map_, keys, hashed=hashed)
            elif new["floor"] > old["floor"]:
                keys, hashed = self._ids(source, lo=old["floor"], hi=new["floor"])
                eng.drop_entries(map_, keys, hashed=hashed)
            elif new["floor"] < old["floor"]:
                keys, hashed = self._ids(source, lo=new["floor"], hi=old["floor"])
                eng.touch(map_, keys, hashed=hashed)

    def upkeep(self, budget: int = BUILD) -> int:
        """Build up to `budget` of the search indexes' waiting entries; how many wait still."""
        eng = self.built(budget)
        return sum(eng.pending(m) for m in WORDS.values())

    def index_rows(self) -> int:
        eng = self.engine
        return sum(eng.rows(m) for m in WORDS.values())

    def nth_oldest(self, n: int) -> int | None:
        """About the time of the `n`th oldest record indexed (of each source
        indexed, at or after the floor: the earliest of those)."""
        p = self.search_policy()
        got = []
        if p["messages"]:
            got.append(self.items.nth_at(APP, n, p["floor"]))
        if p["circles"]:
            got.append(self.items.nth_at(CIRCLE, n, p["floor"]))
        if p["rooms"]:
            rows = self.repo.store.range("time", ckey(SAY, p["floor"]), prefix_range(time_prefix(SAY))[1],
                                         limit=n + 1)
            got.append(unckey(rows[n][0])[1] if len(rows) > n else None)
        got = [a for a in got if a is not None]
        return min(got) if got else None

    def search_words(self, terms: list[str], checks: dict, limit: int = 20, before: tuple | None = None) \
            -> tuple[list[dict], tuple | None]:
        """What the word maps propose for every term, checked, newest first.
        `checks`: {map: check(at, hid, value, has) -> dict to show or None}
        (hid: the entry's id element as kept; has(id): whether the other
        terms' entries are there for that id). Returns (up to `limit`, each
        with "place"; the `before` for more, or None)."""
        if not terms or not checks:
            return [], None
        eng = self.built(BUILD)
        keys = list(dict.fromkeys(t[:PREFIX] for t in terms))
        plans = []
        for map_, check in checks.items():
            rare = min(keys, key=lambda k, m=map_: eng.count(m, (k,)))
            plans.append((map_, rare, [k for k in keys if k != rare], eng.key((rare,)), check))

        def fetch(n, cursor):
            rows = []
            for map_, rare, others, base, check in plans:
                bound = base + ckey(*cursor) if cursor is not None else None
                for place, v in eng.scan(map_, (rare,), before=bound, reverse=True, limit=n):
                    _, at, hid = unckey(place)
                    rows.append(((at, hid), (map_, others, check, at, hid, v)))
            rows.sort(key=lambda r: r[0], reverse=True)
            return rows[:n]

        def check(cand):
            map_, others, fn, at, hid, v = cand
            return fn(at, hid, v, lambda id_: all(eng.has(map_, (k, at, id_)) for k in others))

        return checked(fetch, check, limit, before)

    def message_hit(self, terms: list[str]):
        """A `search_words` check of messages: the message as it reads now."""
        eng = self.engine

        def check(at, hid, _v, has):
            x = self.items.get_hashed(hid, APP)
            if x is None or not has(x["id"]):
                return None
            y = eng.lookup("chat.msg", (x["conv"], at, x["id"]))
            return y if y is not None and not y.get("deleted") and matches(terms, item_text(y)) else None

        return check

    def search(self, q: str, limit: int = 20, before: tuple[int, bytes] | None = None) \
            -> tuple[list[dict], tuple[int, bytes] | None]:
        """Messages whose text (as it reads now: edited, not deleted) has
        every word of `q` (or a word beginning with it), newest first.
        Returns (items folded as in `page`, each with "conv" and "place" (its
        (at, key) in this order); the `before` for more, or None)."""
        terms = query_terms(q)
        if not terms or not self.search_policy()["messages"]:
            return [], None
        return self.search_words(terms, {WORDS["messages"]: self.message_hit(terms)}, limit, before)
