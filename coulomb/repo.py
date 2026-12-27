"""Owner-side repository: identity management, writing, building, publishing.

One Repo = one device's local state (a Store) plus whichever keys this device
holds (controller, its own writer, publisher). Devices never write each
other's paths on the shared static location.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import hpke, layout, mentions, tree
from .box import (
    BACKUP_WID,
    BOX_BACKUP,
    BOX_PROPOSAL,
    KEYRING,
    OWN,
    SEALED,
    Box,
    BoxError,
    OwnBox,
    keyring_record,
    new_box_key,
    new_own_key,
    open_keyring,
    open_own_keyring,
    own_keyring_record,
)
from .checkpoint import (
    CHECKPOINT_MAX,
    RULE_FULL,
    RULE_MINE,
    CheckpointError,
    checkpoint_digest,
    frontier_of,
    make_checkpoint,
    verify_checkpoint,
)
from .codec import decode, encode
from . import suites
from .crypto import CryptoError, SigningKey, key_spec, verify_struct
from .files import DirFiles, HomeFiles
from .hints import handle_hint, make_hint, send_hint
from .identity import (
    CONTROLLER,
    EVERY_LOCATION,
    VerifiedAuthority,
    fresh_shares,
    identity_id,
    make_admin_cert,
    make_authority,
    make_envelope,
    make_genesis,
    make_recovery,
    make_retired,
    make_self_recovery,
    make_writer_grant,
    open_policy,
    policy_leaves,
    recovery_digest,
    share,
    verify_identity,
)
from .identity import (
    location as location_factor,
)
from .identity import (
    threshold as threshold_policy,
)
from .ids import b32, entity_key, entity_of_key, object_id, owner_of, prefix_range, record_objects
from .index import CORE_RULES, EntryError, IndexRule, parse_entry, time_prefix
from .pack import CATALOG, COMMIT_BLOCK, make_catalog, make_pack, pack_path
from .pages import mark_level
from .store import Store
from .sync import (
    NodeFetcher,
    Selection,
    SyncError,
    _carried,
    _forget_selection_state,
    _sync_selection,
    kept_subscriptions,
    fetch_catalog,
    fetch_checkpoint,
    fetch_identity,
    fetch_object,
    fetch_pack,
    follow,
    get_any,
    pull_writer,
    subscriptions,
    sync_source,
    writer_bases,
)
from .transport import Fetcher, PushRejected, Target
from .writer import (
    COMMIT_MAX,
    accepted_limit,
    check_commit,
    make_commit,
    op_create,
    op_delete,
    op_edit,
    op_entity,
)

RECORD_MAX = 256 * 1024
CHUNK = 4 * 1024 * 1024  # (a large file's chunks: each one blob)
LARGE_MAX = 256 * 1024 * 1024
EMBED_PARTS_MAX = 64  # (chunks, or smaller versions, of one embed)
CORE_RULE_NAMES = {r.name for r in CORE_RULES}
NODE_RETAIN = 3  # checkpoints per view whose tree nodes stay hosted
RECORD_CHUNK = 64  # target records per record pack
OPEN_MAX = 64  # ops an open commit gathers before a new one starts
GRACE_MS = 24 * 3600 * 1000  # replaced or folded-in files stay this long for readers with an older catalog


class RepoError(Exception):
    pass


class Locked(RepoError, BoxError):
    """This device's private tier is locked (C.K.4): the box, messages,
    rooms and circles wait for `Repo.unlock_private`."""


SAME = "same"  # (a tier's vault: the everyday one)
PRIVATE_KEYS = ("box", "dbox", "box_pending")  # the private tier (C.K.4): private/keys.sealed
from .sealed_state import DATABASES, PRIVATE_FILES, STATES  # (what else the tier holds)


class PublishConflict(RepoError):
    """No confirmed round within the allowed attempts (sustained contention)."""


def recovery_policy(keys: list[bytes], k: int, locations=(), location_k: int | None = None,
                    controller_factor: bool = False) -> dict:
    """k of the share `keys`, AND location_k (default all) of `locations`;
    with controller_factor, the controller may stand in for the shares."""
    if not 1 <= k <= len(keys):
        raise RepoError("the threshold must be between 1 and the number of recovery keys")
    shares = threshold_policy(k, [share(x) for x in keys])
    if controller_factor:
        shares = threshold_policy(1, [shares, CONTROLLER])
    if not locations:
        return shares
    locs = list(dict.fromkeys(locations))
    lk = len(locs) if location_k is None else location_k
    if not 1 <= lk <= len(locs):
        raise RepoError("the location threshold must be between 1 and the number of locations")
    return threshold_policy(2, [shares, threshold_policy(lk, [location_factor(u) for u in locs])])


class DeviceRevoked(RepoError):
    """This device's writer was revoked (or ended by a recovery)."""


class WriterStateError(RepoError):
    """This device's writer chain is behind what it has signed (lost local
    state): signing again would fork the writer. See `recover_writer`."""


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class BuildResult:
    changed_entities: set
    roots: dict
    checkpoint: dict | None = None
    full_checkpoint: dict | None = None
    erased: list = field(default_factory=list)


class Materializer:
    """A shallow device's on-demand reader (C.D): before the store answers a
    read of our own data, missing parts are read from the anchor's signed
    trees -- a range (lazily, stopping after `limit` matches) or an entity
    (point lookup + its record). Only learning: nothing is marked changed."""

    def __init__(self, repo: Repo):
        self.repo = repo
        self.busy = False
        self.fetched = 0  # distinct tree entries learned (tests/metrics)

    def _active(self) -> bool:
        st = self.repo.store
        return not self.busy and self.repo.fetcher is not None and bool(st.anchor(self.repo.iid)) \
            and not st.anchor_complete(self.repo.iid)

    def ensure_range(self, map_, lo, hi, limit, reverse, marks):
        st = self.repo.store
        if not self._active() or map_ not in st.rules:
            return
        lo_ = lo or b""
        if st.range_held(map_, lo_, hi):
            return
        root = st.get_meta(f"root:own:{map_}")
        if root is None:
            return
        self.busy = True
        try:
            with st.unguarded(), st.tx():
                n, last, done = 0, None, True
                for k, v in tree.iter_range(root, st.fetch_node, lo, hi, reverse):
                    self.fetched += st.learn_emission(map_, k, v)
                    last = k
                    if marks is None or mark_level(k) >= marks:
                        n += 1
                        if limit is not None and n >= limit:
                            done = False
                            break
                if done:
                    st.add_held(map_, lo_, hi)
                elif reverse:
                    st.add_held(map_, last, hi)
                else:
                    st.add_held(map_, lo_, last + b"\x00")
        finally:
            self.busy = False

    def count(self, map_, lo, hi) -> int | None:
        """Own keys in [lo, hi) without reading them: the cached tree's node
        counts, corrected by keys changed locally since the last fold (only
        held entities change, so their local rows are the truth). None: count
        locally (complete device, held range, or unknown map)."""
        st = self.repo.store
        if not self._active() or map_ not in st.rules or st.range_held(map_, lo or b"", hi):
            return None
        root = st.get_meta(f"root:own:{map_}")
        if root is None:
            return None
        self.busy = True
        try:
            n = tree.count_range(root, st.fetch_node, lo, hi)
            sql, args = "SELECT key FROM tree_dirty WHERE scope='own' AND map=?", [map_]
            for cond, v in (("key>=?", lo), ("key<?", hi)):
                if v is not None:
                    sql += " AND " + cond
                    args.append(v)
            for (k,) in st.q(sql, *args):
                in_tree = tree.get(root, k, st.fetch_node) is not tree.MISSING
                here = st.q1("SELECT 1 FROM emissions WHERE map=? AND key=?", map_, k) is not None
                n += here - in_tree
            return n
        finally:
            self.busy = False

    def ensure_entity(self, eid: bytes):
        st, repo = self.repo.store, self.repo
        if not self._active():
            return
        self.busy = True
        try:
            with st.unguarded(), st.tx():
                known, entry = st.base(eid)
                if not known:
                    cp = st.checkpoint_by_digest(st.get_meta("anchor_cp:" + repo.iid.hex()))
                    raw = tree.get(cp["roots"]["archive"], entity_key(eid), st.fetch_node)
                    entry = None if raw is tree.MISSING else parse_entry(eid, raw)[0]
                    st.set_base(eid, entry)
                if entry is None:
                    return
                base = st.get_meta("own_base") or repo.authority.locations[0]
                repo._fetch_value(entry, base, repo.fetcher)
                if entry["s"] == "live" and not st.has_object(entry["v"]):
                    return  # unavailable: not held
                st.set_entity(eid, entry, None, silent=True, log=False)
        finally:
            self.busy = False


class Repo:
    def __init__(self, path: str | Path | None, store: Store, keys: dict, clock=now_ms, vault=None, private_vault=SAME,
                 controller_vault=SAME):
        """vault: the everyday tier's (coulomb.vault.Vault; None: keys in
        plaintext, development only). private_vault: the private tier's vault (None:
        locked); controller_vault: the controller tier's, or a callable that returns
        it for each use. Both default to `vault` (C.K.4)."""
        self.path = Path(path) if path else None
        self.vault = vault  # coulomb.vault.Vault: keys are sealed at rest (keys.sealed)
        self._private_vault = vault if private_vault is SAME else private_vault
        self._controller = vault if controller_vault is SAME else controller_vault
        self._legacy = False  # (keys.sealed from before the tiers: private keys in it, sealed under `vault`)
        self._box = None
        self._own_box = None
        self._moved = None  # (`mine_box`: the types and store change it last looked at the box for)
        self.store = store
        store.vault = vault  # (its device state sealed at rest under the everyday tier's key)
        store.clock = clock
        self.keys = keys
        self.clock = clock
        self.iid: bytes = keys["identity"]
        self._batch: list | None = None
        self._auth: tuple[bytes, VerifiedAuthority] | None = None
        self.fetcher: Fetcher | None = None  # set by bootstrap/pull; lets a shallow device resolve on demand
        store.materializer = Materializer(self)

    # --- construction ---------------------------------------------------------------

    @staticmethod
    def _open_store(path, rules, owner):
        """Device layout: files/ (content at published paths: a partial clone),
        cache/ (device-private derived data), index.sqlite (rebuildable index)."""
        if path is None:
            return Store(":memory:", rules, owner=owner)
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        return Store(str(p / "index.sqlite"), rules, files=HomeFiles(DirFiles(p / "files")),
                     cache=DirFiles(p / "cache", 0o600), owner=owner)

    @classmethod
    def new(cls, path, locations: list[str], *, recovery: int = 1, threshold: int = 1, label: str = "primary",
            recovery_locations: list[str] = (), location_threshold: int | None = None, controller_factor=False,
            rules: Iterable[IndexRule] = (), clock=now_ms, vault=None, private_vault=SAME,
            controller_vault=SAME, signing: str | None = None) -> tuple[Repo, list[SigningKey]]:
        """New identity on this device. Returns (repo, recovery keys). The
        recovery keys are NOT stored in the repo: keep them offline.
        `signing`: which signatures its keys make (`suites.SIGN_PRESETS`;
        default `suites.SIGN_DEFAULT`).

        The recovery policy (C.P): `threshold` of the `recovery` keys, AND
        (if any) `location_threshold` (default: all) of `recovery_locations`
        published to; `controller_factor`: the controller device may stand
        in for the shares instead (it can replace itself)."""
        spec = suites.sign_spec(signing or suites.SIGN_DEFAULT)
        rec = [SigningKey.generate(*spec) for _ in range(recovery)]
        policy = recovery_policy([k.public for k in rec], threshold, recovery_locations, location_threshold,
                                 controller_factor)
        controller, writer, publisher = (SigningKey.generate(*spec) for _ in range(3))
        at = clock()
        g = make_genesis(policy, controller.public, locations, at, [k.seed for k in rec])
        iid = identity_id(g)
        wid = os.urandom(16)
        box, ring_item = new_box_key(1)
        auth = make_authority(
            iid, 0, 0, locations, {wid: make_writer_grant(writer.public, label, at, device=publisher.public)},
            {publisher.public: ["*"]}, None, at, controller, box=box,
        )
        store = cls._open_store(path, rules, iid)
        store.save_identity(verify_identity(make_envelope(g, None, auth), iid))
        keys = {"identity": iid, "controller": controller.seed, "writer": writer.seed, "wid": wid,
                "publisher": publisher.seed, "locations": list(locations), "label": label,
                "admin_cert": make_admin_cert(iid, 0, publisher.public, label, at, controller),
                "box": [ring_item], "own": [new_own_key(at)], "dbox": hpke.xwing_generate()}
        if spec[0] != 1:
            keys["sign"] = [spec[0], sorted(spec[1])]
        if recovery_locations:  # (the unused policy's location factors: only the device that made it knows)
            keys["factors"] = sorted(set(recovery_locations))
        repo = cls(path, store, keys, clock, vault, private_vault, controller_vault)
        repo._save_keys()
        return repo, rec

    @classmethod
    def open(cls, path, rules: Iterable[IndexRule] = (), clock=now_ms, vault=None, private_vault=SAME,
             controller_vault=SAME) -> Repo:
        """Open a device directory. Keys sealed at rest (keys.sealed) need the
        device's `vault`; given a vault, plaintext keys.cbor is sealed now.
        `private_vault`, `controller_vault`: the other tiers' vaults (see __init__)."""
        keys = cls.read_keys(path, vault)
        repo = cls(path, cls._open_store(path, rules, keys["identity"]), keys, clock, vault, private_vault, controller_vault)
        repo._load_tiers()
        if vault is not None and (Path(path) / "keys.cbor").exists():
            repo._save_keys()  # migrate: seal, then drop the plaintext file
        return repo

    @staticmethod
    def has_keys(path) -> bool:
        return (Path(path) / "keys.sealed").exists() or (Path(path) / "keys.cbor").exists()

    @staticmethod
    def keys_sealed(path) -> bool:
        return (Path(path) / "keys.sealed").exists()

    @staticmethod
    def seal_keys(path, vault):
        """Seal a plaintext keys.cbor in place (no-op if already sealed)."""
        from .vault import write_atomic

        p = Path(path)
        if (p / "keys.cbor").exists():
            write_atomic(p / "keys.sealed", vault.seal((p / "keys.cbor").read_bytes(), b"coulomb/keys"))
            (p / "keys.cbor").unlink()

    @staticmethod
    def read_keys(path, vault=None) -> dict:
        p = Path(path)
        if (p / "keys.sealed").exists():
            if vault is None:
                raise RepoError("this device's keys are sealed: a vault (master key) is needed")
            return decode(vault.unseal((p / "keys.sealed").read_bytes(), b"coulomb/keys"))
        return decode((p / "keys.cbor").read_bytes())

    @classmethod
    def join(cls, path, iid: bytes, envelope, label: str = "device", rules=(), clock=now_ms, vault=None,
             served=None, private_vault=SAME, controller_vault=SAME) -> Repo:
        """A new device for an existing identity. It holds only a fresh writer key
        until the controller grants it (see `writer_request` / `grant_writer`).
        served: see `verify_identity` (`sync.served_by` fetches it)."""
        store = cls._open_store(path, rules, iid)
        auth = verify_identity(envelope, iid, served=served)
        store.save_identity(auth)
        spec = key_spec(auth.controller)  # (the identity's signatures: its controller's kind of key)
        keys = {"identity": iid, "controller": None, "writer": SigningKey.generate(*spec).seed, "wid": None,
                "publisher": SigningKey.generate(*spec).seed, "label": label, "locations": list(auth.locations),
                "admin_cert": None, "box": [], "dbox": hpke.xwing_generate()}
        if spec[0] != 1:
            keys["sign"] = [spec[0], sorted(spec[1])]
        repo = cls(path, store, keys, clock, vault, private_vault, controller_vault)
        repo._save_keys()
        return repo

    # --- vault tiers (C.K.4) ------------------------------------------------------------

    @property
    def private_dir(self) -> Path | None:
        """Where the private tier's files are (kept out of platform backups)."""
        return self.path / "private" if self.path else None

    def private_path(self, name: str) -> Path | None:
        if self.path is None:
            return None
        self.private_dir.mkdir(exist_ok=True)
        return self.private_dir / name

    @property
    def private_unlocked(self) -> bool:
        return self.vault is None or self._legacy or self._private_vault is not None

    @property
    def private_vault(self):
        """The vault the private tier's files are sealed with (None: plaintext,
        development only). Raises `Locked` while it's locked."""
        if self.vault is None:
            return None
        if self._legacy:
            return self.vault
        if self._private_vault is None:
            raise Locked("this device's messages are locked")
        return self._private_vault

    @property
    def private_missing(self) -> bool:
        """Restored without its private tier (left out of backups): this
        device can't read the box or its messages; set it up again."""
        return (self.vault is not None and self.path is not None and not self._legacy
                and self.keys.get("dbox_pub") is not None and not (self.private_dir / "keys.sealed").exists())

    def restart_private(self, vault) -> bool:
        """(`private_missing`: restored without its private tier.) Start it
        again under `vault`: a new delivery key, no messaging state; device
        keys published anew (peers' sessions with this device reset), and
        the box keyring delivered again by another trusted device. Returns
        whether one can: False, the box's keys are only in its backup
        (`restore_box`), or a new box (`start_new_box`) leaves them behind."""
        if not self.private_missing:
            raise RepoError("this device's messages are here")
        self._private_vault = self.vault if vault is SAME else vault
        self._drop_messaging()  # (anything left over from before)
        for k in PRIVATE_KEYS:
            self.keys.pop(k, None)
        self.keys["dbox"] = hpke.xwing_generate()
        self._save_keys()
        if self.box_trusted():
            self.dm.ensure_devkeys(force=True)
        return self._box_elsewhere()

    def _box_elsewhere(self) -> bool:
        """Another active device trusted with the box, that could deliver its keys."""
        me = self.keys.get("wid")
        return any(w != me and g.get("end") is None and g.get("box", True) is not False
                   for w, g in self.authority.writers.items())

    def start_new_box(self):
        """(No device holds the box's keys, and no backup key: they're gone.)
        A new box key from this device: what was sealed under the old keys
        stays unreadable."""
        box = self.authority.box
        if box is not None and box["n"] in self.box_keyring():
            raise RepoError("this device holds the box's keys")
        self._rotate_box(lambda box: self._publish_authority(box=box))

    def _load_tiers(self):
        """At open: move the private tier's files into private/, read the
        private and controller tiers that are open, and finish moving keys
        from before the tiers out of keys.sealed once the private tier is."""
        if self.path is None:
            return
        self._move_private_files()
        if self.vault is None:
            return
        self._legacy = any(self.keys.get(k) is not None for k in PRIVATE_KEYS)
        f = self.private_dir / "keys.sealed"
        if self._private_vault is not None and f.exists():
            self.keys.update(decode(self._private_vault.unseal(f.read_bytes(), b"coulomb/keys-private")))
        c = self.path / "controller.sealed"
        if c.exists() and not callable(self._controller) and self._controller is not None:
            self.keys.update(decode(self._controller.unseal(c.read_bytes(), b"coulomb/keys-controller")))
        if self._legacy and self._private_vault is not None:
            self._leave_legacy()
        elif self.keys.get("controller") and callable(self._controller):  # (from before: into its tier)
            self._save_keys()

    def _move_private_files(self):
        old = [n for n in PRIVATE_FILES if (self.path / n).exists()]
        if not old:
            return
        self.private_dir.mkdir(exist_ok=True)
        for n in old:
            for suffix in ("", "-wal", "-shm") if n in DATABASES else ("",):
                if (self.path / (n + suffix)).exists():
                    (self.path / (n + suffix)).replace(self.private_dir / (n + suffix))

    def _leave_legacy(self):
        """Keys from before the tiers: re-seal what the private tier holds
        under its own vault, then split the keys file."""
        from .vault import same_key, write_atomic

        old, new = self.vault, self._private_vault
        if not same_key(old, new):
            for name, aad in STATES.items():
                f = self.private_dir / (name + ".sealed")
                if f.exists():
                    write_atomic(f, new.seal(old.unseal(f.read_bytes(), aad), aad))
            db = self.private_dir / "items.sqlite"
            if db.exists():
                from .items import reseal

                reseal(db, old, new)
            db = self.private_dir / "dm.sqlite"  # (from before `items`: moved into it when next opened)
            if db.exists():
                _reseal_dm_log(db, old, new)
            for f in self.private_dir.glob("search.sqlite*"):  # (its sealed refs: indexed again)
                f.unlink()
        self._legacy = False
        self._save_keys()

    def unlock_private(self, vault) -> bool:
        """Open the private tier with its vault (a wrong one raises
        coulomb.vault.VaultError). Returns False if it was open."""
        if self.private_unlocked and not (self._legacy and vault is not None):
            return False
        f = self.private_dir / "keys.sealed" if self.path else None
        data = decode(vault.unseal(f.read_bytes(), b"coulomb/keys-private")) if f and f.exists() else {}
        self._private_vault = vault
        if self._legacy:
            self._leave_legacy()
        else:
            self.keys.update(data)
            self.own_keyring()  # (own keys delivered while it was locked)
        return True

    def lock_private(self) -> bool:
        """Close the private tier: its keys, messaging state and what was
        opened with them leave memory. Returns False if there was nothing to
        lock (plaintext keys, or keys from before the tiers)."""
        if self.vault is None or self._legacy or self._private_vault is None:
            return False
        for k in PRIVATE_KEYS:
            self.keys.pop(k, None)
        self._private_vault = None
        for part in (getattr(self, "_dm", None), getattr(self, "_circles", None), self._box):
            if part is not None:
                part.forget_private()
        self._forget_items()
        return True

    def _forget_items(self):
        items, self._items = getattr(self, "_items", None), None
        if items is not None:
            items.close()

    def _tier_vault(self, tier):
        v = self._controller if tier == "controller" else self._private_vault
        v = v() if callable(v) else v
        if v is None:
            raise Locked(f"this device's {tier} key is locked")
        return v

    @property
    def _holds_controller(self) -> bool:
        return bool(self.keys.get("controller") or self.keys.get("has_controller"))

    def _save_keys(self):
        from .vault import write_atomic

        if self.path is None:
            return
        if self.vault is None:
            write_atomic(self.path / "keys.cbor", encode(self.keys))
            return
        tiered = () if self._legacy else PRIVATE_KEYS
        every = {k: v for k, v in self.keys.items() if k not in tiered and k != "controller"}
        if not self._legacy:
            priv = {k: self.keys[k] for k in PRIVATE_KEYS if self.keys.get(k) is not None}
            if priv or self._private_vault is not None:
                write_atomic(self.private_path("keys.sealed"),
                             self._tier_vault("private").seal(encode(priv), b"coulomb/keys-private"))
        if self.keys.get("dbox") is not None:
            every["dbox_pub"] = self._dbox_pub()
        every["has_controller"] = self._holds_controller
        if self.keys.get("controller"):
            write_atomic(self.path / "controller.sealed", self._tier_vault("controller").seal(
                encode({"controller": self.keys["controller"]}), b"coulomb/keys-controller"))
            if callable(self._controller):
                del self.keys["controller"]  # (opened again for each use)
        elif not self._holds_controller and (self.path / "controller.sealed").exists():
            (self.path / "controller.sealed").unlink()
        write_atomic(self.path / "keys.sealed", self.vault.seal(encode(every), b"coulomb/keys"))
        plain = self.path / "keys.cbor"
        if plain.exists():
            plain.unlink()

    def _dbox_pub(self) -> bytes:
        seed = self.keys["dbox"]
        if getattr(self, "_dbox_cache", (None,))[0] != seed:
            self._dbox_cache = (seed, hpke.xwing_public(seed))
        return self._dbox_cache[1]

    def _key(self, name) -> SigningKey:
        seed = self.keys.get(name)
        if seed is None and name == "controller" and self.keys.get("has_controller") and self.path:
            v = self._tier_vault("controller")
            seed = decode(v.unseal((self.path / "controller.sealed").read_bytes(), b"coulomb/keys-controller"))[
                "controller"]
        if seed is None:
            raise RepoError(f"this device has no {name} key")
        return SigningKey(seed, *self.sign_spec)

    @property
    def sign_spec(self) -> tuple[int, frozenset]:
        """(algorithm, light domains) of this device's keys (`suites.SIGN_PRESETS`)."""
        got = self.keys.get("sign")
        return (got[0], frozenset(got[1])) if got else (1, frozenset())

    @property
    def signing(self) -> str | None:
        """This device's signatures, as a preset's name (None: a custom spec)."""
        return suites.sign_preset(self.sign_spec)

    @property
    def writer_key(self) -> SigningKey:
        return self._key("writer")

    # --- identity / authority -------------------------------------------------------------

    @property
    def authority(self) -> VerifiedAuthority:
        """Our verified authority (cached per stored envelope revision)."""
        seen = self.store.last_seen(self.iid)
        if self._auth is None or self._auth[0] != seen:
            # what the store holds was verified (location factors included) before it was saved
            self._auth = (seen, verify_identity(self.store.envelope(self.iid), self.iid, served=EVERY_LOCATION))
        return self._auth[1]

    @property
    def envelope_bytes(self) -> bytes:
        return encode(self.store.envelope(self.iid))

    @property
    def device_key(self) -> bytes | None:
        """This device's public publisher/admin key."""
        seed = self.keys.get("publisher")
        if seed is None:
            return None
        if getattr(self, "_device_pub", (None,))[0] != (seed, self.sign_spec):
            self._device_pub = ((seed, self.sign_spec), self._key("publisher").public)
        return self._device_pub[1]

    def is_publisher(self, view: str = "mine") -> bool:
        """Does the authority grant this device's key publishing `view`?"""
        key = self.device_key
        return key is not None and self.authority.publisher_may_sign(key, view)

    @property
    def is_admin(self) -> bool:
        """Can this device sign authority updates (controller, or a valid admin cert)?"""
        if self._holds_controller:
            return True
        key = self.device_key
        return key is not None and self.authority.may_sign_authority(key, self.keys.get("admin_cert"))

    @property
    def controller_away(self) -> bool:
        """Is the controller kept under a key this device has only when it's given one
        (`keep_controller_with`: a passkey's, C.L.6), and not given it now?"""
        return (self._holds_controller and not self.keys.get("controller") and callable(self._controller)
                and self._controller() is None)

    @property
    def admin_now(self) -> bool:
        """An admin that can sign now, without asking anyone (what background upkeep needs)."""
        return self.is_admin and not self.controller_away

    def keep_controller_with(self, opener):
        """(C.L.6: the controller off the server.) From now on the controller key is sealed under
        the vault `opener()` returns, which this device has only while someone gives it one (a
        passkey's secret, for one action); and this device is no admin otherwise: its key's admin
        power is revoked (it still publishes), so the admin cert that named it, kept anywhere, is
        worth nothing, and it keeps none. `opener()` must return the vault now."""
        if not self._holds_controller:
            raise RepoError("this device doesn't hold the controller")
        if opener() is None:
            raise Locked("no key to keep the controller under")
        ctl, cur, key = self._key("controller"), self.authority, self.device_key
        if key not in cur.revoked:
            self._publish_authority(revoked=sorted(set(cur.revoked) | {key}), controller=ctl)
        self.keys.update(admin_cert=None, controller=ctl.seed, has_controller=True)
        self._controller = opener
        self._save_keys()

    def _authority_signer(self, gen: int):
        """(signing key, admin cert or None) for an authority of generation `gen`:
        the controller if it's open, else the admin cert, else the controller
        opened for this once (its tier may ask the user)."""
        if self.keys.get("controller"):
            return self._key("controller"), None
        cert = self.keys.get("admin_cert")
        if self._holds_controller and (cert is None or cert["gen"] != gen or cert["key"] in self.authority.revoked):
            return self._key("controller"), None
        if cert is None or cert["gen"] != gen:
            raise RepoError("this device is not an admin (it needs an admin cert for this generation)")
        if cert["key"] in self.authority.revoked:
            raise RepoError("this device's admin key has been revoked")
        return self._key("publisher"), cert

    def _publish_authority(self, *, writers=None, publishers=None, locations=None, gen=None, chain="keep",
                           controller: SigningKey | None = None, retired="keep", revoked=None, box="keep",
                           services="keep", aggregate="keep", handles="keep"):
        """Sign and store the next authority state, as the controller or as an
        admin (the envelope then carries this device's admin cert)."""
        cur = self.authority
        env = self.store.envelope(self.iid)
        gen = cur.gen if gen is None else gen
        if controller is not None:
            key, admin = controller, None
        else:
            key, admin = self._authority_signer(gen)
        if revoked is None:
            revoked = cur.revoked if gen == cur.gen else ()
        auth = make_authority(
            self.iid, gen, cur.rev + 1,
            cur.locations if locations is None else locations,
            cur.writers if writers is None else writers,
            {k: sorted(v) for k, v in (cur.publishers if publishers is None else publishers).items()},
            cur.digest, self.clock(), key,
            cur.retired if retired == "keep" else retired,
            revoked,
            cur.box if box == "keep" else box,
            cur.services if services == "keep" else services,
            cur.aggregate if aggregate == "keep" else aggregate,
            cur.handles if handles == "keep" else handles,
        )
        new_env = make_envelope(env["genesis"], env["chain"] if chain == "keep" else chain, auth, admin)
        # our own location factors are met by publishing this to them (readers check that)
        verified = verify_identity(new_env, self.iid, cur.seen, served=EVERY_LOCATION)
        self.store.save_identity(verified)
        return verified

    @property
    def revoked(self) -> bool:
        """Has the authority ended this device's writer (revoke_device, take_over)?"""
        wid = self.keys.get("wid")
        if wid is None:
            return False
        g = self.authority.writers.get(wid)
        return g is None or g.get("end") is not None

    def device_request(self, inbox: list[str] | None = None) -> dict:
        """What a new device hands to an admin device: its writer key and its
        device key (publisher, and admin once certified). `inbox`: where this
        device will upload its commits and objects, if not to the identity's
        locations (e.g. a bucket prefix only it can write)."""
        req = {"key": self.writer_key.public, "label": self.keys.get("label", "device")}
        if self.keys.get("publisher"):
            req["device"] = self._key("publisher").public
        if self.keys.get("dbox") or self.keys.get("dbox_pub"):
            req["dbox"] = self._dbox_pub() if self.keys.get("dbox") else self.keys["dbox_pub"]
        if inbox:
            req["inbox"] = list(inbox)
        return req

    writer_request = device_request

    def grant_device(self, request: dict, scope: dict | None = None, views=("mine",), history: bool = False,
                     box: bool = True) -> bytes:
        """(Admin.) Grant a device: its writer, plus a publisher grant for its
        device key over `views` (every device builds and publishes `mine`,
        C.D; views=() grants only the writer). `scope` ({"types": [...],
        "delete": bool}) limits what its ops may introduce (e.g. a
        posting-only web session). Scoped devices and devices with an inbox
        (no credentials for the location) get no publisher grant. With
        `history`, this device's message history is sealed to it (C.B.7).
        It joins our message groups by itself once it published its device
        keys (`Messenger.sync`). box=False: not trusted with the box (C.K.2):
        no box keyring, no messaging. A trusted device's box keyring comes
        from here if this device holds it, else from one that does
        (`box_upkeep`)."""
        wid = os.urandom(16)
        writers = dict(self.authority.writers)
        writers[wid] = make_writer_grant(request["key"], request["label"], self.clock(),
                                         inbox=request.get("inbox"), scope=scope, device=request.get("device"),
                                         box=box)
        pubs = dict(self.authority.publishers)
        if request.get("device") and views and scope is None and not request.get("inbox"):
            pubs[request["device"]] = set(pubs.get(request["device"], set())) | set(views)
        self._publish_authority(writers=writers, publishers=pubs)
        ring = self.box_keyring() if box and self._holds_box else {}
        if request.get("dbox") and ring:  # the box keys, sealed to that device (C.B.2)
            self.create(keyring_record(self.iid, wid, request["dbox"], [[n, *k] for n, k in ring.items()]))
        own = self.own_keyring() or self.ensure_own_box()
        if request.get("dbox") and own:  # and the own box's (C.L.7)
            self.create(own_keyring_record(self.iid, wid, request["dbox"], [[i, *k] for i, k in own.items()]))
        if history and box and request.get("dbox"):
            self.dm.transfer_history(wid, request["dbox"])
        return wid

    grant_writer = grant_device

    def issue_admin(self, request: dict) -> dict:
        """(Controller.) An admin cert for a device key: that device may then
        sign authority updates itself (grant and revoke devices, change
        locations). Hand it to the device, which calls `install_admin`."""
        cur = self.authority
        return make_admin_cert(self.iid, cur.gen, request["device"], request.get("label", "device"), self.clock(),
                               self._key("controller"))

    def install_admin(self, cert: dict):
        """Store an admin cert for this device's key (checked against the
        current authority: signed by its controller, this generation, not revoked)."""
        from .crypto import verify_struct

        auth = self.authority
        pub = self._key("publisher").public
        if cert.get("key") != pub or cert.get("id") != self.iid or cert.get("gen") != auth.gen \
                or not verify_struct(auth.controller, "admin", cert) or pub in auth.revoked:
            raise RepoError("admin cert does not match this device, identity or controller generation")
        self.keys["admin_cert"] = cert
        self._save_keys()

    def revoke_admin(self, key: bytes, publisher: bool = True):
        """(Admin.) Revoke an admin key for this generation (and, by default,
        its publisher grant). Clients that saw this never accept an authority
        signed by it, or one that drops it from `revoked` (§3)."""
        cur = self.authority
        pubs = {k: v for k, v in cur.publishers.items() if not (publisher and k == key)}
        self._publish_authority(publishers=pubs, revoked=sorted(set(cur.revoked) | {key}))

    def set_writer_inbox(self, wid: bytes, inbox: list[str] | None):
        writers = dict(self.authority.writers)
        g = {k: v for k, v in writers[wid].items() if k != "inbox"}
        if inbox:
            g["inbox"] = list(inbox)
        writers[wid] = g
        self._publish_authority(writers=writers)

    def retire_writers(self) -> list[bytes]:
        """Drop revoked writers whose every accepted commit is covered by our
        latest `mine` checkpoint from the authority (into the retired chain,
        kept for auditors), so the authority, checkpoint frontiers and builder
        work stay proportional to active writers. Returns the retired ids."""
        cp, _ = self.store.latest_checkpoint(self.iid, "mine")
        if cp is None:
            return []
        fr, auth = frontier_of(cp), self.authority
        done = {}
        for w, g in auth.writers.items():
            end = g.get("end")
            if end == "none" or (isinstance(end, list) and fr.get(w) == (end[0], end[1])):
                done[w] = g
        if not done:
            return []
        d, body = make_retired(self.iid, auth.retired, done)
        with self.store.tx():
            self.store.write_file(layout.retired(d), encode(body))
        self._publish_authority(writers={w: g for w, g in auth.writers.items() if w not in done}, retired=d)
        return sorted(done)

    def revoke_writer(self, wid: bytes, end="auto"):
        """Revoke a writer, accepting its commits up to an exact terminal commit.
        end="auto": its latest commit we hold; "none": reject all of its commits."""
        writers = dict(self.authority.writers)
        if end == "auto":
            end = self._end_auto(wid)
        writers[wid] = {**writers[wid], "end": end}
        self._publish_authority(writers=writers)

    def _end_auto(self, wid: bytes):
        """A terminal for revoking `wid`: its latest commit we hold, else "none"."""
        seq = self.store.head_seq(self.iid, wid)
        return [seq, self.store.commit_digest(self.iid, wid, seq)] if seq else "none"

    def devices(self) -> list[dict]:
        """The identity's devices, from the authority: [{"wid", "label", "at",
        "active", "device" (key or None), "publisher", "admin" (the key may
        sign authority: not revoked; a cert is needed too), "box" (trusted
        with the box: reads messages and circles, C.K.2), "this"}]."""
        auth = self.authority
        out = []
        for wid, g in auth.writers.items():
            dev = g.get("device")
            out.append({"wid": wid, "label": g.get("label", ""), "at": g.get("at", 0), "active": g.get("end") is None,
                        "device": dev, "publisher": dev in auth.publishers if dev else False,
                        "revoked": dev in auth.revoked if dev else False,
                        "this": wid == self.keys.get("wid"), "scoped": "scope" in g,
                        "box": g.get("box", True) is not False})
        return sorted(out, key=lambda d: (not d["this"], -d["at"]))

    def revoke_device(self, wid: bytes):
        """(Admin.) Revoke a device in one authority revision: its writer
        (accepting its commits up to the latest we hold), its publisher grant,
        and its device key as an admin for this generation. A device that
        holds the controller key can't be revoked this way: see `take_over`."""
        if wid == self.keys.get("wid"):
            raise RepoError("this is this device: revoke it from another one")
        cur = self.authority
        g = cur.writers.get(wid)
        if g is None:
            raise RepoError("no such device")
        writers = dict(cur.writers)
        if g.get("end") is None:
            writers[wid] = {**g, "end": self._end_auto(wid)}
        dev = g.get("device")
        pubs = {k: v for k, v in cur.publishers.items() if k != dev}
        revoked = sorted(set(cur.revoked) | ({dev} if dev and dev != self.device_key else set()))
        self._change_box(lambda box: self._publish_authority(writers=writers, publishers=pubs, revoked=revoked,
                                                             box=box), g.get("box", True) is not False)

    def take_over(self, recovery_signers: list[SigningKey], label: str = "recovered device",
                  shares: int | None = None) -> list[SigningKey]:
        """Recovery with the recovery key(s), on a device that joined and
        bootstrapped (it holds every published commit): one new controller
        generation in which this device is the controller and the only
        publisher and admin; every other writer is ended at its latest
        published commit (what's published stays, nothing later is accepted),
        and every old controller key and admin cert is void. For a lost or
        stolen device -- including the one holding the old controller key.
        Returns the NEW recovery keys: the policy used is spent (C.P.2).
        `shares`: the next policy is any one of that many new keys instead
        of the same shape."""
        cur = self.authority
        controller = SigningKey.generate(*self.sign_spec)
        chain, new_keys = self._recovery_chain(recovery_signers, controller, shares=shares)
        writers = {w: ({**g, "end": self._end_auto(w)} if g.get("end") is None else g)
                   for w, g in cur.writers.items()}
        wid = os.urandom(16)
        writers[wid] = make_writer_grant(self.writer_key.public, label, self.clock(), device=self.device_key)
        self._rotate_box(lambda box: self._publish_authority(gen=cur.gen + 1, chain=chain, controller=controller,
                                                             writers=writers, publishers={self.device_key: {"*"}},
                                                             box=box))
        self.keys.update(controller=controller.seed, wid=wid, label=label,
                         admin_cert=make_admin_cert(self.iid, cur.gen + 1, self.device_key, label, self.clock(),
                                                    controller))
        self._save_keys()
        return new_keys

    def recovery_policy(self, seed: bytes) -> dict | None:
        """The identity's current (unused) recovery policy, opened with one of
        its recovery keys; None if `seed` isn't one."""
        env = self.store.envelope(self.iid)
        sealed = env["chain"][-1]["sealed"] if env["chain"] else env["genesis"]["sealed"]
        return open_policy(sealed, seed)

    def recovery_signer(self, seed: bytes) -> SigningKey:
        """The recovery key `seed`, checked against the current policy."""
        policy = self.recovery_policy(seed)
        for f in policy_leaves(policy) if policy is not None else ():
            if "share" not in f:
                continue
            try:
                return SigningKey.like(seed, f["share"])
            except CryptoError:
                continue
        raise RepoError("that isn't a recovery key of this identity (or it was already used)")

    # --- the personal box (C.B) ------------------------------------------------------------

    @property
    def dm(self):
        """This device's direct messages (`coulomb.dm.Messenger`, C.B.7)."""
        if getattr(self, "_dm", None) is None:
            from .dm import Messenger

            self._dm = Messenger(self)
        return self._dm

    def close(self):
        """Its databases closed (the store, and what it opened since: its items)."""
        items, self._items = getattr(self, "_items", None), None
        if items is not None:
            items.close()
        self.store.close()

    @property
    def items(self):
        """What this device opened, kept sealed (`coulomb.items.Items`, C.X.2):
        in the private tier, or in memory on a device that keeps no private
        state. Raises `Locked` while the private tier is."""
        if getattr(self, "_items", None) is None:
            from .items import Items, migrate_dm_log

            vault = self.private_vault
            keep = self.path is not None and not self.box_refused()
            path = self.private_path("items.sqlite") if keep else None
            old = self.private_path("dm.sqlite") if keep else None
            key = None
            if old is not None and old.exists() and not path.exists():  # (the history's key: its sets carry over)
                dm = getattr(self, "_dm", None)
                key = ((dm._st if dm is not None and dm._st else None) or self.dm._state.load()).get("hk")
            items = Items(path, vault, key)
            if old is not None and old.exists():
                migrate_dm_log(items, old, vault, "dm", lambda x: x["conv"])
            self._items = items
        return self._items

    @property
    def circles(self):
        """This identity's circles (`coulomb.circle.Circles`, C.C)."""
        if getattr(self, "_circles", None) is None:
            from .circle import Circles

            self._circles = Circles(self)
        return self._circles

    @property
    def box(self):
        """This identity's personal box (`coulomb.box.Box`)."""
        if self._box is None:
            self._box = Box(self)
        return self._box

    def box_keyring(self) -> dict:
        """{n: (xwing seed, tag key)}: the box keys this device holds, after
        absorbing any keyring an admin delivered to it."""
        if not self.private_unlocked:
            raise Locked("this device's messages are locked")
        ring = {k[0]: (k[1], k[2]) for k in self.keys.get("box") or []}
        wid, dbox = self.keys.get("wid"), self.keys.get("dbox")
        if wid is None or dbox is None:
            return ring
        added = False
        for rec in self._keyring_records():
            if rec.get("box") == OWN or rec["wid"] != wid or rec["n"] in ring:
                continue
            try:
                items = open_keyring(self.iid, rec, dbox)
            except (BoxError, CryptoError, ValueError):
                continue
            for n, xsk, tsk in items:
                if n not in ring:
                    ring[n], added = (xsk, tsk), True
        if added:
            self.keys["box"] = [[n, *k] for n, k in sorted(ring.items())]
            self._save_keys()
        return ring

    @property
    def own_box(self):
        """This identity's own box (`coulomb.box.OwnBox`, design C.L.7)."""
        if self._own_box is None:
            self._own_box = OwnBox(self)
        return self._own_box

    def own_keyring(self) -> dict:
        """{key id: (key, made at)}: the own box keys this device holds, after
        absorbing any an admin delivered to it."""
        ring = {k[0]: (k[1], k[2]) for k in self.keys.get("own") or []}
        wid, dbox = self.keys.get("wid"), self.keys.get("dbox")
        if wid is None or dbox is None:
            return ring
        added = False
        for rec in self._keyring_records():
            if rec.get("box") != OWN or rec["wid"] != wid:
                continue
            try:
                items = open_own_keyring(self.iid, rec, dbox)
            except (BoxError, CryptoError, ValueError):
                continue
            for kid, key, at in items:
                if kid not in ring:
                    ring[kid], added = (key, at), True
        if added:
            self._keep_own(ring)
        return ring

    def _keep_own(self, ring: dict):
        self.keys["own"] = [[i, *k] for i, k in sorted(ring.items())]
        self._save_keys()

    def _device_dboxes(self, trusted: bool = False) -> dict[bytes, bytes]:
        """{wid: delivery key} of each other device still active (with
        `trusted`: only those trusted with the box)."""
        dboxes = {}
        for rec in self._keyring_records():  # the latest delivery key of each device
            dboxes[rec["wid"]] = rec["dbox"]
        for wid, rec in self.dm.devkeys(self.iid).items():  # newer: from its signed device keys
            dboxes[wid] = rec["dbox"]
        return {wid: dboxes[wid] for wid, g in self.authority.writers.items()
                if wid != self.keys.get("wid") and g.get("end") is None and wid in dboxes
                and not (trusted and g.get("box", True) is False)}

    def ensure_own_box(self) -> dict:
        """(An identity from before the own box.) On an admin device holding
        no own box key: make one and deliver it to every active device."""
        ring = self.own_keyring()
        if ring or not self.is_admin:
            return ring
        return self._new_own_key()

    def mine_box(self, move=()):
        """Where an app keeps what only the identity's devices read: the own
        box once this device holds its key (an admin device makes one if
        there's none), else the box. On an admin device that reads the box,
        records of the types in `move` kept there before are moved over."""
        own = self.own_box
        if not own.ready() and not self.ensure_own_box():
            return self.box
        seen = (tuple(move), self.store.change_seq())
        if (move and self._moved != seen and self.is_admin and self.authority.box is not None and self._holds_box
                and self.box_keyring()):
            old = [(eid, r) for eid, r in self.box.items() if r.get("type") in move]
            if old:
                with self.batch():
                    for eid, r in old:
                        own.put(r)
                        self.box.delete(eid)
            self._moved = (tuple(move), self.store.change_seq())
        return own

    def _new_own_key(self) -> dict:
        ring = self.own_keyring()
        item = new_own_key(self.clock())
        ring[item[0]] = (item[1], item[2])
        self._keep_own(ring)
        items = [[i, *k] for i, k in sorted(ring.items())]
        for wid, dbox in self._device_dboxes().items():
            self.create(own_keyring_record(self.iid, wid, dbox, items))
        return ring

    def _keyring_records(self) -> list[dict]:
        out = []
        for k, _ in self.store.range("time", *prefix_range(time_prefix(KEYRING)), owner=self.iid):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and e.type == KEYRING:
                out.append(e.record)
        return out

    def _rotate_box(self, publish):
        """A new box key (n + 1) in the authority revision `publish(box)`
        makes, then the keyring (every key we hold, plus the new one) sealed
        to each device that remains active. A removed device keeps the keys
        it had and gets nothing sealed from now on."""
        ring = self.box_keyring()
        backup = self.box_backup()
        cur = self.authority.box
        box, item = new_box_key((cur["n"] if cur else 0) + 1, cur)
        publish(box)
        ring[item[0]] = (item[1], item[2])
        items = [[n, *k] for n, k in sorted(ring.items())]
        self.keys["box"] = items
        self._save_keys()
        for wid, dbox in self._device_dboxes(trusted=True).items():
            self.create(keyring_record(self.iid, wid, dbox, items))
        self._new_own_key()  # (a removed device keeps the own keys it had, too: a new one, without it)
        if backup is not None:
            self._seal_backup(backup)

    # --- device trust and box rotation without the box (C.K.2, C.K.3) ----------------------

    def box_trusted(self, wid: bytes | None = None) -> bool:
        """Is the device `wid` (default: this one) an active device trusted with the box?"""
        g = self.authority.writers.get(wid or self.keys.get("wid"))
        return g is not None and g.get("end") is None and g.get("box", True) is not False

    def box_refused(self) -> bool:
        """Is this device granted without the box (C.K.2)? Then it keeps no
        messaging or circle state. (A device not granted yet isn't refused.)"""
        g = self.authority.writers.get(self.keys.get("wid")) if self.keys.get("wid") else None
        return g is not None and g.get("box", True) is False

    @property
    def _holds_box(self) -> bool:
        """Trusted with the box, and its private tier is open."""
        if self.keys.get("wid") is None:
            return self.private_unlocked  # (a new identity, before its envelope is read back)
        return self.box_trusted() and self.private_unlocked

    def _change_box(self, publish, needed: bool = True):
        """Publish `publish(box)`, an authority change after which someone
        should no longer read the box: with a new box key if this device
        can make one, else with the box marked stale for a trusted device
        to replace (C.K.3). The own box gets a new key either way."""
        if needed and self._holds_box and self.authority.box is not None:
            self._rotate_box(publish)
            return
        cur = self.authority.box
        publish({**cur, "stale": True} if needed and cur is not None else "keep")
        self._new_own_key()

    def set_device_box(self, wid: bytes, trusted: bool):
        """(Admin.) Trust the device `wid` with the box, or stop (C.K.2). A
        device trusted now gets the box keyring from one that holds it; one
        no longer trusted is treated as if revoked from the box. This device
        dropping its own trust also drops its box keys, device keys and
        messaging state (history, sessions, circle keys)."""
        cur = self.authority
        g = cur.writers.get(wid)
        if g is None:
            raise RepoError("no such device")
        if (g.get("box", True) is not False) == trusted:
            return
        if not trusted and not any(w != wid and x.get("end") is None and x.get("box", True) is not False
                                   for w, x in cur.writers.items()):
            raise RepoError("no other device could read messages: trust another one first")
        writers = dict(cur.writers)
        writers[wid] = {k: v for k, v in g.items() if k != "box"} | ({} if trusted else {"box": False})
        if trusted:
            self._publish_authority(writers=writers)
            if self._holds_box:
                self._deliver_keyrings()
            return
        me = wid == self.keys.get("wid")
        if me:
            if self.private_unlocked and self.keys.get("wid"):
                eid = self.dm.st.get("devkeys")
                if eid and self.store.entity(eid) is not None and self.store.entity(eid).live:
                    self.delete(eid)
            cur_box = cur.box
            self._publish_authority(writers=writers, box={**cur_box, "stale": True} if cur_box else "keep")
            self.keys.pop("box", None)
            self.keys.pop("box_pending", None)
            self._save_keys()
            self._drop_messaging()
            return
        self._change_box(lambda box: self._publish_authority(writers=writers, box=box))

    def _drop_messaging(self):
        """(No longer trusted with the box.) Messaging state, history and
        circle keys leave memory and disk: they're the trusted devices' now."""
        for part in (getattr(self, "_dm", None), getattr(self, "_circles", None), self._box):
            if part is not None:
                part.forget_private()
        self._forget_items()
        from .items import drop

        drop(self.private_dir / "items.sqlite")
        for name in PRIVATE_FILES:
            for f in (self.private_dir / name, self.path / name):
                for g in (f, f.with_name(f.name + "-wal"), f.with_name(f.name + "-shm")):
                    g.unlink(missing_ok=True)

    def box_upkeep(self) -> bool:
        """The box work this device owes, run after each sync (C.K.3): a
        trusted device with its private tier open replaces a stale box key
        (directly if it's an admin, else by a proposal), takes its proposed
        key once adopted, and delivers the keyring to trusted devices that
        lack the current key; an admin adopts a proposal for a stale box.
        Returns whether it changed anything."""
        box, wid = self.authority.box, self.keys.get("wid")
        if box is None or wid is None or self.revoked:
            return False
        seen = (self.store.change_seq(), self.store.last_seen(self.iid), self.private_unlocked)
        if getattr(self, "_upkept", None) == seen:
            return False  # (nothing changed since the last look: O(change))
        did = False
        if self._holds_box:
            did = self._settle_pending()
            box = self.authority.box
            if box.get("stale") and not self.keys.get("box_pending"):
                if self.admin_now:
                    self._rotate_box(lambda b: self._publish_authority(box=b))
                else:
                    self._propose_box()
                did = True
            did = self._deliver_keyrings() or did
        if self.admin_now and self.authority.box.get("stale"):
            did = self._adopt_proposal() or did
        self._upkept = (self.store.change_seq(), self.store.last_seen(self.iid), self.private_unlocked)
        return did

    def _propose_box(self):
        cur = self.authority.box
        entry, item = new_box_key(cur["n"] + 1, cur)
        self.keys["box_pending"] = [*item, entry["pub"]]
        self._save_keys()
        rec = {"type": BOX_PROPOSAL, "wid": self.keys["wid"], "box": entry, "at": self.clock(),
               "nonce": os.urandom(16)}
        self.create(self._key("publisher").sign_struct("box-proposal", rec))

    def _proposals(self) -> list[tuple[bytes, dict]]:
        out = []
        for k, _ in self.store.range("time", *prefix_range(time_prefix(BOX_PROPOSAL)), owner=self.iid):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and e.type == BOX_PROPOSAL:
                out.append((e.id, e.record))
        return out

    def _adopt_proposal(self) -> bool:
        """(Admin, the box stale.) Publish the earliest valid proposal's box key."""
        cur, auth = self.authority.box, self.authority
        props = self._proposals()
        good = []
        for eid, r in props:
            g = auth.writers.get(r.get("wid"))
            b = r.get("box")
            if not (g and g.get("end") is None and g.get("box", True) is not False and g.get("device")
                    and isinstance(b, dict) and b.get("n") == cur["n"] + 1 and "stale" not in b
                    and b.get("prev") == [cur["n"], cur["tag"]] and verify_struct(g["device"], "box-proposal", r)):
                continue
            good.append((r.get("at", 0), r["wid"], b))
        for at, _, b in sorted(good):
            try:
                self._publish_authority(box=b)
            except (RepoError, ValueError):
                continue  # (malformed: the next)
            for eid, _ in props:
                self.delete(eid)
            return True
        return False

    def _settle_pending(self) -> bool:
        """Our proposed key: into the keyring once the authority carries it,
        dropped once another took its place."""
        p, box = self.keys.get("box_pending"), self.authority.box
        if not p:
            return False
        n, xsk, tsk, pub = p
        if box["n"] < n or (box["n"] == n and box.get("stale")):
            return False
        del self.keys["box_pending"]
        if box["n"] == n and box["pub"] == pub:
            ring = self.box_keyring()
            ring[n] = (xsk, tsk)
            self.keys["box"] = [[i, *k] for i, k in sorted(ring.items())]
        self._save_keys()
        for eid, r in self._proposals():
            if r.get("wid") == self.keys["wid"]:
                self.delete(eid)
        if box["n"] == n and box["pub"] == pub:
            backup = self.box_backup()
            if backup is not None:
                self._seal_backup(backup)
        return True

    def _deliver_keyrings(self) -> bool:
        """The keyring to each trusted device whose latest one (sealed to its
        current delivery key: a device set up again has a new one) lacks the
        current key."""
        box = self.authority.box
        ring = self.box_keyring()
        if box is None or box["n"] not in ring:
            return False
        have: dict[tuple[bytes, bytes], int] = {}
        for rec in self._keyring_records():
            if rec.get("box") != OWN:
                k = (rec["wid"], rec.get("dbox") or b"")
                have[k] = max(have.get(k, 0), rec["n"])
        items = None
        for wid, dbox in self._device_dboxes(trusted=True).items():
            if have.get((wid, dbox), 0) < box["n"]:
                items = items or [[n, *k] for n, k in sorted(ring.items())]
                self.create(keyring_record(self.iid, wid, dbox, items))
        return items is not None

    # --- the box backup key (C.B.2) ------------------------------------------------------

    def private_selections(self) -> list[Selection]:
        """What every device reads of its own identity besides its views: the
        box, keyrings, device keys and history transfers (small, read whole)."""
        from .dm import DEVKEYS, TRANSFER

        return [Selection("time", time_prefix(t)) for t in (KEYRING, SEALED, DEVKEYS, TRANSFER, BOX_PROPOSAL)]

    def box_backup(self) -> bytes | None:
        """The box backup key's public part, if one is set up (a box item)."""
        try:
            items = self.box.items(BOX_BACKUP)
        except BoxError:
            return None
        return items[-1][1].get("pub") if items else None

    def _backup_records(self) -> list[tuple[bytes, dict]]:
        out = []
        for k, _ in self.store.range("time", *prefix_range(time_prefix(KEYRING)), owner=self.iid):
            e = self.store.entity(entity_of_key(k))
            if e and e.live and e.type == KEYRING and e.record.get("wid") == BACKUP_WID:
                out.append((e.id, e.record))
        return out

    def _seal_backup(self, pub: bytes):
        """The whole keyring sealed to the backup key (replacing the last one)."""
        for eid, _ in self._backup_records():
            self.delete(eid)
        ring = self.box_keyring()
        self.create(keyring_record(self.iid, BACKUP_WID, pub, [[n, *k] for n, k in sorted(ring.items())]))

    def set_box_backup(self) -> bytes:
        """A new box backup key: every box key, now and after each rotation,
        is also sealed to it. Returns its private part (32 bytes) to keep
        offline, apart from the recovery keys; any old backup key is retired.
        It opens the box, never controls the identity."""
        seed = hpke.xwing_generate()
        for eid, _ in self.box.items(BOX_BACKUP):
            self.box.delete(eid)
        pub = hpke.xwing_public(seed)
        self.box.put({"type": BOX_BACKUP, "pub": pub})
        self._seal_backup(pub)
        return seed

    def remove_box_backup(self):
        for eid, _ in self.box.items(BOX_BACKUP):
            self.box.delete(eid)
        for eid, _ in self._backup_records():
            self.delete(eid)

    def restore_box(self, seed: bytes) -> int:
        """(After losing every device: on the device that took over.) Open
        the keyring sealed to the backup key and add its box keys to ours;
        then seal the keyring (with any key made since) to it again. Returns
        how many box keys were added."""
        ring, opened = self.box_keyring(), False
        added = 0
        for _, rec in self._backup_records():
            try:
                items = open_keyring(self.iid, rec, seed)
            except (BoxError, CryptoError, ValueError):
                continue
            opened = True
            for n, xsk, tsk in items:
                if n not in ring:
                    ring[n], added = (xsk, tsk), added + 1
        if not opened:
            raise RepoError("that isn't this identity's box backup key (or no keyring is sealed to it)")
        self.keys["box"] = [[n, *k] for n, k in sorted(ring.items())]
        self._save_keys()
        pub = hpke.xwing_public(seed)
        if self.box_backup() != pub:
            self.box.put({"type": BOX_BACKUP, "pub": pub})
        self._seal_backup(pub)
        return added

    def _recovery_chain(self, signers: list[SigningKey], new_controller: SigningKey, spec=None,
                        shares: int | None = None) -> tuple[list, list[SigningKey]]:
        """The chain with one more recovery event: the current policy (opened
        with any signer), the new controller, and a fresh next policy of the
        same shape (its keys made as `spec` says, default this device's).
        Returns (chain, the next policy's share keys)."""
        if not signers:
            raise RepoError("recovery needs the recovery key(s)")
        env = self.store.envelope(self.iid)
        policy = self.recovery_policy(signers[0].seed)
        if policy is None:
            raise RepoError("that isn't a recovery key of this identity (or it was already used)")
        spec = self.sign_spec if spec is None else spec
        if shares:  # (a new shape: any one of `shares` new keys)
            keys = [SigningKey.generate(*spec) for _ in range(shares)]
            nxt = recovery_policy([k.public for k in keys], 1)
        else:
            nxt, keys = fresh_shares(policy, spec)
        chain = list(env["chain"])
        old_ctl = self._key("controller") if self._holds_controller and CONTROLLER in policy_leaves(policy) else None
        prev = recovery_digest(chain[-1]) if chain else self.iid
        ev = make_recovery(self.iid, len(chain) + 1, prev, policy, new_controller.public, nxt,
                           [k.seed for k in keys], self.clock(), signers, old_ctl)
        self.keys["factors"] = sorted({f["location"] for f in policy_leaves(nxt) if "location" in f})
        return chain + [ev], keys

    def grant_publisher(self, key: bytes, views=("*",)):
        """(Admin.) A publisher grant for `key` over `views`."""
        pubs = dict(self.authority.publishers)
        pubs[key] = set(views)
        self._publish_authority(publishers=pubs)

    def set_services(self, services: list[dict]):
        """(Admin.) The identity's live services (C.B.9): [{"kind": "inbox" |
        "prekeys" | "sequencer", "url", "key": the service's public key}]."""
        self._publish_authority(services=[{"kind": s["kind"], "url": s["url"], "key": s["key"]} for s in services])

    def set_aggregate(self, level: str | None):
        """(Admin.) Consent to aggregation (C.A.1): None, "index" (services may
        watch heads and answer with pointers) or "serve" (also serve copies)."""
        self._publish_authority(aggregate=level)

    def set_locations(self, locations: list[str]):
        self._publish_authority(locations=locations)

    def set_handles(self, handles: list[str]):
        """(Admin.) The names this identity answers to (`coulomb.handles`), the preferred first:
        each counts once its server or domain answers with this identity too."""
        from .handles import HANDLES_MAX, is_claim

        handles = list(dict.fromkeys(handles))
        if len(handles) > HANDLES_MAX or not all(map(is_claim, handles)):
            raise RepoError(f"handles: at most {HANDLES_MAX}, each name@host or a domain")
        if handles != list(self.authority.handles):
            self._publish_authority(handles=handles)

    def recover(self, recovery_signers: list[SigningKey], new_controller: SigningKey | None = None,
                shares: int | None = None) -> list[SigningKey]:
        """Controller loss/compromise: a recovery event (C.P) makes a new
        controller generation; everything else stays. Returns the new
        recovery keys (the policy used is spent; `shares`: as take_over)."""
        new_controller = new_controller or SigningKey.generate(*self.sign_spec)
        cur = self.authority
        chain, new_keys = self._recovery_chain(recovery_signers, new_controller, shares=shares)
        return self._new_generation(cur, chain, new_controller, new_keys)

    def self_recover(self, shares: int = 1) -> list[SigningKey]:
        """The recovery key is lost (C.P.7): this device, holding the controller, replaces
        the recovery commitment by itself, with a new controller and `shares` new recovery
        keys (any one of them). Readers accept it marked unchecked; a recovery with the
        replaced key, if it's ever used, overrides it. Returns the new recovery keys."""
        if not self._holds_controller:
            raise RepoError("only the device holding the controller key can do this")
        cur = self.authority
        env = self.store.envelope(self.iid)
        chain = list(env["chain"])
        keys = [SigningKey.generate(*self.sign_spec) for _ in range(shares)]
        nxt = recovery_policy([k.public for k in keys], 1)
        new_controller = SigningKey.generate(*self.sign_spec)
        prev = recovery_digest(chain[-1]) if chain else self.iid
        ev = make_self_recovery(self.iid, len(chain) + 1, prev, new_controller.public, nxt, [k.seed for k in keys],
                                self.clock(), self._key("controller"))
        return self._new_generation(cur, chain + [ev], new_controller, keys)

    def _new_generation(self, cur, chain, new_controller, new_keys):
        self._change_box(lambda box: self._publish_authority(gen=cur.gen + 1, chain=chain,
                                                             controller=new_controller, box=box))
        self.keys["controller"] = new_controller.seed
        if self.keys.get("publisher"):  # every admin cert of the old generation is void; re-certify ourselves
            self.keys["admin_cert"] = make_admin_cert(self.iid, cur.gen + 1, self._key("publisher").public,
                                                      self.keys.get("label", "device"), self.clock(), new_controller)
        self._save_keys()
        return new_keys

    def set_signing(self, preset: str, recovery_signers: list[SigningKey], label: str | None = None
                    ) -> list[SigningKey]:
        """Move the identity to another kind of signature (`suites.SIGN_PRESETS`:
        "classic", "standard", "all"). A key's kind is part of the key, so
        this makes new ones: a recovery event (the recovery chain fixes the
        controller, so this takes the recovery key(s)) makes a controller of
        the new kind, and this device takes a new writer and device key of it
        (as a newly granted device would: its old writer is accepted up to
        its latest commit, its old device key's publishing moves to the new
        one). Other devices keep their keys until they're granted again;
        devices that join from now on make keys of the new kind. Returns the
        NEW recovery keys: the policy used is spent (C.P.2)."""
        spec = suites.sign_spec(preset)
        if not self._holds_controller and not self.is_admin:
            raise RepoError("only an admin device can change the identity's signatures")
        cur = self.authority
        old_wid, old_dev = self.keys.get("wid"), self.device_key
        g = cur.writers.get(old_wid) if old_wid else None
        if g is None or old_dev is None:
            raise RepoError("this device needs its own writer and device key first")
        controller = SigningKey.generate(*spec)
        chain, new_keys = self._recovery_chain(recovery_signers, controller, spec)
        writer, publisher = SigningKey.generate(*spec), SigningKey.generate(*spec)
        label = label or g.get("label") or self.keys.get("label", "device")
        wid, at = os.urandom(16), self.clock()
        writers = dict(cur.writers)
        if g.get("end") is None:
            writers[old_wid] = {**g, "end": self._end_auto(old_wid)}
        writers[wid] = make_writer_grant(writer.public, label, at, inbox=g.get("inbox"), scope=g.get("scope"),
                                         device=publisher.public, box=g.get("box", True) is not False)
        pubs = dict(cur.publishers)
        views = pubs.pop(old_dev, None)
        if views:
            pubs[publisher.public] = set(views)
        self._publish_authority(gen=cur.gen + 1, chain=chain, controller=controller, writers=writers,
                                publishers=pubs)
        self.keys.update(controller=controller.seed, writer=writer.seed, publisher=publisher.seed, wid=wid,
                         label=label, admin_cert=make_admin_cert(self.iid, cur.gen + 1, publisher.public, label,
                                                                 self.clock(), controller))
        if spec[0] == 1:
            self.keys.pop("sign", None)
        else:
            self.keys["sign"] = [spec[0], sorted(spec[1])]
        self._save_keys()
        return new_keys

    def refresh_identity(self, fetcher: Fetcher):
        return self._fetch_own(fetcher)[0]

    def _fetch_own(self, fetcher: Fetcher) -> tuple[VerifiedAuthority, str]:
        # after losing local state the envelope may be gone too: the keys
        # file remembers where the identity lives
        locs = self.authority.locations if self.store.envelope(self.iid) else self.keys.get("locations", [])
        auth, base = fetch_identity(self.store, self.iid, locs, fetcher)
        if self.keys.get("locations") != auth.locations:
            self.keys["locations"] = list(auth.locations)
            self._save_keys()
        self.store.set_meta("own_base", base)
        if self.keys.get("wid") is None:
            for wid, g in auth.writers.items():
                if g["key"] == self.writer_key.public:
                    self.keys["wid"] = wid
                    self._save_keys()
        return auth, base

    # --- writing content ---------------------------------------------------------------

    def put_blob(self, data: bytes) -> bytes:
        oid = object_id(self.iid, "blob", data)
        self.store.put_object(oid, "blob", bytes(data))
        self.store.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(oid),))
        return oid

    def put_large(self, data: bytes) -> dict:
        """A file of any size (up to LARGE_MAX), as one blob or, past CHUNK, in
        chunks, each a blob of mine: the embed's fields ({"id"}, or {"id": the
        first chunk, "chunks": all of them in order, "size"}). Readers fetch
        the chunks as they need them (`sync.fetch_large`), C.X.13."""
        data = bytes(data)
        if len(data) > LARGE_MAX:
            raise RepoError(f"files can be at most {LARGE_MAX // (1024 * 1024)} MB")
        if len(data) <= CHUNK:
            return {"id": self.put_blob(data)}
        chunks = [self.put_blob(data[i:i + CHUNK]) for i in range(0, len(data), CHUNK)]
        return {"id": chunks[0], "chunks": chunks, "size": len(data)}

    def put_sealed_blob(self, data: bytes) -> tuple[bytes, bytes]:
        """(blob id, key): `data` sealed under a fresh key and stored as one of
        my blobs (published like any, readable only with the key)."""
        from .box import seal_blob

        ct, key = seal_blob(data)
        return self.put_blob(ct), key

    def erase_blob(self, oid: bytes):
        """Erase one of my blobs that no record references (a sealed blob whose
        message was deleted): at the next build, and from hosts at the next publish."""
        if owner_of(oid) == self.iid:
            self.store.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (oid,))

    def _put_record(self, record: dict) -> bytes:
        if not isinstance(record, dict) or not isinstance(record.get("type"), str):
            raise RepoError("a record is a map with a text 'type'")
        if record["type"] == SEALED and "links" in record:
            raise RepoError("a sealed record carries no links (they would say who it's about)")
        bad = mentions.check(record)
        if bad:
            raise RepoError(bad)
        if "expires" in record and (not isinstance(record["expires"], int) or isinstance(record["expires"], bool)
                                    or record["expires"] <= self.clock()):
            raise RepoError("expires: a time (ms) after now")
        record = {**record}
        record.setdefault("nonce", os.urandom(16))
        data = encode(record)
        if len(data) > RECORD_MAX:
            raise RepoError("record too large")
        for emb in record.get("embeds") or []:
            if not isinstance(emb, dict) or not isinstance(emb.get("id"), bytes):
                raise RepoError("an embed is a map with the id of a blob")
            ch, var = emb.get("chunks"), emb.get("variants")
            if ch is not None and not (isinstance(ch, list) and 1 < len(ch) <= EMBED_PARTS_MAX and ch[0] == emb["id"]
                                       and all(isinstance(c, bytes) for c in ch)
                                       and isinstance(emb.get("size"), int) and 0 < emb["size"] <= LARGE_MAX):
                raise RepoError("an embed's chunks: its blobs in order, the first its id, with its size")
            if var is not None and not (isinstance(var, list) and len(var) <= 8 and all(
                    isinstance(v, dict) and isinstance(v.get("id"), bytes) and isinstance(v.get("mime"), str)
                    and all(isinstance(v.get(k), int) and 0 < v[k] <= 1 << 16 for k in ("w", "h")) for v in var)):
                raise RepoError("an embed's variants: smaller versions, each {\"id\", \"mime\", \"w\", \"h\"}")
        for oid in record_objects(record):
            if not self.store.get_object(oid) or owner_of(oid) != self.iid:
                raise RepoError("embeds must reference this identity's stored blobs")
        oid = object_id(self.iid, "record", data)
        self.store.put_object(oid, "record", data)
        self.store.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(oid),))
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
        signed = self._signed_seq()
        if signed >= seq:
            raise WriterStateError(f"this writer already signed commit {signed}, but local state ends at {seq - 1}: "
                                   "call recover_writer(fetcher) before writing")
        if seq > 1 and self._open_seq() == seq - 1 == signed and self.store.config("coalesce", True):
            got = self._amend(seq - 1, ops)
            if got is not None:
                return got
        prev = self.store.commit_digest(self.iid, wid, seq - 1)
        if seq > 1 and prev is None:
            raise WriterStateError("the writer chain's base is missing: bootstrap or recover_writer first")
        self._note_signed(seq, open_=True)  # write-ahead: a lost index can never make us sign this seq twice
        c = make_commit(self.iid, wid, seq, prev, self.clock(), ops, self.writer_key)
        c, d = check_commit(c, self.authority)
        with self.store.tx():
            status = self.store.insert_commit(c, d)
            if status != "new":
                raise RepoError(f"local commit not appended: {status}")
            self.store.write_file(layout.writer_head(wid), encode(c))
        self.fold()  # own writes are visible locally at once; build() publishes them
        return c

    def _amend(self, seq: int, ops) -> dict | None:
        """Add `ops` to our open commit `seq` -- one nothing has seen yet (no
        checkpoint covers it, no publish sent it): it is signed again with
        them, so writes between two publishes share one commit (and one
        signature). None if it would grow too large."""
        st, wid = self.store, self.keys["wid"]
        old = decode(st.commit_body(self.iid, wid, seq))  # (our own, checked when signed)
        merged = old["ops"] + list(ops)
        if len(merged) > OPEN_MAX or len(encode(merged)) > COMMIT_MAX // 4:
            self._seal()
            return None
        c = make_commit(self.iid, wid, seq, old["prev"], self.clock(), merged, self.writer_key)
        c, d = check_commit(c, self.authority)
        with st.tx():
            st.amend_commit(c, d)
            st.write_file(layout.writer_head(wid), encode(c))
        # only the new ops' entities change (the commit's seq is covered already)
        ents = sorted({op_entity(op) for op in ops})
        if st.anchor(self.iid) and not st.anchor_complete(self.iid):  # (as fold does on a shallow device)
            self.resolve(set(ents))
            st.set_meta("unresolved", sorted(st.unresolved(self.iid, set(ents) | set(st.get_meta("unresolved", [])))))
        changed = st.refold(self.iid, ents, self._scopes())
        with st.tx():
            for op in ops:
                if op.get("v") is not None:  # (as advance does for newly covered ops)
                    st.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (op["v"],))
            if changed:
                st.set_meta("unbuilt", sorted(set(st.get_meta("unbuilt", [])) | changed))
        return c

    def _seal(self):
        """Our open commit may leave the device now (a build or a publish):
        from here on it is never signed again."""
        if self._open_seq():
            self._note_signed(self._signed_seq())

    # --- the writer's own chain (never sign a seq twice) ------------------------------------

    def _signed_seq(self) -> int:
        """Highest seq this device's writer key has signed (kept next to the
        key, outside the index: losing the index must not lose this)."""
        wid = self.keys.get("wid")
        if self.path is None:
            return self.keys.get("wseq", 0) if self.keys.get("wseq_wid") == wid else 0
        p = self.path / "writer.cbor"
        if not p.exists():
            return 0
        d = decode(p.read_bytes())
        return d["seq"] if d.get("wid") == wid else 0

    def _open_seq(self) -> int:
        """Our open commit's seq (signed, but seen by nothing yet), or 0."""
        wid = self.keys.get("wid")
        if self.path is None:
            return self.keys.get("wopen", 0) if self.keys.get("wseq_wid") == wid else 0
        p = self.path / "writer.cbor"
        if not p.exists():
            return 0
        d = decode(p.read_bytes())
        return d.get("open", 0) if d.get("wid") == wid else 0

    def _note_signed(self, seq: int, open_: bool = False):
        wid = self.keys.get("wid")
        if self.path is None:
            self.keys["wseq"], self.keys["wseq_wid"], self.keys["wopen"] = seq, wid, seq if open_ else 0
            return
        tmp = self.path / "writer.cbor.tmp"
        with open(tmp, "wb") as f:
            f.write(encode({"wid": wid, "seq": seq, **({"open": seq} if open_ else {})}))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path / "writer.cbor")

    def recover_writer(self, fetcher: Fetcher) -> dict:
        """After losing local state (a cleared browser store, a restored
        backup): fetch this writer's own published chain so the next commit
        extends it. Raises WriterStateError if a commit we signed is published
        nowhere (signing that seq again would fork the writer: get a new grant)."""
        auth, base = self._fetch_own(fetcher)
        wid = self.keys.get("wid")
        if wid is None or wid not in auth.writers:
            raise RepoError("this device's writer is not granted")
        rep = pull_writer(self.store, auth, wid, writer_bases(auth, wid, base), fetcher,
                          catalog=fetch_catalog(fetcher, base))
        if rep.get("fork"):
            raise WriterStateError("this writer's published chain conflicts with ours (forked): revoke it")
        head = self.store.head_seq(self.iid, wid)
        if self._signed_seq() > head:
            raise WriterStateError(f"commit {self._signed_seq()} was signed but is published nowhere; "
                                   "revoke this writer and grant a new one")
        self.fold()
        return rep

    # --- folding -----------------------------------------------------------------------------

    def fold(self) -> set:
        """Fold accepted ops of this identity into local entity state and
        indexes (cheap: only affected entities). Runs after every local commit
        and pull; build() adds roots, erasure, checkpoints and packs.
        A shallow device first resolves the checkpoint entries of entities it
        hasn't seen (point lookups; provisional until a fetcher is available)."""
        st = self.store
        limits = self._limits()
        if st.anchor(self.iid) and not st.anchor_complete(self.iid):
            pend = st.pending_entities(self.iid, limits) | set(st.get_meta("unresolved", []))
            if pend:
                self.resolve(pend)
                st.set_meta("unresolved", sorted(st.unresolved(self.iid, pend)))
        changed = st.advance(self.iid, limits, self._scopes())
        if changed:
            pending = set(st.get_meta("unbuilt", []))
            st.set_meta("unbuilt", sorted(pending | changed))
        return changed

    def _scopes(self) -> dict:
        return {w: g["scope"] for w, g in self.authority.writers.items() if "scope" in g}

    def _limits(self) -> dict[bytes, int]:
        """Accepted seq per writer. The common case (no revocation terminal, no
        fork) is the chain head, which insert_commit keeps gap-free: O(1).
        Retired writers (no longer in the authority) keep their final coverage."""
        st, out = self.store, {}
        anchor = st.anchor(self.iid)
        for w, g in self.authority.writers.items():
            fork = st.fork_seq(self.iid, w)
            if g.get("end") is None and fork is None:
                out[w] = max(st.head_seq(self.iid, w), anchor.get(w, 0))
            else:
                out[w] = accepted_limit(g, st.chain(self.iid, w), fork, anchor.get(w, 0))
        for w, s in st.covered(self.iid).items():
            out.setdefault(w, s)
        return out

    def create(self, record: dict, at: int | None = None) -> bytes:
        """Create an entity. Its stable ID is the record's content-addressed ID."""
        fresh = "nonce" not in record
        oid = self._put_record(record)
        if fresh and self.store.unresolved(self.iid, [oid]):
            self.store.set_base(oid, None)  # a fresh random nonce: certainly a new entity
        self._emit(op_create(oid, self.clock() if at is None else at))
        return oid

    def edit(self, entity: bytes, record: dict, at: int | None = None) -> bytes:
        """Edit an entity. The default time is after the current value's, so an
        edit made on a device whose clock runs behind still wins (precedence
        is by time: a hybrid logical clock)."""
        if at is None:
            at = self.clock()
            cur = self._current(entity)
            if cur is not None and cur.live and cur.entry["m"] >= at:
                at = cur.entry["m"] + 1
        oid = self._put_record(record)
        self._emit(op_edit(entity, oid, at))
        return oid

    def _current(self, entity: bytes):
        if self.store.unresolved(self.iid, [entity]):
            self.resolve([entity])
        return self.store.entity(entity)

    def signer(self) -> tuple:
        """This device, as a service request's signer (`coulomb.services.call`)."""
        return self._key("publisher"), self.iid, self.keys["wid"], self.clock()

    def delete(self, entity: bytes, at: int | None = None):
        self._emit(op_delete(entity, self.clock() if at is None else at))

    def get(self, entity: bytes):
        return self.store.entity(entity)

    # --- own other devices -------------------------------------------------------------------

    def pull(self, fetcher: Fetcher, writers: Iterable[bytes] | None = None) -> dict:
        """Catch up with this identity's writers (each from its inbox, then the
        locations), above what we hold -- for an anchored device, above its
        checkpoint. Our own writer is included: if its published chain is
        ahead of local state we adopt it, and a conflicting one is an error.
        `writers`: only these (e.g. from a writer hint)."""
        self.fetcher = fetcher
        auth, base = self._fetch_own(fetcher)
        catalog = fetch_catalog(fetcher, base)
        out = {}
        own = self.keys.get("wid")
        st = self.store
        for wid in auth.writers if writers is None else [w for w in writers if w in auth.writers]:
            before = st.head_seq(self.iid, wid)
            out[wid] = pull_writer(st, auth, wid, writer_bases(auth, wid, base), fetcher, catalog=catalog)
            if wid == own and out[wid].get("fork"):
                raise WriterStateError("this device's writer chain conflicts with its published chain (forked)")
            if auth.writers[wid].get("inbox") and wid != own:
                # an inbox writer can't write the location: builders republish its objects
                with st.tx():
                    for (v,) in st.q("SELECT v FROM ops WHERE owner=? AND writer=? AND seq>? AND v IS NOT NULL",
                                     self.iid, wid, before):
                        st.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(v),))
                        for o in record_objects(st.record(v)):
                            st.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(o),))
        self.fold()
        return out

    # --- shallow devices: start from a signed checkpoint ------------------------------------

    def bootstrap(self, fetcher: Fetcher, full: bool = False, selections: Iterable[Selection] = (),
                  targets: Iterable[str] = (), resume: bool = False) -> dict:
        """Start this (fresh) device from the identity's latest signed `mine`
        checkpoint instead of replaying history.

        * shallow (default): a writer that holds only what it reads. Entries of
          entities it touches are resolved by verified point lookups, and
          `selections` (ranges of our own indexes, e.g. the newest posts) are
          read like a followed source's. Cost: O(selection + new commits).
        * full=True: a builder without history (e.g. CI with no cached index):
          loads the whole current state (node/record packs), so erasure and
          every index are exact. Cost: O(current state), never O(history).

        Then pulls every writer's commits above the checkpoint frontier.
        `targets`: names of publish targets that already mirror the location
        (so the first publish sends only what changes from here).
        `resume`: a bootstrap that started here and stopped part way (its checkpoint saved, the
        pull not done: the network went) goes on from there instead of refusing."""
        st = self.store
        again = bool(st.covered(self.iid) or st.anchor(self.iid))
        if again and not (resume and not full):
            raise RepoError("bootstrap needs a fresh device")
        self.fetcher = fetcher
        auth, base = self._fetch_own(fetcher)
        nf = NodeFetcher(st, base, fetcher, self.iid)
        if not full:
            st.remote_nodes = nf
        if again:  # (its checkpoint's in: the rest, below)
            report = {"checkpoint": None, "entities": 0, "packs": 0, "resumed": True}
        else:
            cp, cpd = fetch_checkpoint(st, auth, base, fetcher)
            report = {"checkpoint": cp["seq"], "entities": 0, "packs": 0}
            with st.tx():
                st.save_checkpoint(cp, cpd)
                for r in cp["roots"].values():
                    st.pin_node(r)  # retention: what we fetch under these roots stays
                if full:
                    report.update(self._load_state(cp, cpd, base, fetcher, nf))
                else:
                    st.set_anchor(self.iid, cp, cpd, complete=False)
                    self._switch_roots(cp)
        self._save_anchor_info(selections)
        if selections:
            self.sync_self(list(selections))
        report["pull"] = self.pull(fetcher)
        if self._signed_seq() > st.head_seq(self.iid, self.keys.get("wid") or b""):
            raise WriterStateError("this writer signed commits that are published nowhere: revoke it")
        top = st.q1("SELECT MAX(seq) FROM journal")[0] or 0
        with st.tx():
            for t in targets:
                st.set_target_cursor(t, top)
        return report

    def _save_anchor_info(self, selections=None):
        st = self.store
        info = decode(st.cache.get("anchor.cbor") or encode({}))
        info["complete"] = st.anchor_complete(self.iid)
        if selections is not None:
            info["selections"] = [s.to_cbor() for s in selections]
        st.cache.put("anchor.cbor", encode(info))

    def _load_state(self, cp, cpd, base, fetcher, nf) -> dict:
        """Full bootstrap: the checkpoint's whole archive as base entries, live
        records, and pack/catalog bookkeeping (so the first build neither
        re-packs nor re-publishes what the location already has)."""
        from .pack import view_chain

        st = self.store
        catalog = fetch_catalog(fetcher, base)
        records, packs = {}, 0
        for e in [*(view_chain(catalog, "mine", None, cp["seq"]) or []),
                  *[e for e in catalog if e.get("kind") == "records"]]:
            items = fetch_pack(fetcher, base, e)
            if items is None:
                continue
            packs += 1
            for kind, data in items:
                if kind == "node":
                    st.put_node(data, self.iid)
                elif kind == "record":
                    records[object_id(self.iid, "record", data)] = data
        eids = []
        for k, v in tree.walk(cp["roots"]["archive"], nf):
            eid = entity_of_key(k)
            entry, _ = parse_entry(eid, v)
            st.set_base(eid, entry)
            eids.append(eid)
            if entry["s"] == "live" and not st.has_object(entry["v"]):
                data = records.get(entry["v"]) or fetch_object(fetcher, base, entry["v"], "record", RECORD_MAX)
                if data is None:
                    raise SyncError("a live record of our own checkpoint is not served")
                st.put_object(entry["v"], "record", data)
                for bid in record_objects(decode(data)):
                    if not st.has_object(bid):
                        blob = fetch_object(fetcher, base, bid, "blob", 64 * 1024 * 1024)
                        if blob is not None:
                            st.put_object(bid, "blob", blob)
        st.set_anchor(self.iid, cp, cpd, complete=True)
        st.refold(self.iid, eids)
        # the trees are the checkpoint's (verified below); app maps whose local
        # rules differ from the builder's are rebuilt by the next build
        for m in sorted(st.rules):
            want = cp["roots"].get(m)
            rows = st.q("SELECT key, value FROM emissions WHERE map=? AND own=1 ORDER BY key", m)
            mem = tree.MemoryNodes()
            if want is not None and tree.build([(k, decode(v)) for k, v in rows], mem.put) == want:
                for scope in ("own", "all"):
                    st.set_meta(f"root:{scope}:{m}", want)
                    st.pin_node(want)
                    st.db.execute("DELETE FROM tree_dirty WHERE scope=? AND map=?", (scope, m))
            elif m in CORE_RULE_NAMES:
                raise SyncError(f"checkpoint root of {m} does not match its archive")
        for e in catalog:
            meta = {k: v for k, v in e.items() if k != "d"}
            st.db.execute("INSERT OR REPLACE INTO packs VALUES(?,?,?,?,?,?)",
                          (e["d"], encode(meta), encode([]), meta.get("kind"), meta.get("first"), meta.get("last")))
            if "writer" in meta:
                k = "commitpack:" + meta["writer"].hex()
                st.set_meta(k, max(st.get_meta(k, 1), meta["to"] + 1))
        if catalog:
            st.write_file(CATALOG, make_catalog(catalog))
        for t in ("new_nodes", "records_dirty", "erase_queue"):
            st.db.execute(f"DELETE FROM {t}")
        st.set_meta("unbuilt", [])
        return {"entities": len(eids), "packs": packs}

    def resolve(self, eids, fetcher: Fetcher | None = None) -> int:
        """Shallow device: fetch (verified) the anchor checkpoint's entries of
        entities we haven't seen, and their current records. Returns how many
        were resolved; without a fetcher they stay provisional."""
        st = self.store
        missing = st.unresolved(self.iid, eids)
        fetcher = fetcher or self.fetcher
        if not missing or fetcher is None:
            return 0
        cp = st.checkpoint_by_digest(st.get_meta("anchor_cp:" + self.iid.hex()))
        base = st.get_meta("own_base") or self.authority.locations[0]
        nf = NodeFetcher(st, base, fetcher, self.iid)
        with st.tx():
            for e in missing:
                raw = tree.get(cp["roots"]["archive"], entity_key(e), nf)
                entry = None if raw is tree.MISSING else parse_entry(e, raw)[0]
                st.set_base(e, entry)
                self._fetch_value(entry, base, fetcher)
            st.refold(self.iid, missing, self._scopes())
        return len(missing)

    def _fetch_value(self, entry, base, fetcher):
        st = self.store
        if entry is not None and entry["s"] == "live" and not st.has_object(entry["v"]):
            data = fetch_object(fetcher, base, entry["v"], "record", RECORD_MAX)
            if data is not None:
                st.put_object(entry["v"], "record", data)

    def sync_self(self, selections: list[Selection], fetcher: Fetcher | None = None) -> set:
        """Shallow device: hold the entities in `selections` (ranges of our own
        signed indexes at the anchor), read exactly like a followed source's
        (a diff since the last read). Returns the entities that changed."""
        st = self.store
        fetcher = fetcher or self.fetcher
        cp = st.checkpoint_by_digest(st.get_meta("anchor_cp:" + self.iid.hex()))
        if cp is None or fetcher is None:
            raise RepoError("sync_self needs an anchored device and a fetcher")
        base = st.get_meta("own_base") or self.authority.locations[0]
        old = st.get_meta("self_sel")
        sels = [s.to_cbor() for s in selections]
        nf = NodeFetcher(st, base, fetcher, self.iid)
        with st.tx():
            if old != sels:
                _forget_selection_state(st, self.iid)
                st.set_meta("self_sel", sels)
            affected = set()
            for i, sel in enumerate(selections):
                affected |= _sync_selection(st, self.iid, i, sel, cp["roots"][sel.map], nf)
            for e in sorted(affected):
                entry = _carried(st, self.iid, e, selections)
                if entry is None:
                    raw = tree.get(cp["roots"]["archive"], entity_key(e), nf)
                    entry = None if raw is tree.MISSING else parse_entry(e, raw)[0]
                st.set_base(e, entry)
                self._fetch_value(entry, base, fetcher)
            changed = st.refold(self.iid, affected, self._scopes())
        self._save_anchor_info(selections)
        return changed

    def refresh(self, fetcher: Fetcher | None = None) -> dict:
        """Catch up with the identity's live `mine` head and every writer:
        pull new commits, then (if the head isn't ours) merge it. A shallow
        device moves its anchor there (O(changes), see `_merge_head`) and
        re-reads its selections."""
        st = self.store
        fetcher = self._use_fetcher(fetcher)
        _auth, base = self._fetch_own(fetcher)
        out = {"pull": self.pull(fetcher)}
        head = self._live_head(base, fetcher)
        if head is None or head[0] is None:  # none, or one a revoked device signed: nothing to merge
            out["checkpoint"], out["moved"] = None, False
            return out
        cp, d, _raw = head
        out["checkpoint"] = cp["seq"]
        out["moved"] = st.latest_checkpoint(self.iid, "mine")[1] != d
        if out["moved"]:
            self._merge_head(cp, d, base, fetcher)
        return out

    def _use_fetcher(self, fetcher: Fetcher | None) -> Fetcher | None:
        fetcher = fetcher or self.fetcher
        self.fetcher = fetcher
        st = self.store
        if fetcher is not None and st.anchor(self.iid) and not st.anchor_complete(self.iid):
            base = st.get_meta("own_base") or self.authority.locations[0]
            st.remote_nodes = NodeFetcher(st, base, fetcher, self.iid)
        return fetcher

    def _live_head(self, base: str, fetcher: Fetcher):
        """(checkpoint, digest, raw bytes) of the location's `mine` head, or
        None. A sibling or an older head is returned too: a round builds on
        whatever is live (our latest may have lost a race)."""
        raw = fetcher.get(base + layout.view_head("mine"), mutable=True)
        if raw is None:
            return None
        try:
            cp, d = verify_checkpoint(raw, self.authority, "mine")
        except CheckpointError:
            if self._superseded(raw):
                # signed by a device revoked since: overwritten, never merged (every
                # commit of its we accept was pulled, up to its writer's end)
                return None, None, raw
            raise
        return cp, d, raw

    def _superseded(self, raw: bytes) -> bool:
        """Is `raw` a head signed by a device key the authority revoked (its
        key revoked, or its writer ended: `revoke_device`, `take_over`)?"""
        try:
            signer = decode(raw, CHECKPOINT_MAX).get("signer")
        except Exception:  # noqa: BLE001 -- not a checkpoint at all
            return False
        auth = self.authority
        if not isinstance(signer, bytes) or auth.publisher_may_sign(signer, "mine"):
            return False
        return signer in auth.revoked or any(g.get("device") == signer and g.get("end") is not None
                                             for g in auth.writers.values())

    def _switch_roots(self, cp):
        """Make `cp`'s trees our cached roots (incomplete anchors build on the
        anchor checkpoint's trees; held entities agree with them, see
        Store._first_hold)."""
        st = self.store
        for m in sorted(st.rules):
            r = cp["roots"].get(m)
            if r is None:
                continue
            old = st.get_meta(f"root:own:{m}")
            if old != r:
                st.pin_node(r)
                if old is not None:
                    st.unpin_node(old)
                st.set_meta(f"root:own:{m}", r)

    def _range_entities(self, a: dict, b: dict) -> set:
        """Own entities with ops between two frontiers, per writer either way."""
        st, out = self.store, set()
        for w in set(a) | set(b):
            lo, hi = sorted((a.get(w, 0), b.get(w, 0)))
            if lo != hi:
                out |= {e for (e,) in st.q("SELECT DISTINCT entity FROM ops WHERE owner=? AND writer=? AND seq>? "
                                           "AND seq<=?", self.iid, w, lo, hi)}
        return out

    def _merge_head(self, cp, d, base, fetcher):
        """Adopt the live head `cp` as the checkpoint our next one extends.

        A device with history or a complete anchor already holds every op the
        head covers once it has pulled (writer chains are published), so its
        own trees are right: it only records the head. A shallow device
        re-anchors on the head -- the head's entries are its new base, and
        ops above it (ours, or ones a sibling covered and this head lacks) are
        folded on top; the fold is a join, so nothing is lost either way
        (C.D) -- and switches its cached trees to the head's."""
        st = self.store
        if not st.anchor(self.iid) or st.anchor_complete(self.iid):
            with st.tx():
                st.save_checkpoint(cp, d)
            return
        old_cp = st.checkpoint_by_digest(st.get_meta("anchor_cp:" + self.iid.hex()))
        nf = NodeFetcher(st, base, fetcher, self.iid)
        held = {e for (e,) in st.q("SELECT id FROM entities WHERE owner=? AND src IS NULL", self.iid)}
        held |= {e for (e,) in st.q("SELECT entity FROM base WHERE owner=?", self.iid)}
        try:
            diff = tree.diff(old_cp["roots"]["archive"], cp["roots"]["archive"], nf)
            head_entries = {entity_of_key(k): new for k, (_o, new) in diff.items()}
            changed = set(head_entries) & held
        except tree.MissingNode:  # the old trees are gone at the host: point lookups for what we hold
            head_entries = {e: tree.get(cp["roots"]["archive"], entity_key(e), nf) for e in held}
            changed = held
        between = self._range_entities(st.anchor(self.iid), {w: s for w, s, _ in cp["frontier"]})
        with st.tx():
            st.save_checkpoint(cp, d)
            for e in changed:
                raw = head_entries[e]
                entry = None if raw is tree.MISSING else parse_entry(e, raw)[0]
                st.set_base(e, entry)
                if st.held(e):
                    self._fetch_value(entry, base, fetcher)
                    st.set_entity(e, entry, None, silent=True)  # what the head's trees say
            # entities with ops between the two frontiers: their base is
            # re-read at the new anchor (unless just set from the diff)
            for e in between - changed:
                if not st.held(e):
                    st.db.execute("DELETE FROM base WHERE entity=?", (e,))
            st.set_anchor(self.iid, cp, d, complete=False)
            old_roots = {m: st.get_meta(f"root:own:{m}") for m in st.rules}
            self._switch_roots(cp)
            self._update_held(old_roots, cp, nf)
        self.resolve(between - changed)
        st.refold(self.iid, changed | between, self._scopes())
        sels = st.get_meta("self_sel")
        if sels:
            self.sync_self([Selection.from_cbor(x) for x in sels], fetcher)
        # only now: until the new trees were read, nodes they share with the
        # old ones had no other reference
        st.collect_nodes()

    def _update_held(self, old_roots: dict, cp, nf):
        """Keep held ranges exact across an anchor move: apply the trees' diff
        inside each held interval to the learned rows (logged, so pages that
        read them are re-derived; trees aren't marked: they are the head's)."""
        st = self.store
        for m in st.rules:
            ivs = st.held_intervals(m)
            new = cp["roots"].get(m)
            if not ivs or new is None or old_roots.get(m) in (None, new):
                continue
            try:
                for lo, hi in ivs:
                    for k, (_o, v) in tree.diff(old_roots[m], new, nf, lo or None, hi).items():
                        st.learn_emission(m, k, v, log=True)
            except tree.MissingNode:  # old nodes gone: forget, re-read on demand
                st.drop_held(m)

    def _adopt_own(self, cp, d):
        """A shallow device re-anchors on the checkpoint it just signed: its
        trees are our cached roots, and the entries of entities we folded
        since the old anchor are the new base."""
        st = self.store
        between = self._range_entities(st.anchor(self.iid), {w: s for w, s, _ in cp["frontier"]})
        with st.tx():
            for e in between:
                ent = st.entity(e)
                if ent is not None and ent.src is None:
                    st.set_base(e, ent.entry)
                else:
                    st.db.execute("DELETE FROM base WHERE entity=?", (e,))
            st.set_anchor(self.iid, cp, d, complete=False)

    # --- multi-device builders: pull-bump-push (C.D) ------------------------------------------

    # --- recovery factor locations (C.P.3: the owner's devices check them) ----------------------

    FACTOR_CHECK_MS = 86_400_000  # (how often a publishing device checks them)

    def factor_locations(self) -> list[str]:
        """Where a recovery must be served for readers to accept it: the location factors of the
        newest recovery event's policy (first contact needs them serving it), and of the current,
        unused one where this device knows them (it made it: the policy is sealed to its shares)."""
        from .identity import chain_locations

        env = self.store.envelope(self.iid)
        chain = (env or {}).get("chain") or []
        newest = chain_locations(env, len(chain) - 1) if chain else set()
        return sorted(newest | set(self.keys.get("factors") or ()))

    def check_factors(self, fetcher: Fetcher) -> list[dict]:
        """Fetch the identity at each factor location: [{"location", "why"}] for those that don't
        serve this chain (unreachable, nothing there, another identity, an older chain, or a
        different one: disputed). Kept for `factor_problems`."""
        from .sync import ENVELOPE_MAX
        from .transport import FetchError

        env = self.store.envelope(self.iid)
        ours = [recovery_digest(e) for e in env["chain"]] if env else []
        out = []
        for loc in self.factor_locations():
            try:
                raw = fetcher.get(loc + layout.IDENTITY, mutable=True)
            except FetchError:
                out.append({"location": loc, "why": "unreachable"})
                continue
            try:
                theirs = decode(raw, ENVELOPE_MAX) if raw else None
                same = theirs is not None and identity_id(theirs["genesis"]) == self.iid
                chain = [recovery_digest(e) for e in theirs["chain"]] if same else []
            except (ValueError, KeyError, TypeError):
                theirs, same = None, False
            if theirs is None:
                out.append({"location": loc, "why": "serves nothing"})
            elif not same:
                out.append({"location": loc, "why": "serves another identity"})
            elif chain[:len(ours)] != ours[:len(chain)]:
                out.append({"location": loc, "why": "serves a different recovery of it: disputed"})
            elif len(chain) < len(ours):
                out.append({"location": loc, "why": "serves an older copy"})
        self.store.set_meta("factors_checked", {"at": self.clock(), "problems": out})
        return out

    def maybe_check_factors(self, fetcher: Fetcher, every_ms: int | None = None) -> list[dict]:
        """`check_factors` once a day at most (a device with no factor locations fetches nothing);
        the problems last found otherwise."""
        got = self.store.get_meta("factors_checked") or {}
        due = self.clock() - got.get("at", 0) >= (self.FACTOR_CHECK_MS if every_ms is None else every_ms)
        if not due or not self.factor_locations():
            return got.get("problems") or []
        try:
            return self.check_factors(fetcher)
        except Exception:  # noqa: BLE001 -- a check that fails is tried again next time, never a failed publish
            return got.get("problems") or []

    def factor_problems(self) -> list[str]:
        """What to tell the owner about factor locations, as last checked."""
        import urllib.parse

        got = self.store.get_meta("factors_checked") or {}
        return [f"{urllib.parse.urlsplit(p['location']).netloc or p['location']} no longer serves your identity "
                f"({p['why']}): rotate your recovery policy without it."
                for p in got.get("problems") or ()]

    def sync_publish(self, fetcher: Fetcher, target: Target, render=None, max_rounds: int = 8,
                     backoff: float = 0.05) -> dict:
        """Publish this device's changes the multi-builder way: rounds of
        pull, merge the live head, build, `render(self)` (the app writes its
        changed pages), push, confirm -- until a round is confirmed (the live
        head is ours and covers every writer head). Parallel pushes from other
        devices only cost extra rounds. Returns a report."""
        import random

        report = {"rounds": 0, "lost": 0, "written": []}
        for i in range(max_rounds):
            report["rounds"] += 1
            r = self.publish_round(fetcher, target, render)
            report["last"] = r
            report["written"] += r.get("written") or []
            if r["confirmed"]:
                report["factors"] = self.maybe_check_factors(fetcher)
                return report
            report["lost"] += 1
            if backoff:
                time.sleep(backoff * (1 + random.random()) * 2 ** min(i, 5))
        raise PublishConflict(f"no confirmed round after {max_rounds} attempts: {report['last']}")

    def publish_round(self, fetcher: Fetcher, target: Target, render=None, push=True) -> dict:
        """One round (steps of §10). Split for tests: `prepare_round` then
        `push_round` then `confirm_round`."""
        from . import metrics

        with metrics.timed("publish.prepare"):  # (pull, merge, build, render)
            prep = self.prepare_round(fetcher, render)
        if self.revoked:
            raise DeviceRevoked("this device was revoked: it can't publish for this identity any more")
        if not push:
            return prep
        with metrics.timed("publish.push"):
            pushed = self.push_round(target, prep)
        metrics.count("publish.rounds")
        metrics.count("publish.files_written", len(pushed.get("written") or []))
        if not pushed["head_written"]:
            metrics.count("publish.lost")
            return {**prep, **pushed, "confirmed": False}
        with metrics.timed("publish.confirm"):
            return {**prep, **pushed, **self.confirm_round(fetcher, target, prep)}

    def prepare_round(self, fetcher: Fetcher, render=None) -> dict:
        """Pull every writer, merge the live head, build and render."""
        st = self.store
        fetcher = self._use_fetcher(fetcher)
        try:
            _auth, base = self._fetch_own(fetcher)
        except SyncError:
            if not (self.is_admin and self.store.envelope(self.iid)):
                raise
            base = self.authority.locations[0]  # a new identity: this round publishes it
            self.store.set_meta("own_base", base)
            self.fetcher = fetcher
            head = None
        else:
            self.pull(fetcher)
            head = self._live_head(base, fetcher)
        if head is not None and head[0] is not None and head[1] != st.latest_checkpoint(self.iid, "mine")[1]:
            self._merge_head(head[0], head[1], base, fetcher)
        res = self.build()
        if render is not None:
            render(self)
        cp, d = st.latest_checkpoint(self.iid, "mine")
        return {"expect": head[2] if head else None, "checkpoint": cp, "digest": d, "build": res}

    def push_round(self, target: Target, prep: dict) -> dict:
        """Upload what changed (deletions wait for a confirmed round), with
        the `mine` head last and, where the target supports it, as a
        compare-and-swap against the head the round started from."""
        self._seal()  # (a write since the build may have opened another commit: it goes out now)
        head_path = layout.view_head("mine")
        owed_key = "deletes_owed:" + target.name  # (a one-commit target's: confirmed, sent with this round)
        owed = [p for p in (self.store.get_meta(owed_key) or []) if self.store.files.get(p) is None] \
            if getattr(target, "one_commit", False) else []
        for p in owed:
            target.delete(p)
        cp = prep["checkpoint"]
        new = encode(cp) if cp is not None else None
        put_if = getattr(target, "put_if", None)
        changed_head = not (new is None or new == prep["expect"])
        try:
            # a target whose put_if commits staged files (GitHub) gets one commit per round
            written = publish_journal(self.store, target, self.publishable_check(), deletes=False, advance=False,
                                      skip=(head_path,), finish=not (changed_head and put_if is not None))
        except PushRejected:
            return {"head_written": False, "written": [], "reason": "push rejected"}
        if not changed_head:
            self._owed_sent(owed_key, owed)
            return {"head_written": True, "written": written["written"]}
        if put_if is not None:
            try:
                ok = put_if(head_path, new, prep["expect"])
            except PushRejected:
                return {"head_written": False, "written": written["written"], "reason": "push rejected"}
            self._owed_sent(owed_key, owed)  # (committed either way: a lost round commits what it staged)
            if not ok:
                return {"head_written": False, "written": written["written"], "reason": "head changed"}
        else:
            target.put(head_path, new)
            try:
                finish = getattr(target, "finish", None)
                if finish is not None:
                    finish()
            except PushRejected:
                return {"head_written": False, "written": written["written"], "reason": "push rejected"}
        return {"head_written": True, "written": written["written"] + [head_path]}

    def confirm_round(self, fetcher: Fetcher, target: Target, prep: dict) -> dict:
        """Re-read the live head and every writer head. Confirmed iff the head
        is the one we built on or pushed and no writer is ahead of its
        frontier; then deferred deletions go out and the target's cursor moves."""
        auth, base = self._fetch_own(fetcher)
        head = self._live_head(base, fetcher)
        if head is None or head[1] != prep["digest"]:
            return {"confirmed": False, "reason": "head replaced"}
        fr = frontier_of(head[0])
        for w, g in auth.writers.items():
            data = get_any(fetcher, writer_bases(auth, w, base), layout.writer_head(w), mutable=True)
            if data is None:
                continue
            try:
                h, _ = check_commit(data, auth)
            except ValueError:
                continue
            limit = h["seq"]
            end = g.get("end")
            if end == "none":
                continue
            if isinstance(end, list):
                limit = min(limit, end[0])
            if limit > fr.get(w, (0, None))[0]:
                return {"confirmed": False, "reason": f"writer {b32(w)[:8]} ahead"}
        if getattr(target, "one_commit", False):  # (GitHub: a commit, a Pages build: sent with the next round's)
            done = publish_journal(self.store, target, self.publishable_check(), puts=False, deletes=False,
                                   finish=False)
            if done["gone"]:
                key = "deletes_owed:" + target.name
                with self.store.tx():
                    was = self.store.get_meta(key) or []
                    self.store.set_meta(key, sorted({*was, *done["gone"]}))
                    if not was:
                        self.store.set_meta("deletes_owed_at:" + target.name, int(time.time()))
            return {"confirmed": True, "deleted": []}
        done = publish_journal(self.store, target, self.publishable_check(), puts=False)
        return {"confirmed": True, "deleted": done["deleted"]}

    def deletes_due(self, name: str, wait: tuple[float, float], now: float | None = None) -> int:
        """Confirmed deletions owed to one-commit target `name` (see `confirm_round`) that have
        waited for a round to go with long enough to be one alone: `wait` = (for what was
        deleted -- a deleted post's page, an erased object, a message's image --, for the internal
        files a round leaves behind, layout.ROOT's, that nothing links to). How many (0: not yet;
        they wait for the next round)."""
        owed = self.store.get_meta("deletes_owed:" + name) or []
        waited = (time.time() if now is None else now) - (self.store.get_meta("deletes_owed_at:" + name) or 0)
        pages = any(not p.startswith(layout.ROOT) or p.startswith(layout.ROOT + "o/") for p in owed)
        return len(owed) if owed and waited >= (wait[0] if pages else wait[1]) else 0

    def _owed_sent(self, key: str, owed: list):
        if owed:
            with self.store.tx():
                self.store.set_meta(key, [p for p in (self.store.get_meta(key) or []) if p not in owed])

    # --- writers and their builder ---------------------------------------------------------

    def notify_writer(self, endpoints: list[str]) -> int:
        """Tell the builder(s) this device's writer has new commits (a writer
        hint): they pull just this writer instead of polling every one."""
        wid = self.keys.get("wid")
        g = self.authority.writers.get(wid) or {}
        h = make_hint(self.iid, "mine", self.store.head_seq(self.iid, wid), g.get("inbox") or self.authority.locations,
                      writer=wid)
        return sum(send_hint(e, h) for e in endpoints)

    def handle_hint(self, hint: dict, fetcher: Fetcher):
        """A writer hint for our own identity pulls only that writer (if it is
        ahead of what we hold); other hints go to `hints.handle_hint`."""
        if hint["id"] != self.iid or "writer" not in hint:
            return handle_hint(self.store, hint, fetcher)
        w = hint["writer"]
        if w not in self.authority.writers or self.store.head_seq(self.iid, w) >= hint["seq"]:
            return None
        return self.pull(fetcher, writers=[w])[w]

    def trim_inbox(self, target: Target, fetcher: Fetcher) -> int:
        """Delete this writer's commits and objects from its inbox once the
        identity's signed checkpoint covers them (the builder has republished
        them to the location -- or erased them). Never earlier: until covered,
        the inbox is the only copy the builder can read. Keeps the head file.
        Returns how many files were deleted; O(newly covered)."""
        auth, base = self._fetch_own(fetcher)
        cp, _ = fetch_checkpoint(self.store, auth, base, fetcher)
        wid = self.keys.get("wid")
        cov = frontier_of(cp).get(wid, (0, None))[0]
        key = "inbox_trim:" + target.name
        start = self.store.get_meta(key, 0)
        n = 0
        for seq in range(start + 1, cov + 1):
            paths = [layout.commit(wid, seq)]
            for (v,) in self.store.q("SELECT v FROM ops WHERE owner=? AND writer=? AND seq=? AND v IS NOT NULL",
                                     self.iid, wid, seq):
                paths.append(layout.obj(v))
                rec = self.store.record(v)
                paths += [layout.obj(o) for o in record_objects(rec)]
            for p in paths:
                target.delete(p)
                n += 1
        if cov > start:
            self.store.set_meta(key, cov)
        return n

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
        try:  # (what was left at home is read from there: not files here, but ours all the same)
            at_home = [r for r in old.q("SELECT path FROM at_home")]
        except Exception:  # noqa: BLE001
            at_home = []
        old.db.close()
        if old.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                Path(old.path + suffix).unlink(missing_ok=True)
        st = Store(old.path, rules, files=files, cache=cache, owner=self.iid)
        st.db.executemany("INSERT OR IGNORE INTO at_home VALUES(?)", at_home)
        self.store, self._auth = st, None
        for path in list(cache.list("memo/")):
            cache.delete(path)
        info = decode(cache.get("anchor.cbor") or encode({}))
        shallow = info.get("complete") is False
        with st.tx():
            auth = verify_identity(files.get(layout.IDENTITY), self.iid, served=EVERY_LOCATION)  # our own files
            st.save_identity(auth)
            self._rebuild_checkpoints(auth)
            cp, cpd = st.latest_checkpoint(self.iid, "mine")
            if cp is not None and shallow:
                # a shallow device: anchored on the checkpoint it holds; base
                # entries are whatever archive nodes it fetched
                st.set_anchor(self.iid, cp, cpd, complete=False)
                for m in ("links", "time", "archive"):  # core values carry the entry; the archive's wins
                    if m in cp["roots"]:
                        for k, v in tree.walk_held(cp["roots"][m], st.fetch_node):
                            eid = entity_of_key(k)
                            try:
                                st.set_base(eid, parse_entry(eid, v)[0])
                            except EntryError:
                                continue
            self._rebuild_packs()  # (folded-in history is read back from them)
            for wid in auth.writers:
                seq = st.chain_base(self.iid, wid) + 1
                while (data := files.get(layout.commit(wid, seq)) or st.packed_commit(wid, seq)) is not None:
                    c, d = check_commit(data, auth)
                    if st.insert_commit(c, d) != "new":
                        break
                    seq += 1
            if cp is not None and not shallow:
                # anchored on our own latest checkpoint: its archive (local
                # nodes) is the state it covers; only later ops are refolded
                for k, v in tree.walk(cp["roots"]["archive"], st.fetch_node):
                    eid = entity_of_key(k)
                    st.set_base(eid, parse_entry(eid, v)[0])
                st.set_anchor(self.iid, cp, cpd, complete=True)
            signed = {w: s for w, s in st.anchor(self.iid).items()}
            values = {v: (w, sq) for v, w, sq in st.q(
                "SELECT v, writer, MAX(seq) FROM ops WHERE owner=? AND v IS NOT NULL GROUP BY v", self.iid)}
            for (b,) in st.q("SELECT entry FROM base WHERE owner=? AND entry IS NOT NULL", self.iid):
                e = decode(b)
                if e["s"] == "live":
                    values.setdefault(e["v"], (None, 0))
            for v, (w, sq) in values.items():
                data = files.get(layout.obj(v)) or st.packed_record(v)
                if data is not None:
                    st.put_object(v, "record", data)
                    for o in record_objects(decode(data)):
                        blob = files.get(layout.obj(o))
                        if blob is not None:
                            st.put_object(o, "blob", blob)
                elif w is not None and sq <= signed.get(w, 0):
                    # we signed coverage of it, so it was held and since erased
                    st.db.execute("INSERT OR IGNORE INTO objects(id, kind, held) VALUES(?,?,0)", (v, "record"))
            wid = self.keys.get("wid")
            for (v,) in st.q("SELECT v FROM ops WHERE owner=? AND writer=? AND v IS NOT NULL", self.iid, wid):
                st.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(v),))
                for o in record_objects(st.record(v)):
                    st.db.execute("INSERT OR IGNORE INTO authored VALUES(?)", (layout.obj(o),))
            for d, m in st.packs():  # loose copies of sealed history still around: as before, they go
                if "writer" in m:
                    self._fold_loose(m["writer"], m["from"])
            if cp is not None:
                st.refold(self.iid, [e for (e,) in st.q("SELECT entity FROM base WHERE owner=?", self.iid)])
        self.fold()
        reachable = self._recount_nodes()
        keep = {layout.node(d) for d in reachable}
        for path in list(files.list(layout.ROOT + "n/")):
            if path not in keep:
                st.delete_file(path)  # orphans from a crash between write and index
        for m in sorted(st.rules):
            st.build_root(m, own=True)
        st.db.execute("DELETE FROM new_nodes")
        st.db.execute("DELETE FROM erase_queue")
        st.db.execute("DELETE FROM records_dirty")
        # imported state: re-verify from local evidence
        local = LocalEvidence(st)
        for iid, body in kept_subscriptions(st):
            body = decode(body)
            sels = [Selection.from_cbor(x) for x in body["selections"]]
            follow(st, iid, body["locations"], sels, private=bool(body.get("private")))  # (a secret still)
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
        """Re-index held checkpoint files. Our chain is the one the held view
        head reaches through `prev`; siblings off it are kept unadopted."""
        st = self.store
        for view in ("mine", "full"):
            prefix = layout.view_checkpoint(view, b"\x00")[: -len(b32(b"\x00") + ".cbor")]
            cps = {}
            for p in st.files.list(prefix):
                cp, d = verify_checkpoint(st.files.get(p), auth, view)
                cps[d] = cp
            if not cps:
                continue
            head = st.files.get(layout.view_head(view))
            cur = checkpoint_digest(decode(head)) if head else max(cps, key=lambda d: cps[d]["seq"])
            chain = []
            while cur in cps:
                chain.append(cur)
                cur = cps[cur]["prev"]
            for d, cp in sorted(cps.items(), key=lambda x: x[1]["seq"]):
                if d not in chain:
                    st.save_checkpoint(cp, d, adopt=False)
            for d in reversed(chain):
                st.save_checkpoint(cps[d], d)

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
            node = tree.decode_node(data)
            if node["l"] > 0:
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
                        st.set_meta(f"commitblock:{meta['writer'].hex()}:{(meta['from'] - 1) // COMMIT_BLOCK}", e["d"])

    # --- sources -------------------------------------------------------------------------------

    def follow(self, iid: bytes, locations: list[str], selections: list[Selection], private: bool = False):
        follow(self.store, iid, locations, selections, private=private)

    def sync(self, fetcher: Fetcher, skip=()) -> dict:
        """Read every source subscribed to (but `skip`)."""
        out = {iid: sync_source(self.store, iid, fetcher) for iid in subscriptions(self.store) if iid not in skip}
        self.expire()
        return out

    def expire(self) -> int:
        """Records past their `expires` (C.X.10): others' gone from here; ours
        deleted (erased from hosts once a checkpoint covers it). Returns how many of ours."""
        own = self.store.expire(self.clock())  # (a deletion takes them off the list)
        if own:
            with self.batch():
                for eid in own:
                    self.delete(eid)
        return len(own)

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
        self.expire()  # (our records past their time: deleted, then erased as any deletion)
        self._seal()  # a checkpoint may cover it
        self.fold()
        changed = set(st.get_meta("unbuilt", []))
        st.set_meta("unbuilt", [])
        erased = self._erase()
        covered = st.covered(self.iid)
        frontier = {w: (covered.get(w, 0), st.commit_digest(self.iid, w, covered.get(w, 0))) for w in auth.writers}
        roots = {m: st.build_root(m, own=True) for m in sorted(st.rules)}
        res = BuildResult(changed, roots, erased=erased)
        if sign and self.is_publisher():
            before = st.latest_checkpoint(self.iid, "mine")[1]
            res.checkpoint = self._checkpoint("mine", RULE_MINE, frontier, [], roots)
            shallow = st.anchor(self.iid) and not st.anchor_complete(self.iid)
            if shallow:
                cp, d = st.latest_checkpoint(self.iid, "mine")
                if d != before:
                    self._adopt_own(cp, d)
                self.gc()
                st.prune_changes()
                return res  # no full view or packs: they need the whole state
            subs = subscriptions(st)
            # a full view mirrors every import, so it would name private subscriptions (C.B.6)
            if subs and self.is_publisher("full") and not any(s["private"] for s in subs.values()):
                sources = []
                for sid in sorted(subs):
                    d = st.get_meta("sub_cp:" + sid.hex())
                    cp = st.checkpoint_by_digest(d) if d else None
                    if cp:
                        sources.append([sid, cp["view"], cp["seq"], d])
                full_roots = {m: st.build_root(m) for m in sorted(st.rules)}
                res.full_checkpoint = self._checkpoint("full", RULE_FULL, frontier, sources, full_roots)
            self._update_packs()
        self.store.reap(self.clock())  # O(due): files folded into packs or replaced a while ago
        self.gc()  # O(garbage): nodes that just left the retention window
        st.prune_changes()
        return res

    def _checkpoint(self, view, rule, frontier, sources, roots):
        """Sign the next checkpoint of `view` on top of our latest one (which a
        round first sets to the live head, see `sync_publish`): seq above both
        it and anything we signed, prev = it. Skipped if nothing changed."""
        st, auth = self.store, self.authority
        last, last_d = st.latest_checkpoint(self.iid, view)
        fr = [[w, s, d] for w, (s, d) in sorted(frontier.items())]
        if last and last["frontier"] == fr and last["roots"] == roots and last["sources"] == sorted(sources) \
                and last["auth"][2] == auth.digest:
            return last
        if last is not None:
            low = [w for w, s, _ in last["frontier"] if w in auth.writers and s > frontier.get(w, (0, None))[0]]
            if low:
                raise RepoError("refusing to sign a frontier below the checkpoint it extends (writers "
                                f"{[b32(w)[:8] for w in low]}): pull them first")
        top = st.q1("SELECT MAX(seq) FROM checkpoints WHERE owner=? AND view=?", self.iid, view)[0] or 0
        cp = make_checkpoint(auth, view, top + 1, last_d, rule, frontier, sources, roots,
                             self.clock(), self._key("publisher"))
        cp, d = verify_checkpoint(cp, auth, view, (last["seq"], last_d) if last else None)
        with st.tx():
            st.save_checkpoint(cp, d)
            st.write_file(layout.view_head(view), encode(cp))
            # retention: nodes of the last NODE_RETAIN checkpoints stay (locally
            # and on hosts) so readers mid-sync across a head change find them
            for r in cp["roots"].values():
                st.pin_node(r)
            old = st.checkpoint_back(self.iid, view, NODE_RETAIN)
            if old is not None:
                for r in old["roots"].values():
                    st.unpin_node(r)
                # its nodes are going, so the checkpoint itself is no use to anyone
                st.delete_later(st.checkpoint_path(self.iid, view, checkpoint_digest(old)), self._due())
        return cp

    # --- packs and garbage collection ------------------------------------------------------

    def packs(self) -> list[tuple[bytes, dict, bytes, list]]:
        st = self.store
        return [(d, m, st.pack_data(d), st.pack_objects(d)) for d, m in st.packs()]

    def _add_pack(self, items, meta, objects) -> int:
        d, data = make_pack(items)
        self.store.add_pack(d, data, meta, objects)
        return len(data)

    def _due(self) -> int:
        return self.clock() + self.store.config("grace_ms", GRACE_MS)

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
        sealed = []
        with st.tx():
            changed = False
            for w in self.authority.writers:
                head = st.head_seq(self.iid, w)
                start = st.get_meta("commitpack:" + w.hex(), 1)
                while start + COMMIT_BLOCK - 1 <= head:
                    items = [("commit", st.commit_body(self.iid, w, s)) for s in range(start, start + COMMIT_BLOCK)]
                    if all(b is not None for _, b in items):  # an anchored builder lacks commits below its anchor
                        d, data = make_pack(items)
                        st.add_pack(d, data, {"writer": w, "from": start, "to": start + COMMIT_BLOCK - 1}, [])
                        st.set_meta(f"commitblock:{w.hex()}:{(start - 1) // COMMIT_BLOCK}", d)
                        sealed.append((w, start))
                        changed = True
                    start += COMMIT_BLOCK
                    st.set_meta("commitpack:" + w.hex(), start)
            cp, _ = st.latest_checkpoint(self.iid, "mine")
            if cp is not None:
                changed |= self._update_record_packs(cp["seq"])
                changed |= self._update_node_packs(cp)
            if changed:
                # O(#packs) metadata (≈ N/64 entries), no pack bytes read
                catalog = [{**m, "d": d} for d, m in st.packs()]
                st.write_file(CATALOG, make_catalog(catalog))
            for w, start in sealed:
                self._fold_loose(w, start)

    def _fold_loose(self, w: bytes, start: int):
        """A sealed commit block's loose files (its commits, and the records
        they introduced that a record pack now holds) are stored once: in the
        packs. They go after the grace period; the newest commits (the
        unsealed block) and their records stay loose for readers fetching
        just them. Reads fall back to the packs (`Store.packed_*`)."""
        st, due = self.store, self._due()
        paths = [st.commit_path(self.iid, w, seq) for seq in range(start, start + COMMIT_BLOCK)]
        for (v,) in st.q("SELECT v FROM ops WHERE owner=? AND writer=? AND seq>=? AND seq<? AND v IS NOT NULL",
                         self.iid, w, start, start + COMMIT_BLOCK):
            if st.q1("SELECT 1 FROM packs WHERE kind='records' AND first<=? AND last>=?", v, v) and \
                    st.q1("SELECT 1 FROM objects WHERE id=? AND kind='record' AND held=1", v):
                paths.append(st.obj_path(v))
        for p in paths:
            if st.files.exists(p):
                st.delete_later(p, due)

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
            st.delete_pack(d, self._due())  # nodes hold no plaintext: no hurry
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
        done, made, old = set(), set(), {}
        todo = sorted(dirty, reverse=True)
        while todo:
            x = todo.pop()
            r = st.q1(f"SELECT MAX(v) FROM entities WHERE {own} AND vb=1 AND v<?", self.iid, x)
            lo = r[0] if r else None
            r = st.q1(f"SELECT MIN(v) FROM entities WHERE {own} AND vb=1 AND v>=?", self.iid, x)
            hi = r[0] if r else None
            if (lo, hi) in done:
                continue
            done.add((lo, hi))
            # old packs overlapping this run (runs merge/split as boundary records come and go)
            for (d, first, last) in st.q("SELECT digest, first, last FROM packs WHERE kind='records' AND last>? AND "
                                         "(? IS NULL OR first<=?)", lo or b"", hi, hi):
                if d not in old and d not in made:
                    old[d] = None
                    # a pack reaching past this run (a boundary appeared): its other runs are packed again
                    # too, since packs are where folded-in history lives
                    if lo is not None and first <= lo:
                        todo.append(first)
                    if hi is not None and last > hi:
                        todo.append(last)
            sql = f"SELECT v FROM entities WHERE {own} AND v IS NOT NULL" + (" AND v>?" if lo else "") + \
                (" AND v<=?" if hi else "") + " ORDER BY v"
            args = [self.iid] + ([lo] if lo else []) + ([hi] if hi else [])
            run = [(v, data) for (v,) in st.q(sql, *args) if (data := st.get_object(v)) is not None]
            for i in range(0, len(run), 3 * RECORD_CHUNK):
                part = run[i:i + 3 * RECORD_CHUNK]
                d, data = make_pack([("record", data) for _, data in part])
                st.add_pack(d, data, {"view": "mine", "kind": "records", "seq": seq, "first": part[0][0],
                                      "last": part[-1][0]}, [v for v, _ in part])
                made.add(d)
        for d in old:  # (only now: every run's records may be read back from them)
            if d in made:
                continue
            # erased content goes at once; otherwise readers of the old catalog get a grace period
            held = st.pack_objects(d)
            erased = not held or any(st.q1("SELECT 1 FROM objects WHERE id=? AND held=0", o) for o in held)
            st.delete_pack(d, None if erased else self._due())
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
        # A shallow device knows every reference to a *record* of an entity it
        # folded (a record belongs to one entity: it carries a random nonce),
        # but not to a blob several records may embed: blobs are erased by the
        # next device holding the whole state (it queues them when it folds
        # the same ops).
        shallow = bool(st.anchor(self.iid)) and not st.anchor_complete(self.iid)
        covered = st.covered(self.iid)
        erased = []
        with st.tx():
            while True:
                batch = [o for (o,) in st.q("SELECT oid FROM erase_queue LIMIT 512")]
                if not batch:
                    break
                for oid in batch:
                    st.db.execute("DELETE FROM erase_queue WHERE oid=?", (oid,))
                    if owner_of(oid) != self.iid or st.referenced(oid) or not st.holds_object(oid):
                        continue
                    pending = st.q("SELECT writer, seq FROM ops WHERE owner=? AND v=?", self.iid, oid)
                    if any(seq > covered.get(w, 0) for w, seq in pending):
                        continue
                    if shallow and st.q1("SELECT kind FROM objects WHERE id=?", oid)[0] != "record":
                        continue  # a blob: other records may embed it
                    data = st.get_object(oid)
                    if pending:  # a record: its embeds may now be unreferenced too
                        for o in record_objects(decode(data)):
                            st.db.execute("INSERT OR IGNORE INTO erase_queue VALUES(?)", (o,))
                    st.erase_object(oid)
                    erased.append(oid)
        return erased

    # --- publish ---------------------------------------------------------------------------------

    def publishable(self, path: str) -> bool:
        """Which files this device may publish (v4, C.D). Content-addressed or
        signed immutable files are safe from anyone; mutable files only from
        the role that produces them (a stale copy would otherwise roll a
        location back). Every device with a publisher grant builds: views,
        nodes, checkpoints and rendered pages. (For many paths at once,
        `publishable_check`: what it depends on is looked up once.)"""
        return self.publishable_check()(path)

    def publishable_check(self):
        """`publishable` as a function of the path, with the authority's grants
        and the public sources looked up once (and only when needed)."""
        memo: dict = {}

        def get(k, f):
            if k not in memo:
                memo[k] = f()
            return memo[k]

        publisher = lambda: get("publisher", self.is_publisher)
        public = lambda: get("public", lambda: {b32(s) for s, sub in subscriptions(self.store).items()
                                                 if not sub["private"]})

        def check(path: str) -> bool:
            if not path.startswith(layout.ROOT):
                return True  # rendered site files written on this device
            if path == layout.IDENTITY:
                return get("admin", lambda: self.is_admin)
            if path.startswith(layout.ROOT + "w/"):
                wid = get("wid", lambda: self.keys.get("wid"))
                own = wid is not None and path.startswith(layout.writer_head(wid)[: -len(layout.MUTABLE_SUFFIX)])
                if path.endswith(layout.MUTABLE_SUFFIX):
                    return own
                return own or publisher()  # signed commits: builders republish inbox writers'
            if path.startswith(layout.ROOT + "o/"):
                # puts: what our own ops introduced, and what we pulled from inbox
                # writers (republished to the location); never another fetched copy
                # -- it could resurrect a payload another device erased. Deletions
                # (erasure, after a confirmed round) from any publisher.
                if self.store.q1("SELECT 1 FROM authored WHERE path=?", path) is not None:
                    return True
                return publisher() and not self.store.files.exists(path)
            if path.startswith(layout.ROOT + "retired/"):
                return True  # content-addressed, referenced by the signed authority
            if path.startswith(layout.ROOT + "src/"):
                # evidence for sources we follow (a lookup's leftovers are not served)
                return publisher() and (path.split("/", 3)[2] in public() or self.store.files.get(path) is None)
            return publisher()  # views, checkpoints, nodes, packs, catalog
        return check

    def write_site(self, files: dict[str, bytes]):
        """Replace the set of rendered site files with `files` (only changed
        bytes are written; vanished paths are deleted). For apps that render
        everything each time; incremental apps use `apply_outputs`."""
        write_site(self.store, files)

    def apply_outputs(self, changes: dict[str, bytes | None], remote_deletes: bool = False):
        """Apply incremental site changes {path: bytes | None (delete)}.
        remote_deletes: journal deletions of files never held here (a shallow
        device's routes decide for pages other devices rendered)."""
        st = self.store
        with st.tx():
            for p, data in changes.items():
                if data is None:
                    st.delete_file(p, remote=remote_deletes)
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
        self._seal()
        return publish_journal(self.store, target, self.publishable_check())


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


def publish_journal(store: Store, target: Target, publishable=lambda p: True, *, puts: bool = True,
                    deletes: bool = True, advance: bool = True, skip=(), finish: bool = True) -> dict:
    """Bring `target` up to date with the store's files: writes for paths that
    exist, deletes for paths that are gone. Order: immutable content first,
    then mutable heads (the `mine` head last), then deletions, so readers never
    see a head before what it references, and erasure follows the new head.
    A publish round (C.D) splits this: puts without deletions or cursor
    movement (`skip`: the head, written by compare-and-swap), then, once the
    round is confirmed, deletions and the cursor."""
    cursor = store.target_cursor(target.name)
    if cursor is None:  # every held file, plus journaled deletions (a listing has none)
        journaled, top = store.journal_since(0)
        paths = list(dict.fromkeys([*store.files.list(), *journaled]))
    else:
        paths, top = store.journal_since(cursor)
    put, dels = {}, []
    for p in paths:
        if p in skip or not publishable(p):
            continue
        data = store.files.get(p)
        if data is None:
            dels.append(p)
        else:
            put[p] = data
    written = sorted(put, key=lambda p: (layout.is_mutable(p), p == layout.view_head("mine"), p)) if puts else []
    for p in written:
        target.put(p, put[p])
    if deletes:
        for p in sorted(dels):
            target.delete(p)
    done = getattr(target, "finish", None) if finish else None
    if done is not None:
        done()
    if advance:
        with store.tx():
            store.set_target_cursor(target.name, top)
    return {"written": written, "deleted": sorted(dels) if deletes else [], "gone": sorted(dels)}


def _reseal_dm_log(path, old, new):
    """(A history file from before `items`.) Its rows from vault `old` to `new`."""
    import sqlite3

    db = sqlite3.connect(str(path), isolation_level=None)
    try:
        db.execute("BEGIN IMMEDIATE")
        for table, key in (("items", "seq"), ("convs", "conv")):
            for k, d in db.execute(f"SELECT {key}, data FROM {table}").fetchall():  # (fixed names)
                db.execute(f"UPDATE {table} SET data=? WHERE {key}=?",
                           (new.seal(old.unseal(d, b"coulomb/dm-log"), b"coulomb/dm-log"), k))
        db.execute("COMMIT")
    finally:
        db.close()
