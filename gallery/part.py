"""The gallery part (see the package's docstring)."""

from __future__ import annotations

from coulomb import layout
from coulomb.derive import Ctx, Engine
from coulomb.ids import entity_of_key, identity_text, prefix_range
from coulomb.index import links_prefix, time_prefix
from coulomb.pages import page_name

from microblog import look as look_mod
from microblog.look import FITS, FOCUS, ROLES, Key, Schema
from microblog.schema import PRESENTATION, PROFILE, WRITTEN
from microblog.text import esc
from microblog.views import CSP, post_path

SPANS = ("1x1", "2x1", "1x2", "2x2")
PAGE_TARGET = 32  # (tiles a page holds, on average: a power of two)
NAV = "microblog.nav_gallery"  # (the microblog's pages link here while it's set)


def _guess_span(item) -> str:
    embs = [e for e in item.get("embeds") or [] if e.get("role") != "inline"] or item.get("embeds") or []
    cover = next((e for e in embs if e.get("role") == "cover"), embs[0] if embs else {})
    w, h = cover.get("w"), cover.get("h")
    if not (w and h):
        return "1x1"
    return "2x1" if w >= 1.8 * h else "1x2" if h >= 1.8 * w else "1x1"


GALLERY = Schema("gallery", keys={
    "feature": Key(bool, False),
    "gallery.span": Key(SPANS, "1x1", _guess_span),
    "gallery.stack": Key(bool, True),
}, embed_keys={
    "fit": Key(FITS, "square"),
    "focus": Key(FOCUS, "c-c"),
    "role": Key(ROLES, "gallery"),
})

CSS = """\
:root{--fg:#1d2329;--muted:#66717c;--line:#e3e7eb;--bg:#fff;--accent:#2a6fdb}
@media (prefers-color-scheme:dark){:root{--fg:#e6e9ec;--muted:#98a2ad;--line:#2b3238;--bg:#14181c;--accent:#6aa5ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
header,main{max-width:64rem;margin:0 auto;padding:0 1rem}header{padding-top:1.5rem;padding-bottom:.5rem}
h1{font-size:1.3rem;margin:0}a{color:var(--accent);text-decoration:none}nav{display:flex;gap:1rem;font-size:.9rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(10rem,1fr));grid-auto-rows:10rem;grid-auto-flow:dense;
gap:.3rem;margin:1rem 0}
.tile{position:relative;display:block;overflow:hidden;border-radius:.3rem;background:var(--line)}
.tile img{display:block;width:100%;height:100%;object-fit:cover}.tile img.g-fit-original{object-fit:contain}
.g-span-2x1{grid-column:span 2}.g-span-1x2{grid-row:span 2}.g-span-2x2,.g-feature{grid-column:span 2;grid-row:span 2}
.tile .n{position:absolute;right:.3rem;top:.3rem;background:#0009;color:#fff;font-size:.75rem;padding:0 .35rem;border-radius:.6rem}
.tile .t{position:absolute;left:0;right:0;bottom:0;padding:.2rem .4rem;background:#0008;color:#fff;font-size:.85rem;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
nav.pager{display:flex;justify-content:space-between;padding:1rem 0}.gone{color:var(--muted);font-style:italic}
""" + "".join(f".g-focus-{f}{{object-position:{dict(l='left', c='center', r='right')[f[0]]} "
              f"{dict(t='top', c='center', b='bottom')[f[2]]}}}" for f in FOCUS)


def attach(app) -> Gallery:
    return app.add(Gallery(app))


class Gallery:
    site = "gallery/"

    def __init__(self, host):
        self.host = host
        self.store = host.repo.store
        self.me = host.repo.iid
        self.engine = make_engine(self.store, self.me)
        self.store.set_config(NAV, True)

    def render(self) -> dict[str, bytes | None]:
        """Bring gallery/ up to date (only pages whose inputs changed)."""
        changes = {self.site + p: v for p, v in self.engine.sync_outputs("gallery.site@1").items()}
        self.host.write_site(self, changes)
        return changes

    def site_files(self) -> dict[str, bytes]:
        return {self.site + p: v for p, v in self.engine.outputs("gallery.site@1").items()}

    def tiles(self, start: bytes | None = None) -> dict:
        """One page as data, for an app: {"tiles": [...], "older": start or None}."""
        self.engine.refresh()
        s = self.engine.get("gallery.start@1") if start is None else start
        return self.engine.get("gallery.page-data@1", s) if s is not None else {"tiles": [], "older": None, "newer": None}


def make_engine(store, me: bytes, page_target: int = PAGE_TARGET) -> Engine:
    eng = Engine(store, ns="gallery")
    marks = page_target.bit_length() - 1
    prefix = links_prefix("media", "image")
    lo_all, hi_all = prefix_range(prefix)

    def seek(ctx: Ctx, lo: bytes, hi: bytes | None, reverse: bool):
        rows = ctx.range("links", prefix + lo, prefix + hi if hi is not None else hi_all, owner=me, marks=marks,
                         limit=1, reverse=reverse)
        return rows[0][0][len(prefix):] if rows else None

    def items(ctx: Ctx, lo: bytes, hi: bytes | None, limit=None):
        rows = ctx.range("links", prefix + lo, prefix + hi if hi is not None else hi_all, owner=me, limit=limit)
        return [entity_of_key(k) for k, _ in rows]

    @eng.rule("gallery.start@1")
    def start(ctx: Ctx, _=None):
        """The newest page's first key (b"" when no boundary yet), or None: nothing to show."""
        newest = seek(ctx, b"", None, True)
        if newest is None and not items(ctx, b"", None, 1):
            return None
        return newest or b""

    @eng.rule("gallery.bounds@1")
    def bounds(ctx: Ctx, lo: bytes):
        """[lo, hi, older] for the page starting at `lo`, or None (as the microblog's pages)."""
        if lo and seek(ctx, lo, lo + b"\x00", False) is None:
            return None
        hi = seek(ctx, lo + b"\x00" if lo else b"", None, False)
        if not lo:
            if hi == b"" or not items(ctx, b"", hi, 1):
                return None
            return [lo, hi, None]
        prev = seek(ctx, b"", lo, True)
        return [lo, hi, prev if prev is not None else (b"" if items(ctx, b"", lo, 1) else None)]

    @eng.rule("gallery.pages@1")
    def pages(ctx: Ctx, _=None):
        rows = ctx.range("links", lo_all, hi_all, owner=me, marks=marks)
        starts = [k[len(prefix):] for k, _ in rows]
        if not starts or items(ctx, b"", starts[0], 1):
            starts.insert(0, b"")
        return starts

    @eng.rule("gallery.presented@1")
    def presented(ctx: Ctx, eid: bytes):
        for k, _ in reversed(ctx.range("links", *prefix_range(links_prefix("style", eid)), owner=me)):
            p = ctx.entity(entity_of_key(k))
            if p is not None and p.live and p.record and p.record.get("type") == PRESENTATION:
                embs = p.record.get("embeds_look")
                return {"hints": look_mod.clean_hints(p.record.get("hints")),
                        "embeds": [look_mod.embed_look(x) for x in (embs if isinstance(embs, list) else [])[:16]]}
        return {}

    @eng.rule("gallery.tile@1")
    def tile(ctx: Ctx, eid: bytes):
        """One item's tiles: [{"post", "title", "span", "feature", "images": [{"src", "alt", "w", "h",
        "fit", "focus"}]}] -- one tile, or one per image when it doesn't stack. [] if gone."""
        e = ctx.entity(eid)
        rec = e.record if e is not None and e.live and e.record else None
        if rec is None or rec.get("type") not in WRITTEN:
            return []
        lk = look_mod.card_look(rec, True, ctx.get("gallery.presented@1", eid),
                                ctx.config("microblog.look_defaults"), schema=GALLERY)
        embs = [look_mod.embed_fields(x) for x in rec.get("embeds") or []
                if isinstance(x, dict) and isinstance(x.get("id"), bytes) and str(x.get("mime", "")).startswith("image/")]
        shown = [(x, lk["embeds"][i]) for i, x in enumerate(embs) if i < len(lk["embeds"])]
        pics = [(x, l_) for x, l_ in shown if l_.get("role") != "inline"] or shown
        if not pics:
            return []
        cover = next((p for p in pics if p[1].get("role") == "cover"), pics[0])
        post = lk["post"]
        title = rec.get("title") if isinstance(rec.get("title"), str) else None

        def img(x, l_):
            return {"src": layout.obj(x["id"]), "alt": x["alt"], **{k: l_[k] for k in ("w", "h") if k in l_},
                    "fit": l_["fit"], "focus": l_["focus"]}

        base = {"post": post_path(eid), "title": title, "span": post["gallery.span"], "feature": post["feature"]}
        if post["gallery.stack"]:
            return [{**base, "images": [img(*cover)], "count": len(pics)}]
        return [{**base, "images": [img(*p)], "count": 1} for p in pics]

    @eng.rule("gallery.page-data@1")
    def page_data(ctx: Ctx, start: bytes):
        b = ctx.get("gallery.bounds@1", start)
        if b is None:
            return None
        lo, hi, older = b
        tiles = [t for eid in reversed(items(ctx, lo, hi)) for t in ctx.get("gallery.tile@1", eid)]
        return {"tiles": tiles, "older": older, "newer": hi}

    def profile_name(ctx: Ctx) -> str:
        for k, _ in reversed(ctx.range("time", *prefix_range(time_prefix(PROFILE)), owner=me)):
            e = ctx.entity(entity_of_key(k))
            if e and e.live and e.record and isinstance(e.record.get("name"), str):
                return e.record["name"][:80]
        return identity_text(me)[:12] + "…"

    def tile_html(t: dict, rel: str) -> str:
        im = t["images"][0]
        cls = " ".join(["tile", f"g-span-{t['span']}", *(["g-feature"] if t["feature"] else [])])
        icls = " ".join([f"g-fit-{im['fit'].replace(':', 'x')}", f"g-focus-{im['focus']}"])
        size = f" width={int(im['w'])} height={int(im['h'])}" if im.get("w") and im.get("h") else ""
        n = f"<span class=n>{t['count']}</span>" if t["count"] > 1 else ""
        cap = f"<span class=t>{esc(t['title'])}</span>" if t["title"] else ""
        return (f'<a class="{cls}" href="{esc(rel + t["post"])}"><img class="{icls}" src="{esc(rel + im["src"])}" '
                f'alt="{esc(im["alt"])}"{size} loading=lazy>{n}{cap}</a>')

    def page_html(ctx: Ctx, start: bytes | None, depth: int) -> str:
        rel = "../" * depth  # (to the site's root)
        name = profile_name(ctx)
        d = ctx.get("gallery.page-data@1", start) if start is not None else None
        if d is None:
            body = "<p class=gone>No pictures yet.</p>"
        else:
            here = "../" * (depth - 1)  # (to gallery/)
            newer = d["newer"]
            newer_a = f'<a rel=prev href="{esc(here + "page/" + page_name(newer) + ".html")}">← newer</a>' \
                if newer is not None else ""
            older_a = f'<a rel=next href="{esc(here + "page/" + page_name(d["older"]) + ".html")}">older →</a>' \
                if d["older"] is not None else ""
            body = (f'<div class=grid>{"".join(tile_html(t, rel) for t in d["tiles"])}</div>'
                    f"<nav class=pager><span>{newer_a}</span><span>{older_a}</span></nav>")
        return (f'<!doctype html><html lang=en><meta charset=utf-8>'
                f'<meta name=viewport content="width=device-width,initial-scale=1">'
                f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
                f'<title>{esc(name)} · Pictures</title><link rel=stylesheet href="{rel}gallery/style.css">'
                f'<header><h1><a href="{rel}index.html">{esc(name)}</a></h1>'
                f'<nav><a href="{rel}index.html">Posts</a><a href="{rel}gallery/index.html">Pictures</a></nav></header>'
                f"<main>{body}</main></html>")

    @eng.rule("gallery.head@1")
    def head(ctx: Ctx, _=None):
        return page_html(ctx, ctx.get("gallery.start@1"), 1)

    @eng.rule("gallery.page@1")
    def page(ctx: Ctx, start: bytes):
        return page_html(ctx, start, 2)

    @eng.rule("gallery.static@1")
    def static(ctx: Ctx, name: str):
        return {"style.css": CSS}[name]

    @eng.rule("gallery.site@1")
    def site(ctx: Ctx, _=None):
        files = {"index.html": ["gallery.head@1", None], "style.css": ["gallery.static@1", "style.css"]}
        for s in ctx.get("gallery.pages@1"):
            files[f"page/{page_name(s)}.html"] = ["gallery.page@1", s]
        return {"files": files, "subs": []}

    return eng


__all__ = ["GALLERY", "Gallery", "attach"]
