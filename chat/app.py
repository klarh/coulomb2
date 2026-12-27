"""Messages: one-to-one conversations and groups, end-to-end encrypted
(design C.B.7, C.B.9, C.V), over the core's `coulomb.dm` Messenger.

    chat = chat.attach(app)       # app: the identity's (`coulomb.app.App`)
    chat.send_message(bob, "hi")
    chat.receive()                # (or as part of the app's sync)

Public rooms (readable by anyone, in one agreed order) are `Chat.rooms`
(`chat.rooms`).

The chat side keeps no follow graph of its own: who may message me one to
one is who I follow (the core's: `app.follows`; that's how their messages
reach me), and names are what another part says (`App.name`: the
microblog's profiles). Groups, circles and rooms need no follow; one-to-one
messages need the person followed. Chat is a part of the app and a reader of its sync
(`coulomb.reading`): what messaging needs of everyone read (`of`), plus
group members and room participants I don't follow (`wants`); then its
`upkeep`.

A group is a circle whose key schedule is chosen when it's made (C.G.4):
epoch keys (the default) or pairwise ratchets with no live service (static
tier, C.L.0), or MLS with a sequencer among my services.
"""

from __future__ import annotations

import contextlib
import re

from coulomb import mentions as core_mentions
from coulomb import square_refs
from coulomb.app import App as Host
from coulomb.box import BoxError, open_blob
from coulomb.dm import GROUP, MLS_MEMBERS, MLS_WELCOME, RESET, UNOPENED, DMError
from coulomb.ids import identity_text, owner_of, parse_identity, parse_object
from coulomb.reading import Want
from coulomb.sync import Selection, fetch_object_any

from .circles import circle_of

# a message's inner record: {"text", ?"reply": ref, ?"embeds": [{"id", "key",
# "mime", "alt"}]} (design C.V; embeds are sealed blobs, C.B.3: the ciphertext
# is the sender's blob, the key is only here). (Its name is from when messages
# were part of microblog: it's on the wire, so it stays.)
MESSAGE = "microblog.message@1"
POST_REF = re.compile(r"c1o[a-z2-7]{20,}\.[a-z2-7]{20,}")  # a post named in a message: shown with it
BLOB_SLACK = 1 << 20  # (a sealed image is a little larger than the image: padding and the tag)
PREVIEWS = ("none", "who", "text")  # (what notifications show: `set_previews`)
SETTINGS = "chat.settings@1"  # {"message_backup"} in the box
OLD_SETTINGS = "microblog.settings@1"  # (where message_backup was kept before)
CHAT_FITS = ("original", "square")  # (how pictures in messages show: whole, or cropped square)


SCHEDULE_OF = {"circle": "epoch", "mls": "mls", "static": "pairwise"}  # (a group's kind: its key schedule, C.G.4)

class Chat:
    """Chat: a part of an identity's app (`coulomb.app.App`): its conversations,
    groups, circle chats and rooms, over the core's messaging."""

    def __init__(self, host: Host):
        from .rooms import Rooms

        self.host, self.repo, self.me = host, host.repo, host.repo.iid
        self.rooms = Rooms(self)  # (a square's posts are another part's: it finds them here, design C.SQ)
        from .circles import CircleChats

        self.circle_chats = CircleChats(self)
        from .search import Search

        self.search = Search(self)  # (this device's own index: messages, circle posts, rooms)

    @property
    def fetcher(self):
        return self.host.fetcher

    @property
    def history(self):
        """Messages, as chat's rules build them (`chat.history`)."""
        from .history import of

        return of(self.repo)

    # --- as a reader (`coulomb.reading`: what the identity's sync reads for chat) ----------

    def wants(self) -> dict[bytes, Want]:
        """Group members and people in my rooms (and where they are); those
        read for a room only when its log says they said something."""
        out = self.rooms.wants()
        out.update({i: Want(w) for i, w in self.repo.dm.contacts().items() if i != self.me})
        return out

    def of(self, iid: bytes) -> list[Selection]:
        """What to read of anyone read for messaging (their device keys, our
        pairs' and groups' tags) and for the public rooms I'm in."""
        return self.repo.dm.selections(iid) + self.rooms.selections(iid)

    def upkeep(self):
        self.receive()
        self.search.upkeep()  # (what's new, and some of what was held before: indexed)
        if self.search.hosts() and self.repo.dm.due("notes"):  # (notes come only from my other devices)
            with contextlib.suppress(Exception):  # (the inbox unreachable: at the next sync)
                self.search.collect()  # (searches my other devices asked of this one: answered)
        if self.fetcher is not None:
            self.rooms.read_logs(self.fetcher)

    def after_publish(self):
        self.repo.dm.wake_pending()  # (best effort: a wake-up makes them sync sooner)
        self.rooms.announce()

    # --- settings ---------------------------------------------------------------------------

    def _private(self):
        return self.repo.mine_box((SETTINGS, OLD_SETTINGS))  # (the own box: see `Repo.mine_box`)

    def _box(self, type_: str) -> list[tuple[bytes, dict]]:
        """Own-box items of a type ([] on a device that holds neither key yet)."""
        box = self._private()
        if box is self.repo.box and self.repo.authority.box is None:
            return []
        try:
            return box.items(type_)
        except BoxError:
            return []

    def settings(self) -> dict:
        """Identity-wide, in the box (every device sees them): {"message_backup",
        "rooms_in_list": "all" | "to_me" (rooms show in the list of chats only
        when something new is a reply to me or mentions me)}."""
        items = self._box(SETTINGS)
        if items:
            got = items[-1][1]
        else:
            old = self._box(OLD_SETTINGS)
            got = {"message_backup": bool(old and old[-1][1].get("message_backup"))}
        lk = got.get("chat_look") if isinstance(got.get("chat_look"), dict) else {}
        return {"message_backup": bool(got.get("message_backup")),
                "rooms_in_list": "to_me" if got.get("rooms_in_list") == "to_me" else "all",
                "previews": got["previews"] if got.get("previews") in PREVIEWS else "none",
                "chat_look": {"math": lk.get("math") is True,
                              "fit": lk["fit"] if lk.get("fit") in CHAT_FITS else "original"}}

    def _set(self, **kw):
        new = {**self.settings(), **kw, "type": SETTINGS}
        items = self._box(SETTINGS)
        if items:
            self._private().edit(items[-1][0], new)
        else:
            self._private().put(new)

    def set_message_backup(self, on: bool):
        """Keep message history in the box too (C.B.7): every device of yours
        can read it, including ones added later, at the cost of forward
        secrecy for that history."""
        self._set(message_backup=bool(on))
        if on:
            self.repo.dm.backup()

    def set_previews(self, mode: str):
        """What a notification shows: "none" (only that something came), "who", or "text" (who
        and what). Drawn on each device from what it reads itself (a browser device's: never by
        the server); a lock screen shows it."""
        if mode not in PREVIEWS:
            raise ValueError(f"previews: {', '.join(PREVIEWS)}")
        self._set(previews=mode)

    def set_rooms_in_list(self, mode: str):
        if mode not in ("all", "to_me"):
            raise ValueError("rooms in the list: all, or to_me")
        self._set(rooms_in_list=mode)

    def set_chat_look(self, math: bool | None = None, fit: str | None = None):
        """How messages are drawn for me (every device): `math` ($...$ as math, as a post's
        is), `fit` of pictures ("original": whole; "square": cropped). None: unchanged."""
        was = self.settings()["chat_look"]
        if fit is not None and fit not in CHAT_FITS:
            raise ValueError(f"pictures: {' or '.join(CHAT_FITS)}")
        self._set(chat_look={"math": was["math"] if math is None else bool(math), "fit": fit or was["fit"]})

    # --- every chat, in one list ------------------------------------------------------------

    def chats(self, kind: str | None = None) -> list[dict]:
        """Conversations, groups and rooms, most recent activity first:
        [{"kind": "person" | "group" | "room", "id", "name", "at", "last",
        "new", "to_me", "private", ...}]. `kind`: only those. Rooms follow the
        "rooms_in_list" setting (unless `kind` is "room")."""
        out = []
        if kind in (None, "person"):
            out += [{"kind": "person", "id": c["peer"], "name": c["name"], "at": c["at"], "last": c["last"],
                     "new": c["unread"], "to_me": c["unread"], "private": True, "request": c["request"]}
                    for c in self.conversations()]
        if kind in (None, "group"):
            out += [{"kind": "group", "id": g["id"], "name": g["name"], "at": g["at"], "last": g["last"],
                     "new": g["unread"], "to_me": g["unread"], "private": True, "members": len(g["members"])}
                    for g in self.groups()]
        if kind in (None, "room"):
            only_to_me = kind is None and self.settings()["rooms_in_list"] == "to_me"
            for rid in self.rooms.joined():
                rec = self.rooms.room(rid) or {}
                if rec.get("square"):
                    continue  # (a square's chat is in the square: listed with the circles, design C.SQ)
                x = self.rooms.summary(rid) if rec else {"at": 0, "last": "", "new": 0, "to_me": 0}
                if only_to_me and not x["to_me"]:
                    continue
                out.append({"kind": "room", "id": rid, "name": rec.get("name", ""), "private": False, **x})
        return sorted(out, key=lambda c: -c["at"])

    # --- one-to-one (C.B.7) -----------------------------------------------------------------

    def receive(self) -> list[dict]:
        """Messaging's upkeep (`Messenger.sync`): new messages from the people
        I follow (who may message me), my other devices' messages to them,
        and my groups. What it couldn't do is in `repo.dm.problems`."""
        return self.repo.dm.sync(self.host.follows.following(), backup=self.settings()["message_backup"])

    # --- mentions (as posts' are: coulomb.mentions) ---------------------------------------------

    def _microblog(self):
        """The part that knows whom @handles mean beyond the people I follow (the microblog's:
        a server's own sites, and looking up others'), if one's attached; chat doesn't need it."""
        return next((p for p in self.host.parts if p is not self and hasattr(p, "lookup_handle")
                     and hasattr(p, "handles")), None)

    def handles(self) -> dict[str, set[bytes]]:
        """Who an @handle can mean: the microblog's table when it's attached (me, the people I
        follow, a server's own sites), else me and the people I follow."""
        mb = self._microblog()
        if mb is not None:
            return mb.handles()
        people = {iid: (locs, self.host.profiles.get(iid)["name"])
                  for iid, locs in self.host.follows.following().items()}
        people[self.me] = (list(self.repo.authority.locations), self.host.profiles.get(self.me)["name"])
        return core_mentions.handles(people)

    def mentioned(self, rec: dict, text: str, people: dict | None = None) -> dict:
        """`rec` (a message, or a room's record) saying whom its text's @handles mean, as a post
        does ("mention" links and "handles"): resolved as posts' are, and among `people`
        ({identity: their sites}: the chat's members) too; an edit keeps what they meant."""
        keep = core_mentions.at_map(rec) or None
        base = {k: v for k, v in rec.items() if k != "handles"}
        links = [x for x in rec.get("links") or [] if not (isinstance(x, list) and x and x[0] == core_mentions.REL)]
        base.pop("links", None)
        if links:
            base["links"] = links

        def known():
            table = self.handles()  # (shared: copied before it's added to)
            if people:
                table = {h: set(who) for h, who in table.items()}
                named = {i: (locs, self.host.profiles.get(i)["name"]) for i, locs in people.items()}
                for h, who in core_mentions.handles(named).items():
                    table.setdefault(h, set()).update(who)
            return table

        mb = self._microblog()
        lookup = getattr(mb, "lookup_handle", None) if mb is not None else None
        out = core_mentions.attach(base, *core_mentions.resolve(text, known, keep, lookup))
        # (and which squares its +names mean: coulomb.square_refs, as a post's)
        return square_refs.attach(out, square_refs.resolve(text, lambda: square_refs.known(self.host),
                                                           square_refs.of(rec)))

    def _people(self, conv) -> dict[bytes, list[str]]:
        """A conversation's or a group's people (`members`), by what the chat calls it."""
        return self.members(("group:" if isinstance(conv, str) else "identity:") +
                            (conv if isinstance(conv, str) else identity_text(conv)))

    def members(self, chat: str) -> dict[bytes, list[str]]:
        """{identity: their sites} of a chat's people ("identity:…", "group:…" or "room:…"):
        whom an @ in it most likely means. {} for one that isn't."""
        kind, _, cid = chat.partition(":")
        try:
            if kind == "room":
                return dict(self.rooms.people(parse_object(cid)))
            iids = [parse_identity(cid)] if kind == "identity" else \
                [m for m in self.group(cid)["members"] if isinstance(m, bytes)] if kind == "group" else []
        except ValueError:
            return {}
        out = {}
        for i in iids:
            f = self.host.follows.of_one(i)
            out[i] = list(f[0]) if f else []
        return out

    def peers(self) -> set[bytes]:
        """Everyone I'm in a conversation or a group with."""
        dm = self.repo.dm
        out = {c for c, _ in self.history.conversations() if isinstance(c, bytes)}
        for g in dm.all_groups():
            out |= {m for m in g["members"] if isinstance(m, bytes)}
        return (out | self.circle_chats.peers()) - {self.repo.iid}

    def mark(self) -> tuple:
        """Changes when anything arrives (a message, a reaction, an edit, a room's pointer)."""
        return (self.history.version(),
                tuple(self.rooms._log(rid)["seq"] for rid in sorted(self.rooms.joined())), self.circle_chats.mark())

    @staticmethod
    def _message(text: str, reply: bytes | None = None, embeds: list | None = None) -> dict:
        text = text.strip()
        if not text and not embeds:
            raise ValueError("empty message")
        return {"type": MESSAGE, "text": text[:4000]} | ({"reply": reply} if reply else {}) | \
            ({"embeds": embeds} if embeds else {})

    @staticmethod
    def cleaned(images) -> list[tuple[bytes, str, str]]:
        """[(data, mime, alt)]: images checked and stripped of their metadata,
        as for posts (`coulomb.media`)."""
        from coulomb import media

        images = list(images or ())
        if len(images) > media.IMAGES_PER_POST:
            raise ValueError(f"at most {media.IMAGES_PER_POST} images per message")
        return [(*media.clean(data), media.check_alt(alt)) for data, alt in images]

    def _sealed(self, images) -> list[dict]:
        out = []
        for data, mime, alt in self.cleaned(images):
            oid, key = self.repo.put_sealed_blob(data)
            out.append({"id": oid, "key": key, "mime": mime, "alt": alt})
        return out

    def send_message(self, iid: bytes, text: str, reply: bytes | None = None, images=()) -> bytes:
        """Message someone (`reply`: the ref of a message in the conversation;
        `images`: [(bytes, alt)], sealed: only the conversation can see them)."""
        self._message(text, reply, [{}] if images else None)  # (checked before anything is stored)
        if iid not in self.host.follows.following():
            raise ValueError("follow them first: that's how messages from them reach you")
        if reply:
            self.repo.dm._target(iid, reply)
        return self.repo.dm.send(iid, self.mentioned(self._message(text, reply, self._sealed(images)), text))

    def react_message(self, conv, ref: bytes, key: str, on: bool = True) -> bytes:
        """React to a message (conv: a peer's identity or a group id)."""
        if circle_of(conv):
            return self.circle_chats.react(conv, ref, key.strip(), on)
        try:
            return self.repo.dm.react(conv, ref, key.strip(), on)
        except DMError as e:
            raise ValueError(str(e)) from None

    def edit_message(self, conv, ref: bytes, text: str) -> bytes:
        text = text.strip()
        if not text:
            raise ValueError("empty message: delete it instead")
        text = text[:4000]
        x = self._find(conv, ref)
        said = self.mentioned({**(x or {}).get("inner", {}), "text": text}, text, self._people(conv))
        fields = {"text": text, "links": said.get("links", []), "handles": said.get("handles", {}),
                  "squares": said.get("squares", {})}
        if circle_of(conv):
            return self.circle_chats.edit(conv, ref, fields)
        try:
            return self.repo.dm.edit(conv, ref, fields)
        except DMError as e:
            raise ValueError(str(e)) from None

    def delete_message(self, conv, ref: bytes) -> bytes:
        if circle_of(conv):
            return self.circle_chats.delete(conv, ref)
        x = self._find(conv, ref)
        try:
            out = self.repo.dm.retract(conv, ref)
        except DMError as e:
            raise ValueError(str(e)) from None
        for emb in (x or {}).get("inner", {}).get("embeds") or []:  # (its images go from my site too)
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                self.repo.erase_blob(emb["id"])
        return out

    def _find(self, conv, ref: bytes) -> dict | None:
        if circle_of(conv):
            return self.circle_chats.find(conv, ref)
        return self.history.find(conv, ref)

    def image(self, conv, ref: bytes, i: int) -> tuple[bytes, str] | None:
        """(data, mime) of a message's `i`th image: its sealed blob from the
        sender's site (kept here, still sealed), opened with the message's key."""
        from coulomb.media import IMAGE_MAX

        x = self._find(conv, ref)
        embeds = (x or {}).get("inner", {}).get("embeds") or []
        if x is None or x.get("deleted") or not 0 <= i < len(embeds):
            return None
        emb = embeds[i]
        oid, key = emb.get("id"), emb.get("key")
        if not (isinstance(oid, bytes) and isinstance(key, bytes)) or owner_of(oid) != x["from"]:
            return None
        ct = self.repo.store.get_object(oid)
        if ct is None and self.fetcher is not None:
            auth = self.repo.dm.authority(x["from"])
            ct = fetch_object_any(self.fetcher, list(auth.locations) if auth else [], oid, "blob",
                                  IMAGE_MAX + BLOB_SLACK)
            if ct is not None:
                self.repo.store.put_object(oid, "sealed", ct)  # (private media, `coulomb.keep`)
        if ct is None:
            return None
        try:
            return open_blob(ct, key), str(emb.get("mime") or "")
        except BoxError:
            return None

    def link_card(self, text: str) -> dict | None:
        """The first post a message names (its id, as in a post's link), as a
        small card, when this device holds it."""
        card = next((p.card for p in self.host.parts if hasattr(p, "card")), None)  # (a part that shows posts)
        m = POST_REF.search(text or "") if card else None
        if m is None:
            return None
        try:
            c = card(parse_object(m.group(0)), True)
        except Exception:  # noqa: BLE001 -- not a post id after all
            return None
        return c if c.get("state") == "ok" and c.get("kind") == "post" else None

    def mark_read(self, conv):
        if circle_of(conv):
            return self.circle_chats.mark_read(conv)
        self.history.mark_read(conv)

    # --- encryption health (messages not opened, groups this device can't follow) ----------

    def health(self, conv) -> dict:
        """{"state": "ok" | "catching-up" | "waiting" | "stuck", "unopened": n}."""
        if circle_of(conv):
            return {"state": "ok", "unopened": 0}
        return self.repo.dm.health(conv)

    def fix(self, conv) -> str:
        """Ask now for what couldn't be opened (or to be added back to the group)."""
        if circle_of(conv):
            return "nothing"
        return self.repo.dm.fix(conv)

    def dismiss_unopened(self, mid: bytes) -> bool:
        return self.repo.dm.dismiss_unopened(mid)

    def away(self) -> dict | None:
        """{"from", "to"}: this device was away long enough that some messages may be gone."""
        return self.repo.dm.st.get("away")

    def dismiss_away(self):
        self.repo.dm.st.pop("away", None)
        self.repo.dm.save()

    def _unopened(self, x: dict) -> dict:
        who = "you" if x["from"] == self.me else (self.host.shown(x["from"]) or "someone")
        why = "couldn't be opened" if x["inner"].get("why") == "expired" else "couldn't be opened yet"
        return {"id": x["id"], "at": x["at"], "notice": f"A message from {who} {why}", "unopened": True}

    def _shown(self, x: dict) -> dict:
        """A message (folded by `Messenger.messages`) as the app shows it."""
        def preview(y):
            return "message deleted" if y.get("deleted") else str(y["inner"].get("text", ""))[:200]

        embeds = [] if x.get("deleted") else [e for e in x["inner"].get("embeds") or [] if isinstance(e, dict)]
        text = preview(x) if x.get("deleted") else str(x["inner"].get("text", ""))
        out = {"id": x["id"], "ref": x.get("ref"), "mine": x["from"] == self.me, "at": x["at"], "from": x["from"],
               "text": text, "edited": x.get("edited"), "deleted": bool(x.get("deleted")),
               "images": [{"mime": str(e.get("mime") or ""), "alt": str(e.get("alt") or "")} for e in embeds],
               "link": None if x.get("deleted") else self.link_card(text),
               "handles": {} if x.get("deleted") else
               {h: identity_text(i) for h, i in core_mentions.at_map(x["inner"], text).items()},
               "squares": {} if x.get("deleted") else square_refs.shown(x["inner"]),
               "reactions": {k: {"n": len(v), "mine": self.me in v, "names": [self.host.shown(i) or "someone" for i in v]}
                             for k, v in x["reactions"].items()},
               "reply": None}
        r = x.get("reply_to")
        if r is not None:
            out["reply"] = {"ref": r.get("ref"), "name": "You" if r["from"] == self.me else self.host.shown(r["from"]),
                            "text": preview(r)}
        elif isinstance(x["inner"].get("reply"), bytes):
            out["reply"] = {"ref": x["inner"]["reply"], "name": "", "text": "a message not on this device"}
        return out

    def _last(self, conv) -> str:
        """The newest message of `conv`, as the list of chats shows it."""
        x = self.history.latest(conv)
        if x is None or x["inner"]["type"] != MESSAGE:
            return ""
        if x.get("deleted"):
            return "message deleted"
        return x["inner"].get("text", "") or ("an image" if x["inner"].get("embeds") else "")

    def known_people(self) -> list[bytes]:
        """Whom I've a conversation with (`coulomb.petnames`: names that read alike are tagged)."""
        try:
            return [c for c, _ in self.history.conversations() if isinstance(c, bytes)]
        except Exception:  # noqa: BLE001 -- a device without its messaging keys yet: nobody
            return []

    def conversations(self) -> list[dict]:
        """[{"peer", "name", "at", "last", "unread"}], newest first (1:1 conversations)."""
        out, h = [], self.history
        for conv, at in h.conversations():
            if not isinstance(conv, bytes):
                continue
            out.append({"peer": conv, "name": self.host.shown(conv) or "", "at": at, "last": self._last(conv),
                        "unread": h.unread(conv),
                        "request": conv not in self.host.follows.following() and h.request(conv)})
        return out

    def conversation(self, iid: bytes, limit: int | None = None, before: tuple | None = None) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "edited", "deleted", "reactions",
        "reply", "via", "request"} or {"notice"}], oldest first: all of it, or
        (`limit`) the newest page older than `before` (see `conversation_page`)."""
        return self.conversation_page(iid, limit, before)[0]

    def conversation_page(self, iid: bytes, limit: int | None = 50, before: tuple | None = None,
                          after: tuple | None = None) -> tuple[list[dict], bool]:
        """(a page of `conversation`, whether older messages exist)."""
        h = self.history
        items, more = h.page(iid, limit, before, after) if limit is not None or after is not None else \
            (h.messages(iid), False)
        out = []
        for x in items:
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append({**self._shown(x), "via": x.get("via", "published"), "request": bool(x.get("request"))})
            elif t == RESET:
                name = self.host.shown(iid)
                who = ("This device" if x.get("wid") == self.repo.keys.get("wid") else "Your other device") \
                    if x["from"] == self.me else (f"{name}'s device" if name else "Their device")
                out.append({"id": x["id"], "at": x["at"], "notice": f"{who} started a new session"})
            elif t == "coulomb.report@1":  # (C.A.6: to a labeler or moderator)
                who = "You" if x["from"] == self.me else (self.host.shown(iid) or "They")
                what = "an account" if len(x["inner"].get("subject") or b"") <= 33 else "a post"
                note = f": {x['inner']['note']}" if x["inner"].get("note") else ""
                out.append({"id": x["id"], "at": x["at"],
                            "notice": f"{who} reported {what} ({x['inner'].get('reason', '')}){note}"})
            elif t == "coulomb.dm-device@1":
                out.append({"id": x["id"], "at": x["at"],
                            "notice": f"{self.host.shown(iid) or 'they'} added a device ({x['inner'].get('label', '')})"})
            elif t == UNOPENED:
                out.append(self._unopened(x))
            elif t in (GROUP, MLS_WELCOME):
                continue
        return out, more

    # --- groups (MLS, C.B.9) ----------------------------------------------------------------

    def can_create_groups(self) -> bool:
        """Groups always work. With a sequencer among my services, mine are
        MLS groups; without one, static-tier groups (no live service)."""
        return True

    def schedules(self) -> list[str]:
        """The key schedules a group I start may have (C.G.4): "epoch" (a
        circle's epoch keys: no live service, up to 500 members; the default),
        "pairwise" (the static groups' ratchets, C.B.7: no live service, up to
        32 others) and, with a log service (a sequencer) among my services,
        "mls"."""
        out = ["epoch", "pairwise"]
        if self.repo.authority.service("sequencer") is not None:
            out.insert(1, "mls")
        return out

    def group_kind(self) -> str:
        """What a group I start is unless I choose (C.G.4): a circle ("epoch")."""
        return "circle"

    def groups(self) -> list[dict]:
        """[{"id", "name", "members": [iid], "at", "last", "unread", "code"}], newest first."""
        out = []
        h = self.history
        for g in self.repo.dm.all_groups():
            out.append({**g, "schedule": SCHEDULE_OF[g["kind"]], "at": h.latest_at(g["id"]),
                        "last": self._last(g["id"]), "unread": h.unread(g["id"])})
        out += self.circle_chats.groups()
        return sorted(out, key=lambda g: -g["at"])

    def group(self, gid: str) -> dict:
        if circle_of(gid):
            return self.circle_chats.group(gid)
        g = next((x for x in self.repo.dm.all_groups() if x["id"] == gid), None)
        if g is None:
            raise ValueError("no such group, or you're no longer in it")
        return {**g, "schedule": SCHEDULE_OF[g["kind"]]}

    def create_group(self, name: str, iids: list[bytes], schedule: str = "epoch") -> str:
        """A group with me and `iids` (people I follow, so their devices are
        known), its key schedule one of `schedules()` (C.G.4): a setting of
        the group's security and cost, not another kind of group."""
        iids = [i for i in dict.fromkeys(iids) if i != self.me]
        if not iids:
            raise ValueError("choose who's in the group")
        if schedule not in ("epoch", "mls", "pairwise"):
            raise ValueError("a key schedule is epoch, mls or pairwise")
        if schedule not in self.schedules():
            raise ValueError("mls needs a log service (a sequencer) among your services")
        if schedule == "epoch":
            return self.circle_chats.create(name.strip()[:80], iids)
        try:
            if schedule == "mls":
                return self.repo.dm.create_mls_group(iids, name.strip()[:80])
            return self.repo.dm.create_group(iids, name.strip()[:80])
        except DMError as e:
            raise ValueError(str(e)) from None

    def send_group(self, gid: str, text: str, reply: bytes | None = None, images=()) -> bytes:
        self._message(text, reply, [{}] if images else None)
        self.group(gid)
        if circle_of(gid):
            if reply and self._find(gid, reply) is None:
                raise ValueError("no such message here")
            return self.circle_chats.send(gid, self.mentioned(self._message(text, reply, self._sealed(images)), text,
                                                              self._people(gid)))
        if reply:
            self.repo.dm._target(gid, reply)
        return self.repo.dm.send_to(gid, self.mentioned(self._message(text, reply, self._sealed(images)), text,
                                                        self._people(gid)))

    def group_add(self, gid: str, iid: bytes):
        self.group(gid)
        if circle_of(gid):
            return self.circle_chats.add(gid, iid)
        self.repo.dm.group_add(gid, iid)

    def group_remove(self, gid: str, iid: bytes):
        self.group(gid)
        if circle_of(gid):
            return self.circle_chats.remove(gid, iid)
        self.repo.dm.group_remove(gid, iid)

    def leave_group(self, gid: str):
        self.group(gid)
        if circle_of(gid):
            return self.circle_chats.leave(gid)
        self.repo.dm.group_leave(gid)

    def group_messages(self, gid: str, limit: int | None = None, before: tuple | None = None) -> list[dict]:
        """[{"id", "ref", "mine", "at", "text", "from", "edited", "deleted",
        "reactions", "reply"} or {"id", "at", "notice"}], oldest first (all of
        it, or a page: `group_page`)."""
        return self.group_page(gid, limit, before)[0]

    def group_page(self, gid: str, limit: int | None = 50, before: tuple | None = None,
                   after: tuple | None = None) -> tuple[list[dict], bool]:
        """(a page of `group_messages`: the newest `limit` older than `before`,
        none older than `after`; whether older exist)."""
        if circle_of(gid):
            got, more = self.circle_chats.page(gid, limit, before, after)
            return [self._shown(x) if "notice" not in x else x for x in got], more
        h = self.history
        items, more = h.page(gid, limit, before, after) if limit is not None or after is not None else \
            (h.messages(gid), False)
        out = []
        for x in items:
            t = x["inner"]["type"]
            if t == MESSAGE:
                out.append(self._shown(x))
            elif t == MLS_MEMBERS:
                out.append({"id": x["id"], "at": x["at"], "notice": self._members_notice(x["inner"])})
            elif t == UNOPENED:
                out.append(self._unopened(x))
        return out, more

    def _members_notice(self, inner: dict) -> str:
        def names(ids):
            return ", ".join(self.host.shown(i) or "someone" for i in ids if i != self.me)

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

