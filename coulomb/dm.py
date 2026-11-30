"""Direct messages, the static tier (design C.B.7): PQXDH and the Double
Ratchet between devices, Sesame-style fan-out to every device of both
identities, delivered as sealed records in the sender's repository under
the pair's weekly tag.

Records:
  * `coulomb.devkeys@1`, one per device, signed by its device key:
      {"wid", "ik", "spk": [id, pub], "pqspk": [id, pub], "dbox", "at", "sig"}
    The signed prekeys rotate every 7 days; the device keeps the two before.
  * a message is a `coulomb.sealed@1`:
      {"suite": 1, "tag", "from": sender wid, "seal": {"ratchet": [slot...]},
       "body": ChaCha20-Poly1305(K, padded cbor(inner)), "nonce"}
    with one slot per recipient device {"h": encrypted header, "k":
    ratchet(K), "i"?: the session init, encrypted under the pair secret}.

This device's messaging state (identity and prekeys, sessions, history) is
device-local: `dm.sealed` (sealed with the device vault) or `dm.cbor`. It
never enters the store or any index.
"""

from __future__ import annotations

import os
import random
from pathlib import Path

from . import chacha, hpke, mlkem, ratchet, x25519
from .box import SEALED, SUITE, _aad, _pad, _unpad, tag_from_shared
from .codec import decode, encode
from .crypto import CryptoError, SigningKey, verify_struct
from .identity import EVERY_LOCATION, verify_identity
from .ids import entity_of_key, owner_of, prefix_range
from .index import tag_prefix, time_prefix

DEVKEYS = "coulomb.devkeys@1"
RESET = "coulomb.dm-reset@1"
TRANSFER = "coulomb.dm-transfer@1"
HISTORY = "coulomb.dm-history@1"
GROUP = "coulomb.dm-group@1"  # a group's state, sent to each member over the pairwise sessions
WEEK_MS = 7 * 86400 * 1000
PREKEY_MS = WEEK_MS
KEEP_PREKEYS = 3  # the current signed prekey and the two before it
MAX_SLOTS = 32
SESSIONS_PER_DEVICE = 3
RESET_EVERY_MS = 86400 * 1000
WINDOW_WEEKS = 4  # how far back a device looks for messages it hasn't read
TRANSFER_MAX = 200 * 1024


class DMError(ValueError):
    pass


def epoch(at_ms: int) -> int:
    return at_ms // WEEK_MS


def _key(iid: bytes, wid: bytes) -> str:
    return (iid + wid).hex()


class Messenger:
    """A repo's messaging: `send`, `receive`, `conversation`."""

    def __init__(self, repo):
        self.repo = repo
        self._st: dict | None = None
        self._auths: dict[bytes, tuple] = {}

    # --- device-local state -----------------------------------------------------------

    def _files(self) -> tuple[Path, Path] | None:
        p = self.repo.path
        return (p / "dm.sealed", p / "dm.cbor") if p else None

    @property
    def st(self) -> dict:
        if self._st is None:
            f = self._files()
            data = None
            if f and f[0].exists():
                data = decode(self.repo.vault.unseal(f[0].read_bytes(), b"coulomb/dm"))
            elif f and f[1].exists():
                data = decode(f[1].read_bytes())
            self._st = data or {"ik": x25519.generate(), "spk": [], "pq": [], "devkeys": None, "since": None,
                                "sessions": {}, "history": [], "seen": {}, "resets": {}, "backed_up": {},
                                "groups": {}}
            self._st.setdefault("groups", {})
        return self._st

    def save(self):
        from .vault import write_atomic

        f = self._files()
        if f is None:
            return
        if self.repo.vault is None:
            write_atomic(f[1], encode(self.st))
        else:
            write_atomic(f[0], self.repo.vault.seal(encode(self.st), b"coulomb/dm"))
            if f[1].exists():
                f[1].unlink()

    # --- device keys ------------------------------------------------------------------

    def ensure_devkeys(self, force: bool = False) -> bytes | None:
        """Publish (or refresh) this device's `devkeys`: on first use, when
        the signed prekeys are a week old, and when the delivery key changed.
        Returns the record's entity id (None on a device not granted yet)."""
        repo, st = self.repo, self.st
        wid = repo.keys.get("wid")
        if wid is None or repo.revoked:
            return None
        now = repo.clock()
        dbox = hpke.xwing_public(repo.keys["dbox"])
        stale = not st["spk"] or now - st["spk"][0][2] >= PREKEY_MS
        if not (force or stale or st["devkeys"] is None or st.get("dbox") != dbox
                or st.get("wid") != wid):
            e = repo.store.entity(st["devkeys"])
            if e is not None and e.live:
                return st["devkeys"]
        if stale or st.get("wid") != wid:
            st["spk"].insert(0, [os.urandom(8), x25519.generate(), now])
            st["pq"].insert(0, [os.urandom(8), mlkem.generate(), now])
            del st["spk"][KEEP_PREKEYS:], st["pq"][KEEP_PREKEYS:]
        rec = {"type": DEVKEYS, "wid": wid, "ik": x25519.public(st["ik"]),
               "spk": [st["spk"][0][0], x25519.public(st["spk"][0][1])],
               "pqspk": [st["pq"][0][0], mlkem.public(st["pq"][0][1])], "dbox": dbox, "at": now,
               "nonce": os.urandom(16)}
        rec = SigningKey(repo.keys["publisher"]).sign_struct("devkeys", rec)
        old = repo.store.entity(st["devkeys"]) if st["devkeys"] and st.get("wid") == wid else None
        if old is not None and old.live:
            repo.edit(old.id, rec)
        else:
            st["devkeys"] = repo.create(rec)
        st["wid"], st["dbox"] = wid, dbox
        st["since"] = st["since"] if st.get("since") and old is not None else now
        self.save()
        return st["devkeys"]

    def authority(self, iid: bytes):
        if iid == self.repo.iid:
            return self.repo.authority
        seen = self.repo.store.last_seen(iid)
        if seen is None:
            return None
        cached = self._auths.get(iid)
        if cached is None or cached[0] != seen:
            env = self.repo.store.envelope(iid)
            cached = (seen, verify_identity(env, iid, served=EVERY_LOCATION))
            self._auths[iid] = cached
        return cached[1]

    def devkeys(self, iid: bytes) -> dict[bytes, dict]:
        """{wid: devkeys} for each active device of `iid` that published
        verified device keys (signed by the device key its grant names)."""
        auth = self.authority(iid)
        if auth is None:
            return {}
        out = {}
        for k, _ in self.repo.store.range("time", *prefix_range(time_prefix(DEVKEYS)), owner=iid):
            e = self.repo.store.entity(entity_of_key(k))
            if not (e and e.live and e.type == DEVKEYS):
                continue
            r = e.record
            g = auth.writers.get(r.get("wid"))
            if not (g and g.get("end") is None and g.get("device")):
                continue
            if not verify_struct(g["device"], "devkeys", r):
                continue
            if r["wid"] not in out or r["at"] > out[r["wid"]]["at"]:
                out[r["wid"]] = r
        return out

    # --- pairs ------------------------------------------------------------------------

    def _pair(self, peer: bytes) -> tuple[bytes, tuple[int, int]]:
        """(the X25519 pair secret, the ordered box key numbers) with `peer`."""
        me = self.repo.iid
        mine = self.repo.authority.box
        ring = self.repo.box_keyring()
        theirs = self.authority(peer).box if self.authority(peer) else None
        if mine is None or mine["n"] not in ring:
            raise DMError("this device doesn't hold the box key yet")
        if theirs is None:
            raise DMError("they haven't set up a box (an older client)")
        shared = x25519.shared(ring[mine["n"]][1], theirs["tag"])
        ns = (mine["n"], theirs["n"]) if me < peer else (theirs["n"], mine["n"])
        return shared, ns

    def tag(self, peer: bytes, ep: int) -> bytes:
        shared, ns = self._pair(peer)
        return tag_from_shared(shared, ns, ep)

    def tags(self, peer: bytes, now: int | None = None) -> list[bytes]:
        """The pair's tags a reader looks at: the last few weeks and the next."""
        ep = epoch(self.repo.clock() if now is None else now)
        try:
            return [self.tag(peer, e) for e in range(ep - WINDOW_WEEKS, ep + 2)]
        except DMError:
            return []

    def _init_key(self, secret: bytes, tag: bytes) -> bytes:
        return hpke.hkdf(secret, b"coulomb-init/v1" + tag, 32)

    # --- sending ----------------------------------------------------------------------

    def _session_for(self, iid: bytes, wid: bytes, dk: dict) -> dict:
        lst = self.st["sessions"].setdefault(_key(iid, wid), [])
        for s in lst:
            if ratchet.can_send(s):
                return s
        s = ratchet.initiate(self.st["ik"], self.repo.keys["wid"], wid, dk)
        lst.insert(0, s)
        del lst[SESSIONS_PER_DEVICE:]
        return s

    def _replace(self, iid: bytes, wid: bytes, old: dict | None, new: dict):
        lst = self.st["sessions"].setdefault(_key(iid, wid), [])
        lst[:] = [new] + [s for s in lst if s is not old and s["id"] != new["id"]]
        del lst[SESSIONS_PER_DEVICE:]

    def _targets(self, members: list[bytes]) -> list[tuple[bytes, bytes, dict]]:
        if self.ensure_devkeys() is None:
            raise DMError("this device isn't granted yet")
        me, targets = self.repo.iid, []
        for iid in members:
            dks = self.devkeys(iid)
            if not dks:
                raise DMError("they haven't set up messaging yet (no device keys)")
            targets += [(iid, w, d) for w, d in dks.items()]
        targets += [(me, w, d) for w, d in self.devkeys(me).items() if w != self.repo.keys["wid"]]
        if len(targets) > MAX_SLOTS:
            raise DMError(f"more than {MAX_SLOTS} devices")
        return targets

    def _build(self, members: list[bytes], tag: bytes, secret: bytes, inner: dict) -> tuple[dict, list, list]:
        """(the record's common fields, [slots for members' devices], [slots
        for our own other devices])."""
        me = self.repo.iid
        k, nonce = os.urandom(32), os.urandom(16)
        binding = _aad(me, nonce, tag)
        ikey = self._init_key(secret, tag)
        theirs, ours = [], []
        for iid, wid, dk in self._targets(members):
            s = self._session_for(iid, wid, dk)
            s2, h, c = ratchet.encrypt(s, k, binding)
            slot = {"h": h, "k": c}
            if s2["init"]:
                n12 = os.urandom(12)
                slot["i"] = n12 + chacha.seal(ikey, n12, encode(s2["init"]), tag)
            self._replace(iid, wid, s, s2)
            (ours if iid == me else theirs).append(slot)
        common = {"type": SEALED, "suite": SUITE, "tag": tag, "from": self.repo.keys["wid"],
                  "body": chacha.seal(k, bytes(12), _pad(encode(inner)), binding), "nonce": nonce}
        return common, theirs, ours

    @staticmethod
    def _record(common: dict, slots: list) -> dict:
        slots = list(slots)
        random.SystemRandom().shuffle(slots)
        return {**common, "seal": {"ratchet": slots}}

    def _seal(self, members: list[bytes], tag: bytes, secret: bytes, inner: dict) -> bytes:
        common, theirs, ours = self._build(members, tag, secret, inner)
        return self.repo.create(self._record(common, theirs + ours))

    def send(self, peer: bytes, inner: dict) -> bytes:
        """Send `inner` (a record: a map with a text "type") to `peer`; returns
        the message's entity id. The other devices of ours get it too."""
        if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
            raise DMError("a message is a record (a map with a 'type')")
        if peer == self.repo.iid:
            raise DMError("that's you")
        now = self.repo.clock()
        secret, _ = self._pair(peer)
        eid = self._seal([peer], self.tag(peer, epoch(now)), secret, inner)
        self._remember(eid, peer, self.repo.iid, self.repo.keys["wid"], now, inner)
        self.save()
        return eid

    # --- receiving --------------------------------------------------------------------

    def _remember(self, eid, conv, sender, wid, at, inner, **extra):
        h = self.st["history"]
        if any(x["id"] == eid for x in h):
            return False
        h.append({"id": eid, "conv": conv, "from": sender, "wid": wid, "at": at, "inner": inner, **extra})
        self.st["seen"][eid.hex()] = 1
        return True

    def _open_slots(self, owner: bytes, rec: dict, ikey: bytes) -> bytes | None:
        """K, if one of the slots is ours; None otherwise (or retry later)."""
        st, me_wid, now = self.st, self.repo.keys["wid"], self.repo.clock()
        sender = rec.get("from")
        if not isinstance(sender, bytes):
            return None
        binding = _aad(owner, rec["nonce"], rec["tag"])
        sk = _key(owner, sender)
        slots = rec.get("seal", {}).get("ratchet") or []
        for slot in slots[:MAX_SLOTS]:
            if not isinstance(slot, dict):
                continue
            cands = list(st["sessions"].get(sk, []))
            if "i" in slot:
                try:
                    init = decode(chacha.open(ikey, slot["i"][:12], slot["i"][12:], rec["tag"]))
                except (CryptoError, ValueError, TypeError):
                    continue
                if not (isinstance(init, dict) and init.get("to") == me_wid and init.get("from") == sender):
                    continue
                known = [s for s in cands if s["id"] == init.get("ek")]
                if known:
                    cands = known
                else:
                    dk = self.devkeys(owner).get(sender)
                    spk = next((x for x in st["spk"] if x[0] == init.get("spk")), None)
                    pq = next((x for x in st["pq"] if x[0] == init.get("pqspk")), None)
                    if dk is None or dk["ik"] != init.get("ik") or spk is None or pq is None:
                        continue
                    try:
                        cands = [ratchet.respond(st["ik"], spk[1], pq[1], init, me_wid)]
                    except ratchet.RatchetError:
                        continue
            for s in cands:
                try:
                    r = ratchet.decrypt(s, slot.get("h"), slot.get("k"), binding, now)
                except ratchet.RatchetError:
                    return None
                if r is not None:
                    self._replace(owner, sender, s, r[0])
                    return r[1]
        return None

    def _process(self, e, conv: bytes, ikey: bytes, **extra) -> dict | None:
        rec = e.record
        owner = getattr(e, "owner", None) or owner_of(e.id)
        if owner == self.repo.iid and rec.get("from") == self.repo.keys["wid"]:
            self.st["seen"][e.id.hex()] = 1  # ours (in the history since we sent it)
            return None
        k = self._open_slots(owner, rec, ikey)
        if k is None:
            self._maybe_reset(e, owner, rec.get("from"), conv)
            self.st["seen"][e.id.hex()] = 1
            return None
        try:
            inner = decode(_unpad(chacha.open(k, bytes(12), rec["body"], _aad(owner, rec["nonce"], rec["tag"]))))
        except (CryptoError, ValueError, TypeError):
            self.st["seen"][e.id.hex()] = 1
            return None
        if not (isinstance(inner, dict) and isinstance(inner.get("type"), str)):
            self.st["seen"][e.id.hex()] = 1
            return None
        if inner["type"] == GROUP and isinstance(conv, bytes):
            self._absorb_group(inner, owner)
        if self._remember(e.id, conv, owner, rec["from"], e.created, inner, **extra):
            return self.st["history"][-1]
        return None

    def _maybe_reset(self, e, owner: bytes, sender, conv):
        """A message under our pair's tag with no slot we can open: the sender
        doesn't know this device yet, or one of us lost the session. If the
        message is newer than our device keys, start a fresh session to that
        device with a reset (at most once a day per device)."""
        st, now = self.st, self.repo.clock()
        if not isinstance(sender, bytes) or st.get("since") is None or e.created <= st["since"]:
            return
        sk = _key(owner, sender)
        if now - st["resets"].get(sk, 0) < RESET_EVERY_MS:
            return
        dk = self.devkeys(owner).get(sender)
        if dk is None or isinstance(conv, str):
            return
        st["resets"][sk] = now
        s = ratchet.initiate(st["ik"], self.repo.keys["wid"], sender, dk)
        self.st["sessions"].setdefault(sk, []).insert(0, s)
        peer = conv
        if peer == self.repo.iid:
            return
        eid = self._seal([peer], self.tag(peer, epoch(now)), self._pair(peer)[0], {"type": RESET})
        self._remember(eid, peer, self.repo.iid, self.repo.keys["wid"], now, {"type": RESET})

    def receive(self, peers) -> list[dict]:
        """Read new messages from `peers` (and our other devices' messages to
        them); returns the new history items."""
        self.ensure_devkeys()
        st, store, me, new = self.st, self.repo.store, self.repo.iid, []
        for peer in peers:
            if peer == me:
                continue
            try:
                secret, _ = self._pair(peer)
            except DMError:
                continue
            for tag in self.tags(peer):
                ikey = self._init_key(secret, tag)
                for owner in (peer, me):
                    for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
                        e = store.entity(entity_of_key(k))
                        if not (e and e.live and e.type == SEALED) or e.id.hex() in st["seen"]:
                            continue
                        item = self._process(e, peer, ikey)
                        if item:
                            new.append(item)
        new += self._receive_groups()
        self.save()
        return new

    def conversation(self, conv) -> list[dict]:
        """History of one conversation (a peer's identity, or a group id),
        oldest first, with notices of devices the peer added."""
        items = [x for x in self.st["history"] if x["conv"] == conv]
        out = sorted(items, key=lambda x: (x["at"], x["id"]))
        if isinstance(conv, bytes) and out:
            auth = self.authority(conv)
            first = out[0]["at"]
            for wid, g in (auth.writers.items() if auth else ()):
                if g.get("at", 0) > first:
                    out.append({"id": wid, "conv": conv, "from": conv, "wid": wid, "at": g["at"],
                                "inner": {"type": "coulomb.dm-device@1", "label": g.get("label", "")}})
            out.sort(key=lambda x: (x["at"], x["id"]))
        return out

    def conversations(self) -> list[tuple[object, int]]:
        """[(peer or group id, latest at)], newest first."""
        latest = {}
        for x in self.st["history"]:
            if x["inner"]["type"] in (RESET, GROUP):
                continue
            latest[x["conv"]] = max(latest.get(x["conv"], 0), x["at"])
        return sorted(latest.items(), key=lambda kv: -kv[1])

    # --- groups (pairwise slots; tags from the group secret) ---------------------------

    def create_group(self, members: list[bytes], name: str = "") -> str:
        """A group with `members` (identities, besides us). Its state goes to
        each member over the pairwise sessions; messages then go under the
        group's tag, one slot per member device."""
        members = sorted({m for m in members if m != self.repo.iid})
        if not members or len(members) > MAX_SLOTS:
            raise DMError("a group has 1 to 32 other members")
        gid = os.urandom(16).hex()
        g = {"id": gid, "name": name, "secret": os.urandom(32), "members": sorted([self.repo.iid, *members]),
             "v": 1, "at": self.repo.clock()}
        self.st["groups"][gid] = g
        self._announce(g, members)
        self.save()
        return gid

    def _announce(self, g: dict, to: list[bytes]):
        for m in to:
            self.send(m, {"type": GROUP, "group": g})

    def remove_member(self, gid: str, member: bytes):
        """Everyone else gets a new group secret (so a new tag): the removed
        member reads nothing sent from now on."""
        g = self.st["groups"][gid]
        g = {**g, "members": [m for m in g["members"] if m != member], "secret": os.urandom(32), "v": g["v"] + 1,
             "at": self.repo.clock()}
        self.st["groups"][gid] = g
        self._announce(g, [m for m in g["members"] if m != self.repo.iid])
        self.save()

    def _absorb_group(self, inner: dict, sender: bytes):
        g = inner.get("group")
        if not (isinstance(g, dict) and isinstance(g.get("id"), str) and isinstance(g.get("secret"), bytes)
                and isinstance(g.get("members"), list) and self.repo.iid in g["members"] and sender in g["members"]
                and isinstance(g.get("v"), int) and isinstance(g.get("at"), int)):
            return
        cur = self.st["groups"].get(g["id"])
        # any current member may change the group (as in Signal's first groups); a stranger may not
        if cur is None or ((g["v"], g["at"]) > (cur["v"], cur["at"]) and sender in cur["members"]):
            self.st["groups"][g["id"]] = g

    def group_tag(self, g: dict, ep: int) -> bytes:
        return hpke.hkdf(g["secret"], b"coulomb-group-tag/v1" + ep.to_bytes(8, "big"), 16)

    def send_group(self, gid: str, inner: dict) -> bytes:
        g = self.st["groups"].get(gid)
        if g is None or self.repo.iid not in g["members"]:
            raise DMError("no such group")
        now = self.repo.clock()
        inner = {**inner, "group": gid}
        eid = self._seal([m for m in g["members"] if m != self.repo.iid], self.group_tag(g, epoch(now)),
                         g["secret"], inner)
        self._remember(eid, gid, self.repo.iid, self.repo.keys["wid"], now, inner)
        self.save()
        return eid

    def group_selections(self) -> dict[bytes, list[bytes]]:
        """{member: [tags]} a reader subscribes to for its groups."""
        out: dict[bytes, list[bytes]] = {}
        ep = epoch(self.repo.clock())
        for g in self.st["groups"].values():
            if self.repo.iid not in g["members"]:
                continue
            tags = [self.group_tag(g, e) for e in range(ep - WINDOW_WEEKS, ep + 2)]
            for m in g["members"]:
                out.setdefault(m, []).extend(tags)
        return out

    def _receive_groups(self) -> list[dict]:
        st, store, new = self.st, self.repo.store, []
        ep = epoch(self.repo.clock())
        for gid, g in list(st["groups"].items()):
            if self.repo.iid not in g["members"]:
                continue
            for e_ in range(ep - WINDOW_WEEKS, ep + 2):
                tag = self.group_tag(g, e_)
                ikey = self._init_key(g["secret"], tag)
                for owner in g["members"]:
                    for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
                        e = store.entity(entity_of_key(k))
                        if not (e and e.live and e.type == SEALED) or e.id.hex() in st["seen"]:
                            continue
                        item = self._process(e, gid, ikey)
                        if item:
                            new.append(item)
        return new

    # --- history on other devices (opt-in) -----------------------------------------------

    def transfer_history(self, wid: bytes, dbox: bytes) -> bytes | None:
        """(At grant time.) Seal our message history to a new device's delivery
        key, newest first up to a size limit."""
        items, size = [], 0
        for x in reversed(self.st["history"]):
            n = len(encode(x))
            if size + n > TRANSFER_MAX:
                break
            items.append(x)
            size += n
        if not items:
            return None
        nonce = os.urandom(16)
        enc, ct = hpke.seal(dbox, encode(items), info=b"coulomb-dm-transfer/v1" + self.repo.iid + wid + nonce)
        return self.repo.create({"type": TRANSFER, "wid": wid, "enc": enc, "ct": ct, "nonce": nonce})

    def import_transfer(self) -> int:
        """(New device.) Read a history transfer sealed to us, delete it, and
        rotate our delivery key (so the transfer can't be opened again)."""
        repo, wid, got = self.repo, self.repo.keys.get("wid"), 0
        if wid is None:
            return 0
        for k, _ in repo.store.range("time", *prefix_range(time_prefix(TRANSFER)), owner=repo.iid):
            e = repo.store.entity(entity_of_key(k))
            if not (e and e.live and e.record.get("wid") == wid):
                continue
            r = e.record
            try:
                items = decode(hpke.open(repo.keys["dbox"], r["enc"], r["ct"],
                                         info=b"coulomb-dm-transfer/v1" + repo.iid + wid + r["nonce"]))
            except (CryptoError, ValueError, KeyError):
                continue
            for x in items:
                if isinstance(x, dict) and isinstance(x.get("id"), bytes):
                    got += self._remember(x["id"], x["conv"], x["from"], x["wid"], x["at"], x["inner"])
            repo.box_keyring()  # absorb any keyring sealed to the old delivery key first
            repo.delete(e.id)
            repo.keys["dbox"] = hpke.xwing_generate()
            repo._save_keys()
            self.ensure_devkeys(force=True)
        self.save()
        return got

    def backup(self) -> int:
        """Write history not yet backed up to the box (C.B.7: any device of
        ours can read it; that trades away forward secrecy for history)."""
        todo = [x for x in self.st["history"] if x["id"].hex() not in self.st["backed_up"]
                and x["inner"]["type"] not in (RESET,)]
        for i in range(0, len(todo), 100):
            self.repo.box.put({"type": HISTORY, "items": todo[i:i + 100]})
        for x in todo:
            self.st["backed_up"][x["id"].hex()] = 1
        self.save()
        return len(todo)

    def restore(self) -> int:
        """Merge history backed up in the box."""
        got = 0
        for _, r in self.repo.box.items(HISTORY):
            for x in r.get("items") or []:
                if isinstance(x, dict) and isinstance(x.get("id"), bytes):
                    if self._remember(x["id"], x["conv"], x["from"], x["wid"], x["at"], x["inner"]):
                        got += 1
                    self.st["backed_up"][x["id"].hex()] = 1
        self.save()
        return got

