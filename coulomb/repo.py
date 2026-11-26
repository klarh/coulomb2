"""Owner-side repository: identity management, writing, building, publishing.

One Repo = one device's local state (a Store) plus whichever keys this device
holds (controller, its own writer, publisher). Devices never write each
other's paths on the shared static location.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from . import layout, tree
from .checkpoint import RULE_FULL, RULE_MINE, make_checkpoint, verify_checkpoint
from .codec import decode, encode
from .crypto import SigningKey
from .identity import (
    VerifiedAuthority,
    identity_id,
    make_authority,
    make_controller_cert,
    make_envelope,
    make_genesis,
    make_writer_grant,
    verify_identity,
)
from .ids import object_id, owner_of
from .hints import make_hint, send_hint
from .index import IndexRule
from .pages import paginate
from .pack import CATALOG, COMMIT_BLOCK, make_catalog, make_pack, pack_path
from .store import Store
from .sync import Selection, fetch_catalog, fetch_identity, follow, pull_writer, subscriptions, sync_source
from .transport import Fetcher, Target, file_digest
from .writer import accepted_limit, check_commit, make_commit, op_create, op_delete, op_edit

RECORD_MAX = 256 * 1024
NODE_RETAIN = 3  # checkpoints per view whose tree nodes stay hosted
RECORD_CHUNK = 64  # target records per record pack


class RepoError(Exception):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class BuildResult:
    changed_entities: set
    roots: dict
    checkpoint: dict | None = None
    full_checkpoint: dict | None = None
    erased: list = field(default_factory=list)


class Repo:
    def __init__(self, path: str | Path | None, store: Store, keys: dict, clock=now_ms):
        self.path = Path(path) if path else None
        self.store = store
        self.keys = keys
        self.clock = clock
        self.iid: bytes = keys["identity"]
        self._batch: list | None = None

    # --- construction ---------------------------------------------------------------

    @staticmethod
    def _open_store(path, rules):
        if path is None:
            return Store(":memory:", rules)
        Path(path).mkdir(parents=True, exist_ok=True)
        return Store(str(Path(path) / "state.db"), rules)

    @classmethod
    def new(cls, path, locations: list[str], *, recovery: int = 1, threshold: int = 1, label: str = "primary",
               rules: Iterable[IndexRule] = (), clock=now_ms) -> tuple[Repo, list[SigningKey]]:
        """New identity on this device. Returns (repo, recovery keys). The
        recovery keys are NOT stored in the repo: keep them offline."""
        rec = [SigningKey.generate() for _ in range(recovery)]
        controller, writer, publisher = SigningKey.generate(), SigningKey.generate(), SigningKey.generate()
        at = clock()
        g = make_genesis([k.public for k in rec], threshold, controller.public, locations, at)
        iid = identity_id(g)
        wid = os.urandom(16)
        auth = make_authority(
            iid, 0, 0, locations, {wid: make_writer_grant(writer.public, label, at)},
            {publisher.public: ["*"]}, None, at, controller,
        )
        store = cls._open_store(path, rules)
        store.save_identity(verify_identity(make_envelope(g, None, auth), iid))
        keys = {"identity": iid, "controller": controller.seed, "writer": writer.seed, "wid": wid,
                "publisher": publisher.seed}
        repo = cls(path, store, keys, clock)
        repo._save_keys()
        return repo, rec

    @classmethod
    def open(cls, path, rules: Iterable[IndexRule] = (), clock=now_ms) -> Repo:
        keys = decode((Path(path) / "keys.cbor").read_bytes())
        return cls(path, cls._open_store(path, rules), keys, clock)

    @classmethod
    def join(cls, path, iid: bytes, envelope, label: str = "device", rules=(), clock=now_ms) -> Repo:
        """A new device for an existing identity. It holds only a fresh writer key
        until the controller grants it (see `writer_request` / `grant_writer`)."""
        store = cls._open_store(path, rules)
        store.save_identity(verify_identity(envelope, iid))
        keys = {"identity": iid, "controller": None, "writer": SigningKey.generate().seed, "wid": None,
                "publisher": None, "label": label}
        repo = cls(path, store, keys, clock)
        repo._save_keys()
        return repo

    def _save_keys(self):
        if self.path is None:
            return
        p = self.path / "keys.cbor"
        p.write_bytes(encode(self.keys))
        os.chmod(p, 0o600)

    def _key(self, name) -> SigningKey:
        seed = self.keys.get(name)
        if seed is None:
            raise RepoError(f"this device has no {name} key")
        return SigningKey(seed)

    @property
    def writer_key(self) -> SigningKey:
        return self._key("writer")

    # --- identity / authority -------------------------------------------------------------

    @property
    def authority(self) -> VerifiedAuthority:
        env = self.store.envelope(self.iid)
        return verify_identity(env, self.iid)

    @property
    def envelope_bytes(self) -> bytes:
        return encode(self.store.envelope(self.iid))

    def _publish_authority(self, *, writers=None, publishers=None, locations=None, gen=None, cert="keep",
                           controller: SigningKey | None = None):
        cur = self.authority
        env = self.store.envelope(self.iid)
        gen = cur.gen if gen is None else gen
        auth = make_authority(
            self.iid, gen, cur.rev + 1,
            cur.locations if locations is None else locations,
            cur.writers if writers is None else writers,
            {k: sorted(v) for k, v in (cur.publishers if publishers is None else publishers).items()},
            cur.digest, self.clock(), controller or self._key("controller"),
        )
        new_env = make_envelope(env["genesis"], env["cert"] if cert == "keep" else cert, auth)
        verified = verify_identity(new_env, self.iid, cur.seen)
        self.store.save_identity(verified)
        return verified

    def writer_request(self) -> dict:
        """What a new device hands to the controller device."""
        return {"key": self.writer_key.public, "label": self.keys.get("label", "device")}

    def grant_writer(self, request: dict) -> bytes:
        wid = os.urandom(16)
        writers = dict(self.authority.writers)
        writers[wid] = make_writer_grant(request["key"], request["label"], self.clock())
        self._publish_authority(writers=writers)
        return wid

    def revoke_writer(self, wid: bytes, end="auto"):
        """Revoke a writer, accepting its commits up to an exact terminal commit.
        end="auto": its latest commit we hold; "none": reject all of its commits."""
        writers = dict(self.authority.writers)
        if end == "auto":
            seq = self.store.head_seq(self.iid, wid)
            end = [seq, self.store.chain(self.iid, wid)[seq]] if seq else "none"
        writers[wid] = {**writers[wid], "end": end}
        self._publish_authority(writers=writers)

    def grant_publisher(self, key: bytes, views=("*",)):
        pubs = dict(self.authority.publishers)
        pubs[key] = set(views)
        self._publish_authority(publishers=pubs)

    def set_locations(self, locations: list[str]):
        self._publish_authority(locations=locations)

    def recover(self, recovery_signers: list[tuple[int, SigningKey]], new_controller: SigningKey | None = None):
        """Controller loss/compromise: recovery keys certify a new controller
        generation directly (fixed verification depth)."""
        new_controller = new_controller or SigningKey.generate()
        cur = self.authority
        cert = make_controller_cert(self.iid, cur.gen + 1, new_controller.public, self.clock(), recovery_signers)
        self._publish_authority(gen=cur.gen + 1, cert=cert, controller=new_controller)
        self.keys["controller"] = new_controller.seed
        self._save_keys()

    def refresh_identity(self, fetcher: Fetcher):
        auth, _ = fetch_identity(self.store, self.iid, self.authority.locations, fetcher)
        if self.keys.get("wid") is None:
            for wid, g in auth.writers.items():
                if g["key"] == self.writer_key.public:
                    self.keys["wid"] = wid
                    self._save_keys()
        return auth

    # --- writing content ---------------------------------------------------------------

    def put_blob(self, data: bytes) -> bytes:
        oid = object_id(self.iid, "blob", data)
        self.store.put_object(oid, "blob", bytes(data))
        return oid

    def _put_record(self, record: dict) -> bytes:
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise RepoError("a record is a map with a text 'type'")
        record = {**record}
        record.setdefault("nonce", os.urandom(16))
        data = encode(record)
        if len(data) > RECORD_MAX:
            raise RepoError("record too large")
        for emb in record.get("embeds") or []:
            if not self.store.get_object(emb["id"]) or owner_of(emb["id"]) != self.iid:
                raise RepoError("embeds must reference this identity's stored blobs")
        oid = object_id(self.iid, "record", data)
        self.store.put_object(oid, "record", data)
        return oid

    @contextmanager
    def batch(self):
        """Group several create/edit/delete calls into one commit."""
        if self._batch is not None:
            yield
            return
        self._batch = []
        try:
            yield
            ops = self._batch
        finally:
            self._batch = None
        if ops:
            self._commit(ops)

    def _emit(self, op):
        if self._batch is not None:
            self._batch.append(op)
        else:
            self._commit([op])

    def _commit(self, ops) -> dict:
        wid = self.keys.get("wid")
        if wid is None:
            raise RepoError("this device's writer has not been granted yet")
        seq = self.store.head_seq(self.iid, wid) + 1
        prev = self.store.chain(self.iid, wid).get(seq - 1)
        c = make_commit(self.iid, wid, seq, prev, self.clock(), ops, self.writer_key)
        c, d = check_commit(c, self.authority)
        status = self.store.insert_commit(c, d)
        if status != "new":
            raise RepoError(f"local commit not appended: {status}")
        self.fold()  # own writes are visible locally at once; build() publishes them
        return c

    def fold(self) -> set:
        """Fold accepted ops of this identity into local entity state and
        indexes (cheap: only affected entities). Runs after every local commit
        and pull; build() adds roots, erasure, checkpoints and packs."""
        st = self.store
        limits = {
            w: accepted_limit(g, st.chain(self.iid, w), st.fork_seq(self.iid, w))
            for w, g in self.authority.writers.items()
        }
        changed = st.advance(self.iid, limits)
        if changed:
            pending = set(st.get_meta("unbuilt", []))
            st.set_meta("unbuilt", sorted(pending | changed))
        return changed

    def create(self, record: dict, at: int | None = None) -> bytes:
        """Create an entity. Its stable ID is the record's content-addressed ID."""
        oid = self._put_record(record)
        self._emit(op_create(oid, self.clock() if at is None else at))
        return oid

    def edit(self, entity: bytes, record: dict, at: int | None = None) -> bytes:
        oid = self._put_record(record)
        self._emit(op_edit(entity, oid, self.clock() if at is None else at))
        return oid

    def delete(self, entity: bytes, at: int | None = None):
        self._emit(op_delete(entity, self.clock() if at is None else at))

    def get(self, entity: bytes):
        return self.store.entity(entity)

    # --- own other devices -------------------------------------------------------------------

    def pull(self, fetcher: Fetcher) -> dict:
        """History catch-up of this identity's other writers from its locations."""
        auth, base = fetch_identity(self.store, self.iid, self.authority.locations, fetcher)
        catalog = fetch_catalog(fetcher, base)
        out = {}
        for wid in auth.writers:
            if wid != self.keys.get("wid"):
                out[wid] = pull_writer(self.store, auth, wid, base, fetcher, catalog=catalog)
        self.fold()
        return out

    # --- sources -------------------------------------------------------------------------------

    def follow(self, iid: bytes, locations: list[str], selections: list[Selection]):
        follow(self.store, iid, locations, selections)

    def sync(self, fetcher: Fetcher) -> dict:
        return {iid: sync_source(self.store, iid, fetcher) for iid in subscriptions(self.store)}

    # --- build ---------------------------------------------------------------------------------

    def build(self, sign: bool = True) -> BuildResult:
        """Fold accepted ops into the archive, update indexes and trees, erase
        unreachable content, and (if this device is a publisher) sign checkpoints.
        Signing is skipped when nothing a checkpoint attests has changed."""
        st = self.store
        auth = self.authority
        self.fold()
        changed = set(st.get_meta("unbuilt", []))
        st.set_meta("unbuilt", [])
        erased = self._erase()
        covered = st.covered(self.iid)
        frontier = {w: (covered.get(w, 0), st.chain(self.iid, w).get(covered.get(w, 0))) for w in auth.writers}
        roots = {m: st.build_root(m, own=True) for m in sorted(st.rules)}
        res = BuildResult(changed, roots, erased=erased)
        if sign and self.keys.get("publisher"):
            res.checkpoint = self._checkpoint("mine", RULE_MINE, frontier, [], roots)
            subs = subscriptions(st)
            if subs:
                sources = []
                for sid in sorted(subs):
                    d = st.get_meta("sub_cp:" + sid.hex())
                    cp = st.checkpoint_by_digest(d) if d else None
                    if cp:
                        sources.append([sid, cp["view"], cp["seq"], d])
                full_roots = {m: st.build_root(m) for m in sorted(st.rules)}
                res.full_checkpoint = self._checkpoint("full", RULE_FULL, frontier, sources, full_roots)
            self._update_packs()
        return res

    def _checkpoint(self, view, rule, frontier, sources, roots):
        st, auth = self.store, self.authority
        last, last_d = st.latest_checkpoint(self.iid, view)
        fr = [[w, s, d] for w, (s, d) in sorted(frontier.items())]
        if last and last["frontier"] == fr and last["roots"] == roots and last["sources"] == sorted(sources) \
                and last["auth"][2] == auth.digest:
            return last
        cp = make_checkpoint(auth, view, (last["seq"] + 1) if last else 1, last_d, rule, frontier, sources, roots,
                             self.clock(), self._key("publisher"))
        cp, d = verify_checkpoint(cp, auth, view, (last["seq"], last_d) if last else None)
        st.save_checkpoint(cp, d)
        return cp

    # --- packs and garbage collection ------------------------------------------------------

    def packs(self) -> list[tuple[bytes, dict, bytes, list]]:
        return [(d, decode(m), data, decode(o)) for d, m, data, o in self.store.q("SELECT * FROM packs")]

    def _add_pack(self, items, meta, objects) -> int:
        d, data = make_pack(items)
        self.store.db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?)", (d, encode(meta), data, encode(objects)))
        return len(data)

    def _view_nodes(self, cp) -> set:
        st = self.store
        nodes = set()
        for r in cp["roots"].values():
            nodes |= tree.all_nodes(r, st.fetch_node)
        return nodes

    def _update_packs(self):
        """Maintain derived transfer packs:
        * commit-range packs (aligned blocks per writer, never change once full);
        * mine-view node packs: a snapshot plus a short chain of deltas. Nodes
          hold no plaintext (archive entries are ids/timestamps, core index
          values are null), so erasure never forces these to be rebuilt;
        * mine-view record packs: live records in content-defined chunks over
          record ids. A new or erased record changes only its own chunk; every
          other chunk keeps its digest and is never re-uploaded."""
        st = self.store
        with st.tx():
            packs = self.packs()
            have = {(m["writer"], m["from"]) for _, m, _, _ in packs if "writer" in m}
            for w in self.authority.writers:
                head = st.head_seq(self.iid, w)
                for start in range(1, head - COMMIT_BLOCK + 2, COMMIT_BLOCK):
                    if (w, start) not in have:
                        items = [("commit", st.commit_body(self.iid, w, s)) for s in range(start, start + COMMIT_BLOCK)]
                        self._add_pack(items, {"writer": w, "from": start, "to": start + COMMIT_BLOCK - 1}, [])
            cp, _ = st.latest_checkpoint(self.iid, "mine")
            if cp is None:
                return
            self._update_record_packs(packs, cp["seq"])
            views = [(d, m, data) for d, m, data, _ in packs if m.get("view") == "mine" and m["kind"] != "records"]
            latest = max((m["seq"] for _, m, _ in views), default=None)
            if latest == cp["seq"]:
                return
            nodes = self._view_nodes(cp)
            snapshot = next(((d, m, data) for d, m, data in views if m["kind"] == "snapshot"), None)
            if snapshot:
                try:
                    base_nodes = self._view_nodes(st.checkpoint_by_seq(self.iid, "mine", latest))
                    items = [("node", st.fetch_node(n)) for n in sorted(nodes - base_nodes)]
                    d, data = make_pack(items)
                    chain = sum(len(x[2]) for x in views if x[1]["kind"] == "delta") + len(data)
                    if chain <= len(snapshot[2]) // 2:
                        self._add_pack(items, {"view": "mine", "kind": "delta", "base": latest, "seq": cp["seq"]}, [])
                        return
                except tree.MissingNode:
                    pass
            # cut a new snapshot; old snapshot and deltas are dropped (and deleted
            # from hosts on the next publish)
            for d, *_ in views:
                st.db.execute("DELETE FROM packs WHERE digest=?", (d,))
            items = [("node", st.fetch_node(n)) for n in sorted(nodes)]
            self._add_pack(items, {"view": "mine", "kind": "snapshot", "base": None, "seq": cp["seq"]}, [])

    def _update_record_packs(self, packs, seq):
        st = self.store
        live = []
        for (eid,) in st.q("SELECT id FROM entities WHERE owner=? AND src IS NULL", self.iid):
            e = st.entity(eid)
            if e and e.live and st.get_object(e.entry["v"]) is not None:
                live.append(e.entry["v"])
        live.sort()
        chunks = paginate(live, RECORD_CHUNK)
        old = {d: m for d, m, _, _ in packs if m.get("kind") == "records"}
        keep = set()
        for c in chunks:
            d, _ = make_pack([("record", st.get_object(v)) for v in c])
            keep.add(d)
            if d not in old:
                self._add_pack([("record", st.get_object(v)) for v in c],
                               {"view": "mine", "kind": "records", "seq": seq, "first": c[0]}, c)
        for d in set(old) - keep:
            st.db.execute("DELETE FROM packs WHERE digest=?", (d,))

    def gc(self) -> int:
        """Drop local tree nodes not needed by recent checkpoints, current roots,
        or retained source evidence. Returns the number of nodes removed."""
        st = self.store
        roots = []
        for view in ("mine", "full"):
            for cp in st.recent_checkpoints(self.iid, view, NODE_RETAIN):
                roots.extend(cp["roots"].values())
        roots += [decode(v) for k, v in st.q("SELECT k, v FROM meta WHERE k LIKE 'root:%'")]
        keep = set()
        for r in roots:
            if st.has_node(r):
                keep |= tree.all_nodes(r, st.fetch_node)
        return st.gc_nodes(keep)

    def _erase(self) -> list:
        """Erase own payloads/blobs that covered ops introduced but that are no
        longer reachable from any live entity (deleted or superseded)."""
        st = self.store
        reachable = set()
        for (eid,) in st.q("SELECT id FROM entities WHERE owner=? AND src IS NULL", self.iid):
            e = st.entity(eid)
            if e and e.live:
                reachable.add(e.entry["v"])
                for emb in (e.record or {}).get("embeds") or []:
                    reachable.add(emb["id"])
        covered = st.covered(self.iid)
        erased = []
        with st.tx():
            for w, s in covered.items():
                for (body,) in st.q("SELECT body FROM ops WHERE owner=? AND writer=? AND seq<=?", self.iid, w, s):
                    op = decode(body)
                    v = op.get("v")
                    if v is None or v in reachable:
                        continue
                    data = st.get_object(v)
                    if data is None:
                        continue
                    for emb in decode(data).get("embeds") or []:
                        if emb["id"] not in reachable and st.get_object(emb["id"]) is not None:
                            st.erase_object(emb["id"])
                            erased.append(emb["id"])
                    st.erase_object(v)
                    erased.append(v)
        return erased

    # --- publish ---------------------------------------------------------------------------------

    def publication(self) -> tuple[dict[str, bytes], list[str]]:
        """Files this device is responsible for on the shared location, and
        paths to erase. Only paths this device owns are included."""
        st = self.store
        files: dict[str, bytes] = {}
        erase: list[str] = []
        if self.keys.get("controller"):
            files[layout.IDENTITY] = self.envelope_bytes
        wid = self.keys.get("wid")
        if wid:
            head = st.head_seq(self.iid, wid)
            for seq in range(1, head + 1):
                files[layout.commit(wid, seq)] = st.commit_body(self.iid, wid, seq)
            if head:
                files[layout.writer_head(wid)] = st.commit_body(self.iid, wid, head)
            # objects introduced by this writer's ops (erased ones are removed)
            for (body,) in st.q("SELECT body FROM ops WHERE owner=? AND writer=?", self.iid, wid):
                v = decode(body).get("v")
                if v is None:
                    continue
                data = st.get_object(v)
                if data is None:
                    erase.append(layout.obj(v))
                    continue
                files[layout.obj(v)] = data
                for emb in decode(data).get("embeds") or []:
                    b = st.get_object(emb["id"])
                    if b is not None:
                        files[layout.obj(emb["id"])] = b
        if self.keys.get("publisher"):
            # builder also erases anything it knows is erased (e.g. another device's post)
            for (oid,) in st.q("SELECT id FROM objects WHERE data IS NULL"):
                if owner_of(oid) == self.iid:
                    erase.append(layout.obj(oid))
            for view in ("mine", "full"):
                recent = st.recent_checkpoints(self.iid, view, NODE_RETAIN)
                if not recent:
                    continue
                # nodes of the last few checkpoints stay hosted so that readers in
                # the middle of a sync across a head change still find them
                for c in recent:
                    for r in c["roots"].values():
                        try:
                            for n in tree.all_nodes(r, st.fetch_node):
                                files[layout.node(n)] = st.fetch_node(n)
                        except tree.MissingNode:
                            pass  # older nodes already collected locally
                cp = recent[0]
                for (body,) in st.q("SELECT body FROM checkpoints WHERE owner=? AND view=?", self.iid, view):
                    c = decode(body)
                    files[layout.view_checkpoint(view, c["seq"])] = body
                files[layout.view_head(view)] = encode(cp)
                if view == "full":
                    files.update(self._source_evidence(cp))
            catalog = []
            for d, meta, data, _ in self.packs():
                files[pack_path(d)] = data
                catalog.append({**meta, "d": d, "size": len(data)})
            files[CATALOG] = make_catalog(catalog)
        return files, sorted(set(erase) - set(files))

    def _source_evidence(self, full_cp) -> dict[str, bytes]:
        """Serve imported sources' evidence so `full` is verifiable by others:
        source envelope, checkpoints, proof nodes, and imported payloads."""
        st = self.store
        files = {}
        for sid, view, _seq, d in full_cp["sources"]:
            pre = layout.source_prefix(sid)
            files[pre + layout.IDENTITY] = encode(st.envelope(sid))
            for (cpd,) in st.q("SELECT DISTINCT src FROM entities WHERE owner=? AND src IS NOT NULL", sid):
                cp = st.checkpoint_by_digest(cpd)
                files[pre + layout.view_checkpoint(cp["view"], cp["seq"])] = encode(cp)
            cp = st.checkpoint_by_digest(d)
            files[pre + layout.view_head(view)] = encode(cp)
            for (n,) in st.q("SELECT digest FROM source_nodes WHERE source=?", sid):
                files[pre + layout.node(n)] = st.fetch_node(n)
            for (eid,) in st.q("SELECT id FROM entities WHERE owner=? AND src IS NOT NULL", sid):
                e = st.entity(eid)
                if e.live and e.record is not None:
                    files[pre + layout.obj(e.entry["v"])] = st.get_object(e.entry["v"])
        return files

    def notify(self, endpoints: list[str], view: str = "mine") -> int:
        """Send push hints for the latest checkpoint. Returns how many were accepted."""
        cp, _ = self.store.latest_checkpoint(self.iid, view)
        if cp is None:
            return 0
        h = make_hint(self.iid, view, cp["seq"], self.authority.locations)
        return sum(send_hint(e, h) for e in endpoints)

    def publish(self, target: Target, extra: dict[str, bytes] | None = None) -> dict:
        files, erase = self.publication()
        if extra:
            files.update(extra)
        return publish_files(self.store, target, files, erase)


# derived protocol artifacts that are garbage-collected from hosts when they
# leave the published set (old tree nodes past the retention window, old packs)
GC_PREFIXES = (layout.ROOT + "n/", layout.ROOT + "p/")


def publish_files(store: Store, target: Target, files: dict[str, bytes], erase: Iterable[str] = ()) -> dict:
    """Manifest-based publication with strict no-op: write only paths whose
    bytes changed since the last publish to this target; delete paths we
    previously published that are gone. Staging order: immutable artifacts,
    then mutable heads, then deletions (erasure after the new checkpoint)."""
    old = {p: d for p, d in store.q("SELECT path, digest FROM published WHERE target=?", target.name)}
    new = {p: file_digest(b) for p, b in files.items()}
    order = sorted(files, key=lambda p: (layout.is_mutable(p), p == layout.view_head("mine"), p))
    written = []
    for p in order:
        if old.get(p) != new[p]:
            target.put(p, files[p])
            written.append(p)
            store.db.execute("INSERT OR REPLACE INTO published VALUES(?,?,?)", (target.name, p, new[p]))
    deleted = []
    # Protocol artifacts (commits, nodes, checkpoints, objects) are only removed
    # by explicit erasure; vanished derived files (pages etc.) are removed.
    vanished = {p for p in set(old) - set(files) if not p.startswith(layout.ROOT) or p.startswith(GC_PREFIXES)}
    for p in sorted(vanished | set(erase)):
        if old.get(p) == b"":
            continue  # already erased
        target.delete(p)
        deleted.append(p)
        store.db.execute("INSERT OR REPLACE INTO published VALUES(?,?,?)", (target.name, p, b""))
    finish = getattr(target, "finish", None)
    if finish is not None:
        finish()
    return {"written": written, "deleted": deleted}
