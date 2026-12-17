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
        elif k in ("id", "older") and isinstance(x, bytes):
            out[k] = object_text(x) if k == "id" else x.hex()
        else:
            out[k] = _texts(x)
    return out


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
        return lambda eid: (owner_of(eid) != me and owner_of(eid) in muted) or bool(hidden and hidden(eid))

    @api(needs="post")
    def photo_post(self, caption: str, images: list[dict], hints: dict | None = None) -> str:
        """A picture post in the gallery: images [{"data": base64, "alt", "look": {"fit",
        "focus", "role"}}] (1 to 10), checked and stripped of metadata; a caption; hints: how
        it looks in the grid (`gallery.span`, `gallery.stack`, `feature`)."""
        return object_text(self.gallery.post(caption, [(_unb64(i.get("data")), "", i.get("alt") or "",
                                                        *([i["look"]] if i.get("look") else []))
                                                       for i in images or ()], hints or None))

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
    def photo_react(self, eid: ObjectId, key: str, on: bool = True):
        """React to a picture post or a comment on one (on=False: take it back)."""
        self.gallery.react(eid, key, on)

    @api(needs="post")
    def photo_delete(self, eid: ObjectId):
        """Delete a picture post or a comment of mine."""
        self.gallery.delete(eid)

    @api(read_only=True, needs="read")
    def photos(self, before: str | None = None, owner: IdentityId | None = None, n: int = 30) -> dict:
        """Picture posts, newest first: mine and those of the people I follow (`owner`: one
        person's). {"items": [{"id", "owner", "name", "created", "caption", "cover": {"id",
        "alt", "w", "h", "fit", "focus"}, "count", "span", "comments", "reactions", "mine"}],
        "older": what to pass as `before` for the next page, or None}."""
        b = bytes.fromhex(before) if before else None
        return _texts(self.gallery.feed(b, max(1, min(int(n), 100)), owner, self._gallery_skip()))

    @api(read_only=True, needs="read")
    def photo(self, eid: ObjectId) -> dict | None:
        """One picture post: its summary (as `photos`), "images" (every picture), "hints",
        and "thread": its comments, oldest first, each with "replies". None: not held."""
        skip = self._gallery_skip()
        if skip(eid) and owner_of(eid) != self.app.me:
            return None
        return _texts(self.gallery.photo(eid, skip))
