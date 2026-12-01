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
    index.html              profile + newest posts
    page/<name>.html        every feed page (stable names)
    post/<id>.html          a post with its thread context and replies
    tags.html, tag/<slug>.html, tag/<slug>/<name>.html
    feed.xml                Atom feed of recent posts
    style.css, .nojekyll
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone

from coulomb import layout
from coulomb.codec import encode
from coulomb.derive import Ctx, Engine
from coulomb.ids import (
    b32,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    prefix_range,
    unckey,
)
from coulomb.index import links_prefix, time_prefix
from coulomb.pages import mark_level, page_name
from coulomb.store import Store

from .schema import FOLLOW, POST, PROFILE, REACTION_MAX, REPOST, first_oid, link_targets
from .text import esc, identicon, render_text

PAGE_TARGET = 16  # power of two: pages are runs between keys with mark_level >= log2(target)
ATOM_ENTRIES = 20
THREAD_DEPTH = 12

CSS = """\
:root{--fg:#1d2329;--muted:#66717c;--line:#e3e7eb;--bg:#fff;--accent:#2a6fdb;--card:#f7f9fa}
@media (prefers-color-scheme:dark){:root{--fg:#e6e9ec;--muted:#98a2ad;--line:#2b3238;--bg:#14181c;
--accent:#6aa5ff;--card:#1b2026}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main,header.site{max-width:40rem;margin:0 auto;padding:0 1rem}a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}header.site{padding-top:1.5rem;padding-bottom:.5rem;border-bottom:1px solid var(--line)}
.who{display:flex;gap:.75rem;align-items:center}.who h1{font-size:1.3rem;margin:0}.bio{color:var(--muted);margin:.4rem 0}
nav.site{display:flex;gap:1rem;font-size:.9rem;margin-top:.5rem}.avatar{border-radius:50%;flex:none}
article.card{display:flex;gap:.7rem;padding:.9rem 0;border-bottom:1px solid var(--line)}
article.card .body{min-width:0;flex:1}.meta{color:var(--muted);font-size:.85rem}.meta b{color:var(--fg)}
.text p{margin:.3rem 0;overflow-wrap:anywhere}.counts{color:var(--muted);font-size:.85rem;display:flex;gap:1rem}
.quote{border:1px solid var(--line);border-radius:.6rem;padding:.2rem .7rem;margin:.4rem 0;background:var(--card)}
.quote article.card{border:0;padding:.4rem 0}.repost-note{color:var(--muted);font-size:.85rem}
.ancestors{border-left:2px solid var(--line);padding-left:.6rem}.focus{font-size:1.1rem}
.replies h2,.page h2{font-size:1rem;color:var(--muted);margin:1rem 0 0}.gone{color:var(--muted);font-style:italic}
nav.pager{display:flex;justify-content:space-between;padding:1rem 0}img.embed{max-width:100%;border-radius:.5rem}
ul.tags{columns:2;padding-left:1.2rem}code{background:var(--card);padding:0 .2rem;border-radius:.2rem}
"""

CSP = ("default-src 'none'; img-src 'self' data:; style-src 'self'; base-uri 'none'; "
       "form-action 'none'")


def post_path(eid: bytes) -> str:
    return f"post/{object_text(eid)}.html"


def tag_slug(tag: str) -> str:
    if re.fullmatch(r"[a-z0-9_-]{1,64}", tag):
        return tag
    return "u-" + b32(hashlib.sha256(tag.encode()).digest())[:16]


def when(ms: int | None) -> str:
    if ms is None:
        return ""
    d = datetime.fromtimestamp(ms / 1000, timezone.utc)
    return f'<time datetime="{d.isoformat()}">{d.strftime("%Y-%m-%d %H:%M")}</time>'


def _rel(depth: int) -> str:
    return "../" * depth


def _count(n: int, stem: str) -> str:
    if stem == "repl":
        return f"{n} repl{'y' if n == 1 else 'ies'}"
    return f"{n} {stem}{'' if n == 1 else 's'}"


def _a(href: str | None, inner: str) -> str:
    """A link if href is known, else just the (already escaped) inner HTML."""
    return f'<a href="{esc(href)}">{inner}</a>' if href else inner


# --- list specs -----------------------------------------------------------------------
#
# A paged list is ["feed"] (my posts and reposts) or ["tag", t] (my posts tagged t).
# Its sort key is the (created, owner, digest) suffix of the underlying index
# keys, so posts and reposts interleave by time.


def _sources(spec) -> list[tuple[str, bytes]]:
    if spec[0] == "feed":
        return [("time", time_prefix(POST)), ("time", time_prefix(REPOST))]
    if spec[0] == "tag":
        return [("links", links_prefix("tag", spec[1]))]
    raise ValueError(f"unknown list {spec!r}")


def _list_range(ctx: Ctx, spec, me: bytes, lo: bytes | None = None, hi: bytes | None = None,
                limit: int | None = None, only: str | None = None):
    """[(suffix_key, entity)] for my items in [lo, hi) of the list, oldest first
    (with a limit: at least the first `limit` per source)."""
    out = []
    for map_, prefix in _sources(spec):
        if only is not None and prefix != time_prefix(only):
            continue
        plo, phi = prefix_range(prefix)
        rows = ctx.range(map_, prefix + lo if lo is not None else plo, prefix + hi if hi is not None else phi,
                         owner=me, limit=limit)
        out += [(k[len(prefix):], entity_of_key(k)) for k, _ in rows]
    return sorted(out)


def _list_path(spec, name: str | None) -> str:
    if spec[0] == "feed":
        return f"page/{name}.html"
    return f"tag/{tag_slug(spec[1])}/{name}.html"


def _time_type(key: bytes):
    el = unckey(key)
    return el[0] if el and isinstance(el[0], str) else None


def make_engine(store: Store, me: bytes, page_target: int = PAGE_TARGET) -> Engine:
    eng = Engine(store)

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
        """Where `owner`'s site lives: our own base URL; for others, their own
        canonical location as we verified it when syncing them (public, and
        independent of whether our follow is public: App sets this config), or
        else the location in our latest public follow record for them."""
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

    def avatar_html(ctx: Ctx, owner: bytes, depth: int, size: int = 40) -> str:
        av = ctx.get("microblog.profile@1", owner)["avatar"]
        if av:
            return f'<img class=avatar src="{_rel(depth)}{esc(av)}" width={size} height={size} alt="">'
        return identicon(owner, size)

    def post_href(ctx: Ctx, eid: bytes, depth: int) -> str | None:
        owner = owner_of(eid)
        if owner == me:
            return _rel(depth) + post_path(eid)
        base = ctx.get("microblog.location@1", owner)
        return base + post_path(eid) if base else None  # assumes the same app layout

    # --- cards --------------------------------------------------------------------------

    @eng.rule("microblog.card-data@1")
    def card_data(ctx: Ctx, eid: bytes):
        """What a post (or repost) card shows, independent of where it's shown:
        the static pages render it as HTML (`card@1`), the app natively.
        {"state": "ok" | "deleted" | "missing", "id", "owner", "kind": "post" |
        "repost", "name", "avatar", "created", "edited", "text", "tags",
        "embeds", "reply_to", "reply_name", "quote", "target" (a repost's post)}."""
        e = ctx.entity(eid)
        base = {"id": eid, "owner": owner_of(eid)}
        if e is None or not e.live or e.record is None:
            return {**base, "state": "deleted" if e is not None and not e.live else "missing"}
        prof = ctx.get("microblog.profile@1", e.owner)
        out = {**base, "state": "ok", "name": prof["name"], "avatar": prof["avatar"], "created": e.created}
        if e.record.get("type") == REPOST:
            return {**out, "kind": "repost", "target": first_oid(e.record, "repost")}
        parent = first_oid(e.record, "reply")
        text = e.record.get("text", "")
        embeds = [{"id": emb["id"], "alt": str(emb.get("alt") or ""), "mime": str(emb.get("mime") or "")}
                  for emb in e.record.get("embeds") or [] if isinstance(emb, dict) and isinstance(emb.get("id"), bytes)]
        return {**out, "kind": "post", "edited": e.entry.get("m") != e.entry.get("c"),
                "text": text if isinstance(text, str) else "",
                "tags": [t for t in link_targets(e.record, "tag") if isinstance(t, str)],
                "embeds": embeds, "reply_to": parent,
                "reply_name": ctx.get("microblog.profile@1", owner_of(parent))["name"] if parent else None,
                "quote": first_oid(e.record, "quote")}

    @eng.rule("microblog.counts@1", revision=1)
    def counts(ctx: Ctx, eid: bytes):
        """{"reply", "repost", "like", "react": {emoji: n}}: replies count
        entities; reposts, likes and each reaction count distinct accounts."""
        out = {r: len({entity_of_key(k) if r == "reply" else owner_of(entity_of_key(k))
                       for k, _ in ctx.range("links", *prefix_range(links_prefix(r, eid)))})
               for r in ("reply", "repost", "like")}
        who: dict[str, set] = {}
        for k, _ in ctx.range("links", *prefix_range(links_prefix("react", eid))):
            e = ctx.entity(entity_of_key(k))
            key = (e.record or {}).get("key") if e and e.live else None
            if isinstance(key, str) and 0 < len(key) <= REACTION_MAX:
                who.setdefault(key, set()).add(e.owner)
        out["react"] = {k: len(v) for k, v in sorted(who.items(), key=lambda kv: (-len(kv[1]), kv[0]))}
        return out

    @eng.rule("microblog.card@1")
    def card(ctx: Ctx, key):
        """One post (or repost) as HTML. key = [entity, depth, nested]."""
        eid, depth, nested = key
        d = ctx.get("microblog.card-data@1", eid)
        if d["state"] != "ok":
            what = "deleted" if d["state"] == "deleted" else "not available here"
            href = post_href(ctx, eid, depth)
            link = f' · <a href="{esc(href)}">view at source</a>' if href and d["state"] == "missing" else ""
            return f'<article class="card gone">Post {what}{link}</article>'
        if d["kind"] == "repost":
            inner = ctx.get("microblog.card@1", [d["target"], depth, nested]) if d["target"] else ""
            return f'<div class=repost><div class=repost-note>↻ {esc(d["name"])} reposted</div>{inner}</div>'
        rel = _rel(depth)
        mine = d["owner"] == me
        stamp = _a(post_href(ctx, eid, depth), when(d["created"]))
        parts = [f'<div class=meta><b>{esc(d["name"])}</b> · {stamp}{" · edited" if d["edited"] else ""}</div>']
        if d["reply_to"] is not None:
            phref = post_href(ctx, d["reply_to"], depth)
            parts.append(f'<div class=meta>replying to {_a(phref, esc(d["reply_name"]))}</div>')
        tag_href = (lambda t: f"{rel}tag/{tag_slug(t)}.html") if mine else None
        parts.append(f'<div class=text>{render_text(d["text"], tag_href)}</div>')
        if mine:  # only the owner's blobs are published with this site
            for emb in d["embeds"]:
                parts.append(f'<img class=embed src="{rel}{esc(layout.obj(emb["id"]))}" alt="{esc(emb["alt"])}">')
        if d["quote"] is not None and not nested:
            parts.append(f'<div class=quote>{ctx.get("microblog.card@1", [d["quote"], depth, True])}</div>')
        if not nested:
            n = ctx.get("microblog.counts@1", eid)
            spans = "".join(f"<span>{_count(n[r], word)}</span>"
                            for r, word in (("reply", "repl"), ("repost", "repost"), ("like", "like")))
            spans += "".join(f"<span>{esc(k)} {v}</span>" for k, v in n.get("react", {}).items())
            parts.append(f"<div class=counts>{spans}</div>")
        return f'<article class=card>{avatar_html(ctx, d["owner"], depth)}<div class=body>{"".join(parts)}</div></article>'

    # --- page chrome --------------------------------------------------------------------

    def page(ctx: Ctx, title: str, body: str, depth: int) -> str:
        rel = _rel(depth)
        prof = ctx.get("microblog.profile@1", me)
        bio = f'<p class=bio>{esc(prof["bio"])}</p>' if prof["bio"] else ""
        return (
            f'<!doctype html><html lang=en><meta charset=utf-8>'
            f'<meta name=viewport content="width=device-width,initial-scale=1">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            f'<meta name=coulomb-identity content="{identity_text(me)}">'
            f'<title>{esc(title)}</title><link rel=stylesheet href="{rel}style.css">'
            f'<link rel=alternate type="application/atom+xml" href="{rel}feed.xml">'
            f'<header class=site><div class=who>{avatar_html(ctx, me, depth, 56)}<div><h1>'
            f'<a href="{rel}index.html">{esc(prof["name"])}</a></h1></div></div>{bio}'
            f'<nav class=site><a href="{rel}index.html">Posts</a><a href="{rel}tags.html">Tags</a>'
            f'<a href="{rel}feed.xml">Atom</a></nav></header><main>{body}</main></html>'
        )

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
        items = [ctx.get("microblog.card@1", [eid, depth, False]) for eid in d["items"]]
        rel = _rel(depth)
        newer_a = _a(rel + _list_path(spec, page_name(newer)), "← newer") if newer is not None else ""
        older_a = _a(rel + _list_path(spec, page_name(older)), "older →") if older is not None else ""
        nav = f"<nav class=pager><span>{newer_a}</span><span>{older_a}</span></nav>"
        return "".join(items) + nav

    def list_chrome(ctx: Ctx, spec, body: str, depth: int) -> str:
        title = ctx.get("microblog.profile@1", me)["name"]
        head = ""
        if spec[0] == "tag":
            title += f" · #{spec[1]}"
            head = f"<h2>#{esc(spec[1])}</h2>"
        return page(ctx, title, f"<div class=page>{head}{body}</div>", depth)

    @eng.rule("microblog.page@1")
    def list_page(ctx: Ctx, key):
        spec, start = key
        depth = 2 if spec[0] == "tag" else 1
        return list_chrome(ctx, spec, list_body(ctx, spec, start, depth), depth)

    @eng.rule("microblog.list-head@1")
    def list_head(ctx: Ctx, spec):
        """Newest page of a list at a fixed path (index.html, tag/<slug>.html)."""
        depth = 1 if spec[0] == "tag" else 0
        start = ctx.get("microblog.list-start@1", spec)
        if start is None:
            return list_chrome(ctx, spec, "<p class=gone>No posts yet.</p>", depth)
        return list_chrome(ctx, spec, list_body(ctx, spec, start, depth), depth)

    # --- post pages ---------------------------------------------------------------------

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
        replies = sorted(
            (ctx.entity(entity_of_key(k)) for k, _ in ctx.range("links", *prefix_range(links_prefix("reply", eid)))),
            key=lambda r: (r.created or 0, r.id) if r else (0, b""),
        )
        return {"ancestors": list(reversed(chain)), "replies": [r.id for r in replies if r is not None]}

    @eng.rule("microblog.post@1")
    def post_page(ctx: Ctx, eid: bytes):
        e = ctx.entity(eid)
        t = ctx.get("microblog.thread@1", eid)
        anc = "".join(ctx.get("microblog.card@1", [p, 1, False]) for p in t["ancestors"])
        rs = "".join(ctx.get("microblog.card@1", [r, 1, False]) for r in t["replies"])
        title = ctx.get("microblog.profile@1", me)["name"]
        if e is not None and e.live and e.record:
            title += ": " + str(e.record.get("text", ""))[:60]
        body = (f'<div class=ancestors>{anc}</div>' if anc else "") + \
            f'<div class=focus>{ctx.get("microblog.card@1", [eid, 1, False])}</div>' + \
            (f'<section class=replies><h2>Replies</h2>{rs}</section>' if rs else "")
        return page(ctx, title, body, 1)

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
        return page(ctx, "Tags", f'<div class=page><h2>Tags</h2><ul class=tags>{items}</ul></div>', 0)

    # --- Atom ---------------------------------------------------------------------------

    @eng.rule("microblog.atom@1")
    def atom(ctx: Ctx, _):
        base = ctx.config("microblog.base_url") or ""
        prof = ctx.get("microblog.profile@1", me)
        rows = ctx.range("time", *prefix_range(time_prefix(POST)), owner=me, reverse=True, limit=ATOM_ENTRIES)
        entries, updated = [], None
        for k, _ in rows:
            e = ctx.entity(entity_of_key(k))
            if not (e and e.live and e.record):
                continue
            ts = datetime.fromtimestamp(e.entry["m"] / 1000, timezone.utc).isoformat()
            updated = max(updated or ts, ts)
            text = str(e.record.get("text", ""))
            entries.append(
                f"<entry><id>urn:coulomb:{object_text(e.id)}</id><title>{esc(text[:80])}</title>"
                f'<link href="{esc(base + post_path(e.id))}"/><updated>{ts}</updated>'
                f'<content type="html">{esc(render_text(text))}</content></entry>')
        return ('<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
                f"<id>urn:coulomb:{identity_text(me)}</id><title>{esc(prof['name'])}</title>"
                f'<link href="{esc(base)}"/><updated>{updated or "1970-01-01T00:00:00+00:00"}</updated>'
                f'{"".join(entries)}</feed>')

    # --- the site manifest --------------------------------------------------------------

    @eng.rule("microblog.static@1")
    def static(ctx: Ctx, name: str):
        return {"style.css": CSS, ".nojekyll": ""}[name]

    @eng.rule("microblog.site@1")
    def site(ctx: Ctx, _):
        """Root manifest: fixed files plus one sub-manifest per feed page and per tag."""
        files = {"index.html": ["microblog.list-head@1", ["feed"]], "tags.html": ["microblog.tags-page@1", None],
                 "feed.xml": ["microblog.atom@1", None], "style.css": ["microblog.static@1", "style.css"],
                 ".nojekyll": ["microblog.static@1", ".nojekyll"]}
        subs = [["microblog.feed-files@1", start] for _n, start in ctx.get("microblog.pages@1", ["feed"])]
        subs += [["microblog.tag-files@1", t] for t in ctx.get("microblog.tags@1")]
        return {"files": files, "subs": subs}

    @eng.rule("microblog.feed-files@1")
    def feed_files(ctx: Ctx, start: bytes):
        """One feed page and the post pages of the posts on it."""
        files = {_list_path(["feed"], page_name(start)): ["microblog.page@1", [["feed"], start]]}
        b = ctx.get("microblog.bounds@1", [["feed"], start])
        if b is not None:
            for _, eid in _list_range(ctx, ["feed"], me, b[0], b[1], only=POST):
                files[post_path(eid)] = ["microblog.post@1", eid]
        return {"files": files}

    @eng.rule("microblog.tag-files@1")
    def tag_files(ctx: Ctx, t: str):
        spec = ["tag", t]
        files = {f"tag/{tag_slug(t)}.html": ["microblog.list-head@1", spec]}
        for n, start in ctx.get("microblog.pages@1", spec):
            files[_list_path(spec, n)] = ["microblog.page@1", [spec, start]]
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

        def head(spec):
            path = "index.html" if spec[0] == "feed" else f"tag/{tag_slug(spec[1])}.html"
            add_file(path, "microblog.list-head@1", spec)

        def exists(spec, start) -> bool:
            """Whether the page starting at `start` exists now; if not, its
            file goes (the first page b"" exists only while items precede the
            first boundary)."""
            if eng.get("microblog.bounds@1", [spec, start]) is None:
                dels.add(_list_path(spec, page_name(start)))
                return False
            return True

        def sub(spec, start):
            """The files listed with the page at `start`: a feed page's post
            pages (page-bounded). A tag page lists only itself; its sub-manifest
            (all of the tag's pages, an O(list) boundary scan here) isn't used."""
            if not exists(spec, start):
                return
            if spec[0] == "feed":
                mans[("microblog.feed-files@1", encode(start))] = ("microblog.feed-files@1", start)
            else:
                add_file(_list_path(spec, page_name(start)), "microblog.page@1", [spec, start])

        def page_file(spec, suffix):
            start = eng.get("microblog.page-of@1", [spec, suffix])
            if exists(spec, start):
                add_file(_list_path(spec, page_name(start)), "microblog.page@1", [spec, start])
            head(spec)

        def list_change(spec, prefix, suffix):
            """`suffix` was added to, removed from, or changed in list `spec`."""
            if spec[0] == "tag" and not store.range("links", *prefix_range(prefix), owner=me, limit=1):
                # the tag is gone: its files go (pages started at removed boundaries go below)
                dels.add(f"tag/{tag_slug(spec[1])}.html")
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

        def time_suffixes(x):
            return [(k, t) for k, t in ((k, _time_type(k)) for k, _ in store.q(
                "SELECT key, value FROM emissions WHERE map='time' AND entity=?", x)) if t in (POST, REPOST)]

        def card_locations(x, depth=0, seen=None):
            """Pages that show x's card: its post page, the feed and tag pages
            listing it, its parent's page (as a reply), its descendants' pages
            (as an ancestor), and pages of my reposts and quotes of it."""
            seen = set() if seen is None else seen
            if x in seen:
                return
            seen.add(x)
            e = store.entity(x)
            own = owner_of(x) == me
            if own and e is not None:
                if e.record is not None and e.record.get("type") == POST:
                    add_file(post_path(x), "microblog.post@1", x)
                for k, t in time_suffixes(x):
                    page_file(["feed"], k[len(time_prefix(t)):])
                for k, _ in store.q("SELECT key, value FROM emissions WHERE map='links' AND entity=?", x):
                    el = unckey(k)
                    if el[0] == "tag" and isinstance(el[1], str):
                        page_file(["tag", el[1]], k[len(links_prefix("tag", el[1])):])
            if e is not None and e.record is not None:
                parent = first_oid(e.record, "reply")
                if parent is not None and owner_of(parent) == me:
                    add_file(post_path(parent), "microblog.post@1", parent)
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
                if t == PROFILE:
                    if own:
                        full = True  # every page's header
                    else:
                        author_cards(owner_of(eid))
                elif t in (POST, REPOST):
                    if own:
                        list_change(["feed"], time_prefix(t), k[len(time_prefix(t)):])
                        if t == POST:
                            add_file("feed.xml", "microblog.atom@1", None)
                            ent = store.entity(eid)
                            if ent is None or not ent.live:
                                dels.add(post_path(eid))
                    card_locations(eid)
            elif map_ == "links":
                el = unckey(k)
                rel = el[0]
                if rel == "tag" and own and isinstance(el[1], str):
                    list_change(["tag", el[1]], links_prefix("tag", el[1]), k[len(links_prefix("tag", el[1])):])
                    add_file("tags.html", "microblog.tags-page@1", None)
                elif rel in ("reply", "like", "repost", "quote", "react") and len(el) >= 6 \
                        and isinstance(el[1], bytes) and isinstance(el[2], bytes):
                    card_locations(el[1] + el[2])
                elif rel == "follow" and own and isinstance(el[1], bytes):
                    author_cards(el[1])  # the followed author's cards link to its location
        for path in dels:
            files.pop(path, None)
        return list(mans.values()), list(files.values()), sorted(dels), full

    def _prev_start(spec, suffix):
        """Start of the page holding the keys just below `suffix`."""
        return eng.get("microblog.page-of@1", [spec, suffix, True]) if suffix else b""

    eng.routes = routes

    # --- private, local-only views (never published) ------------------------------------

    @eng.rule("microblog.home@1")
    def home(ctx: Ctx, n: int):
        """Home timeline: the newest n posts and reposts from me and everyone
        synced (entity ids, newest first)."""
        items = []
        for t in (POST, REPOST):
            items += [(k[len(time_prefix(t)):], entity_of_key(k))  # (created, owner, digest)
                      for k, _ in ctx.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        items.sort(reverse=True)
        return [eid for _, eid in items[:n]]

    @eng.rule("microblog.timeline@1")
    def timeline(ctx: Ctx, n: int):
        cards = "".join(ctx.get("microblog.card@1", [eid, 0, False]) for eid in ctx.get("microblog.home@1", n))
        return page(ctx, "Home", f"<div class=page><h2>Home</h2>{cards}</div>", 0)

    eng.upgrade("microblog.counts@1")  # (counts gained reactions: older memos recompute once)
    return eng
