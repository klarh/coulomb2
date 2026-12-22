"""Profiles: what an identity is called and how it looks, the core's (design C.X.9).

One profile per identity (`coulomb.profile@1`: {"name", ?"bio", ?"avatar":
blob id, ?"index": false}), a public record edited in place, read by every part: the
microblog's site and cards, chat's lists and members, the app's header.
The picture is a blob of the identity's own, published with everything
else; it's checked and stripped of metadata like any upload (`media`).

As a part of the app (`coulomb.app.App`) it's a reader: of anyone read,
for any reason, it reads the profile (`of`), and it says what people are
called (`name`). Someone's picture is fetched when it's first shown
(`picture`), not by sync.

"index": false asks to be left out of what's public beyond one's own site: the site's
pages ask search engines not to index them (ROBOTS: the parts' page shells), and a
server's pages for those not signed in leave them out of their lists (coulomb_app.web_public).
"""

from __future__ import annotations

from . import media
from .codec import decode
from .ids import entity_of_key, prefix_range
from .index import time_prefix
from .sync import Selection, fetch_object_any

PROFILE = "coulomb.profile@1"
NAME_MAX = 64  # characters
BIO_MAX = 500
PICTURE_MAX = 1024 * 1024  # bytes (shown small, fetched by every follower: the page scales it down first)
ROBOTS = "coulomb.robots"  # (config: "noindex" while my profile says "index": false; the site's pages say so)


def record(name: str, bio: str | None = None, avatar: bytes | None = None, index: bool = True) -> dict:
    rec = {"type": PROFILE, "name": name}
    if bio:
        rec["bio"] = bio
    if avatar is not None:
        rec["avatar"] = avatar
    if not index:
        rec["index"] = False
    return rec


def indexed(rec: dict | None) -> bool:
    """Whether a profile record lets others list and index its identity (the default)."""
    return not (isinstance(rec, dict) and rec.get("index") is False)


class Profiles:
    def __init__(self, app):
        self.app = app
        self.repo = app.repo
        self.store = app.store
        self.me = app.me

    def entity(self, iid: bytes | None = None):
        """The live profile entity of `iid` (default: mine) that's held, or None."""
        rows = self.store.range("time", *prefix_range(time_prefix(PROFILE)), owner=iid or self.me)
        for k, _ in reversed(rows):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and isinstance(e.record, dict) and e.type == PROFILE:
                return e
        return None

    def get(self, iid: bytes | None = None) -> dict:
        """{"name" (None if unknown), "bio", "picture" (a blob id that's held
        or can be fetched from where they're read, else None)}."""
        iid = iid or self.me
        e = self.entity(iid)
        r = e.record if e else {}
        name = r.get("name")
        bio = r.get("bio")
        return {"name": name if isinstance(name, str) and name.strip() else None,
                "bio": bio if isinstance(bio, str) else "", "picture": self._picture_id(iid, r),
                "index": indexed(r)}

    def _picture_id(self, iid: bytes, r: dict) -> bytes | None:
        av = r.get("avatar")
        if not isinstance(av, bytes):
            return None
        if iid == self.me or self.store.holds_object(av) or self._locations(iid):
            return av
        return None

    def _locations(self, iid: bytes) -> list[str]:
        """Where `iid` is read (their subscription), if they are."""
        row = self.store.q1("SELECT body FROM subs WHERE id=?", iid)
        return list(decode(row[0])["locations"]) if row else []

    def name(self, iid: bytes) -> str | None:
        return self.get(iid)["name"]

    def picture(self, iid: bytes) -> bytes | None:
        """Their picture's bytes: held, else fetched (from where they're read) and kept."""
        oid = self.get(iid)["picture"]
        if oid is None:
            return None
        data = self.store.get_object(oid)
        if data is None:
            bases = self._locations(iid)
            data = fetch_object_any(self.app.reader(), bases, oid, "blob", PICTURE_MAX) if bases else None
            if data is None or media.sniff(data) is None:
                return None
            self.store.put_object(oid, "blob", data)
        return data

    # --- changing mine ------------------------------------------------------------------------

    def set(self, name: str | None = None, bio: str | None = None, picture: bytes | None = None,
            remove_picture: bool = False, index: bool | None = None) -> bytes:
        """Create or edit (in place: one stable entity) my profile. Fields
        left as None keep their values. The picture's type comes from its bytes.
        `index`: whether others may list and index me (see the module's doc)."""
        cur = self.entity()
        old = cur.record if cur else {}
        if name is not None:
            name = name.strip()
            if not name:
                raise ValueError("a name can't be empty")
            if len(name) > NAME_MAX:
                raise ValueError(f"a name can be at most {NAME_MAX} characters")
        if bio is not None:
            bio = bio.strip()
            if len(bio) > BIO_MAX:
                raise ValueError(f"a bio can be at most {BIO_MAX} characters")
        if picture is not None:
            if len(picture) > PICTURE_MAX:
                raise media.MediaError(f"a profile picture can be at most {PICTURE_MAX // 1024} kB")
            av = self.repo.put_blob(media.clean(picture)[0])
        else:
            av = None if remove_picture else old.get("avatar")
        rec = record(name if name is not None else old.get("name", "anonymous"),
                     bio if bio is not None else old.get("bio"), av if isinstance(av, bytes) else None,
                     indexed(old) if index is None else bool(index))
        if cur is None:
            return self.repo.create(rec)
        self.repo.edit(cur.id, rec)
        return cur.id

    def robots(self):
        """My site's pages' robots (ROBOTS), as my profile says now (the parts call it as they
        render: another device may have changed it)."""
        e = self.entity()
        want = None if indexed(e.record if e is not None else None) else "noindex"
        if self.store.config(ROBOTS) != want:
            self.store.set_config(ROBOTS, want)

    # --- as a reader (`coulomb.reading`) ------------------------------------------------------

    @staticmethod
    def wants() -> dict:
        return {}

    @staticmethod
    def of(iid: bytes) -> list[Selection]:
        """Of anyone read: their profile."""
        return [Selection("time", time_prefix(PROFILE))]

    def upkeep(self):
        pass
