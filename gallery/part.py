"""The gallery part (see the package's docstring)."""

from __future__ import annotations

import dataclasses
import time
import typing
import urllib.parse

from coulomb import layout, media, square_refs
from coulomb import mentions as core_mentions
from coulomb.box import SEALED
from coulomb.derive import Ctx, Engine, Entities
from coulomb.ids import (
    ckey,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    prefix_range,
    split_oid,
)
from coulomb.index import Entity, links_prefix, time_prefix
from coulomb.mentions import at_map
from coulomb.pages import page_name
from coulomb.reading import Want
from coulomb.standing import ROOM, room_of, square_standing
from coulomb.sync import Selection
from microblog import look as look_mod
from microblog.look import FITS, FOCUS, ROLES, Key, Schema
from microblog.render import site_header
from microblog.schema import PRESENTATION, PROFILE
from microblog.text import esc, render_text
from microblog.views import (
    CSP,
    HEADER,
    ME_NAME,
    OTHER_PAGES,
    ROBOTS,
    index_months,
    location_of,
    month_parts,
    month_range,
    parts_nav,
    shown_squares,
    square_link,
    square_path,
    square_room,
    tag_slug,
)

from . import schema
from .circles import GalleryCircles, Sealed
from .schema import COMMENT, ON, PHOTO, REACT, REACTS, REPLY, TYPES

SPANS = ("1x1", "2x1", "1x2", "2x2")
PAGE_TARGET = 32  # (tiles a page holds, on average: a power of two)
NAV = "microblog.nav_gallery"  # (the microblog's pages link here while it's set)
FEED_PAGE = 30  # (picture posts on a page of the app's gallery)
SQ_PICTURES = 60  # (a square's picture posts on a page of a site's gallery: its newest; a month's part)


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
main{max-width:64rem}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(10rem,1fr));grid-auto-rows:10rem;grid-auto-flow:dense;
gap:.3rem;margin:1rem 0}
.tile{position:relative;display:block;overflow:hidden;border-radius:.3rem;background:var(--line)}
.tile img{display:block;width:100%;height:100%;object-fit:cover}.tile img.g-fit-original{object-fit:contain}
.g-span-2x1{grid-column:span 2}.g-span-1x2{grid-row:span 2}.g-span-2x2,.g-feature{grid-column:span 2;grid-row:span 2}
.tile .n{position:absolute;right:.3rem;top:.3rem;background:#0009;color:#fff;font-size:.75rem;padding:0 .35rem;border-radius:.6rem}
.tile .t{position:absolute;left:0;right:0;bottom:0;padding:.2rem .4rem;background:#0008;color:#fff;font-size:.85rem;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
nav.gtabs{display:flex;gap:1.2rem;margin:.8rem 0 0}nav.gtabs a[aria-current]{font-weight:600;text-decoration:none}
nav.pager,nav.step{display:flex;justify-content:space-between;padding:1rem 0}nav.step{padding:.6rem 0 0}.gone{color:var(--muted);font-style:italic}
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


# (a picture post the site's tag pages list, as their #tags are the site's: linked to its page here)
OTHER_PAGES[PHOTO] = ("gallery", lambda eid: "gallery/" + photo_path(eid))


def _images(rec: dict) -> list[dict]:
    return [look_mod.embed_fields(x) for x in rec.get("embeds") or []
            if isinstance(x, dict) and isinstance(x.get("id"), bytes) and str(x.get("mime", "")).startswith("image/")]


def _first(rec: dict, rel: str) -> bytes | None:
    return next((x[1] for x in rec.get("links") or []
                 if isinstance(x, list) and len(x) == 2 and x[0] == rel and isinstance(x[1], bytes)), None)


def _edited(e) -> bool:
    """Whether a held entity was edited (its entry's modified time isn't its created one)."""
    entry = getattr(e, "entry", None) or {}
    return bool(entry) and entry.get("m") != entry.get("c")


def _threaded(cs: list[Entity]) -> tuple[list[Entity], dict[bytes, list[Entity]]]:
    """Comments oldest first, as (the top level, {comment: its answers})."""
    cs = sorted(cs, key=lambda c: (c.created or 0, c.id))
    ids = {c.id for c in cs}
    top, answers = [], {}
    for c in cs:
        parent = _first(c.record, REPLY)
        (answers.setdefault(parent, []) if parent in ids else top).append(c)
    return top, answers


@dataclasses.dataclass
class Note:
    """One notification (`Gallery.notifications`)."""

    kind: str  # "comment", "reply", "mention", "react"
    entity: Entity  # the other account's comment, picture post or reaction
    target: bytes  # what of mine it's about (my picture post or comment; my identity, for a mention)


MORE_TTL_S = 300  # (comments and reactions of people not followed: kept this long)
EMPTY_TTL_S = 30  # (none yet: asked again sooner)


class _Far:
    """A record of someone not followed, looked up and verified (never imported)."""

    stranger = True

    def __init__(self, eid: bytes, owner: bytes, created: int, record: dict, locations=()):
        self.id, self.owner, self.created, self.record = eid, owner, created, record
        self.locations = list(locations)


def _targets(rec: dict, rel: str) -> set:
    return {x[1] for x in rec.get("links") or [] if isinstance(x, list) and len(x) >= 2 and x[0] == rel}


def time_key(e: Entity) -> bytes:
    """A picture post's key in the time index (`coulomb.index.time_rule`)."""
    return ckey(PHOTO, e.created, *split_oid(e.id))


def _step(range_, owner: bytes, lo: bytes, hi: bytes, reverse: bool, skip=None, n: int = 8) -> bytes | None:
    """The first of `owner`'s picture posts in [lo, hi) (the last, `reverse`) not skipped."""
    while True:
        got = range_("time", lo, hi, owner=owner, limit=n, reverse=reverse)
        for k, _ in got:
            eid = entity_of_key(k)
            if not (skip and skip(eid)):
                return eid
        if len(got) < n:
            return None
        if reverse:
            hi = got[-1][0]
        else:
            lo = got[-1][0] + b"\x00"


def attach(app) -> Gallery:
    return app.add(Gallery(app))


OFF = "gallery.unpublished"  # (device config: its pages were taken down while it was off)


def unpublish(app) -> list[str]:
    """The gallery turned off on an identity's app (`coulomb.app.App`, the part not attached):
    its pages taken off the site (deleted here and, at the next publish, from hosts), once.
    Attached again, it publishes every page anew. Returns the paths deleted."""
    st = app.repo.store
    st.set_config(NAV, False)
    if st.config(OFF):
        return []
    paths = set(st.files.list(Gallery.site))
    paths |= {Gallery.site + p for p in make_engine(st, app.repo.iid).outputs("gallery.site@1")}
    if paths:
        app.repo.apply_outputs({p: None for p in sorted(paths)}, remote_deletes=True)
    st.set_config(OFF, True)
    return sorted(paths)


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
        self._more: dict[bytes, tuple[float, list]] = {}  # (people not followed: in memory, briefly)
        self.lookups = None
        self.cp = GalleryCircles(self)

    def entity(self, eid: bytes):
        """A record of the gallery's I can read: held in the clear, or sealed to a circle I'm in
        (`Sealed`, opened). None: neither."""
        e = self.store.entity(eid)
        if e is not None and e.live and e.record and e.record.get("type") != SEALED:
            return e
        return self.cp.entity(eid) if e is None or e.live else None

    def circle_of(self, eid: bytes | None) -> bytes | None:
        """The circle a record is sealed to (None: in the clear, or not one I can read)."""
        if eid is None:
            return None
        e = self.store.entity(eid)
        if e is not None and e.live and e.record and e.record.get("type") != SEALED:
            return None
        return self.cp.of(eid)

    # --- squares (design C.SQ): picture posts in a square, read and kept as its posts are ---------

    def _rooms(self):
        """Chat's rooms, where it's attached (the gallery doesn't import chat)."""
        return next((p.rooms for p in self.host.parts if hasattr(getattr(p, "rooms", None), "note")), None)

    def square_room(self, rid: bytes) -> dict | None:
        """A square's record ({"name", "about", ...}), once read; None if it isn't one."""
        e = self.store.entity(rid)
        rec = e.record if e is not None and e.live else None
        return rec if rec and rec.get("type") == ROOM and rec.get("square") else None

    def square_of(self, eid: bytes | None) -> bytes | None:
        """The square a public record held is in, or None."""
        e = self.store.entity(eid) if eid is not None else None
        rid = room_of(e.record) if e is not None and e.live and e.record else None
        return rid if rid is not None and self.square_room(rid) is not None else None

    def _joined_square(self, rid: bytes | None):
        if rid is None:
            return
        rooms = self._rooms()
        if rooms is None or rid not in rooms.joined():
            raise ValueError("join the square first")

    def _in_square(self, rid: bytes | None, eid: bytes) -> bytes:
        """(Something of mine put in a square: its sequencer hears of it after it's published.)"""
        if rid is not None:
            self._rooms().note(rid, eid)
        return eid

    def square_standing(self, rid: bytes) -> dict:
        """{"mods", "banned", "hidden"} (sets) of a square, from the records held."""
        s = square_standing(lambda lo, hi: [k for k, _ in self.store.range("time", lo, hi)], self.store.entity, rid)
        return {"mods": {i for i, _ in s["mods"]}, "banned": set(s["banned"]), "hidden": set(s["hidden"])}

    def _square_gone(self, rid: bytes | None):
        """What a square's team left out of it (hidden, or by someone banned): a test of an id,
        or None outside a square. Its team still sees what it hid (marked)."""
        if rid is None:
            return None
        s = self.square_standing(rid)
        team = self.me in s["mods"]
        return lambda eid: owner_of(eid) in s["banned"] or (eid in s["hidden"] and not team)

    # --- writing ----------------------------------------------------------------------------

    def post(self, caption: str, images: list[tuple], hints: dict | None = None,
             circle: bytes | None = None, square: bytes | None = None) -> bytes:
        """A picture post: 1 to IMAGES_MAX images [(bytes, mime, alt[, look])], each checked
        and stripped of metadata (as the microblog's), and a caption. `circle`: sealed to that
        circle (its pictures sealed too) instead of published; `square`: published, in that
        square (one I'm in)."""
        from microblog.app import _clean_images

        if not images:
            raise ValueError("a picture post needs a picture")
        if len(images) > schema.IMAGES_MAX:
            raise media.MediaError(f"at most {schema.IMAGES_MAX} pictures in one post")
        if circle is not None and square is not None:
            raise ValueError("a circle's posts stay in the circle; a square's are public")
        if square is not None and self.square_room(square) is None:
            raise ValueError("not a square that's been read here: join it first")
        self._joined_square(square)
        cleaned = _clean_images(images)
        if circle is not None:
            if circle not in self.cp.names():
                raise ValueError("not a circle you're in")
            return self.cp.seal(circle, self._named(schema.photo(caption, self.cp.embeds(cleaned), hints,
                                                                 *self._mentions(caption)), caption))
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt, **look}
                  for data, mime, alt, look in cleaned]
        return self._in_square(square, self.repo.create(self._named(
            schema.photo(caption, embeds, hints, *self._mentions(caption), room=square), caption)))

    def edit(self, eid: bytes, caption: str | None = None, hints: dict | None = None,
             images: list[dict] | None = None) -> bytes:
        """A picture post's caption, hints or pictures' looks ([{"fit", "focus", "role"}], one
        per picture). None: unchanged."""
        e = self.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != PHOTO:
            raise ValueError("not a picture post of yours")
        rec = e.record
        embeds = list(rec.get("embeds") or ())
        if images is not None:
            if len(images) != len(embeds):
                raise ValueError(f"one look for each of the {len(embeds)} pictures")
            embeds = [{**{k: v for k, v in emb.items() if k not in ("fit", "focus", "role")},
                       **look_mod.check_embed_look(lk)} for emb, lk in zip(embeds, images, strict=True)]
        caption = rec.get("text", "") if caption is None else caption
        new = self._named(schema.photo(caption, embeds, rec.get("hints") if hints is None else hints,
                                       *self._mentions(caption, at_map(rec)), room=room_of(rec)), caption, rec)
        if isinstance(e, Sealed):
            return self.cp.edit(e.circle, eid, new)
        return self._in_square(self.square_of(eid), self.repo.edit(eid, new))  # (pointed at again)

    def comment(self, on: bytes, text: str, reply_to: bytes | None = None) -> bytes:
        """A comment on a picture post (`reply_to`: an answer to one of its comments; answers
        stay one level deep, under the comment that started them). A comment on a circle's
        picture post is sealed to that circle."""
        cid = self.circle_of(on)
        if reply_to is not None:
            held = self.entity(reply_to)
            rec = held.record if held is not None and held.live else \
                next((c.record for c in self._more.get((ON, on), (0, []))[1] if c.id == reply_to), None)
            if not rec or rec.get("type") != COMMENT or _first(rec, ON) != on:  # (held, or a stranger's just shown)
                raise ValueError("not a comment on that picture post")
            reply_to = _first(rec, REPLY) or reply_to
        if cid is not None:
            return self.cp.seal(cid, self._named(schema.comment(on, text, reply_to, *self._mentions(text)), text))
        square = self.square_of(on)  # (a comment in a square: its readers read it there)
        self._joined_square(square)
        rec = self._named(schema.comment(on, text, reply_to, *self._mentions(text), room=square), text)
        return self._in_square(square, self.repo.create(rec))

    def hide_comment(self, eid: bytes, on: bool = True, public: bool = True):
        """Hide someone's comment on my picture post (with its answers): left out of my gallery
        pages and app (`public`: a presentation record of mine saying "hidden", like a reply's
        hide in the microblog: design C.AP.9), or my app only. It isn't deleted: it's theirs.
        On a circle's picture post, `public` seals the hide in the circle: every member's app
        leaves the comment out, and only members can tell I hid it."""
        if on:
            e = self.entity(eid)
            rec = e.record if e is not None and getattr(e, "live", True) else None
            photo = _first(rec, ON) if rec and rec.get("type") == COMMENT else None
            if photo is None or owner_of(photo) != self.me or owner_of(eid) == self.me:
                raise ValueError("only others' comments on my picture posts can be hidden")
        mb = self._microblog()
        if mb is None:
            raise ValueError("hiding comes with the posts part")
        mb.set_hidden(eid, True if on else None, public)

    def edit_comment(self, eid: bytes, text: str) -> bytes:
        """A comment of mine, with new words (what it's on and answers stay; its mentions follow
        the new text). Readers see "edited"."""
        e = self.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != COMMENT:
            raise ValueError("not a comment of yours")
        rec = e.record
        new = self._named(schema.comment(_first(rec, ON), text, _first(rec, REPLY), *self._mentions(text, at_map(rec)),
                                         room=room_of(rec)), text, rec)
        if isinstance(e, Sealed):
            return self.cp.edit(e.circle, eid, new)
        return self._in_square(self.square_of(eid), self.repo.edit(eid, new))

    def react(self, target: bytes, key: str, on: bool = True) -> bytes | None:
        """Add (or, with on=False, take back) a reaction to a picture post or a comment."""
        cid = self.circle_of(target)
        square = self.square_of(target) if cid is None else None  # (a reaction in a square: read there)
        rec = schema.react(target, key, room=square)
        mine = [e for e in self._linking(REACTS, target, REACT) if e.owner == self.me and e.record.get("key") == rec["key"]]
        if on:
            if mine:
                return mine[0].id
            if cid is not None:
                return self.cp.seal(cid, rec)
            self._joined_square(square)
            return self._in_square(square, self.repo.create(rec))
        with self.repo.batch():
            for e in mine:
                self.repo.delete(e.id)
        return None

    def delete(self, eid: bytes):
        """A picture post or a comment of mine."""
        e = self.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") not in (PHOTO, COMMENT):
            raise ValueError("can only delete your own pictures and comments")
        if isinstance(e, Sealed):
            self.cp.delete(eid)  # (and its sealed pictures)
        else:
            self.repo.delete(eid)

    def _linking(self, rel: str, target: bytes, type_: str) -> list[Entity]:
        """Records of `type_` with a `rel` link to `target`, oldest first: in the clear, or (the
        target sealed to a circle) in its circle."""
        cid = self.circle_of(target)
        if cid is not None:
            return [s for s in self.cp.linking(rel, target, type_) if s.circle == cid]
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
             skip=None, circle: bytes | None = None, held: bool = False, square: bytes | None = None) -> dict:
        """Picture posts, newest first: mine and those of the people I follow (`owner`: one
        person's; `held`: every one held, as a server's directory holds everyone's there), all
        public; or (`circle`) one circle's, as the microblog's Home and circles are apart. `skip(eid)`: what not to show (mutes, what a server doesn't carry).
        {"items": [summary], "older": the key to pass as `before` (created, owner, digest), or
        None}."""
        rows: list[tuple[bytes, typing.Any]] = []
        if square is not None:  # (a square's: everyone's in it, held -- by its `room` links, newest first)
            gone = self._square_gone(square)
            prefix = links_prefix("room", square)
            lo, hi = prefix_range(prefix)
            at = prefix + before if before is not None else hi
            while len(rows) <= n:
                got = self.store.range("links", lo, at, limit=n * 2, reverse=True)
                for k, _ in got:
                    at = k
                    eid = entity_of_key(k)
                    if (skip and skip(eid)) or gone(eid):
                        continue
                    e = self.store.entity(eid)
                    if e is None or not e.live or not e.record or e.record.get("type") != PHOTO:
                        continue
                    rows.append((k[len(prefix):], e))
                    if len(rows) > n:
                        break
                if len(got) < n * 2:
                    break
        elif circle is None:
            people = None if owner is not None or held else {self.me, *self.host.follows.following()}
            tests: dict = {}  # (a square's picture post, where else it shows: what its team left out, too)

            def gone(e) -> bool:
                rid = room_of(e.record)
                if rid is None or self.square_room(rid) is None:
                    return False
                if rid not in tests:
                    tests[rid] = self._square_gone(rid)
                return tests[rid](e.id)
            prefix = time_prefix(PHOTO)
            lo, hi = prefix_range(prefix)
            at = prefix + before if before is not None else hi
            while len(rows) <= n:
                got = self.store.range("time", lo, at, owner=owner, limit=n * 2, reverse=True)
                for k, _ in got:
                    at = k
                    eid = entity_of_key(k)
                    if (people is not None and owner_of(eid) not in people) or (skip and skip(eid)):
                        continue
                    e = self.store.entity(eid)
                    if e is None or not e.live or not e.record or gone(e):
                        continue
                    rows.append((k[len(prefix):], e))
                    if len(rows) > n:
                        break
                if len(got) < n * 2:
                    break
        else:
            rows += [(k, s) for k, s in self.cp.rows(circle, before, n, owner) if not (skip and skip(s.id))]
        rows.sort(key=lambda r: r[0], reverse=True)
        page = rows[:n]
        return {"items": [self.summary(e, skip) for _, e in page], "older": page[-1][0] if len(rows) > n else None}

    def around(self, eid: bytes, skip=None) -> tuple[bytes | None, bytes | None]:
        """The same person's picture posts just newer and just older than `eid` (its page's
        ← →): their ids, or None at either end (`skip(eid)`: what's passed over)."""
        e = self.store.entity(eid)
        if e is None or not e.live or not e.record or e.record.get("type") != PHOTO:
            return None, None
        lo, hi = prefix_range(time_prefix(PHOTO))
        return (_step(self.store.range, e.owner, time_key(e) + b"\x00", hi, False, skip),
                _step(self.store.range, e.owner, lo, time_key(e), True, skip))

    def summary(self, e: Entity, skip=None) -> dict:
        """A picture post as a tile: {"id", "owner", "name", "created", "caption", "cover",
        "count", "span", "comments", "reactions", "mine"}."""
        rec = e.record
        lk = self.look(e)
        imgs = _images(rec)
        looks = lk["embeds"]
        cover = next((i for i, l_ in enumerate(looks) if l_.get("role") == "cover"), 0)
        sq = None if isinstance(e, Sealed) or getattr(e, "stranger", False) else self.square_of(e.id)
        gone = self._square_gone(sq) or (lambda _eid: False)
        comments = [c for c in self._linking(ON, e.id, COMMENT) if not (skip and skip(c.id))
                    and not self._author_hid(e, c) and not gone(c.id)]
        far = getattr(e, "stranger", False)
        out = {"id": e.id, "owner": e.owner, "name": self._stranger_name(e.owner) if far else self._name(e.owner),
               "created": e.created, "stranger": far, "url": None if isinstance(e, Sealed) else self.url(e.id, getattr(e, "locations", ())),
               "caption": rec.get("text") if isinstance(rec.get("text"), str) else "",
               "cover": self._image(imgs[cover], looks[cover]) if imgs else None, "count": len(imgs),
               "span": lk["post"]["gallery.span"], "comments": len(comments),
               "reactions": self.reactions(e.id, skip), "mine": e.owner == self.me,
               "at": {h: identity_text(i) for h, i in at_map(rec).items()}, "squares": square_refs.shown(rec),
               "tags": schema.tags_in(rec.get("text") or ""),
               "edited": _edited(e)}
        if isinstance(e, Sealed):
            out["circle"] = {"id": e.circle.hex(), "name": self.cp.names().get(e.circle, "")}
            if out["cover"]:
                out["cover"]["sealed"] = True
        if sq is not None:
            st = self.square_standing(sq)
            out["square"] = {"id": object_text(sq), "name": str(self.square_room(sq).get("name") or ""),
                             "team": self.me in st["mods"], "hidden": e.id in st["hidden"],
                             "joined": sq in (self._rooms().joined() if self._rooms() is not None else {})}
            out["reactions"] = self.reactions(e.id, lambda x: (skip and skip(x)) or gone(x))
        return self._moderate(out, e.id)

    def look(self, e) -> dict:
        """A picture post's look in the app, as `card_look` layers it: how I like to read (this
        device's reader look), how I show it (my presentation record: for a circle's, the one
        sealed in its circle), its author's hints, and my site's defaults (mine only)."""
        mine = e.owner == self.me
        curator = self.cp.presented(e.id, self.me, e.circle) if isinstance(e, Sealed) else self._presented(e.id)
        return look_mod.card_look(e.record, mine, curator, self.store.config("microblog.look_defaults") if mine else None,
                                  self.store.state("microblog.reader_look"), schema=GALLERY)

    def _author_hid(self, e, c) -> bool:
        """Whether a circle picture post's author hid comment `c` under it (sealed in the circle)."""
        return isinstance(e, Sealed) and c.owner != e.owner and self.cp.hidden_by(c.id, e.owner, e.circle)

    def _presented(self, eid: bytes) -> dict | None:
        for k, _ in reversed(self.store.range("links", *prefix_range(links_prefix("style", eid)), owner=self.me)):
            p = self.store.entity(entity_of_key(k))
            if p is not None and p.live and p.record and p.record.get("type") == PRESENTATION:
                embs = p.record.get("embeds_look")
                return {"hints": look_mod.clean_hints(p.record.get("hints")),
                        "embeds": [look_mod.embed_look(x) for x in (embs if isinstance(embs, list) else [])[:16]]}
        return None

    @staticmethod
    def _image(x: dict, look: dict) -> dict:
        return {"id": x["id"], "alt": x["alt"], **{k: look[k] for k in ("w", "h") if k in look},
                "fit": look.get("fit", "square"), "focus": look.get("focus", "c-c"), "role": look.get("role", "gallery")}

    def reactions(self, target: bytes, skip=None, more: bool = False) -> list[dict]:
        """[{"key", "n", "mine"}], the most used first (`more`: people not followed's too)."""
        got: dict[str, dict] = {}
        far = self.more(REACTS, target, REACT) if more else []
        for e in [*self._linking(REACTS, target, REACT), *far]:
            k = e.record.get("key")
            if isinstance(k, str) and not (skip and skip(e.id)):
                r = got.setdefault(k, {"key": k, "n": 0, "mine": False})
                r["n"] += 1
                r["mine"] = r["mine"] or e.owner == self.me
        return sorted(got.values(), key=lambda r: (-r["n"], r["key"]))

    def photo(self, eid: bytes, skip=None, more: bool = False) -> dict | None:
        """One picture post with every picture ("images") and its comments ("thread", each with
        its answers), or None: not held, or not a picture post. `more`: with the comments and
        reactions of people not followed, as the aggregator's query service points to them
        (looked up and verified, never imported: so never on my published pages)."""
        e = self.entity(eid)
        if e is None and more and owner_of(eid) != self.me:
            e = self.stranger(eid)  # (someone not followed: looked up)
        if e is None or not getattr(e, "live", True) or not e.record or e.record.get("type") != PHOTO:
            return None
        rec = e.record
        lk = self.look(e)
        out = self.summary(e, skip)
        out["images"] = [self._image(x, lk["embeds"][i]) | ({"sealed": True} if isinstance(e, Sealed) else {})
                         for i, x in enumerate(_images(rec))]
        more = more and not isinstance(e, Sealed)  # (a circle's: only its members, all held)
        out["hints"] = look_mod.clean_hints(rec.get("hints"))
        if out["mine"]:  # (each picture's look as the post gives it, for its edit form)
            out["own"] = [{k: x[k] for k in ("fit", "focus", "role") if isinstance(x, dict) and x.get(k)}
                          for x in rec.get("embeds") or ()]
        mb = self._microblog()
        gone = {t for t in mb.hidden_marks() if isinstance(t, bytes)} if mb is not None else set()
        if isinstance(e, Sealed):  # (and in a circle, what its author hid under it, for every member)
            gone |= {c.id for c in self._linking(ON, eid, COMMENT) if self._author_hid(e, c)}
        sq = self.square_of(eid) if not isinstance(e, Sealed) else None
        sq_gone = self._square_gone(sq)
        team_hid = self.square_standing(sq)["hidden"] if sq is not None else set()  # (its team sees them, marked)
        if sq_gone is not None:  # (in a square: what its team left out)
            skip = (lambda x, _s=skip: bool(_s and _s(x)) or sq_gone(x))
        held = [c for c in self._linking(ON, eid, COMMENT) if not (skip and skip(c.id)) and c.id not in
                (gone if isinstance(e, Sealed) else ()) and _first(c.record, REPLY) not in gone]
        # (an answer to a comment I hid goes with it)
        strangers = [c for c in self.more(ON, eid, COMMENT) if not (skip and skip(c.id))] if more else []
        top, answers = _threaded(sorted(held + strangers, key=lambda c: (c.created, c.id)))
        if more:
            out["reactions"] = self.reactions(eid, skip, more=True)
            out["comments"] = len(held) + len(strangers)

        def one(c) -> dict:
            far = getattr(c, "stranger", False)
            return {"id": c.id, "owner": c.owner, "name": self._stranger_name(c.owner) if far else self._name(c.owner),
                    "created": c.created, "text": c.record.get("text") or "", "mine": c.owner == self.me,
                    "at": {h: identity_text(i) for h, i in at_map(c.record).items()},
                    "squares": square_refs.shown(c.record), "edited": _edited(c),
                    "stranger": far, "reactions": self.reactions(c.id, skip, more=more and not far),
                    "team_hid": c.id in team_hid,
                    "replies": [one(r) for r in answers.get(c.id, [])]} | self._moderate({"mine": c.owner == self.me}, c.id)
        out["thread"] = [one(c) for c in top]
        return out

    def more(self, rel: str, target: bytes, type_: str, n: int = 50) -> list:
        """What people not followed link to `target` by `rel` (records of `type_`), as the
        aggregator's query service points to them: each looked up at its author's site and
        verified (the link has to be in what the author signed). Kept a few minutes."""
        import time

        from coulomb.services import ServiceError, call
        from coulomb.sync import LIVE, lookup
        from coulomb.transport import FetchError

        agg = self.host.aggregator or {}
        if not agg.get("query"):
            return []
        hit = self._more.get((rel, target))
        if hit is not None and time.monotonic() - hit[0] < (MORE_TTL_S if hit[1] else EMPTY_TTL_S):
            return hit[1]
        try:
            got = call(agg["net"], agg["query"], "linked", {"rel": rel, "target": target, "n": n})
        except (ServiceError, FetchError, OSError, ValueError):
            return []
        self._lookups()
        out = []
        for item in got.get("items") or []:
            eid, owner = item.get("entity"), item.get("owner")
            if not (isinstance(eid, bytes) and isinstance(owner, bytes)) or owner_of(eid) != owner:
                continue
            if self.store.entity(eid) is not None or owner in self.host.follows.following() or owner == self.me:
                continue  # (held, or theirs to read in full)
            locs = [u for u in item.get("locations") or [] if isinstance(u, str)]
            try:
                r = lookup(self.store, eid, self.host.reader(), locs, self.lookups)
            except (FetchError, OSError, ValueError):
                continue
            rec = r.record if r.status == LIVE and isinstance(r.record, dict) else None
            if rec is None or rec.get("type") != type_ or target not in _targets(rec, rel):
                continue
            self._met(owner, locs)
            out.append(_Far(eid, owner, (r.entry or {}).get("c") or 0, rec, locs))
        out.sort(key=lambda c: (c.created, c.id))
        self._more[(rel, target)] = (time.monotonic(), out)
        return out

    def _microblog(self):
        from microblog.app import Microblog

        return self.host.part(Microblog)

    def _stranger_name(self, owner: bytes, locs=()) -> str:
        mb = self._microblog()
        return mb.stranger_name(owner, locs) if mb is not None else self.host.shown(owner)

    def _name(self, owner: bytes) -> str:
        """Theirs, or a short one when their profile isn't held (microblog's `shown_name`)."""
        mb = self._microblog()
        return mb.shown_name(owner) if mb is not None else self.host.shown(owner)

    def _lookups(self):
        from coulomb.sync import LookupCache

        if self.lookups is None:
            mb = self._microblog()
            self.lookups = mb.lookups if mb is not None else LookupCache()
        return self.lookups

    def _met(self, owner: bytes, locs: list[str]):
        """Where someone not followed lives, as an aggregator said (their pictures are fetched there)."""
        mb = self._microblog()
        if mb is not None and locs:
            mb._stranger_locs[owner] = list(locs)

    def url(self, eid: bytes, locs=()) -> str | None:
        """A picture post's page at its owner's site (None: not known where that is)."""
        owner = owner_of(eid)
        base = None
        if owner == self.me:
            base = next(iter(self.repo.authority.locations), None)
        else:
            env = self.store.envelope(owner)
            base = next(iter(env["auth"]["locations"] if env else ()), None) or next(iter(locs), None)
        if not base:
            return None
        return base.rstrip("/") + "/" + self.site + photo_path(eid)

    # --- labels (C.A.5: the microblog's labelers, whose labels apply to any item) --------------

    def _moderate(self, out: dict, eid: bytes) -> dict:
        """An item's labels from my labelers and the strongest action they call for; whether
        it can be reported (there's a labeler to tell) or labeled (I label)."""
        from coulomb.aggregate import strongest

        mb = self._microblog()
        if mb is None:
            return out
        if not out.get("mine") and mb.labelers():
            out["reportable"] = True
        if not out.get("mine") and mb.settings()["labeling"]:
            out["labelable"] = True
        labels = mb.labels(eid)
        if labels:
            out["labels"] = labels
            out["moderation"] = strongest(lb["action"] for lb in labels)
        return out

    # --- people not followed, and everyone (an aggregator's query service) -------------------

    def stranger(self, eid: bytes, locs=()) -> _Far | None:
        """A picture post not held, looked up at its author's site and verified (never kept)."""
        from coulomb.sync import LIVE, lookup
        from coulomb.transport import FetchError

        owner = owner_of(eid)
        mb = self._microblog()
        locs = list(locs) or (mb._stranger_locs.get(owner, []) if mb is not None else [])
        try:
            r = lookup(self.store, eid, self.host.reader(), locs, self._lookups())
        except (FetchError, OSError, ValueError):
            return None
        rec = r.record if r.status == LIVE and isinstance(r.record, dict) else None
        if rec is None or rec.get("type") != PHOTO or not _images(rec):
            return None
        self._met(owner, locs)
        return _Far(eid, owner, (r.entry or {}).get("c") or 0, rec, locs)

    def _query(self, op: str, args: dict, n: int, before, skip=None, keep=None) -> dict:
        """Picture posts an aggregator's query answers with, newest first: held ones as they
        are, the rest looked up (`stranger`). `keep(record)`: which to show. {"items", "older"}."""
        from coulomb.services import ServiceError, call
        from coulomb.transport import FetchError

        agg = self.host.aggregator or {}
        if not agg.get("query"):
            return {"items": [], "older": None}
        try:
            got = call(agg["net"], agg["query"], op, {**args, "n": n, **({"before": before} if before else {})})
        except (ServiceError, FetchError, OSError, ValueError):
            return {"items": [], "older": None}
        muted, out = self._muted(), []
        for item in got.get("items") or []:
            eid, owner = item.get("entity"), item.get("owner")
            if not (isinstance(eid, bytes) and isinstance(owner, bytes)) or owner_of(eid) != owner:
                continue
            if (owner != self.me and owner in muted) or (skip and skip(eid)):
                continue
            held = self.store.entity(eid)
            if held is not None and held.live and held.record:
                e = held if held.record.get("type") == PHOTO else None
            else:
                e = self.stranger(eid, [u for u in item.get("locations") or [] if isinstance(u, str)])
            if e is not None and (keep is None or keep(e.record)):
                out.append(self.summary(e, skip))
        nxt = got.get("next")
        return {"items": out, "older": nxt if isinstance(nxt, (bytes, list)) else None}

    def everyone(self, before=None, n: int = FEED_PAGE, skip=None) -> dict:
        """Picture posts across the aggregator's set, newest first (as `feed`)."""
        return self._query("timeline", {"type": PHOTO}, n, before, skip)

    def posts_of(self, iid: bytes, before=None, n: int = FEED_PAGE, skip=None) -> dict:
        """Someone's picture posts: held, if I follow them (or they're me); else through the
        aggregator."""
        if iid == self.me or iid in self.host.follows.following():
            return self.feed(before, n, iid, skip)
        return self._query("author", {"iid": iid, "type": PHOTO}, n, before, skip)

    def search(self, q: str, before=None, n: int = FEED_PAGE, skip=None) -> dict:
        """Picture posts whose captions have every word of `q`, across the aggregator's set
        (if it searches), newest first."""
        if not (self.host.aggregator or {}).get("search") or not q.strip():
            return {"items": [], "older": None}
        return self._query("search", {"q": q, "type": PHOTO}, n, before, skip)

    def tagged(self, tag: str, before=None, n: int = FEED_PAGE, skip=None, everyone: bool = False) -> dict:
        """Picture posts with a #tag, newest first: held ones (mine and the people I follow);
        `everyone`: across the aggregator's set instead."""
        tag = tag.lower().lstrip("#")
        if everyone:
            return self._query("tag", {"tag": tag}, n, before, skip, keep=lambda r: r.get("type") == PHOTO)
        rows = []
        for k, _ in self.store.range("links", *prefix_range(links_prefix("tag", tag))):
            e = self.store.entity(entity_of_key(k))
            if e is None or not e.live or not e.record or e.record.get("type") != PHOTO:
                continue
            if (skip and skip(e.id)) or (e.owner != self.me and e.owner in self._muted()):
                continue
            rows.append(((e.created or 0, e.id), e))
        rows.sort(key=lambda r: r[0], reverse=True)
        if before is not None:
            rows = [r for r in rows if r[0] < (int(before[0]), bytes(before[1]))]
        page = rows[:n]
        older = [page[-1][0][0], page[-1][0][1]] if len(rows) > n else None
        return {"items": [self.summary(e, skip) for _, e in page], "older": older}

    def tags(self, n: int = 100) -> list[dict]:
        """The #tags of the picture posts held, the most used first: [{"tag", "n"}]."""
        got: dict[str, int] = {}
        lo, hi = prefix_range(time_prefix(PHOTO))
        for k, _ in self.store.range("time", lo, hi):
            e = self.store.entity(entity_of_key(k))
            if e is not None and e.live and e.record:
                for t in _targets(e.record, "tag"):
                    if isinstance(t, str):
                        got[t] = got.get(t, 0) + 1
        return [{"tag": t, "n": c} for t, c in sorted(got.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]

    # --- mentions -----------------------------------------------------------------------------

    def handles(self) -> dict[str, set[bytes]]:
        """Who an @handle can mean (`coulomb.mentions.handles`): the microblog's table when it's
        attached (me, the people I follow, a server's own sites), else me and the people I follow."""
        mb = self._microblog()
        if mb is not None:
            return mb.handles()
        people = {iid: (locs, self.host.name(iid)) for iid, locs in self.host.follows.following().items()}
        people[self.me] = (list(self.repo.authority.locations), self.host.name(self.me))
        return core_mentions.handles(people)

    def _named(self, rec: dict, text: str, old: dict | None = None) -> dict:
        """`rec` saying which squares its text's +names mean (coulomb.square_refs; an edit keeps them)."""
        return square_refs.attach(rec, square_refs.resolve(text, lambda: square_refs.known(self.host),
                                                           square_refs.of(old)))

    def _mentions(self, text: str, keep: dict[str, bytes] | None = None) -> tuple[list[bytes], dict]:
        mb = self._microblog()
        return core_mentions.resolve(text, self.handles, keep, mb.lookup_handle if mb is not None else None)

    # --- notifications ------------------------------------------------------------------------
    #
    # The gallery's own, as the microblog's (`Microblog.notifications`) are its own: what others'
    # records do to mine. A record shows once, as the first kind it is of NOTE_RELS.

    NOTE_RELS: typing.ClassVar[tuple] = (("reply", REPLY, (COMMENT,)), ("comment", ON, (COMMENT,)),
                                         ("mention", core_mentions.REL, (PHOTO, COMMENT)), ("react", REACTS, (REACT,)))
    SEEN = "gallery.notifications_seen"  # (this device's: when they were last looked at)

    def _muted(self) -> set[bytes]:
        mb = self._microblog()
        return mb.muted() if mb is not None else set()

    def notifications(self, n: int | None = 50, before: tuple[int, bytes] | None = None,
                      muted: set | None = None) -> list[Note]:
        """Others' comments on my picture posts ("comment"), answers to my comments ("reply"),
        captions and comments that mention me ("mention") and reactions to my posts or comments
        ("react"), newest first; older than `before` ((created, entity id): where the previous
        page ended). `muted`: whose to leave out (default: the microblog's mutes)."""
        muted = self._muted() if muted is None else muted
        out, seen = [], set()
        for kind, rel, types in self.NOTE_RELS:
            for k, _ in self.store.range("links", *prefix_range(links_prefix(rel, self.me))):
                eid = entity_of_key(k)
                if eid in seen or owner_of(eid) == self.me or owner_of(eid) in muted:
                    continue
                e = self.store.entity(eid)
                if e is None or not e.live or not e.record or e.record.get("type") not in types:
                    continue
                if before is not None and (e.created or 0, eid) >= before:
                    continue
                tgt = next((t for t in _targets(e.record, rel)
                            if isinstance(t, bytes) and t[:len(self.me)] == self.me), None)
                if tgt is None:
                    continue
                seen.add(eid)
                out.append(Note(kind, e, tgt))
            if self.cp.joined():  # (and in my circles: sealed, so not in the links index)
                for t in types:
                    for tgt, s in self.cp.linking_mine(rel, t):
                        if s.id in seen or s.owner in muted:
                            continue
                        if before is not None and (s.created or 0, s.id) >= before:
                            continue
                        seen.add(s.id)
                        out.append(Note(kind, s, tgt))
        out.sort(key=lambda x: (x.entity.created or 0, x.entity.id), reverse=True)
        return out if n is None else out[:n]

    def unseen(self, muted: set | None = None) -> int:
        """How many notifications arrived since they were last looked at (`mark_seen`)."""
        seen = self.store.state(self.SEEN, 0)
        return sum(1 for x in self.notifications(None, muted=muted) if (x.entity.created or 0) > seen)

    def mark_seen(self):
        self.store.set_state(self.SEEN, self.repo.clock())

    def note(self, x: Note) -> dict:
        """What an app shows of one: {"kind", "owner", "name", "created", "id" (the record),
        "key" (a reaction's), "text" (a comment's or a caption's words), "photo": the picture
        post it's about ({"id", "caption", "cover"}, or None: not held)}."""
        rec = x.entity.record or {}
        if rec.get("type") == PHOTO:
            photo = x.entity.id
        elif rec.get("type") == COMMENT:
            photo = _first(rec, ON)
        else:  # (a reaction: to my picture post, or to my comment on one)
            t = self.entity(x.target)
            trec = (t.record if t is not None else None) or {}
            photo = x.target if trec.get("type") == PHOTO else _first(trec, ON)
        e = self.entity(photo) if photo is not None else None
        summ = self.summary(e) if e is not None and e.record and e.record.get("type") == PHOTO else None
        circle = e.circle.hex() if isinstance(e, Sealed) else None
        owner = owner_of(x.entity.id)
        return {"kind": x.kind, "owner": owner, "name": self._stranger_name(owner),
                "created": x.entity.created or 0, "id": x.entity.id,
                "key": rec.get("key") if x.kind == "react" else None,
                "text": rec.get("text") if x.kind != "react" else None,
                "at": {h: identity_text(i) for h, i in at_map(rec).items()}, "squares": square_refs.shown(rec),
                "photo": summ and {"id": photo, "caption": summ["caption"], "cover": summ["cover"], "circle": circle}}

    # --- the site ---------------------------------------------------------------------------

    def render(self) -> dict[str, bytes | None]:
        """Bring gallery/ up to date (only pages whose inputs changed)."""
        self.host.profiles.robots()
        self.engine.build()  # (its indexes: a square's pictures)
        changes = {self.site + p: v for p, v in self.engine.sync_outputs("gallery.site@1").items()}
        if self.store.config(OFF):  # (on again after `unpublish`: every page, not only what changed)
            changes = {**self.site_files(), **changes}
            self.store.set_config(OFF, None)
        self.host.write_site(self, changes)
        return changes

    def site_files(self) -> dict[str, bytes]:
        self.engine.build()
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

    @eng.rule("gallery.around@1")
    def around(ctx: Ctx, eid: bytes):
        """[newer, older]: my picture posts either side of `eid` (None at an end)."""
        e = ctx.entity(eid)
        if e is None or not e.live:
            return [None, None]
        rng = lambda m, lo, hi, owner, limit, reverse: ctx.range(m, lo, hi, owner=owner, limit=limit, reverse=reverse)
        return [_step(rng, me, time_key(e) + b"\x00", hi_all, False, n=1),
                _step(rng, me, lo_all, time_key(e), True, n=1)]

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

    def about_me(ctx: Ctx, fresh: bool) -> dict:
        """What the header shows, as the site's other pages do (microblog.views.site_me: as of
        when the page is drawn, but for `fresh`, the grid's newest page): {"name", "bio",
        "articles"}."""
        h = ctx.config(HEADER, None, lazy=not fresh)
        h = h if isinstance(h, dict) else {}
        return {"name": str(h.get("name") or ctx.get("gallery.name@1", me))[:80],
                "bio": h["bio"][:400] if isinstance(h.get("bio"), str) else None, "articles": bool(h.get("articles")),
                "top": bool(h.get("top")), "squares": bool(h.get("squares"))}

    def shell(ctx: Ctx, title: str, depth: int, body: str, fresh: bool = False) -> str:
        """A gallery page: the site's own header (as its other sections' pages: Pictures is
        the current tab; my picture from the site's style.css), and the site's stylesheet with
        the gallery's after it."""
        rel = "../" * depth  # (to the site's root)
        who = about_me(ctx, fresh)
        avatar = '<span class="avatar me av56" aria-hidden=true></span>'
        shown = ["posts", *(["articles"] if who["articles"] else []), *(["top"] if who["top"] else []), "pictures",
                 *(["squares"] if who["squares"] else []), "tags"]
        robots = ctx.config(ROBOTS, None)  # (my profile asks not to be indexed: coulomb.profiles)
        return (f'<!doctype html><html lang=en><meta charset=utf-8>'
                f'<meta name=viewport content="width=device-width,initial-scale=1">'
                f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
                + (f'<meta name=robots content="{esc(robots)}">' if robots else "")
                + f'<title>{esc(title or who["name"])} · Pictures</title><link rel=stylesheet href="{rel}style.css">'
                f'<link rel=stylesheet href="{rel}gallery/style.css"><script defer src="{rel}site.js"></script>'
                + site_header(rel, who["name"], avatar, who["bio"], shown, "pictures")
                + f"<main>{body.replace(ME_NAME, esc(who['name']))}</main></html>")  # (my name: as this page says it)

    def gtabs(depth: int, on: str) -> str:
        """The gallery's own tabs (as the app's Gallery has): all my pictures, and their #tags."""
        here = "../" * (depth - 1)  # (to gallery/)
        return ("<nav class=gtabs>" + "".join(
            f'<a href="{here}{href}"{" aria-current=page" if k == on else ""}>{label}</a>'
            for k, label, href in (("all", "All", "index.html"), ("tags", "Tags", "tags.html"))) + "</nav>")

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
        return shell(ctx, "", depth, gtabs(depth, "all") + body, depth == 1)  # (the newest page follows who the site is)

    @eng.rule("gallery.head@1", revision=1)
    def head(ctx: Ctx, _=None):
        return grid_html(ctx, ctx.get("gallery.start@1"), 1)

    @eng.rule("gallery.page@1", revision=1)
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

    @eng.rule("gallery.location@1")
    def location(ctx: Ctx, owner: bytes):
        return location_of(ctx, me, owner)

    @eng.rule("gallery.squares-shown@1")
    def squares_shown(ctx: Ctx, _=None) -> list:
        return shown_squares(ctx)

    def text_html(ctx: Ctx, rec: dict, depth: int, tags: bool) -> str:
        """A caption's or comment's words, linked as the site's posts are: a caption's #tags to the
        gallery's tag pages (as the app's are), @mentions to whose site they meant (my own: its front page), +names to squares."""
        rel = "../" * depth
        at = at_map(rec)

        def person(h: str):
            iid = at.get(h)
            return None if iid is None else rel + "index.html" if iid == me else ctx.get("gallery.location@1", iid)
        names = square_refs.of(rec)
        shown = ctx.get("gallery.squares-shown@1") if names else []
        at_href = square_refs.href(person if at else None, {k: list(v) for k, v in names.items()},
                                   lambda room, site: square_link(ctx, shown, room, site, depth))
        return render_text(rec.get("text") or "", (lambda t: f"{rel}gallery/tag/{tag_slug(t)}.html") if tags else None,
                           at_href=at_href)

    def in_square_html(ctx: Ctx, rec: dict) -> str:
        """A picture post's square: its pictures here, if the site shows it; else its feed on its owner's site."""
        rid = room_of(rec)
        room = square_room(ctx, rid) if rid is not None else None
        if room is None:
            return ""
        if rid in shown_squares(ctx):
            href = f"../sq/{object_text(rid)}.html"
        else:
            base = ctx.get("gallery.location@1", owner_of(rid))
            href = base + square_path(rid) if base else None
        name = "▢ " + esc(str(room.get("name") or ""))
        return f' · <a href="{esc(href)}">{name}</a>' if href else f" · {name}"

    @eng.rule("gallery.photo-page@1", revision=4)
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
        cs = linking(ctx, ON, eid, COMMENT)
        gone = {c.id for c in cs if (ctx.get("gallery.presented@1", c.id).get("hints") or {}).get("hidden")
                in (True, "all")}  # (those I hid, and their answers: C.AP.9)
        top, answers = _threaded([c for c in cs if c.id not in gone and _first(c.record, REPLY) not in gone])

        def comment_html(c: Entity) -> str:
            sub = "".join(comment_html(r) for r in answers.get(c.id, []))
            return (f"<div class=comment id=c{object_text(c.id)[-12:]}><span class=who>"
                    f"{ME_NAME if c.owner == me else esc(ctx.get('gallery.name@1', c.owner))}</span> {when(c.created)}"
                    f"{text_html(ctx, c.record, 2, False)}{reactions_html(ctx, c.id)}"
                    + (f"<div class=replies>{sub}</div>" if sub else "") + "</div>")

        comments = "".join(comment_html(c) for c in top)
        newer, older = ctx.get("gallery.around@1", eid)
        step = ('<nav class=step aria-label="Pictures"><span>'
                + (f'<a rel=prev href="{esc(rel + "gallery/" + photo_path(newer))}">← newer</a>' if newer else "")
                + "</span><span>"
                + (f'<a rel=next href="{esc(rel + "gallery/" + photo_path(older))}">older →</a>' if older else "")
                + "</span></nav>")
        body = (f"{step}<article class=photo>{''.join(figs)}"
                + (f"<div class=caption>{text_html(ctx, rec, 2, True)}</div>" if cap.strip() else "")
                + f"<p>{when(e.created if e else 0)}{in_square_html(ctx, rec)}</p>{reactions_html(ctx, eid)}"
                + (f"<section class=comments><h2>Comments</h2>{comments}</section>" if comments else "")
                + "</article>")
        return shell(ctx, cap.strip().split("\n", 1)[0][:80], 2, body)

    @eng.rule("gallery.static@1", revision=2)
    def static(ctx: Ctx, name: str):
        return {"style.css": CSS}[name]

    # --- a #tag's picture posts (as the app's /app/gallery/tag/<tag>, of mine): gallery/tag/<slug>.html,
    # its newest; older pages at gallery/tag/<slug>/<name>.html, cut where the site's tag index
    # marks its pages (the microblog's #tag pages' marks: posts count toward them, so a range
    # with no picture post is no page) ---------------------------------------------------------

    @eng.rule("gallery.tags@1")
    def tags(ctx: Ctx, _=None):
        """{tag: n} of my picture posts' #tags."""
        out: dict[str, int] = {}
        for eid in ctx.get("gallery.photos@1"):
            for t in _targets(live(ctx, eid, PHOTO) or {}, "tag"):
                if isinstance(t, str):
                    out[t] = out.get(t, 0) + 1
        return dict(sorted(out.items()))

    def tagged(ctx: Ctx, t: str, lo: bytes, hi: bytes | None, limit=None) -> list[bytes]:
        pre = links_prefix("tag", t)
        rows = ctx.range("links", pre + lo, pre + hi if hi is not None else prefix_range(pre)[1], owner=me)
        out = []
        for k, _ in rows:
            eid = entity_of_key(k)
            if live(ctx, eid, PHOTO) is not None:
                out.append(eid)
                if limit is not None and len(out) >= limit:
                    break
        return out

    @eng.rule("gallery.tag-pages@1")
    def tag_pages(ctx: Ctx, t: str):
        """[[lo, hi]] of a tag's pages that hold picture posts of mine, oldest first (hi None: the newest)."""
        pre = links_prefix("tag", t)
        starts = [k[len(pre):] for k, _ in ctx.range("links", *prefix_range(pre), owner=me, marks=marks)]
        if not starts or starts[0] != b"":
            starts.insert(0, b"")
        spans = [[lo, starts[i + 1] if i + 1 < len(starts) else None] for i, lo in enumerate(starts)]
        return [sp for sp in spans if tagged(ctx, t, sp[0], sp[1], 1)]

    def tag_file(t: str, spans: list, i: int) -> str:
        return f"tag/{tag_slug(t)}.html" if i == len(spans) - 1 else f"tag/{tag_slug(t)}/{page_name(spans[i][0])}.html"

    @eng.rule("gallery.tag-page@1")
    def tag_page(ctx: Ctx, key):
        t, lo = key
        spans = ctx.get("gallery.tag-pages@1", t)
        i = next((j for j, sp in enumerate(spans) if sp[0] == lo), None)
        head = i is None or i == len(spans) - 1
        depth = 2 if head else 3
        rel, here = "../" * depth, "../" * (depth - 1)  # (to the site's root; to gallery/)
        if i is None:
            return shell(ctx, "#" + t, depth, gtabs(depth, "tags") + f"<h2>#{esc(t)}</h2><p class=gone>No pictures "
                         "with this tag.</p>")
        eids = list(reversed(tagged(ctx, t, *spans[i])))
        tiles = "".join(tile_html(x, rel) for eid in eids for x in ctx.get("gallery.tile@1", eid))
        newer = f'<a rel=prev href="{esc(here + tag_file(t, spans, i + 1))}">← newer</a>' if not head else ""
        older = f'<a rel=next href="{esc(here + tag_file(t, spans, i - 1))}">older →</a>' if i > 0 else ""
        return shell(ctx, "#" + t, depth, gtabs(depth, "tags") + f"<h2>#{esc(t)}</h2><div class=grid>{tiles}</div>"
                     f"<nav class=pager><span>{newer}</span><span>{older}</span></nav>")

    @eng.rule("gallery.tag-files@1")
    def tag_files(ctx: Ctx, t: str):
        spans = ctx.get("gallery.tag-pages@1", t)
        return {"files": {tag_file(t, spans, i): ["gallery.tag-page@1", [t, sp[0]]] for i, sp in enumerate(spans)}}

    @eng.rule("gallery.tags-page@1")
    def tags_page(ctx: Ctx, _=None):
        items = "".join(f'<li><a href="tag/{tag_slug(t)}.html">#{esc(t)}</a> ({n})</li>'
                        for t, n in ctx.get("gallery.tags@1").items())
        return shell(ctx, "Tags", 1, gtabs(1, "tags") + (f"<ul class=tags>{items}</ul>" if items else
                                                         "<p class=gone>No tags yet.</p>"))

    # --- a square's pictures (design C.SQ), for each square the site shows: gallery/sq/<room>.html,
    # its newest picture posts, everyone's in it the account holds, less what its team left out.
    # Others' pictures show where the browser may load them (the site's own origin: one server's
    # sites, one bucket); elsewhere, a tile with its caption, linked to it on their site -----------

    @eng.index("gallery.sq", Entities("links", links_prefix("room")))
    def in_square(ctx: Ctx, eid: bytes):
        rec = live(ctx, eid, PHOTO)
        rid = room_of(rec) if rec is not None else None
        e = ctx.entity(eid)
        return [((rid, e.created or 0, eid), {"id": eid, "created": e.created or 0})] if rid is not None else []

    def origin(url: str | None) -> str | None:
        p = urllib.parse.urlsplit(url or "")
        return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else None

    @eng.rule("gallery.sq-months@1")
    def sq_months(ctx: Ctx, rid: bytes):
        return index_months(ctx, "gallery.sq", rid)

    @eng.rule("gallery.sq-parts@1")
    def sq_parts(ctx: Ctx, key):
        return month_parts(ctx, "gallery.sq", key[0], key[1], SQ_PICTURES)

    def sq_path(rid: bytes, month: str | None = None, part: int = 0) -> str:
        return "sq/" + square_path(rid, month, part)[3:]  # (gallery/sq/...: as the square's own pages)

    @eng.rule("gallery.sq-page@1", revision=1)
    def sq_page(ctx: Ctx, key):
        """A square's picture posts on a site that shows it: its newest (key room, or [room, None]),
        or a month's ([room, "YYYY-MM"(, part)]: in parts of SQ_PICTURES, as its feed's pages)."""
        rid, month, part = (key, None, 0) if isinstance(key, bytes) else (key[0], key[1], key[2] if len(key) > 2 else 0)
        room = square_room(ctx, rid) or {}
        st = square_standing(lambda lo, hi: [k for k, _ in ctx.range("time", lo, hi)], ctx.entity, rid)
        gone, banned = set(st["hidden"]), set(st["banned"])
        cuts, parts = [], ""
        rel = "../../" if month is None else "../../../"
        if month is None:
            after, before = None, None
        else:
            cuts = ctx.get("gallery.sq-parts@1", [rid, month])
            after, before = month_range(month, cuts, part)
            parts = parts_nav(month, cuts, part, lambda i: rel + "gallery/" + sq_path(rid, month, i))
        eids = []
        while len(eids) < SQ_PICTURES:
            got = ctx.scan("gallery.sq", (rid,), after=after, before=before, reverse=True, limit=2 * SQ_PICTURES)
            eids += [v["id"] for _, v in got if v["id"] not in gone and owner_of(v["id"]) not in banned]
            if len(got) < 2 * SQ_PICTURES:
                break
            before = got[-1][0]
        here = ctx.config("microblog.base_url")
        tiles = []
        for eid in eids[:SQ_PICTURES]:
            if owner_of(eid) == me:
                tiles += [tile_html(t, rel) for t in ctx.get("gallery.tile@1", eid)]
                continue
            rec, base = live(ctx, eid, PHOTO), ctx.get("gallery.location@1", owner_of(eid))
            if rec is None or not base:
                continue
            cap = (rec.get("text") if isinstance(rec.get("text"), str) else "").strip().split("\n", 1)[0][:80]
            imgs = _images(rec)
            img = (f'<img class="g-fit-square g-focus-c-c" src="{esc(base + layout.obj(imgs[0]["id"]))}" '
                   f'alt="{esc(imgs[0]["alt"])}" loading=lazy>' if imgs and origin(base) == origin(here) else "")
            tiles.append(f'<a class="tile g-span-1x1{"" if img else " g-text"}" href="{esc(base + "gallery/" + photo_path(eid))}">'
                         f'{img}<span class=t>{esc(cap) or "…"}</span></a>')
        name = str(room.get("name") or "")
        months = ctx.get("gallery.sq-months@1", rid)
        nav = " · ".join(f'<a href="{esc(rel + "gallery/" + sq_path(rid, m))}"'
                         f'{" aria-current=page" if m == month else ""}>{esc(m)}</a>' for m in months)
        head = (f'<h2>▢ <a href="{rel}{esc(square_path(rid))}">{esc(name)}</a>'
                + (f" · {esc(month)}" if month else "") + "</h2>")
        body = f"<div class=grid>{''.join(tiles)}</div>" if tiles else "<p class=gone>No pictures here yet.</p>"
        foot = f"<nav class=square-months>{nav}</nav>" if len(months) > 1 or month else ""
        return shell(ctx, "▢ " + name + (f" · {month}" if month else ""), 2 if month is None else 3,
                     head + parts + body + parts + foot)

    @eng.rule("gallery.sq-files@1")
    def sq_files(ctx: Ctx, rid: bytes):
        files = {sq_path(rid): ["gallery.sq-page@1", [rid, None]]}
        for m in ctx.get("gallery.sq-months@1", rid):
            files[sq_path(rid, m)] = ["gallery.sq-page@1", [rid, m]]
            for i in range(1, len(ctx.get("gallery.sq-parts@1", [rid, m])) + 1):
                files[sq_path(rid, m, i)] = ["gallery.sq-page@1", [rid, m, i]]
        return {"files": files}

    @eng.rule("gallery.site@1")
    def site(ctx: Ctx, _=None):
        files = {"index.html": ["gallery.head@1", None], "style.css": ["gallery.static@1", "style.css"],
                 "tags.html": ["gallery.tags-page@1", None]}
        for s in ctx.get("gallery.pages@1"):
            files[f"page/{page_name(s)}.html"] = ["gallery.page@1", s]
        for eid in ctx.get("gallery.photos@1"):
            files[photo_path(eid)] = ["gallery.photo-page@1", eid]
        subs = [["gallery.tag-files@1", t] for t in ctx.get("gallery.tags@1")]
        subs += [["gallery.sq-files@1", rid] for rid in shown_squares(ctx)]  # (the squares the site shows)
        return {"files": files, "subs": subs}

    # (older memos recompute once: picture pages gained ← → to their neighbors, and the
    # stylesheet keeps the site's header as wide as its other sections')
    for rule in ("gallery.photo-page@1", "gallery.static@1"):
        eng.upgrade(rule)
    return eng


__all__ = ["GALLERY", "Gallery", "attach", "photo_path"]
