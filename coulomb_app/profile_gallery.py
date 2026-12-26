"""The profile's gallery part (`gallery`), when the identity's app has one: picture posts,
comments and reactions, and the views of the Gallery tab, as the UI calls them (`@api`).
Mixed into `profile.Profile`. Ids come and go as text (an object's "c1o…", an identity's
"c1i…"), as the microblog's do."""

from __future__ import annotations

from coulomb.ids import identity_text, object_text, owner_of

from .api import IdentityId, ObjectId, api
from .profile_common import _unb64


class GalleryOff(ValueError):
    """This identity's app has no gallery (it's turned off)."""


def _texts(v):
    """A gallery view with its ids as text."""
    if isinstance(v, list):
        return [_texts(x) for x in v]
    if not isinstance(v, dict):
        return v
    out = {}
    for k, x in v.items():
        if k == "owner" and isinstance(x, bytes):
            out[k] = identity_text(x)
        elif k == "id" and isinstance(x, bytes):
            out[k] = object_text(x)
        elif k == "older" and x is not None:
            out[k] = cursor_text(x)
        else:
            out[k] = _texts(x)
    return out


def cursor_text(x) -> str:
    """A page's cursor as text: a key's hex, or a list's elements (an aggregator's) as "l" and
    each element ("i" and a number, "b" and hex) joined with "-"."""
    if isinstance(x, bytes):
        return x.hex()
    if isinstance(x, list) and all(isinstance(v, (int, bytes)) and not isinstance(v, bool) for v in x):
        return "l" + "-".join(f"i{v}" if isinstance(v, int) else "b" + v.hex() for v in x)
    raise ValueError("not a page cursor")


def parse_cursor(t: str | None):
    """`cursor_text`'s, back (None: the first page). ValueError: not one."""
    if not t:
        return None
    if not t.startswith("l"):
        return bytes.fromhex(t)
    out = []
    for v in t[1:].split("-"):
        if v[:1] == "i" and v[1:].isdigit():
            out.append(int(v[1:]))
        elif v[:1] == "b":
            out.append(bytes.fromhex(v[1:]))
        else:
            raise ValueError("not a page cursor")
    return out


def _n(n) -> int:
    return max(1, min(int(n), 100))


class GalleryAPI:
    @property
    def gallery(self):
        """The identity's gallery part, or GalleryOff."""
        from gallery import Gallery

        g = self.app.host.part(Gallery)
        if g is None:
            raise GalleryOff("the gallery is turned off")
        return g

    def gallery_on(self) -> bool:
        from gallery import Gallery

        return self.app.host.part(Gallery) is not None

    def _gallery_skip(self):
        muted, hidden = self.app.muted(), self.hidden
        me = self.app.me
        mine = {t for t in self.app.hidden_marks() if isinstance(t, bytes)}  # (what I hid: C.AP.9)
        return lambda eid: (owner_of(eid) != me and (owner_of(eid) in muted or eid in mine)) \
            or bool(hidden and hidden(eid))

    @api(needs="settings")
    def photo_hide_comment(self, eid: ObjectId, on: bool = True, public: bool = True):
        """Hide someone's comment on my picture post (it stays theirs): my gallery pages and app
        leave it out (public, a presentation record), or (`public` false) my app only."""
        self.gallery.hide_comment(eid, bool(on), bool(public))

    @api(needs="post")
    def photo_post(self, caption: str, images: list[dict], hints: dict | None = None,
                   circle: str | None = None, square: ObjectId | None = None) -> str:
        """A picture post in the gallery: images [{"data": base64, "alt", "look": {"fit",
        "focus", "role"}}] (1 to 10), checked and stripped of metadata; a caption (its @handles
        and #tags linked); hints: how it looks in the grid (`gallery.span`, `gallery.stack`,
        `feature`). `circle`: sealed to that circle (its id), not published; `square`: in that
        square (one I'm in), published."""
        return object_text(self.gallery.post(caption, [(_unb64(i.get("data")), "", i.get("alt") or "",
                                                        *([i["look"]] if i.get("look") else []))
                                                       for i in images or ()], hints or None,
                                             circle=bytes.fromhex(circle) if circle else None, square=square))

    @api(needs="post")
    def photo_edit(self, eid: ObjectId, caption: str | None = None, hints: dict | None = None,
                   images: list[dict] | None = None) -> str:
        """A picture post's caption, hints or pictures' looks (None: unchanged)."""
        return object_text(self.gallery.edit(eid, caption, hints, images))

    @api(needs="post")
    def photo_comment(self, on: ObjectId, text: str, reply_to: ObjectId | None = None) -> str:
        """A comment on a picture post (`reply_to`: an answer to one of its comments)."""
        return object_text(self.gallery.comment(on, text, reply_to))

    @api(needs="post")
    def photo_edit_comment(self, eid: ObjectId, text: str) -> str:
        """A comment of mine, with new words."""
        return object_text(self.gallery.edit_comment(eid, text))

    @api(needs="post")
    def photo_react(self, eid: ObjectId, key: str, on: bool = True):
        """React to a picture post or a comment on one (on=False: take it back)."""
        self.gallery.react(eid, key, on)

    @api(needs="post")
    def photo_delete(self, eid: ObjectId):
        """Delete a picture post or a comment of mine."""
        self.gallery.delete(eid)

    @api(read_only=True, needs="read-private")
    def photos(self, before: str | None = None, owner: IdentityId | None = None, n: int = 30,
               circle: str | None = None, square: ObjectId | None = None) -> dict:
        """Picture posts, newest first: mine, those of the people I follow and those in my
        circles (`owner`: one person's, through the aggregator if I don't follow them; `circle`:
        one circle's; `square`: one square's, everyone's in it held, less what its team left out).
        {"items": [{"id", "owner", "name", "created", "caption", "cover": {"id",
        "alt", "w", "h", "fit", "focus"[, "sealed"]}, "count", "span", "comments", "reactions",
        "mine", "at", "tags", "edited", "stranger", "url"[, "circle": {"id", "name"}, "square": {"id",
        "name", "team", "hidden", "joined"}, "labels",
        "moderation", "reportable", "labelable"]}], "older": what to pass as `before` for the
        next page, or None}."""
        g, b, n, skip = self.gallery, parse_cursor(before), _n(n), self._gallery_skip()
        if circle:
            return _texts(g.feed(b, n, None, skip, circle=bytes.fromhex(circle)))
        if square is not None:
            return _texts(g.feed(b, n, None, skip, square=square))
        if owner is not None:
            return _texts(g.posts_of(owner, b, n, skip))
        return _texts(g.feed(b, n, None, skip))

    @api(read_only=True, needs="read")
    def photo_everyone(self, before: str | None = None, n: int = 30) -> dict:
        """Picture posts across the aggregator's set, newest first (as `photos`; none without
        an aggregator)."""
        return _texts(self.gallery.everyone(parse_cursor(before), _n(n), self._gallery_skip()))

    @api(read_only=True, needs="read")
    def photo_search(self, q: str, before: str | None = None, n: int = 30) -> dict:
        """Picture posts whose captions have every word of `q`, across the aggregator's set (if
        it searches), newest first (as `photos`)."""
        return _texts(self.gallery.search(str(q)[:200], parse_cursor(before), _n(n), self._gallery_skip()))

    @api(read_only=True, needs="read-private")
    def photo_tagged(self, tag: str, before: str | None = None, n: int = 30, everyone: bool = False) -> dict:
        """Picture posts with a #tag, newest first: mine, the people I follow's and my circles'
        (`everyone`: across the aggregator's set instead)."""
        return _texts(self.gallery.tagged(str(tag)[:100], parse_cursor(before), _n(n), self._gallery_skip(),
                                          bool(everyone)))

    @api(read_only=True, needs="read-private")
    def photo_tags(self, n: int = 100) -> list[dict]:
        """The #tags of the picture posts held, the most used first: [{"tag", "n"}]."""
        return self.gallery.tags(max(1, min(int(n), 500)))

    @api(read_only=True, needs="read-private")
    def photo_circles(self) -> list[dict]:
        """The circles I'm in (each can hold picture posts): [{"id", "name"}]."""
        return [{"id": c["cid"].hex(), "name": c["name"]} for c in self.gallery.cp.joined()]

    @api(read_only=True, needs="read-private")
    def photo_media(self, oid: ObjectId, fetch: bool = False) -> str | None:
        """A picture of a picture post, base64: a circle's, opened; else as `blob`."""
        import base64

        data = self.gallery.cp.blob(oid, fetch)
        if data is not None:
            return base64.b64encode(data).decode()
        return self.blob(object_text(oid), fetch)

    @api(read_only=True, needs="read")
    def photo_person(self, identity: IdentityId) -> dict:
        """Someone, as the gallery shows them: {"identity", "name", "bio", "avatar", "me",
        "followed", "muted", "location"}."""
        app = self.app
        prof = self.profile_of(identity_text(identity))
        me = identity == app.me
        f = None if me else self.followed(identity_text(identity))
        return {**prof, "name": app.stranger_name(identity) if f is None and not me else (prof["name"] or app.name(identity)),
                "me": me, "followed": f is not None, "muted": bool(f and f.get("muted")) or identity in app.muted(),
                "location": (f or {}).get("location")}

    @api(read_only=True, needs="read")
    def photo_look(self) -> dict:
        """My site's defaults for my picture posts (those that set none): {"gallery.span",
        "gallery.stack"}, and the choices: {"spans"}."""
        from gallery.part import SPANS

        d = self.app.settings()["look"]["defaults"]
        return {"gallery.span": d.get("gallery.span"), "gallery.stack": d.get("gallery.stack"),
                "gallery.fit": d.get("gallery.fit"), "spans": list(SPANS)}

    @api(needs="settings")
    def set_photo_look(self, span: str | None = None, stack: bool | None = None, fit: str | None = None) -> dict:
        """My picture posts' defaults (None: as each post's shape suggests; stacked; cropped
        square in the grid)."""
        from gallery.part import SPANS
        from microblog.look import FITS

        if span is not None and span not in SPANS:
            raise ValueError(f"a tile is one of {', '.join(SPANS)}")
        if fit is not None and fit not in FITS:
            raise ValueError(f"fit: one of {', '.join(FITS)}")
        d = {k: v for k, v in self.app.settings()["look"]["defaults"].items()
             if k not in ("gallery.span", "gallery.stack", "gallery.fit")}
        if span is not None:
            d["gallery.span"] = span
        if stack is not None:
            d["gallery.stack"] = bool(stack)
        if fit is not None:
            d["gallery.fit"] = fit
        self.app.set_look(d)
        return self.photo_look()

    @api(read_only=True, needs="read")
    def photo(self, eid: ObjectId) -> dict | None:
        """One picture post: its summary (as `photos`), "images" (every picture), "hints",
        and "thread": its comments, oldest first, each with "replies". None: not held."""
        skip = self._gallery_skip()
        if skip(eid) and owner_of(eid) != self.app.me:
            return None
        out = self.gallery.photo(eid, skip, more=True)
        if out is not None and owner_of(eid) == self.app.me:  # (what I hid of its comments: to unhide)
            from gallery.schema import COMMENT, ON

            marks = self.app.hidden_marks()
            out["hidden"] = [{"id": c.id, "name": self.app.name(c.owner), "text": c.record.get("text") or "",
                              "public": marks[c.id]["public"]}
                             for c in self.gallery._linking(ON, eid, COMMENT) if c.id in marks]
        return _texts(out)

    @api(read_only=True, needs="read")
    def photo_around(self, eid: ObjectId) -> dict:
        """The same person's picture posts either side of one (its page's ← →): {"newer",
        "older"}, their ids, or None at either end."""
        newer, older = self.gallery.around(eid, self._gallery_skip())
        return {"newer": object_text(newer) if newer else None, "older": object_text(older) if older else None}

    @api(read_only=True, needs="read-private")
    def photo_notifications(self, before: str | None = None, n: int = 50) -> dict:
        """The gallery's notifications, newest first: others' comments on my picture posts
        ("comment"), answers to my comments ("reply"), captions and comments that mention me
        ("mention"), reactions to my posts and comments ("react"). {"notes": [{"kind", "owner",
        "name", "created", "id", "key", "text", "at", "photo": {"id", "caption", "cover"} or
        None}], "older": what to pass as `before` for the next page, or None}. The first page
        marks them seen (`photo_unseen`)."""
        g = self.gallery
        at = None
        if before:
            c, _, eid = str(before).partition("-")
            at = (int(c), bytes.fromhex(eid))
        n = max(1, min(int(n), 100))
        hidden = self.hidden
        got = [x for x in g.notifications(None, at, self.app.muted())
               if not (hidden and hidden(x.entity.id))]
        out = {"notes": [_texts(g.note(x)) for x in got[:n]], "older": None}
        if len(got) > n:
            last = got[n - 1].entity
            out["older"] = f"{last.created or 0}-{last.id.hex()}"
        if at is None:
            g.mark_seen()
        return out

    @api(read_only=True, needs="read")
    def photo_unseen(self) -> int:
        """The gallery's notifications that arrived since they were last looked at (0: the
        gallery is off)."""
        if not self.gallery_on():
            return 0
        return self.gallery.unseen(self.app.muted())
