"""Derived views: the app's projections over the core's verified indexes.

Every rule is a pure function of what it reads through `ctx` (entities, index
ranges, config, other rules), so the engine re-renders exactly what a change
touches:
  * a post card (`card`) depends on the post, its author's profile, and the
    "replies/likes/reposts of this post" ranges -- a like arriving from a
    followed account re-renders that card and the pages that embed it;
  * list pages (profile feed, tag pages) are content-defined: a page starts
    at each key whose boundary hash has log2(PAGE_TARGET) leading zero bits.
    The page list is a range over boundary keys only (`marks=`), so it costs
    O(pages) and is not even revisited when a non-boundary post arrives;
  * the site manifest is partitioned (one sub-manifest per feed page, listing
    that page and its posts' pages; one per tag), so a new post re-lists one
    partition, never every post;
  * distinct tags are found by seeking (one limit-1 read per tag), and each
    tag's count is its own memo;
  * nothing outside a page's own bounds can invalidate it.

Published site (all links relative, so it works under any path prefix):
    index.html              profile + newest posts, each with its newest replies (as the app's feed)
    page/<name>.html        every feed page (stable names; the same)
    post/<id>.html          a post with its thread context and replies
    tags.html, tag/<slug>.html, tag/<slug>/<name>.html
    feed.xml, feed.json     Atom and JSON Feed of recent posts
    search.json             where search starts: the newest search shard
    search/<name>.json      one feed page's posts as search data, and the next older shard
    style.css, site.js, .nojekyll   (site.js: progressive enhancement, see site_js.py)
"""

from __future__ import annotations

import hashlib
import json
import re
import typing
from datetime import UTC, datetime
from types import SimpleNamespace

from coulomb import layout, square_refs
from coulomb.codec import encode
from coulomb.derive import Ctx, Engine
from coulomb.ids import (
    b32,
    ckey,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    prefix_range,
    unckey,
)
from coulomb.index import links_prefix, time_prefix
from coulomb.mentions import at_map, location_handle, stand_in
from coulomb.pages import mark_level, page_name
from coulomb.profiles import ROBOTS
from coulomb.standing import ROOM, room_of
from coulomb.store import Store

from . import look as look_mod
from . import rank, render, squares
from .render import FEED_DEPTH, FEED_WIDTH, HEART, TREE_DEPTH
from .schema import (
    ARTICLE,
    FEED_MOST,
    FOLLOW,
    POST,
    PRESENTATION,
    PROFILE,
    REMOTE,
    REPOST,
    SITE,
    WRITTEN,
    first_oid,
    link_targets,
    reaction_key,
    web_of,
)
from .schema import site_prefs as schema_site_prefs
from .site_js import SITE_JS
from .text import FEATURES, esc, identicon

ME_NAME = "\ue000me\ue000"  # (my name in a card: the page it's on puts in its own, `page`)
SQUARES_SHOWN = "microblog.squares.shown"  # (config: the squares this site has pages for: sorted room ids)
SQ_PAGE, SQ_MONTH_PART = 30, 100  # a square's page: its newest threads; a month's: in parts of this many
HEADER = "microblog.site_header"  # (config: who the site is, as its pages' headers say: App sets it)
RANK_TABLE = "microblog.rank_table"  # (config: the Top pages' reference, rank.Table.to_json: App makes it daily)
_SAFE_PATH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
PAGE_TARGET = 16  # power of two: pages are runs between keys with mark_level >= log2(target)
THREAD_DEPTH = 12

CSS = render.CSS

CSP = ("default-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'")


def remote_fields(rec: dict) -> dict:
    """card-data of a reply from elsewhere that I show (schema.remote): its author by name."""
    who = rec.get("who") if isinstance(rec.get("who"), dict) else {}
    text = rec.get("text") if isinstance(rec.get("text"), str) else ""
    return {"kind": "remote", "name": str(who.get("name") or "someone")[:100], "avatar": None,
            "remote": {"url": rec.get("url") if isinstance(rec.get("url"), str) else None,
                       "author_url": who.get("url") if isinstance(who.get("url"), str) else None,
                       "text": text, "at": rec.get("at") if isinstance(rec.get("at"), int) else None}}


def post_path(eid: bytes) -> str:
    return f"post/{object_text(eid)}.html"


def square_path(rid: bytes, month: str | None = None, part: int = 0) -> str:
    """A square's page on a site that shows it (its newest threads), or one month's: its newest
    (`part` 0), or one of the full parts before them (1, 2, ...: counted from the month's start,
    so a part, once full, never changes)."""
    if month is None:
        return f"sq/{object_text(rid)}.html"
    return f"sq/{object_text(rid)}/{month}{f'-{part}' if part else ''}.html"


def index_months(ctx, index: str, rid: bytes) -> list[str]:
    """The months an index keyed (room, created, id) has entries for a room in, newest first (a
    seek a month: O(months))."""
    out, before = [], None
    while True:
        got = ctx.scan(index, (rid,), before=before, reverse=True, limit=1)
        if not got:
            return out
        m = rank.month_of(got[0][1]["created"])
        out.append(m)
        before = (rank.month_bounds(m)[0],)


def month_parts(ctx, index: str, rid: bytes, month: str, n: int) -> list[bytes]:
    """Where a room's month splits into parts of `n` (an index keyed (room, created, id)): the
    places starting the 2nd, 3rd, ... entry-th `n` from the month's start. Part i (from 1) runs
    up to the i-th; the month's newest part, from the last, holds 1..n."""
    lo, hi = rank.month_bounds(month)
    rows = ctx.scan(index, (rid,), after=(lo,), before=(hi,))
    return [k for k, _ in rows[n::n]]


def month_range(month: str, cuts: list[bytes], part: int) -> tuple:
    """(after, before) of a month's part (0: its newest), for `scan`."""
    lo, hi = rank.month_bounds(month)
    if not part:
        return (cuts[-1] if cuts else (lo,)), (hi,)
    return (cuts[part - 2] if part > 1 else (lo,)), cuts[part - 1]


def parts_nav(month: str, cuts: list[bytes], part: int, href) -> str:
    """A month's parts, oldest first, the newest last (`href(part)`); "" for a month of one."""
    if not cuts:
        return ""
    items = [*range(1, len(cuts) + 1), 0]
    return ("<nav class=month-parts>" + " · ".join(
        f'<a href="{esc(href(i))}"{" aria-current=page" if i == part else ""}>{i or "newest"}</a>'
        for i in items) + "</nav>")


def tag_slug(tag: str) -> str:
    if re.fullmatch(r"[a-z0-9_-]{1,64}", tag):
        return tag
    return "u-" + b32(hashlib.sha256(tag.encode()).digest())[:16]


when = render.when


def location_of(ctx: Ctx, me: bytes, owner: bytes) -> str | None:
    """Where `owner`'s site lives: our own base URL; for others, their own
    canonical location as we verified it when syncing them (public, and
    independent of whether our follow is public: App sets this config), or
    else the location in our latest public follow record for them. (Any part's
    engine over the account's store: the gallery's pages link people too.)"""
    if owner == me:
        return ctx.config("microblog.base_url")
    known = ctx.config("microblog.location:" + owner.hex())
    if isinstance(known, str) and known.startswith("https://"):
        return known
    for k, _ in reversed(ctx.range("links", *prefix_range(links_prefix("follow", owner)), owner=me)):
        e = ctx.entity(entity_of_key(k))
        if e and e.live and e.record and e.record.get("type") == FOLLOW:
            locs = e.record.get("locations")
            if isinstance(locs, list) and locs and isinstance(locs[0], str) and locs[0].startswith("https://"):
                return locs[0]
    return None


def square_room(ctx: Ctx, rid: bytes) -> dict | None:
    e = ctx.entity(rid)
    rec = e.record if e is not None and e.live else None
    return rec if rec and rec.get("type") == ROOM and rec.get("square") else None


def shown_squares(ctx: Ctx) -> list:
    """The squares this site has pages for (SQUARES_SHOWN), those whose record is held."""
    return [r for r in ctx.config(SQUARES_SHOWN) or [] if isinstance(r, bytes) and square_room(ctx, r)]


def square_link(ctx: Ctx, shown: list, room: bytes, site: str, depth: int) -> str:
    """A +name on a page `depth` deep: the square's page on this site, if it shows it; else its
    owner's site's (coulomb.square_refs keeps that site with the name)."""
    return (_rel(depth) if room in shown else site) + square_path(room)


# Pages of records another part draws, which the microblog's lists still hold (a picture post
# tagged #sea is on the site's tag page for #sea): {record type: (section, its path in the site)}.
# The part fills it in (gallery: its picture posts' pages), so the microblog imports no part.
OTHER_PAGES: dict[str, tuple[str, typing.Callable[[bytes], str]]] = {}


def _rel(depth: int) -> str:
    return "../" * depth


def _a(href: str | None, inner: str) -> str:
    """A link if href is known, else just the (already escaped) inner HTML."""
    return f'<a href="{esc(href)}">{inner}</a>' if href else inner


# --- list specs -----------------------------------------------------------------------
#
# A paged list is ["feed"] (my posts, articles and reposts), ["posts"] (the same without the
# articles: the site's Posts when they're apart), ["articles"], or ["tag", t] (my posts tagged t).
# Its sort key is the (created, owner, digest) suffix of the underlying index
# keys, so posts and reposts interleave by time.


def _sources(spec) -> list[tuple[str, bytes]]:
    if spec[0] == "feed":
        return [("time", time_prefix(POST)), ("time", time_prefix(ARTICLE)), ("time", time_prefix(REPOST))]
    if spec[0] == "posts":
        return [("time", time_prefix(POST)), ("time", time_prefix(REPOST))]
    if spec[0] == "tag":
        return [("links", links_prefix("tag", spec[1]))]
    if spec[0] == "articles":
        return [("time", time_prefix(ARTICLE))]
    raise ValueError(f"unknown list {spec!r}")


def _list_range(ctx: Ctx, spec, me: bytes, lo: bytes | None = None, hi: bytes | None = None,
                limit: int | None = None, only=None):
    """[(suffix_key, entity)] for my items in [lo, hi) of the list, oldest first
    (with a limit: at least the first `limit` per source)."""
    out = []
    for map_, prefix in _sources(spec):
        if only is not None and prefix not in {time_prefix(t) for t in ((only,) if isinstance(only, str) else only)}:
            continue
        plo, phi = prefix_range(prefix)
        rows = ctx.range(map_, prefix + lo if lo is not None else plo, prefix + hi if hi is not None else phi,
                         owner=me, limit=limit)
        out += [(k[len(prefix):], entity_of_key(k)) for k, _ in rows]
    return sorted(out)


def _list_path(spec, name: str | None) -> str:
    if spec[0] in ("feed", "posts"):  # (one or the other is the site's Posts)
        return f"page/{name}.html"
    if spec[0] == "articles":
        return f"articles/{name}.html"
    return f"tag/{tag_slug(spec[1])}/{name}.html"


def _head_path(spec) -> str:
    """Where a list's newest page is."""
    return {"feed": "index.html", "posts": "index.html", "articles": "articles.html"}.get(spec[0]) \
        or f"tag/{tag_slug(spec[1])}.html"


def _shard_path(spec, name: str) -> str:
    """A list's search shard (the site's Posts', and Articles' when apart)."""
    return f"search/articles/{name}.json" if spec[0] == "articles" else f"search/{name}.json"


def _time_type(key: bytes):
    el = unckey(key)
    return el[0] if el and isinstance(el[0], str) else None


def make_engine(store: Store, me: bytes, page_target: int = PAGE_TARGET) -> Engine:
    eng = Engine(store)
    squares.rules(eng)

    # --- people -------------------------------------------------------------------------

    @eng.rule("microblog.profile@1")
    def profile(ctx: Ctx, owner: bytes):
        """Latest live profile record of `owner` -> {name, bio, avatar}. Only
        the site owner's avatar blob is published, so others get identicons."""
        rows = ctx.range("time", *prefix_range(time_prefix(PROFILE)), owner=owner)
        for k, _ in reversed(rows):
            e = ctx.entity(entity_of_key(k))
            if e and e.live and e.record and isinstance(e.record.get("name"), str):
                av = e.record.get("avatar")
                avatar = layout.obj(av) if owner == me and isinstance(av, bytes) else None
                bio = e.record.get("bio")
                return {"name": e.record["name"][:80], "bio": bio[:400] if isinstance(bio, str) else None,
                        "avatar": avatar}
        return {"name": identity_text(owner)[:12] + "…", "bio": None, "avatar": None}

    @eng.rule("microblog.location@1")
    def location(ctx: Ctx, owner: bytes):
        return location_of(ctx, me, owner)

    def site_me(ctx: Ctx, fresh: bool = False) -> dict:
        """Who the site is, as its pages say ({"name", "bio", "articles", "gallery"}: App sets
        HEADER). Read lazily, so a page keeps what it was drawn with until it's drawn again for
        another reason; `fresh`: the pages that follow it (the lists' newest pages, the feeds)."""
        h = ctx.config(HEADER, None, lazy=not fresh)
        if not isinstance(h, dict):  # (an engine without an app to set it: from the profile)
            prof = ctx.get("microblog.profile@1", me)
            return {"name": prof["name"], "bio": prof["bio"], "articles": False, "gallery": False, "top": False,
                    "squares": False}
        return {"name": str(h.get("name") or identity_text(me)[:12] + "…")[:80],
                "bio": h["bio"][:400] if isinstance(h.get("bio"), str) else None,
                "articles": bool(h.get("articles")), "gallery": bool(h.get("gallery")), "top": bool(h.get("top")),
                "squares": bool(h.get("squares"))}

    def avatar_html(ctx: Ctx, owner: bytes, depth: int, size: int = 40) -> str:
        if owner == me:  # (mine: drawn by style.css, which names the picture of the moment)
            return f'<span class="avatar me av{size}" aria-hidden=true></span>'
        av = ctx.get("microblog.profile@1", owner)["avatar"]
        if av:
            return f'<img class=avatar src="{_rel(depth)}{esc(av)}" width={size} height={size} alt="">'
        return identicon(owner, size)

    def post_href(ctx: Ctx, eid: bytes, depth: int) -> str | None:
        owner = owner_of(eid)
        path = post_path(eid)
        if OTHER_PAGES:  # (a record another part draws: its page there)
            e = ctx.entity(eid)
            other = OTHER_PAGES.get((e.record or {}).get("type")) if e is not None else None
            path = other[1](eid) if other else path
        if owner == me:
            return _rel(depth) + path
        base = ctx.get("microblog.location@1", owner)
        return base + path if base else None  # assumes the same app layout

    # --- cards --------------------------------------------------------------------------

    @eng.rule("microblog.card-data@1", revision=7)
    def card_data(ctx: Ctx, eid: bytes):
        """What a post (or article, or repost) card shows, independent of where it's shown:
        the static pages render it as HTML (`card@1`), the app natively.
        {"state": "ok" | "deleted" | "missing", "id", "owner", "kind": "post" | "article" |
        "repost", "name", "avatar", "created", "edited", "title", "text", "tags", "at" ({handle: identity}),
        "embeds" (with their look keys), "hints", "syntax", "reply_to", "reply_name", "quote",
        "target" (a repost's post), "web" (a page elsewhere it replies to, likes or reposts:
        {"rel", "url"})}; a reply from elsewhere I show ("kind": "remote") has "remote":
        {"url", "author_url", "text", "at"} instead (design C.AP.3)."""
        e = ctx.entity(eid)
        base = {"id": eid, "owner": owner_of(eid)}
        if e is None or not e.live or e.record is None:
            return {**base, "state": "deleted" if e is not None and not e.live else "missing"}
        prof = {"name": ME_NAME, "avatar": None} if e.owner == me else ctx.get("microblog.profile@1", e.owner)
        out = {**base, "state": "ok", "name": prof["name"], "avatar": prof["avatar"], "created": e.created}
        if e.record.get("type") == REPOST:
            return {**out, "kind": "repost", "target": first_oid(e.record, "repost")}
        if e.record.get("type") == REMOTE:
            return {**out, **remote_fields(e.record)}
        parent = first_oid(e.record, "reply")
        text = e.record.get("text", "")
        embeds = [look_mod.embed_fields(emb)
                  for emb in e.record.get("embeds") or [] if isinstance(emb, dict) and isinstance(emb.get("id"), bytes)]
        return {**out, **look_mod.written_fields(e.record), "edited": e.entry.get("m") != e.entry.get("c"),
                "text": text if isinstance(text, str) else "",
                "tags": [t for t in link_targets(e.record, "tag") if isinstance(t, str)],
                "at": at_map(e.record), "embeds": embeds, "reply_to": parent,
                "reply_name": (ME_NAME if owner_of(parent) == me else
                               ctx.get("microblog.profile@1", owner_of(parent))["name"]) if parent else None,
                "quote": first_oid(e.record, "quote"), "web": web_of(e.record), "room": room_of(e.record),
                "squares": {k: list(v) for k, v in square_refs.of(e.record).items()},
                **({"section": OTHER_PAGES[e.record["type"]][0]} if e.record.get("type") in OTHER_PAGES else {})}

    @eng.rule("microblog.counts@1", revision=5)
    def counts(ctx: Ctx, eid: bytes):
        """{"reply", "repost", "like", "react": {emoji: n}}: replies count
        entities; reposts, likes and each reaction count distinct accounts.
        Likes are shown as ❤️ reactions (an account that did both counts once). In a square,
        not the reactions of those its team banned (design C.SQ)."""
        out = {r: len({entity_of_key(k) if r == "reply" else owner_of(entity_of_key(k))
                       for k, _ in ctx.range("links", *prefix_range(links_prefix(r, eid)))})
               for r in ("repost", "like")}
        out = {"reply": len(ctx.get("microblog.replies@1", eid)), **out}  # (not those I hid)
        who: dict[str, set] = {}
        for k, _ in ctx.range("links", *prefix_range(links_prefix("like", eid))):
            who.setdefault(HEART, set()).add(owner_of(entity_of_key(k)))
        for k, _ in ctx.range("links", *prefix_range(links_prefix("react", eid))):
            e = ctx.entity(entity_of_key(k))
            key = reaction_key((e.record or {}).get("key")) if e and e.live else None
            if key is not None and not squares.moderated(ctx, e.record, e.id):  # (others' too: what we'd
                # accept ourselves, as we'd store it)
                who.setdefault(key, set()).add(e.owner)
        out["react"] = {k: len(v) for k, v in sorted(who.items(), key=lambda kv: (-len(kv[1]), kv[0]))}
        return out

    def site_name(ctx: Ctx, owner: bytes, name: str) -> str:
        """`name`, or for someone whose profile isn't held, @name@host where their site is
        known (read anywhere: no "here"); else the stand-in."""
        if name != stand_in(owner):
            return name
        loc = ctx.get("microblog.location@1", owner)
        return (location_handle(loc) if loc else None) or name

    def card_dict(ctx: Ctx, eid: bytes, nested: bool) -> dict:
        """card-data in the shape the shared renderer takes (render.card_html)."""
        d = ctx.get("microblog.card-data@1", eid)
        c = {"id": object_text(eid), "owner": identity_text(d["owner"]), "_owner": d["owner"], "state": d["state"],
             "mine": d["owner"] == me}
        if d["state"] != "ok":
            return c
        c.update(kind=d["kind"], name=site_name(ctx, d["owner"], d["name"]), created=d["created"])
        if d["kind"] == "repost":
            c["target"] = card_dict(ctx, d["target"], nested) if d["target"] else None
            return c
        if d["kind"] == "remote":
            c.update(remote=d["remote"], mine=False)
            return c
        c.update(edited=d["edited"], title=d.get("title"), text=d["text"], tags=d["tags"], _at=d.get("at") or {},
                 squares=d.get("squares") or {},
                 reply_name=site_name(ctx, owner_of(d["reply_to"]), d["reply_name"])
                 if d["reply_to"] is not None and d["reply_name"] else d["reply_name"], syntax=d.get("syntax") or [],
                 features=ctx.get("microblog.features@1") if d.get("syntax") else [],
                 look=ctx.get("microblog.look@1", eid),
                 reply_to=object_text(d["reply_to"]) if d["reply_to"] else None,
                 embeds=[{**m, "id": object_text(m["id"]), "_oid": m["id"]} for m in d["embeds"]],
                 quote=card_dict(ctx, d["quote"], True) if d["quote"] is not None and not nested else None,
                 web=d.get("web"))
        room = square_room(ctx, d["room"]) if d.get("room") is not None else None
        if room is not None:  # (in a square: its name, linked to its page)
            c["square"] = {"id": object_text(d["room"]), "name": str(room.get("name") or ""), "_rid": d["room"]}
        if not nested:
            c["counts"] = ctx.get("microblog.counts@1", eid)
            c["thread"] = ctx.get("microblog.tree-size@1", [eid, 0])
        return c

    # --- how things look (design C.H) ---------------------------------------------------

    @eng.rule("microblog.features@1")
    def features(ctx: Ctx, _=None):
        """The render features this site runs (text.FEATURES unless its settings turn some off)."""
        off = ctx.config("microblog.features_off") or []
        return [f for f in FEATURES if f not in off]

    @eng.rule("microblog.look@1")
    def look(ctx: Ctx, eid: bytes):
        """An item's look on this site (look.MICROBLOG): {"post": {...}, "embeds": [{...}]}.
        Layers: my presentation record about it (curator), its hints (author), my defaults
        (only for my own items: config) and the schema's guesses; another person's item is capped."""
        e = ctx.entity(eid)
        rec = e.record if e is not None and e.live and e.record else {}
        mine = owner_of(eid) == me
        return look_mod.card_look(rec, mine, ctx.get("microblog.presented@1", eid),
                                  ctx.config("microblog.look_defaults") if mine else None)

    @eng.rule("microblog.presented@1")
    def presented(ctx: Ctx, eid: bytes):
        """My newest presentation record about `eid` ({"hints", "embeds"}, cleaned; {} if none).
        Only mine: another person's is about how they show things on their own pages."""
        for k, _ in reversed(ctx.range("links", *prefix_range(links_prefix("style", eid)), owner=me)):
            p = ctx.entity(entity_of_key(k))
            if p is not None and p.live and p.record and p.record.get("type") == PRESENTATION:
                embs = p.record.get("embeds_look")
                return {"hints": look_mod.clean_hints(p.record.get("hints")),
                        "embeds": [look_mod.embed_look(x) if isinstance(x, dict) else {}
                                   for x in (embs if isinstance(embs, list) else [])[:16]]}
        return {}

    class SiteLinks(render.Links):
        """The published site's links: relative within it, to followed
        accounts' sites otherwise; only the owner's images (they're
        published with this site)."""

        def __init__(self, ctx: Ctx, depth: int):
            self.ctx, self.depth = ctx, depth

        def post(self, cid):
            from coulomb.ids import parse_object
            return post_href(self.ctx, parse_object(cid), self.depth)

        def tag_href(self, c):
            return (lambda t: f"{_rel(self.depth)}tag/{tag_slug(t)}.html") if c["mine"] else None

        def at_href(self, c):
            """@mentions link to the person's site (this one's front page for its owner)."""
            def href(h):
                iid = c.get("_at", {}).get(h)
                if iid is None:
                    return None
                return _rel(self.depth) + "index.html" if iid == me else self.ctx.get("microblog.location@1", iid)
            return href if c.get("_at") else None

        def image(self, c, emb):
            return _rel(self.depth) + layout.obj(emb["_oid"]) if c["mine"] else None

        def avatar(self, c):
            return avatar_html(self.ctx, c["_owner"], self.depth)

        def square_ref(self, room: bytes, site: str) -> str | None:
            return square_link(self.ctx, self.ctx.get("microblog.squares-shown@1"), room, site, self.depth)

        def square(self, c):
            """A square's page: this site's, if it shows the square; else its owner's site's."""
            rid = c["square"]["_rid"]
            if rid in self.ctx.get("microblog.squares-shown@1"):
                return _rel(self.depth) + square_path(rid)
            return square_where(self.ctx, rid)

    @eng.rule("microblog.card@1", revision=6)
    def card(ctx: Ctx, key):
        """One post (article, or repost) as HTML. key = [entity, depth, nested(, in a reply
        tree(, full: on its own page, so never collapsed))]."""
        eid, depth, nested = key[:3]
        return render.card_html(card_dict(ctx, eid, nested), SiteLinks(ctx, depth), nested, len(key) > 3 and key[3],
                                full=len(key) > 4 and key[4])

    # --- page chrome --------------------------------------------------------------------

    def page(ctx: Ctx, title: str, body: str, depth: int, here: str = "posts", fresh: bool = False) -> str:
        """A page's chrome. Its header (who, the sections' tabs) is as of when it's drawn
        (`site_me`), but for the picture (style.css's)."""
        rel = _rel(depth)
        prof = site_me(ctx, fresh)
        shown = ["posts", *(["articles"] if prof["articles"] else []), *(["top"] if prof["top"] else []),
                 *(["pictures"] if prof["gallery"] else []), *(["squares"] if prof["squares"] else []), "tags"]
        # discovery for the open web (microblog.syndication): where webmentions go
        wm = ctx.config("microblog.webmention")
        extra = f'<link rel=webmention href="{esc(wm)}">' if wm else ""
        avatar = avatar_html(ctx, me, depth, 56)
        if ctx.config(ROBOTS, None):  # (my profile asks not to be indexed: coulomb.profiles)
            extra += f'<meta name=robots content="{esc(ctx.config(ROBOTS, None))}">'
        return (
            f'<!doctype html><html lang=en><meta charset=utf-8>'
            f'<meta name=viewport content="width=device-width,initial-scale=1">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            f'<meta name=coulomb-identity content="{identity_text(me)}">'
            f'<title>{esc(title)}</title><link rel=stylesheet href="{rel}style.css">'
            f'<script defer src="{rel}site.js"></script>'
            + feed_links(rel, prof["name"], here == "articles") + extra
            + render.site_header(rel, prof["name"], avatar, prof["bio"], shown, here)
            + f'<main>{body.replace(ME_NAME, esc(prof["name"]))}</main></html>'
        )

    def feed_links(rel: str, name: str, articles: bool) -> str:
        """A page's feeds, as readers find them: the posts', and on the Articles pages the
        articles' first."""
        name = esc(name)
        out = (f'<link rel=alternate type="application/atom+xml" title="{name}" href="{rel}feed.xml">'
               f'<link rel=alternate type="application/feed+json" title="{name} (JSON Feed)" href="{rel}feed.json">')
        if articles:
            out = (f'<link rel=alternate type="application/atom+xml" title="{name} · Articles" href="{rel}articles.xml">'
                   f'<link rel=alternate type="application/feed+json" title="{name} · Articles (JSON Feed)" '
                   f'href="{rel}articles.json">') + out
        return out

    # --- how the site is laid out (its public SITE record) ------------------------------

    @eng.rule("microblog.site-prefs@1", revision=2)
    def site_prefs(ctx: Ctx, owner: bytes) -> dict:
        """An account's public choices for its site: {"articles_in_posts"} (yes unless it says),
        and "rank": its Top pages' weights, {axis: thousandths} (empty: no Top; design C.RK)."""
        for k, _ in ctx.range("time", *prefix_range(time_prefix(SITE)), owner=owner, reverse=True, limit=4):
            e = ctx.entity(entity_of_key(k))
            if e is not None and e.live and isinstance(e.record, dict):
                return schema_site_prefs(e.record)
        return schema_site_prefs(None)

    def top_weights(ctx) -> dict[str, float]:
        """My Top pages' weights (none: no Top)."""
        return {a: m / 1000 for a, m in ctx.get("microblog.site-prefs@1", me)["rank"].items()}

    def main_spec(ctx) -> list:
        """The site's Posts: everything, or (articles apart) all but the articles. `ctx`: a
        rule's, or the engine (routes)."""
        return ["feed"] if ctx.get("microblog.site-prefs@1", me)["articles_in_posts"] else ["posts"]

    def carries(ctx, spec) -> bool:
        """Whether a list's manifest carries its items' post pages and search shards: the
        site's Posts list, and Articles when apart (each item in exactly one)."""
        main = main_spec(ctx)
        return spec == main or (spec[0] == "articles" and main[0] == "posts")

    # --- paged lists --------------------------------------------------------------------

    marks = page_target.bit_length() - 1
    if 1 << marks != page_target:
        raise ValueError("page_target must be a power of two")

    @eng.rule("microblog.pages@1")
    def pages(ctx: Ctx, spec):
        """[[name, start]] oldest first. A page starts at each boundary key
        (and the first page at the list's start), so historical pages keep
        their names and contents. Reads only boundary keys: O(pages)."""
        starts = []
        for map_, prefix in _sources(spec):
            rows = ctx.range(map_, *prefix_range(prefix), owner=me, marks=marks)
            starts += [k[len(prefix):] for k, _ in rows]
        starts.sort()
        first = starts[0] if starts else None
        if not starts or _list_range(ctx, spec, me, None, first, limit=1):
            starts.insert(0, b"")  # items before the first boundary (or no boundary yet)
        if starts == [b""] and not _list_range(ctx, spec, me, limit=1):
            return []
        return [[page_name(lo), lo] for lo in starts]

    def _seek(ctx: Ctx, spec, lo: bytes, hi: bytes | None, reverse: bool):
        """Nearest boundary suffix in [lo, hi) of the list (lowest, or highest if reverse)."""
        best = None
        for map_, prefix in _sources(spec):
            rows = ctx.range(map_, prefix + lo, prefix + hi if hi is not None else prefix_range(prefix)[1],
                             owner=me, marks=marks, limit=1, reverse=reverse)
            if rows:
                k = rows[0][0][len(prefix):]
                if best is None or (k > best if reverse else k < best):
                    best = k
        return best

    def _nonempty(ctx: Ctx, spec, lo: bytes, hi: bytes | None) -> bool:
        return bool(_list_range(ctx, spec, me, lo, hi, limit=1))

    @eng.rule("microblog.bounds@1")
    def bounds(ctx: Ctx, key):
        """[lo, hi, older, newer] for the page starting at `lo` (b"" is the
        first page; older/newer are page starts or None). Found by seeking to
        the neighboring boundaries, so the dependencies are just the gaps
        around this page: a new boundary key changes the bounds of the two
        pages it falls between and nothing else. None if no such page."""
        spec, lo = key
        if lo and _seek(ctx, spec, lo, lo + b"\x00", False) is None:
            return None  # no longer a boundary
        hi = _seek(ctx, spec, lo + b"\x00" if lo else b"", None, False)
        if not lo:
            if hi == b"" or not _nonempty(ctx, spec, b"", hi):
                return None  # the list is empty or starts at a boundary
            return [lo, hi, None, hi]
        prev = _seek(ctx, spec, b"", lo, True)
        older = prev if prev is not None else (b"" if _nonempty(ctx, spec, b"", lo) else None)
        return [lo, hi, older, hi]

    @eng.rule("microblog.list@1")
    def list_data(ctx: Ctx, key):
        """One page of a list: {"items": entity ids, newest first, "newer",
        "older": neighbouring page starts or None}; None if no such page."""
        spec, start = key
        b = ctx.get("microblog.bounds@1", [spec, start])
        if b is None:
            return None
        lo, hi, older, newer = b
        return {"items": [eid for _, eid in reversed(_list_range(ctx, spec, me, lo, hi))],
                "newer": newer, "older": older}

    @eng.rule("microblog.list-start@1")
    def list_start(ctx: Ctx, spec):
        """Start of the newest page of a list (what index.html and
        tag/<slug>.html show), or None if the list is empty."""
        newest = _seek(ctx, spec, b"", None, True)  # the last boundary, if any
        if newest is None and not _nonempty(ctx, spec, b"", None):
            return None
        return newest or b""

    def list_body(ctx: Ctx, spec, start: bytes, depth: int) -> str:
        d = ctx.get("microblog.list@1", [spec, start])
        if d is None:
            return "<p class=gone>Nothing here yet.</p>"
        newer, older = d["newer"], d["older"]
        items = feed_threads(ctx, d["items"], depth)
        rel = _rel(depth)
        newer_a = f'<a rel=prev href="{esc(rel + _list_path(spec, page_name(newer)))}">← newer</a>' \
            if newer is not None else ""
        older_a = f'<a rel=next href="{esc(rel + _list_path(spec, page_name(older)))}">older →</a>' \
            if older is not None else ""
        nav = f"<nav class=pager><span>{newer_a}</span><span>{older_a}</span></nav>"
        return "".join(items) + nav

    def feed_threads(ctx: Ctx, eids: list, depth: int) -> list[str]:
        """A list page's posts, each with its newest replies under it, as the app's feed shows them
        (render.threaded): a reply already under a post here isn't shown again on its own."""
        threads = []
        for eid in eids:
            d = ctx.get("microblog.card-data@1", eid)
            post = d["state"] == "ok" and d["kind"] in ("post", "article")
            tree = ctx.get("microblog.feed-tree@1", [eid, depth, 0]) if post else {"html": "", "ids": []}
            rest = max(0, len(ctx.get("microblog.replies@1", eid)) - FEED_WIDTH) if post else 0
            threads.append((eid, d, tree, rest))
        under = {i for _, _, t, _ in threads for i in t["ids"]}
        shown = under | {eid for eid, d, _, _ in threads if d.get("kind") != "repost"}
        grew = True
        while grew:  # (a reply to one of those is under it too)
            grew = False
            for eid, d, _, _ in threads:
                if d.get("kind") in ("post", "article") and d.get("reply_to") in shown and eid not in under:
                    under.add(eid)
                    shown.add(eid)
                    grew = True
        links, out = SiteLinks(ctx, depth), []
        for eid, _d, tree, rest in threads:
            if eid in under:
                continue
            more = tree["html"] + render.rest_html({"id": object_text(eid)}, rest, links)
            out.append(f'<div class=post-thread id="t-{esc(object_text(eid))}">'
                       f'{ctx.get("microblog.card@1", [eid, depth, False])}'
                       + (f"<div class=tree>{more}</div>" if more else "") + "</div>")
        return out

    @eng.rule("microblog.feed-tree@1")
    def feed_tree(ctx: Ctx, key):
        """A post's newest replies on a list page, nested: FEED_WIDTH a level, FEED_DEPTH levels
        (the rest on its own page). key = [post, depth, level] -> {"html", "ids" (every reply in it)};
        each branch is its own memo, so a new reply re-renders only the branches above it."""
        eid, depth, level = key
        links, out, ids = SiteLinks(ctx, depth), [], []
        for r in render.newest(ctx.get("microblog.replies@1", eid), FEED_WIDTH):
            kids = ctx.get("microblog.replies@1", r)
            deeper = level + 1 < FEED_DEPTH
            sub = ctx.get("microblog.feed-tree@1", [r, depth, level + 1]) if kids and deeper else {"html": "", "ids": []}
            ids += [r, *sub["ids"]]
            out.append(render.branch(ctx.get("microblog.card@1", [r, depth, False, True]), sub["html"],
                                     card_dict(ctx, r, True) | {"thread": ctx.get("microblog.tree-size@1", [r, 0])},
                                     links, more=bool(kids) and not deeper,
                                     rest=max(0, len(kids) - FEED_WIDTH) if deeper else 0))
        return {"html": "".join(out), "ids": ids}

    def list_chrome(ctx: Ctx, spec, body: str, depth: int, fresh: bool = False) -> str:
        title = site_me(ctx, fresh)["name"]
        head = ""
        if spec[0] == "tag":
            title += f" · #{spec[1]}"
            head = f"<h2>#{esc(spec[1])}</h2>"
        elif spec[0] == "articles":
            title += " · Articles"
        here = {"feed": "posts", "posts": "posts", "tag": "tags", "articles": "articles"}[spec[0]]
        return page(ctx, title, f"<div class=page>{head}{body}</div>", depth, here, fresh)

    @eng.rule("microblog.page@1", revision=1)
    def list_page(ctx: Ctx, key):
        spec, start = key
        depth = 2 if spec[0] == "tag" else 1
        return list_chrome(ctx, spec, list_body(ctx, spec, start, depth), depth)

    @eng.rule("microblog.list-head@1", revision=1)
    def list_head(ctx: Ctx, spec):
        """Newest page of a list at a fixed path (index.html, tag/<slug>.html)."""
        depth = 1 if spec[0] == "tag" else 0
        start = ctx.get("microblog.list-start@1", spec)
        if start is None:
            return list_chrome(ctx, spec, f"<p class=gone>No {'articles' if spec[0] == 'articles' else 'posts'} yet.</p>",
                               depth, spec[0] != "tag")
        return list_chrome(ctx, spec, list_body(ctx, spec, start, depth), depth, spec[0] != "tag")  # (a tag's: lazily)

    # --- post pages ---------------------------------------------------------------------

    def hidden(ctx: Ctx, eid) -> bool:
        """Whether I hid it on my pages: a presentation record of mine about it says "hidden"
        (the curator layer; design C.AP.9)."""
        return (ctx.get("microblog.presented@1", eid).get("hints") or {}).get("hidden") in (True, "all")

    @eng.rule("microblog.replies@1", revision=3)
    def replies(ctx: Ctx, eid: bytes):
        """Direct replies to a post (entity ids), oldest first; not those I hid, nor, in a square,
        those its moderators left out (design C.SQ)."""
        rs = (ctx.entity(entity_of_key(k)) for k, _ in ctx.range("links", *prefix_range(links_prefix("reply", eid))))
        return [r.id for r in sorted((r for r in rs if r is not None and not hidden(ctx, r.id)
                                      and not squares.moderated(ctx, r.record, r.id)),
                                     key=lambda r: (r.created or 0, r.id))]

    @eng.rule("microblog.thread@1")
    def thread(ctx: Ctx, eid: bytes):
        """{"ancestors": ids oldest first (up to THREAD_DEPTH), "replies":
        direct replies oldest first} around a post."""
        e = ctx.entity(eid)
        chain, cur = [], e
        while cur is not None and cur.record and len(chain) < THREAD_DEPTH:
            parent = first_oid(cur.record, "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = ctx.entity(parent)
        return {"ancestors": list(reversed(chain)), "replies": ctx.get("microblog.replies@1", eid)}

    @eng.rule("microblog.reply-tree@1")
    def reply_tree(ctx: Ctx, key):
        """The replies under a post, nested, as HTML (on post pages). key =
        [post, level]; each branch is its own memo, so a new reply re-renders
        only the branches above it."""
        eid, level = key
        out = []
        for r in ctx.get("microblog.replies@1", eid):
            kids = ctx.get("microblog.replies@1", r)
            deeper = level + 1 < TREE_DEPTH
            children = ctx.get("microblog.reply-tree@1", [r, level + 1]) if kids and deeper else ""
            out.append(render.branch(ctx.get("microblog.card@1", [r, 1, False, True]), children,
                                     card_dict(ctx, r, True) | {"thread": ctx.get("microblog.tree-size@1", [r, 0])},
                                     SiteLinks(ctx, 1), more=bool(kids) and not deeper))
        return "".join(out)

    @eng.rule("microblog.tree-size@1")
    def tree_size(ctx: Ctx, key):
        """How many replies the tree under a post shows (all levels)."""
        eid, level = key
        rs = ctx.get("microblog.replies@1", eid)
        return len(rs) + (sum(ctx.get("microblog.tree-size@1", [r, level + 1]) for r in rs)
                          if level + 1 < TREE_DEPTH else 0)

    def comments(ctx: Ctx, replies: list) -> str:
        """A post's direct replies as its microformats `u-comment`s, where each one is (its page,
        or a reply from elsewhere's own address): what a site told of the post reads when it's
        sent again (Salmention), to show the replies under its own post. Not shown: the
        replies section draws them."""
        links, out = SiteLinks(ctx, 1), []
        for r in replies:
            c = card_dict(ctx, r, False)
            href = (c.get("remote") or {}).get("url") if c.get("kind") == "remote" else \
                links.post(c["id"]) if c.get("state") == "ok" else None
            if href:
                out.append(f'<a class=u-comment href="{esc(href)}"></a>')
        return f"<div hidden>{''.join(out)}</div>" if out else ""

    @eng.rule("microblog.post@1", revision=4)
    def post_page(ctx: Ctx, eid: bytes):
        e = ctx.entity(eid)
        t = ctx.get("microblog.thread@1", eid)
        anc = "".join(ctx.get("microblog.card@1", [p, 1, False]) for p in t["ancestors"])
        title = site_me(ctx)["name"]
        if e is not None and e.live and e.record:
            title += ": " + str(e.record.get("title") or e.record.get("text", ""))[:60]
        n = ctx.get("microblog.tree-size@1", [eid, 0])
        tree = ctx.get("microblog.reply-tree@1", [eid, 0]) if t["replies"] else ""
        # (a card a list shows collapsed, as a list shows it: site.js's for a list it fills)
        summary = f'<template class=summary>{ctx.get("microblog.card@1", [eid, 1, False])}</template>' \
            if render.collapsed(card_dict(ctx, eid, False), False) else ""
        focus = ctx.get("microblog.card@1", [eid, 1, False, False, True])
        said = comments(ctx, t["replies"])
        if said and focus.endswith("</article>"):  # (inside the post's h-entry, so they're its u-comments)
            focus = focus[:-len("</article>")] + said + "</article>"
        body = (f'<div class=ancestors>{anc}</div>' if anc else "") + \
            f'<div class=focus>{focus}</div>{summary}' + \
            (f'<section class=replies-section><h2 class=replies-head>{render.plural(n, "reply", "replies")}</h2>'
             f'<div class=tree>{tree}</div></section>' if tree else "")
        article = e is not None and e.live and (e.record or {}).get("type") == ARTICLE
        return page(ctx, title, body, 1, "articles" if article else "posts")

    # --- tags ---------------------------------------------------------------------------

    @eng.rule("microblog.tags@1")
    def tags(ctx: Ctx, _):
        """{tag: count} of my tags. Distinct tags by seeking: one limit-1 read
        per tag, each depending only on the gap before that tag's first key,
        so posting with an existing tag re-reads nothing here but its count."""
        out: dict[str, int] = {}
        lo, hi = prefix_range(links_prefix("tag"))
        while True:
            rows = ctx.range("links", lo, hi, owner=me, limit=1)
            if not rows:
                break
            t = unckey(rows[0][0])[1]
            if isinstance(t, str):
                out[t] = ctx.get("microblog.tag-count@1", t)
            lo = prefix_range(links_prefix("tag", t))[1]
        return out

    @eng.rule("microblog.tag-count@1")
    def tag_count(ctx: Ctx, t: str):
        return ctx.count("links", *prefix_range(links_prefix("tag", t)), owner=me)

    @eng.rule("microblog.tags-page@1")
    def tags_page(ctx: Ctx, _):
        ts = ctx.get("microblog.tags@1")
        items = "".join(f'<li><a href="tag/{tag_slug(t)}.html">#{esc(t)}</a> ({n})</li>' for t, n in ts.items())
        return page(ctx, "Tags", f'<div class=page><h2>Tags</h2><ul class=tags>{items}</ul></div>', 0, "tags", True)

    # --- Top: the best of each month and year, by my weights (design C.RK) ------------------

    @eng.rule("microblog.rank-raw@1")
    def rank_raw(ctx: Ctx, eid: bytes):
        """A post's raw values (rank.Features.site_raw): whole numbers, settled after a week."""
        e = ctx.entity(eid)
        if e is None or not e.live or e.record is None:
            return None
        return rank.Features(ctx, me, (), None).site_raw(e)

    @eng.rule("microblog.rank-months@1")
    def rank_months(ctx: Ctx, _=None) -> list[str]:
        """The months ("YYYY-MM", UTC) with my posts or articles, newest first: one seek each."""
        months = set()
        for t in WRITTEN:
            prefix = time_prefix(t)
            lo, hi = prefix_range(prefix)
            while rows := ctx.range("time", lo, hi, owner=me, limit=1):
                m = rank.month_of(unckey(rows[0][0][len(prefix):])[0])
                months.add(m)
                lo = prefix + ckey(rank.month_bounds(m)[1])
        return sorted(months, reverse=True)

    @eng.rule("microblog.rank-month@1")
    def rank_month(ctx: Ctx, month: str) -> list:
        """A month's posts and articles, newest first: [[entity, created, raw values]]."""
        start, end = rank.month_bounds(month)
        rows = []
        for t in WRITTEN:
            prefix = time_prefix(t)
            rows += [k[len(prefix):] for k, _ in ctx.range("time", prefix + ckey(start), prefix + ckey(end), owner=me)]
        out = []
        for suffix in sorted(rows, reverse=True):
            eid = entity_of_key(suffix)
            raw = ctx.get("microblog.rank-raw@1", eid)
            if raw is not None:
                out.append([eid, unckey(suffix)[0], raw])
        return out

    @eng.rule("microblog.rank-month-file@1")
    def rank_month_file(ctx: Ctx, month: str) -> str:
        """rank/YYYY-MM.json: every post's raw values that month (anyone's weights apply to them)."""
        posts = [[post_path(eid), c, raw] for eid, c, raw in ctx.get("microblog.rank-month@1", month)]
        return json.dumps({"month": month, "ages": list(rank.AGES), "posts": posts}, separators=(",", ":"),
                          sort_keys=True)  # (a memo comes back in the codec's order: one order for all)

    @eng.rule("microblog.rank-table-file@1")
    def rank_table_file(ctx: Ctx, _=None) -> str:
        """rank/table.json: the reference the Top pages were scored against."""
        return json.dumps(ctx.config(RANK_TABLE) or {}, separators=(",", ":"), sort_keys=True)

    @eng.rule("microblog.top-list@1")
    def top_list(ctx: Ctx, period: str) -> list:
        """The best rank.KEEP of a month ("YYYY-MM": scored from its raw values) or of a year
        ("YYYY": its months' lists merged), best first: [[score (millionths), created, entity]].
        Every list is under one table and one set of weights, so the merge is exact."""
        weights, t = top_weights(ctx), ctx.config(RANK_TABLE)
        if not weights or not isinstance(t, dict):
            return []
        if len(period) == 4:
            months = [m for m in ctx.get("microblog.rank-months@1") if m.startswith(period + "-")]
            return rank.merge_top([ctx.get("microblog.top-list@1", m) for m in months], rank.KEEP)
        table = rank.Table.from_json(t)
        rows = [[rank.site_score(raw, table.at - c, table, weights), c, eid]
                for eid, c, raw in ctx.get("microblog.rank-month@1", period)]
        rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
        return rows[:rank.KEEP]

    def period_name(period: str, short: bool = False) -> str:
        if len(period) == 4:
            return period
        d = datetime(int(period[:4]), int(period[5:7]), 1, tzinfo=UTC)
        return d.strftime("%b" if short else "%B %Y")

    @eng.rule("microblog.top-page@1", revision=1)
    def top_page(ctx: Ctx, period: str) -> str:
        """top/YYYY-MM.html, top/YYYY.html: the period's best, best first."""
        n = rank.MONTH_TOP if len(period) == 7 else rank.YEAR_TOP
        eids = [r[2] for r in ctx.get("microblog.top-list@1", period)[:n]]
        name = period_name(period)
        up = (f'<a href="{period[:4]}.html">{period[:4]}</a> · ' if len(period) == 7 else "") \
            + '<a href="../top.html">All</a>'
        body = "".join(feed_threads(ctx, eids, 1)) or "<p class=gone>Nothing here yet.</p>"
        months = [m for m in ctx.get("microblog.rank-months@1") if m.startswith(period)]
        data = (f' data-rank="{esc(" ".join(f"rank/{m}.json" for m in months))}" data-n={n}'
                f' data-weights="{esc(json.dumps(ctx.get("microblog.site-prefs@1", me)["rank"], sort_keys=True))}"')
        return page(ctx, f"{site_me(ctx)['name']} · Top of {name}",
                    f"<div class=page{data}><h2>Top of {esc(name)}</h2><p class=muted>{up}</p>{body}</div>", 1, "top")

    @eng.rule("microblog.top-index@1")
    def top_index(ctx: Ctx, _=None) -> str:
        """top.html: each year, and its months."""
        months = ctx.get("microblog.rank-months@1")
        items = "".join(
            f'<li><a href="top/{y}.html">{y}</a>: '
            + " · ".join(f'<a href="top/{m}.html">{period_name(m, True)}</a>' for m in months if m[:4] == y) + "</li>"
            for y in sorted({m[:4] for m in months}, reverse=True))
        return page(ctx, f"{site_me(ctx, True)['name']} · Top",
                    f"<div class=page><h2>Top</h2><ul class=periods>{items}</ul></div>", 0, "top", True)

    @eng.rule("microblog.top-files@1")
    def top_files(ctx: Ctx, _=None) -> dict:
        """The Top section, when my site has weights: its pages, and the raw values and the
        table behind them (rank/)."""
        if not top_weights(ctx):
            return {"files": {}}
        months = ctx.get("microblog.rank-months@1")
        files = {"top.html": ["microblog.top-index@1", None], "rank/table.json": ["microblog.rank-table-file@1", None]}
        for m in months:
            files[f"rank/{m}.json"] = ["microblog.rank-month-file@1", m]
            files[f"top/{m}.html"] = ["microblog.top-page@1", m]
        for y in {m[:4] for m in months}:
            files[f"top/{y}.html"] = ["microblog.top-page@1", y]
        return {"files": files}

    # --- Atom ---------------------------------------------------------------------------

    def feed_posts(ctx: Ctx, which=None):
        """(the public posts and articles the feeds hold: the site's Posts', or with `which`
        "articles", its Articles'): [(entity, published, updated)], ISO times, newest first. At
        least the site's span (its SITE record's "feed"): its last "posts", and every one from the
        "days" before the newest (counted from the newest, not from now: a feed changes only when
        the site does, the same on every device), FEED_MOST at most."""
        span = ctx.get("microblog.site-prefs@1", me)["feed"]
        rows = []
        types = (ARTICLE,) if which == "articles" else WRITTEN if main_spec(ctx) == ["feed"] else (POST,)
        for t in types:
            p = time_prefix(t)
            rows += [(k[len(p):], k) for k, _ in ctx.range("time", *prefix_range(p), owner=me, reverse=True,
                                                         limit=FEED_MOST)]
        out, since = [], None
        for _, k in sorted(rows, reverse=True):
            e = ctx.entity(entity_of_key(k))
            if not (e and e.live and e.record):
                continue
            if since is None:
                since = e.created - span["days"] * 86_400_000
            if len(out) >= FEED_MOST or (len(out) >= span["posts"] and e.created < since):
                break
            out.append((e, iso_time(e.created), iso_time(e.entry["m"])))
        return out

    def iso_time(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, UTC).isoformat()

    def feed_file(which, ext: str) -> str:
        return f"{'articles' if which == 'articles' else 'feed'}.{ext}"

    class FeedLinks(SiteLinks):
        """A feed's links: the site's, made absolute (a reader shows a post away from its site)."""

        def __init__(self, ctx: Ctx, base: str):
            super().__init__(ctx, 0)
            self.base = base

        def _abs(self, href: str | None) -> str | None:
            return href if not href or "://" in href else self.base + href

        def _abs_fn(self, fn):
            return (lambda x: self._abs(fn(x))) if fn is not None else None

        def post(self, cid):
            return self._abs(super().post(cid))

        def tag_href(self, c):
            return self._abs_fn(super().tag_href(c))

        def at_href(self, c):
            return self._abs_fn(super().at_href(c))

        def image(self, c, emb):
            return self._abs(super().image(c, emb))

        def square_ref(self, room: bytes, site: str) -> str | None:
            return self._abs(super().square_ref(room, site))

    def feed_entry(ctx: Ctx, e, links: FeedLinks, name: str) -> tuple[dict, str]:
        """(a feed entry's post as the renderer takes it, and its HTML; `name`: mine, as the
        pages put it in for ME_NAME)."""
        c = card_dict(ctx, e.id, False)
        return c, render.feed_html(c, links).replace(ME_NAME, esc(name))

    def feed_parent(c: dict, links: FeedLinks) -> tuple[str, str | None] | None:
        """What an entry replies to: (its id, its address), or None."""
        if c.get("reply_to"):
            return f'urn:coulomb:{c["reply_to"]}', links.post(c["reply_to"])
        web = c.get("web") or {}
        return (web["url"], web["url"]) if web.get("rel") == "reply" and web.get("url") else None

    def feed_about(ctx: Ctx, base: str) -> dict:
        """Who the feed is by, as a reader shows it: {"name", "bio", "icon" (my picture's address)}."""
        prof = site_me(ctx, True)
        h = ctx.config(HEADER, None)
        av = h.get("avatar") if isinstance(h, dict) and isinstance(h.get("avatar"), str) else None
        icon = base + av if base and av and _SAFE_PATH.fullmatch(av) and ".." not in av else None
        return {**prof, "icon": icon}

    @eng.rule("microblog.atom@1", revision=3)
    def atom(ctx: Ctx, which):
        """The Atom feed: of the site's Posts (key None: feed.xml), or its Articles ("articles").
        A post with no title has an empty one (a reader shows it as a note, not its first words
        twice); a reply says what it answers (RFC 4685's thr:in-reply-to, and in its text)."""
        base = ctx.config("microblog.base_url") or ""
        hub = ctx.config("microblog.websub_hub")
        prof = feed_about(ctx, base)
        links = FeedLinks(ctx, base)
        title = prof["name"] + (" · Articles" if which == "articles" else "")
        entries, updated = [], None
        for e, published, changed in feed_posts(ctx, which):
            updated = max(updated or changed, changed)
            c, html = feed_entry(ctx, e, links, prof["name"])
            parent = feed_parent(c, links)
            thr = (f'<thr:in-reply-to ref="{esc(parent[0])}"'
                   + (f' href="{esc(parent[1])}"' if parent[1] else "") + "/>") if parent else ""
            entries.append(
                f"<entry><id>urn:coulomb:{object_text(e.id)}</id><title>{esc(e.record.get('title') or '')}</title>"
                f'<link href="{esc(base + post_path(e.id))}"/><published>{published}</published>'
                f'<updated>{changed}</updated>{thr}<content type="html">{esc(html)}</content></entry>')
        return ('<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom" '
                'xmlns:thr="http://purl.org/syndication/thread/1.0">'
                f"<id>urn:coulomb:{identity_text(me)}{':articles' if which == 'articles' else ''}</id>"
                f"<title>{esc(title)}</title>"
                + (f"<subtitle>{esc(prof['bio'])}</subtitle>" if prof.get("bio") else "")
                + (f"<icon>{esc(prof['icon'])}</icon><logo>{esc(prof['icon'])}</logo>" if prof["icon"] else "")
                + f"<author><name>{esc(prof['name'])}</name>{f'<uri>{esc(base)}</uri>' if base else ''}</author>"
                f'<link href="{esc(base)}"/>'
                + (f'<link rel="self" href="{esc(base)}{feed_file(which, "xml")}"/>' if base else "")
                + (f'<link rel="hub" href="{esc(hub)}"/>' if hub else "")
                + f'<updated>{updated or "1970-01-01T00:00:00+00:00"}</updated>{"".join(entries)}</feed>')

    @eng.rule("microblog.jsonfeed@1", revision=2)
    def jsonfeed(ctx: Ctx, which):
        """JSON Feed 1.1 (jsonfeed.org): the Atom feed's posts, for readers that prefer JSON. What
        a reply answers is also in "_coulomb" ({"in_reply_to": its address}: JSON Feed has no field)."""
        base = ctx.config("microblog.base_url") or ""
        hub = ctx.config("microblog.websub_hub")
        prof = feed_about(ctx, base)
        links = FeedLinks(ctx, base)
        items = []
        for e, published, changed in feed_posts(ctx, which):
            c, html = feed_entry(ctx, e, links, prof["name"])
            parent = feed_parent(c, links)
            items.append({"id": f"urn:coulomb:{object_text(e.id)}", "url": base + post_path(e.id),
                          **({"title": e.record["title"]} if e.record.get("title") else {}),
                          "content_html": html, "date_published": published,
                          **({"date_modified": changed} if changed != published else {}),
                          **({"_coulomb": {"in_reply_to": parent[1]}} if parent and parent[1] else {})})
        author = {"name": prof["name"], **({"url": base} if base else {}), **({"avatar": prof["icon"]} if prof["icon"] else {})}
        feed = {"version": "https://jsonfeed.org/version/1.1",
                "title": prof["name"] + (" · Articles" if which == "articles" else ""),
                **({"description": prof["bio"]} if prof.get("bio") else {}),
                **({"icon": prof["icon"], "favicon": prof["icon"]} if prof["icon"] else {}),
                "authors": [author], "items": items}
        if base:
            feed.update(home_page_url=base, feed_url=base + feed_file(which, "json"))
        if hub:
            feed["hubs"] = [{"type": "WebSub", "url": hub}]
        return json.dumps(feed, ensure_ascii=False, separators=(",", ":"))

    # --- the site manifest --------------------------------------------------------------

    @eng.rule("microblog.static@1", revision=8)
    def static(ctx: Ctx, name: str):
        if name == "style.css":  # (and my picture of the moment: every page draws it from here)
            h = ctx.config(HEADER, None)
            av = h.get("avatar") if isinstance(h, dict) and isinstance(h.get("avatar"), str) else None
            return CSS + render.my_avatar_css(av if av and _SAFE_PATH.fullmatch(av) else None, me)
        return {"site.js": SITE_JS, ".nojekyll": ""}[name]

    # --- search data (site.js reads it; the pages work without) ---------------------------

    @eng.rule("microblog.search-list@1", revision=2)
    def search_list(ctx: Ctx, _):
        """The newest shard (one per page of the site's Posts, each naming the next older one,
        so a new post rewrites its page's shard, and this only when a page starts: a seek);
        "articles": Articles' newest, when they're apart (a chain of its own)."""
        out = {}
        for name, spec in (("newest", main_spec(ctx)), ("articles", ["articles"])):
            if carries(ctx, spec):
                start = ctx.get("microblog.list-start@1", spec)
                out[name] = _shard_path(spec, page_name(start)) if start is not None else None
        return json.dumps(out)

    @eng.rule("microblog.search-shard@2")
    def search_shard(ctx: Ctx, key):
        """One page's posts, {"posts": [[path, ms, text, tags]] newest first, "older": shard}.
        key = [spec, start]."""
        spec, start = key
        b = ctx.get("microblog.bounds@1", [spec, start])
        out = []
        for _, eid in reversed(_list_range(ctx, spec, me, b[0], b[1], only=WRITTEN) if b else []):
            e = ctx.entity(eid)
            if e and e.live and e.record:
                out.append([post_path(eid), e.entry["m"], str(e.record.get("text", "")),
                            [t for t in link_targets(e.record, "tag") if isinstance(t, str)]])
        older = _shard_path(spec, page_name(b[2])) if b and b[2] is not None else None
        return json.dumps({"posts": out, "older": older}, ensure_ascii=False, separators=(",", ":"))

    @eng.rule("microblog.site@1", revision=2)
    def site(ctx: Ctx, _):
        """Root manifest: fixed files plus one sub-manifest per feed page and per tag."""
        main = main_spec(ctx)
        files = {"index.html": ["microblog.list-head@1", main], "tags.html": ["microblog.tags-page@1", None],
                 "feed.xml": ["microblog.atom@1", None], "feed.json": ["microblog.jsonfeed@1", None],
                 "articles.xml": ["microblog.atom@1", "articles"], "articles.json": ["microblog.jsonfeed@1", "articles"],
                 "search.json": ["microblog.search-list@1", None],
                 "style.css": ["microblog.static@1", "style.css"], "site.js": ["microblog.static@1", "site.js"],
                 ".nojekyll": ["microblog.static@1", ".nojekyll"]}
        subs = [["microblog.feed-files@1", start] for _n, start in ctx.get("microblog.pages@1", main)]
        subs += [["microblog.tag-files@1", t] for t in ctx.get("microblog.tags@1")]
        subs.append(["microblog.articles-files@1", None])  # (articles.html always: old pages' tabs link to it)
        subs.append(["microblog.top-files@1", None])  # (none without weights)
        shown = ctx.get("microblog.squares-shown@1")
        if shown:
            files["squares.html"] = ["microblog.squares-page@1", None]
        subs += [["microblog.square-files@1", rid] for rid in shown]
        return {"files": files, "subs": subs}

    def list_page_files(ctx: Ctx, spec, start: bytes) -> dict:
        """One page of a list, and when the list carries them (`carries`), its search shard and
        the post pages of the posts on it."""
        name = page_name(start)
        files = {_list_path(spec, name): ["microblog.page@1", [spec, start]]}
        if carries(ctx, spec):
            files[_shard_path(spec, name)] = ["microblog.search-shard@2", [spec, start]]
            b = ctx.get("microblog.bounds@1", [spec, start])
            if b is not None:
                for _, eid in _list_range(ctx, spec, me, b[0], b[1], only=WRITTEN):
                    files[post_path(eid)] = ["microblog.post@1", eid]
        return files

    @eng.rule("microblog.articles-files@1", revision=1)
    def articles_files(ctx: Ctx, _=None):
        """The Articles section: its newest page and the rest (and when apart from the Posts,
        its articles' own pages and search shards)."""
        spec = ["articles"]
        files = {"articles.html": ["microblog.list-head@1", spec]}
        for _n, start in ctx.get("microblog.pages@1", spec):
            files.update(list_page_files(ctx, spec, start))
        return {"files": files}

    @eng.rule("microblog.feed-files@1", revision=1)
    def feed_files(ctx: Ctx, start: bytes):
        """One page of the site's Posts, its search shard, and the post pages of the posts on it."""
        return {"files": list_page_files(ctx, main_spec(ctx), start)}

    @eng.rule("microblog.tag-files@1")
    def tag_files(ctx: Ctx, t: str):
        spec = ["tag", t]
        files = {f"tag/{tag_slug(t)}.html": ["microblog.list-head@1", spec]}
        for n, start in ctx.get("microblog.pages@1", spec):
            files[_list_path(spec, n)] = ["microblog.page@1", [spec, start]]
        return {"files": files}

    # --- squares (design C.SQ): the ones this site shows, from what it holds of them -----

    @eng.rule("microblog.squares-shown@1")
    def squares_shown(ctx: Ctx, _=None) -> list:
        return shown_squares(ctx)

    def square_where(ctx: Ctx, rid: bytes) -> str | None:
        """A square's page on its owner's site (its owner's site shows it, unless they chose not to)."""
        base = ctx.get("microblog.location@1", owner_of(rid))
        return base + square_path(rid) if base else None

    def square_rows(ctx: Ctx, rid: bytes, after, before, n: int) -> list:
        """The threads of a square in [after, before) (scan bounds), newest first, at most `n`:
        not what its team hid, nor what its banned wrote."""
        st = ctx.get("mb.square@1", rid)
        gone, banned = set(st["hidden"]), set(st["banned"])
        out = []
        while len(out) < n:
            got = ctx.scan("mb.sq.site", (rid,), after=after, before=before, reverse=True, limit=2 * n)
            for _, v in got:
                if v["id"] not in gone and owner_of(v["id"]) not in banned:
                    out.append(v["id"])
            if len(got) < 2 * n:
                break
            before = got[-1][0]
        return out[:n]

    @eng.rule("microblog.square-months@1")
    def square_months(ctx: Ctx, rid: bytes) -> list:
        """The months a square has threads in, newest first (a seek a month: O(months))."""
        return index_months(ctx, "mb.sq.site", rid)

    @eng.rule("microblog.square-parts@1")
    def square_parts(ctx: Ctx, key):
        """Where a square's month splits into parts (month_parts)."""
        return month_parts(ctx, "mb.sq.site", key[0], key[1], SQ_MONTH_PART)

    def square_body(ctx: Ctx, rid: bytes, month: str | None, depth: int, part: int = 0) -> str:
        room = square_room(ctx, rid) or {}
        name = str(room.get("name") or "")
        about = f"<p class=muted>{esc(room['about'])}</p>" if room.get("about") else ""
        base = ctx.get("microblog.location@1", owner_of(rid))
        address = (f"<p class='muted square-address'>Join it in a Coulomb app: <code>{esc(base)}#{object_text(rid)}"
                   "</code></p>") if base else ""
        rel = _rel(depth)
        cuts, parts = [], ""
        if month is None:
            eids = square_rows(ctx, rid, None, None, SQ_PAGE)
        else:
            cuts = ctx.get("microblog.square-parts@1", [rid, month])
            eids = square_rows(ctx, rid, *month_range(month, cuts, part), SQ_MONTH_PART)
            parts = parts_nav(month, cuts, part, lambda i: rel + square_path(rid, month, i))
        months = ctx.get("microblog.square-months@1", rid)
        nav = " · ".join(f'<a href="{esc(rel + square_path(rid, m))}"'
                         f'{" aria-current=page" if m == month else ""}>{esc(m)}</a>' for m in months)
        pics = (f'<p><a href="{esc(rel)}gallery/sq/{object_text(rid)}.html">Pictures</a></p>'
                if ctx.config("microblog.nav_gallery") else "")  # (the gallery's page of it, while it's on)
        head = (f"<h2>{render.SQUARE} <a href=\"{esc(rel + square_path(rid))}\">{esc(name)}</a>"
                + (f" · {esc(month)}" if month else "") + f"</h2>{about}{address}{pics}")
        body = "".join(feed_threads(ctx, eids, depth)) or "<p class=gone>Nothing here yet.</p>"
        return head + parts + body + parts + (f"<nav class=square-months>{nav}</nav>" if len(months) > 1 or month
                                               else "")

    @eng.rule("microblog.square-page@1", revision=3)
    def square_page(ctx: Ctx, key):
        """A square's page (its newest threads: key [room, None]) or a month's ([room, "YYYY-MM"(, part)])."""
        rid, month, part = key[0], key[1], (key[2] if len(key) > 2 else 0)
        depth = 1 if month is None else 2  # (sq/<room>.html, sq/<room>/<month>[-<part>].html)
        name = str((square_room(ctx, rid) or {}).get("name") or "")
        title = site_me(ctx, month is None)["name"] + f" · {render.SQUARE} {name}" + (f" · {month}" if month else "")
        return page(ctx, title, f"<div class=page>{square_body(ctx, rid, month, depth, part)}</div>", depth,
                    "squares", month is None)

    @eng.rule("microblog.squares-page@1")
    def squares_page(ctx: Ctx, _=None):
        """squares.html: the squares this site shows."""
        rows = []
        for rid in ctx.get("microblog.squares-shown@1"):
            room = square_room(ctx, rid) or {}
            about = f"<p class=muted>{esc(room['about'])}</p>" if room.get("about") else ""
            rows.append(f'<li><a href="{esc(square_path(rid))}">{render.SQUARE} {esc(str(room.get("name") or ""))}'
                        f"</a>{about}</li>")
        body = f"<ul class=squares>{''.join(rows)}</ul>" if rows else "<p class=gone>No squares.</p>"
        return page(ctx, site_me(ctx, True)["name"] + " · Squares", f"<div class=page>{body}</div>", 0, "squares",
                    True)

    @eng.rule("microblog.square-files@1")
    def square_files(ctx: Ctx, rid: bytes):
        files = {square_path(rid): ["microblog.square-page@1", [rid, None]]}
        for m in ctx.get("microblog.square-months@1", rid):
            files[square_path(rid, m)] = ["microblog.square-page@1", [rid, m]]
            for i in range(1, len(ctx.get("microblog.square-parts@1", [rid, m])) + 1):
                files[square_path(rid, m, i)] = ["microblog.square-page@1", [rid, m, i]]
        return {"files": files}

    # --- routes: what a change can affect (shallow devices, design C.D) -----------------

    @eng.rule("microblog.page-of@1")
    def page_of(ctx: Ctx, key):
        """Start of the page of list `spec` holding sort key `suffix` (the
        nearest boundary at or below it -- strictly below with a third
        element true -- else the first page)."""
        spec, suffix = key[0], key[1]
        b = _seek(ctx, spec, b"", suffix if len(key) > 2 and key[2] else suffix + b"\x00", True)
        return b if b is not None else b""

    def routes(changed) -> tuple[list, list, list, bool]:
        """For changed index keys [(map, key)] (own, and imported), the
        sub-manifests and files to re-derive and the files that are gone --
        on a device that never evaluated the whole site. Over-approximates
        (an unaffected page re-renders to the same bytes); `full` = a change
        every page shows (a profile, a follow's location)."""
        mans: dict = {}
        files: dict = {}
        dels: set = set()
        full = False

        def add_file(path, rule, key):
            files[path] = (path, rule, key)

        def spec_map(spec) -> str:
            return _sources(spec)[0][0]

        main = main_spec(eng)
        reads = SimpleNamespace(get=eng.get, range=store.range)  # (what a rule's ctx would read)

        def head(spec):
            add_file(_head_path(spec), "microblog.list-head@1", spec)
            if carries(eng, spec):
                add_file("search.json", "microblog.search-list@1", None)  # (memoized: unchanged unless a page starts)

        def exists(spec, start) -> bool:
            """Whether the page starting at `start` exists now; if not, its
            file goes (the first page b"" exists only while items precede the
            first boundary)."""
            if eng.get("microblog.bounds@1", [spec, start]) is None:
                dels.add(_list_path(spec, page_name(start)))
                if carries(eng, spec):
                    dels.add(_shard_path(spec, page_name(start)))
                return False
            return True

        def sub(spec, start):
            """The files listed with the page at `start`: a feed page's post
            pages (page-bounded). A tag page lists only itself; its sub-manifest
            (all of the tag's pages, an O(list) boundary scan here) isn't used."""
            if not exists(spec, start):
                return
            if spec == main:
                mans[("microblog.feed-files@1", encode(start))] = ("microblog.feed-files@1", start)
            else:
                for path, (rule, key) in list_page_files(reads, spec, start).items():
                    add_file(path, rule, key)

        def page_file(spec, suffix):
            start = eng.get("microblog.page-of@1", [spec, suffix])
            if exists(spec, start):
                add_file(_list_path(spec, page_name(start)), "microblog.page@1", [spec, start])
            head(spec)

        def list_change(spec, prefix, suffix):
            """`suffix` was added to, removed from, or changed in list `spec`."""
            if spec[0] == "tag" and not store.range(spec_map(spec), *prefix_range(prefix), owner=me, limit=1):
                # the tag is gone: its files go (pages started at removed boundaries go below)
                dels.add(_head_path(spec))
                dels.add(_list_path(spec, page_name(b"")))
            else:
                start = eng.get("microblog.page-of@1", [spec, suffix])
                sub(spec, start)
                page_file(spec, suffix)
            if mark_level(prefix + suffix) >= marks:  # a boundary: the page it starts appears or vanishes
                sub(spec, suffix)
                # the page before it gains or loses the posts after it
                before = _prev_start(spec, suffix)
                sub(spec, before)
                page_file(spec, before)
                # and the page after it: its "older" link pointed at the page before, now at this one (or back)
                after = _next_start(spec, suffix)
                if after is not None:
                    sub(spec, after)

        def top_change(created: int):
            """A post of mine changed in the month of `created`: that month's Top files (C.RK)."""
            if not top_weights(eng):
                return
            m = rank.month_of(created)
            months = eng.get("microblog.rank-months@1")
            for path, rule, key in ((f"rank/{m}.json", "microblog.rank-month-file@1", m),
                                    (f"top/{m}.html", "microblog.top-page@1", m)):
                if m in months:
                    add_file(path, rule, key)
                else:
                    dels.add(path)
            if any(x[:4] == m[:4] for x in months):
                add_file(f"top/{m[:4]}.html", "microblog.top-page@1", m[:4])
            else:
                dels.add(f"top/{m[:4]}.html")
            add_file("top.html", "microblog.top-index@1", None)

        def square_change(rid):
            """Something in a square this site shows: its pages (each re-rendered to the same bytes
            if it didn't change; a new month's page appears)."""
            mans[("microblog.square-files@1", encode(rid))] = ("microblog.square-files@1", rid)

        def time_suffixes(x):
            return [(k, t) for k, t in ((k, _time_type(k)) for k, _ in store.q(
                "SELECT key, value FROM emissions WHERE map='time' AND entity=?", x)) if t in (*WRITTEN, REPOST)]

        def listed(x, e):
            """My pages listing x's card: its post page, and the feed and tag pages it's on."""
            if owner_of(x) != me or e is None:
                return
            if e.record is not None and e.record.get("type") in WRITTEN:
                add_file(post_path(x), "microblog.post@1", x)
            for k, t in time_suffixes(x):
                if main == ["feed"] or t != ARTICLE:
                    page_file(main, k[len(time_prefix(t)):])
                if t == ARTICLE:
                    page_file(["articles"], k[len(time_prefix(t)):])
            for k, _ in store.q("SELECT key, value FROM emissions WHERE map='links' AND entity=?", x):
                el = unckey(k)
                if el[0] == "tag" and isinstance(el[1], str):
                    page_file(["tag", el[1]], k[len(links_prefix("tag", el[1])):])

        def card_locations(x, depth=0, seen=None):
            """Pages that show x's card: its post page, the feed and tag pages
            listing it, its parent's page (as a reply), its descendants' pages
            (as an ancestor), and pages of my reposts and quotes of it."""
            seen = set() if seen is None else seen
            if x in seen:
                return
            seen.add(x)
            e = store.entity(x)
            listed(x, e)
            cur = e  # its ancestors' pages show it in their reply trees, and their cards count it
            for _ in range(max(THREAD_DEPTH, TREE_DEPTH)):
                parent = first_oid(cur.record, "reply") if cur is not None and cur.record is not None else None
                if parent is None:
                    break
                cur = store.entity(parent)
                listed(parent, cur)
                for rel in ("repost", "quote"):
                    for k, _ in store.range("links", *prefix_range(links_prefix(rel, parent)), owner=me):
                        listed(entity_of_key(k), store.entity(entity_of_key(k)))
            frontier = [x]
            for _ in range(THREAD_DEPTH):
                nxt = []
                for n in frontier:
                    for k, _ in store.range("links", *prefix_range(links_prefix("reply", n))):
                        c = entity_of_key(k)
                        if owner_of(c) == me:
                            add_file(post_path(c), "microblog.post@1", c)
                        nxt.append(c)
                frontier = nxt
                if not frontier:
                    break
            for rel in ("repost", "quote"):
                for k, _ in store.range("links", *prefix_range(links_prefix(rel, x)), owner=me):
                    r = entity_of_key(k)
                    if depth == 0:
                        card_locations(r, depth + 1, seen)

        def author_cards(author):
            """Pages showing cards of `author`'s items: imported items are held
            in full, so this is O(their items that link to mine)."""
            if author == me:
                return
            for (x,) in store.q("SELECT DISTINCT entity FROM emissions WHERE map='links' AND owner=?", author):
                card_locations(x)

        for map_, k in changed:
            try:
                eid = entity_of_key(k)
            except ValueError:
                continue
            own = owner_of(eid) == me
            if map_ == "time":
                t = _time_type(k)
                if t == SITE:
                    if own:  # (the site's Posts and Articles are laid out anew: every list page)
                        full = True
                    else:
                        author_cards(owner_of(eid))
                elif t == ROOM and eid in eng.get("microblog.squares-shown@1"):
                    square_change(eid)  # (its name or about)
                    add_file("squares.html", "microblog.squares-page@1", None)
                elif t == PROFILE:
                    if own:  # (its pages draw it as of when they're drawn: only those that follow it)
                        for path, rule, key in head_files():
                            add_file(path, rule, key)
                    else:
                        author_cards(owner_of(eid))
                elif t in (*WRITTEN, REPOST):
                    if own:
                        if t in WRITTEN:
                            top_change(unckey(k)[1])
                        if main == ["feed"] or t != ARTICLE:
                            list_change(main, time_prefix(t), k[len(time_prefix(t)):])
                        if t == ARTICLE:
                            list_change(["articles"], time_prefix(t), k[len(time_prefix(t)):])
                            add_file("articles.xml", "microblog.atom@1", "articles")
                            add_file("articles.json", "microblog.jsonfeed@1", "articles")
                        if t in WRITTEN:
                            add_file("feed.xml", "microblog.atom@1", None)
                            add_file("feed.json", "microblog.jsonfeed@1", None)
                            ent = store.entity(eid)
                            if ent is None or not ent.live:
                                dels.add(post_path(eid))
                    card_locations(eid)
            elif map_ == "links":
                el = unckey(k)
                rel = el[0]
                if rel == "room" and len(el) >= 3 and isinstance(el[1], bytes) and isinstance(el[2], bytes) \
                        and el[1] + el[2] in eng.get("microblog.squares-shown@1"):
                    square_change(el[1] + el[2])
                if rel in ("react", "like", "root", "repost", "quote") and len(el) >= 3 \
                        and isinstance(el[1], bytes) and isinstance(el[2], bytes) and el[1] == me:
                    target = store.entity(el[1] + el[2])  # (one of my posts' engagement: its Top files)
                    if target is not None and target.created is not None:
                        top_change(target.created)
                if rel == "tag" and own and isinstance(el[1], str):
                    list_change(["tag", el[1]], links_prefix("tag", el[1]), k[len(links_prefix("tag", el[1])):])
                    add_file("tags.html", "microblog.tags-page@1", None)
                elif rel in ("reply", "like", "repost", "quote", "react") and len(el) >= 6 \
                        and isinstance(el[1], bytes) and isinstance(el[2], bytes):
                    card_locations(el[1] + el[2])
                elif rel == "style" and own and len(el) >= 3 and isinstance(el[1], bytes) and isinstance(el[2], bytes):
                    card_locations(el[1] + el[2])  # (my presentation record about it: its look)
                elif rel == "follow" and own and isinstance(el[1], bytes):
                    author_cards(el[1])  # the followed author's cards link to its location
        for path in dels:
            files.pop(path, None)
        return list(mans.values()), list(files.values()), sorted(dels), full

    def _next_start(spec, suffix):
        """Start of the first page after the key `suffix` (None: it's in the newest)."""
        best = None
        for map_, prefix in _sources(spec):
            rows = store.range(map_, prefix + suffix + b"\x00", prefix_range(prefix)[1], owner=me, marks=marks, limit=1)
            if rows and (best is None or rows[0][0][len(prefix):] < best):
                best = rows[0][0][len(prefix):]
        return best

    def _prev_start(spec, suffix):
        """Start of the page holding the keys just below `suffix`."""
        return eng.get("microblog.page-of@1", [spec, suffix, True]) if suffix else b""

    def head_files() -> list[tuple]:
        """The files that follow who the site is (HEADER) as it changes: the lists' newest
        pages, the feeds, and style.css (its picture); every other page keeps what it had."""
        return [("index.html", "microblog.list-head@1", main_spec(eng)),
                ("articles.html", "microblog.list-head@1", ["articles"]), ("tags.html", "microblog.tags-page@1", None),
                ("feed.xml", "microblog.atom@1", None), ("feed.json", "microblog.jsonfeed@1", None),
                ("articles.xml", "microblog.atom@1", "articles"), ("articles.json", "microblog.jsonfeed@1", "articles"),
                ("style.css", "microblog.static@1", "style.css"),
                *([("top.html", "microblog.top-index@1", None)] if top_weights(eng) else [])]

    def top_route_files() -> list[tuple]:
        """Every Top file (a new table or new weights: each is scored again)."""
        return [(p, r, k) for p, (r, k) in eng.get("microblog.top-files@1")["files"].items()]

    eng.routes = routes
    eng.head_files = head_files
    eng.top_files = top_route_files

    # --- private, local-only views (never published) ------------------------------------

    @eng.rule("microblog.home@1")
    def home(ctx: Ctx, n: int):
        """Home timeline: the newest n posts and reposts from me and everyone
        synced (entity ids, newest first)."""
        items = []
        for t in (*WRITTEN, REPOST):
            items += [(k[len(time_prefix(t)):], entity_of_key(k))  # (created, owner, digest)
                      for k, _ in ctx.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        items.sort(reverse=True)
        return [eid for _, eid in items[:n]]

    @eng.rule("microblog.timeline@1")
    def timeline(ctx: Ctx, n: int):
        cards = "".join(ctx.get("microblog.card@1", [eid, 0, False]) for eid in ctx.get("microblog.home@1", n))
        return page(ctx, "Home", f"<div class=page><h2>Home</h2>{cards}</div>", 0)

    # (older memos recompute once: counts gained reactions, then likes as ❤️; cards, post pages
    # and the stylesheet moved to the shared look in render.py, with reply trees; the site's
    # manifest and its prefs gained Top, design C.RK; Top pages carry what site.js reorders by)
    for rule in ("microblog.counts@1", "microblog.card@1", "microblog.post@1", "microblog.static@1",
                 "microblog.site@1", "microblog.site-prefs@1", "microblog.top-page@1"):
        eng.upgrade(rule)
    return eng
