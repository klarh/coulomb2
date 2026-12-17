"""The gallery part (see the package's docstring)."""

from __future__ import annotations

import time

from coulomb import layout, media
from coulomb.derive import Ctx, Engine
from coulomb.ids import (
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    prefix_range,
)
from coulomb.index import Entity, links_prefix, time_prefix
from coulomb.pages import page_name
from coulomb.reading import Want
from coulomb.sync import Selection
from microblog import look as look_mod
from microblog.look import FITS, FOCUS, ROLES, Key, Schema
from microblog.schema import PRESENTATION, PROFILE
from microblog.text import esc, render_text
from microblog.views import CSP

from . import schema
from .schema import COMMENT, ON, PHOTO, REACT, REACTS, REPLY, TYPES

SPANS = ("1x1", "2x1", "1x2", "2x2")
PAGE_TARGET = 32  # (tiles a page holds, on average: a power of two)
NAV = "microblog.nav_gallery"  # (the microblog's pages link here while it's set)
FEED_PAGE = 30  # (picture posts on a page of the app's gallery)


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

_X = {"l": "left", "c": "center", "r": "right"}
_Y = {"t": "top", "c": "center", "b": "bottom"}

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
.photo figure{margin:1rem 0}.photo img{display:block;max-width:100%;height:auto;margin:0 auto;border-radius:.3rem}
.photo .caption{margin:.5rem 0}time{color:var(--muted);font-size:.85rem}
.reactions{display:flex;gap:.6rem;flex-wrap:wrap;margin:.5rem 0}.reactions span{font-size:.9rem}
.comments{border-top:1px solid var(--line);margin-top:1rem;padding-top:.5rem}.comments h2{font-size:1rem}
.comment{margin:.6rem 0}.comment .who{font-weight:600}.comment .replies{margin-left:1.5rem}
""" + "".join(f".g-focus-{f}{{object-position:{_X[f[0]]} "
              f"{_Y[f[2]]}}}" for f in FOCUS)


def photo_path(eid: bytes) -> str:
    """A picture post's page, within gallery/."""
    return f"p/{object_text(eid)}.html"


def _images(rec: dict) -> list[dict]:
    return [look_mod.embed_fields(x) for x in rec.get("embeds") or []
            if isinstance(x, dict) and isinstance(x.get("id"), bytes) and str(x.get("mime", "")).startswith("image/")]


def _first(rec: dict, rel: str) -> bytes | None:
    return next((x[1] for x in rec.get("links") or []
                 if isinstance(x, list) and len(x) == 2 and x[0] == rel and isinstance(x[1], bytes)), None)


def _threaded(cs: list[Entity]) -> tuple[list[Entity], dict[bytes, list[Entity]]]:
    """Comments oldest first, as (the top level, {comment: its answers})."""
    cs = sorted(cs, key=lambda c: (c.created or 0, c.id))
    ids = {c.id for c in cs}
    top, answers = [], {}
    for c in cs:
        parent = _first(c.record, REPLY)
        (answers.setdefault(parent, []) if parent in ids else top).append(c)
    return top, answers


def attach(app) -> Gallery:
    return app.add(Gallery(app))


class Gallery:
    """The gallery, attached to an identity's app (`coulomb.app.App`): its records, what it
    reads of the people followed, its pages at gallery/, and its views for an app."""

    site = "gallery/"

    def __init__(self, host):
        self.host = host
        self.repo = host.repo
        self.store = host.repo.store
        self.me = host.repo.iid
        self.engine = make_engine(self.store, self.me)
        self.store.set_config(NAV, True)

    # --- writing ----------------------------------------------------------------------------

    def post(self, caption: str, images: list[tuple], hints: dict | None = None) -> bytes:
        """A picture post: 1 to IMAGES_MAX images [(bytes, mime, alt[, look])], each checked
        and stripped of metadata (as the microblog's), and a caption."""
        from microblog.app import _clean_images

        if not images:
            raise ValueError("a picture post needs a picture")
        if len(images) > schema.IMAGES_MAX:
            raise media.MediaError(f"at most {schema.IMAGES_MAX} pictures in one post")
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt, **look}
                  for data, mime, alt, look in _clean_images(images)]
        return self.repo.create(schema.photo(caption, embeds, hints))

    def edit(self, eid: bytes, caption: str | None = None, hints: dict | None = None,
             images: list[dict] | None = None) -> bytes:
        """A picture post's caption, hints or pictures' looks ([{"fit", "focus", "role"}], one
        per picture). None: unchanged."""
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != PHOTO:
            raise ValueError("not a picture post of yours")
        rec = e.record
        embeds = list(rec.get("embeds") or ())
        if images is not None:
            if len(images) != len(embeds):
                raise ValueError(f"one look for each of the {len(embeds)} pictures")
            embeds = [{**{k: v for k, v in emb.items() if k not in ("fit", "focus", "role")},
                       **look_mod.check_embed_look(lk)} for emb, lk in zip(embeds, images, strict=True)]
        return self.repo.edit(eid, schema.photo(rec.get("text", "") if caption is None else caption, embeds,
                                                rec.get("hints") if hints is None else hints))

    def comment(self, on: bytes, text: str, reply_to: bytes | None = None) -> bytes:
        """A comment on a picture post (`reply_to`: an answer to one of its comments; answers
        stay one level deep, under the comment that started them)."""
        if reply_to is not None:
            parent = self.store.entity(reply_to)
            if parent is None or not parent.live or (parent.record or {}).get("type") != COMMENT \
                    or _first(parent.record, ON) != on:
                raise ValueError("not a comment on that picture post")
            reply_to = _first(parent.record, REPLY) or reply_to
        return self.repo.create(schema.comment(on, text, reply_to))

    def react(self, target: bytes, key: str, on: bool = True) -> bytes | None:
        """Add (or, with on=False, take back) a reaction to a picture post or a comment."""
        rec = schema.react(target, key)
        mine = [e for e in self._linking(REACTS, target, REACT) if e.owner == self.me and e.record.get("key") == rec["key"]]
        if on:
            return mine[0].id if mine else self.repo.create(rec)
        with self.repo.batch():
            for e in mine:
                self.repo.delete(e.id)
        return None

    def delete(self, eid: bytes):
        """A picture post or a comment of mine."""
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") not in (PHOTO, COMMENT):
            raise ValueError("can only delete your own pictures and comments")
        self.repo.delete(eid)

    def _linking(self, rel: str, target: bytes, type_: str) -> list[Entity]:
        out = []
        for k, _ in self.store.range("links", *prefix_range(links_prefix(rel, target))):
            e = self.store.entity(entity_of_key(k))
            if e is not None and e.live and e.record and e.record.get("type") == type_:
                out.append(e)
        return out

    # --- what's read (coulomb.reading: one reader among the app's parts) -------------------

    def wants(self) -> dict[bytes, Want]:
        return {}  # (whom I follow is the core's: each part says what it reads of them, `of`)

    def of(self, iid: bytes) -> list[Selection]:
        """Of someone followed: their picture posts, comments and reactions."""
        if iid not in self.host.follows.following():
            return []
        return [Selection("time", time_prefix(t)) for t in TYPES]

    def upkeep(self):
        pass

    # --- views (for an app's pages) ---------------------------------------------------------

    def feed(self, before: bytes | None = None, n: int = FEED_PAGE, owner: bytes | None = None,
             skip=None) -> dict:
        """Picture posts, newest first: mine and those of the people I follow (`owner`: one
        person's). `skip(eid)`: what not to show (mutes, what a server doesn't carry).
        {"items": [summary], "older": the key to pass as `before`, or None}."""
        people = None if owner is not None else {self.me, *self.host.follows.following()}
        lo, hi = prefix_range(time_prefix(PHOTO))
        items, older, at = [], None, before or hi
        while len(items) < n:
            rows = self.store.range("time", lo, at, owner=owner, limit=n * 2, reverse=True)
            for k, _ in rows:
                at = k
                eid = entity_of_key(k)
                if (people is not None and owner_of(eid) not in people) or (skip and skip(eid)):
                    continue
                e = self.store.entity(eid)
                if e is None or not e.live or not e.record:
                    continue
                items.append(self.summary(e, skip))
                if len(items) == n:
                    older = k
                    break
            if len(rows) < n * 2:
                break
        if older is not None and not self.store.range("time", lo, older, owner=owner, limit=1, reverse=True):
            older = None
        return {"items": items, "older": older}

    def summary(self, e: Entity, skip=None) -> dict:
        """A picture post as a tile: {"id", "owner", "name", "created", "caption", "cover",
        "count", "span", "comments", "reactions", "mine"}."""
        rec = e.record
        lk = look_mod.card_look(rec, e.owner == self.me, None, None, schema=GALLERY)
        imgs = _images(rec)
        looks = lk["embeds"]
        cover = next((i for i, l_ in enumerate(looks) if l_.get("role") == "cover"), 0)
        comments = [c for c in self._linking(ON, e.id, COMMENT) if not (skip and skip(c.id))]
        return {"id": e.id, "owner": e.owner, "name": self.host.name(e.owner), "created": e.created,
                "caption": rec.get("text") if isinstance(rec.get("text"), str) else "",
                "cover": self._image(imgs[cover], looks[cover]) if imgs else None, "count": len(imgs),
                "span": lk["post"]["gallery.span"], "comments": len(comments),
                "reactions": self.reactions(e.id, skip), "mine": e.owner == self.me}

    @staticmethod
    def _image(x: dict, look: dict) -> dict:
        return {"id": x["id"], "alt": x["alt"], **{k: look[k] for k in ("w", "h") if k in look},
                "fit": look.get("fit", "square"), "focus": look.get("focus", "c-c")}

    def reactions(self, target: bytes, skip=None) -> list[dict]:
        """[{"key", "n", "mine"}], the most used first."""
        got: dict[str, dict] = {}
        for e in self._linking(REACTS, target, REACT):
            k = e.record.get("key")
            if isinstance(k, str) and not (skip and skip(e.id)):
                r = got.setdefault(k, {"key": k, "n": 0, "mine": False})
                r["n"] += 1
                r["mine"] = r["mine"] or e.owner == self.me
        return sorted(got.values(), key=lambda r: (-r["n"], r["key"]))

    def photo(self, eid: bytes, skip=None) -> dict | None:
        """One picture post with every picture ("images") and its comments ("thread", each with
        its answers), or None: not held, or not a picture post."""
        e = self.store.entity(eid)
        if e is None or not e.live or not e.record or e.record.get("type") != PHOTO:
            return None
        rec = e.record
        lk = look_mod.card_look(rec, e.owner == self.me, None, None, schema=GALLERY)
        out = self.summary(e, skip)
        out["images"] = [self._image(x, lk["embeds"][i]) for i, x in enumerate(_images(rec))]
        out["hints"] = look_mod.clean_hints(rec.get("hints"))
        top, answers = _threaded([c for c in self._linking(ON, eid, COMMENT) if not (skip and skip(c.id))])

        def one(c: Entity) -> dict:
            return {"id": c.id, "owner": c.owner, "name": self.host.name(c.owner), "created": c.created,
                    "text": c.record.get("text") or "", "mine": c.owner == self.me,
                    "reactions": self.reactions(c.id, skip), "replies": [one(r) for r in answers.get(c.id, [])]}
        out["thread"] = [one(c) for c in top]
        return out

    # --- the site ---------------------------------------------------------------------------

    def render(self) -> dict[str, bytes | None]:
        """Bring gallery/ up to date (only pages whose inputs changed)."""
        changes = {self.site + p: v for p, v in self.engine.sync_outputs("gallery.site@1").items()}
        self.host.write_site(self, changes)
        return changes

    def site_files(self) -> dict[str, bytes]:
        return {self.site + p: v for p, v in self.engine.outputs("gallery.site@1").items()}

    def tiles(self, start: bytes | None = None) -> dict:
        """One page of my published grid as data: {"tiles": [...], "older": start or None}."""
        self.engine.refresh()
        s = self.engine.get("gallery.start@1") if start is None else start
        return self.engine.get("gallery.page-data@1", s) if s is not None else {"tiles": [], "older": None, "newer": None}


def make_engine(store, me: bytes, page_target: int = PAGE_TARGET) -> Engine:
    eng = Engine(store, ns="gallery")
    marks = page_target.bit_length() - 1
    prefix = time_prefix(PHOTO)
    lo_all, hi_all = prefix_range(prefix)

    def seek(ctx: Ctx, lo: bytes, hi: bytes | None, reverse: bool):
        rows = ctx.range("time", prefix + lo, prefix + hi if hi is not None else hi_all, owner=me, marks=marks,
                         limit=1, reverse=reverse)
        return rows[0][0][len(prefix):] if rows else None

    def items(ctx: Ctx, lo: bytes, hi: bytes | None, limit=None):
        rows = ctx.range("time", prefix + lo, prefix + hi if hi is not None else hi_all, owner=me, limit=limit)
        return [entity_of_key(k) for k, _ in rows]

    def live(ctx: Ctx, eid: bytes, type_: str) -> dict | None:
        e = ctx.entity(eid)
        return e.record if e is not None and e.live and e.record and e.record.get("type") == type_ else None

    def linking(ctx: Ctx, rel: str, target: bytes, type_: str) -> list[Entity]:
        out = []
        for k, _ in ctx.range("links", *prefix_range(links_prefix(rel, target))):
            e = ctx.entity(entity_of_key(k))
            if e is not None and e.live and e.record and e.record.get("type") == type_:
                out.append(e)
        return out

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
        rows = ctx.range("time", lo_all, hi_all, owner=me, marks=marks)
        starts = [k[len(prefix):] for k, _ in rows]
        if not starts or items(ctx, b"", starts[0], 1):
            starts.insert(0, b"")
        return starts

    @eng.rule("gallery.photos@1")
    def photos(ctx: Ctx, _=None):
        """Every picture post of mine (each has its own page)."""
        return items(ctx, b"", None)

    @eng.rule("gallery.presented@1")
    def presented(ctx: Ctx, eid: bytes):
        for k, _ in reversed(ctx.range("links", *prefix_range(links_prefix("style", eid)), owner=me)):
            p = ctx.entity(entity_of_key(k))
            if p is not None and p.live and p.record and p.record.get("type") == PRESENTATION:
                embs = p.record.get("embeds_look")
                return {"hints": look_mod.clean_hints(p.record.get("hints")),
                        "embeds": [look_mod.embed_look(x) for x in (embs if isinstance(embs, list) else [])[:16]]}
        return {}

    @eng.rule("gallery.look@1")
    def look(ctx: Ctx, eid: bytes):
        rec = live(ctx, eid, PHOTO)
        if rec is None:
            return None
        return look_mod.card_look(rec, True, ctx.get("gallery.presented@1", eid),
                                  ctx.config("microblog.look_defaults"), schema=GALLERY)

    def img(x, l_) -> dict:
        return {"src": layout.obj(x["id"]), "alt": x["alt"], **{k: l_[k] for k in ("w", "h") if k in l_},
                "fit": l_["fit"], "focus": l_["focus"]}

    @eng.rule("gallery.tile@1")
    def tile(ctx: Ctx, eid: bytes):
        """One picture post's tiles: [{"post", "title", "span", "feature", "images": [{"src", "alt",
        "w", "h", "fit", "focus"}], "count"}] -- one tile, or one per picture when it doesn't
        stack. [] if gone."""
        rec = live(ctx, eid, PHOTO)
        lk = ctx.get("gallery.look@1", eid)
        if rec is None or lk is None:
            return []
        pics = [(x, lk["embeds"][i]) for i, x in enumerate(_images(rec)) if i < len(lk["embeds"])]
        if not pics:
            return []
        cover = next((p for p in pics if p[1].get("role") == "cover"), pics[0])
        post = lk["post"]
        cap = rec.get("text") if isinstance(rec.get("text"), str) else ""
        base = {"post": photo_path(eid), "title": cap.strip().split("\n", 1)[0][:80] or None,
                "span": post["gallery.span"], "feature": post["feature"]}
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

    @eng.rule("gallery.name@1")
    def name(ctx: Ctx, who: bytes):
        for k, _ in reversed(ctx.range("time", *prefix_range(time_prefix(PROFILE)), owner=who)):
            e = ctx.entity(entity_of_key(k))
            if e and e.live and e.record and isinstance(e.record.get("name"), str):
                return e.record["name"][:80]
        return identity_text(who)[:12] + "…"

    def tile_html(t: dict, rel: str) -> str:
        im = t["images"][0]
        cls = " ".join(["tile", f"g-span-{t['span']}", *(["g-feature"] if t["feature"] else [])])
        icls = " ".join([f"g-fit-{im['fit'].replace(':', 'x')}", f"g-focus-{im['focus']}"])
        size = f" width={int(im['w'])} height={int(im['h'])}" if im.get("w") and im.get("h") else ""
        n = f"<span class=n>{t['count']}</span>" if t["count"] > 1 else ""
        cap = f"<span class=t>{esc(t['title'])}</span>" if t["title"] else ""
        return (f'<a class="{cls}" href="{esc(rel + "gallery/" + t["post"])}"><img class="{icls}" '
                f'src="{esc(rel + im["src"])}" alt="{esc(im["alt"])}"{size} loading=lazy>{n}{cap}</a>')

    def shell(ctx: Ctx, title: str, depth: int, body: str) -> str:
        rel = "../" * depth  # (to the site's root)
        who = ctx.get("gallery.name@1", me)
        return (f'<!doctype html><html lang=en><meta charset=utf-8>'
                f'<meta name=viewport content="width=device-width,initial-scale=1">'
                f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
                f'<title>{esc(title or who)} · Pictures</title><link rel=stylesheet href="{rel}gallery/style.css">'
                f'<header><h1><a href="{rel}gallery/index.html">{esc(who)}</a></h1>'
                f'<nav><a href="{rel}index.html">Posts</a><a href="{rel}gallery/index.html">Pictures</a></nav></header>'
                f"<main>{body}</main></html>")

    def grid_html(ctx: Ctx, start: bytes | None, depth: int) -> str:
        rel = "../" * depth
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
        return shell(ctx, "", depth, body)

    @eng.rule("gallery.head@1")
    def head(ctx: Ctx, _=None):
        return grid_html(ctx, ctx.get("gallery.start@1"), 1)

    @eng.rule("gallery.page@1")
    def page(ctx: Ctx, start: bytes):
        return grid_html(ctx, start, 2)

    def reactions_html(ctx: Ctx, target: bytes) -> str:
        got: dict[str, int] = {}
        for e in linking(ctx, REACTS, target, REACT):
            k = e.record.get("key")
            if isinstance(k, str):
                got[k] = got.get(k, 0) + 1
        if not got:
            return ""
        return "<div class=reactions>" + "".join(f"<span>{esc(k)} {n}</span>" for k, n in
                                                 sorted(got.items(), key=lambda x: (-x[1], x[0]))) + "</div>"

    def when(ms) -> str:
        return f"<time>{time.strftime('%Y-%m-%d', time.gmtime((ms or 0) / 1000))}</time>"

    @eng.rule("gallery.photo-page@1")
    def photo_page(ctx: Ctx, eid: bytes):
        """A picture post's own page: every picture, the caption, reactions, and the comments
        held (mine and those of the people I follow)."""
        rel = "../../"
        rec = live(ctx, eid, PHOTO)
        lk = ctx.get("gallery.look@1", eid)
        if rec is None or lk is None:
            return shell(ctx, "", 2, "<p class=gone>This picture post is gone.</p>")
        figs = []
        for i, x in enumerate(_images(rec)):
            l_ = lk["embeds"][i] if i < len(lk["embeds"]) else {}
            size = f" width={int(l_['w'])} height={int(l_['h'])}" if l_.get("w") and l_.get("h") else ""
            figs.append(f'<figure><img src="{esc(rel + layout.obj(x["id"]))}" alt="{esc(x["alt"])}"{size}></figure>')
        e = ctx.entity(eid)
        cap = rec.get("text") if isinstance(rec.get("text"), str) else ""
        top, answers = _threaded(linking(ctx, ON, eid, COMMENT))

        def comment_html(c: Entity) -> str:
            sub = "".join(comment_html(r) for r in answers.get(c.id, []))
            return (f"<div class=comment id=c{object_text(c.id)[-12:]}><span class=who>"
                    f"{esc(ctx.get('gallery.name@1', c.owner))}</span> {when(c.created)}"
                    f"{render_text(c.record.get('text') or '')}{reactions_html(ctx, c.id)}"
                    + (f"<div class=replies>{sub}</div>" if sub else "") + "</div>")

        comments = "".join(comment_html(c) for c in top)
        body = (f"<article class=photo>{''.join(figs)}"
                + (f"<div class=caption>{render_text(cap)}</div>" if cap.strip() else "")
                + f"<p>{when(e.created if e else 0)}</p>{reactions_html(ctx, eid)}"
                + (f"<section class=comments><h2>Comments</h2>{comments}</section>" if comments else "")
                + "</article>")
        return shell(ctx, cap.strip().split("\n", 1)[0][:80], 2, body)

    @eng.rule("gallery.static@1")
    def static(ctx: Ctx, name: str):
        return {"style.css": CSS}[name]

    @eng.rule("gallery.site@1")
    def site(ctx: Ctx, _=None):
        files = {"index.html": ["gallery.head@1", None], "style.css": ["gallery.static@1", "style.css"]}
        for s in ctx.get("gallery.pages@1"):
            files[f"page/{page_name(s)}.html"] = ["gallery.page@1", s]
        for eid in ctx.get("gallery.photos@1"):
            files[photo_path(eid)] = ["gallery.photo-page@1", eid]
        return {"files": files, "subs": []}

    return eng


__all__ = ["GALLERY", "Gallery", "attach", "photo_path"]
