"""Derived views: the app's projections over the core's verified indexes.

Every rule is a pure function of what it reads through `ctx` (entities, index
ranges, config, other rules), so the engine re-renders exactly what a change
touches:
  * a post card (`card`) depends on the post, its author's profile, and the
    "replies/likes/reposts of this post" ranges -- a like arriving from a
    followed account re-renders that card and the pages that embed it;
  * list pages (profile feed, tag pages) are content-defined, so a new or
    backdated post rewrites only the page it lands on (plus navigation);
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
from coulomb.derive import Ctx, Engine
from coulomb.ids import b32, entity_of_key, identity_text, object_text, owner_of, prefix_range
from coulomb.index import links_prefix, time_prefix
from coulomb.pages import page_bounds, paginate
from coulomb.store import Store

from .schema import FOLLOW, POST, PROFILE, REPOST, first_oid, link_targets
from .text import esc, identicon, render_text

PAGE_TARGET = 20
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


def _list_range(ctx: Ctx, spec, me: bytes, lo: bytes | None = None, hi: bytes | None = None):
    """[(suffix_key, entity)] for my items in [lo, hi) of the list, oldest first."""
    out = []
    for map_, prefix in _sources(spec):
        plo, phi = prefix_range(prefix)
        rows = ctx.range(map_, prefix + lo if lo is not None else plo, prefix + hi if hi is not None else phi,
                         owner=me)
        out += [(k[len(prefix):], entity_of_key(k)) for k, _ in rows]
    return sorted(out)


def _list_path(spec, name: str | None) -> str:
    if spec[0] == "feed":
        return f"page/{name}.html"
    return f"tag/{tag_slug(spec[1])}/{name}.html"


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
        """Where `owner`'s site lives: our own base URL, or the location in our
        latest live follow record for them (public, part of our repo)."""
        if owner == me:
            return ctx.config("microblog.base_url")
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

    @eng.rule("microblog.card@1")
    def card(ctx: Ctx, key):
        """One post (or repost) as HTML. key = [entity, depth, nested]."""
        eid, depth, nested = key
        e = ctx.entity(eid)
        if e is None or not e.live or e.record is None:
            what = "deleted" if e is not None and not e.live else "not available here"
            href = post_href(ctx, eid, depth)
            link = f' · <a href="{esc(href)}">view at source</a>' if href and e is None else ""
            return f'<article class="card gone">Post {what}{link}</article>'
        if e.record.get("type") == REPOST:
            target = first_oid(e.record, "repost")
            who = esc(ctx.get("microblog.profile@1", e.owner)["name"])
            inner = ctx.get("microblog.card@1", [target, depth, nested]) if target else ""
            return f'<div class=repost><div class=repost-note>↻ {who} reposted</div>{inner}</div>'
        rel = _rel(depth)
        prof = ctx.get("microblog.profile@1", e.owner)
        href = post_href(ctx, eid, depth)
        stamp = _a(href, when(e.created))
        edited = " · edited" if e.entry.get("m") != e.entry.get("c") else ""
        parts = [f'<div class=meta><b>{esc(prof["name"])}</b> · {stamp}{edited}</div>']
        parent = first_oid(e.record, "reply")
        if parent is not None:
            pname = esc(ctx.get("microblog.profile@1", owner_of(parent))["name"])
            phref = post_href(ctx, parent, depth)
            parts.append(f"<div class=meta>replying to {_a(phref, pname)}</div>")
        tag_href = (lambda t: f"{rel}tag/{tag_slug(t)}.html") if e.owner == me else None
        parts.append(f'<div class=text>{render_text(e.record.get("text", ""), tag_href)}</div>')
        for emb in e.record.get("embeds") or []:
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes) and e.owner == me:
                alt = esc(emb.get("alt") or "")
                parts.append(f'<img class=embed src="{rel}{esc(layout.obj(emb["id"]))}" alt="{alt}">')
        quoted = first_oid(e.record, "quote")
        if quoted is not None and not nested:
            parts.append(f'<div class=quote>{ctx.get("microblog.card@1", [quoted, depth, True])}</div>')
        if not nested:
            # replies count entities; reposts and likes count distinct accounts
            n = {r: len({entity_of_key(k) if r == "reply" else owner_of(entity_of_key(k))
                         for k, _ in ctx.range("links", *prefix_range(links_prefix(r, eid)))})
                 for r in ("reply", "repost", "like")}
            spans = "".join(f"<span>{_count(n[r], word)}</span>"
                            for r, word in (("reply", "repl"), ("repost", "repost"), ("like", "like")))
            parts.append(f"<div class=counts>{spans}</div>")
        return f'<article class=card>{avatar_html(ctx, e.owner, depth)}<div class=body>{"".join(parts)}</div></article>'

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

    @eng.rule("microblog.pages@1")
    def pages(ctx: Ctx, spec):
        """[[name, lo, hi]] oldest first; boundaries are content-defined over
        the list's keys, so historical pages keep their names and contents."""
        keys = [k for k, _ in _list_range(ctx, spec, me)]
        return [[n, a, b] for n, a, b in page_bounds(paginate(keys, page_target))]

    @eng.rule("microblog.bounds@1")
    def bounds(ctx: Ctx, key):
        """One page's [lo, hi, older, newer]; changes only when that page's own
        extent or neighbors change, cutting off every other page."""
        spec, name = key
        ps = ctx.get("microblog.pages@1", spec)
        for i, (n, lo, hi) in enumerate(ps):
            if n == name:
                return [lo, hi, ps[i - 1][0] if i else None, ps[i + 1][0] if i + 1 < len(ps) else None]
        return None

    def list_body(ctx: Ctx, spec, name: str, depth: int) -> str:
        b = ctx.get("microblog.bounds@1", [spec, name])
        if b is None:
            return "<p class=gone>Nothing here yet.</p>"
        lo, hi, older, newer = b
        rows = reversed(_list_range(ctx, spec, me, lo, hi))
        items = [ctx.get("microblog.card@1", [eid, depth, False]) for _, eid in rows]
        rel = _rel(depth)
        newer_a = _a(rel + _list_path(spec, newer), "← newer") if newer else ""
        older_a = _a(rel + _list_path(spec, older), "older →") if older else ""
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
        spec, name = key
        depth = 2 if spec[0] == "tag" else 1
        return list_chrome(ctx, spec, list_body(ctx, spec, name, depth), depth)

    @eng.rule("microblog.list-head@1")
    def list_head(ctx: Ctx, spec):
        """Newest page of a list at a fixed path (index.html, tag/<slug>.html)."""
        ps = ctx.get("microblog.pages@1", spec)
        depth = 1 if spec[0] == "tag" else 0
        body = list_body(ctx, spec, ps[-1][0], depth) if ps else "<p class=gone>No posts yet.</p>"
        return list_chrome(ctx, spec, body, depth)

    # --- post pages ---------------------------------------------------------------------

    @eng.rule("microblog.post@1")
    def post_page(ctx: Ctx, eid: bytes):
        e = ctx.entity(eid)
        chain, cur = [], e
        while cur is not None and cur.record and len(chain) < THREAD_DEPTH:
            parent = first_oid(cur.record, "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = ctx.entity(parent)
        anc = "".join(ctx.get("microblog.card@1", [p, 1, False]) for p in reversed(chain))
        replies = sorted(
            (ctx.entity(entity_of_key(k)) for k, _ in ctx.range("links", *prefix_range(links_prefix("reply", eid)))),
            key=lambda r: (r.created or 0, r.id) if r else (0, b""),
        )
        rs = "".join(ctx.get("microblog.card@1", [r.id, 1, False]) for r in replies if r is not None)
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
        counts: dict[str, int] = {}
        for k, _v in ctx.range("links", *prefix_range(links_prefix("tag")), owner=me):
            e = ctx.entity(entity_of_key(k))
            for t in link_targets(e.record if e else None, "tag"):
                if isinstance(t, str) and k.startswith(links_prefix("tag", t)):
                    counts[t] = counts.get(t, 0) + 1
        return dict(sorted(counts.items()))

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
        files = {"index.html": ["microblog.list-head@1", ["feed"]], "tags.html": ["microblog.tags-page@1", None],
                 "feed.xml": ["microblog.atom@1", None], "style.css": ["microblog.static@1", "style.css"],
                 ".nojekyll": ["microblog.static@1", ".nojekyll"]}
        for n, _lo, _hi in ctx.get("microblog.pages@1", ["feed"]):
            files[_list_path(["feed"], n)] = ["microblog.page@1", [["feed"], n]]
        for k, _ in ctx.range("time", *prefix_range(time_prefix(POST)), owner=me):
            eid = entity_of_key(k)
            files[post_path(eid)] = ["microblog.post@1", eid]
        for t in ctx.get("microblog.tags@1"):
            spec = ["tag", t]
            files[f"tag/{tag_slug(t)}.html"] = ["microblog.list-head@1", spec]
            for n, _lo, _hi in ctx.get("microblog.pages@1", spec):
                files[_list_path(spec, n)] = ["microblog.page@1", [spec, n]]
        return files

    # --- private, local-only views (never published) ------------------------------------

    @eng.rule("microblog.timeline@1")
    def timeline(ctx: Ctx, n: int):
        """Home timeline: newest posts and reposts from me and everyone synced."""
        items = []
        for t in (POST, REPOST):
            items += [(k[len(time_prefix(t)):], entity_of_key(k))  # (created, owner, digest)
                      for k, _ in ctx.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        items.sort(reverse=True)
        cards = "".join(ctx.get("microblog.card@1", [eid, 0, False]) for _, eid in items[:n])
        return page(ctx, "Home", f"<div class=page><h2>Home</h2>{cards}</div>", 0)

    return eng
