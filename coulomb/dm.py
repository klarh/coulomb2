"""Direct messages, the static tier (design C.B.7): PQXDH and the Double
Ratchet between devices, Sesame-style fan-out to every device of both
identities, delivered as sealed records in the sender's repository under
the pair's weekly tag.

Records:
  * `coulomb.devkeys@1`, one per device, signed by its device key:
      {"wid", "ik", "spk": [id, pub], "pqspk": [id, pub], "kp", "dbox", "at", "sig"}
    The signed prekeys and the MLS key package `kp` (an X-Wing key) rotate
    every 7 days; the device keeps the two before.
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

import hashlib
import os
import random
import time

from . import chacha, hpke, mlkem, mls, pairing, ratchet, suites, x25519
from .box import (
    SEALED,
    SUITE,
    BoxError,
    _aad,
    _pad,
    _unpad,
    open_on_device,
    seal_to_device,
    tag_from_shared,
)
from .codec import decode, encode
from .crypto import CryptoError, SigningKey, verify_struct
from .identity import EVERY_LOCATION, verify_identity
from .ids import entity_of_key, owner_of, prefix_range
from .index import tag_prefix, time_prefix
from .items import scrub
from .sealed_state import SealedState

DEVKEYS = "coulomb.devkeys@1"
RESET = "coulomb.dm-reset@1"
TRANSFER = "coulomb.dm-transfer@1"
HISTORY = "coulomb.dm-history@1"
GAP_ASK = "coulomb.dm-gap-ask@1"  # (in the box) history this device lacks: {"wid", "dbox", "id", "lo", "hi", "next", "done"}
GAP_FILL = "coulomb.dm-gap-fill@1"  # (a record) some of it, sealed to the asking device: {"wid", "ask", "enc", "ct", "nonce"}
GROUP = "coulomb.dm-group@1"  # a group's state, sent to each member over the pairwise sessions
MLS_WELCOME = "coulomb.mls-welcome@1"  # an MLS Welcome, sent over the pairwise sessions
MLS_MEMBERS = "coulomb.mls-members@1"  # (history only) who joined or left a group: {"added", "removed"}
REACT = "coulomb.msg-react@1"  # {"to": ref, "key": emoji, "on": bool}  (design C.V)
EDIT = "coulomb.msg-edit@1"  # {"to": ref, "set": {field: value}}: only from the target's sender
RETRACT = "coulomb.msg-delete@1"  # {"to": ref}: only from the target's sender
RESEND = "coulomb.dm-resend@1"  # {"want": [message ids]}: send these again (they couldn't be opened here)
MLS_REJOIN = "coulomb.mls-rejoin@1"  # {"group", "since"}: this device can't follow the group; re-add it
UNOPENED = "coulomb.dm-unopened@1"  # (history only) a message that couldn't be opened (yet): {"why"}
CIRCLE_INVITE = "coulomb.circle-invite@1"  # {"circle", "name", "loc"}: you were added to my circle
CONTROL = (REACT, EDIT, RETRACT)
NOT_CONTENT = (*CONTROL, CIRCLE_INVITE, RESET, RESEND, MLS_REJOIN, UNOPENED, GROUP, MLS_WELCOME, MLS_MEMBERS, "coulomb.dm-device@1")
NOT_RESENT = (RESET, RESEND, MLS_REJOIN, UNOPENED, MLS_WELCOME, MLS_MEMBERS)  # (history items never sent again)
REACTION_MAX = 32  # characters in a reaction key
WEEK_MS = 7 * 86400 * 1000
PREKEY_MS = WEEK_MS
KEEP_PREKEYS = 3  # the current signed prekey and the two before it
MAX_SLOTS = 32
SESSIONS_PER_DEVICE = 3
RESET_EVERY_MS = 86400 * 1000
RETRY_MS = 10 * 60 * 1000  # how long a message waits for an unreachable inbox before it's published
RETRY_EVERY_MS = 30 * 1000  # tries of a waiting message (at syncs) at most this often
WAITING = "waiting for their inbox"
WINDOW_WEEKS = 4  # how far back a device looks for messages it hasn't read (at least; see `_weeks`)
MAX_LOOKBACK_WEEKS = 26  # ... and at most, after a long time away
RESEND_MAX = 100  # messages sent again for one request
UNOPENED_MAX = 500  # placeholders tracked for resend requests
REJOIN_EVERY_MS = 6 * 3600 * 1000  # how often a stuck device asks to be re-added
REJOIN_GRACE_MS = 10 * 60 * 1000  # how long other members wait before re-adding a device themselves
SYNCED_GRAIN_MS = 3600 * 1000  # `synced_at` moves on only this often (it's read in weeks)
AWAY_MS = 7 * 86400 * 1000  # away longer than this: some live-only messages may be gone (a relay keeps 7 days)
GROUP_GRACE_MS = 86400 * 1000  # how long other members wait before doing a group's upkeep themselves
TRANSFER_MAX = 200 * 1024
REFUSED_WAIT_MS = 10 * 60 * 1000  # (one of our own services takes no new identities: not asked again for this long)
POLL_ANYWAY_MS = 10 * 60 * 1000  # (a device woken for each inbox item, `woken_inbox`: asks its own services this often anyway)
GAP_CHUNKS = 4  # (fills, of up to TRANSFER_MAX each, one device sends for one ask: the rest at the next)
GAP_MARGIN_MS = 3600 * 1000  # (an away device asks from a little before it went)


class DMError(ValueError):
    pass


class _Item:
    """An inbox item's record, shaped like a stored entity for `_process`."""

    def __init__(self, id_: bytes, owner: bytes, created: int, record: dict):
        self.id, self.owner, self.created, self.record = id_, owner, created, record


def message_id(sender: bytes, nonce: bytes) -> bytes:
    """The id of a message delivered by an inbox (it has no entity id)."""
    return hpke.hkdf(sender + nonce, b"coulomb-message-id/v1", 32)


FIXED = ("type", "group", "reply")  # fields an edit can't change
APP = "dm"  # the app of messaging's private items (`coulomb.items`)
SHOWN, CONTROL_ROW, SILENT = 0, 1, 2  # `item_kind`


def _conv_key(conv) -> str:
    """A conversation as a key of the sealed state (a peer's identity, or "g:" and a group id)."""
    return conv.hex() if isinstance(conv, bytes) else "g:" + conv


def item_kind(x: dict) -> int:
    """What a history item is: SHOWN in its conversation, a CONTROL aimed at
    a message there (a reaction, an edit, a deletion), or SILENT (kept only)."""
    t = x["inner"]["type"]
    if t in CONTROL:
        return CONTROL_ROW if isinstance(x["inner"].get("to"), bytes) else SILENT
    return SILENT if t in (GROUP, MLS_WELCOME, RESEND, MLS_REJOIN, CIRCLE_INVITE) else SHOWN


def _kept(x: dict) -> dict:
    """What a history item carries beyond its base fields, through a backup or transfer."""
    return {k: x[k] for k in ("ref", "deleted", "via", "nonce") if k in x}


def epoch(at_ms: int) -> int:
    return at_ms // WEEK_MS


def _key(iid: bytes, wid: bytes) -> str:
    return (iid + wid).hex()


class Messenger:
    """A repo's messaging: `send`, `receive`, `conversation`."""

    def __init__(self, repo, net=None):
        self.repo = repo
        self.net = net  # posts to live services (coulomb.services.HttpNet by default)
        self._st: dict | None = None
        self._state = SealedState(repo, "dm", lambda: {"ik": x25519.generate(), "spk": [], "pq": [], "devkeys": None,
                                                        "since": None, "sessions": {}, "resets": {}, "groups": {}})
        self._last_kept: dict | None = None  # (the item `_remember` kept last)
        self._shared: dict[tuple[bytes, bytes], bytes] = {}  # (pair secrets: (our tag key, their pub) -> secret)
        self._auths: dict[bytes, tuple] = {}
        self._extra: dict[bytes, tuple] = {}  # strangers: (authority, {wid: devkeys}) carried in inbox items
        self.problems: list[str] = []  # what the last `sync` couldn't do
        # Set by a host whose push service wakes this device for each new item in its
        # inbox and each note from its other devices (`woken` then): routine syncs ask the
        # inbox, the notes and the prekey count only when woken, or every POLL_ANYWAY_MS.
        self.woken_inbox = False
        self._woke_at, self._asked = 0.0, {}
        self._refused: dict[str, tuple[float, str]] = {}  # (service url -> (when, why) it refused to take us)

    def woken(self):
        """A wake-up came for this device (`woken_inbox`): the next routine sync asks its services."""
        self._woke_at = time.monotonic()

    def due(self, what: str) -> bool:
        """Whether a routine sync asks our own services for `what` ("inbox", "notes",
        "prekeys") now: always, unless this device is woken for each new item
        (`woken_inbox`); then once after each wake-up, and every POLL_ANYWAY_MS
        regardless. Counts as asked."""
        now, last = time.monotonic(), self._asked.get(what)
        if self.woken_inbox and last is not None and self._woke_at < last and now - last < POLL_ANYWAY_MS / 1000:
            return False
        self._asked[what] = now
        return True

    # --- device-local state -----------------------------------------------------------

    def forget_private(self):
        """(The private tier locked.) State and history leave memory."""
        self._st, self._last_kept = None, None
        self._state.forget()

    @property
    def st(self) -> dict:
        if self._st is None:
            self._st = self._state.load()
            self._st.setdefault("groups", {})
            if "hk" not in self._st:
                self._st["hk"] = os.urandom(32)  # (keyed hashes: the history's before `items`, and search's)
            if "history" in self._st:
                self._migrate()
        return self._st

    @property
    def items(self):
        """The history: this device's private items of app "dm" (`coulomb.items`),
        each with "conv" (its thread). What they mean is chat's (`chat.history`)."""
        return self.repo.items

    def _add(self, x: dict, backed: bool = False) -> bool:
        return self.items.add(x, APP, x["conv"], backed=backed)

    def _migrate(self):
        """(State from before `dmlog`.) Move the history and its sets out of the sealed state."""
        st, log = self._st, self.items
        backed = st.pop("backed_up", {}) or {}
        for x in st.pop("history", []):
            self._add(x, backed=x["id"].hex() in backed)
        for k in st.pop("seen", {}) or {}:
            log.mark("seen", bytes.fromhex(k))
        for k in st.pop("refs", {}) or {}:
            log.mark("refs", bytes.fromhex(k))
        for k, who in (st.pop("retracted", {}) or {}).items():
            log.mark("retracted", bytes.fromhex(k), log.h(who))
        self.save()

    def _seen(self, eid: bytes) -> bool:
        return self.items.marked("seen", eid)

    def _see(self, eid: bytes):
        self.items.mark("seen", eid)

    def save(self):
        self._state.save(self.st)  # (not on a device without the box: C.K.2)

    # --- device keys ------------------------------------------------------------------

    def ensure_devkeys(self, force: bool = False) -> bytes | None:
        """Publish (or refresh) this device's `devkeys`: on first use, when
        the signed prekeys are a week old, and when the delivery key changed.
        Returns the record's entity id (None on a device not granted yet)."""
        repo = self.repo
        wid = repo.keys.get("wid")
        if wid is None or repo.revoked or not repo.box_trusted():
            return None  # (not granted, or not trusted with the box: no messaging keys, C.K.2)
        st = self.st
        now = repo.clock()
        dbox = hpke.xwing_public(repo.keys["dbox"])
        stale = not st["spk"] or now - st["spk"][0][2] >= PREKEY_MS
        if not (force or stale or st["devkeys"] is None or st.get("dbox") != dbox
                or st.get("wid") != wid or not st.get("kp")):
            e = repo.store.entity(st["devkeys"])
            if e is not None and e.live:
                return st["devkeys"]
        if stale or st.get("wid") != wid:
            st["spk"].insert(0, [os.urandom(8), x25519.generate(), now])
            st["pq"].insert(0, [os.urandom(8), mlkem.generate(), now])
            del st["spk"][KEEP_PREKEYS:], st["pq"][KEEP_PREKEYS:]
        if stale or st.get("wid") != wid or not st.get("kp"):
            st.setdefault("kp", []).insert(0, [hpke.xwing_generate(), now])
            del st["kp"][KEEP_PREKEYS:]
        rec = {"type": DEVKEYS, "wid": wid, "ik": x25519.public(st["ik"]),
               "spk": [st["spk"][0][0], x25519.public(st["spk"][0][1])],
               "pqspk": [st["pq"][0][0], mlkem.public(st["pq"][0][1])], "kp": hpke.xwing_public(st["kp"][0][0]),
               "dbox": dbox, "at": now, "suites": suites.mine(),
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
            return self._extra[iid][0] if iid in self._extra else None
        cached = self._auths.get(iid)
        if cached is None or cached[0] != seen:
            env = self.repo.store.envelope(iid)
            if env is None:  # (seen without keeping its file: a point lookup, `sync.lookup`)
                return self._extra[iid][0] if iid in self._extra else None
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
        if self.repo.store.last_seen(iid) is None and iid in self._extra:
            return dict(self._extra[iid][1])
        for k, _ in self.repo.store.range("time", *prefix_range(time_prefix(DEVKEYS)), owner=iid):
            e = self.repo.store.entity(entity_of_key(k))
            if not (e and e.live and e.type == DEVKEYS):
                continue
            r = e.record
            g = auth.writers.get(r.get("wid"))
            if not (g and g.get("end") is None and g.get("device") and g.get("box", True) is not False):
                continue  # (a device not trusted with the box gets no messages, C.K.2)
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
        shared = self.pair_secret(ring[mine["n"]][1], theirs["tag"])
        ns = (mine["n"], theirs["n"]) if me < peer else (theirs["n"], mine["n"])
        return shared, ns

    def pair_secret(self, sk: bytes, their_pub: bytes) -> bytes:
        """X25519 of one of our box keys and one of theirs, remembered (in memory only:
        every sync looks under each contact's tags)."""
        key = (sk, their_pub)
        got = self._shared.get(key)
        if got is None:
            if len(self._shared) > 4096:
                self._shared.clear()
            got = self._shared[key] = x25519.shared(sk, their_pub)
        return got

    def tag(self, peer: bytes, ep: int) -> bytes:
        shared, ns = self._pair(peer)
        return tag_from_shared(shared, ns, ep)

    def _tag_keys(self, iid: bytes, now: int) -> list[tuple[int, bytes]]:
        """(n, tag pub) of `iid`'s box keys whose pair tags readers still look
        under: the current one, the authority's "prev", and ones we saw
        before that stopped being current less than the window ago."""
        auth = self.authority(iid)
        box = auth.box if auth else None
        if box is None:
            return []
        known = self.st.setdefault("boxes", {}).setdefault(iid.hex(), {})
        for n, t in [[box["n"], box["tag"]], *([box["prev"]] if "prev" in box else [])]:
            known.setdefault(str(n), [t, None])
        for n, v in list(known.items()):
            if int(n) != box["n"] and v[1] is None:
                v[1] = now  # replaced: noticed now
            if v[1] is not None and now - v[1] > (self._weeks() + 1) * WEEK_MS and int(n) != box.get("prev", [0])[0]:
                del known[n]
        return sorted(((int(n), v[0]) for n, v in known.items()), reverse=True)

    def _tag_secrets(self, peer: bytes, now: int | None = None) -> list[tuple[bytes, bytes]]:
        """(tag, pair secret) for every tag a reader looks at: the last few
        weeks and the next, for each pair of box keys (ours and theirs) still
        in use, so a rotation on either side doesn't hide unread messages."""
        now = self.repo.clock() if now is None else now
        ep, ring, out = epoch(now), self.repo.box_keyring(), []
        theirs = self._tag_keys(peer, now)
        for mn, _ in self._tag_keys(self.repo.iid, now):
            if mn not in ring:
                continue
            for tn, tpub in theirs:
                shared = self.pair_secret(ring[mn][1], tpub)
                ns = (mn, tn) if self.repo.iid < peer else (tn, mn)
                out += [(tag_from_shared(shared, ns, e), shared) for e in range(ep - self._weeks(), ep + 2)]
        return out

    def tags(self, peer: bytes, now: int | None = None) -> list[bytes]:
        """The pair's tags a reader looks at (see `_tag_secrets`)."""
        if peer == self.repo.iid:
            return []
        return [t for t, _ in self._tag_secrets(peer, now)]

    def _init_key(self, secret: bytes, tag: bytes) -> bytes:
        return hpke.hkdf(secret, b"coulomb-init/v1" + tag, 32)

    # --- sending ----------------------------------------------------------------------

    def _signer(self) -> tuple:
        return SigningKey(self.repo.keys["publisher"]), self.repo.iid, self.repo.keys["wid"], self.repo.clock()

    def _net(self):
        if self.net is None:
            from .services import HttpNet

            self.net = HttpNet()
        return self.net

    def _own(self, svc: dict, op: str, args: dict | None = None):
        """A signed call to one of our own services (inbox, prekeys). A
        service serving many identities may not know us yet: then we enroll
        (it checks that our authority lists it) and try again."""
        from .services import ServiceError, call

        refused = self._refused.get(svc["url"])
        if refused is not None and time.monotonic() - refused[0] < REFUSED_WAIT_MS / 1000:
            raise ServiceError(refused[1])  # (asking again every sync only repeats the refusal)
        try:
            return call(self._net(), svc, op, args or {}, self._signer())
        except ServiceError as e:
            if "not enrolled" not in str(e):
                raise
        try:
            call(self._net(), svc, "enroll", {"locations": list(self.repo.authority.locations)}, self._signer())
        except ServiceError as e:
            if "doesn't take new identities" in str(e):  # (its operator's choice; other refusals can be
                self._refused[svc["url"]] = (time.monotonic(), str(e))  # a moment early: not yet published)
            raise
        self._refused.pop(svc["url"], None)
        return call(self._net(), svc, op, args or {}, self._signer())

    def _claim(self, iid: bytes, wid: bytes) -> list | None:
        """A one-time prekey pair for that device from its identity's prekey
        service, checked against its device key; None if there's no service,
        it's out, or unreachable (then the signed prekeys do: C.B.9)."""
        from .services import ServiceError, call
        from .transport import FetchError

        auth = self.authority(iid)
        svc = auth.service("prekeys") if auth else None
        if svc is None:
            return None
        try:
            k = call(self._net(), svc, "claim", {"iid": iid, "wid": wid})
        except (ServiceError, FetchError, OSError, ValueError):
            return None
        dev = (auth.writers.get(wid) or {}).get("device")
        if not (isinstance(k, dict) and k.get("wid") == wid and dev and verify_struct(dev, "onetime-prekey", k)):
            return None
        return [k["id"], k["opk"], k["pqopk"]]

    def _session_for(self, iid: bytes, wid: bytes, dk: dict) -> dict:
        lst = self.st["sessions"].setdefault(_key(iid, wid), [])
        for s in lst:
            if ratchet.can_send(s):
                return s
        bundle = dict(dk)
        otk = self._claim(iid, wid)
        if otk:
            bundle["otk"] = otk
        s = ratchet.initiate(self.st["ik"], self.repo.keys["wid"], wid, bundle)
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

    def _suite(self, devkeys: list[dict]) -> int:
        """The suite for a conversation among these devices (and us): the
        newest all of them can use (coulomb.suites); this code seals suite 1."""
        try:
            n = suites.choose([suites.listed(dk) for dk in devkeys])
        except suites.UnsupportedSuite as e:
            raise DMError(str(e)) from None
        if n != SUITE:  # (unreachable until a second suite: its sealing goes here)
            raise DMError(f"encryption suite {n} can't be sealed by this code")
        return n

    def _build(self, members: list[bytes], tag: bytes, secret: bytes, inner: dict,
               nonce: bytes | None = None) -> tuple[dict, list, list]:
        """(the record's common fields, [slots for members' devices], [slots
        for our own other devices]). A given `nonce` keeps a message's ref
        across tries (the content key is fresh each time)."""
        me = self.repo.iid
        k, nonce = os.urandom(32), nonce or os.urandom(16)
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
        common = {"type": SEALED, "suite": self._suite([dk for _, _, dk in self._targets(members)]),
                  "tag": tag, "from": self.repo.keys["wid"],
                  "body": chacha.seal(k, bytes(12), _pad(encode(inner)), binding), "nonce": nonce}
        return common, theirs, ours

    @staticmethod
    def _record(common: dict, slots: list) -> dict:
        slots = list(slots)
        random.SystemRandom().shuffle(slots)
        return {**common, "seal": {"ratchet": slots}}

    def _seal(self, members: list[bytes], tag: bytes, secret: bytes, inner: dict,
              nonce: bytes | None = None) -> tuple[bytes, bytes]:
        """Publish a message; (its entity id, its ref)."""
        common, theirs, ours = self._build(members, tag, secret, inner, nonce)
        return self.repo.create(self._record(common, theirs + ours)), message_id(self.repo.iid, common["nonce"])

    def _envelope(self, to: bytes, about: bytes, rec: dict, at: int) -> bytes:
        """An inbox item: who it's from and the record, sealed to `to`'s box
        key (the inbox sees neither). It carries our identity and device
        keys, so someone who doesn't follow us can still open it."""
        auth = self.authority(to)
        me = self.repo.iid
        env = {"from": me, "wid": self.repo.keys["wid"], "to": about, "at": at, "record": rec,
               "devkeys": self.devkeys(me).get(self.repo.keys["wid"])}
        ident = self.repo.store.envelope(me)
        if len(encode(ident)) < 64 * 1024:
            env["identity"] = ident
        enc, ct = hpke.seal(auth.box["pub"], encode(env), info=b"coulomb-inbox/v1" + to)
        return encode({"n": auth.box["n"], "enc": enc, "ct": ct})

    def delivery(self, peer: bytes) -> str:
        """Per conversation (C.B.9): "live" (an inbox when they have one, else
        published; the default), "required" (their inbox or nothing), "static"."""
        return self.st.setdefault("delivery", {}).get(peer.hex(), "live")

    def set_delivery(self, peer: bytes, mode: str):
        if mode not in ("live", "required", "static"):
            raise DMError("delivery is live, required or static")
        self.st.setdefault("delivery", {})[peer.hex()] = mode
        self.save()

    def _with_token(self, peer: bytes, inner: dict) -> dict:
        """The first message to a contact carries a token for our inbox, so
        theirs isn't treated as a stranger's (C.B.9)."""
        from .services import ServiceError
        from .transport import FetchError

        svc = self.repo.authority.service("inbox")
        out = self.st.setdefault("tokens_out", {})
        if svc is None or peer.hex() in out:
            return inner
        tok = os.urandom(16)
        try:
            self._own(svc, "add_token", {"token": tok})
        except (ServiceError, FetchError, OSError):
            return inner
        out[peer.hex()] = tok
        return {**inner, "_inbox_token": tok}

    def send(self, peer: bytes, inner: dict) -> bytes:
        """Send `inner` (a record: a map with a text "type") to `peer`; returns
        the message id. The other devices of ours get it too. Delivered by
        their inbox if they list one (see `delivery`), else published."""
        if not isinstance(inner, dict) or not isinstance(inner.get("type"), str):
            raise DMError("a message is a record (a map with a 'type')")
        if peer == self.repo.iid:
            raise DMError("that's you")
        return self._deliver(peer, self._with_wake(peer, self._with_token(peer, inner)), inner)

    def _deliver(self, peer: bytes, sent: dict, inner: dict, nonce: bytes | None = None,
                 remember: bool = True) -> bytes:
        """`send`'s delivery: by their inbox if they list one, else published. `remember`:
        False for a message sent again (it's in the history already: a try that fails is
        published instead of waiting)."""
        from .services import ServiceError
        from .transport import FetchError

        now = self.repo.clock()
        secret, _ = self._pair(peer)
        tag = self.tag(peer, epoch(now))
        mode, auth = self.delivery(peer), self.authority(peer)
        inbox = auth.service("inbox") if auth and mode != "static" else None
        if inbox is None and mode == "required":
            raise DMError("they have no inbox, and this conversation requires one")
        nonce = nonce or os.urandom(16)
        if inbox is not None:
            try:
                mid, extra = self._send_live(peer, inbox, tag, secret, sent, now, nonce)
                if remember:
                    self._remember(mid, peer, self.repo.iid, self.repo.keys["wid"], now, inner, via="inbox", ref=mid,
                                   nonce=nonce, **extra)
                self.save()
                return mid
            except (ServiceError, FetchError, OSError) as e:
                if not remember:
                    return self._seal([peer], tag, secret, sent, nonce)[0]
                # Their inbox is listed but out of reach: wait and retry (`retry_outbox`,
                # at each sync). "Live preferred" publishes after RETRY_MS; "live
                # required" keeps waiting. The nonce, and so the ref, stays the same,
                # so a try that got through after all is read once.
                mid = message_id(self.repo.iid, nonce)
                self.st.setdefault("outbox", {})[mid.hex()] = {
                    "peer": peer, "inner": sent, "nonce": nonce, "since": now, "tried": now, "error": str(e)}
                self._remember(mid, peer, self.repo.iid, self.repo.keys["wid"], now, inner, via=WAITING, ref=mid,
                               nonce=nonce)
                self.save()
                return mid
        eid, ref = self._seal([peer], tag, secret, sent, nonce)
        if remember:
            self._remember(eid, peer, self.repo.iid, self.repo.keys["wid"], now, inner, via="published", ref=ref,
                           nonce=nonce)
        self._to_wake([peer])
        self.save()
        return eid

    def _send_live(self, peer, inbox, tag, secret, inner, now, nonce=None) -> tuple[bytes, dict]:
        from .services import call

        me = self.repo.iid
        common, theirs, ours = self._build([peer], tag, secret, inner, nonce)
        mid = message_id(me, common["nonce"])
        tok = self.st.setdefault("tokens_in", {}).get(peer.hex())
        args = {"to": peer, "item": self._envelope(peer, peer, self._record(common, theirs), now)}
        if tok:
            args["token"] = tok
        got = call(self._net(), inbox, "submit", args)
        extra = {"unsend": {"url": inbox["url"], "key": inbox["key"], "to": peer, "id": got["id"],
                            "secret": got["unsend"]}}
        if ours:  # our own copy: our inbox if we have one, else published under the pair's tag
            mine = self.repo.authority.service("inbox")
            own = self._record(common, ours)
            if mine is None or not self._submit_own(mine, peer, own, now):
                self.repo.create(own)
        return mid, extra

    def _submit_own(self, inbox: dict, peer: bytes, own: dict, now: int) -> bool:
        from .services import ServiceError
        from .transport import FetchError

        try:
            self._own(inbox, "submit", {"to": self.repo.iid, "item": self._envelope(self.repo.iid, peer, own, now)})
        except (ServiceError, FetchError, OSError):
            return False  # then it's published, under the pair's tag
        return True

    def retry_outbox(self, force: bool = False) -> dict:
        """Try again the messages waiting for an unreachable inbox (each at
        most every RETRY_EVERY_MS unless `force`). Past RETRY_MS, a "live
        preferred" message is published instead (marked so); "live required"
        ones keep waiting. Returns {"sent", "published", "waiting"}."""
        from .services import ServiceError
        from .transport import FetchError

        box, out = self.st.get("outbox") or {}, {"sent": 0, "published": 0, "waiting": 0}
        now, changed = self.repo.clock(), False
        for h, w in list(box.items()):
            x = self.items.get(bytes.fromhex(h))
            if x is None:  # (deleted meanwhile)
                del box[h]
                changed = True
                continue
            peer = w["peer"]
            mode, auth = self.delivery(peer), self.authority(peer)
            inbox = auth.service("inbox") if auth and mode != "static" else None
            if inbox is not None and (force or now - w["tried"] >= RETRY_EVERY_MS):
                w["tried"], changed = now, True
                secret, _ = self._pair(peer)
                try:
                    _, extra = self._send_live(peer, inbox, self.tag(peer, epoch(now)), secret, w["inner"], now,
                                               w["nonce"])
                except (ServiceError, FetchError, OSError) as e:
                    w["error"] = str(e)
                else:
                    x.update(via="inbox", **extra)
                    self.items.update(x)
                    del box[h]
                    out["sent"] += 1
                    continue
            if inbox is None or (mode != "required" and now - w["since"] >= RETRY_MS):
                secret, _ = self._pair(peer)
                eid, _ = self._seal([peer], self.tag(peer, epoch(now)), secret, w["inner"], w["nonce"])
                self._see(eid)
                x["via"] = "published (their inbox was unreachable)" if inbox is not None else "published"
                self.items.update(x)
                del box[h]
                self._to_wake([peer])
                out["published"] += 1
                changed = True
            else:
                out["waiting"] += 1
        if changed:
            self.save()
        return out

    def waiting(self) -> list[dict]:
        """[{"id", "to", "since", "error"}]: messages waiting for an inbox."""
        return [{"id": bytes.fromhex(h), "to": w["peer"], "since": w["since"], "error": w.get("error", "")}
                for h, w in (self.st.get("outbox") or {}).items()]

    def unsend(self, mid: bytes) -> bool:
        """Ask their inbox to delete a message no device of theirs fetched yet.
        (A published message can only be deleted: copies may exist.) A
        message still waiting for their inbox is just dropped."""
        from .services import ServiceError, call
        from .transport import FetchError

        if mid.hex() in (self.st.get("outbox") or {}):
            del self.st["outbox"][mid.hex()]
            self.items.remove(mid)
            self.save()
            return True
        x = self.items.get(mid)
        u = x and x.get("unsend")
        if not u:
            return False
        try:
            ok = call(self._net(), {"url": u["url"], "key": u["key"]}, "unsend",
                      {"to": u.get("to"), "id": u["id"], "secret": u["secret"]})["deleted"]
        except (ServiceError, FetchError, OSError):
            return False
        if ok:
            self.items.remove(mid)
        return ok

    def replenish_prekeys(self, low: int = 10, batch: int = 20) -> int:
        """Keep our prekey service stocked with one-time prekey pairs (each
        signed by this device's key); returns how many it holds."""
        from .services import ServiceError
        from .transport import FetchError

        svc = self.repo.authority.service("prekeys")
        if svc is None or self.ensure_devkeys() is None:
            return 0
        dev = SigningKey(self.repo.keys["publisher"])
        try:
            have = self._own(svc, "count")
            if have >= low:
                return have
            keys, otk = [], self.st.setdefault("otk", {})
            for _ in range(batch):
                kid, sk, seed = os.urandom(8), x25519.generate(), mlkem.generate()
                otk[kid.hex()] = [sk, seed]
                keys.append(dev.sign_struct("onetime-prekey", {"wid": self.repo.keys["wid"], "id": kid,
                                                               "opk": x25519.public(sk),
                                                               "pqopk": mlkem.public(seed)}))
            self.save()
            return self._own(svc, "upload", {"keys": keys})
        except (ServiceError, FetchError, OSError):
            return 0

    # --- receiving --------------------------------------------------------------------

    def _remember(self, eid, conv, sender, wid, at, inner, **extra):
        """Add a message to the history (once: by id, and by ref, since the
        same message can reach a device by two paths, e.g. a backup). A
        deletion by its sender scrubs the target, whichever arrives first."""
        log = self.items
        ref = extra.get("ref")
        if self.st.get("unopened", {}).pop(eid.hex(), None) is not None or \
                (inner["type"] != UNOPENED and (old := log.get(eid)) is not None and old["inner"]["type"] == UNOPENED):
            log.remove(eid)  # (it was shown as not opened: now it is)
        if (ref is not None and log.marked("refs", ref)) or log.get(eid) is not None:
            self._see(eid)
            return False
        x = {"id": eid, "conv": conv, "from": sender, "wid": wid, "at": at, "inner": inner, **extra}
        to = inner.get("to")
        who = log.h(sender) if sender else None
        if inner["type"] != RETRACT and who is not None and (
                (ref is not None and log.mark_value("retracted", ref) == who)
                or (inner["type"] == EDIT and isinstance(to, bytes) and log.mark_value("retracted", to) == who)):
            scrub(x, at)  # (its deletion came first)
        self._add(x)
        self._last_kept = x
        self._see(eid)
        if ref is not None:
            log.mark("refs", ref)
        if inner["type"] == RETRACT and isinstance(to, bytes) and who is not None:
            log.mark("retracted", to, who)
            for y in log.from_sender(sender, to):
                if y.get("ref") == to or (y["inner"]["type"] == EDIT and y["inner"].get("to") == to):
                    scrub(y, at)
                    log.update(y)
        return True

    # --- wake-ups (design C.L.1, layer 1) ---------------------------------------------------
    #
    # Optional: without a push service, devices poll. With one (the reader's
    # choice, like a witness: device-local, never in the authority), this
    # device gets a wake token and hands it out: to our inbox and our
    # groups' sequencers (they wake us at each delivery or post), and to the
    # people we message, inside messages ("_wake"), so after publishing to
    # us they can wake us. A wake-up only makes a device sync sooner.

    def set_push(self, svc: dict | None):
        """This device's push service ({"url", "key"}), or None for none."""
        old = (self.st.get("push") or {}).get("token")
        if svc is None:
            self.st.pop("push", None)
        else:
            self.st["push"] = {"url": svc["url"], "key": svc["key"], "mailbox": os.urandom(16), "token": None,
                               "watched": {}, **({"replaced": old} if old else {})}
        self.st["wake_out"] = {}  # everyone gets the new token with our next message
        self.save()

    def set_channel(self, channel: dict | None):
        """Be woken through a platform instead of the mailbox: {"kind":
        "webpush", "endpoint"}, {"kind": "apns", "token"[, "sandbox"]} or
        {"kind": "fcm", "token"} (platform_push); None: the mailbox again.
        Registered now (raising if the push service won't), then handed to
        the inbox, the sequencers and contacts as the new wake token."""
        from .services import call

        p = self.st.get("push")
        if p is None:
            raise ValueError("no push service")
        token = call(self._net(), p, "register", {"channel": channel or {"kind": "mailbox", "id": p["mailbox"]}})
        if p.get("token") is not None and p["token"] != token:
            p["replaced"] = p["token"]  # (dropped where we watch, as the new one is registered)
        p["channel"], p["token"], p["watched"] = channel, token, {}
        self.st["wake_out"] = {}
        self.save()

    def push_info(self) -> dict | None:
        """{"url", "key", "mailbox"}: where this device waits for wake-ups."""
        p = self.st.get("push")
        return {"url": p["url"], "key": p["key"], "mailbox": p["mailbox"]} if p else None

    def wake_ref(self) -> dict | None:
        """Our wake token as others use it ({"url", "key", "token"}),
        registering the first time; None without a push service."""
        from .services import call

        p = self.st.get("push")
        if p is None:
            return None
        if p["token"] is None:
            p["token"] = call(self._net(), p, "register",
                              {"channel": p.get("channel") or {"kind": "mailbox", "id": p["mailbox"]}})
            self.save()
        return {"url": p["url"], "key": p["key"], "token": p["token"]}

    def wait(self, timeout_ms: int = 25_000) -> bool:
        """Long-poll our mailbox: True once something woke us."""
        from .services import call

        p = self.st.get("push")
        return bool(p) and bool(call(self._net(), p, "wait", {"id": p["mailbox"], "timeout": timeout_ms}))

    def watch(self) -> int:
        """Register our wake token with our inbox and with each group's
        sequencer (again after a day, so it never lapses); returns how many."""
        ref = self.wake_ref()
        if ref is None:
            return 0
        now, watched, n = self.repo.clock(), self.st["push"]["watched"], 0
        inbox = self.repo.authority.service("inbox")
        if inbox is not None and now - watched.get("inbox", 0) > RESET_EVERY_MS:
            self._own(inbox, "watch", self._watching(ref))
            watched["inbox"], n = now, n + 1
        for gid, g in self._groups().items():
            if g["state"].get("removed") or now - watched.get(gid, 0) <= RESET_EVERY_MS:
                continue
            self._seq_call(g, "watch", {"group": g["state"]["gid"], **self._watching(ref)})
            watched[gid], n = now, n + 1
        if n:  # (nothing registered: nothing changed)
            self.save()
        return n

    def _watching(self, ref: dict) -> dict:
        old = self.st["push"].get("replaced")
        return {"wake": ref, **({"replaces": old} if old else {})}

    def _with_wake(self, conv, inner: dict) -> dict:
        """Our wake token rides along once per conversation (and again when it changes)."""
        try:
            ref = self.wake_ref()
        except Exception:  # noqa: BLE001 -- the push service is out of reach: the message goes without it
            return inner
        out, k = self.st.setdefault("wake_out", {}), _conv_key(conv)
        if ref is None or out.get(k) == ref["token"]:
            return inner
        out[k] = ref["token"]
        return {**inner, "_wake": ref}

    def _take_wake(self, inner: dict, owner: bytes):
        w = inner.pop("_wake", None)
        if (owner != self.repo.iid and isinstance(w, dict) and set(w) == {"url", "key", "token"}
                and isinstance(w["url"], str) and isinstance(w["key"], bytes) and isinstance(w["token"], bytes)):
            self.st.setdefault("wakes", {})[owner.hex()] = w

    def _to_wake(self, iids):
        """People to wake once what we just wrote is published (`wake_pending`)."""
        pending = self.st.setdefault("to_wake", {})
        for i in iids:
            if i != self.repo.iid and i.hex() in self.st.get("wakes", {}):
                pending[i.hex()] = 1

    def wake_pending(self) -> int:
        """(After a publish.) Wake the people we published messages to;
        returns how many push services took it."""
        from .services import ServiceError, call
        from .transport import FetchError

        pending, woke = self.st.pop("to_wake", {}), 0
        for h in pending:
            w = self.st.get("wakes", {}).get(h)
            try:
                woke += bool(w) and call(self._net(), w, "wake", {"token": w["token"]}) is not None
            except (ServiceError, FetchError, OSError):
                pass  # they'll find it when they poll
        if pending:
            self.save()
        return woke

    # --- replies, reactions, edits, deletions (design C.V) ---------------------------------

    def send_to(self, conv, inner: dict) -> bytes:
        """Send `inner` in a conversation: a peer's identity, or a group id."""
        if isinstance(conv, bytes):
            return self.send(conv, inner)
        if conv in self._groups():
            return self.send_mls(conv, inner)
        return self.send_group(conv, inner)

    def _target(self, conv, ref: bytes, mine: bool = False) -> dict:
        x = self.items.by_ref(ref, conv)
        if x is None or x["inner"]["type"] in NOT_CONTENT:
            raise DMError("no such message in this conversation")
        if mine and x["from"] != self.repo.iid:
            raise DMError("only the sender can change a message")
        if x.get("deleted"):
            raise DMError("that message was deleted")
        return x

    def react(self, conv, ref: bytes, key: str, on: bool = True) -> bytes:
        if not (isinstance(key, str) and 0 < len(key) <= REACTION_MAX):
            raise DMError("a reaction is a short text (an emoji)")
        self._target(conv, ref)
        return self.send_to(conv, {"type": REACT, "to": ref, "key": key, "on": bool(on)})

    def edit(self, conv, ref: bytes, fields: dict) -> bytes:
        self._target(conv, ref, mine=True)
        fields = {k: v for k, v in fields.items() if k not in FIXED}
        if not fields:
            raise DMError("nothing to change")
        return self.send_to(conv, {"type": EDIT, "to": ref, "set": fields})

    def retract(self, conv, ref: bytes) -> bytes:
        """Delete a message of ours for everyone: their devices drop it (they
        can't be forced to; to stop delivery itself, see `unsend`)."""
        self._target(conv, ref, mine=True)
        return self.send_to(conv, {"type": RETRACT, "to": ref})

    def _open_slots(self, owner: bytes, rec: dict, ikey: bytes) -> bytes | None:
        """K, if one of the slots is ours; None otherwise (or retry later)."""
        st, me_wid, now = self.st, self.repo.keys["wid"], self.repo.clock()
        sender = rec.get("from")
        if not isinstance(sender, bytes) or not suites.readable(rec.get("suite")):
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
                    otk = None
                    if "otk" in init and isinstance(init["otk"], bytes):
                        otk = st.setdefault("otk", {}).pop(init["otk"].hex(), None)  # used once, then gone
                        if otk is None:
                            st.setdefault("flags", []).append(
                                {"at": now, "what": "a one-time prekey was used twice: the prekey service "
                                                    "may have handed it out again"})
                    try:
                        cands = [ratchet.respond(st["ik"], spk[1], pq[1], init, me_wid, otk)]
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
            self._see(e.id)  # ours (in the history since we sent it)
            return None
        k = self._open_slots(owner, rec, ikey)
        if k is None:
            if self.st.get("since") is not None and e.created > self.st["since"] and isinstance(rec.get("from"), bytes):
                # sent after this device could read: shown as not opened yet, tried again at every
                # read, and asked for again (a reset to the sender's device carries its id)
                self._unopened(e.id, conv, owner, rec["from"], e.created)
                self._maybe_reset(e, owner, rec["from"], conv)
                return None
            self._see(e.id)  # (from before this device: the transfer or the backup has it, or nothing does)
            return None
        try:
            inner = decode(_unpad(chacha.open(k, bytes(12), rec["body"], _aad(owner, rec["nonce"], rec["tag"]))))
        except (CryptoError, ValueError, TypeError):
            self._see(e.id)
            return None
        if not (isinstance(inner, dict) and isinstance(inner.get("type"), str)):
            self._see(e.id)
            return None
        eid, at = e.id, e.created
        if "resent" in inner:  # sent again, after we couldn't open it: kept as the original
            rs = inner.pop("resent")
            self._see(e.id)
            if not self._resent_ok(rs, owner, rec["nonce"]):
                return None
            eid, at = rs["id"], rs["at"]
        if inner["type"] in (RESET, RESEND):  # (from our own other devices too)
            self._resend_wanted(inner.get("want"), owner, conv, rec["from"])
        if inner["type"] == CIRCLE_INVITE and owner != self.repo.iid:
            self._invited(inner, owner)
        if inner["type"] == MLS_REJOIN and isinstance(conv, bytes):
            self._rejoin_asked(inner, owner, rec["from"])
        if "_inbox_token" in inner:  # their inbox's token for us
            tok = inner.pop("_inbox_token")
            if isinstance(tok, bytes) and owner != self.repo.iid:
                self.st.setdefault("tokens_in", {})[owner.hex()] = tok
        self._take_wake(inner, owner)
        if inner["type"] == GROUP and isinstance(conv, bytes):
            self._absorb_group(inner, owner)
        if inner["type"] == MLS_WELCOME and isinstance(conv, bytes):
            self._absorb_welcome(inner, owner)
            inner = {"type": MLS_WELCOME, "group": inner.get("group"), "name": inner.get("name")}  # no secrets kept
        if self._remember(eid, conv, owner, rec["from"], at, inner, ref=message_id(owner, rec["nonce"]),
                          **extra):
            return self._last_kept
        return None

    def _invited(self, inner: dict, owner: bytes):
        """Someone added us to their circle. Its welcome is in their repository, which we
        only read if we follow them: keep who and where, for the person to accept."""
        cid, loc = inner.get("circle"), inner.get("loc")
        if not (isinstance(cid, str) and len(cid) == 32 and isinstance(loc, str)):
            return
        inv = self.st.setdefault("circle_invites", {})
        inv[cid] = {"from": owner, "name": str(inner.get("name", ""))[:100], "loc": loc, "at": self.repo.clock()}
        for k in sorted(inv, key=lambda k: inv[k]["at"])[:-50]:
            del inv[k]

    # --- messages that couldn't be opened ----------------------------------------------------
    #
    # Nothing is dropped silently. A message this device can't open is kept in the history as
    # a placeholder (UNOPENED), tried again at every read while it's within the look-back, and
    # asked for again: a reset to the sender's device (or a RESEND request) names it, and the
    # device that sent it seals it again, marked "resent" with its original id and time and the
    # same nonce (so the same ref: edits, reactions and deletions still find it). Opening it,
    # by any path (resent, a backup, a transfer), replaces the placeholder.

    def _weeks(self) -> int:
        """How many weeks back to look for messages: from this device's last sync (at least
        WINDOW_WEEKS, at most MAX_LOOKBACK_WEEKS), so a device that was away reads what it missed."""
        last = self.st.get("synced_at")
        if not last:
            return WINDOW_WEEKS
        return min(MAX_LOOKBACK_WEEKS, max(WINDOW_WEEKS, (self.repo.clock() - last) // WEEK_MS + 1))

    def _unopened(self, eid: bytes, conv, owner: bytes, wid: bytes, at: int, why: str = "keys"):
        old = self.items.get(eid)
        if (old is not None and old["inner"]["type"] != UNOPENED) or self.items.marked("gave-up", eid):
            self._see(eid)  # (opened another way since: resent, a backup; or given up on)
            return
        if old is None:
            self._add({"id": eid, "conv": conv, "from": owner, "wid": wid, "at": at,
                       "inner": {"type": UNOPENED, "why": why}})
        idx = self.st.setdefault("unopened", {})
        idx[eid.hex()] = {"conv": conv, "from": owner, "wid": wid, "at": at}
        if len(idx) > UNOPENED_MAX:
            for k in sorted(idx, key=lambda k: idx[k]["at"])[:len(idx) - UNOPENED_MAX]:
                del idx[k]

    def unopened(self, conv=None) -> list[dict]:
        """[{"id", "conv", "from", "wid", "at"}] of messages not opened (yet), oldest first."""
        return sorted(({"id": bytes.fromhex(k), **v} for k, v in self.st.get("unopened", {}).items()
                       if conv is None or v["conv"] == conv), key=lambda x: x["at"])

    def health(self, conv) -> dict:
        """{"state", "unopened": n} of a conversation's encryption on this device. "stuck":
        it can't follow the group (it has asked to be added again); "catching-up": the group
        moved on and this device is reading its way there; "waiting": messages not opened yet
        (asked for again); "ok"."""
        n = len(self.unopened(conv))
        g = self._groups().get(conv) if isinstance(conv, str) else None
        if g is not None and not g["state"].get("removed"):
            if g.get("stuck"):
                return {"state": "stuck", "unopened": n}
            if g.get("ahead"):
                return {"state": "catching-up", "unopened": n}
        return {"state": "waiting" if n else "ok", "unopened": n}

    def fix(self, conv) -> str:
        """Do now what recovery does on its own schedule: for a group this device can't
        follow, ask to be added again; otherwise reset the sessions with the senders of what
        couldn't be opened (the resets name it) and ask for it again. Returns what was done."""
        g = self._groups().get(conv) if isinstance(conv, str) else None
        if g is not None and not g["state"].get("removed") and g.get("stuck"):
            self.ask_rejoin(conv, force=True)
            return "rejoin"
        done = 0
        for x in self.unopened(conv):
            if x["wid"] and x["from"] != self.repo.iid:
                done += self.reset(x["from"], x["wid"], x["conv"], force=True)
        if not done:
            done = self.ask_resend(conv, force=True)
        self.save()
        return "reset" if done else "nothing"

    def dismiss_unopened(self, eid: bytes) -> bool:
        """Give up on a message that couldn't be opened: it's no longer tried or shown."""
        x = self.items.get(eid)
        if x is None or x["inner"]["type"] != UNOPENED:
            return False
        self.items.remove(eid)
        self.st.get("unopened", {}).pop(eid.hex(), None)
        self._see(eid)
        self.items.mark("gave-up", eid)
        self.save()
        return True

    def _resent_ok(self, rs, owner: bytes, nonce: bytes) -> bool:
        """A "resent" marker names a message of the sender's own: by entity id, or by the
        id an inbox gave it (which the reused nonce reproduces)."""
        if not (isinstance(rs, dict) and isinstance(rs.get("id"), bytes) and isinstance(rs.get("at"), int)
                and 0 < rs["at"] <= self.repo.clock() + 3600_000):
            return False
        if rs["id"] == message_id(owner, nonce):
            return True
        try:
            return owner_of(rs["id"]) == owner
        except (ValueError, TypeError, IndexError):
            return False

    def _want(self, conv, wid: bytes | None = None) -> list[bytes]:
        """Ids of messages in `conv` (from device `wid`) not opened here, newest last."""
        return [x["id"] for x in self.unopened(conv) if wid is None or x["wid"] == wid][-RESEND_MAX:]

    def _resend_wanted(self, want, requester: bytes, conv, device=None):
        """Seal again the messages asked for that this device sent, to the conversation each
        was in, when the one asking was in it. A Welcome that couldn't be opened isn't sent
        again (its epoch is past): the device it was for is added again."""
        if not isinstance(want, list):
            return
        me, wid = self.repo.iid, self.repo.keys["wid"]
        for mid in want[:RESEND_MAX]:
            x = self.items.get(mid) if isinstance(mid, bytes) else None
            if x is None or x["from"] != me or x.get("wid") != wid:
                continue
            if x["inner"]["type"] == MLS_WELCOME and isinstance(device, bytes):
                if not x.get("readded"):  # (once: asked again, it only gets the stand-in)
                    self._rejoin_asked({"group": x["inner"].get("group"), "since": x["at"]}, requester, device)
                    self.items.update({**x, "readded": True})
                # a stand-in without the secrets takes the placeholder's place; the new Welcome follows
                self._resend({**x, "inner": {"type": MLS_WELCOME, "group": x["inner"].get("group"),
                                             "name": x["inner"].get("name")}})
                continue
            if x["inner"]["type"] in NOT_RESENT:
                continue
            if x["conv"] != conv and requester not in self._members_of(x["conv"]):
                continue
            self._resend(x)

    def _members_of(self, conv) -> set[bytes]:
        if isinstance(conv, bytes):
            return {conv}
        g = self.st["groups"].get(conv)
        if g is not None:
            return set(g["members"])
        m = self._groups().get(conv)
        return {x["iid"] for x in mls.members(m["state"])} if m and not m["state"].get("removed") else set()

    def _resend(self, x: dict):
        """Seal history item `x` (sent by this device) again, marked as resent."""
        inner = {**x["inner"], "resent": {"id": x["id"], "at": x["at"]}}
        conv, now, nonce = x["conv"], self.repo.clock(), x.get("nonce")
        if isinstance(conv, bytes):
            try:
                self._deliver(conv, inner, inner, nonce, remember=False)
            except DMError:
                pass
        elif conv in self.st["groups"]:
            g = self.st["groups"][conv]
            others = [m for m in g["members"] if m != self.repo.iid]
            self._seal(others, self.group_tag(g, epoch(now)), g["secret"], inner, nonce)
            self._to_wake(others)
        elif conv in self._groups() and not self._groups()[conv].get("stuck"):
            self.send_mls(conv, inner, nonce=nonce, remember=False)

    def ask_resend(self, conv, force: bool = False) -> int:
        """Ask the senders of messages in `conv` not opened here to send them again (each
        sender's devices at most once a day unless `force`); returns how many were asked for."""
        now, asked, n = self.repo.clock(), self.st.setdefault("asked", {}), 0
        by: dict[bytes, list[bytes]] = {}
        for x in self.unopened(conv):
            by.setdefault(x["from"], []).append(x["id"])
        for owner, ids in by.items():
            if owner == self.repo.iid or (not force and now - asked.get(owner.hex(), 0) < RESET_EVERY_MS):
                continue
            asked[owner.hex()] = now
            try:
                self.send(owner, {"type": RESEND, "want": ids[-RESEND_MAX:]})
            except DMError:
                continue
            n += len(ids[-RESEND_MAX:])
        self.save()
        return n

    def _maybe_reset(self, e, owner: bytes, sender, conv):
        """A message under our pair's tag with no slot we can open: the sender
        doesn't know this device yet, or one of us lost the session. If the
        message is newer than our device keys, start a fresh session to that
        device with a reset (at most once a day per device)."""
        if not isinstance(sender, bytes) or self.st.get("since") is None or e.created <= self.st["since"]:
            return
        self.reset(owner, sender, conv)

    def reset(self, owner: bytes, sender: bytes, conv=None, force: bool = False) -> bool:
        """Start a fresh session to `owner`'s device `sender` with a reset naming the messages
        from it not opened here (at most once a day per device, unless `force`). The reset goes
        over the pair with `owner` (for a group message too)."""
        st, now = self.st, self.repo.clock()
        sk = _key(owner, sender)
        if not force and now - st["resets"].get(sk, 0) < RESET_EVERY_MS:
            return False
        dk = self.devkeys(owner).get(sender)
        peer = conv if isinstance(conv, bytes) else owner
        if dk is None or peer == self.repo.iid:
            return False
        st["resets"][sk] = now
        s = ratchet.initiate(st["ik"], self.repo.keys["wid"], sender, dk)
        self.st["sessions"].setdefault(sk, []).insert(0, s)
        want = [x["id"] for x in self.unopened() if x["wid"] == sender][-RESEND_MAX:]
        inner = {"type": RESET, **({"want": want} if want else {})}
        try:
            self._deliver(peer, inner, {"type": RESET})
        except DMError:
            return False
        return True

    def receive(self, peers) -> list[dict]:
        """Read new messages from `peers` (and our other devices' messages to
        them); returns the new history items."""
        self.ensure_devkeys()
        store, me, new = self.repo.store, self.repo.iid, []
        with self.items.tx():  # (one commit, flushed once, for everything read here: nothing here waits on the network)
            for peer in peers:
                if peer == me:
                    continue
                for tag, secret in self._tag_secrets(peer):
                    ikey = self._init_key(secret, tag)
                    for owner in (peer, me):
                        for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
                            e = store.entity(entity_of_key(k))
                            if not (e and e.live and e.type == SEALED) or self._seen(e.id):
                                continue
                            item = self._process(e, peer, ikey)
                            if item:
                                new.append(item)
            new += self._receive_groups()
            new += self.receive_mls()
        if self.due("inbox"):
            new += self.fetch_inbox(peers)
        self.save()
        return new

    def _open_envelope(self, data: bytes) -> dict | None:
        try:
            item = decode(data)
            key = self.repo.box_keyring().get(item["n"])
            if key is None:
                return None
            env = decode(hpke.open(key[0], item["enc"], item["ct"], info=b"coulomb-inbox/v1" + self.repo.iid))
        except (CryptoError, ValueError, KeyError, TypeError):
            return None
        ok = (isinstance(env, dict) and isinstance(env.get("from"), bytes) and isinstance(env.get("to"), bytes)
              and isinstance(env.get("record"), dict) and isinstance(env.get("at"), int))
        return env if ok else None

    def fetch_inbox(self, contacts=()) -> list[dict]:
        """Read our inbox (C.B.9): open each item, process its record like a
        published one, then acknowledge it (the inbox deletes it once every
        device of ours has). From someone outside `contacts`, it's a message
        request: their identity and device keys come in the item."""
        from .services import ServiceError
        from .transport import FetchError

        svc = self.repo.authority.service("inbox")
        if svc is None or self.ensure_devkeys() is None:
            return []
        try:
            items = self._own(svc, "fetch")
        except (ServiceError, FetchError, OSError):
            return []
        me, contacts, new, done = self.repo.iid, set(contacts), [], []
        for it in items:
            done.append(it["id"])
            if pairing.is_item(it["data"]):  # adding a device (C.B.10): the profile opens these
                box = self.st.setdefault("pair_inbox", [])
                if it["data"] not in box:
                    box[:] = [*box, it["data"]][-50:]
                continue
            env = self._open_envelope(it["data"])
            if env is None:
                continue
            sender, rec = env["from"], env["record"]
            conv = env["to"] if sender == me else sender
            stranger = sender != me and sender not in contacts and self.repo.store.last_seen(sender) is None
            if stranger and not self._learn_stranger(sender, env):
                continue
            mid = message_id(sender, rec.get("nonce") or b"")
            if self._seen(mid):
                continue
            secret = dict(self._tag_secrets(conv)).get(rec.get("tag"))  # (either side may have rotated since)
            if secret is None:
                continue
            ikey = self._init_key(secret, rec["tag"])
            pseudo = _Item(mid, sender, env["at"], rec)
            item = self._process(pseudo, conv, ikey, via="inbox",
                                 **({"request": True} if sender != me and sender not in contacts else {}))
            if item:
                new.append(item)
        if done:
            try:
                self._own(svc, "ack", {"ids": done})
            except (ServiceError, FetchError, OSError):
                pass  # fetched again next time; the history dedupes
        return new

    def _learn_stranger(self, iid: bytes, env: dict) -> bool:
        """Verify the identity and device keys a stranger's item carries."""
        try:
            auth = verify_identity(env.get("identity"), iid, served=EVERY_LOCATION)
        except (ValueError, TypeError):
            return False
        dk = env.get("devkeys")
        g = auth.writers.get(dk.get("wid")) if isinstance(dk, dict) else None
        if not (g and g.get("end") is None and g.get("device") and verify_struct(g["device"], "devkeys", dk)):
            return False
        self._extra[iid] = (auth, {dk["wid"]: dk})
        return True

    # --- groups (pairwise slots; tags from the group secret) ---------------------------

    # A static-tier group (no live service): its state (members, where they
    # publish, a secret) goes to each member over the pairwise sessions, and
    # messages go under the group's tag with one slot per member device. Any
    # member may change it, as in Signal's first groups; a change made at the
    # same time as another may be lost (the later one wins). A sequencer
    # (MLS) removes that limit: `new_group` uses one when we list one.

    def _where(self, iids) -> dict[str, list[str]]:
        out = {}
        for iid in iids:
            auth = self.repo.authority if iid == self.repo.iid else self.authority(iid)
            if auth is not None:
                out[iid.hex()] = list(auth.locations)
        return out

    def create_group(self, members: list[bytes], name: str = "") -> str:
        """A static-tier group with `members` (identities, besides us)."""
        members = sorted({m for m in members if m != self.repo.iid})
        if not members or len(members) > MAX_SLOTS:
            raise DMError("a group has 1 to 32 other members")
        for m in members:
            if not self.devkeys(m):
                raise DMError("someone in it hasn't set up messaging yet (no device keys)")
        gid = os.urandom(16).hex()
        everyone = sorted([self.repo.iid, *members])
        g = {"id": gid, "name": name, "secret": os.urandom(32), "members": everyone, "where": self._where(everyone),
             "v": 1, "at": self.repo.clock(),
             "suite": self._suite([dk for m in everyone for dk in self.devkeys(m).values()])}
        self.st["groups"][gid] = g
        self._notice(gid, set(), set(everyone), g["at"])
        self._announce(g, members)
        self.save()
        return gid

    def _announce(self, g: dict, to: list[bytes]):
        for m in to:
            self.send(m, {"type": GROUP, "group": g})

    def _static(self, gid: str) -> dict:
        g = self.st["groups"].get(gid)
        if g is None or g.get("removed") or self.repo.iid not in g["members"]:
            raise DMError("no such group (or you're no longer in it)")
        return g

    def _change(self, gid: str, members: list[bytes], rekey: bool, tell: list[bytes]) -> dict:
        g = self._static(gid)
        members = sorted(set(members))
        if len(members) > MAX_SLOTS + 1:
            raise DMError("a group has at most 33 members")
        new = {**g, "members": members, "v": g["v"] + 1, "at": self.repo.clock(),
               "where": {k: v for k, v in {**g.get("where", {}), **self._where(set(members) - set(g["members"]))}
                         .items() if bytes.fromhex(k) in members}}
        if rekey:
            new["secret"] = os.urandom(32)
        self._notice(gid, set(g["members"]), set(members) if self.repo.iid in members else set(g["members"]) - {
            self.repo.iid}, new["at"])
        self.st["groups"][gid] = new if self.repo.iid in members else {**new, "removed": True}
        self._announce(new, [m for m in tell if m != self.repo.iid])
        self.save()
        return new

    def add_member(self, gid: str, member: bytes):
        """Add someone: they get the group's state (they read only messages
        sent after this: the slots of earlier ones weren't sealed to them)."""
        g = self._static(gid)
        if member in g["members"]:
            return
        if not self.devkeys(member):
            raise DMError("they haven't set up messaging yet (no device keys)")
        self._change(gid, [*g["members"], member], False, [*g["members"], member])

    def remove_member(self, gid: str, member: bytes):
        """Everyone else gets a new group secret (so a new tag): the removed
        member reads nothing sent from now on. They're told they were removed."""
        g = self._static(gid)
        if member == self.repo.iid:
            return self.leave_static(gid)
        self._change(gid, [m for m in g["members"] if m != member], True, g["members"])

    def leave_static(self, gid: str):
        """Leave: the others get the group without us, and a new secret."""
        g = self._static(gid)
        self._change(gid, [m for m in g["members"] if m != self.repo.iid], True, g["members"])

    def _absorb_group(self, inner: dict, sender: bytes):
        g = inner.get("group")
        if not (isinstance(g, dict) and isinstance(g.get("id"), str) and isinstance(g.get("secret"), bytes)
                and isinstance(g.get("members"), list) and all(isinstance(m, bytes) for m in g["members"])
                and isinstance(g.get("v"), int) and isinstance(g.get("at"), int)
                and isinstance(g.get("where", {}), dict)):
            return
        me, cur = self.repo.iid, self.st["groups"].get(g["id"])
        if cur is None:  # a group we're added to, by someone in it
            if me in g["members"] and sender in g["members"]:
                self.st["groups"][g["id"]] = g
                self._notice(g["id"], set(), set(g["members"]), g["at"])
            return
        # any current member may change the group (or leave it); a stranger may not
        if (g["v"], g["at"]) <= (cur["v"], cur["at"]) or sender not in cur["members"]:
            return
        if sender not in g["members"] and set(g["members"]) != set(cur["members"]) - {sender}:
            return  # someone outside the new group may only have left it
        after = set(g["members"]) if me in g["members"] else set(cur["members"]) - {me}
        self._notice(g["id"], set(cur["members"]), after, g["at"])
        self.st["groups"][g["id"]] = g if me in g["members"] else {**cur, "removed": True}

    def static_groups(self) -> list[dict]:
        """[{"id", "name", "members"}] of our static-tier groups."""
        return [{"id": gid, "name": g["name"], "members": sorted(g["members"])}
                for gid, g in self.st["groups"].items() if not g.get("removed") and self.repo.iid in g["members"]]

    # --- groups of either kind -----------------------------------------------------------

    def new_group(self, members: list[bytes], name: str = "") -> str:
        """A group with `members`: ordered by our sequencer (MLS) if we list
        one, else a static-tier group (C.B.7), which needs no live service."""
        if self.repo.authority.service("sequencer") is not None:
            return self.create_mls_group(members, name)
        return self.create_group(members, name)

    def all_groups(self) -> list[dict]:
        """[{"id", "name", "members", "kind": "mls" | "static", "code"}]:
        only MLS groups have a code (static ones have no agreed order)."""
        return ([{**g, "kind": "mls"} for g in self.mls_groups()]
                + [{**g, "kind": "static", "code": None} for g in self.static_groups()])

    def group_add(self, gid: str, iid: bytes):
        return self.mls_add(gid, iid) if gid in self._groups() else self.add_member(gid, iid)

    def group_remove(self, gid: str, iid: bytes):
        return self.mls_remove(gid, iid) if gid in self._groups() else self.remove_member(gid, iid)

    def group_leave(self, gid: str):
        return self.mls_leave(gid) if gid in self._groups() else self.leave_static(gid)

    def group_tag(self, g: dict, ep: int) -> bytes:
        return hpke.hkdf(g["secret"], b"coulomb-group-tag/v1" + ep.to_bytes(8, "big"), 16)

    def send_group(self, gid: str, inner: dict) -> bytes:
        g = self._static(gid)
        now = self.repo.clock()
        inner = {**inner, "group": gid}
        others = [m for m in g["members"] if m != self.repo.iid]
        nonce = os.urandom(16)
        eid, ref = self._seal(others, self.group_tag(g, epoch(now)), g["secret"], self._with_wake(gid, inner), nonce)
        self._remember(eid, gid, self.repo.iid, self.repo.keys["wid"], now, inner, ref=ref, nonce=nonce)
        self._to_wake(others)
        self.save()
        return eid

    def group_selections(self) -> dict[bytes, list[bytes]]:
        """{member: [tags]} a reader subscribes to for its groups."""
        out: dict[bytes, list[bytes]] = {}
        ep = epoch(self.repo.clock())
        for g in self.st["groups"].values():
            if self.repo.iid not in g["members"] or g.get("removed"):
                continue
            tags = [self.group_tag(g, e) for e in range(ep - self._weeks(), ep + 2)]
            for m in g["members"]:
                out.setdefault(m, []).extend(tags)
        for g in self._groups().values():
            if g["state"].get("removed"):
                continue
            tags = self._mls_tags(g["state"])
            for m in {x["iid"] for x in mls.members(g["state"])}:
                out.setdefault(m, []).extend(tags)
        return out

    def _receive_groups(self) -> list[dict]:
        st, store, new = self.st, self.repo.store, []
        ep = epoch(self.repo.clock())
        for gid, g in list(st["groups"].items()):
            if self.repo.iid not in g["members"] or g.get("removed"):
                continue
            for e_ in range(ep - self._weeks(), ep + 2):
                tag = self.group_tag(g, e_)
                ikey = self._init_key(g["secret"], tag)
                for owner in g["members"]:
                    for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
                        e = store.entity(entity_of_key(k))
                        if not (e and e.live and e.type == SEALED) or self._seen(e.id):
                            continue
                        item = self._process(e, gid, ikey)
                        if item:
                            new.append(item)
        return new

    # --- MLS groups, ordered by a sequencer (C.B.9) -------------------------------------
    #
    # The routine work happens in `sync`: reading each group's sequencer and
    # applying its commits (`receive`), then upkeep (`maintain_groups`):
    # adding members' new devices, removing revoked ones, carrying out leave
    # proposals, and replacing a fresh member's key-package leaf key. Each
    # commit plans its changes after reading the sequencer, so members racing
    # to do the same upkeep don't repeat it: the slower one applies the other's
    # commit, then finds nothing left to do. Who does upkeep at once: our
    # identity's first device in the group, for our own devices; the group's
    # first device, for anything. Everyone else waits `GROUP_GRACE_MS` first.

    def _device(self) -> SigningKey:
        return SigningKey(self.repo.keys["publisher"])

    def _kps(self) -> dict[bytes, tuple[bytes, bytes]]:
        out = {}
        for seed, _at in self.st.get("kp", []):
            pub = hpke.xwing_public(seed)
            out[mls.kp_id(pub)] = (seed, pub)
        return out

    def _packages(self, iid: bytes, have=()) -> list[dict]:
        """Verified key packages of `iid`'s active devices whose wid isn't in
        `have` (never this device's)."""
        auth = self.authority(iid)
        if auth is None:
            return []
        out = []
        for wid, dk in sorted(self.devkeys(iid).items()):
            g = auth.writers.get(wid)
            if wid in have or wid == self.repo.keys.get("wid") or not (dk.get("kp") and g and g.get("device")):
                continue
            out.append({"iid": iid, "device": g["device"], "devkeys": dk, "where": list(auth.locations)})
        return out

    def _missing(self, st: dict, iids) -> list[dict]:
        """Key packages of the devices of `iids` that aren't in the group."""
        have = mls.members(st)
        return [a for iid in sorted(set(iids)) for a in self._packages(iid, {x["wid"] for x in have if x["iid"] == iid})]

    def _revoked(self, st: dict) -> list[dict]:
        """Members whose device is no longer active in its identity's
        authority (as far as we know it)."""
        out = []
        for x in mls.members(st):
            auth = self.authority(x["iid"])
            g = auth.writers.get(x["wid"]) if auth else None
            if auth is not None and (g is None or g.get("end") is not None):
                out.append(x)
        return out

    def _groups(self) -> dict:
        return self.st.setdefault("mls", {})

    def _mls(self, gid: str) -> dict:
        g = self._groups().get(gid)
        if g is None or g["state"].get("removed"):
            raise DMError("no such group")
        return g

    @staticmethod
    def _drop(g: dict):
        """We're out (removed, or leaving): forget the group's secrets."""
        g["state"] = {"removed": True}
        for k in ("pending", "noticed", "fresh"):
            g.pop(k, None)

    @staticmethod
    def _post_key(st: dict) -> SigningKey:
        """The group's posting key in this epoch (only members can derive it)."""
        return SigningKey(mls.export(st, b"sequencer post"))

    def _seq_call(self, g: dict, op: str, args: dict, key: SigningKey | None = None):
        from .services import ServiceError, call
        from .transport import FetchError

        key = key or self._post_key(g["state"])
        try:
            return call(self._net(), g["seq"], op, args, (key, self.repo.clock()))
        except FetchError as e:
            raise DMError(f"the group's sequencer is unreachable: {e}") from None
        except ServiceError as e:
            raise DMError(f"the group's sequencer said: {e}") from None

    def create_mls_group(self, members: list[bytes], name: str = "", sequencer: dict | None = None) -> str:
        """An MLS group with every device of `members` (identities, besides
        us) and of ours, ordered by `sequencer` (default: the one our
        authority lists). Returns the group id."""
        svc = sequencer or self.repo.authority.service("sequencer")
        if svc is None:
            raise DMError("an MLS group needs a sequencer: list one under your services")
        me = self.repo.iid
        members = sorted({m for m in members if m != me})
        if not members:
            raise DMError("a group needs someone besides you")
        if self.ensure_devkeys() is None:
            raise DMError("this device isn't granted yet")
        for m in members:
            if not self._packages(m):
                raise DMError("they haven't set up group messaging yet (no device keys)")
        gid, seed = os.urandom(16), hpke.xwing_generate()
        leaf = {"pub": hpke.xwing_public(seed), "sig": self._device().public, "iid": me, "wid": self.repo.keys["wid"]}
        st = mls.create(gid, leaf, seed, self.repo.authority.locations)
        g = {"state": st, "name": name, "seq": {"url": svc["url"], "key": svc["key"]}, "head": 0,
             "chain": bytes(32), "at": self.repo.clock(),
             "suite": self._suite([dk for m in [*members, me] for dk in self.devkeys(m).values()])}
        self._seq_call(g, "create", {"group": gid, "key": self._post_key(st).public})
        self._groups()[gid.hex()] = g
        want = [*members, me]
        self._mls_commit(gid.hex(), lambda st: (self._missing(st, want), []))
        return gid.hex()

    def mls_add(self, gid: str, iid: bytes):
        """Add every device of `iid` (its devices added later join by themselves)."""
        self._mls(gid)
        if not self._packages(iid):
            raise DMError("they haven't set up group messaging yet (no device keys)")
        self._mls_commit(gid, lambda st: (self._missing(st, [iid]), []))

    def mls_remove(self, gid: str, iid: bytes):
        """Remove every device of `iid`: nothing sent from the next epoch on
        opens for it."""
        if iid == self.repo.iid:
            raise DMError("to leave a group, use mls_leave")

        def plan(st):
            return [], [x["leaf"] for x in mls.members(st) if x["iid"] == iid]

        if not plan(self._mls(gid)["state"])[1]:
            raise DMError("not a member")
        self._mls_commit(gid, plan)

    def mls_update(self, gid: str):
        """A commit with nothing but a new path: new keys for this device
        (forward secrecy and healing for the whole group)."""
        self._mls_commit(gid, lambda st: ([], []), force=True)

    def mls_leave(self, gid: str, tries: int = 4):
        """Leave the group with every device of ours: a proposal that the
        next commit (any member's) carries out. Our devices stop reading the
        group at once; our other devices drop it when they read the proposal."""
        g = self._mls(gid)
        for _ in range(tries):
            try:
                self.sync_mls(gid)
            except DMError:
                break
            if g["state"].get("removed"):
                return
            st = g["state"]
            if not {x["iid"] for x in mls.members(st)} - {self.repo.iid}:
                break  # nobody else: nothing to tell
            try:
                self._seq_call(g, "post", {"group": st["gid"], "after": g["head"],
                                           "data": encode(mls.propose_leave(st, self._device()))})
            except DMError as e:
                if "conflict" in str(e):
                    continue
                raise
            break
        if not g["state"].get("removed"):
            self._note_members(gid, {x["iid"] for x in mls.members(g["state"])}, {"removed": True}, self.repo.clock())
        self._drop(g)
        self.save()

    def _mls_commit(self, gid: str, plan, force: bool = False, tries: int = 4) -> bool:
        """Read the sequencer, ask `plan(state)` for (adds, removes), commit
        and post. Returns False if there was nothing to do."""
        for _ in range(tries):
            self.sync_mls(gid)
            g = self._groups()[gid]
            if g["state"].get("removed"):
                return False  # the read showed we're out
            st = g["state"]
            if st["me"] in mls.leaving(st):
                return False  # we're leaving: others carry it out
            adds, removes = plan(st)
            removes = [r for r in removes if r != st["me"]]
            if not (adds or removes or force):
                return False
            try:
                new, msg, welcome = mls.commit(st, self._device(), adds, removes)
            except mls.MLSError as e:
                raise DMError(str(e)) from None
            data = encode(msg)
            g["pending"] = {"h": hashlib.sha256(data).digest(), "state": new}
            self.save()  # if the post lands but its answer doesn't, the next read still adopts it
            try:
                self._seq_call(g, "post", {"group": st["gid"], "after": g["head"], "data": data,
                                           "next": self._post_key(new).public})
            except DMError as e:
                if "conflict" in str(e):
                    g.pop("pending", None)
                    continue  # someone else committed first: apply theirs, then plan again
                raise
            self.sync_mls(gid)
            g.pop("fresh", None)
            if welcome:
                self._send_welcome(gid, g, welcome, {a["iid"] for a in adds})
            self.save()
            return True
        raise DMError("the group kept changing; try again")

    def _send_welcome(self, gid: str, g: dict, welcome: dict, to: set[bytes]):
        """Over the pairwise sessions to each added identity (our own other
        devices get the copy every message to a peer gets); when only our own
        devices were added, through the box."""
        seq, chain = g["own"]
        inner = {"type": MLS_WELCOME, "group": gid, "name": g["name"], "welcome": welcome, "sequencer": g["seq"],
                 "suite": g.get("suite", SUITE), "head": seq, "chain": chain, "at": self.repo.clock()}
        to = to - {self.repo.iid}
        for iid in sorted(to):
            self.send(iid, inner)
        if not to:
            self.repo.box.put(inner)

    def _absorb_welcome(self, inner: dict, sender: bytes):
        if "welcome" not in inner:
            return  # (a stand-in for one that couldn't be opened)
        gid = inner.get("group")
        cur = self._groups().get(gid)
        if not isinstance(gid, str) or (cur is not None and not cur["state"].get("removed") and not cur.get("stuck")):
            return  # (a device stuck on an old epoch takes the Welcome that adds it again)
        try:
            st = mls.join(inner["welcome"], self._kps())
        except (mls.MLSError, KeyError, TypeError):
            self.st.setdefault("flags", []).append({"at": self.repo.clock(), "what": "a bad group welcome"})
            return
        if st is None or st["gid"].hex() != gid or sender not in {x["iid"] for x in mls.members(st)}:
            return
        if cur is not None and cur.get("stuck") and st["epoch"] <= cur["state"]["epoch"]:
            return
        self._groups()[gid] = {
            "state": st, "name": str(inner.get("name", "")), "seq": inner["sequencer"], "head": inner["head"],
            "chain": inner["chain"], "at": self.repo.clock(),
            "suite": inner["suite"] if suites.readable(inner.get("suite")) else SUITE,
            **({"last_at": cur["last_at"]} if cur is not None and "last_at" in cur else {}),
            "fresh": True}  # our leaf key is our key package: the first upkeep replaces it
        if not self.items.has_thread(gid):
            self._note_members(gid, set(), st, self.repo.clock())

    def sync_mls(self, gid: str) -> int:
        """Apply the sequencer's new entries in order: each valid commit
        starts the next epoch, a leave proposal is noted, anything else is
        skipped (by every member alike). Returns how many entries were read."""
        from .services import SEQ_FETCH_MAX, check_entry

        g, got = self._mls(gid), 0
        while True:
            entries = self._seq_call(g, "fetch", {"group": g["state"]["gid"], "after": g["head"]})
            for e in entries:
                if not check_entry(g["seq"]["key"], g["state"]["gid"], g["head"], g["chain"], e):
                    self.st.setdefault("flags", []).append(
                        {"at": self.repo.clock(), "what": "the group's sequencer sent an entry that doesn't "
                                                          "follow its own hash chain"})
                    self.save()
                    raise DMError("the group's sequencer isn't consistent")
                g["head"], g["chain"], got = e["seq"], e["chain"], got + 1
                before = {x["iid"] for x in mls.members(g["state"])}
                pend = g.get("pending")
                if pend and pend["h"] == e["h"]:
                    g["state"], g["own"] = pend["state"], [e["seq"], e["chain"]]
                    del g["pending"]
                    self._note_members(gid, before, g["state"], e["at"])
                    continue
                try:
                    msg = decode(e["data"])
                    g["state"] = mls.process(g["state"], msg)
                except (mls.MLSError, ValueError):
                    self._left_behind(gid, g, e)
                    continue
                g.pop("failed", None)
                st = g["state"]
                self._note_members(gid, before, st, e["at"])
                if st.get("removed") or st["me"] in mls.leaving(st):
                    self._drop(g)  # removed, or our identity is leaving
                    self.save()
                    return got
            if len(entries) < SEQ_FETCH_MAX:
                break
        self.save()
        return got

    def _left_behind(self, gid: str, g: dict, e: dict):
        """An entry we couldn't apply. Members skip invalid entries alike, so one failure says
        nothing; but a failure at our epoch followed by entries for a later one means the
        others applied what we couldn't: this device is stuck on an old epoch."""
        try:
            ep = decode(e["data"]).get("epoch")
        except (ValueError, AttributeError):
            return
        if not isinstance(ep, int):
            return
        if ep == g["state"]["epoch"]:
            g.setdefault("failed", e["seq"])
        elif ep > g["state"]["epoch"] and g.get("failed") is not None:
            self._stuck(gid, g)

    def _stuck(self, gid: str, g: dict):
        if not g.get("stuck"):
            g["stuck"] = {"at": self.repo.clock(), "epoch": g["state"]["epoch"]}
        self.ask_rejoin(gid)

    def ask_rejoin(self, gid: str, force: bool = False) -> bool:
        """(A device stuck on an old epoch.) Ask the group's members, over the pairwise
        sessions, to add this device again; they do it in their upkeep and then send again
        what they sent since our last message. At most every REJOIN_EVERY_MS unless `force`."""
        g = self._groups().get(gid)
        if g is None or g["state"].get("removed"):
            return False
        now = self.repo.clock()
        if not force and now - g.get("asked", 0) < REJOIN_EVERY_MS:
            return False
        g["asked"] = now
        inner = {"type": MLS_REJOIN, "group": gid, "since": g.get("last_at", 0)}
        others = sorted({x["iid"] for x in mls.members(g["state"])} - {self.repo.iid})
        for iid in others:
            try:
                self.send(iid, inner)
            except DMError:
                continue
        if not others:  # (only our own devices: they get the copy every message to a peer gets)
            self.repo.box.put({**inner, "wid": self.repo.keys["wid"], "at": now})
        self.save()
        return True

    def _rejoin_asked(self, inner: dict, owner: bytes, wid: bytes):
        """A member's device asks to be added again: noted for our upkeep."""
        gid = inner.get("group")
        g = self._groups().get(gid) if isinstance(gid, str) else None
        if g is None or g["state"].get("removed") or g.get("stuck"):
            return
        x = next((m for m in mls.members(g["state"]) if m["wid"] == wid and m["iid"] == owner), None)
        if x is None:
            return
        since = inner.get("since") if isinstance(inner.get("since"), int) else 0
        g.setdefault("rejoins", {})[wid.hex()] = {"iid": owner, "since": since, "at": self.repo.clock(),
                                                  "pub": g["state"]["nodes"][2 * x["leaf"]]["pub"]}

    def _note_members(self, gid: str, before: set, st: dict, at: int):
        """A history notice when identities joined or left (not for devices)."""
        after = set() if st.get("removed") else {x["iid"] for x in mls.members(st)}
        if st.get("removed") or (st["me"] in mls.leaving(st)):
            after = before - {self.repo.iid}
        self._notice(gid, before, after, at)

    def _notice(self, gid: str, before: set, after: set, at: int):
        added, removed = sorted(after - before), sorted(before - after)
        if not (added or removed):
            return
        nid = hashlib.sha256(b"coulomb-mls-members" + gid.encode() + encode([at, added, removed])).digest()[:16]
        self._remember(nid, gid, b"", b"", at, {"type": MLS_MEMBERS, "added": added, "removed": removed})

    def contacts(self) -> dict[bytes, list[str]]:
        """{identity: locations} of everyone in our groups besides us: whom a
        device reads (privately, for messaging only) to get their messages."""
        out: dict[bytes, list[str]] = {}
        for g in self._groups().values():
            if not g["state"].get("removed"):
                for iid, where in mls.directory(g["state"]).items():
                    if iid != self.repo.iid and where:
                        out.setdefault(iid, where)
        for g in self.st["groups"].values():
            if not g.get("removed") and self.repo.iid in g["members"]:
                for k, where in (g.get("where") or {}).items():
                    iid = bytes.fromhex(k) if isinstance(k, str) else None
                    if iid in g["members"] and iid != self.repo.iid and isinstance(where, list) and where:
                        out.setdefault(iid, [u for u in where if isinstance(u, str)])
        return out

    def maintain_groups(self) -> int:
        """Group upkeep (see above); returns how many commits it made."""
        made = 0
        for gid, g in list(self._groups().items()):
            if g["state"].get("removed"):
                continue
            try:
                made += self._maintain(gid)
            except DMError as e:
                self.problems.append(f"group {g['name'] or gid[:8]}: {e}")
        cutoff = self.repo.clock() - (WINDOW_WEEKS + 1) * WEEK_MS
        try:
            for kind in (MLS_WELCOME, MLS_REJOIN):
                for eid, inner in self.repo.box.items(kind):
                    if inner.get("at", 0) < cutoff:
                        self.repo.box.delete(eid)  # long since read by the devices it was for
        except BoxError:
            pass
        return made

    def _maintain(self, gid: str) -> int:
        g, now, me = self._mls(gid), self.repo.clock(), self.repo.iid
        if g.get("stuck"):
            self.ask_rejoin(gid)  # (our commits would be refused: we wait to be added again)
            return 0
        noticed = g.setdefault("noticed", {})
        seen, readding = set(), set()

        def due(key: str, ours: bool, st: dict, grace: int = GROUP_GRACE_MS) -> bool:
            seen.add(key)
            first = noticed.setdefault(key, now)
            leaves = mls.members(st)
            first_ours = min(x["leaf"] for x in leaves if x["iid"] == me) == st["me"]
            first_all = min(x["leaf"] for x in leaves) == st["me"]
            return (ours and first_ours) or first_all or now - first >= grace

        def plan(st):
            seen.clear()
            readding.clear()
            idents = {x["iid"] for x in mls.members(st)}
            adds = [a for a in self._missing(st, idents) if due("+" + a["devkeys"]["wid"].hex(), a["iid"] == me, st)]
            removes = [x["leaf"] for x in self._revoked(st) if due("-" + x["wid"].hex(), x["iid"] == me, st)]
            removes += [i for i in mls.leaving(st) if due(f"leave {i}", False, st)]
            for x in self._rejoining(gid, st):  # a member's device stuck on an old epoch: added again
                if x["leaf"] not in removes and due("r" + x["wid"].hex(), x["iid"] == me, st, REJOIN_GRACE_MS):
                    have = {m["wid"] for m in mls.members(st) if m["iid"] == x["iid"] and m["wid"] != x["wid"]}
                    pk = [a for a in self._packages(x["iid"], have) if a["devkeys"]["wid"] == x["wid"]]
                    if pk:
                        removes.append(x["leaf"])
                        adds += pk
                        readding.add(x["wid"].hex())
            return adds, sorted(set(removes))

        made = self._mls_commit(gid, plan, force=bool(g.get("fresh")))
        if not self._groups()[gid]["state"].get("removed"):
            g = self._groups()[gid]
            g["noticed"] = {k: v for k, v in noticed.items() if k in seen}
            self._rejoined(gid, g, readding if made else set())
        self.save()
        return int(made)

    def _rejoining(self, gid: str, st: dict) -> list[dict]:
        """Members' devices that asked to be added again, not yet by this device, and not by
        anyone else either as far as we can tell (their leaf is the one they had when they
        asked: a re-add, or their own update, changes it)."""
        asks = self._groups()[gid].get("rejoins") or {}
        out = []
        for x in mls.members(st):
            r = asks.get(x["wid"].hex())
            if r is not None and not r.get("done") and st["nodes"][2 * x["leaf"]]["pub"] == r["pub"]:
                out.append(x)
        return out

    def _rejoined(self, gid: str, g: dict, readded: set):
        """Requests settled: those this device's commit carried out (it sends them what it
        sent since their last message: they couldn't read it; kept, marked done, until the
        device could ask again, so it isn't re-added twice for one request), those someone
        else's did (the leaf changed), and those of devices no longer in the group."""
        asks = g.get("rejoins") or {}
        if not asks:
            return
        st, me, wid, now = g["state"], self.repo.iid, self.repo.keys["wid"], self.repo.clock()
        now_in = {x["wid"].hex(): st["nodes"][2 * x["leaf"]]["pub"] for x in mls.members(st)}
        for k in [k for k, r in asks.items() if k not in readded and (
                k not in now_in or (not r.get("done") and now_in[k] != r["pub"])
                or (r.get("done") and now - r["at"] > REJOIN_EVERY_MS))]:
            del asks[k]
        for k in readded & set(asks):
            asks[k]["done"] = True
        since = min((asks[k]["since"] for k in readded if k in asks), default=None)
        if since is None:
            return
        mine, before = [], None
        while len(mine) < RESEND_MAX:
            page = self.items.in_thread(gid, 100, before)
            more = len(page) == 100
            for x in page:
                if x["at"] <= since:
                    more = False
                    break
                if x["from"] == me and x.get("wid") == wid and item_kind(x) == SHOWN and \
                        x["inner"]["type"] not in NOT_RESENT:
                    mine.append(x)
            if not more:
                break
            before = (page[-1]["at"], page[-1]["id"])
        for x in reversed(mine[:RESEND_MAX]):
            self._resend(x)

    def _mls_tags(self, state: dict) -> list[bytes]:
        ep = epoch(self.repo.clock())
        return [mls.tag(state, int(e), w) for e in state["epochs"] for w in range(ep - self._weeks(), ep + 2)]

    def send_mls(self, gid: str, inner: dict, nonce: bytes | None = None, remember: bool = True) -> bytes:
        """Publish `inner` to the group under this epoch's tag (after reading
        the sequencer, so it's the latest epoch we can know). `nonce`: a
        resent message's own; `remember`: False for one already in the history."""
        self._mls(gid)
        try:
            self.sync_mls(gid)
        except DMError:
            pass  # unreachable: send in the epoch we have
        g = self._mls(gid)
        if g.get("stuck"):
            raise DMError("this device can't follow the group right now; it has asked to be added again")
        now, me = self.repo.clock(), self.repo.iid
        inner = {**inner, "group": gid}
        st = g["state"]
        tag, nonce = mls.tag(st, st["epoch"], epoch(now)), nonce or os.urandom(16)
        # bound to the group, not the sender: the same record is relayed (the
        # sequencer mustn't learn who sent it) and published; who sent it comes
        # from the MLS leaf, checked against the publishing identity on reading
        st, msg = mls.encrypt(st, self._device(), _pad(encode(self._with_wake(gid, inner))),
                              _aad(st["gid"], nonce, tag))
        g["state"] = st
        item = {"tag": tag, "seal": {"mls": msg}, "nonce": nonce}
        relayed = self._relay(g, item)
        ref = message_id(me, nonce)
        eid = None
        if not relayed or self.st.get("group_archive", True):
            eid = self.repo.create({"type": SEALED, "suite": g.get("suite", SUITE), **item})
        if remember:
            self._remember(eid or ref, gid, me, self.repo.keys["wid"], now, inner, ref=ref, nonce=nonce,
                           via="relay" if relayed else "published")
        if not relayed:  # (the sequencer wakes members at a relayed message)
            self._to_wake({x["iid"] for x in mls.members(st)} - {me})
        self.save()
        return eid

    def receive_mls(self) -> list[dict]:
        """New messages in our MLS groups (each group's sequencer read
        first), and Welcomes our own devices left for us in the box."""
        try:
            for _, inner in self.repo.box.items(MLS_WELCOME):
                self._absorb_welcome(inner, self.repo.iid)
            for _, inner in self.repo.box.items(MLS_REJOIN):  # (a group of only our own devices)
                if isinstance(inner.get("wid"), bytes) and inner["wid"] != self.repo.keys["wid"]:
                    self._rejoin_asked(inner, self.repo.iid, inner["wid"])
        except BoxError:
            pass
        store, new = self.repo.store, []
        for gid, g in list(self._groups().items()):
            if g["state"].get("removed"):
                continue
            try:
                self.sync_mls(gid)
            except DMError as e:
                self.problems.append(f"group {g['name'] or gid[:8]}: {e}")
            g = self._groups()[gid]
            if g["state"].get("removed"):
                continue
            new += self._receive_relay(gid, g)
            owners = sorted({x["iid"] for x in mls.members(g["state"])})
            for tag in self._mls_tags(g["state"]):
                for owner in owners:
                    for k, _ in store.range("time", *prefix_range(tag_prefix(tag)), owner=owner):
                        e = store.entity(entity_of_key(k))
                        if not (e and e.live and e.type == SEALED) or self._seen(e.id):
                            continue
                        item = self._open_mls(g, gid, e.record, e.created, owner, e.id)
                        if item:
                            new.append(item)
            self._read_through(g)
            if not g.get("stuck") and self.unopened(gid):
                self.ask_resend(gid)  # (each sender at most once a day)
        self.save()
        return new

    def _read_through(self, g: dict):
        """Epochs passed through while catching up are kept until their messages were read:
        two read passes after we moved on (the first pass's selections may not have asked
        for their tags yet), then pruned down to the last KEEP_EPOCHS."""
        st = g["state"]
        passes = g["passes"] = g.get("passes", 0) + 1
        held = g.setdefault("held", {})
        for e in st["epochs"]:
            held.setdefault(e, passes)
        reading = {int(e) for e, p in held.items() if passes - p < 2}
        mls.prune_epochs(st, mls.KEEP_EPOCHS, unless=reading)
        g["held"] = {e: p for e, p in held.items() if e in st["epochs"]}

    # --- the relay (C.L.1, layer 3): group messages through the sequencer ---------------

    def set_group_archive(self, on: bool):
        """Also publish group messages that went by relay (the default): an
        archive past the relay's 7 days, and a copy for members who don't
        read it. Off: relayed messages are never published (like an inbox)."""
        self.st["group_archive"] = bool(on)
        self.save()

    def _relay(self, g: dict, item: dict) -> bool:
        """Post a message to the group's sequencer; False if it has no relay or is out of reach."""
        if g.get("relay") is False:
            return False
        try:
            self._seq_call(g, "relay", {"group": g["state"]["gid"], "data": encode(item)})
        except DMError as e:
            if "unknown request" in str(e):
                g["relay"] = False  # an older sequencer: publishing alone
            return False
        return True

    def _receive_relay(self, gid: str, g: dict) -> list[dict]:
        if g.get("relay") is False:
            return []
        new = []
        for _ in range(100):
            try:
                items = self._seq_call(g, "relayed", {"group": g["state"]["gid"], "after": g.get("relay_after", "")})
            except DMError as e:
                if "unknown request" in str(e):
                    g["relay"] = False
                else:
                    self.problems.append(f"group {g['name'] or gid[:8]}: {e}")
                return new
            for it in items:
                try:
                    rec = decode(it["data"])
                    ep = rec["seal"]["mls"]["epoch"]
                except (ValueError, KeyError, TypeError):
                    g["relay_after"] = it["cursor"]
                    continue
                if isinstance(ep, int) and ep > g["state"]["epoch"]:
                    # a commit we haven't applied yet: read on from here next time. Seen at two
                    # reads running, right after reading the sequencer to its end, the group
                    # has moved on without us
                    g["ahead"] = g.get("ahead", 0) + 1
                    if g["ahead"] >= 2 or g.get("failed") is not None:
                        self._stuck(gid, g)
                    return new
                g.pop("ahead", None)
                x = self._open_mls(g, gid, rec, it["at"])
                g["relay_after"] = it["cursor"]
                if x:
                    new.append(x)
            if len(items) < 100:
                g.pop("ahead", None)  # (read to the end, nothing beyond our epoch)
                return new
        return new

    def _open_mls(self, g: dict, gid: str, rec: dict, at: int, owner: bytes | None = None,
                  eid: bytes | None = None) -> dict | None:
        """Open a group message: published by `owner` (as entity `eid`), or
        relayed (then who sent it comes from the MLS leaf alone)."""
        msg, nonce, tag = (rec.get("seal") or {}).get("mls"), rec.get("nonce"), rec.get("tag")
        if not (isinstance(msg, dict) and isinstance(nonce, bytes) and isinstance(tag, bytes)
                and suites.readable(rec.get("suite", g.get("suite", SUITE)))):
            return None
        if owner is not None and self.items.marked("refs", message_id(owner, nonce)):
            self._see(eid)  # the relay brought it already
            return None
        aads = [_aad(g["state"]["gid"], nonce, tag)] + ([_aad(owner, nonce, tag)] if owner else [])  # (older: by sender)
        r, bad = None, False
        for aad in aads:
            try:
                r = mls.decrypt(g["state"], msg, aad)
            except mls.MLSError:
                bad = True
                continue
            bad = False
            break
        if bad or r is None:
            if eid is not None and owner is not None and (bad or self._too_old(g, msg)):
                # a message for an epoch we hold that won't open, or for one we no longer
                # hold: shown as not opened; its sender sends it again when asked (or once
                # this device is added back to the group)
                self._unopened(eid, gid, owner, b"", at, "keys" if bad else "expired")
                self._see(eid)
            return None
        st, leaf, pt = r
        who = st["epochs"][str(msg["epoch"])]["who"][str(leaf)]
        try:
            inner = decode(_unpad(pt))
        except ValueError:
            inner = None
        g["state"] = st
        ref = message_id(who[0], nonce)
        if eid is not None:
            self._see(eid)
        if (owner is not None and who[0] != owner) or not (isinstance(inner, dict)
                                                           and isinstance(inner.get("type"), str)):
            return None  # republished by someone else, or not a record
        self._take_wake(inner, who[0])
        mid = eid or ref
        if "resent" in inner:  # sent again for a device that couldn't read it: kept as the original
            rs = inner.pop("resent")
            if not self._resent_ok(rs, who[0], nonce):
                return None
            mid, at = rs["id"], rs["at"]
        g["last_at"] = max(g.get("last_at", 0), at)
        if self._remember(mid, gid, who[0], who[1], at, inner, ref=ref,
                          via="published" if eid is not None else "relay"):
            return self._last_kept
        return None

    @staticmethod
    def _too_old(g: dict, msg: dict) -> bool:
        held = [int(e) for e in g["state"]["epochs"]]
        return isinstance(msg.get("epoch"), int) and bool(held) and msg["epoch"] < min(held)

    def mls_groups(self) -> list[dict]:
        """[{"id", "name", "members": [iid], "epoch", "code"}]: "code" is the
        epoch authenticator's first bytes, for members to compare (a
        sequencer showing members different orders makes them differ)."""
        out = []
        for gid, g in self._groups().items():
            st = g["state"]
            if st.get("removed"):
                continue
            out.append({"id": gid, "name": g["name"], "members": sorted({x["iid"] for x in mls.members(st)}),
                        "epoch": st["epoch"], "code": st["auth"][:10].hex()})
        return out

    # --- upkeep in one call ---------------------------------------------------------------

    def sync(self, peers, backup: bool = False) -> list[dict]:
        """All of messaging's routine work, in order: this device's keys,
        history handed to it (transfer, box backup), one-time prekeys, new
        messages from `peers` (and our other devices' to them), groups (their
        sequencers, then upkeep), and with `backup` the history backup.
        Returns the new history items. A step that fails (a service out of
        reach) is noted in `problems` and the rest still run."""
        from .services import ServiceError
        from .transport import FetchError

        self.problems = []
        repo = self.repo
        if (repo.keys.get("wid") is None or repo.authority.box is None or repo.revoked or not repo.private_unlocked
                or not repo.box_trusted()):
            return []

        def step(name, fn, default=None):
            try:
                return fn()
            except (DMError, BoxError, ServiceError, FetchError, OSError) as e:
                self.problems.append(f"{name}: {e}")
                return default

        now, last = repo.clock(), self.st.get("synced_at")
        if last and now - last > AWAY_MS:
            # away a long time: the look-back reaches back to then (`_weeks`), but what was
            # only relayed (kept a week) or only in an inbox (30 days) may be gone. Said once.
            self.st["away"] = {"from": last, "to": now}
            self.want_history(last - GAP_MARGIN_MS, now)  # (what's gone from relays and inboxes: our other devices have it)
        step("device keys", self.ensure_devkeys)
        step("history transfer", self.import_transfer)
        step("history backup", self.restore)
        step("prekeys", lambda: self.replenish_prekeys() if self.due("prekeys") else 0)
        read = []
        new = step("messages", lambda: read.append(1) or self.receive(list(peers)), [])
        if read and not any(p.startswith("messages:") for p in self.problems) \
                and (not last or now - last >= SYNCED_GRAIN_MS):
            # (what was missed up to now has been looked for; kept to the hour, so an idle
            # sync leaves the state, and what's saved of it, unchanged)
            self.st["synced_at"] = now
        step("what this device keeps", self.keep)
        step("history from our other devices", self.fill_gaps)
        step("waiting messages", self.retry_outbox)
        step("groups", self.maintain_groups)
        step("wake-ups", self.watch)
        if backup:
            step("backup", self.backup)
        return new

    def selections(self, iid: bytes) -> list:
        """What a reader subscribes to of `iid` for messaging: its device
        keys and every tag it may write ours under (pairs, groups)."""
        from .sync import Selection

        tags = self.tags(iid) + self.group_selections().get(iid, [])
        return [Selection("time", time_prefix(DEVKEYS))] + [Selection("time", tag_prefix(t)) for t in sorted(set(tags))]

    # --- history on other devices (opt-in) -----------------------------------------------

    def transfer_history(self, wid: bytes, dbox: bytes) -> bytes | None:
        """(At grant time.) Seal our message history to a new device's delivery
        key, newest first up to a size limit."""
        items, size = [], 0
        for x in self.items.newest(5000, APP):
            if x["inner"]["type"] in (RESEND, MLS_REJOIN, UNOPENED):
                continue
            n = len(encode(x))
            if size + n > TRANSFER_MAX:
                break
            items.append(x)
            size += n
        if not items:
            return None
        return self.repo.create({"type": TRANSFER, "wid": wid,
                                 **seal_to_device("transfer", self.repo.iid, wid, dbox, items)})

    def import_transfer(self) -> int:
        """(New device.) Read a history transfer sealed to us, delete it, and
        rotate our delivery key (so the transfer can't be opened again)."""
        repo, wid, got, opened = self.repo, self.repo.keys.get("wid"), 0, False
        if wid is None:
            return 0
        for k, _ in repo.store.range("time", *prefix_range(time_prefix(TRANSFER)), owner=repo.iid):
            e = repo.store.entity(entity_of_key(k))
            if not (e and e.live and e.record.get("wid") == wid):
                continue
            opened = True
            r = e.record
            try:
                items = open_on_device("transfer", repo.iid, wid, repo.keys["dbox"], r)
            except (CryptoError, ValueError, KeyError):
                continue
            for x in items:
                if isinstance(x, dict) and isinstance(x.get("id"), bytes):
                    got += self._remember(x["id"], x["conv"], x["from"], x["wid"], x["at"], x["inner"], **_kept(x))
            ats = [x["at"] for x in items if isinstance(x, dict) and isinstance(x.get("at"), int)]
            if ats:
                self.want_history(0, min(ats))  # (a transfer holds only the newest: the rest from our devices)
            repo.box_keyring()  # absorb any keyring sealed to the old delivery key first
            repo.delete(e.id)
            repo.keys["dbox"] = hpke.xwing_generate()
            repo._save_keys()
            self.ensure_devkeys(force=True)
        if opened:
            self.save()
        return got

    # --- history between our own devices -----------------------------------------------------

    def keep(self) -> tuple[int, int]:
        """The private tier's items and images as this device's policy says (`coulomb.keep`). (items, images) dropped"""
        from .keep import keep_private

        return keep_private(self.repo.store, self.items, self.repo.clock())

    def want_history(self, lo: int, hi: int):
        """This device lacks history from [lo, hi) (it was away longer than
        messages wait for it; it's new, and its transfer held only the newest):
        asked of our other devices, which fill it in sealed to this device alone."""
        if hi <= lo:
            return
        merged: list[list[int]] = []
        for a, b in sorted([*self.st.get("gaps", []), [lo, hi]]):
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        self.st["gaps"] = sorted(merged, key=lambda g: -g[1])  # (the newest first)

    def fill_gaps(self) -> int:
        """Our devices' history, between them: fills sealed to this device
        read (then deleted, and its delivery key rotated, so they can't be
        opened again); what other devices asked of this one sent; this
        device's own ask kept up to date. Returns the items it gained."""
        repo, me, wid = self.repo, self.repo.iid, self.repo.keys.get("wid")
        if wid is None or repo.authority.box is None:
            return 0
        others = {w for w in self.devkeys(me) if w != wid}
        got = self._take_fills(wid, others)
        self._answer_asks(wid, others)
        self._keep_ask(wid, others)
        self.save()
        return got

    def _take_fills(self, wid: bytes, others: set[bytes]) -> int:
        repo, got, opened = self.repo, 0, False
        ask = self.st.get("ask")
        for k, _ in repo.store.range("time", *prefix_range(time_prefix(GAP_FILL)), owner=repo.iid):
            e = repo.store.entity(entity_of_key(k))
            if not (e and e.live and e.record.get("wid") == wid):
                continue
            opened = True
            try:
                fill = open_on_device("gap", repo.iid, wid, repo.keys["dbox"], e.record)
            except (CryptoError, ValueError, KeyError):
                fill = None  # (sealed to a delivery key rotated since: what it held came in another fill)
            if isinstance(fill, dict):
                for x in fill.get("items") or []:
                    if isinstance(x, dict) and isinstance(x.get("id"), bytes):
                        got += self._remember(x["id"], x["conv"], x["from"], x["wid"], x["at"], x["inner"],
                                              **_kept(x))
                frm, more = fill.get("from"), fill.get("more")
                if ask is not None and e.record.get("ask") == ask["id"] and isinstance(frm, bytes):
                    if isinstance(more, int):
                        cur = ask["next"].get(frm.hex())
                        ask["next"][frm.hex()] = more if cur is None else min(cur, more)
                    elif fill.get("last"):
                        ask["done"] = sorted({*ask["done"], frm.hex()})
            repo.delete(e.id)
        if opened:
            repo.box_keyring()  # (a keyring sealed to the old delivery key: taken first)
            repo.keys["dbox"] = hpke.xwing_generate()
            repo._save_keys()
            self.ensure_devkeys(force=True)
        if ask is not None and others and {w.hex() for w in others} <= set(ask["done"]):
            self.st["gaps"] = [g for g in self.st.get("gaps", []) if g[1] != ask["hi"]]
            ask["finished"] = True  # (every other device sent all it had of it)
        return got

    def _answer_asks(self, wid: bytes, others: set[bytes]):
        """What our other devices asked: this device's history in the range,
        newest first, sealed to the asking device's delivery key -- a few
        fills at most, the rest at its next ask. Asks of devices no longer
        ours, and fills for them, are deleted (by whichever device sees them)."""
        repo = self.repo
        for eid, a in repo.box.items(GAP_ASK):
            asker = a.get("wid")
            if asker == wid:
                continue
            if asker not in others:
                repo.box.delete(eid)
                continue
            aid, lo, hi, dbox = a.get("id"), a.get("lo"), a.get("hi"), a.get("dbox")
            nxt = a.get("next") if isinstance(a.get("next"), dict) else {}
            if not (isinstance(aid, bytes) and isinstance(lo, int) and isinstance(hi, int)
                    and isinstance(dbox, bytes)):
                continue
            if self.items.marked("gap-answered", aid) or wid.hex() in (a.get("done") or []):
                continue
            mine = nxt.get(wid.hex())
            for fill in self._fills(lo, mine if isinstance(mine, int) else hi):
                fill["from"] = wid
                repo.create({"type": GAP_FILL, "wid": asker, "ask": aid,
                             **seal_to_device("gap", repo.iid, asker, dbox, fill)})
            self.items.mark("gap-answered", aid)
        for k, _ in repo.store.range("time", *prefix_range(time_prefix(GAP_FILL)), owner=repo.iid):
            e = repo.store.entity(entity_of_key(k))
            if e and e.live and e.record.get("wid") not in others | {wid}:
                repo.delete(e.id)

    def _fills(self, lo: int, hi: int) -> list[dict]:
        """History in [lo, hi), newest first, in fills of up to TRANSFER_MAX
        (items of one `at` never split): {"items", "more": where the next
        starts} or {"items", "last": nothing older}. At least one."""
        skip = (RESET, RESEND, MLS_REJOIN, UNOPENED)
        fills, cur, size, at = [], [], 0, None
        for x in self.items.span(APP, lo, hi):
            if x["inner"]["type"] in skip:
                continue
            n = len(encode(x))
            if cur and size + n > TRANSFER_MAX and x["at"] != at:
                fills.append({"items": cur, "more": at})
                if len(fills) == GAP_CHUNKS:
                    return fills
                cur, size = [], 0
            cur.append(x)
            size, at = size + n, x["at"]
        fills.append({"items": cur, "last": True})
        return fills

    def _keep_ask(self, wid: bytes, others: set[bytes]):
        """This device's ask in the box, as things stand: its first gap, its
        current delivery key, where each device goes on from; none when
        there's nothing to ask (or no other device to ask it of)."""
        repo, ask = self.repo, self.st.get("ask")
        if not others:
            self.st.pop("gaps", None)  # (nothing holds what this device lacks)
        floor = self.items.floor()  # (nothing older than this device keeps is asked for)
        gaps = [[max(lo, floor), hi] for lo, hi in self.st.get("gaps") or []]
        gaps = [g for g in gaps if g[0] < g[1]]
        self.st["gaps"] = gaps
        want = None
        if gaps:
            lo, hi = gaps[0]
            same = ask is not None and not ask.get("finished") and ask["hi"] == hi  # (lo may have moved up)
            done = set(ask["done"]) if same else set()
            nxt = {w: n for w, n in ask["next"].items() if n > lo} if same else {}
            done |= {w for w, n in ask["next"].items() if n <= lo} if same else set()  # (nothing it'd send is kept)
            if same and {w.hex() for w in others} <= done:
                self.st["gaps"] = gaps[1:]
                ask["finished"] = True
                return self._keep_ask(wid, others)
            want = {"type": GAP_ASK, "wid": wid, "dbox": hpke.xwing_public(repo.keys["dbox"]), "lo": lo, "hi": hi,
                    "next": nxt, "done": sorted(done)}
            if same and all(ask.get(k) == want[k] for k in ("lo", "dbox", "next", "done")):
                return  # (unchanged: the devices that answered it don't again)
        if ask is not None and ask.get("eid") is not None:
            repo.box.delete(ask["eid"])
        if want is None:
            self.st.pop("ask", None)
            return
        want["id"] = os.urandom(16)
        eid = repo.box.put(want)
        self.st["ask"] = {k: want[k] for k in ("id", "lo", "hi", "dbox", "next", "done")} | {"eid": eid}

    def backup(self) -> int:
        """Write history not yet backed up to the box (C.B.7: any device of
        ours can read it; that trades away forward secrecy for history)."""
        n = 0
        while True:
            batch = self.items.unbacked(100, APP)
            if not batch:
                return n
            todo = [x for x in batch if x["inner"]["type"] not in (RESET, RESEND, MLS_REJOIN, UNOPENED)]
            if todo:
                eid = self.repo.box.put({"type": HISTORY, "items": todo})
                self.items.mark("merged", eid)  # (ours: nothing to merge back)
            self.items.set_backed([x["id"] for x in batch])
            n += len(todo)

    def restore(self) -> int:
        """Merge history backed up in the box."""
        got = 0
        for eid, r in self.repo.box.items(HISTORY):
            if self.items.marked("merged", eid):
                continue
            for x in r.get("items") or []:
                if isinstance(x, dict) and isinstance(x.get("id"), bytes) and \
                        self._remember(x["id"], x["conv"], x["from"], x["wid"], x["at"], x["inner"], **_kept(x)):
                    got += 1
            self.items.set_backed([x["id"] for x in r.get("items") or [] if isinstance(x, dict)
                                 and isinstance(x.get("id"), bytes)])
            self.items.mark("merged", eid)
        return got

