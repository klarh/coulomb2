"""A minimal Twitter-like static site built only from Coulomb core primitives.

Shows how a downstream app uses:
  * the generic `time` and `links` indexes (no app-specific index needed),
  * view rules with query-shaped dependencies (a post page depends on the
    range "replies to this post", even while it is empty),
  * stable content-defined pagination with per-page bounds rules, so adding a
    post re-renders only the page it lands on,
  * manifest-based publishing (unchanged pages are never rewritten).

Usage:
    engine = make_engine(store)
    files = engine.outputs("mb.site@1")
    publish_files(store, target, files)
"""

from __future__ import annotations

import html
from datetime import datetime, timezone

from coulomb.derive import Ctx, Engine
from coulomb.ids import entity_of_key, identity_text, object_text, owner_of, prefix_range
from coulomb.index import links_prefix, time_prefix
from coulomb.pages import page_bounds, paginate
from coulomb.store import Store

POST = "coulomb.microblog.post@1"
PROFILE = "coulomb.profile@1"
PAGE_TARGET = 20

CSS = "body{font-family:system-ui,sans-serif;max-width:40rem;margin:2rem auto;padding:0 1rem}" \
      "article{border-bottom:1px solid #ddd;padding:.75rem 0}.meta{color:#666;font-size:.85em}" \
      ".replies{margin-left:1.5rem}"


def post_path(eid: bytes) -> str:
    return f"p/{object_text(eid)}.html"


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
            f"<style>{CSS}</style><body>{body}</body>")


def _when(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _author(ctx: Ctx, owner: bytes) -> str:
    return ctx.get("mb.name@1", owner)


def _article(ctx: Ctx, eid: bytes, link: bool = True) -> str:
    e = ctx.entity(eid)
    if e is None or not e.live or e.record is None:
        return "<article class=meta>[deleted or unavailable]</article>"
    text = html.escape(str(e.record.get("text", ""))).replace("\n", "<br>")
    nrep = len(ctx.range("links", *prefix_range(links_prefix("reply", eid))))
    href = f' · <a href="/{post_path(eid)}">{nrep} repl{"y" if nrep == 1 else "ies"}</a>' if link else ""
    return (f"<article><div class=meta>{html.escape(_author(ctx, e.owner))} · {_when(e.created)}{href}</div>"
            f"<p>{text}</p></article>")


def make_engine(store: Store, page_target: int = PAGE_TARGET) -> Engine:
    eng = Engine(store)

    @eng.rule("mb.name@1")
    def name(ctx: Ctx, owner: bytes):
        """Display name: latest profile record of that identity, else short ID."""
        rows = ctx.range("time", *prefix_range(time_prefix(PROFILE)), owner=owner)
        if rows:
            e = ctx.entity(entity_of_key(rows[-1][0]))
            if e and e.record and isinstance(e.record.get("name"), str):
                return e.record["name"]
        return identity_text(owner)[:12] + "…"

    @eng.rule("mb.feed-pages@1")
    def feed_pages(ctx: Ctx, _):
        """All feed pages as [name, lo, hi], oldest first; boundaries are
        content-defined so historical pages are stable."""
        lo, hi = prefix_range(time_prefix(POST))
        keys = [k for k, _ in ctx.range("time", lo, hi)]
        return [[n, a, b] for n, a, b in page_bounds(paginate(keys, page_target), upper=hi)]

    @eng.rule("mb.feed-bounds@1")
    def feed_bounds(ctx: Ctx, name: str):
        """One page's bounds and neighbors. Its value only changes when this
        page itself changes, so other pages are cut off from recomputation."""
        pages = ctx.get("mb.feed-pages@1")
        for i, (n, lo, hi) in enumerate(pages):
            if n == name:
                prev = pages[i - 1][0] if i else None
                nxt = pages[i + 1][0] if i + 1 < len(pages) else None
                return [lo, hi, prev, nxt]
        return None

    @eng.rule("mb.feed-page@1")
    def feed_page(ctx: Ctx, name: str):
        b = ctx.get("mb.feed-bounds@1", name)
        if b is None:
            return _page("gone", "")
        lo, hi, prev, nxt = b
        items = [_article(ctx, entity_of_key(k)) for k, _ in reversed(ctx.range("time", lo, hi))]
        nav = "".join([
            f'<a href="/feed/{nxt}.html">newer</a> ' if nxt else "",
            f'<a href="/feed/{prev}.html">older</a>' if prev else "",
        ])
        return _page("feed", f"<nav>{nav}</nav>{''.join(items)}<nav>{nav}</nav>")

    @eng.rule("mb.post@1")
    def post(ctx: Ctx, eid: bytes):
        replies = ctx.range("links", *prefix_range(links_prefix("reply", eid)))
        rs = "".join(_article(ctx, entity_of_key(k)) for k, _ in replies)
        return _page("post", _article(ctx, eid, link=False) + f"<section class=replies>{rs}</section>")

    @eng.rule("mb.home@1")
    def home(ctx: Ctx, _):
        pages = ctx.get("mb.feed-pages@1")
        target = f"/feed/{pages[-1][0]}.html" if pages else "#"
        return _page("home", f'<p><a href="{target}">latest posts</a></p>')

    @eng.rule("mb.site@1")
    def site(ctx: Ctx, _):
        files = {"index.html": ["mb.home@1", None]}
        for n, _lo, _hi in ctx.get("mb.feed-pages@1"):
            files[f"feed/{n}.html"] = ["mb.feed-page@1", n]
        for k, _ in ctx.range("time", *prefix_range(time_prefix(POST))):
            eid = entity_of_key(k)
            files[post_path(eid)] = ["mb.post@1", eid]
        return files

    return eng


def author_of(eid: bytes) -> bytes:
    return owner_of(eid)
