"""Posts to circles (design C.C.6): the microblog's records, sealed to a
circle with `repo.circles` instead of published in the clear.

A circle post is an ordinary post record (text, links, embeds) inside a
circle record; its images are sealed blobs whose keys ride in the embeds.
Replies, reactions and quotes of a circle post stay in its circle, and it
can't be reposted. Nothing here enters the derived site: cards are built
from the circle records the core opened (`coulomb.items`, app "circle"),
in the same shape `App.card` gives, through a sealed engine of the
microblog's own (C.X) over the core's circle scope (`coulomb.scope`: replies,
reactions and images' keys come from its private links and blob maps),
plus the rules that are the microblog's own:

    mb.cpost    (created, id)            top-level posts, every circle's
    mb.cpost.by (circle, created, id)    ... and one circle's
    mb.cnote    (who, at, id, rel)       replies, quotes, mentions and reactions, by whose
                                         post (or who) they're about: the circles' side of
                                         the notifications

Everything a public post has, a circle post has, kept in the circle: link posts (the page's
card read once and sealed in the post; the circle's link page lists the circle's posts
about it), looks and render features, how a member shows a post (a presentation record
sealed in the circle, not published), hiding a reply (the hide sealed in the circle: every
member's app leaves out what a post's author hid under it), notifications, tags and
articles. What a circle post never does is leave the circle: no reposts, no webmentions,
no public page, no labels or reports to anyone outside it.

A circle's team keeps its feed as a square's keeps a square's (design C.SQ): the circle's admins,
and the moderators they and their moderators name in its chat (its default room's chat.mod@1,
coulomb.standing), hide a post or a reply with a chat.hide@1 sealed in the circle, and what they
hid, or what someone its team banned wrote, is left out of every member's feed, threads and
notifications. The team sees what it hid, marked, to show it again.

Posts work in any circle I'm in, whatever its kind (the kind only says
where the app lists a circle, C.G.2).
"""

from __future__ import annotations

from coulomb import media
from coulomb.box import BoxError, open_blob
from coulomb.circle import ADMINS, _record
from coulomb.circle import APP as CIRCLE
from coulomb.derive import Engine, Items
from coulomb import square_refs
from coulomb.ids import (
    ckey,
    identity_text,
    is_oid,
    object_text,
    owner_of,
    parse_object,
    split_oid,
    unckey,
)
from coulomb.mentions import at_map
from coulomb.scope import Scoped
from coulomb.scope import rules as scope_rules
from coulomb.standing import HIDE, KINDS, STANDING_KINDS, decide, entries, room_of

from . import look as look_mod
from . import render, schema
from .render import FEED_DEPTH, FEED_WIDTH, HEART, TREE_DEPTH
from .schema import ARTICLE, POST, PRESENTATION, REACT, WEB_RELS, WRITTEN, first_oid, link_targets, web_of

NOTE_RELS = ("reply", "quote", "mention", "react")  # (a circle's like is a ❤️ reaction)
BLOB_SLACK = 1 << 20  # (a sealed image is a little larger than the image: padding and the tag)
NS = "microblog"


def rules(eng: Engine):
    scope_rules(eng)
    circle = Items(CIRCLE)

    def post(ctx, iid):
        x = ctx.item(iid)
        return x if x is not None and x["inner"]["type"] in WRITTEN else None

    @eng.index("mb.cpost", circle)
    def top(ctx, iid):
        x = post(ctx, iid)
        if x is None or first_oid(x["inner"], "reply") is not None:
            return []
        return [((x["at"], iid), {"id": iid, "cid": x["circle"], "created": x["at"]})]

    @eng.index("mb.cpost.by", circle)
    def top_by(ctx, iid):
        x = post(ctx, iid)
        if x is None or first_oid(x["inner"], "reply") is not None:
            return []
        return [((x["circle"], x["at"], iid), {"id": iid, "cid": x["circle"], "created": x["at"]})]

    @eng.index("mb.cnote", circle)
    def note(ctx, iid):
        x = ctx.item(iid)
        if x is None or not isinstance(x.get("inner"), dict) or x["inner"].get("type") not in (*WRITTEN, REACT):
            return []
        out = {}
        for rel in NOTE_RELS:
            for t in link_targets(x["inner"], rel):
                if isinstance(t, bytes):
                    who = owner_of(t) if is_oid(t) else t
                    out.setdefault((who, rel), t)
        return [((who, x["at"], iid, rel), {"id": iid, "cid": x["circle"], "from": x["from"], "rel": rel,
                                             "target": t, "created": x["at"]}) for (who, rel), t in out.items()]


class _Posts:
    """idx["posts"]: a circle post (in a circle I read) by its id, as `Circles.records` gives it, plus "cid"."""

    def __init__(self, items, names):
        self.items, self.names, self._seen = items, names, {}

    def get(self, eid, default=None):
        if eid not in self._seen:
            x = self.items.get(eid, CIRCLE)
            self._seen[eid] = {**_record(x), "cid": x["circle"]} if (
                x is not None and x["inner"]["type"] in WRITTEN and x["circle"] in self.names) else None
        got = self._seen[eid]
        return default if got is None else got

    def __getitem__(self, eid):
        got = self.get(eid)
        if got is None:
            raise KeyError(eid)
        return got

    def __contains__(self, eid) -> bool:
        return self.get(eid) is not None


class _Replies:
    """idx["replies"]: a post's replies, but those its author hid (and those I hid in my app)."""

    def __init__(self, eng, posts, hidden):
        self.scope, self.posts, self.hidden = Scoped(eng), posts, hidden

    def all(self, eid) -> list[bytes]:
        return list(dict.fromkeys(v["id"] for v in self.scope.linking("reply", eid, POST) if v["id"] in self.posts))

    def get(self, eid, default=None):
        got = [r for r in self.all(eid) if not self.hidden(r, eid)]
        return got or default


class _Reacts:
    def __init__(self, eng, items, names):
        self.scope, self.items, self.names = Scoped(eng), items, names

    def get(self, eid, default=None):
        out = []
        for v in self.scope.linking("react", eid, REACT):
            x = self.items.get(v["id"], CIRCLE)
            if x is not None and x["circle"] in self.names:
                out.append({**_record(x), "cid": x["circle"]})
        return out or default


class Index(dict):
    """What `card`, `thread` and `rows` read: {"posts", "replies", "reacts",
    "names"}, each looked up in the built maps as it's asked (a page costs
    what it shows). `app_hidden`: what I hid in my app only (the box)."""

    def __init__(self, eng, items, names: dict, app_hidden=frozenset(), me: bytes | None = None):
        posts = _Posts(items, names)
        super().__init__(posts=posts, replies=_Replies(eng, posts, self.hidden), reacts=_Reacts(eng, items, names),
                         names=names)
        self.eng, self.items, self.app_hidden, self.me = eng, items, app_hidden, me
        self._pres: dict = {}
        self._teams: dict = {}

    def team(self, cid: bytes) -> dict:
        """A circle's team, as its chat's default room says (coulomb.standing; its owners, the
        circle's admins): {"mods": {iid}, "banned": {iid}, "hidden": {item}} (what the team hid)."""
        if cid not in self._teams:
            found = []
            sc = Scoped(self.eng)
            for t in KINDS:
                for v in sc.latest(t, cid):
                    x = self.items.get(v["id"], CIRCLE)
                    if x is not None and isinstance(x.get("inner"), dict) and room_of(x["inner"]) == cid:
                        found += [{"kind": k, **e} for k, _t, e in entries(x["inner"], x["from"])]
            top = set((self.items.config(ADMINS) or {}).get(cid.hex(), []))
            got = decide(top, [v for v in found if v["kind"] in STANDING_KINDS])
            team = set(got["mods"])
            self._teams[cid] = {"mods": team, "banned": got["banned"],
                                "hidden": {v["target"] for v in found if v["kind"] == "hide" and v["by"] in team}}
        return self._teams[cid]

    def moderated(self, eid: bytes) -> bool:
        """Whether a circle's team left a post out: it hid it, or banned its author."""
        r = self["posts"].get(eid)
        if r is None:
            return False
        t = self.team(r["cid"])
        return eid in t["hidden"] or r["author"] in t["banned"]

    def presented(self, eid: bytes, by: bytes, cid: bytes) -> dict:
        """`by`'s newest presentation record about `eid`, sealed in circle `cid` ({"hints",
        "embeds"}, cleaned; {} if none): how `by` shows it, as `microblog.presented@1`."""
        key = (eid, by, cid)
        if key not in self._pres:
            got = {}
            for v in reversed(Scoped(self.eng).linking("style", eid, PRESENTATION)):
                if v["from"] != by or v["circle"] != cid:
                    continue
                x = self.items.get(v["id"], CIRCLE)
                if x is not None and isinstance(x.get("inner"), dict):
                    embs = x["inner"].get("embeds_look")
                    got = {"hints": look_mod.clean_hints(x["inner"].get("hints")),
                           "embeds": [look_mod.embed_look(e) if isinstance(e, dict) else {}
                                      for e in (embs if isinstance(embs, list) else [])[:16]]}
                    break
            self._pres[key] = got
        return self._pres[key]

    def hidden(self, rid: bytes, parent: bytes) -> bool:
        """Whether a reply is left out under `parent`: its author hid it (sealed in the circle, so
        every member's app leaves it out, as the author's site would), or I did, in my app only."""
        if rid in self.app_hidden or self.moderated(rid):
            return True
        r = self["posts"].get(rid)
        if r is None:
            return False
        v = (self.presented(rid, owner_of(parent), r["cid"]).get("hints") or {}).get("hidden")
        return v in (True, "all")


class CirclePosts:
    def __init__(self, app):
        self.app = app
        self._keys: dict[bytes, bytes] = {}  # sealed image blob id -> key (of posts written here)
        self._eng: Engine | None = None
        self._items = None

    @property
    def engine(self) -> Engine:
        """The microblog's sealed engine over circle records (made again when the items are)."""
        items = self.app.repo.items
        if self._eng is None or self._items is not items:
            eng = Engine(self.app.store, ns=NS, book=items.book(), items=items)
            rules(eng)
            self._eng, self._items = eng, items
        return self._eng

    def built(self) -> Engine:
        self.app.repo.circles.opened()
        eng = self.engine
        eng.build()
        return eng

    @property
    def circles(self):
        return self.app.repo.circles

    def joined(self) -> list[dict]:
        """Circles I'm in, any kind (all can hold posts): [{"cid", "name", ...}]."""
        return [c for c in self.circles.list() if c["status"] == "in"]

    def of(self, eid: bytes | None) -> bytes | None:
        """The circle a record is sealed to (None: a public one, or unknown)."""
        if eid is None:
            return None
        got = self.circles.find(eid)
        return got[0] if got else None

    # --- writing -----------------------------------------------------------------------

    def _embeds(self, cleaned) -> list[dict]:
        embeds = []
        for data, mime, alt, look in cleaned:
            oid, key = self.app.repo.put_sealed_blob(data)
            self._keys[oid] = key
            embeds.append({"id": oid, "key": key, "mime": mime, "alt": alt, **look})
        return embeds

    def post(self, cid: bytes, text: str, reply_to, root, quote, mentions, cleaned, at=None, hints=None,
             web=None, card=None, squares=None) -> bytes:
        """(`web`, `card`: a link post's page and the card read of it, sealed in the post with the
        rest: nothing about the page leaves the circle.)"""
        return self.circles.seal(cid, schema.post(text, reply_to, root, quote, mentions, self._embeds(cleaned), at,
                                                  hints, web, card, squares=squares))

    def article(self, cid: bytes, title: str, text: str, mentions, cleaned, at=None, hints=None,
                squares=None) -> bytes:
        return self.circles.seal(cid, schema.article(title, text, mentions, self._embeds(cleaned), at, hints,
                                                     squares=squares))

    def at(self, cid: bytes, eid: bytes) -> dict:
        """A circle post's {handle: identity} (what its @mentions meant)."""
        rec = self._record(cid, eid)
        return at_map(rec["inner"]) if rec else {}

    def edit(self, cid: bytes, eid: bytes, text: str | None, hints=None, images=None, title=None) -> bytes:
        rec = self._record(cid, eid)
        if rec is None or rec["author"] != self.app.me or rec["inner"]["type"] not in WRITTEN:
            raise ValueError("can only edit your own posts")
        return self.circles.edit(cid, eid, self.app._edited(rec["inner"], text, hints, images, title))

    def delete(self, cid: bytes, eid: bytes):
        rec = self._record(cid, eid)
        self.app.repo.delete(eid)
        for emb in (rec or {}).get("inner", {}).get("embeds") or []:
            if isinstance(emb.get("id"), bytes):
                self.app.repo.erase_blob(emb["id"])

    def react(self, cid: bytes, target: bytes, key: str, on: bool) -> bytes | None:
        rec = schema.react(target, key)
        mine = [r["id"] for r in self.index()["reacts"].get(target, [])
                if r["cid"] == cid and r["author"] == self.app.me and r["inner"].get("key") == rec["key"]]
        if on:
            return mine[0] if mine else self.circles.seal(cid, rec)
        with self.app.repo.batch():
            for eid in mine:
                self.app.repo.delete(eid)
        return None

    def hide(self, target: bytes, on: bool = True) -> bytes | None:
        """(The circle's team.) Hide a post or a reply in its circle, for every member, or show it
        again: a chat.hide@1 sealed in the circle, as its chat's are (coulomb.standing)."""
        cid = self.of(target)
        if cid is None:
            raise ValueError("not a circle's")
        idx = self.index()
        if self.app.me not in idx.team(cid)["mods"]:
            raise ValueError("only the circle's admins and moderators can")
        mine = [v["id"] for v in Scoped(idx.eng).linking("chat-hide", target, HIDE)
                if v["from"] == self.app.me and v["circle"] == cid]
        if on:
            return mine[0] if mine else self.circles.seal(cid, {"type": HIDE,
                                                                "links": [["chat-hide", target], ["room", cid]]})
        if not mine:
            raise ValueError("only whoever on the team hid it can show it again")
        with self.app.repo.batch():
            for eid in mine:
                self.app.repo.delete(eid)
        return None

    def presentation_of(self, target: bytes) -> tuple[bytes, bytes, dict] | None:
        """My newest presentation record about a circle's record, sealed in its circle:
        (its id, the circle, the record), or None."""
        cid = self.of(target)
        if cid is None:
            return None
        for v in reversed(Scoped(self.built()).linking("style", target, PRESENTATION)):
            if v["from"] == self.app.me and v["circle"] == cid:
                x = self.app.repo.items.get(v["id"], CIRCLE)
                if x is not None and isinstance(x.get("inner"), dict):
                    return v["id"], cid, x["inner"]
        return None

    def present(self, target: bytes, rec: dict | None) -> bytes | None:
        """Keep (or, None, drop) my one presentation record about a circle's record, sealed in its
        circle: members can read it, as anyone can read a public one; nobody outside can."""
        cid = self.of(target)
        if cid is None:
            raise ValueError("not a circle's")
        old = self.presentation_of(target)
        if rec is None:
            if old:
                self.app.repo.delete(old[0])
            return None
        if old:
            self.circles.edit(cid, old[0], rec)
            return old[0]
        return self.circles.seal(cid, rec)

    def mine_presented(self) -> list[tuple[bytes, bytes, dict]]:
        """(id, circle, record) of every presentation record of mine in my circles."""
        if not self.joined():
            return []
        out = []
        for v in Scoped(self.built()).latest(PRESENTATION):
            if v["from"] == self.app.me:
                x = self.app.repo.items.get(v["id"], CIRCLE)
                if x is not None and isinstance(x.get("inner"), dict):
                    out.append((v["id"], v["circle"], x["inner"]))
        return out

    def _record(self, cid: bytes, eid: bytes) -> dict | None:
        got = self.circles.find(eid)
        return got[1] if got is not None and got[0] == cid else None

    # --- reading -------------------------------------------------------------------------

    def index(self) -> Index:
        """Every circle post and reaction I can read, looked up as asked:
        {"posts": {eid: rec}, "replies": {parent: [eid]}, "reacts": {target:
        [rec]}, "names": {cid: name}} (rec: `Circles.records`' item plus "cid")."""
        names = {c["cid"]: c["name"] for c in self.circles.list()}
        return Index(self.built(), self.app.repo.items, names, self.app._app_hidden(), self.app.me)

    def card(self, eid: bytes, idx: dict, nested: bool = False, viewer: bytes | None = None) -> dict:
        app, me = self.app, viewer or self.app.me
        r = idx["posts"].get(eid)
        if r is None:
            return {"id": object_text(eid), "owner": identity_text(owner_of(eid)), "state": "missing",
                    "mine": owner_of(eid) == me, "url": None}
        inner, author = r["inner"], r["author"]
        parent = first_oid(inner, "reply")
        quote = first_oid(inner, "quote")
        av = app._avatar_id(author)
        out = {"id": object_text(eid), "owner": identity_text(author), "state": "ok", "mine": author == me,
               "url": None, **look_mod.written_fields(inner), "name": app.shown_name(author), "created": r["created"] or 0,
               "avatar": object_text(av) if av else None,
               "edited": r.get("edited") not in (None, r["created"]), "text": inner.get("text") or "",
               "tags": [t for t in link_targets(inner, "tag") if isinstance(t, str)], "at": {h: identity_text(i) for h, i in at_map(inner).items()},
               "squares": {k: [object_text(r), site] for k, (r, site) in square_refs.of(inner).items()},
               "reply_to": object_text(parent) if parent else None,
               "reply_name": app.shown_name(owner_of(parent)) if parent else None,
               "embeds": [{**look_mod.embed_fields(m), "id": object_text(m["id"]), "held": True}
                          for m in inner.get("embeds") or [] if isinstance(m, dict) and isinstance(m.get("id"), bytes)],
               "quote": self.card(quote, idx, True, viewer) if quote and not nested and quote in idx["posts"]
               else None,
               "web": web_of(inner),
               "circle": {"id": r["cid"].hex(), "name": idx["names"].get(r["cid"], ""),
                          "mod": self.app.me in idx.team(r["cid"])["mods"],
                          "hidden": eid in idx.team(r["cid"])["hidden"]}}
        mine = author == app.me
        out["features"] = app.engine.get("microblog.features@1") if out["syntax"] else []
        out["look"] = look_mod.card_look(inner, mine, idx.presented(eid, app.me, r["cid"]),
                                         app.store.config("microblog.look_defaults") if mine else None,
                                         reader=app.reader_look())
        if not nested:
            who: dict[str, set] = {}
            for x in idx["reacts"].get(eid, []):
                k = schema.reaction_key(x["inner"].get("key"))
                if k is not None:
                    who.setdefault(k, set()).add(x["author"])
            kids = idx["replies"].get(eid, [])
            out["counts"] = {"reply": len(kids), "repost": 0, "like": len(who.get(HEART, ())),
                             "react": {k: len(v) for k, v in sorted(who.items(), key=lambda kv: (-len(kv[1]), kv[0]))}}
            out["thread"] = self._size(eid, idx)
            out["my_reactions"] = sorted(k for k, v in who.items() if me in v)
            out["liked"] = HEART in out["my_reactions"]
            out["reposted"] = False
        return out

    def _size(self, eid: bytes, idx: dict, depth: int = 0) -> int:
        kids = idx["replies"].get(eid, [])
        return len(kids) + (sum(self._size(k, idx, depth + 1) for k in kids) if depth < 50 else 0)

    def rows(self, idx: dict, cid: bytes | None = None, before: bytes | None = None,
             n: int = 50) -> list[tuple[bytes, bytes]]:
        """Top-level posts (of one circle, or all), newest first, as (key, eid)
        rows that sort with Home's: the key is (created, owner, digest). An article is
        among them if its author keeps articles among their posts (as on Home). Not what the
        circle's team left out, but for the team, who see what it hid (marked on the card)."""
        eng, names = idx.eng, idx["names"]
        m, prefix = ("mb.cpost.by", (cid,)) if cid is not None else ("mb.cpost", ())
        bound = (unckey(before)[0] + 1,) if before is not None else None
        among: dict[bytes, bool] = {}

        def keep(eid):
            r = idx["posts"].get(eid)
            if r is not None and idx.moderated(eid):
                t = idx.team(r["cid"])
                if r["author"] in t["banned"] or self.app.me not in t["mods"]:
                    return False
            if r is None or r["inner"].get("type") != ARTICLE:
                return True
            if r["author"] not in among:
                among[r["author"]] = self.app.articles_in_posts(r["author"])
            return among[r["author"]]
        out = []
        while len(out) <= n:
            got = eng.scan(m, prefix, before=bound, reverse=True, limit=2 * n + 2)
            for _, v in got:
                k = ckey(v["created"] or 0, *split_oid(v["id"]))
                if v["cid"] in names and (before is None or k < before) and keep(v["id"]):
                    out.append((k, v["id"]))
            if len(got) < 2 * n + 2:
                break
            bound = got[-1][0]
        return sorted(out, reverse=True)[:n + 1]

    def _linked(self, idx: dict, rel: str, target, cid: bytes, before: bytes | None, n: int,
                types=WRITTEN) -> list[tuple[bytes, bytes]]:
        """A circle's records of `types` with a `rel` link to `target`, newest first, as (key, eid)
        rows (as `rows`), older than `before`; one more than `n` when there are more."""
        out = []
        for v in Scoped(idx.eng).linking(rel, target):
            if v["circle"] != cid or v["type"] not in types or v["circle"] not in idx["names"]:
                continue
            k = ckey(v["at"] or 0, *split_oid(v["id"]))
            if (before is None or k < before) and v["id"] in idx["posts"]:
                out.append((k, v["id"]))
        return sorted(set(out), reverse=True)[:n + 1]

    def tagged(self, idx: dict, cid: bytes, tag: str, before: bytes | None = None, n: int = 50):
        """A circle's posts tagged `tag` (as a person's tag page is theirs), newest first."""
        return self._linked(idx, "tag", tag, cid, before, n)

    def articles(self, idx: dict, cid: bytes, before: bytes | None = None, n: int = 50):
        """A circle's articles (everyone's, as Articles is), newest first, as (key, eid) rows."""
        at = unckey(before)[0] + 1 if before is not None else None
        out = []
        for v in Scoped(idx.eng).latest(ARTICLE, cid, at, limit=4 * n + 4):
            k = ckey(v["at"] or 0, *split_oid(v["id"]))
            if (before is None or k < before) and v["id"] in idx["posts"]:
                out.append((k, v["id"]))
        return sorted(out, reverse=True)[:n + 1]

    def about_link(self, idx: dict, cid: bytes, targets, rels, n: int = 50, muted=frozenset()) -> list[bytes]:
        """A circle's posts about a page elsewhere (that quote or reply to it, by any of its
        addresses `targets`), newest first: the circle's side of the link page."""
        rows = set()
        for what in rels:
            if what in WEB_RELS:
                for t in targets:
                    rows.update(self._linked(idx, WEB_RELS[what], t, cid, None, n))
        return [eid for _, eid in sorted(rows, reverse=True) if owner_of(eid) not in muted][:n]

    def notes(self, idx: dict, me: bytes) -> list[dict]:
        """Others' replies, quotes, mentions and reactions in my circles about my posts (or me):
        [{"id", "cid", "from", "rel", "target", "created"}], newest first, from `mb.cnote`.
        Leaves out what's hidden (a reply hidden under my post) and records I can't read."""
        out = []
        for _, v in idx.eng.scan("mb.cnote", (me,), reverse=True):
            if v["from"] == me or v["cid"] not in idx["names"]:
                continue
            if v["rel"] == "reply" and idx.hidden(v["id"], v["target"]):
                continue
            if v["rel"] != "react" and idx.moderated(v["id"]):
                continue
            if v["rel"] != "react" and v["id"] not in idx["posts"]:
                continue
            out.append(v)
        return out

    def thread(self, eid: bytes, idx: dict, viewer=None, muted=frozenset()) -> dict:
        """{"focus", "ancestors", "replies", "tree"} of a circle post (as `App.view`'s)."""
        chain, cur = [], idx["posts"].get(eid)
        while cur is not None and len(chain) < 50:
            parent = first_oid(cur["inner"], "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = idx["posts"].get(parent)
        kids = self._kids(eid, idx)
        out = {"focus": self.card(eid, idx, viewer=viewer),
               "ancestors": [self.card(e, idx, viewer=viewer) for e in reversed(chain)],
               "replies": [self.card(e, idx, viewer=viewer) for e in kids],
               "tree": self._tree(kids, idx, 0, viewer, muted), "hidden": []}
        if owner_of(eid) == self.app.me:  # (what I hid under my post: to show again)
            for r in idx["replies"].all(eid):
                if idx.hidden(r, eid) and not idx.moderated(r):  # (the team's hides are the team's to undo)
                    out["hidden"].append({**self.card(r, idx, viewer=viewer), "public": r not in idx.app_hidden})
        return out

    def _kids(self, eid: bytes, idx: dict) -> list[bytes]:
        return sorted(idx["replies"].get(eid, []), key=lambda e: (idx["posts"][e]["created"] or 0, e))

    def _tree(self, ids, idx, level, viewer, muted, depth=TREE_DEPTH, width=None) -> list[dict]:
        """(As App._tree.)"""
        out = []
        for r in render.newest([r for r in ids if owner_of(r) not in muted], width):
            kids = [k for k in self._kids(r, idx) if owner_of(k) not in muted]
            deeper = level + 1 < depth
            out.append({"card": self.card(r, idx, viewer=viewer),
                        "replies": self._tree(kids, idx, level + 1, viewer, muted, depth, width) if deeper else [],
                        "more": bool(kids) and not deeper,
                        "rest": max(0, len(kids) - width) if deeper and width else 0})
        return out

    def threads(self, cards: list[dict], idx: dict, muted: set, viewer: bytes | None = None) -> list[dict]:
        """A circle's feed as threads (render.threaded)."""
        def tree_of(c):
            kids = [k for k in self._kids(parse_object(c["id"]), idx) if owner_of(k) not in muted]
            return (self._tree(kids, idx, 0, viewer, muted, FEED_DEPTH, FEED_WIDTH), max(0, len(kids) - FEED_WIDTH))
        return render.threaded(cards, tree_of)

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """A sealed image of a circle post, opened (None: not one we know)."""
        key = self._keys.get(oid)
        if key is None:
            key = Scoped(self.built()).blob_key(oid)
            if key is None:
                return None
        ct = self.app.store.get_object(oid)
        if ct is None and fetch:
            from coulomb.sync import fetch_object_any, subscriptions

            sub = subscriptions(self.app.store).get(split_oid(oid)[0])
            bases = list(sub["locations"]) if sub else []
            ct = fetch_object_any(self.app._fetcher(), bases, oid, "blob", media.IMAGE_MAX + BLOB_SLACK) \
                if bases else None
            if ct is not None:
                self.app.store.put_object(oid, "sealed", ct)  # (private media, `coulomb.keep`)
        if ct is None:
            return None
        try:
            return open_blob(ct, key)
        except BoxError:  # (altered, or not that image)
            return None
