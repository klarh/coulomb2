"""Aggregation (design C.A): layer 4 of C.L, for a trusted set of identities
that consented.

  * TrustedSet: who an operator's services cover, from pluggable sources
    (an explicit list, k hops of public follows, subscribed lists), minus
    blocks. Only identities whose authority consents (`aggregate`, C.A.1)
    are indexed.
  * Aggregator: the engine the three services share. It reads its members'
    heads (one request each per check, II.13), keeps their index entries
    without the records (pointers only), and reads the public follows and
    list items that sources need. Its stores are used from one thread.
  * Heads (role "heads"): a head relay. It keeps no content: each member's
    latest verified head and a bounded log of changes. Readers verify every
    head as if they had fetched it (`relay_sync`).
  * Query (role "query"): answers across the set with pointers (skeletons):
    replies, quotes, reactions, mentions, tags, a timeline. Readers fetch
    the content from a cache or the author.
  * Cache (role "cache"): serves members' immutable files by hash, for
    those whose consent is "serve"; media only if the operator allows it.
    Objects are checked against the origin again after their owner's head
    changes, or hourly, so deletions are followed.

Lists (C.A.4) and labels (C.A.5) are records of their own: `list_record`,
`list_item`, `label`; `labels_for` reads the labels a store holds.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import layout
from .checkpoint import CheckpointError, SiblingCheckpoint, verify_checkpoint
from .codec import decode, encode
from .ids import (
    b32,
    entity_of_key,
    identity_text,
    is_oid,
    object_id,
    parse_identity,
    prefix_range,
    split_oid,
    unb32,
)
from .index import links_prefix, time_prefix
from .services import Service, ServiceError, now_ms, op
from .store import Store
from .sync import (
    Selection,
    SyncError,
    check_head,
    follow,
    subscriptions,
    sync_source,
    unfollow,
)
from .transport import FetchError

CHECK_EVERY_MS = 10 * 60_000  # how often members' heads are checked (pings come sooner)
MEMBERS_EVERY_MS = 3_600_000  # how often the trusted set is worked out again
HEADS_WINDOW_MS = 7 * 86_400_000  # the head relay's log of changes
CHANGES_MAX = 500  # heads in one answer
PING_EVERY_MS = 10_000  # per member
PING_WAITS_S = (20, 40, 80, 160, 320)  # a ping naming a head not served yet (a Pages build): looked again after these
WAKE_EVERY_S = 5  # the relay's watchers are woken at most this often (a change meanwhile: at the end of it)
HEAD_WATCHERS_MAX = 4096  # wake tokens a head relay keeps (servers reading it)
QUERY_MAX = 100
SET_MAX = 10_000
REVALIDATE_MS = 3_600_000  # a cached object is checked against its origin again after this
CACHE_TTL_MS = 30 * 86_400_000
CACHE_FILE_MAX = 1024 * 1024
CACHE_MEDIA_MAX = 8 * 1024 * 1024
DIRECT_EVERY_MS = 3_600_000  # readers using a relay still check each source directly this often

POST_TYPE = "coulomb.microblog.post@1"
PHOTO_TYPE = "coulomb.gallery.photo@1"
SEARCHED = (POST_TYPE, PHOTO_TYPE)  # (what full-text search indexes: posts' text, picture posts' captions)
LIST = "coulomb.list@1"
LISTITEM = "coulomb.listitem@1"
LABEL = "coulomb.label@1"
PURPOSES = ("trust", "curate", "starter", "mute", "block")
REPORT = "coulomb.report@1"  # sent through the inbox, encrypted (C.A.6)
REASONS = ("spam", "abuse", "sexual", "violence", "illegal", "other")
# what a client does with a label value (C.A.5), strongest first; unknown values are shown
ACTIONS = ("hide", "warn", "blur", "show")
DEFAULT_ACTIONS = {"!hide": "hide", "!takedown": "hide", "spam": "hide", "!warn": "warn", "sexual": "blur",
                   "nudity": "blur", "porn": "blur", "graphic": "blur", "gore": "blur"}
DROP = ("!takedown",)  # label values that drop a subject from services, by default


# --- lists and labels (C.A.4, C.A.5) --------------------------------------------------------


def list_record(name: str, purpose: str, about: str | None = None) -> dict:
    if purpose not in PURPOSES:
        raise ValueError(f"a list's purpose is one of {', '.join(PURPOSES)}")
    if not isinstance(name, str) or not 0 < len(name) <= 200:
        raise ValueError("a list needs a name")
    rec = {"type": LIST, "name": name, "purpose": purpose}
    if about:
        rec["about"] = str(about)[:1000]
    return rec


def list_item(list_id: bytes, subject: bytes, location: str | None = None, note: str | None = None) -> dict:
    """An item of a list: `subject` is an identity, an entity or a blob id;
    `location`: where an identity lives (so a reader of the list can follow)."""
    if not is_oid(list_id) or not isinstance(subject, bytes):
        raise ValueError("a list item names its list and a subject")
    rec = {"type": LISTITEM, "links": [["listitem", list_id]], "list": list_id, "subject": subject}
    if location:
        rec["location"] = location if location.endswith("/") else location + "/"
    if note:
        rec["note"] = str(note)[:500]
    return rec


def label(subject: bytes, value: str, neg: bool = False, note: str | None = None) -> dict:
    if not isinstance(subject, bytes) or not isinstance(value, str) or not 0 < len(value) <= 64:
        raise ValueError("a label names a subject and a value")
    rec = {"type": LABEL, "links": [["label", subject]], "subject": subject, "value": value}
    if neg:
        rec["neg"] = True
    if note:
        rec["note"] = str(note)[:500]
    return rec


def report(subject: bytes, reason: str, note: str | None = None) -> dict:
    """A report to a labeler or moderator, sent with `dm.send` (encrypted)."""
    if not isinstance(subject, bytes) or reason not in REASONS:
        raise ValueError(f"a report names a subject and a reason ({', '.join(REASONS)})")
    rec = {"type": REPORT, "subject": subject, "reason": reason}
    if note:
        rec["note"] = str(note)[:1000]
    return rec


def strongest(actions) -> str | None:
    """The strongest of some actions (ACTIONS order), or None."""
    have = set(actions)
    got = [a for a in ACTIONS if a in have]
    return got[0] if got else None


def labeled(store: Store, labelers, values) -> set[bytes]:
    """Subjects that any of `labelers` labels with any of `values` (in
    force: a later `neg` from the same labeler cancels)."""
    state: dict[tuple[bytes, bytes, str], bool] = {}
    for who in labelers:
        for eid, rec in sorted(_records(store, links_prefix("label"), owner=who, rtype=LABEL),
                               key=lambda x: x[0]):
            subject, value = rec.get("subject"), rec.get("value")
            if isinstance(subject, bytes) and value in values:
                key = (who, subject, value)
                state[key] = state.get(key, True) and not rec.get("neg")
    return {subject for (_, subject, _), on in state.items() if on}


def _records(store: Store, prefix: bytes, owner: bytes | None = None, rtype: str | None = None):
    """(entity id, record) of the live entities under a `links` prefix."""
    for k, _ in store.range("links", *prefix_range(prefix), owner=owner):
        e = store.entity(entity_of_key(k))
        if e is not None and e.live and isinstance(e.record, dict) and (rtype is None or e.record.get("type") == rtype):
            yield e.id, e.record


def labels_for(store: Store, subject: bytes, labelers=None) -> dict[str, list[bytes]]:
    """{value: [labelers]} of the labels on `subject` this store holds (from
    `labelers` only, if given); a `neg` label from the same labeler cancels
    its label."""
    got: dict[tuple[bytes, str], bool] = {}
    for eid, rec in _records(store, links_prefix("label", subject), rtype=LABEL):
        if rec.get("subject") != subject:
            continue  # (an identity's prefix also covers its objects' ids)
        who = split_oid(eid)[0]
        if labelers is not None and who not in labelers:
            continue
        key = (who, rec.get("value"))
        got[key] = got.get(key, True) and not rec.get("neg")
    out: dict[str, list[bytes]] = {}
    for (who, value), on in sorted(got.items()):
        if on and isinstance(value, str):
            out.setdefault(value, []).append(who)
    return out


def list_members(store: Store, list_id: bytes) -> dict[bytes, list[str]]:
    """{subject: [location]} of a list's items this store holds."""
    out: dict[bytes, list[str]] = {}
    for _, rec in _records(store, links_prefix("listitem", list_id), owner=split_oid(list_id)[0], rtype=LISTITEM):
        subject = rec.get("subject")
        if isinstance(subject, bytes) and rec.get("list") == list_id:
            out[subject] = [rec["location"]] if isinstance(rec.get("location"), str) else []
    return out


# --- the trusted set (C.A.2) ----------------------------------------------------------------


@dataclass
class TrustedSet:
    """Who an operator's services cover. Sources: `explicit` [(iid,
    [locations])]; `hops` {"seeds": [(iid, [locations])], "k": n} (public
    follows only); `lists` [(list entity id, [owner's locations])]. Minus
    `blocks`, the items of `block_lists`, and whatever `labelers` [(iid,
    [locations])] label with a value in `drop` (identities leave the set;
    entities and blob digests are refused); at most `max_members`."""

    explicit: list = field(default_factory=list)
    hops: dict | None = None
    lists: list = field(default_factory=list)
    blocks: set = field(default_factory=set)
    max_members: int = SET_MAX
    block_lists: list = field(default_factory=list)
    labelers: list = field(default_factory=list)
    drop: tuple = DROP
    local: object = None  # () -> [(iid, [locations])]: this server's own sites (the content host)
    followed: object = None  # () -> [(iid, [locations])]: others' sites accounts here follow (the head relay's
    # alone, and only those naming this relay in their identity: `coulomb.heads` among its services)

    def describe(self) -> dict:
        """What the services say they cover (in /.well-known/coulomb.json)."""
        out: dict = {"explicit": [identity_text(i) for i, _ in self.explicit]}
        if self.local is not None:
            out["local"] = True
        if self.followed is not None:
            out["followed"] = True
        if self.hops:
            out["hops"] = {"seeds": [identity_text(i) for i, _ in self.hops["seeds"]], "k": self.hops["k"]}
        if self.lists:
            out["lists"] = [b32(lid) for lid, _ in self.lists]
        if self.block_lists:
            out["block_lists"] = [b32(lid) for lid, _ in self.block_lists]
        if self.labelers:
            out["labelers"] = [identity_text(i) for i, _ in self.labelers]
            out["drop"] = list(self.drop)
        out["max"] = self.max_members
        return out

    @classmethod
    def parse(cls, explicit=(), seeds=(), k: int = 0, lists=(), blocks=(), max_members: int = SET_MAX,
              block_lists=(), labelers=(), drop=DROP):
        """From command-line forms: "ID=URL" (explicit, seeds, labelers),
        "LISTID=URL" (a list, at its owner's location), "ID" (blocks)."""
        def pair(s: str):
            ident, _, url = s.partition("=")
            return parse_identity(ident.strip()), [url.strip()] if url.strip() else []

        def lists_of(items):
            out = []
            for s in items:
                lid, _, url = s.partition("=")
                out.append((unb32(lid.strip()), [url.strip()] if url.strip() else []))
            return out

        return cls([pair(s) for s in explicit], {"seeds": [pair(s) for s in seeds], "k": k} if seeds else None,
                   lists_of(lists), {parse_identity(b.strip()) for b in blocks}, max_members, lists_of(block_lists),
                   [pair(s) for s in labelers], tuple(drop) or DROP)


# --- the engine ---------------------------------------------------------------------------


class Aggregator:
    """What the head relay, the query service and the cache share: the
    trusted set, its members' verified heads and index entries (no
    records), and the follows and list items its sources need. Two stores,
    both used from one thread (`run`): `index` (members' heads and index
    entries) and `graph` (follows and list items, with their records)."""

    def __init__(self, trusted: TrustedSet, fetcher, path: str | Path | None = None, clock=now_ms,
                 check_every_ms: int = CHECK_EVERY_MS, cache_media: bool = False, blocked_hashes=(), search=None):
        self.trusted, self.fetcher, self.clock = trusted, fetcher, clock
        self.path = Path(path) if path else None
        self.check_every_ms, self.cache_media = check_every_ms, cache_media
        self.blocked = set(blocked_hashes)
        self.search = search  # a search.SearchIndex (full-text search, behind --search), or None
        self._pruned_at = None
        self.label_blocked: set[bytes] = set()  # subjects labeled with a drop value (C.A.6)
        self.blocked_members: set[bytes] = set()
        self.mod = None  # this server's moderation (see `moderate`)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aggregate")
        self._stores: tuple[Store, Store] | None = None
        self.members: dict[bytes, list[str]] = {}
        self.indexed: set[bytes] = set()  # members whose consent was seen
        self.serving: set[bytes] = set()  # members whose consent is "serve"
        self._members_at = None
        self.heads: Heads | None = None
        self.relay_key: bytes | None = None  # (the head relay's key: what identities naming it list)
        self.local_ids: set[bytes] = set()  # (members hosted here: relayed whatever their consent)
        self.relay_only: set[bytes] = set()  # (members only because accounts here follow them: relayed if they name it)
        self.unnamed: dict[bytes, int] = {}  # (of those, ones that didn't name it: not asked again for an hour)
        self.on_head: list = []  # f(iid): a member's head changed (the web front end wakes its followers)
        self.query = False  # (whether a query service needs members' index entries)
        self.followers_min = 0  # (the head relay: how many accounts here follow a site elsewhere that names it)
        self.errors: dict[bytes, str] = {}
        self._stop = threading.Event()

    def moderate(self, mod) -> None:
        """Follow this server's decisions: what's withheld isn't indexed,
        searched, cached or served; suspended and blocked identities aren't
        members (from the next refresh, which a decision brings forward)."""
        self.mod = mod

        def decided(d, on):
            if d["kind"] == "object":
                (self.label_blocked.add if on else self.label_blocked.discard)(d["subject"])
            self._members_at = None
        mod.on_decision.append(decided)

    # (the stores belong to the pool's one thread)
    def run(self, fn, *a):
        return self.pool.submit(lambda: fn(*a)).result()

    def submit(self, fn, *a):
        try:
            return self.pool.submit(lambda: fn(*a))
        except RuntimeError:  # closed
            return None

    @property
    def index(self) -> Store:
        return self._open()[0]

    @property
    def graph(self) -> Store:
        return self._open()[1]

    def _open(self) -> tuple[Store, Store]:
        if self._stores is None:
            if self.path:
                from .files import DirFiles

                p = self.path
                for n in ("index", "graph"):
                    (p / n).mkdir(parents=True, exist_ok=True)
                self._stores = tuple(Store(str(p / n / "index.sqlite"), files=DirFiles(p / n / "files"),
                                           cache=DirFiles(p / n / "cache")) for n in ("index", "graph"))
            else:
                self._stores = (Store(), Store())
        return self._stores

    def close(self):
        self._stop.set()
        self.pool.shutdown(wait=False)

    # --- members ------------------------------------------------------------------------------

    def refresh_members(self, force: bool = False) -> dict[bytes, list[str]]:
        """Work out the trusted set again (hourly, or `force`). On the pool's thread."""
        now = self.clock()
        if not force and self._members_at is not None and now - self._members_at < MEMBERS_EVERY_MS:
            return self.members
        t, out = self.trusted, {}
        blocks = set(t.blocks)
        for lid, locs in t.block_lists:
            blocks |= set(self._list_items(lid, locs))
        dropped: set[bytes] = set()
        if t.labelers:
            for iid, locs in t.labelers:
                self._read_graph(iid, locs, links_prefix("label"))
            dropped = labeled(self.graph, [i for i, _ in t.labelers], set(t.drop))
        if self.mod is not None:  # (this server's own decisions: coulomb.moderation)
            blocks |= self.mod.identities_not_carried()
            dropped |= self.mod.objects_withheld()
        blocks |= dropped
        self.label_blocked = dropped
        self.blocked_members = blocks

        def add(iid: bytes, locs) -> bool:
            if iid in blocks or len(out) >= t.max_members:
                return False
            if iid not in out or not out[iid] and locs:
                out[iid] = list(locs)
            return True

        for iid, locs in t.explicit:
            add(iid, locs)
        local = list(t.local()) if t.local is not None else []
        for iid, locs in local:
            add(iid, locs)
        self.local_ids = {iid for iid, _ in local}
        if t.hops:
            frontier = list(t.hops["seeds"])
            for iid, locs in frontier:
                add(iid, locs)
            for _ in range(max(0, int(t.hops.get("k", 0)))):
                nxt = []
                for iid, locs in frontier:
                    for fid, flocs in self._public_follows(iid, locs).items():
                        if fid not in out and flocs and add(fid, flocs):
                            nxt.append((fid, flocs))
                frontier = nxt
        for lid, locs in t.lists:
            for sid, slocs in self._list_items(lid, locs).items():
                if slocs:
                    add(sid, slocs)
        chosen = set(out)
        for iid, locs in (t.followed() if t.followed is not None else []):
            add(iid, locs)
        self.relay_only = set(out) - chosen
        gone = set(self.members) - set(out)
        for iid in gone:
            self._forget(iid)
        self.members, self._members_at = out, now
        return out

    def relays(self, iid: bytes, auth) -> bool:
        """Whether the head relay carries `iid`: hosted here, or its identity names this relay."""
        return iid in self.local_ids or (self.relay_key is not None and any(
            s.get("kind") == "coulomb.heads" and s.get("key") == self.relay_key for s in auth.services))

    def asked_lately(self, iid: bytes) -> bool:
        """A member only followed here, found not to name this relay within the hour: left alone."""
        at = self.unnamed.get(iid)
        return at is not None and 0 <= self.clock() - at < MEMBERS_EVERY_MS

    def _read_graph(self, iid: bytes, locs, prefix: bytes):
        """Follow `iid` in the graph store with one more `links` selection
        (records included) and read it."""
        g = self.graph
        sub = subscriptions(g).get(iid)
        sels = list(sub["selections"]) if sub else []
        if not any(s.map == "links" and s.prefix == prefix for s in sels):
            sels.append(Selection("links", prefix))
            follow(g, iid, list(locs) or (sub["locations"] if sub else []), sels)
        try:
            sync_source(g, iid, self.fetcher)
        except (SyncError, FetchError, ValueError) as e:
            self.errors[iid] = str(e)

    def _public_follows(self, iid: bytes, locs) -> dict[bytes, list[str]]:
        self._read_graph(iid, locs, links_prefix("follow"))
        out = {}
        for _, rec in _records(self.graph, links_prefix("follow"), owner=iid):
            target = next((t for r, t in rec.get("links", []) if r == "follow"), None)
            locations = [u for u in rec.get("locations") or [] if isinstance(u, str)]
            if isinstance(target, bytes):
                out[target] = locations
        return out

    def _list_items(self, lid: bytes, locs) -> dict[bytes, list[str]]:
        self._read_graph(split_oid(lid)[0], locs, links_prefix("listitem", lid))
        return list_members(self.graph, lid)

    def _forget(self, iid: bytes):
        if self.search is not None:
            self.search.forget_owner(iid)
        self.indexed.discard(iid)
        self.serving.discard(iid)
        if iid in subscriptions(self.index):
            unfollow(self.index, iid)
        if self.heads is not None:
            self.heads.drop(iid)

    # --- checking heads ---------------------------------------------------------------------

    def check(self, iid: bytes) -> bool:
        """Check a member's head (on the pool's thread); True if it changed.
        A member without consent is forgotten."""
        locs = self.members.get(iid)
        if locs is None:
            return False
        store = self.index
        try:
            auth, cp, cpd, _ = check_head(store, iid, self.fetcher, locs)
        except SiblingCheckpoint:
            return False
        except (SyncError, FetchError, ValueError) as e:
            self.errors[iid] = str(e)
            return False
        self.errors.pop(iid, None)
        relayed = self.relays(iid, auth)
        if iid in self.relay_only and not relayed:
            self.unnamed[iid] = self.clock()
            self._forget(iid)
            return False
        self.unnamed.pop(iid, None)
        index = auth.allows("index") and iid not in self.relay_only
        if not (index or relayed):
            self._forget(iid)
            return False
        if index:
            self.indexed.add(iid)
            (self.serving.add if auth.allows("serve") else self.serving.discard)(iid)
        else:  # (relayed only: its head, which its own site serves anyway; nothing indexed or kept)
            self.indexed.discard(iid)
            self.serving.discard(iid)
        last = store.latest_checkpoint(iid, "mine")[1]
        changed = last != cpd
        if changed:
            store.save_checkpoint(cp, cpd)
            if self.heads is not None:
                self.heads.record(iid, cp, cpd)
            for f in list(self.on_head):
                try:
                    f(iid)
                except Exception as e:  # noqa: BLE001 -- a listener's trouble isn't the check's
                    print(f"aggregate: {e}", flush=True)
        if self.query and index:
            if iid not in subscriptions(store):
                follow(store, iid, list(auth.locations) or list(locs),
                       [Selection("time", b""), Selection("links", b"")])
                changed = True
            if changed or store.get_meta("sub_cp:" + iid.hex()) != cpd:
                try:
                    rep = sync_source(store, iid, self.fetcher, payloads=False, head=encode(cp))
                except (SyncError, FetchError, ValueError) as e:
                    self.errors[iid] = str(e)
                else:
                    if self.search is not None:
                        self._note_for_search(iid, rep)
        return changed

    def _note_for_search(self, iid: bytes, rep):
        """Posts (and picture posts: SEARCHED) that appeared or changed wait to be indexed;
        gone ones leave."""
        store, s = self.index, self.search
        ranges = [prefix_range(time_prefix(t)) for t in SEARCHED]
        for eid in [*rep.deleted, *rep.dropped]:
            s.remove(eid)
        for eid in [*rep.added, *rep.updated]:
            e = store.entity(eid)
            is_post = any(store.q1("SELECT 1 FROM sub_keys WHERE source=? AND entity=? AND key>=? AND key<? LIMIT 1",
                                   iid, eid, lo, hi) is not None for lo, hi in ranges)
            if e is not None and e.live and is_post:
                s.want(eid, iid, e.entry.get("c"))
            else:
                s.remove(eid)

    def fill_search(self) -> int:
        """Fetch up to a round's budget of waiting posts and index them (on
        the pool's thread); hourly, enforce the caps. Returns how many."""
        from .sync import RECORD_MAX, fetch_object

        s, store, done = self.search, self.index, 0
        for eid, owner, created in s.take():
            e = store.entity(eid)
            locs = self.members.get(owner)
            if e is None or not e.live or not locs or owner not in self.indexed or eid in self.label_blocked:
                s.skip(eid)
                continue
            try:
                data = fetch_object(self.fetcher, locs[0], e.entry["v"], "record", RECORD_MAX)
            except (SyncError, FetchError):
                continue  # (tried again next round)
            rec = decode(data) if data is not None else None
            if isinstance(rec, dict) and rec.get("type") in SEARCHED and isinstance(rec.get("text"), str):
                s.add(eid, owner, created, rec["text"], rec["type"])
                done += 1
            else:
                s.skip(eid)
        now = self.clock()
        if self._pruned_at is None or now - self._pruned_at >= MEMBERS_EVERY_MS:
            s.prune()
            self._pruned_at = now
        return done

    def check_all(self) -> list[bytes]:
        """One round: the trusted set (if due), then every member's head.
        Returns the members whose head changed."""
        def go():
            was = self._members_at
            self.refresh_members()
            hourly = self._members_at != was  # (sites hosted here tell us as they publish (`hint`): checked hourly)
            out = [iid for iid in list(self.members)
                   if (hourly or iid not in self.local_ids) and not self.asked_lately(iid) and self.check(iid)]
            if self.search is not None:
                self.fill_search()
            return out
        changed = self.run(go)
        if changed and self.heads is not None:
            self.heads.wake()
        return changed

    def hint(self, iid: bytes, wait: bool = False):
        """`iid` may have published (a site of this server's): check its head
        soon, working out the set again first if it isn't a member yet."""
        def go():
            if iid not in self.members:
                self.refresh_members(force=True)
            if self.check(iid) and self.heads is not None:
                self.heads.wake()
        if wait:
            self.run(go)
        else:
            self.submit(go)

    def start(self):
        """Check members in the background, every `check_every_ms`."""
        def loop():
            while not self._stop.is_set():
                try:
                    self.check_all()
                except Exception as e:  # noqa: BLE001 -- a bad round doesn't stop the next
                    print(f"aggregate: {e}", flush=True)
                self._stop.wait(self.check_every_ms / 1000)
        threading.Thread(target=loop, name="aggregate-loop", daemon=True).start()

    def describe(self) -> dict:
        out = {**self.trusted.describe(), "indexed": len(self.indexed)}
        if self.search is not None:
            out["search"] = self.search.describe()
        return out


# --- the head relay (C.A.3, 1) --------------------------------------------------------------


class Heads(Service):
    """A head relay: members' latest verified heads and a log of changes,
    no content. ops: changes(cursor), head(iid), ping(iid), watch(wake),
    info."""

    kind = "heads"
    NS = "heads"

    def __init__(self, key, agg: Aggregator, kv=None, clock=now_ms, net=None):
        super().__init__(key, kv, clock, net)
        self.agg = agg
        agg.heads = self
        agg.relay_key = key.public
        self._lock = threading.Lock()
        self._waking = False  # (a wake-up is due at the end of the window: WAKE_EVERY_S)
        self._woke_at = 0.0
        self.awaited: dict[bytes, int] = {}  # member -> the seq a ping named, not seen yet
        self.later = _later  # (delay seconds, fn): tests run them at once

    def record(self, iid: bytes, cp: dict, cpd: bytes):
        with self._lock:
            self.kv.putc(self.NS, "h/" + iid.hex(), {"cp": encode(cp), "d": cpd, "at": self.clock()})
            n = int(self.kv.getc(self.NS, "n") or 0) + 1
            while not self.kv.add(self.NS, f"log/{n:016d}", encode({"iid": iid}), HEADS_WINDOW_MS):
                n += 1
            self.kv.putc(self.NS, "n", n)

    def drop(self, iid: bytes):
        self.kv.delete(self.NS, "h/" + iid.hex())

    def wake(self):
        """Wake whoever watches (servers reading this relay): at most every WAKE_EVERY_S, a
        change within that going out at its end."""
        import time

        with self._lock:
            if self._waking:
                return
            wait = self._woke_at + WAKE_EVERY_S - time.monotonic()
            if wait > 0:
                self._waking = True
            else:
                self._woke_at = time.monotonic()
        if wait > 0:
            self.later(wait, self._wake_now)
        else:
            self._wake_all(self.NS, "w/")

    def _wake_now(self):
        import time

        with self._lock:
            self._waking, self._woke_at = False, time.monotonic()
        self._wake_all(self.NS, "w/")

    @op
    def changes(self, req):
        """{cursor, heads, reset}: every member head that changed after
        `cursor` (0, or one older than the log: every head, with reset)."""
        cursor = req["args"].get("cursor", 0)
        if not isinstance(cursor, int) or cursor < 0:
            raise ServiceError("bad cursor")
        first = self.kv.scan(self.NS, "log/", limit=1)
        newer = self.kv.scan(self.NS, "log/", after=f"log/{cursor:016d}")
        top = int(newer[-1][0][4:]) if newer else max(cursor, int(self.kv.getc(self.NS, "n") or 0))
        oldest = int(first[0][0][4:]) if first else top + 1
        reset = cursor == 0 or oldest > cursor + 1  # (new, or older than the log: every head)
        if reset:
            iids = [bytes.fromhex(k[2:]) for k, _ in self.kv.scanc(self.NS, "h/")]
        else:
            iids = list(dict.fromkeys(decode(v)["iid"] for _, v in newer))
        heads = []
        for iid in iids[:CHANGES_MAX]:
            h = self.kv.getc(self.NS, "h/" + iid.hex())
            if h is not None:
                heads.append(h["cp"])
        return {"cursor": top, "heads": heads, "reset": reset}

    @op
    def head(self, req):
        iid = req["args"].get("iid")
        h = self.kv.getc(self.NS, "h/" + iid.hex()) if isinstance(iid, bytes) else None
        return {"head": h["cp"] if h else None, "indexed": iid in self.agg.indexed}

    @op
    def ping(self, req):
        """A member published: check its head soon (rate-limited). `seq`: the head it published,
        which its host may not serve yet (a GitHub Pages build takes a minute or so): looked for
        again a few times (PING_WAITS_S) until it's there."""
        iid, seq = req["args"].get("iid"), req["args"].get("seq")
        agg = self.agg
        if not isinstance(iid, bytes) or agg.asked_lately(iid) or not (seq is None or isinstance(seq, int)):
            return False
        new = iid not in agg.members  # (followed here since the set was last worked out, perhaps)
        if new and not (agg.trusted.followed is not None and any(i == iid for i, _ in agg.trusted.followed())):
            return False
        if seq is not None:
            with self._lock:
                if iid in self.awaited:  # (being looked for already: the newer seq is what's looked for now)
                    self.awaited[iid] = max(self.awaited[iid], seq)
                    return True
        if not self.kv.add(self.NS, "ping/" + iid.hex(), b"", PING_EVERY_MS):
            return False
        if seq is not None:
            with self._lock:
                self.awaited[iid] = seq
        self.agg.submit(self._look, iid, new, 0)
        return True

    def _look(self, iid: bytes, new: bool, tries: int):
        """(The aggregator's thread.) Check a pinged member's head now, past caches; if the seq
        it named isn't there yet, again later."""
        from .transport import fresh

        agg = self.agg
        if new:
            agg.refresh_members(force=True)
        with fresh():  # (whatever the host said about caching its head: it says it changed)
            if agg.check(iid):
                self.wake()
        with self._lock:
            want = self.awaited.get(iid)
            if want is None:
                return
            cp = agg.index.latest_checkpoint(iid, "mine")[0]
            if (cp is not None and cp["seq"] >= want) or tries >= len(PING_WAITS_S) or iid not in agg.members:
                del self.awaited[iid]
                return
        self.later(PING_WAITS_S[tries], lambda: agg.submit(self._look, iid, False, tries + 1))

    @op
    def watch(self, req):
        return self._watch(self.NS, "w/", req["args"].get("wake"), most=HEAD_WATCHERS_MAX)

    @op
    def info(self, req):
        return self.agg.describe()


def _later(delay: float, fn):
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()


# --- the query service (C.A.3, 2) ------------------------------------------------------------


class Query(Service):
    """Answers across the trusted set with pointers: [{entity, owner,
    entry, cp, locations}], newest first, paged with `before` (the last
    answer's `next`). ops: replies(target), quotes(target),
    reactions(target), mentions(iid), tag(tag), timeline(type), info.
    The content comes from a cache or the author; looking it up verifies it."""

    kind = "query"

    def __init__(self, key, agg: Aggregator, kv=None, clock=now_ms, net=None):
        super().__init__(key, kv, clock, net)
        self.agg = agg
        agg.query = True

    def _answer(self, map_: str, prefix: bytes, req, source: bytes | None = None) -> dict:
        a = req["args"]
        before, n, proofs = a.get("before"), a.get("n", 50), bool(a.get("proof"))
        if before is not None and not isinstance(before, bytes):
            raise ServiceError("bad cursor")
        n = max(1, min(int(n), QUERY_MAX))

        def go():
            store = self.agg.index
            lo, hi = prefix_range(prefix)
            if before is not None and lo <= before and (hi is None or before < hi):
                hi = before
            sel = {iid: [i for i, s in enumerate(sub["selections"]) if s.map == map_]
                   for iid, sub in subscriptions(store).items() if iid in self.agg.indexed}
            out, last, more = [], None, False
            while not more:
                where = "key>=?" + (" AND key<?" if hi is not None else "") + (" AND source=?" if source else "")
                args = [lo, *([hi] if hi is not None else []), *([source] if source else [])]
                rows = store.q(f"SELECT source, sel, key, value, entity FROM sub_keys WHERE {where} "
                               "ORDER BY key DESC LIMIT ?", *args, 4 * n)
                for src, s, key, value, eid in rows:
                    hi = key  # (the next batch starts below it)
                    if s not in sel.get(src, ()) or eid in self.agg.label_blocked:
                        continue
                    if len(out) == n:
                        more = True
                        break
                    env = store.envelope(src)
                    cpd = store.get_meta("sub_cp:" + src.hex())
                    item = {"entity": eid, "owner": src, "entry": decode(value), "map": map_, "key": key, "cp": cpd,
                            "locations": list(env["auth"]["locations"]) if env else []}
                    if proofs:
                        item["proof"] = self._proof(store, src, cpd, map_, key)
                    out.append(item)
                    last = key
                if len(rows) < 4 * n:
                    break
            return {"items": out, "next": last if more else None}
        return self.agg.run(go)

    @op
    def search(self, req):
        """Posts whose text has every term (newest first), if this service
        searches (--search): pointers, like every answer. `type`: picture posts
        (their captions) instead of posts: one of SEARCHED."""
        from .search import SearchError

        s = self.agg.search
        if s is None:
            raise ServiceError("this service doesn't search")
        a = req["args"]
        n = max(1, min(int(a.get("n", 50)), QUERY_MAX))
        t = a.get("type", POST_TYPE)
        if t not in SEARCHED:
            raise ServiceError("this service searches " + ", ".join(SEARCHED))
        try:
            s.limit()

            def go():
                found, nxt = s.search(a.get("q", ""), n, a.get("before"), t, untyped=t == POST_TYPE)
                store, out = self.agg.index, []
                for eid, owner, _ in found:
                    e = store.entity(eid)
                    if e is None or not e.live or owner not in self.agg.indexed or eid in self.agg.label_blocked:
                        continue
                    env = store.envelope(owner)
                    out.append({"entity": eid, "owner": owner, "entry": e.entry,
                                "locations": list(env["auth"]["locations"]) if env else []})
                return {"items": out, "next": nxt}
            return self.agg.run(go)
        except SearchError as e:
            raise ServiceError(str(e)) from None

    @op
    def author(self, req):
        """One member's posts (or another record type, e.g. their profile), newest first."""
        iid, t = req["args"].get("iid"), req["args"].get("type", "coulomb.microblog.post@1")
        if not isinstance(iid, bytes) or not isinstance(t, str):
            raise ServiceError("bad request")
        return self._answer("time", time_prefix(t), req, source=iid)

    @staticmethod
    def _proof(store: Store, source: bytes, cpd, map_: str, key: bytes) -> dict | None:
        """{"cp": the signed checkpoint, "nodes": the tree path to `key`}:
        what `verify_pointer` checks against the owner's authority."""
        from . import tree

        cp = store.checkpoint_by_digest(cpd) if cpd else None
        if cp is None or map_ not in cp["roots"]:
            return None
        seen: set = set()
        try:
            tree.get(cp["roots"][map_], key, lambda d: store.fetch_node(d, source, remote=False), seen)
        except tree.TreeError:
            return None
        return {"cp": encode(cp), "nodes": [store.fetch_node(d, source, remote=False) for d in sorted(seen)]}

    @op
    def replies(self, req):
        return self._answer("links", links_prefix("reply", req["args"]["target"]), req)

    @op
    def quotes(self, req):
        return self._answer("links", links_prefix("quote", req["args"]["target"]), req)

    @op
    def reactions(self, req):
        return self._answer("links", links_prefix("react", req["args"]["target"]), req)

    @op
    def linked(self, req):
        """What links to `target` by `rel` (any part's relation, e.g. a gallery's comments
        on a picture post: "gallery.on"), newest first: pointers, like every answer."""
        a = req["args"]
        rel, target = a.get("rel"), a.get("target")
        if not isinstance(rel, str) or not rel or len(rel) > 100 or not isinstance(target, (bytes, str)):
            raise ServiceError("bad request")
        return self._answer("links", links_prefix(rel, target), req)

    @op
    def mentions(self, req):
        return self._answer("links", links_prefix("mention", req["args"]["iid"]), req)

    @op
    def tag(self, req):
        t = req["args"]["tag"]
        if not isinstance(t, str):
            raise ServiceError("bad tag")
        return self._answer("links", links_prefix("tag", t.lower()), req)

    @op
    def timeline(self, req):
        t = req["args"].get("type", "coulomb.microblog.post@1")
        if not isinstance(t, str):
            raise ServiceError("bad type")
        return self._answer("time", time_prefix(t), req)

    @op
    def info(self, req):
        return self.agg.describe()


# --- the cache (C.A.3, 3) -------------------------------------------------------------------


class Cache(Service):
    """Members' immutable files by hash, for those who consented to "serve":
    GET /c/<identity>/<path>. Objects are checked against their origin
    again after the owner's head changed, or hourly; a file the origin no
    longer has goes. Blobs (media) only with `cache_media`."""

    kind = "cache"
    NS = "cache"

    def __init__(self, key, agg: Aggregator, kv=None, clock=now_ms, net=None):
        super().__init__(key, kv, clock, net)
        self.agg = agg

    @op
    def info(self, req):
        return {**self.agg.describe(), "media": self.agg.cache_media}

    def serve(self, path: str) -> tuple[int, dict, bytes]:
        ident, _, rel = path.partition("/")
        try:
            iid = parse_identity(ident)
        except ValueError:
            return 404, {}, b""
        if not rel.startswith(layout.ROOT) or layout.is_mutable(rel) or ".." in rel.split("/"):
            return 404, {}, b""
        if iid not in self.agg.serving:
            return 404, {}, b""
        key = f"f/{iid.hex()}/{rel}"
        hit = self.kv.getc(self.NS, key)
        now = self.clock()
        kind = "node" if rel.startswith(layout.ROOT + "n/") else "obj" if rel.startswith(layout.ROOT + "o/") else "file"
        stale = hit is not None and kind == "obj" and (
            now - hit["checked"] > REVALIDATE_MS or hit["checked"] < self._changed_at(iid))
        if hit is None or stale:
            data = self._fetch(iid, rel, kind)
            if data is None:
                self.kv.delete(self.NS, key)
                return 404, {}, b""
            hit = {"data": data, "checked": now}
            self.kv.putc(self.NS, key, hit, CACHE_TTL_MS)
        return 200, {"Content-Type": layout.content_type(rel), "Cache-Control": layout.cache_control(rel)}, hit["data"]

    def _changed_at(self, iid: bytes) -> int:
        h = self.agg.heads.kv.getc(Heads.NS, "h/" + iid.hex()) if self.agg.heads else None
        return h["at"] if h else 0

    def _fetch(self, iid: bytes, rel: str, kind: str) -> bytes | None:
        from .tree import node_digest

        for loc in self.agg.members.get(iid) or []:
            try:
                data = self.agg.fetcher.get(loc + rel)
            except FetchError:
                continue
            if not isinstance(data, bytes):
                continue
            if len(data) > (CACHE_MEDIA_MAX if self.agg.cache_media else CACHE_FILE_MAX):
                return None
            name = rel.rsplit("/", 1)[-1].split(".")[0]
            if kind == "node":
                try:
                    if node_digest(data) != unb32(name):
                        continue
                except ValueError:
                    continue
            elif kind == "obj":
                oid = iid + unb32(name) if _is_digest(name) else None
                if oid is None:
                    continue
                if object_id(iid, "record", data) == oid:
                    pass
                elif object_id(iid, "blob", data) == oid:
                    if not self.agg.cache_media:
                        return None
                else:
                    continue
                refused = self.agg.blocked | self.agg.label_blocked
                if oid in refused or unb32(name) in refused:
                    return None
            return data
        return None


def _is_digest(name: str) -> bool:
    try:
        return len(unb32(name)) >= 32
    except ValueError:
        return False


# --- readers --------------------------------------------------------------------------------


def verify_pointer(item: dict, auth) -> bool:
    """Whether a query answer's item (asked for with proof) is what its
    owner signed: the checkpoint verifies against `auth` (the owner's
    authority, held or fetched) and the tree path gives the item's entry
    at its key. A service can still leave items out; it can't make them up."""
    from . import tree
    from .index import parse_entry

    proof = item.get("proof")
    if not isinstance(proof, dict) or auth is None or auth.id != item.get("owner"):
        return False
    try:
        cp, _ = verify_checkpoint(proof["cp"], auth, "mine")
        nodes = {tree.node_digest(n): n for n in proof["nodes"] if isinstance(n, bytes)}

        def fetch(d):
            if d not in nodes:
                raise tree.MissingNode(d)
            return nodes[d]
        got = tree.get(cp["roots"][item["map"]], item["key"], fetch)
        if got is tree.MISSING or entity_of_key(item["key"]) != item["entity"]:
            return False
        return parse_entry(item["entity"], got)[0] == parse_entry(item["entity"], item["entry"])[0]
    except (CheckpointError, tree.TreeError, KeyError, TypeError, ValueError):
        return False


def relay_sync(store: Store, net, relay: dict, fetcher, skip=(), **sync_kw) -> dict:
    """Sync this store's subscriptions through a head relay ({"url", "key"}):
    the heads that changed since the last cursor are verified as if fetched
    (`sync_source(head=...)`). Sources the relay carries (it has answered with
    their heads) are also checked directly every DIRECT_EVERY_MS, so a relay that
    withholds heads is noticed -- one found behind isn't counted as carrying them
    any more; sources it doesn't carry are synced directly, as without it. `skip`:
    sources not read this time. Returns {iid: SyncReport}; a relay that can't be
    reached raises FetchError or ServiceError (the caller syncs directly instead)."""
    from .services import call

    mk, ck = "relay_cursor:" + relay["url"], "relay_carries:" + relay["url"]
    got = call(net, relay, "changes", {"cursor": store.get_meta(mk) or 0})
    subs = {i: s for i, s in subscriptions(store).items() if i not in skip}
    carried = set() if got.get("reset") else set(store.get_meta(ck) or [])
    out = {}
    for raw in got["heads"]:
        try:
            iid = decode(raw)["id"]
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(iid, bytes):
            continue
        carried.add(iid)
        if iid in subs:
            try:
                out[iid] = sync_source(store, iid, fetcher, head=raw, **sync_kw)
            except (SyncError, FetchError, ValueError):
                continue  # (verified like a fetched head: a bad one is skipped; the direct check catches up)
    now = now_ms()
    for iid in subs:
        if iid in out:
            continue
        dk = "direct_at:" + iid.hex()
        if iid in carried and now - (store.get_meta(dk) or 0) < DIRECT_EVERY_MS:
            continue
        was = store.latest_checkpoint(iid, "mine")[0]
        try:
            out[iid] = sync_source(store, iid, fetcher, **sync_kw)
            store.set_meta(dk, now)
        except (SyncError, FetchError, ValueError):
            continue
        now_cp = store.latest_checkpoint(iid, "mine")[0]
        if iid in carried and now_cp is not None and (was is None or now_cp["seq"] > was["seq"]):
            carried.discard(iid)  # (the relay was behind: read directly from now on, until it answers again)
    store.set_meta(ck, sorted(carried))
    store.set_meta(mk, got["cursor"])
    return out


class CacheFetcher:
    """A fetcher that tries caches (C.A.3) first for immutable files of the
    sources it knows: `owners` {location base: identity}. Everything is
    verified downstream, as from any location."""

    def __init__(self, inner, caches: list[str], owners: dict[str, bytes]):
        self.inner, self.caches, self.owners = inner, list(caches), dict(owners)
        self.hits = 0

    def here(self, url: str) -> bool:
        here = getattr(self.inner, "here", None)
        return here is not None and here(url)

    def get(self, url: str, mutable: bool = False):
        if not mutable:
            for base, iid in self.owners.items():
                if url.startswith(base):
                    rel = url[len(base):]
                    if rel.startswith(layout.ROOT) and not layout.is_mutable(rel):
                        for c in self.caches:
                            try:
                                data = self.inner.get(f"{c}c/{identity_text(iid)}/{rel}")
                            except FetchError:
                                data = None
                            if isinstance(data, bytes):
                                self.hits += 1
                                return data
                    break
        return self.inner.get(url, mutable) if mutable else self.inner.get(url)

    def __getattr__(self, k):
        return getattr(self.inner, k)

