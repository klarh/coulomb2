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

from coulomb.ids import ckey, entity_of_key, owner_of, parse_identity, prefix_range
from coulomb.index import Entity, links_prefix, time_prefix
from coulomb.repo import Repo
from coulomb.sync import ALL, Selection, follow as core_follow, subscriptions, unfollow as core_unfollow
from coulomb.transport import Fetcher, HttpFetcher

from . import schema
from .schema import FOLLOW, LIKE, POST, PROFILE, REPOST, first_oid, link_targets
from .views import make_engine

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
                    avatar_mime: str = "image/png") -> bytes:
        """Create or edit (in place: one stable profile entity) the profile.
        Fields left as None keep their current values."""
        cur = self.profile_entity()
        old = cur.record if cur else {}
        av = self.repo.put_blob(avatar) if avatar is not None else old.get("avatar")
        rec = schema.profile(name if name is not None else old.get("name", "anonymous"),
                             bio if bio is not None else old.get("bio"), av)
        if cur is None:
            return self.repo.create(rec)
        self.repo.edit(cur.id, rec)
        return cur.id

    def post(self, text: str, reply_to: bytes | None = None, quote: bytes | None = None,
             images: list[tuple[bytes, str, str]] = ()) -> bytes:
        """Create a post. images: [(bytes, mime, alt)]. Replies inherit the
        parent's thread root when we hold the parent; @c1i… mentions become
        `mention` links."""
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
        embeds = [{"id": self.repo.put_blob(data), "mime": mime, "alt": alt} for data, mime, alt in images]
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
