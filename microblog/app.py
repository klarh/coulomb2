"""Owner-side workflow for the microblog app: a thin layer over `coulomb.Repo`.

    app = App(Repo.open("me"))
    app.post("hello #coulomb")
    app.follow(bob_id, "https://bob.example/")
    app.sync()                 # verified, selective
    app.build()                # fold + sign checkpoints
    app.publish(DirTarget("public/"))   # protocol files + rendered site, only changes

Following publishes a `coulomb.follow@1` record (so the follow graph is public
and replicates to your other devices) and subscribes to that account. The
subscription is either the account's whole current state (`ALL`, transferred in
a few packs) or, with `recent_days`, a sliding time window of their posts plus
everything of theirs that targets you (replies, mentions, likes, ...).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from coulomb.box import KEYRING, SEALED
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
from .schema import FOLLOW, LIKE, POST, PROFILE, REPOST, first_oid, link_targets
from .views import make_engine, post_path

DAY_MS = 86_400_000
NOTIFY_RELS = ("reply", "quote", "mention", "like", "repost", "follow")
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

    def _mine(self, map_: str, prefix: bytes, type_: str | None = None) -> list[Entity]:
        out = []
        for k, _ in self.store.range(map_, *prefix_range(prefix), owner=self.me):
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

    def following(self) -> dict[bytes, list[str]]:
        """Accounts I follow (from my public follow records) -> locations."""
        out = {}
        for e in self._mine("links", links_prefix("follow"), FOLLOW):
            for t in link_targets(e.record, "follow"):
                if isinstance(t, bytes) and t != self.me:
                    out[t] = [u for u in e.record.get("locations") or [] if isinstance(u, str)]
        return out

    def follow(self, iid: bytes, location: str, recent_days: int | None = None):
        if iid == self.me:
            raise ValueError("that's you")
        if not location.endswith("/"):
            location += "/"
        if iid not in self.following():
            self.repo.create(schema.follow(iid, [location]))
        self.store.set_meta("microblog.window:" + iid.hex(), recent_days)
        core_follow(self.store, iid, [location], self.selections(iid))

    def unfollow(self, iid: bytes):
        with self.repo.batch():
            for e in self._mine("links", links_prefix("follow", iid), FOLLOW):
                self.repo.delete(e.id)
        if iid in subscriptions(self.store):
            core_unfollow(self.store, iid)

    def selections(self, iid: bytes) -> list[Selection]:
        days = self.store.get_meta("microblog.window:" + iid.hex())
        if days is None:
            return [ALL]
        # day-aligned so the selection (and thus a re-walk) changes at most daily
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (POST, REPOST)]
        sels.append(Selection("time", time_prefix(PROFILE)))
        sels += [Selection("links", links_prefix(rel, self.me)) for rel in NOTIFY_RELS]
        return sels

    def own_selections(self, days: int = 90) -> list[Selection]:
        """What a device starting from a checkpoint (shallow) reads of its own
        identity, so its views of the site aren't empty: the last `days` of
        posts and reposts, and the profile. Older pages show what it holds.
        The personal box and the keyrings come whole (C.B.5: they're small)."""
        since = max(0, (self.repo.clock() - days * DAY_MS) // DAY_MS * DAY_MS)
        sels = [Selection("time", time_prefix(t), ckey(t, since)) for t in (POST, REPOST)]
        return sels + [Selection("time", time_prefix(t)) for t in (PROFILE, KEYRING, SEALED)]

    def sync(self, fetcher: Fetcher | None = None) -> dict:
        """Bring subscriptions in line with my follow records (they may come from
        another of my devices), slide time windows, and sync every source."""
        follows, subs = self.following(), subscriptions(self.store)
        for iid, locs in follows.items():
            sels = self.selections(iid)
            cur = subs.get(iid)
            if locs and (cur is None or [s.to_cbor() for s in cur["selections"]] != [s.to_cbor() for s in sels]):
                core_follow(self.store, iid, cur["locations"] if cur else locs, sels)
        for iid in set(subs) - set(follows):
            core_unfollow(self.store, iid)
        return self.repo.sync(fetcher or self.fetcher)

    # --- reading --------------------------------------------------------------------------

    def timeline(self, n: int = 50) -> list[Entity]:
        """Newest posts and reposts from me and everyone I follow."""
        rows = []
        for t in (POST, REPOST):
            rows += [(k[len(time_prefix(t)):], entity_of_key(k))
                     for k, _ in self.store.range("time", *prefix_range(time_prefix(t)), reverse=True, limit=n)]
        rows.sort(reverse=True)
        out = []
        for _, eid in rows[:n]:
            e = self.store.entity(eid)
            if e and e.live:
                out.append(e)
        return out

    def notifications(self, n: int = 50) -> list[Notification]:
        """Others' replies, quotes, mentions, likes, reposts and follows that
        target me or my posts, newest first."""
        out = []
        for rel in NOTIFY_RELS:
            for k, _ in self.store.range("links", *prefix_range(links_prefix(rel, self.me))):
                eid = entity_of_key(k)
                if owner_of(eid) == self.me:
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

    def view(self, route: list, n: int = 50) -> dict:
        eng = self.engine
        eng.refresh()
        prof = eng.get("microblog.profile@1", self.me)
        out = {"route": route, "title": prof["name"], "heading": None, "profile": self._profile_view(),
               "cards": [], "focus": None, "ancestors": [], "replies": [], "tags": [], "newer": None, "older": None}
        kind = route[0] if route else "home"
        if kind == "home":
            out.update(title="Home", cards=[self.card(e) for e in eng.get("microblog.home@1", n)])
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
            out.update(title="Post", focus=self.card(eid), ancestors=[self.card(e) for e in t["ancestors"]],
                       replies=[self.card(e) for e in t["replies"]])
        elif kind == "tags":
            out.update(title="Tags", heading="Tags", tags=[[t, c] for t, c in eng.get("microblog.tags@1").items()])
        else:
            raise ValueError(f"unknown view {kind!r}")
        return out

    def _profile_view(self) -> dict:
        self.engine.refresh()
        p = self.engine.get("microblog.profile@1", self.me)
        e = self.profile_entity()
        av = e.record.get("avatar") if e and e.record else None
        return {"name": p["name"], "bio": p["bio"] or "", "identity": identity_text(self.me),
                "avatar": object_text(av) if isinstance(av, bytes) else None}

    def card(self, eid: bytes, nested: bool = False) -> dict:
        """One card's data for an app (see `view`)."""
        eng = self.engine
        d = eng.get("microblog.card-data@1", eid)
        out = {"id": object_text(eid), "owner": identity_text(d["owner"]), "state": d["state"],
               "mine": d["owner"] == self.me, "url": self._url(eid)}
        if d["state"] != "ok":
            return out
        out.update(kind=d["kind"], name=d["name"], created=d["created"] or 0,
                   avatar=object_text(self._avatar_id(d["owner"])) if self._avatar_id(d["owner"]) else None)
        if d["kind"] == "repost":
            out["target"] = self.card(d["target"], nested) if d["target"] else None
            return out
        out.update(edited=d["edited"], text=d["text"], tags=d["tags"], reply_name=d["reply_name"],
                   reply_to=object_text(d["reply_to"]) if d["reply_to"] else None,
                   embeds=[{"id": object_text(m["id"]), "alt": m["alt"], "mime": m["mime"],
                            "held": self.store.get_object(m["id"]) is not None} for m in d["embeds"]],
                   quote=self.card(d["quote"], True) if d["quote"] and not nested else None)
        if not nested:
            out["counts"] = eng.get("microblog.counts@1", eid)
            out["liked"] = bool(self._mine("links", links_prefix("like", eid), LIKE))
            out["reposted"] = bool(self._mine("links", links_prefix("repost", eid), REPOST))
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

    def blob(self, oid: bytes) -> bytes | None:
        """An image we hold (ours, or one synced from a followed account)."""
        return self.store.get_object(oid)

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
        return self.repo.publish(target)

    def local_view(self, n: int = 100) -> dict[str, bytes]:
        """Private home timeline as static HTML (never published)."""
        self.engine.refresh()
        return {"index.html": self.engine.get("microblog.timeline@1", n).encode(),
                "style.css": self.engine.get("microblog.static@1", "style.css").encode()}
