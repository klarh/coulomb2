"""The profile's microblog part (`microblog`): posting, the site's views,
labels, drafts, as the UI calls them (`@api`). Mixed into `profile.Profile`."""

from __future__ import annotations

import base64

from coulomb.ids import identity_text, object_text

from .api import HexBytes, IdentityId, ObjectId, api
from .models import Post
from .profile_common import (
    _cid,
    _subject,
    _subject_text,
    _unb64,
    _unhidden,
    normalize_location,
)


class MicroblogAPI:
    @api
    def post(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
             images: list[dict] = (), circle: str | None = None) -> str:
        """Commit a post on this device (instant, offline-safe); `flush`
        publishes it. images: [{"data": base64, "alt"}] -- checked and
        stripped of metadata, stored in this identity's repo (published to
        its own destinations like everything else)."""
        imgs = [(_unb64(i.get("data")), "", i.get("alt") or "") for i in images]
        return object_text(self.app.post(text, reply_to,
                                         quote, imgs,
                                         circle=_cid(circle) if circle else None))

    @api(read_only=True)
    def view(self, route: list) -> dict:
        v = self.app.view(list(route))
        return _unhidden(v, self.hidden) if self.hidden is not None else v

    @api(read_only=True)
    def unseen(self) -> int:
        """Notifications that arrived since they were last looked at."""
        return self.app.unseen()

    @api(read_only=True)
    def blob(self, oid: ObjectId, fetch: bool = False) -> str | None:
        """An image this device holds, base64 (ours, or a followed account's).
        `fetch`: if it isn't held, from its owner's site."""
        from coulomb.media import IMAGE_MAX

        data = self.app.blob(oid, fetch)
        if data is None or len(data) > IMAGE_MAX:  # someone else's oversized blob isn't shown
            return None
        return base64.b64encode(data).decode()

    @api
    def like(self, eid: ObjectId, on: bool = True):
        (self.app.like if on else self.app.unlike)(eid)

    @api
    def repost(self, eid: ObjectId, on: bool = True):
        (self.app.repost if on else self.app.unrepost)(eid)

    @api
    def delete(self, eid: ObjectId):
        self.app.delete(eid)

    @api
    def edit_post(self, eid: ObjectId, text: str):
        self.app.edit_post(eid, text)

    @api
    def react(self, eid: ObjectId, key: str, on: bool = True):
        """React to a post with an emoji (public, like a like)."""
        self.app.react(eid, key, bool(on))

    @api(read_only=True)
    def about(self) -> dict:
        """This identity's profile (name, bio, avatar)."""
        return self.app._profile_view()

    @api
    def set_profile(self, name: str | None = None, bio: str | None = None, avatar: str | None = None,
                    remove_avatar: bool = False) -> dict:
        """avatar: base64 image data (checked and stripped like any upload)."""
        self.app.set_profile(name.strip() if name is not None else None, bio,
                             _unb64(avatar) if avatar else None, remove_avatar=remove_avatar)
        if name is not None:
            self._save(name=name.strip())
        return self.about()

    @api
    def set_syndication(self, websub: str = "", webmention: str = "", bridgy: bool = False,
                        mentions: bool = False):
        """Open-web pieces (all off by default): a WebSub hub, a webmention
        receiver, Bridgy Fed, and sending webmentions to linked pages."""
        self.app.set_syndication(websub or None, webmention or None, bool(bridgy), bool(mentions))
        return self.preferences()

    @api
    def save_draft(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
                   draft: HexBytes | None = None) -> str:
        """Keep an unpublished post in the personal box (all your devices)."""
        d = self.app.save_draft(text, reply_to,
                                quote, draft)
        return d.hex()

    @api(read_only=True)
    def drafts(self) -> list[dict]:
        return [{"id": d.hex(), "text": r.get("text", ""),
                 "reply_to": object_text(r["reply_to"]) if isinstance(r.get("reply_to"), bytes) else None,
                 "quote": object_text(r["quote"]) if isinstance(r.get("quote"), bytes) else None}
                for d, r in self.app.drafts()]

    @api
    def delete_draft(self, draft: HexBytes):
        self.app.delete_draft(draft)

    @api
    def labelers(self) -> list[dict]:
        """[{"identity", "name", "location", "actions"}]: whose labels I apply."""
        app = self.app
        return [{"identity": identity_text(i), "name": app.name(i), "location": (v["locations"] or [""])[0],
                 "actions": v["actions"]} for i, v in app.labelers().items()]

    @api
    def set_labeler(self, identity: IdentityId, location: str | None = None, actions: dict | None = None, on: bool = True):
        """Apply a labeler's labels (C.A.5): {value: hide|warn|blur|show} over the defaults."""
        self.app.set_labeler(identity, normalize_location(location) if location else None,
                             actions, bool(on))
        return self.labelers()

    @api
    def report(self, subject: str, reason: str, note: str | None = None) -> int:
        """Report a post (c1o…) or an account (c1i…) to my labelers, encrypted. Returns how many got it."""
        return len(self.app.report(_subject(subject), reason, note))

    @api
    def label(self, subject: str, value: str, on: bool = True, note: str | None = None) -> list[str]:
        """Label a post or an account (for whoever applies my labels), or
        withdraw it; returns my labels on it."""
        value = value.strip()
        if not 0 < len(value) <= 64:
            raise ValueError("a label is a word or two")
        self.app.label(_subject(subject), value, bool(on), note)
        return self.my_labels(subject)

    @api
    def my_labels(self, subject: str) -> list[str]:
        return self.app.my_labels(_subject(subject))

    @api
    def set_labeling(self, on: bool):
        """Offer a Label action on others' posts and accounts."""
        self.app.set_labeling(bool(on))
        return self.preferences()

    @api
    def reports(self) -> list[dict]:
        """Reports sent to me: [{"from", "name", "at", "subject", "reason", "note"}], newest first."""
        from chat.history import of
        from coulomb.aggregate import REPORT

        out, h = [], of(self.repo)
        for conv, _ in h.conversations():
            if not isinstance(conv, bytes):
                continue
            for x in h.messages(conv):
                inner = x["inner"]
                if inner.get("type") == REPORT and x["from"] != self.app.me and isinstance(inner.get("subject"), bytes):
                    out.append({"from": identity_text(x["from"]), "name": self.app.name(x["from"]), "at": x["at"],
                                "subject": _subject_text(inner["subject"]), "reason": str(inner.get("reason", "")),
                                "note": str(inner.get("note", ""))})
        return sorted(out, key=lambda r: r["at"], reverse=True)

    @api
    def mute(self, identity: IdentityId, on: bool = True):
        """Hide an account from Home and notifications (private, in the box)."""
        self.app.mute(identity, bool(on))

    @api
    def bookmark(self, eid: ObjectId, on: bool = True):
        """Bookmark a post (private, in the box); route ["bookmarks"] lists them."""
        self.app.bookmark(eid, bool(on))

    @api(read_only=True)
    def timeline(self, n: int = 50) -> list[Post]:
        app = self.app
        out = []
        for e in app.timeline(n):
            rec = e.record or {}
            out.append(Post(object_text(e.id), app.name(e.owner), e.created or 0,
                            str(rec.get("text", "↻ repost")), e.owner == app.me))
        return out
