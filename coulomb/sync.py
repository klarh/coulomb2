"""Synchronization (design §7, §8, §II.13).

Two paths:
  * history catch-up (`pull_writer`): fetch and verify a writer's commits; used
    by an owner's builder to collect its other devices' commits, and by auditors.
  * selective current-state sync (`sync_source`): verify a source's identity and
    checkpoint, then read only the selected index ranges (verified against the
    signed roots) and the matching archive entries and payloads.
"""

from __future__ import annotations

import time
import weakref
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace

from . import layout, tree
from .checkpoint import SiblingCheckpoint, verify_checkpoint
from .codec import decode, encode
from .identity import (
    ENVELOPE_MAX,
    ConflictError,
    VerifiedAuthority,
    chain_locations,
    recovery_digest,
    retired_digest,
    verify_identity,
)
from .ids import (
    entity_key,
    entity_of_key,
    object_id,
    prefix_range,
    record_objects,
    split_oid,
)
from .index import EntryError, parse_entry
from .pack import CATALOG, open_pack, pack_path, read_catalog, view_chain
from .store import Store
from .transport import Fetcher, FetchError
from .writer import COMMIT_MAX, check_commit, commit_digest

RECORD_MAX = 256 * 1024
# How often a reader re-reads an identity it holds: in between, a check reads
# only the head, whose checkpoint names the authority it was signed under (a
# newer one: read then). This bounds how late a reader learns of a removed
# device or a move.
IDENTITY_EVERY_MS = 3_600_000


def now_ms() -> int:
    return int(time.time() * 1000)


class SyncError(Exception):
    pass


# --- identity / checkpoint ---------------------------------------------------------


def served_by(data: bytes, base: str, seen, fetcher: Fetcher) -> dict:
    """For recovery events we haven't seen: which recovery-factor locations
    serve the same events (C.P.3). Each such location is fetched; one that
    serves a different event at the same position is a contradiction (the
    identity is disputed); one that is unreachable or lags just doesn't
    count. Returns {location: [event digests]} for `verify_identity`."""
    try:
        env = decode(data, ENVELOPE_MAX)
        chain = [recovery_digest(e) for e in env["chain"]]
    except (ValueError, KeyError, TypeError):
        return {}  # malformed: verify_identity says why
    served = {base: chain}
    after = seen[0] if seen else 0
    if seen and len(seen) > 5 and seen[5]:  # (an override of a self-recovery may come: from there, C.P.7)
        after = min(after, seen[5][0] - 1)
    for loc in chain_locations(env, after) - {base}:
        try:
            other = fetcher.get(loc + layout.IDENTITY, mutable=True)
            theirs = [recovery_digest(e) for e in decode(other, ENVELOPE_MAX)["chain"]] if other else []
        except (FetchError, ValueError, KeyError, TypeError):
            continue  # unreachable or unreadable: the factor isn't met
        common = min(len(theirs), len(chain))
        if theirs[:common] != chain[:common]:
            raise ConflictError(f"{loc} serves a different recovery of this identity: disputed")
        served[loc] = theirs
    return served


def fetch_identity(store: Store, iid: bytes, locations, fetcher: Fetcher,
                   keep_file: bool = True) -> tuple[VerifiedAuthority, str]:
    """Try locations in order; the first one serving an envelope that verifies
    against `iid` (and isn't a rollback) wins. Saves it; returns (auth, base).
    The canonical locations of the newest authority we hold come first, the
    given ones (hints, e.g. from when we followed) after: an identity's
    locations evolve, and an old address may serve a stale copy or nothing."""
    errors = []
    known = []
    env = store.envelope(iid)
    if env:
        known = env["auth"]["locations"]
    for base in dict.fromkeys([*known, *locations]):
        try:
            data = fetcher.get(base + layout.IDENTITY, mutable=True)
            if data is None:
                errors.append(f"{base}: not found")
                continue
            held = store.verified_authority(iid, data) if keep_file else None
            if held is not None:  # (what we hold and verified already: nothing new)
                return held, base
            seen = store.last_seen(iid)
            auth = verify_identity(data, iid, seen, served=served_by(data, base, seen, fetcher))
        except (FetchError, ValueError) as e:
            errors.append(f"{base}: {e}")
            continue
        store.save_identity(auth, keep_file=keep_file)
        return auth, base
    raise SyncError("no location served a valid identity: " + "; ".join(errors))


def fetch_checkpoint_any(store: Store, auth: VerifiedAuthority, bases: list[str], fetcher: Fetcher, view="mine"):
    """The first of `bases` (an identity's canonical locations, preferred
    first) serving a checkpoint that verifies and isn't older than the one we
    hold. A location that lags (a mirror catching up) or serves nothing is
    skipped. Returns (cp, digest, base); raises SiblingCheckpoint when the
    best on offer is a sibling of ours (nothing newer); when every location
    fails, a verification failure (e.g. a replayed old head) is re-raised as
    is, anything else as SyncError."""
    errors, sibling, bad = [], None, None
    for base in dict.fromkeys(bases):
        try:
            cp, d = fetch_checkpoint(store, auth, base, fetcher, view)
        except SiblingCheckpoint as e:
            sibling = sibling or e
            continue
        except (SyncError, FetchError, ValueError) as e:
            if isinstance(e, ValueError) and bad is None:
                bad = e
            errors.append(f"{base}: {e}")
            continue
        return cp, d, base
    if sibling is not None:
        raise sibling
    if bad is not None:
        raise bad
    raise SyncError("no location served a usable checkpoint: " + "; ".join(errors))


def fetch_checkpoint(store: Store, auth: VerifiedAuthority, base: str, fetcher: Fetcher, view="mine"):
    data = fetcher.get(base + layout.view_head(view), mutable=True)
    if data is None:
        raise SyncError(f"{base}: no {view} checkpoint")
    last, last_d = store.latest_checkpoint(auth.id, view)
    cp, d = verify_checkpoint(data, auth, view, (last["seq"], last_d) if last else None)
    return cp, d


class NodeFetcher:
    """fetch(digest) for tree reads of `source`'s trees: our copy first (under
    that source's evidence prefix), then the remote base. Remote nodes are
    digest-checked; they are kept as evidence for `source` (and so published
    with our full view), or only in memory when source is None (lookups)."""

    def __init__(self, store: Store, base: str, fetcher: Fetcher, source: bytes | None, cache=None):
        self.store, self.base, self.fetcher, self.source = store, base, fetcher, source
        self.remote = 0
        self.cache = cache  # (a LookupCache: lookups' nodes, shared and bounded)
        self._mem: dict[bytes, bytes] = cache.nodes if cache is not None else {}

    def __call__(self, d: bytes) -> bytes:
        if self.source is not None:
            try:
                return self.store.fetch_node(d, self.source, remote=False)
            except tree.MissingNode:
                pass
        elif d in self._mem:
            return self._mem[d]
        data = self.fetcher.get(self.base + layout.node(d))
        if data is None or tree.node_digest(data, d[0]) != d:
            raise tree.MissingNode(d) from None
        self.remote += 1
        if self.source is not None:
            # our own nodes read back from our location: kept, not re-published
            self.store.put_node(data, self.source, fetched=self.source == self.store.owner)
        elif self.cache is not None:
            self.cache.keep_node(d, data)
        else:
            self._mem[d] = data
        return data


def fetch_object(fetcher: Fetcher, base: str, oid: bytes, kind: str, max_size: int) -> bytes | None:
    owner = split_oid(oid)[0]
    data = fetcher.get(base + layout.obj(oid))
    if data is None and kind == "record":
        data = packed_record(fetcher, base, oid)  # older records live in record packs only
    if data is None or len(data) > max_size:
        return None
    if object_id(owner, kind, data) != oid:  # (what came, to tell a cut or changed copy from another file)
        raise SyncError(f"object bytes do not match id at {base + layout.obj(oid)} "
                        f"({len(data)} bytes, starting {data[:8].hex(' ')})")
    return data


# --- packs ----------------------------------------------------------------------------------


def fetch_catalog(fetcher: Fetcher, base: str) -> list[dict]:
    try:
        return read_catalog(fetcher.get(base + CATALOG, mutable=True))
    except FetchError:
        return []


def fetch_pack(fetcher: Fetcher, base: str, entry: dict) -> list[tuple[str, bytes]] | None:
    """A verified pack's items, or None (packs are only hints: callers fall back)."""
    try:
        data = fetcher.get(base + pack_path(entry["d"]))
        return open_pack(data, entry["d"]) if data is not None else None
    except (FetchError, ValueError):
        return None


class _Packs:
    """A fetcher's catalogs and recently opened packs (packs are immutable;
    a catalog is re-read when it doesn't list what's wanted)."""

    def __init__(self):
        self.catalogs: dict[str, list[dict]] = {}
        self.opened: dict[bytes, dict] = {}


_PACKS: weakref.WeakKeyDictionary[Fetcher, _Packs] = weakref.WeakKeyDictionary()


def _packs_of(fetcher) -> _Packs:
    try:
        return _PACKS.setdefault(fetcher, _Packs())
    except TypeError:  # not weak-referenceable: no caching
        return _Packs()


def _from_packs(fetcher, base: str, covers, key, index):
    """The item `key` from a pack of the catalog at `base` that `covers`
    (catalog entry -> bool); `index(items)` maps a pack's items by key."""
    cache = _packs_of(fetcher)
    for fresh in (False, True):
        if fresh or base not in cache.catalogs:
            got = fetch_catalog(fetcher, base)
            if fresh and got == cache.catalogs.get(base):
                return None
            cache.catalogs[base] = got
        for e in cache.catalogs[base]:
            if not covers(e):
                continue
            items = cache.opened.pop(e["d"], None)
            if items is None:
                raw = fetch_pack(fetcher, base, e)
                items = index(raw) if raw is not None else {}
            cache.opened[e["d"]] = items
            while len(cache.opened) > 8:
                cache.opened.pop(next(iter(cache.opened)))
            if key in items:
                return items[key]
    return None


def packed_record(fetcher, base: str, oid: bytes) -> bytes | None:
    """A record (unverified: callers check its id) from the record pack whose
    id range holds it."""
    owner = split_oid(oid)[0]
    return _from_packs(
        fetcher, base,
        lambda e: e.get("kind") == "records" and isinstance(e.get("first"), bytes)
        and isinstance(e.get("last"), bytes) and e["first"] <= oid <= e["last"],
        oid, lambda raw: {object_id(owner, "record", b): b for k, b in raw if k == "record"})


def packed_commit(fetcher, base: str, wid: bytes, seq: int) -> bytes | None:
    """A commit (unverified) from the commit-range pack covering it."""
    def index(raw):
        out = {}
        for k, b in raw:
            if k == "commit":
                try:
                    c = decode(b, COMMIT_MAX)
                    out[c["seq"]] = b
                except (ValueError, KeyError, TypeError):
                    continue
        return out
    return _from_packs(
        fetcher, base,
        lambda e: e.get("writer") == wid and isinstance(e.get("from"), int) and isinstance(e.get("to"), int)
        and e["from"] <= seq <= e["to"],
        seq, index)


# --- history catch-up ----------------------------------------------------------------


def get_any(fetcher: Fetcher, bases: list[str], path: str, mutable: bool = False) -> bytes | None:
    """First copy of `path` served by any of `bases` (content is verified by the caller)."""
    for b in bases:
        try:
            data = fetcher.get(b + path, mutable=mutable)
        except FetchError:
            continue
        if data is not None:
            return data
    return None


def writer_bases(auth: VerifiedAuthority, wid: bytes, base: str) -> list[str]:
    """Where a writer's files are: its inbox (if its grant names one), then
    the identity location the builder republishes them to."""
    g = auth.writers.get(wid) or {}
    return list(dict.fromkeys([*g.get("inbox", []), base]))


def pull_writer(store: Store, auth: VerifiedAuthority, wid: bytes, base: str | list[str], fetcher: Fetcher,
                fetch_values=True, catalog: list[dict] | None = None) -> dict:
    """Fetch new commits of one writer (and the records they introduce) from
    `base` (a location, or a list: the writer's inbox first), using
    commit-range packs from `catalog` where they cover the missing range.
    Starts above what we hold -- for an anchored device, above its checkpoint."""
    bases = [base] if isinstance(base, str) else list(base)
    report = {"new": 0, "fork": 0, "missing_values": 0, "packs": 0}
    head = None
    for b in bases:  # the newest valid head among the bases
        data = get_any(fetcher, [b], layout.writer_head(wid), mutable=True)
        if data is None:
            continue
        try:
            h, _ = check_commit(data, auth)
        except ValueError:
            continue
        if h["w"] != wid:
            raise SyncError("writer head belongs to another writer")
        if head is None or h["seq"] > head["seq"]:
            head = h
    if head is None:
        return report
    report["head"] = head["seq"]
    blocks = sorted((e for e in catalog or [] if e.get("writer") == wid), key=lambda e: e["from"])
    for e in blocks:
        nxt = store.head_seq(auth.id, wid) + 1
        if not e["from"] <= nxt <= e["to"] or nxt > head["seq"]:
            continue
        items = fetch_pack(fetcher, bases[-1], e)
        if items is None:
            break
        try:
            commits = sorted((check_commit(b, auth) for k, b in items if k == "commit"), key=lambda cd: cd[0]["seq"])
        except ValueError:
            break  # a bad pack is ignored; individual fetches follow
        report["packs"] += 1
        stop = False
        for c, d in commits:
            if c["w"] != wid or c["seq"] < nxt:
                continue
            status = store.insert_commit(c, d)
            report[status] = report.get(status, 0) + 1
            if status in ("fork", "gap"):
                stop = True
                break
        if stop:
            break
    for seq in range(store.head_seq(auth.id, wid) + 1, head["seq"] + 1):
        data = get_any(fetcher, bases, layout.commit(wid, seq))
        if data is None:
            data = packed_commit(fetcher, bases[-1], wid, seq)  # history lives in commit packs
        if data is None:
            break
        c, d = check_commit(data, auth)
        if c["w"] != wid or c["seq"] != seq:
            raise SyncError("commit at wrong path")
        status = store.insert_commit(c, d)
        report[status] = report.get(status, 0) + 1
        if status in ("fork", "gap"):
            break
    if head["seq"] <= store.head_seq(auth.id, wid) and store.commit_digest(auth.id, wid, head["seq"]) not in (
            None, commit_digest(head)):
        store.insert_commit(head, commit_digest(head))  # records the fork evidence
        report["fork"] = report.get("fork", 0) + 1
    if fetch_values:
        # values of not-yet-covered ops that we still lack (including ones that
        # were missing on an earlier pull, e.g. a partially uploaded commit)
        cov = store.covered(auth.id).get(wid, 0)
        for (body,) in store.q("SELECT body FROM ops WHERE owner=? AND writer=? AND seq>?", auth.id, wid, cov):
            v = decode(body).get("v")
            if v is None or store.has_object(v):
                continue
            data = fetch_object_any(fetcher, bases, v, "record", RECORD_MAX)
            if data is None:
                report["missing_values"] += 1
                continue
            store.put_object(v, "record", data)
            for bid in record_objects(decode(data)):
                if not store.has_object(bid):
                    blob = fetch_object_any(fetcher, bases, bid, "blob", 64 * 1024 * 1024)
                    if blob is not None:
                        store.put_object(bid, "blob", blob)
    return report


def fetch_large(fetcher: Fetcher, bases: list[str], emb: dict, max_size: int) -> bytes | None:
    """A large file an embed names (`Repo.put_large`): its chunks, each fetched
    and checked, in order (or its one blob). None if any can't be had."""
    chunks = emb.get("chunks") if isinstance(emb.get("chunks"), list) else [emb.get("id")]
    size = emb.get("size") if isinstance(emb.get("size"), int) else None
    if size is not None and size > max_size:
        return None
    out = bytearray()
    for c in chunks:
        if not isinstance(c, bytes):
            return None
        part = fetch_object_any(fetcher, bases, c, "blob", min(max_size - len(out), 64 * 1024 * 1024))
        if part is None:
            return None
        out += part
    return bytes(out) if size is None or len(out) == size else None


def fetch_object_any(fetcher: Fetcher, bases: list[str], oid: bytes, kind: str, max_size: int) -> bytes | None:
    for b in bases:
        try:
            data = fetch_object(fetcher, b, oid, kind, max_size)
        except (SyncError, FetchError):
            continue
        if data is not None:
            return data
    return None


def load_retired(get, digest: bytes | None, iid: bytes) -> dict:
    """Writers of a retired-writers chain ({wid: grant}); `get(path)` reads a
    file (local or remote). Each link is checked against its digest."""
    out: dict = {}
    while digest is not None:
        data = get(layout.retired(digest))
        if data is None:
            raise SyncError("retired-writers link not found")
        body = decode(data)
        if retired_digest(body) != digest or body.get("id") != iid:
            raise SyncError("retired-writers link does not match its digest")
        for w, g in body["writers"]:
            out.setdefault(w, g)
        digest = body["prev"]
    return out


def with_retired(auth: VerifiedAuthority, retired: dict) -> VerifiedAuthority:
    """The authority plus retired writers, for checking historical commits."""
    return dc_replace(auth, writers={**retired, **auth.writers})


# --- selective current-state sync -------------------------------------------------------


@dataclass
class Selection:
    """Keys of one index starting with `prefix`; if `start` is set, only keys
    >= start (e.g. a time window: start = ckey(type, since_ms)). Changing a
    selection re-walks its range; entities that leave it are dropped."""

    map: str
    prefix: bytes = b""
    start: bytes | None = None

    def range(self) -> tuple[bytes, bytes]:
        lo, hi = prefix_range(self.prefix)
        return (max(lo, self.start) if self.start is not None else lo), hi

    def to_cbor(self):
        d = {"map": self.map, "prefix": self.prefix}
        if self.start is not None:
            d["start"] = self.start
        return d

    @classmethod
    def from_cbor(cls, d):
        return cls(d["map"], d["prefix"], d.get("start"))


ALL = Selection("archive", b"")


@dataclass
class SyncReport:
    source: bytes
    checkpoint_seq: int | None = None
    unchanged: bool = False
    added: list = field(default_factory=list)
    updated: list = field(default_factory=list)
    deleted: list = field(default_factory=list)
    dropped: list = field(default_factory=list)
    unavailable: list = field(default_factory=list)
    nodes_fetched: int = 0
    packs: int = 0


def follow(store: Store, iid: bytes, locations: list[str], selections: list[Selection], private: bool = False):
    """Subscribe to a source. Selections are explicit and non-transitive.
    private: the subscription itself is a secret (design C.B.6): its
    evidence is never published, and no `full` view (which would name it)."""
    with store.tx():
        old = store.q1("SELECT body FROM subs WHERE id=?", iid)
        body = {"locations": list(locations), "selections": [s.to_cbor() for s in selections]}
        if private:
            body["private"] = True
        store.db.execute("INSERT OR REPLACE INTO subs VALUES(?,?)", (iid, encode(body)))
        if old is not None and sorted(map(encode, decode(old[0])["selections"])) != \
                sorted(encode(s.to_cbor()) for s in selections):  # (as a set: an order alone isn't a change)
            # selection changed: forget per-selection state so the next sync
            # recomputes it, and re-evaluate everything held under the old one
            held = {e for (e,) in store.q("SELECT DISTINCT entity FROM sub_keys WHERE source=?", iid)}
            store.set_meta("sub_retry:" + iid.hex(), sorted(held | set(store.get_meta("sub_retry:" + iid.hex()) or [])))
            _forget_selection_state(store, iid)
        store.log("config", "subs", iid)
    _mirror_subs(store)


SUBS = "coulomb.subs"  # (device state: the subscriptions, kept beside the index)


def _mirror_subs(store: Store):
    """Subscriptions are device configuration, not derived data: keep a copy
    outside the index so a rebuilt index can re-import from local evidence.
    Device state: sealed (whom this device reads is a secret)."""
    store.set_state(SUBS, [[k, v] for k, v in store.q("SELECT id, body FROM subs ORDER BY id")])
    store.cache.delete("subs.cbor")  # (kept in the clear before)


def kept_subscriptions(store: Store) -> list:
    """The subscriptions as kept beside the index ([iid, body]): for a rebuild."""
    got = store.state(SUBS)
    if got is None:
        old = store.cache.get("subs.cbor")
        got = decode(old) if old else []
    return got


def unfollow(store: Store, iid: bytes):
    with store.tx():
        store.db.execute("DELETE FROM subs WHERE id=?", (iid,))
        _forget_selection_state(store, iid)
        store.set_meta("sub_retry:" + iid.hex(), None)
        for (eid,) in store.q("SELECT id FROM entities WHERE owner=? AND src IS NOT NULL", iid):
            _drop(store, eid)
        store.log("config", "subs", iid)
    _mirror_subs(store)


def _forget_selection_state(store: Store, iid: bytes):
    store.db.execute("DELETE FROM sub_keys WHERE source=?", (iid,))
    store.db.execute("DELETE FROM meta WHERE k LIKE ?", (f"sub_root:{iid.hex()}:%",))
    store.set_meta("sub_cp:" + iid.hex(), None)


def subscriptions(store: Store) -> dict[bytes, dict]:
    out = {}
    for iid, body in store.q("SELECT id, body FROM subs"):
        b = decode(body)
        out[iid] = {"locations": b["locations"], "selections": [Selection.from_cbor(s) for s in b["selections"]],
                    "private": bool(b.get("private"))}
    return out


def _drop(store: Store, eid: bytes):
    ent = store.entity(eid)
    store.set_entity(eid, None, None)
    if ent and ent.live:
        store.forget_object(ent.entry["v"])


def _held_identity(store: Store, iid: bytes) -> VerifiedAuthority | None:
    """The authority we hold for `iid`, if it was read within IDENTITY_EVERY_MS."""
    at = store.get_meta("sub_auth_at:" + iid.hex())
    if at is None or not 0 <= now_ms() - at < IDENTITY_EVERY_MS:
        return None
    held = store.verified_authority(iid)
    if held is not None:
        return held
    data = store.read_file(store.prefix(iid) + layout.IDENTITY)
    if data is None:
        return None
    try:
        auth = verify_identity(data, iid, store.last_seen(iid))
    except ValueError:
        return None
    store.remember_authority(iid, data, auth)
    return auth


def check_head(store: Store, iid: bytes, fetcher: Fetcher, locations=(), head: bytes | None = None):
    """A source's current head, verified: (auth, checkpoint, digest, base).
    `head`: its bytes as a head relay gave them (C.A.3), else fetched. An
    identity read within IDENTITY_EVERY_MS is checked against as held, so
    an unchanged source costs one request (none with `head`); a head signed
    under a newer authority, or any failure, has the identity read (II.13).
    Raises SiblingCheckpoint (a parallel push: nothing newer), SyncError."""
    def verify(auth, base):
        last, last_d = store.latest_checkpoint(iid, "mine")
        cp, d = verify_checkpoint(head, auth, "mine", (last["seq"], last_d) if last else None)
        return auth, cp, d, base

    auth = _held_identity(store, iid)
    if auth is not None:  # (read lately: the head alone, checked against it)
        try:
            if head is not None:
                return verify(auth, (auth.locations or list(locations))[0])
            cp, cpd, base = fetch_checkpoint_any(store, auth, [*auth.locations, *locations], fetcher)
            return auth, cp, cpd, base
        except SiblingCheckpoint:
            raise
        except (SyncError, FetchError, ValueError):
            pass  # (signed under a newer authority, moved, or failing: read the identity too)
    auth, base = fetch_identity(store, iid, locations, fetcher)
    if auth.locations and base not in auth.locations:
        # found at an address the identity no longer lists (it moved): its current
        # locations may hold a newer authority, which newer checkpoints rely on
        try:
            auth, base = fetch_identity(store, iid, auth.locations, fetcher)
        except SyncError:
            pass
    store.set_meta("sub_auth_at:" + iid.hex(), now_ms())
    if head is not None:
        return verify(auth, base)
    cp, cpd, base = fetch_checkpoint_any(store, auth, [*auth.locations, base, *locations], fetcher)
    return auth, cp, cpd, base


def sync_source(store: Store, iid: bytes, fetcher: Fetcher, fetch_embeds: bool = False,
                use_packs: bool = True, payloads: bool = True, head: bytes | None = None) -> SyncReport:
    """Bring a subscription up to its source's current checkpoint. `head`:
    the head's bytes from a head relay (C.A.3), verified like a fetched one.
    `payloads=False`: index entries only, no records (a query service's
    pointers, C.A.3)."""
    sub = subscriptions(store).get(iid)
    if sub is None:
        raise SyncError("not subscribed")
    report = SyncReport(iid)
    try:
        _, cp, cpd, base = check_head(store, iid, fetcher, sub["locations"], head)
    except SiblingCheckpoint:  # a parallel push by another of their devices: not newer (C.D)
        report.unchanged = True
        return report
    report.checkpoint_seq = cp["seq"]
    prev_cpd = store.get_meta("sub_cp:" + iid.hex())
    if prev_cpd == cpd:
        report.unchanged = True
        return report
    prev_cp = store.checkpoint_by_digest(prev_cpd) if prev_cpd else None
    nf = NodeFetcher(store, base, fetcher, iid)
    records: dict[bytes, bytes] = {}
    if use_packs and any(sel.prefix == b"" and sel.start is None for sel in sub["selections"]):
        # whole-map selections: prefetch the view's node snapshot/delta packs and
        # any record packs not fetched before (unchanged chunks keep their digest)
        catalog = fetch_catalog(fetcher, base)
        chain = view_chain(catalog, "mine", prev_cp["seq"] if prev_cp else None, cp["seq"]) or []
        seen_packs = set(store.get_meta("packs_seen:" + iid.hex(), []))
        rec_packs = [e for e in catalog if e.get("view") == "mine" and e.get("kind") == "records"
                     and e["d"] not in seen_packs] if payloads else []
        for e in [*chain, *rec_packs]:
            items = fetch_pack(fetcher, base, e)
            if items is None:
                continue  # just a hint: whatever is missing is fetched individually
            report.packs += 1
            if e.get("kind") == "records":
                seen_packs.add(e["d"])
            for kind, data in items:
                if kind == "node":
                    store.put_node(data, iid)  # stored under its own digest: safe
                elif kind == "record" and len(data) <= RECORD_MAX:
                    records[object_id(iid, "record", data)] = data
        store.set_meta("packs_seen:" + iid.hex(), sorted(seen_packs))

    with store.tx():
        store.save_checkpoint(cp, cpd)
        # 1. selected ranges: apply the verified changes since the root our
        #    sub_keys reflect (a diff that skips unchanged subtrees), or walk
        #    the range in full the first time / if old nodes are gone
        affected: set[bytes] = set(store.get_meta("sub_retry:" + iid.hex()) or [])  # (None: unfollowed once)
        for i, sel in enumerate(sub["selections"]):
            if sel.map not in cp["roots"]:
                raise SyncError(f"source has no index {sel.map!r}")
            affected |= _sync_selection(store, iid, i, sel, cp["roots"][sel.map], nf)
        # 2. selections whose values don't carry entries (app indexes) can miss
        #    edits that leave their keys alone: re-check their entities if the
        #    archive changed. Core-index selections never need this.
        if prev_cp is None or prev_cp["roots"].get("archive") != cp["roots"]["archive"]:
            for i, sel in enumerate(sub["selections"]):
                if sel.map not in CARRYING_MAPS:
                    affected |= {e for (e,) in store.q(
                        "SELECT DISTINCT entity FROM sub_keys WHERE source=? AND sel=?", iid, i)}
        # 3. verified archive entries + payloads for affected entities
        for eid in sorted(affected):
            cur = store.entity(eid)
            if cur is not None and cur.src is None:
                continue  # never overwrite own state with imported state
            selected = _selected(store, iid, eid)
            entry = _carried(store, iid, eid, sub["selections"])
            if entry is None:
                raw = tree.get(cp["roots"]["archive"], entity_key(eid), nf)
                try:
                    entry = raw if raw is tree.MISSING else parse_entry(eid, raw)[0]
                except EntryError as e:
                    raise SyncError(f"malformed archive entry: {e}") from e
            if entry is not tree.MISSING and entry["s"] == "del":
                # authenticated tombstone: retract, purge bytes, keep the tombstone
                if cur is None or cur.entry != entry:
                    if cur is not None and cur.live:
                        store.forget_object(cur.entry["v"])
                    store.set_entity(eid, entry, cpd)
                    report.deleted.append(eid)
                continue
            if not selected:
                if cur is not None:  # live (or absent) but no longer selected
                    _drop(store, eid)
                    report.dropped.append(eid)
                continue
            if entry is tree.MISSING:
                report.unavailable.append(eid)  # index references an entity the archive lacks
                continue
            if cur is not None and cur.entry == entry:
                continue
            if payloads and (not store.has_object(entry["v"]) or store.get_object(entry["v"]) is None):
                data = records.get(entry["v"]) or fetch_object(fetcher, base, entry["v"], "record", RECORD_MAX)
                if data is None:
                    report.unavailable.append(eid)
                    continue
                store.put_object(entry["v"], "record", data)
                if fetch_embeds:
                    for bid in record_objects(decode(data)):
                        blob = fetch_object(fetcher, base, bid, "blob", 64 * 1024 * 1024)
                        if blob is not None:
                            store.put_object(bid, "blob", blob)
            if cur is not None and cur.live and cur.entry["v"] != entry["v"]:
                store.forget_object(cur.entry["v"])
            (report.updated if cur is not None else report.added).append(eid)
            store.set_entity(eid, entry, cpd)
        # incomplete imports leave the checkpoint unmarked so the next sync retries them
        store.set_meta("sub_retry:" + iid.hex(), sorted(report.unavailable))
        store.set_meta("sub_cp:" + iid.hex(), None if report.unavailable else cpd)
        if not report.unavailable:
            # the source head we import from is served with our full view (evidence)
            store.write_file(store.prefix(iid) + layout.view_head(cp["view"]), encode(cp))
    report.nodes_fetched = nf.remote
    return report


def verify_import(cp: dict, eid: bytes, entry: dict, record: dict | None, fetch) -> bool:
    """Check that source checkpoint `cp` (already verified) proves `entry` for
    `eid`, using whichever core-index path `fetch` can supply: the archive key,
    or a time/links key computed from the record. This is how a third party
    checks a full view's provenance evidence without contacting the source."""
    from .index import Entity, core_keys

    for map_, key in core_keys(Entity(eid, split_oid(eid)[0], entry, record)):
        if map_ not in cp["roots"]:
            continue
        try:
            v = tree.get(cp["roots"][map_], key, fetch)
            if v is not tree.MISSING and parse_entry(eid, v)[0] == entry:
                return True
        except (tree.TreeError, EntryError, ValueError, OSError):
            continue
    return False


CARRYING_MAPS = ("archive", "time", "links")  # core indexes: values are the entity's entry


def _sync_selection(store: Store, iid: bytes, i: int, sel: Selection, root: bytes, nf) -> set[bytes]:
    """Bring sub_keys for selection i up to `root`; returns affected entities."""
    lo, hi = sel.range()
    mk = f"sub_root:{iid.hex()}:{i}"
    old_root = store.get_meta(mk)
    if old_root == root:
        return set()
    changes = None
    if old_root is not None:
        try:
            changes = {k: new for k, (_old, new) in tree.diff(old_root, root, nf, lo, hi).items()}
        except tree.MissingNode:
            changes = None  # old nodes collected at the source: fall back to a full walk
    if changes is None:
        new = dict(tree.walk(root, nf, lo, hi))
        old = {k: v for k, v in store.q("SELECT key, value FROM sub_keys WHERE source=? AND sel=?", iid, i)}
        changes = {k: tree.MISSING for k in old.keys() - new.keys()}
        changes.update({k: v for k, v in new.items() if old.get(k) != encode(v)})
    affected = set()
    for k, v in changes.items():
        eid = entity_of_key(k)
        affected.add(eid)
        if v is tree.MISSING:
            store.db.execute("DELETE FROM sub_keys WHERE source=? AND sel=? AND key=?", (iid, i, k))
        else:
            store.db.execute("INSERT OR REPLACE INTO sub_keys VALUES(?,?,?,?,?)", (iid, i, k, encode(v), eid))
    store.set_meta(mk, root)
    return affected


def _selected(store: Store, iid: bytes, eid: bytes) -> bool:
    return store.q1("SELECT 1 FROM sub_keys WHERE source=? AND entity=? LIMIT 1", iid, eid) is not None


def _carried(store: Store, iid: bytes, eid: bytes, selections) -> dict | None:
    """The entity's entry as carried by selected core-index values, if they all
    agree (the same checkpoint signs them and the archive); else None."""
    found = None
    for sel_i, v in store.q("SELECT sel, value FROM sub_keys WHERE source=? AND entity=?", iid, eid):
        if selections[sel_i].map not in CARRYING_MAPS:
            continue
        try:
            entry, _ = parse_entry(eid, decode(v))
        except (EntryError, ValueError):
            return None
        if found is not None and found != entry:
            return None
        found = entry
    return found


# --- single-object lookup (lazy resolution of foreign references) ------------------------

LIVE, DELETED, UNAVAILABLE, ABSENT, NOT_COVERED = "live", "deleted", "unavailable", "absent", "not_covered"


@dataclass
class Lookup:
    status: str  # one of LIVE, DELETED, UNAVAILABLE, ABSENT, NOT_COVERED (design §5)
    entry: dict | None = None
    record: dict | None = None
    checkpoint_seq: int | None = None
    reason: str = ""


class LookupCache:
    """What point lookups of people not followed can share, in memory only
    (their files never join ours, so never our published ones): verified
    authorities for IDENTITY_EVERY_MS, heads for `fresh_ms`, and up to
    `max_nodes` tree nodes (content-addressed: never stale)."""

    def __init__(self, fresh_ms: int = 60_000, max_nodes: int = 20_000):
        self.fresh_ms, self.max_nodes = fresh_ms, max_nodes
        self.auths: dict[bytes, tuple[VerifiedAuthority, str, int]] = {}
        self.heads: dict[bytes, tuple[dict, bytes, int]] = {}
        self.nodes: dict[bytes, bytes] = {}
        self.records: dict[bytes, bytes] = {}  # (by object id: content-addressed too)
        self.names: dict[bytes, tuple[str | None, float]] = {}  # (an app's: profile names, briefly)

    def keep_node(self, d: bytes, data: bytes):
        self._keep(self.nodes, d, data)

    def _keep(self, where: dict, k: bytes, v: bytes):
        if len(where) >= self.max_nodes:
            for old in list(where)[: self.max_nodes // 4]:  # (oldest first: dicts keep insertion order)
                del where[old]
        where[k] = v


def lookup(store: Store, eid: bytes, fetcher: Fetcher, locations: list[str] | None = None,
           cache: LookupCache | None = None) -> Lookup:
    """Verified point lookup of one entity in its owner's current `mine` view,
    without importing it (e.g. to render an unresolved reply parent). Never
    infers deletion from a missing file: only the signed archive says so.
    `cache`: shared by lookups, so a second post by the same author costs
    its object alone (and its tree path's nodes not held)."""
    owner = split_oid(eid)[0]
    now = now_ms()
    try:
        held = cache.auths.get(owner) if cache else None
        if held is not None and 0 <= now - held[2] < IDENTITY_EVERY_MS:
            auth, base = held[0], held[1]
        else:
            auth, base = fetch_identity(store, owner, locations or [], fetcher, keep_file=False)
            if cache is not None:
                cache.auths[owner] = (auth, base, now)
        head = cache.heads.get(owner) if cache else None
        if head is not None and 0 <= now - head[2] < cache.fresh_ms:
            cp, cpd = head[0], head[1]
        elif cache is not None:  # (checked against the last head we saw: no rollback; nothing written)
            data = fetcher.get(base + layout.view_head("mine"), mutable=True)
            if data is None:
                raise SyncError(f"{base}: no checkpoint")
            try:
                cp, cpd = verify_checkpoint(data, auth, "mine", (head[0]["seq"], head[1]) if head else None)
            except SiblingCheckpoint:
                cp, cpd = head[0], head[1]
            cache.heads[owner] = (cp, cpd, now)
        else:
            cp, cpd = fetch_checkpoint(store, auth, base, fetcher)
    except (SyncError, ValueError, FetchError) as e:
        if cache is not None:
            cache.auths.pop(owner, None)  # (it may have moved: read it again next time)
        return Lookup(NOT_COVERED, reason=str(e))
    if cache is None:
        store.save_checkpoint(cp, cpd)
    nf = NodeFetcher(store, base, fetcher, None, cache)
    try:
        entry = tree.get(cp["roots"]["archive"], entity_key(eid), nf)
    except tree.TreeError as e:
        return Lookup(UNAVAILABLE, checkpoint_seq=cp["seq"], reason=str(e))
    if entry is tree.MISSING:
        return Lookup(ABSENT, checkpoint_seq=cp["seq"])
    try:
        entry, _ = parse_entry(eid, entry)
    except EntryError as e:
        return Lookup(UNAVAILABLE, checkpoint_seq=cp["seq"], reason=str(e))
    if entry["s"] == "del":
        return Lookup(DELETED, entry, checkpoint_seq=cp["seq"])
    data = cache.records.get(entry["v"]) if cache is not None else None
    if data is None:
        try:
            data = fetch_object(fetcher, base, entry["v"], "record", RECORD_MAX)
        except (SyncError, FetchError) as e:
            return Lookup(UNAVAILABLE, entry, checkpoint_seq=cp["seq"], reason=str(e))
        if data is not None and cache is not None:
            cache._keep(cache.records, entry["v"], data)
    if data is None:
        return Lookup(UNAVAILABLE, entry, checkpoint_seq=cp["seq"], reason="payload not served")
    return Lookup(LIVE, entry, decode(data, RECORD_MAX), cp["seq"])


# --- auditing a publisher -------------------------------------------------------------------


@dataclass
class AuditReport:
    ok: bool
    checkpoint_seq: int | None = None
    mismatched: list = field(default_factory=list)  # maps whose recomputed root differs
    unchecked: list = field(default_factory=list)  # maps with rules we don't know
    problems: list = field(default_factory=list)


def audit_source(iid: bytes, locations: list[str], fetcher: Fetcher, rules=()) -> AuditReport:
    """Replay a source's full writer history (through the checkpoint's stated
    frontier) and recompute its roots. A selective client *delegates* index
    correctness to the publisher (design §6); an auditor checks it."""
    st = Store(":memory:", rules)
    auth, base = fetch_identity(st, iid, locations, fetcher)
    cp, _ = fetch_checkpoint(st, auth, base, fetcher)
    rep = AuditReport(True, cp["seq"])
    catalog = fetch_catalog(fetcher, base)
    limits = {}
    retired = load_retired(lambda p: fetcher.get(base + p), auth.retired, iid)
    hist = with_retired(auth, retired)
    for wid, g in retired.items():  # every accepted commit of a retired writer is covered
        end = g.get("end")
        if isinstance(end, list):
            limits[wid] = end[0]
            pull_writer(st, hist, wid, base, fetcher, catalog=catalog)
            if st.commit_digest(iid, wid, end[0]) != end[1]:
                rep.problems.append(f"retired writer {wid.hex()}: terminal commit not found")
    for wid, seq, digest in cp["frontier"]:
        limits[wid] = seq
        if seq == 0:
            continue
        pull_writer(st, hist, wid, writer_bases(auth, wid, base), fetcher, catalog=catalog)
        if st.commit_digest(iid, wid, seq) != digest:
            rep.problems.append(f"writer {wid.hex()}: frontier commit {seq} not found or different")
    missing = set(auth.writers) - set(limits)
    if missing:
        rep.problems.append(f"{len(missing)} authorized writer(s) absent from the frontier")
    scopes = {w: g["scope"] for w, g in hist.writers.items() if "scope" in g}
    st.advance(iid, limits, scopes)
    if st.covered(iid) != {w: s for w, s in limits.items()}:
        rep.problems.append("could not reach the stated frontier (missing commits or payloads)")
    for m, root in cp["roots"].items():
        if m not in st.rules:
            rep.unchecked.append(m)
        elif st.build_root(m, own=True) != root:
            rep.mismatched.append(m)
    rep.ok = not (rep.problems or rep.mismatched)
    return rep
