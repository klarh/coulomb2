"""Owner-side workflow for the microblog app: a thin layer over `coulomb.Repo`.

    app = App(Repo.open("me"))
    app.post("hello #coulomb")
    app.follow(bob_id, "https://bob.example/")
    app.sync()                 # verified, selective
    app.build()                # fold + sign checkpoints
    app.publish(DirTarget("public/"))   # protocol files + rendered site, only changes

Following records a `coulomb.follow@1` in the personal box (design C.B.6:
sealed, so who you follow stays private, yet every device of yours knows) or,
with `set_public_follows(True)`, as a public record (others see it; it's
what makes "X followed you" possible), and subscribes to that account.
Mutes and bookmarks live in the box too. The
subscription is either the account's whole current state (`ALL`, transferred in
a few packs) or, with `recent_days`, a sliding time window of their posts plus
everything of theirs that targets you (replies, mentions, likes, ...).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from coulomb.dm import GROUP, MLS_MEMBERS, MLS_WELCOME, RESET, DMError
from coulomb.ids import (
    ckey,
    entity_of_key,
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
    prefix_range,
)
from coulomb.index import Entity, links_prefix, time_prefix
from coulomb.repo import Repo
from coulomb.sync import ALL, Selection, subscriptions
from coulomb.sync import follow as core_follow
from coulomb.sync import unfollow as core_unfollow
from coulomb.transport import Fetcher, HttpFetcher

from . import media, schema
from .schema import FOLLOW, LIKE, POST, PROFILE, REACT, REPOST, first_oid, link_targets

SETTINGS, MUTE, BOOKMARK = "microblog.settings@1", "microblog.mute@1", "microblog.bookmark@1"
DRAFT = "microblog.draft@1"  # {"text", "reply_to"?, "quote"?} in the box
MESSAGE = "microblog.message@1"  # a message's inner record: {"text", ?"reply": ref} (design C.V)
from .render import HEART, TREE_DEPTH
from .views import make_engine, post_path

DAY_MS = 86_400_000
NOTIFY_RELS = ("reply", "quote", "mention", "like", "repost", "react", "follow")
MENTION_RE = re.compile(r"@(c1i[a-z2-7]{20,})")


@dataclass
class Notification:
    kind: str  # one of NOTIFY_RELS
    entity: Entity  # the other account's post/like/repost/follow
    target: bytes  # my post (or my identity, for mentions and follows)


class App:
    def __init__(self, repo: Repo, fetcher: Fetcher | None = None):
        self.repo = repo
        self.store = repo.store
        self.me = repo.iid
        self.fetcher = fetcher or HttpFetcher()
        self.engine = make_engine(self.store, self.me)
        locs = repo.authority.locations
        self.store.set_config("microblog.base_url", locs[0] if locs else None)

    # --- profile and posting --------------------------------------------------------------

    def _mine(self, map_: str, prefix: bytes, type_: str | None = None, me: bytes | None = None) -> list[Entity]:
        out = []
        for k, _ in self.store.range(map_, *prefix_range(prefix), owner=me or self.me):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and (type_ is None or e.type == type_):
                out.append(e)
        return out

    def profile_entity(self) -> Entity | None:
        mine = self._mine("time", time_prefix(PROFILE))
        return mine[-1] if mine else None

    def set_profile(self, name: str | None = None, bio: str | None = None, avatar: bytes | None = None,
                    avatar_mime: str | None = None, remove_avatar: bool = False) -> bytes:
        """Create or edit (in place: one stable profile entity) the profile.
        Fields left as None keep their current values. The avatar is checked
        and stripped of metadata like any upload (`media`); its type comes
        from its bytes (`avatar_mime` is ignored)."""
        cur = self.profile_entity()
        old = cur.record if cur else {}
        if name is not None and not name.strip():
            raise ValueError("a name can't be empty")
        if avatar is not None:
            av = self.repo.put_blob(media.clean(avatar)[0])
        else:
            av = None if remove_avatar else old.get("avatar")
        rec = schema.profile(name if name is not None else old.get("name", "anonymous"),
                             bio if bio is not None else old.get("bio"), av)
        if cur is None:
            return self.repo.create(rec)
        self.repo.edit(cur.id, rec)
        return cur.id

    def post(self, text: str, reply_to: bytes | None = None, quote: bytes | None = None,
             images: list[tuple[bytes, str, str]] = ()) -> bytes:
        """Create a post. images: [(bytes, mime, alt)]: each is checked and
        stripped of metadata (`media.clean`; the type comes from the bytes,
        the given mime is ignored) and stored as a blob of this identity, so
        it's published with everything else. Replies inherit the parent's
        thread root when we hold the parent; @c1i… mentions become `mention`
        links."""
        if len(images) > media.IMAGES_PER_POST:
            raise media.MediaError(f"at most {media.IMAGES_PER_POST} images per post")
        cleaned = [(*media.clean(data), media.check_alt(alt)) for data, _mime, alt in images]
        if not text.strip() and not cleaned and quote is None:
            raise ValueError("empty post")
        root = None
        if reply_to is not None:
            parent = self.store.entity(reply_to)
            root = first_oid(parent.record, "root") if parent and parent.record else None
        mentions = []
        for m in MENTION_RE.findall(text):
            try:
                mentions.append(parse_identity(m))
            except ValueError:
                pass
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt} for data, mime, alt in cleaned]
        return self.repo.create(schema.post(text, reply_to, root, quote, mentions, embeds))

    def edit_post(self, eid: bytes, text: str) -> bytes:
        """Change a post's text, keeping what it replies to, quotes and shows
        (tags and mentions follow the new text). Readers see "edited"."""
        e = self.store.entity(eid)
        if owner_of(eid) != self.me or e is None or not e.live or (e.record or {}).get("type") != POST:
            raise ValueError("can only edit your own posts")
        old = e.record
        if not text.strip() and not old.get("embeds") and first_oid(old, "quote") is None:
            raise ValueError("empty post")
        mentions = []
        for m in MENTION_RE.findall(text):
            try:
                mentions.append(parse_identity(m))
            except ValueError:
                pass
        return self.repo.edit(eid, schema.post(text, first_oid(old, "reply"), first_oid(old, "root"),
                                               first_oid(old, "quote"), mentions, old.get("embeds") or ()))

    def react(self, target: bytes, key: str, on: bool = True) -> bytes | None:
        """Add (or, with on=False, take back) a reaction to a post."""
        rec = schema.react(target, key)
        mine = [e for e in self._mine("links", links_prefix("react", target), REACT)
                if (e.record or {}).get("key") == rec["key"]]
        if on:
            return mine[0].id if mine else self.repo.create(rec)
        if rec["key"] == HEART:  # (a like shows as ❤️: taking ❤️ back takes the like back too)
            mine += self._mine("links", links_prefix("like", target), LIKE)
        with self.repo.batch():
            for e in mine:
                self.repo.delete(e.id)
        return None

    def _toggle(self, rel: str, type_: str, target: bytes, on: bool) -> bytes | None:
        existing = self._mine("links", links_prefix(rel, target), type_)
        if on:
            if existing:
                return existing[0].id
            return self.repo.create(schema.like(target) if rel == "like" else schema.repost(target))
        with self.repo.batch():
            for e in existing:
                self.repo.delete(e.id)
        return None

    def like(self, target: bytes) -> bytes:
        return self._toggle("like", LIKE, target, True)

    def unlike(self, target: bytes):
        self._toggle("like", LIKE, target, False)

    def repost(self, target: bytes) -> bytes:
        return self._toggle("repost", REPOST, target, True)

    def unrepost(self, target: bytes):
        self._toggle("repost", REPOST, target, False)

    def delete(self, eid: bytes):
        if owner_of(eid) != self.me:
            raise ValueError("can only delete your own posts")
        self.repo.delete(eid)

    # --- following ------------------------------------------------------------------------

    # --- the personal box: settings, follows, mutes, bookmarks -------------------------

    def _box(self, type_: str) -> list[tuple[bytes, dict]]:
        """Box items of a type ([] on a device that doesn't hold the box key yet)."""
        if self.repo.authority.box is None:
            return []
        return self.repo.box.items(type_)

    def settings(self) -> dict:
        """Identity-wide settings, in the box (every device sees them)."""
        items = self._box(SETTINGS)
        return {"public_follows": False, "message_backup": False, **(items[-1][1] if items else {})}

    def set_message_backup(self, on: bool):
        """Keep message history in the box too (C.B.7): every device of yours
        can read it, including ones added later, at the cost of forward
        secrecy for that history."""
        self._set_setting(message_backup=bool(on))
        if on:
            self.repo.dm.backup()

    def _set_setting(self, **kw):
        items = self._box(SETTINGS)
        new = {**self.settings(), **kw, "type": SETTINGS}
        if items:
            self.repo.box.edit(items[-1][0], new)
        else:
            self.repo.box.put(new)

    def _private_follows(self) -> list[tuple[bytes, bytes, list[str]]]:
        out = []
        for eid, r in self._box(FOLLOW):
            if isinstance(r.get("follow"), bytes):
                out.append((eid, r["follow"], [u for u in r.get("locations") or [] if isinstance(u, str)]))
        return out

    def _public_follows(self) -> list[tuple[bytes, bytes, list[str]]]:
        out = []
        for e in self._mine("links", links_prefix("follow"), FOLLOW):
            for t in link_targets(e.record, "follow"):
                if isinstance(t, bytes) and t != self.me:
                    out.append((e.id, t, [u for u in e.record.get("locations") or [] if isinstance(u, str)]))
        return out

    def following(self, public: bool | None = None) -> dict[bytes, list[str]]:
        """Accounts I follow -> locations (public=True/False: only those)."""
        out = {}
        if public is not False:
            out.update({iid: locs for _, iid, locs in self._public_follows()})
        if public is not True:
            out.update({iid: locs for _, iid, locs in self._private_follows()})
        out.pop(self.me, None)
        return out

    def follow(self, iid: bytes, location: str, recent_days: int | None = None, public: bool | None = None):
        """Follow `iid` at `location`; public: defaults to the setting
        "publish who I follow" (off: the follow is sealed in the box)."""
        if iid == self.me:
            raise ValueError("that's you")
        if not location.endswith("/"):
            location += "/"
        public = self.settings()["public_follows"] if public is None else public
        if iid not in self.following():
            if public:
                self.repo.create(schema.follow(iid, [location]))
            else:
                self.repo.box.put({"type": FOLLOW, "follow": iid, "locations": [location]})
        self.store.set_meta("microblog.window:" + iid.hex(), recent_days)
        core_follow(self.store, iid, [location], self.selections(iid), private=iid not in self.following(public=True))
        self._note_location(iid, location)

    def unfollow(self, iid: bytes):
        with self.repo.batch():
            for eid, who, _ in self._public_follows() + self._private_follows():
                if who == iid:
                    self.repo.delete(eid)
        if iid in subscriptions(self.store):
            core_unfollow(self.store, iid)

    def set_public_follows(self, on: bool):
        """"Publish who I follow": move every follow to public records (on) or
        into the box (off), and make it the default for new follows. Turning
        it off deletes the public records; copies others already fetched
        can't be recalled."""
        with self.repo.batch():
            if on:
                for eid, iid, locs in self._private_follows():
                    self.repo.create(schema.follow(iid, locs))
                    self.repo.delete(eid)
            else:
                for eid, iid, locs in self._public_follows():
                    self.repo.box.put({"type": FOLLOW, "follow": iid, "locations": locs})
                    self.repo.delete(eid)
            self._set_setting(public_follows=bool(on))

    def mute(self, iid: bytes, on: bool = True):
        """Hide an account's posts from Home and its notifications (private)."""
        cur = [eid for eid, r in self._box(MUTE) if r.get("who") == iid]
        if on and not cur:
            self.repo.box.put({"type": MUTE, "who": iid})
        elif not on:
            for eid in cur:
                self.repo.box.delete(eid)

    def muted(self) -> set[bytes]:
        return {r["who"] for _, r in self._box(MUTE) if isinstance(r.get("who"), bytes)}

    def bookmark(self, eid: bytes, on: bool = True):
        cur = [b for b, r in self._box(BOOKMARK) if r.get("entity") == eid]
        if on and not cur:
            self.repo.box.put({"type": BOOKMARK, "entity": eid})
        elif not on:
            for b in cur:
                self.repo.box.delete(b)

    def save_draft(self, text: str, reply_to: bytes | None = None, quote: bytes | None = None,
                   draft: bytes | None = None) -> bytes:
        """Save (or update `draft`) an unpublished post in the box: every
        device of mine sees it, nobody else does. Images aren't kept."""
        rec = {"type": DRAFT, "text": text[:10000]}
        if reply_to is not None:
            rec["reply_to"] = reply_to
        if quote is not None:
            rec["quote"] = quote
        if draft is not None:
            self.repo.box.edit(draft, rec)
            return draft
        return self.repo.box.put(rec)

    def drafts(self) -> list[tuple[bytes, dict]]:
        """[(draft id, {"text", "reply_to"?, "quote"?})], newest first."""
        return list(reversed(self._box(DRAFT)))

    def delete_draft(self, draft: bytes):
        if any(d == draft for d, _ in self._box(DRAFT)):
            self.repo.box.delete(draft)

    def bookmarks(self) -> list[bytes]:
        """Bookmarked entities, newest bookmark first."""
        return [r["entity"] for _, r in reversed(self._box(BOOKMARK)) if isinstance(r.get("entity"), bytes)]

    def selections(self, iid: bytes) -> list[Selection]:
        days = self.store.get_meta("microblog.window:" + iid.hex())
        if days is None:
            return [ALL]
        # day-aligned so the selection (and thus a re-walk) changes at most daily
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (POST, REPOST)]
        sels.append(Selection("time", time_prefix(PROFILE)))
        sels += [Selection("links", links_prefix(rel, self.me)) for rel in NOTIFY_RELS]
        return sels + self.repo.dm.selections(iid)  # messages: their device keys, our pairs' and groups' tags

    def own_selections(self, days: int = 90) -> list[Selection]:
        """What a device starting from a checkpoint (shallow) reads of its own
        identity, so its views of the site aren't empty: the last `days` of
        posts and reposts, and the profile. Older pages show what it holds.
        The personal box and the keyrings come whole (C.B.5: they're small)."""
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (POST, REPOST)]
        return sels + [Selection("time", time_prefix(PROFILE)), *self.repo.private_selections()]

    def _subscribe(self) -> set[bytes]:
        """Subscriptions in line with my follow records (they may come from
        another of my devices) and my groups: people in a group I don't
        follow are read privately, for messaging only. Returns who's read
        for groups only."""
        follows, subs, public = self.following(), subscriptions(self.store), self.following(public=True)
        contacts = {i: w for i, w in self.repo.dm.contacts().items() if i not in follows and i != self.me}
        want = {iid: (locs, self.selections(iid), iid not in public) for iid, locs in follows.items()}
        want.update({iid: (w, [Selection("time", time_prefix(PROFILE)), *self.repo.dm.selections(iid)], True)
                     for iid, w in contacts.items()})  # (their name, their device keys, our tags)
        for iid, (locs, sels, private) in want.items():
            cur = subs.get(iid)
            if locs and (cur is None or [s.to_cbor() for s in cur["selections"]] != [s.to_cbor() for s in sels]
                         or cur["private"] != private):
                core_follow(self.store, iid, cur["locations"] if cur else locs, sels, private=private)
        for iid in set(subs) - set(want):
            core_unfollow(self.store, iid)
        return set(contacts)

    def sync(self, fetcher: Fetcher | None = None) -> dict:
        """Bring subscriptions in line with my follows and groups, slide time
        windows, sync every source, and do messaging's upkeep. Joining a
        group can bring people to read: they're read in the same call."""
        contacts = self._subscribe()
        reps = self.repo.sync(fetcher or self.fetcher)
        for iid, locs in self.following().items():
            self._note_location(iid, (locs or [None])[0])
        self.receive_messages()
        if self._subscribe() - contacts:
            reps.update(self.repo.sync(fetcher or self.fetcher))
            self.receive_messages()
        return reps

    # --- direct messages (C.B.7) ------------------------------------------------------------

    def receive_messages(self) -> list[dict]:
        """Messaging's upkeep (`Messenger.sync`): new messages from the people
        I follow (who may message me), my other devices' messages to them,
        and my groups. What it couldn't do is in `repo.dm.problems`."""
        return self.repo.dm.sync(self.following(), backup=self.settings()["message_backup"])

    @staticmethod
    def _message(text: str, reply: bytes | None = None) -> dict:
        text = text.strip()
        if not text:
            raise ValueError("empty message")
        return {"type": MESSAGE, "text": text[:4000]} | ({"reply": reply} if reply else {})

    def send_message(self, iid: bytes, text: str, reply: bytes | None = None) -> bytes:
        """Message someone (`reply`: the ref of a message in the conversation)."""
        msg = self._message(text, reply)
        if iid not in self.following():
            raise ValueError("follow them first: that's how messages from them reach you")
        if reply:
            self.repo.dm._target(iid, reply)
        return self.repo.dm.send(iid, msg)

    def react_message(self, conv, ref: bytes, key: str, on: bool = True) -> bytes:
        """React to a message (conv: a peer's identity or a group id)."""
        try:
            return self.repo.dm.react(conv, ref, key.strip(), on)
        except DMError as e:
            raise ValueError(str(e)) from None

    def edit_message(self, conv, ref: bytes, text: str) -> bytes:
        text = text.strip()
        if not text:
            raise ValueError("empty message (delete it instead)")
        try:
            return self.repo.dm.edit(conv, ref, {"text": text[:4000]})
        except DMError as e:
            raise ValueError(str(e)) from None

    def delete_message(self, conv, ref: bytes) -> bytes:
        try:
            return self.repo.dm.retract(conv, ref)
        except DMError as e:
            raise ValueError(str(e)) from None

    def mark_read(self, conv):
        self.repo.dm.mark_read(conv)

    def _shown(self, x: dict) -> dict:
        """A message (folded by `Messenger.messages`) as the app shows it."""
        def preview(y):
            return "message deleted" if y.get("deleted") else str(y["inner"].get("text", ""))[:200]

        out = {"id": x["id"], "ref": x.get("ref"), "mine": x["from"] == self.me, "at": x["at"], "from": x["from"],
               "text": preview(x) if x.get("deleted") else str(x["inner"].get("text", "")),
               "edited": x.get("edited"), "deleted": bool(x.get("deleted")),
               "reactions": {k: {"n": len(v), "mine": self.me in v, "names": [self.name(i) or "someone" for i in v]}
                             for k, v in x["reactions"].items()},
               "reply": None}
        r = x.get("reply_to")
        if r is not None:
            out["reply"] = {"ref": r.get("ref"), "name": "You" if r["from"] == self.me else self.name(r["from"]),
                            "text": preview(r)}
        elif isinstance(x["inner"].get("reply"), bytes):
            out["reply"] = {"ref": x["inner"]["reply"], "name": "", "text": "a message not on this device"}
        return out

    def _last(self, items: list[dict]) -> str:
        msgs = [x for x in items if x["inner"]["type"] == MESSAGE]
        return ("message deleted" if msgs[-1].get("deleted") else msgs[-1]["inner"].get("text", "")) if msgs else ""

    def conversations(self) -> list[dict]:
        """[{"peer", "name", "at", "last", "unread"}], newest first (1:1 conversations)."""
        out = []
        for conv, at in self.repo.dm.conversations():
            if not isinstance(conv, bytes):
                continue
            items = self.repo.dm.messages(conv)
            out.append({"peer": conv, "name": self.name(conv) or "", "at": at, "last": self._last(items),
                        "unread": self.repo.dm.unread(conv),
                        "request": any(x.get("request") for x in items) and conv not in self.following()})
        return out

    def conversation(self, iid: bytes) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "edited", "deleted", "reactions",
        "reply", "via", "request"} or {"notice"}], oldest first."""
        out = []
        for x in self.repo.dm.messages(iid):
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append({**self._shown(x), "via": x.get("via", "published"), "request": bool(x.get("request"))})
            elif t == RESET:
                who = "you" if x["from"] == self.me else (self.name(iid) or "they")
                out.append({"id": x["id"], "at": x["at"], "notice": f"a device of {who} started a new session; "
                            "messages sent just before may not have reached it"})
            elif t == "coulomb.dm-device@1":
                out.append({"id": x["id"], "at": x["at"],
                            "notice": f"{self.name(iid) or 'they'} added a device ({x['inner'].get('label', '')})"})
            elif t in (GROUP, MLS_WELCOME):
                continue
        return out

    # --- groups (MLS, C.B.9) ----------------------------------------------------------------

    def can_create_groups(self) -> bool:
        """Groups always work. With a sequencer among my services, mine are
        MLS groups; without one, static-tier groups (no live service)."""
        return True

    def group_kind(self) -> str:
        """What a group I start now is: "mls" (I list a sequencer) or "static"."""
        return "mls" if self.repo.authority.service("sequencer") is not None else "static"

    def groups(self) -> list[dict]:
        """[{"id", "name", "members": [iid], "at", "last", "unread", "code"}], newest first."""
        out = []
        for g in self.repo.dm.all_groups():
            items = self.repo.dm.messages(g["id"])
            out.append({**g, "at": max((x["at"] for x in items), default=0), "last": self._last(items),
                        "unread": self.repo.dm.unread(g["id"])})
        return sorted(out, key=lambda g: -g["at"])

    def group(self, gid: str) -> dict:
        g = next((x for x in self.repo.dm.all_groups() if x["id"] == gid), None)
        if g is None:
            raise ValueError("no such group (or you're no longer in it)")
        return g

    def create_group(self, name: str, iids: list[bytes]) -> str:
        """A group with me and `iids` (people I follow, so their devices are known)."""
        iids = [i for i in dict.fromkeys(iids) if i != self.me]
        if not iids:
            raise ValueError("choose who's in the group")
        try:
            return self.repo.dm.new_group(iids, name.strip()[:80])
        except DMError as e:
            raise ValueError(str(e)) from None

    def send_group(self, gid: str, text: str, reply: bytes | None = None) -> bytes:
        msg = self._message(text, reply)
        self.group(gid)
        if reply:
            self.repo.dm._target(gid, reply)
        return self.repo.dm.send_to(gid, msg)

    def group_add(self, gid: str, iid: bytes):
        self.group(gid)
        self.repo.dm.group_add(gid, iid)

    def group_remove(self, gid: str, iid: bytes):
        self.group(gid)
        self.repo.dm.group_remove(gid, iid)

    def leave_group(self, gid: str):
        self.group(gid)
        self.repo.dm.group_leave(gid)

    def group_messages(self, gid: str) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "from", "edited", "deleted",
        "reactions", "reply"} or {"id", "at", "notice"}], oldest first."""
        out = []
        for x in self.repo.dm.messages(gid):
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append(self._shown(x))
            elif t == MLS_MEMBERS:
                out.append({"id": x["id"], "at": x["at"], "notice": self._members_notice(x["inner"])})
        return out

    def _members_notice(self, inner: dict) -> str:
        def names(ids):
            return ", ".join(self.name(i) or "someone" for i in ids if i != self.me)

        added, removed = inner.get("added", []), inner.get("removed", [])
        parts = []
        if self.me in added:
            parts.append("you joined" + (f", with {names(added)}" if names(added) else ""))
        elif added:
            parts.append(f"{names(added)} joined")
        if self.me in removed:
            parts.append("you're no longer in the group")
        elif removed:
            parts.append(f"{names(removed)} left")
        return "; ".join(parts).capitalize()

    def _note_location(self, iid: bytes, fallback: str | None):
        """Where links to `iid`'s posts point: its own canonical location once
        we've verified its identity, else where we followed it."""
        env = self.store.envelope(iid)
        locs = env["auth"]["locations"] if env else []
        loc = next((u for u in locs if u.startswith("https://")), fallback)
        key = "microblog.location:" + iid.hex()
        if loc and self.store.config(key) != loc:
            self.store.set_config(key, loc)

    # --- reading --------------------------------------------------------------------------

    def timeline(self, n: int = 50) -> list[Entity]:
        """Newest posts and reposts from me and everyone I follow."""
        rows = []
        for t in (POST, REPOST):
            rows += [(k[len(time_prefix(t)):], entity_of_key(k))
                     for k, _ in self.store.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        rows.sort(reverse=True)
        out, muted = [], self.muted()
        for _, eid in rows[:n]:
            e = self.store.entity(eid)
            if e and e.live and owner_of(eid) not in muted:
                out.append(e)
        return out

    def notifications(self, n: int = 50) -> list[Notification]:
        """Others' replies, quotes, mentions, likes, reposts and follows that
        target me or my posts, newest first."""
        out, muted = [], self.muted()
        for rel in NOTIFY_RELS:
            for k, _ in self.store.range("links", *prefix_range(links_prefix(rel, self.me))):
                eid = entity_of_key(k)
                if owner_of(eid) == self.me or owner_of(eid) in muted:
                    continue
                e = self.store.entity(eid)
                if e and e.live:
                    tgt = next((t for t in link_targets(e.record, rel)
                                if isinstance(t, bytes) and t[:len(self.me)] == self.me), self.me)
                    out.append(Notification(rel, e, tgt))
        out.sort(key=lambda x: (x.entity.created or 0, x.entity.id), reverse=True)
        return out[:n]

    def thread(self, eid: bytes) -> tuple[list[bytes], Entity | None, list[Entity]]:
        """(ancestor ids oldest first, the post, direct replies oldest first)."""
        e = self.store.entity(eid)
        chain, cur = [], e
        while cur is not None and cur.record and len(chain) < 50:
            parent = first_oid(cur.record, "reply")
            if parent is None:
                break
            chain.append(parent)
            cur = self.store.entity(parent)
        replies = [self.store.entity(entity_of_key(k))
                   for k, _ in self.store.range("links", *prefix_range(links_prefix("reply", eid)))]
        replies = sorted((r for r in replies if r is not None and r.live), key=lambda r: (r.created, r.id))
        return list(reversed(chain)), e, replies

    # --- the site's views, as data (for an app) -----------------------------------------
    #
    # The same derived rules the static pages are rendered from (card-data,
    # counts, list, thread, home, tags), resolved into plain data: text ids,
    # nested cards inline, and what only the reader knows (whether they liked
    # or reposted a post). Routes are JSON lists:
    #   ["home"]                       home timeline (private, never published)
    #   ["feed"], ["feed", start]      index.html, page/<name>.html
    #   ["post", id]                   post/<id>.html
    #   ["tags"], ["tag", t(, start)]  tags.html, tag/<slug>(/<name>).html
    # (start: a page start as hex, from a view's "newer"/"older")

    def view(self, route: list, n: int = 50, viewer: bytes | None = None, muted: set | None = None) -> dict:
        """`viewer`, `muted`: whose cards (theirs: "mine", their reactions)
        and whose mutes, when not this identity's (the server's directory)."""
        eng = self.engine
        eng.refresh()
        prof = eng.get("microblog.profile@1", self.me)
        out = {"route": route, "title": prof["name"], "heading": None, "profile": self._profile_view(),
               "cards": [], "focus": None, "ancestors": [], "replies": [], "tree": [], "tags": [], "newer": None, "older": None}
        kind = route[0] if route else "home"
        if kind == "home":  # private: the box's mutes apply (never part of a published page)
            muted = self.muted()
            out.update(title="Home", cards=[self.card(e) for e in eng.get("microblog.home@1", n)
                                            if owner_of(e) not in muted])
        elif kind == "bookmarks":
            out.update(title="Bookmarks", heading="Bookmarks", cards=[self.card(e) for e in self.bookmarks()[:n]])
        elif kind in ("feed", "tag"):
            spec = ["feed"] if kind == "feed" else ["tag", str(route[1])]
            at = 1 if kind == "feed" else 2
            start = bytes.fromhex(route[at]) if len(route) > at else eng.get("microblog.list-start@1", spec)
            page = eng.get("microblog.list@1", [spec, start]) if start is not None else None
            if kind == "tag":
                out.update(title=f"#{spec[1]}", heading=f"#{spec[1]}")
            if page is not None:
                base = [kind] if kind == "feed" else ["tag", spec[1]]
                out.update(cards=[self.card(e) for e in page["items"]],
                           newer=base + [page["newer"].hex()] if page["newer"] is not None else None,
                           older=base + [page["older"].hex()] if page["older"] is not None else None)
        elif kind == "post":
            eid = parse_object(route[1])
            t = eng.get("microblog.thread@1", eid)
            out.update(title="Post", focus=self.card(eid, viewer=viewer),
                       ancestors=[self.card(e, viewer=viewer) for e in t["ancestors"]],
                       replies=[self.card(e, viewer=viewer) for e in t["replies"]],
                       tree=self._tree(t["replies"], 0, viewer, muted))
        elif kind == "tags":
            out.update(title="Tags", heading="Tags", tags=[[t, c] for t, c in eng.get("microblog.tags@1").items()])
        else:
            raise ValueError(f"unknown view {kind!r}")
        return out

    def _tree(self, ids: list[bytes], level: int, viewer: bytes | None = None, muted: set | None = None) -> list[dict]:
        """Replies nested under the replies they answer: [{"card", "replies",
        "more"}] (`more`: deeper than render.TREE_DEPTH, on the reply's page)."""
        out, muted = [], self.muted() if muted is None else muted
        for r in ids:
            if owner_of(r) in muted:
                continue
            kids = self.engine.get("microblog.replies@1", r)
            deeper = level + 1 < TREE_DEPTH
            out.append({"card": self.card(r, viewer=viewer),
                        "replies": self._tree(kids, level + 1, viewer, muted) if deeper else [],
                        "more": bool(kids) and not deeper})
        return out

    def posts_by(self, owner: bytes, n: int = 50) -> list[bytes]:
        """One account's newest posts and reposts (that this store holds)."""
        rows = []
        for t in (POST, REPOST):
            rows += [(k[len(time_prefix(t)):], entity_of_key(k)) for k, _ in
                     self.store.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n, owner=owner)]
        rows.sort(reverse=True)
        out = []
        for _, eid in rows[:n]:
            e = self.store.entity(eid)
            if e and e.live:
                out.append(eid)
        return out

    def profile_of(self, owner: bytes) -> dict:
        """{"name", "bio", "identity", "avatar" (if held)} of any account here."""
        self.engine.refresh()
        p = self.engine.get("microblog.profile@1", owner)
        av = self._avatar_id(owner)
        return {"name": p["name"], "bio": p["bio"] or "", "identity": identity_text(owner),
                "avatar": object_text(av) if av else None}

    def _profile_view(self) -> dict:
        self.engine.refresh()
        p = self.engine.get("microblog.profile@1", self.me)
        e = self.profile_entity()
        av = e.record.get("avatar") if e and e.record else None
        return {"name": p["name"], "bio": p["bio"] or "", "identity": identity_text(self.me),
                "avatar": object_text(av) if isinstance(av, bytes) else None}

    def card(self, eid: bytes, nested: bool = False, viewer: bytes | None = None) -> dict:
        """One card's data for an app (see `view`). `viewer`: whose card it
        is, when not this identity's (the server's directory)."""
        eng = self.engine
        me = viewer or self.me
        d = eng.get("microblog.card-data@1", eid)
        out = {"id": object_text(eid), "owner": identity_text(d["owner"]), "state": d["state"],
               "mine": d["owner"] == me, "url": self._url(eid)}
        if d["state"] != "ok":
            return out
        out.update(kind=d["kind"], name=d["name"], created=d["created"] or 0,
                   avatar=object_text(self._avatar_id(d["owner"])) if self._avatar_id(d["owner"]) else None)
        if d["kind"] == "repost":
            out["target"] = self.card(d["target"], nested, viewer) if d["target"] else None
            return out
        out.update(edited=d["edited"], text=d["text"], tags=d["tags"], reply_name=d["reply_name"],
                   reply_to=object_text(d["reply_to"]) if d["reply_to"] else None,
                   embeds=[{"id": object_text(m["id"]), "alt": m["alt"], "mime": m["mime"],
                            "held": self.store.get_object(m["id"]) is not None} for m in d["embeds"]],
                   quote=self.card(d["quote"], True, viewer) if d["quote"] and not nested else None)
        if not nested:
            out["counts"] = eng.get("microblog.counts@1", eid)
            out["thread"] = eng.get("microblog.tree-size@1", [eid, 0])  # (replies at every level)
            out["liked"] = bool(self._mine("links", links_prefix("like", eid), LIKE, me))
            out["my_reactions"] = sorted({(e.record or {}).get("key") for e in
                                          self._mine("links", links_prefix("react", eid), REACT, me)} - {None}
                                         | ({HEART} if out["liked"] else set()))
            out["reposted"] = bool(self._mine("links", links_prefix("repost", eid), REPOST, me))
            out["bookmarked"] = viewer is None and eid in self.bookmarks()
        return out

    def _avatar_id(self, owner: bytes) -> bytes | None:
        """An avatar blob we hold (ours, or a followed account's, synced)."""
        rows = self.store.range("time", *prefix_range(time_prefix(PROFILE)), owner=owner)
        for k, _ in reversed(rows):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and e.record:
                av = e.record.get("avatar")
                return av if isinstance(av, bytes) and self.store.get_object(av) is not None else None
        return None

    def _url(self, eid: bytes) -> str | None:
        """The post's public address (at its owner's site)."""
        base = self.engine.get("microblog.location@1", owner_of(eid))
        return base + post_path(eid) if base else None

    def blob(self, oid: bytes, fetch: bool = False) -> bytes | None:
        """An image we hold (ours, or one synced from a followed account).
        `fetch`: one we don't hold is fetched from its owner's site (checked
        against its id) and kept; sync doesn't fetch images by itself."""
        data = self.store.get_object(oid)
        if data is None and fetch:
            from coulomb.ids import split_oid
            from coulomb.sync import fetch_object_any

            owner = split_oid(oid)[0]
            sub = subscriptions(self.store).get(owner)  # (where sync reads them)
            bases = list(sub["locations"]) if sub else []
            known = self.engine.get("microblog.location@1", owner)
            bases += [known] if known and known not in bases else []
            data = fetch_object_any(self.fetcher, bases, oid, "blob", media.IMAGE_MAX) if bases else None
            if data is not None:
                self.store.put_object(oid, "blob", data)
        return data

    def name(self, owner: bytes) -> str:
        return self.engine.get("microblog.profile@1", owner)["name"]

    # --- build and publish ----------------------------------------------------------------

    def build(self):
        return self.repo.build()

    def site_files(self) -> dict[str, bytes]:
        """Every rendered file (O(site); for inspection -- publishing is incremental)."""
        return self.engine.outputs("microblog.site@1")

    def render(self) -> dict[str, bytes | None]:
        """Bring the rendered site in the device's files up to date; returns
        what changed. Only pages whose inputs changed are re-rendered."""
        routed = self._routed()
        changes = self._render_routed() if routed else self.engine.sync_outputs("microblog.site@1")
        self.repo.apply_outputs(changes, remote_deletes=routed)
        return changes

    def _routed(self) -> bool:
        """A shallow device that never evaluated the whole site renders by
        routes (design C.D): what its own change can affect, O(change)."""
        st = self.store
        if not (st.anchor(self.me) and not st.anchor_complete(self.me)):
            return False
        return st.db.execute("SELECT 1 FROM manifests WHERE ns=? AND rule='microblog.site@1'",
                             (self.engine.ns,)).fetchone() is None

    def _render_routed(self) -> dict[str, bytes | None]:
        st, eng = self.store, self.engine
        last = st.consumer_rev(eng.ns) or 0
        changed = sorted({(m, k) for _r, kind, m, k in st.changes_since(last) if kind == "key"})
        eng.refresh()
        mans, files, dels, full = eng.routes(changed)
        if full:  # a change every page shows (profile): the whole site, once
            return eng.sync_outputs("microblog.site@1")
        return eng.sync_routed(mans, files, dels)

    def publish(self, target) -> dict:
        """Render what changed, then mirror changed files (protocol and site)
        to the target: work is proportional to the change, not the site."""
        self.render()
        out = self.repo.publish(target)
        self.repo.dm.wake_pending()  # (best effort: a wake-up makes them sync sooner)
        return out

    def local_view(self, n: int = 100) -> dict[str, bytes]:
        """Private home timeline as static HTML (never published)."""
        self.engine.refresh()
        return {"index.html": self.engine.get("microblog.timeline@1", n).encode(),
                "style.css": self.engine.get("microblog.static@1", "style.css").encode()}
