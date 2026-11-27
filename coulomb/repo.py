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
from .ids import b32, object_id, owner_of
from .hints import make_hint, send_hint
from .index import CORE_RULES, IndexRule
from .pack import CATALOG, COMMIT_BLOCK, make_catalog, make_pack, pack_path
from .store import Store
from .sync import Selection, fetch_catalog, fetch_identity, follow, pull_writer, subscriptions, sync_source
from .files import DirFiles
from .transport import Fetcher, Target
from .writer import accepted_limit, check_commit, make_commit, op_create, op_delete, op_edit

RECORD_MAX = 256 * 1024
CORE_RULE_NAMES = {r.name for r in CORE_RULES}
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
        self._auth: tuple[bytes, VerifiedAuthority] | None = None

    # --- construction ---------------------------------------------------------------

    @staticmethod
    def _open_store(path, rules, owner):
        """Device layout: files/ (content at published paths: a partial clone),
        cache/ (device-private derived data), index.sqlite (rebuildable index)."""
        if path is None:
            return Store(":memory:", rules, owner=owner)
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        return Store(str(p / "index.sqlite"), rules, files=DirFiles(p / "files"), cache=DirFiles(p / "cache"),
                     owner=owner)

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
        store = cls._open_store(path, rules, iid)
        store.save_identity(verify_identity(make_envelope(g, None, auth), iid))
        keys = {"identity": iid, "controller": controller.seed, "writer": writer.seed, "wid": wid,
                "publisher": publisher.seed}
        repo = cls(path, store, keys, clock)
        repo._save_keys()
        return repo, rec

    @classmethod
    def open(cls, path, rules: Iterable[IndexRule] = (), clock=now_ms) -> Repo:
        keys = decode((Path(path) / "keys.cbor").read_bytes())
        return cls(path, cls._open_store(path, rules, keys["identity"]), keys, clock)

    @classmethod
    def join(cls, path, iid: bytes, envelope, label: str = "device", rules=(), clock=now_ms) -> Repo:
        """A new device for an existing identity. It holds only a fresh writer key
        until the controller grants it (see `writer_request` / `grant_writer`)."""
        store = cls._open_store(path, rules, iid)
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
        """Our verified authority (cached per stored envelope revision)."""
        seen = self.store.last_seen(self.iid)
        if self._auth is None or self._auth[0] != seen:
            self._auth = (seen, verify_identity(self.store.envelope(self.iid), self.iid))
        return self._auth[1]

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
            end = [seq, self.store.commit_digest(self.iid, wid, seq)] if seq else "none"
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
        prev = self.store.commit_digest(self.iid, wid, seq - 1)
        c = make_commit(self.iid, wid, seq, prev, self.clock(), ops, self.writer_key)
        c, d = check_commit(c, self.authority)
        with self.store.tx():
            status = self.store.insert_commit(c, d)
            if status != "new":
                raise RepoError(f"local commit not appended: {status}")
            self.store.write_file(layout.writer_head(wid), encode(c))
        self.fold()  # own writes are visible locally at once; build() publishes them
        return c

    def fold(self) -> set:
        """Fold accepted ops of this identity into local entity state and
        indexes (cheap: only affected entities). Runs after every local commit
        and pull; build() adds roots, erasure, checkpoints and packs."""
        st = self.store
        changed = st.advance(self.iid, self._limits())
        if changed:
            pending = set(st.get_meta("unbuilt", []))
            st.set_meta("unbuilt", sorted(pending | changed))
        return changed

    def _limits(self) -> dict[bytes, int]:
        """Accepted seq per writer. The common case (no revocation terminal, no
        fork) is the chain head, which insert_commit keeps gap-free: O(1)."""
        st, out = self.store, {}
        for w, g in self.authority.writers.items():
            fork = st.fork_seq(self.iid, w)
            if g.get("end") is None and fork is None:
                out[w] = st.head_seq(self.iid, w)
            else:
                out[w] = accepted_limit(g, st.chain(self.iid, w), fork)
        return out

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

    # --- index recovery ---------------------------------------------------------------------

    def rebuild_index(self) -> Store:
        """Recreate the SQLite index from the files alone (O(local content)).

        Own state is refolded from our signed commits and records; tree node
        reference counts are recounted from the retained checkpoints; imported
        state is re-verified from the source evidence we hold (their signed
        heads, nodes and records under coulomb/src/<id>/), with no network.
        Derived-view memos are not recovered (they are a cache): create
        engines/apps again on the returned store."""
        old = self.store
        rules = [r for name, r in old.rules.items() if name not in CORE_RULE_NAMES]
        files, cache = old.files, old.cache
        try:  # targets fully caught up stay so (if the old index is readable at all)
            top = old.q1("SELECT MAX(seq) FROM journal")[0] or 0
            synced = [n for n, c in old.q("SELECT name, cursor FROM targets") if c >= top]
        except Exception:  # noqa: BLE001 - a damaged index is the reason to rebuild
            synced = []
        old.db.close()
        if old.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                Path(old.path + suffix).unlink(missing_ok=True)
        st = Store(old.path, rules, files=files, cache=cache, owner=self.iid)
        self.store, self._auth = st, None
        for path in list(cache.list("memo/")):
            cache.delete(path)
        with st.tx():
            auth = verify_identity(files.get(layout.IDENTITY), self.iid)
            st.save_identity(auth)
            for wid in auth.writers:
                seq = 1
                while (data := files.get(layout.commit(wid, seq))) is not None:
                    c, d = check_commit(data, auth)
                    if st.insert_commit(c, d) != "new":
                        break
                    seq += 1
            self._rebuild_checkpoints(auth)
            cps = [st.latest_checkpoint(self.iid, v)[0] for v in ("mine", "full")]
            signed = {}
            for cp in filter(None, cps):
                for w, sq, _d in cp["frontier"]:
                    signed[w] = max(signed.get(w, 0), sq)
            for v, w, sq in st.q("SELECT v, writer, MAX(seq) FROM ops WHERE owner=? AND v IS NOT NULL GROUP BY v",
                                 self.iid):
                data = files.get(layout.obj(v))
                if data is not None:
                    st.put_object(v, "record", data)
                    for emb in decode(data).get("embeds") or []:
                        if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                            blob = files.get(layout.obj(emb["id"]))
                            if blob is not None:
                                st.put_object(emb["id"], "blob", blob)
                elif sq <= signed.get(w, 0):
                    # we signed coverage of it, so it was held and since erased
                    st.db.execute("INSERT OR IGNORE INTO objects VALUES(?,?,0)", (v, "record"))
        self.fold()
        reachable = self._recount_nodes()
        keep = {layout.node(d) for d in reachable}
        for path in list(files.list(layout.ROOT + "n/")):
            if path not in keep:
                st.delete_file(path)  # orphans from a crash between write and index
        for m in sorted(st.rules):
            st.build_root(m, own=True)
        self._rebuild_packs()
        st.db.execute("DELETE FROM new_nodes")
        st.db.execute("DELETE FROM erase_queue")
        st.db.execute("DELETE FROM records_dirty")
        # imported state: re-verify from local evidence
        local = LocalEvidence(st)
        for iid, body in decode(cache.get("subs.cbor") or encode([])):
            body = decode(body)
            sels = [Selection.from_cbor(x) for x in body["selections"]]
            follow(st, iid, body["locations"], sels)
            local.bases[iid] = body["locations"]
            sync_source(st, iid, local)
        for m in sorted(st.rules):
            st.build_root(m)
        st.set_meta("unbuilt", [])
        # files were identical, so the journal holds only real changes (orphan deletions)
        for name in synced:
            st.set_target_cursor(name, 0)
        return st

    def _rebuild_checkpoints(self, auth):
        st = self.store
        for view in ("mine", "full"):
            seq, prev = 1, None
            while (data := st.files.get(layout.view_checkpoint(view, seq))) is not None:
                cp, d = verify_checkpoint(data, auth, view, prev)
                st.save_checkpoint(cp, d)
                prev, seq = (cp["seq"], d), seq + 1

    def _recount_nodes(self) -> set[bytes]:
        """Re-insert own nodes reachable from retained checkpoint roots, children
        first, so reference counts come out exactly as incremental upkeep has them."""
        st, done = self.store, set()

        def visit(d):
            if d in done:
                return
            data = st.files.get(st.node_path(d))
            if data is None:
                return
            node = decode(data)
            if node.get("l", 0) > 0:
                for e in node["e"]:
                    visit(e[1])
            st.put_node(data)
            done.add(d)

        with st.tx():
            for view in ("mine", "full"):
                for cp in st.recent_checkpoints(self.iid, view, NODE_RETAIN):
                    for r in cp["roots"].values():
                        visit(r)
                        st.pin_node(r)
        return done

    def _rebuild_packs(self):
        from .pack import read_catalog

        st = self.store
        try:
            catalog = read_catalog(st.files.get(CATALOG))
        except ValueError:
            catalog = []
        with st.tx():
            for e in catalog:
                meta = {k: v for k, v in e.items() if k != "d"}
                if st.files.exists(pack_path(e["d"])):
                    st.db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?,?,?)",
                                  (e["d"], encode(meta), encode([]), meta.get("kind"), meta.get("first"),
                                   meta.get("last")))
                    if "writer" in meta:
                        k = "commitpack:" + meta["writer"].hex()
                        st.set_meta(k, max(st.get_meta(k, 1), meta["to"] + 1))

    # --- sources -------------------------------------------------------------------------------

    def follow(self, iid: bytes, locations: list[str], selections: list[Selection]):
        follow(self.store, iid, locations, selections)

    def sync(self, fetcher: Fetcher) -> dict:
        return {iid: sync_source(self.store, iid, fetcher) for iid in subscriptions(self.store)}

    # --- build ---------------------------------------------------------------------------------

    def build(self, sign: bool = True) -> BuildResult:
        """Fold accepted ops into the archive, update indexes and trees, erase
        unreachable content, and (if this device is a publisher) sign checkpoints.
        Signing is skipped when nothing a checkpoint attests has changed.

        Every step is incremental: roots fold only `tree_dirty` keys (touching
        only the paths they change), erasure drains `erase_queue`, packs drain
        `new_nodes` / `records_dirty`, and retention moves pins."""
        st = self.store
        auth = self.authority
        self.fold()
        changed = set(st.get_meta("unbuilt", []))
        st.set_meta("unbuilt", [])
        erased = self._erase()
        covered = st.covered(self.iid)
        frontier = {w: (covered.get(w, 0), st.commit_digest(self.iid, w, covered.get(w, 0))) for w in auth.writers}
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
        self.gc()  # O(garbage): nodes that just left the retention window
        st.prune_changes()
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
        with st.tx():
            st.save_checkpoint(cp, d)
            st.write_file(layout.view_head(view), encode(cp))
            # retention: nodes of the last NODE_RETAIN checkpoints stay (locally
            # and on hosts) so readers mid-sync across a head change find them
            for r in cp["roots"].values():
                st.pin_node(r)
            old = st.checkpoint_by_seq(self.iid, view, cp["seq"] - NODE_RETAIN)
            if old is not None:
                for r in old["roots"].values():
                    st.unpin_node(r)
        return cp

    # --- packs and garbage collection ------------------------------------------------------

    def packs(self) -> list[tuple[bytes, dict, bytes, list]]:
        st = self.store
        return [(d, m, st.pack_data(d), st.pack_objects(d)) for d, m in st.packs()]

    def _add_pack(self, items, meta, objects) -> int:
        d, data = make_pack(items)
        self.store.add_pack(d, data, meta, objects)
        return len(data)

    def _update_packs(self):
        """Maintain derived transfer packs, each step proportional to what changed:
        * commit-range packs: aligned blocks of COMMIT_BLOCK per writer (never
          change once full), resumed from the last packed block;
        * mine-view node packs: a snapshot plus a chain of deltas of the nodes
          created since (from `new_nodes`); a new snapshot (one full walk) only
          when the deltas reach half its size, so its cost is amortized O(1);
        * record packs: live records in content-defined runs over record ids
          (`records_dirty`); only runs containing a changed record are rebuilt.
        Nodes hold no plaintext, so erasure never forces a node pack rebuild."""
        st = self.store
        with st.tx():
            changed = False
            for w in self.authority.writers:
                head = st.head_seq(self.iid, w)
                start = st.get_meta("commitpack:" + w.hex(), 1)
                while start + COMMIT_BLOCK - 1 <= head:
                    items = [("commit", st.commit_body(self.iid, w, s)) for s in range(start, start + COMMIT_BLOCK)]
                    self._add_pack(items, {"writer": w, "from": start, "to": start + COMMIT_BLOCK - 1}, [])
                    start += COMMIT_BLOCK
                    st.set_meta("commitpack:" + w.hex(), start)
                    changed = True
            cp, _ = st.latest_checkpoint(self.iid, "mine")
            if cp is not None:
                changed |= self._update_record_packs(cp["seq"])
                changed |= self._update_node_packs(cp)
            if changed:
                # O(#packs) metadata (≈ N/64 entries), no pack bytes read
                catalog = [{**m, "d": d} for d, m in st.packs()]
                st.write_file(CATALOG, make_catalog(catalog))

    def _update_node_packs(self, cp) -> bool:
        st = self.store
        views = [(d, m) for d, m in st.packs(("snapshot", "delta")) if m.get("view") == "mine"]
        latest = max((m["seq"] for _, m in views), default=None)
        if latest == cp["seq"]:
            return False
        new = [d for (d,) in st.q("SELECT digest FROM new_nodes")]
        st.db.execute("DELETE FROM new_nodes")
        snapshot = next(((d, m) for d, m in views if m["kind"] == "snapshot"), None)
        if snapshot is not None:
            items = [("node", data) for data in (st.files.get(st.node_path(d)) for d in sorted(new)) if data]
            d, data = make_pack(items)
            chain = sum(m.get("size", 0) for _, m in views if m["kind"] == "delta") + len(data)
            if chain <= snapshot[1].get("size", 0) // 2:
                st.add_pack(d, data, {"view": "mine", "kind": "delta", "base": latest, "seq": cp["seq"],
                                      "size": len(data)}, [])
                return True
        for d, _ in views:
            st.delete_pack(d)
        nodes = set()
        for r in cp["roots"].values():
            nodes |= tree.all_nodes(r, st.fetch_node)
        d, data = make_pack([("node", st.fetch_node(n)) for n in sorted(nodes)])
        st.add_pack(d, data, {"view": "mine", "kind": "snapshot", "base": None, "seq": cp["seq"],
                              "size": len(data)}, [])
        return True

    def _update_record_packs(self, seq) -> bool:
        st = self.store
        dirty = [v for (v,) in st.q("SELECT v FROM records_dirty")]
        st.db.execute("DELETE FROM records_dirty")
        if not dirty:
            return False
        own = "owner=? AND src IS NULL"
        done = set()
        for x in sorted(dirty):
            r = st.q1(f"SELECT MAX(v) FROM entities WHERE {own} AND vb=1 AND v<?", self.iid, x)
            lo = r[0] if r else None
            r = st.q1(f"SELECT MIN(v) FROM entities WHERE {own} AND vb=1 AND v>=?", self.iid, x)
            hi = r[0] if r else None
            if (lo, hi) in done:
                continue
            done.add((lo, hi))
            # old packs overlapping this run (runs merge/split as boundary records come and go)
            for (d,) in st.q("SELECT digest FROM packs WHERE kind='records' AND last>? AND (? IS NULL OR first<=?)",
                             lo or b"", hi, hi):
                st.delete_pack(d)
            sql = f"SELECT v FROM entities WHERE {own} AND v IS NOT NULL" + (" AND v>?" if lo else "") + \
                (" AND v<=?" if hi else "") + " ORDER BY v"
            args = [self.iid] + ([lo] if lo else []) + ([hi] if hi else [])
            run = [(v, data) for (v,) in st.q(sql, *args) if (data := st.get_object(v)) is not None]
            for i in range(0, len(run), 3 * RECORD_CHUNK):
                part = run[i:i + 3 * RECORD_CHUNK]
                self._add_pack([("record", data) for _, data in part],
                               {"view": "mine", "kind": "records", "seq": seq, "first": part[0][0],
                                "last": part[-1][0]}, [v for v, _ in part])
        return True

    def gc(self) -> int:
        """Delete own tree nodes that no retained checkpoint, cached root, or
        other node references (reference counts: O(garbage)). Deletions are
        journaled, so the next publish removes them from hosts too."""
        return self.store.collect_nodes()

    def _erase(self) -> list:
        """Erase own payloads/blobs that lost their last reference from current
        state (deleted or superseded), draining `erase_queue`. Values of ops not
        yet covered are kept until coverage reaches them."""
        st = self.store
        covered = st.covered(self.iid)
        erased = []
        with st.tx():
            while True:
                batch = [o for (o,) in st.q("SELECT oid FROM erase_queue LIMIT 512")]
                if not batch:
                    break
                for oid in batch:
                    st.db.execute("DELETE FROM erase_queue WHERE oid=?", (oid,))
                    if owner_of(oid) != self.iid or st.referenced(oid) or st.get_object(oid) is None:
                        continue
                    pending = st.q("SELECT writer, seq FROM ops WHERE owner=? AND v=?", self.iid, oid)
                    if any(seq > covered.get(w, 0) for w, seq in pending):
                        continue
                    data = st.get_object(oid)
                    if pending:  # a record: its embeds may now be unreferenced too
                        for emb in decode(data).get("embeds") or []:
                            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes):
                                st.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (emb["id"],))
                    st.erase_object(oid)
                    erased.append(oid)
        return erased

    # --- publish ---------------------------------------------------------------------------------

    def publishable(self, path: str) -> bool:
        """Which files this device may publish. Content-addressed or signed
        immutable files are safe from anyone; mutable files only from the role
        that produces them (a stale copy would otherwise roll a location back)."""
        if not path.startswith(layout.ROOT):
            return True  # rendered site files written on this device
        if path == layout.IDENTITY:
            return bool(self.keys.get("controller"))
        if path.startswith(layout.ROOT + "w/"):
            if path.endswith(layout.MUTABLE_SUFFIX):
                wid = self.keys.get("wid")
                return wid is not None and path == layout.writer_head(wid)
            return True
        if path.startswith(layout.ROOT + "o/"):
            return True
        if path.startswith(layout.ROOT + "src/") and self.keys.get("publisher"):
            # evidence for sources we follow (a lookup's leftovers are not served)
            return path.split("/", 3)[2] in {b32(s) for s in subscriptions(self.store)} or \
                self.store.files.get(path) is None
        return bool(self.keys.get("publisher"))  # views, nodes, packs, catalog

    def write_site(self, files: dict[str, bytes]):
        """Replace the set of rendered site files with `files` (only changed
        bytes are written; vanished paths are deleted). For apps that render
        everything each time; incremental apps use `apply_outputs`."""
        write_site(self.store, files)

    def apply_outputs(self, changes: dict[str, bytes | None]):
        """Apply incremental site changes {path: bytes | None (delete)}."""
        st = self.store
        with st.tx():
            for p, data in changes.items():
                if data is None:
                    st.delete_file(p)
                else:
                    st.write_file(p, data)

    def notify(self, endpoints: list[str], view: str = "mine") -> int:
        """Send push hints for the latest checkpoint. Returns how many were accepted."""
        cp, _ = self.store.latest_checkpoint(self.iid, view)
        if cp is None:
            return 0
        h = make_hint(self.iid, view, cp["seq"], self.authority.locations)
        return sum(send_hint(e, h) for e in endpoints)

    def publish(self, target: Target, extra: dict[str, bytes] | None = None) -> dict:
        """Mirror this device's publishable files to `target`, replaying only the
        paths changed since that target's cursor (a target seen for the first
        time gets a full listing once)."""
        if extra is not None:
            self.write_site(extra)
        return publish_journal(self.store, target, self.publishable)


class LocalEvidence:
    """A Fetcher that serves a source's locations from the evidence we hold
    for it (coulomb/src/<id>/...): re-verification without network."""

    def __init__(self, store: Store):
        self.store = store
        self.bases: dict[bytes, list[str]] = {}

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        for iid, bases in self.bases.items():
            for b in bases:
                if url.startswith(b):
                    return self.store.files.get(self.store.prefix(iid) + url[len(b):])
        return None


def write_site(store: Store, files: dict[str, bytes]):
    old = set(store.get_meta("site_paths", []))
    with store.tx():
        for p, data in files.items():
            store.write_file(p, data)
        for p in old - set(files):
            store.delete_file(p)
        store.set_meta("site_paths", sorted(files))


def publish_files(store: Store, target: Target, files: dict[str, bytes]) -> dict:
    """Render-everything apps: set the site files, then publish what of them changed."""
    write_site(store, files)
    return publish_journal(store, target, lambda p: not p.startswith(layout.ROOT))


def publish_journal(store: Store, target: Target, publishable=lambda p: True) -> dict:
    """Bring `target` up to date with the store's files: writes for paths that
    exist, deletes for paths that are gone. Order: immutable content first,
    then mutable heads (the `mine` head last), then deletions, so readers never
    see a head before what it references, and erasure follows the new head."""
    cursor = store.target_cursor(target.name)
    if cursor is None:
        paths = list(store.files.list())
        top = store.q1("SELECT MAX(seq) FROM journal")[0] or 0
    else:
        paths, top = store.journal_since(cursor)
    puts, dels = {}, []
    for p in paths:
        if not publishable(p):
            continue
        data = store.files.get(p)
        if data is None:
            dels.append(p)
        else:
            puts[p] = data
    written = sorted(puts, key=lambda p: (layout.is_mutable(p), p == layout.view_head("mine"), p))
    for p in written:
        target.put(p, puts[p])
    for p in sorted(dels):
        target.delete(p)
    finish = getattr(target, "finish", None)
    if finish is not None:
        finish()
    with store.tx():
        store.set_target_cursor(target.name, top)
    return {"written": written, "deleted": sorted(dels)}
