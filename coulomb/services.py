"""Live services (design C.B.9): small servers that add what static hosting
can't, each optional, each with the static tier as its fallback.

  * Inbox (the identity's own): delivery without publishing. Items are
    HPKE-sealed to the identity's box key ("sealed sender": the inbox
    never learns who sent one), kept until every active device of the
    identity acknowledged them, or 30 days. Contacts submit with a token;
    strangers are rate-limited and shown as message requests.
  * Prekeys (the identity's own): hands out each one-time prekey pair
    once, for full forward secrecy of first messages.
  * Witness (the reader's own): signed, timestamped observations of an
    identity's authority as served at a location, for first contact.

  * Sequencer (chosen by a group's creator): one agreed order of an MLS
    group's commits (`coulomb.mls`). It sees only ciphertext and a group
    id. Posts are signed with the group's posting key, which members derive
    from the epoch (a commit names the next one, so removed members can't
    post); fetches may use any key the group had. Each entry is signed with
    the sequencer's key over (group, seq, hash chain), so a member can show
    what it was told.

Wire: an HTTP POST of cbor {"op", "args"} (plus "iid", "wid", "at",
"nonce", "sig" when a device signs it: domain "service-request"); the
answer is cbor {"result", "sig"} signed by the service key over {"op",
"req": SHA-256(request), "result"} (domain "service-response"), or
{"error"}. Clients check the answer with the key the identity's authority
lists (or, for a witness, the key the reader configured).
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar

from . import chacha
from .codec import decode, encode
from .crypto import CryptoError, SigningKey, verify_struct
from .hpke import hkdf
from .identity import EVERY_LOCATION, VerifiedAuthority, verify_identity
from .ids import is_oid
from .kv import KV, MemoryKV
from .store import Store
from .transport import FetchError, http_request, public_request

MAX_REQUEST = 1024 * 1024
CLOCK_SKEW_MS = 5 * 60 * 1000
INBOX_TTL_MS = 30 * 86400 * 1000
INBOX_ITEM_MAX = 400 * 1024
INBOX_ITEMS_MAX = 10_000
RELAY_TTL_MS = 120 * 1000  # a sealed note between two of an identity's devices waits this long
RELAY_MAX = 64  # notes waiting for one device
STRANGERS_PER_HOUR = 20
PREKEYS_PER_DEVICE = 200
CLAIMS_PER_MINUTE = 30
SEQ_GROUPS_MAX = 10_000
SEQ_ENTRIES_MAX = 1000  # per group: older entries are dropped (a member that far behind rejoins)
SEQ_ENTRY_MAX = 512 * 1024
SEQ_FETCH_MAX = 100
TENANTS_MAX = 10_000  # identities one inbox or prekey service takes by default
RELAY_TTL_MS = 7 * 86400 * 1000  # a relayed group message is kept this long (C.L.1, layer 3)
RELAY_ITEM_MAX = 256 * 1024
RELAY_ITEMS_MAX = 10_000  # per group
ROOMS_MAX = 10_000  # public rooms one sequencer keeps a log for
ROOM_ENTRIES_MAX = 5000  # per room: older pointers are dropped (the messages stay on their authors' sites)
ROOM_POSTS_PER_MINUTE = 120  # per room
ROOM_FETCH_MAX = 500
ROOM_LIST_MAX = 200
WATCH_TTL_MS = 30 * 86400 * 1000  # a registered wake token lasts this long unless renewed
WATCHERS_MAX = 64  # wake tokens per inbox device or sequencer group
WAKE_EVERY_MS = 2000  # wake-ups to one token closer together than this are merged
WAIT_MAX_MS = 30_000  # longest long-poll


class ServiceError(Exception):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def _h(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


# --- client side ------------------------------------------------------------------------


class HttpNet:
    """POST cbor to a service URL."""

    def __init__(self, timeout: float = 15, allow=None):
        """`allow(url)`: whether to call there (and follow redirects there)."""
        self.timeout, self.allow = timeout, allow

    def __call__(self, url: str, body: bytes) -> bytes:
        if self.allow and not self.allow(url):
            raise FetchError(f"{url}: not allowed from here")
        status, data = http_request("POST", url, {"Content-Type": "application/cbor"}, body, self.timeout,
                                    allow=self.allow)
        if status != 200:
            raise FetchError(f"{url}: HTTP {status}")
        return data


class LocalNet:
    """Services in this process, by URL (tests, a single-machine setup). A
    URL mapped to None is unreachable."""

    def __init__(self, services: dict | None = None):
        self.services = dict(services or {})

    def __call__(self, url: str, body: bytes) -> bytes:
        svc = self.services.get(url)
        if svc is None:
            raise FetchError(f"{url}: unreachable")
        return svc.handle(body)


def signed(device: SigningKey, iid: bytes, wid: bytes, op: str, args: dict, at: int | None = None) -> dict:
    """A device-signed request body."""
    body = {"op": op, "args": args, "iid": iid, "wid": wid, "at": now_ms() if at is None else at,
            "nonce": os.urandom(16)}
    return device.sign_struct("service-request", body)


def signed_by(key: SigningKey, op: str, args: dict, at: int | None = None) -> dict:
    """A request signed by a key that isn't a device's (a group's posting key)."""
    body = {"op": op, "args": args, "at": now_ms() if at is None else at, "nonce": os.urandom(16)}
    return key.sign_struct("service-request", body)


def call(net, service: dict, op: str, args: dict | None = None, signer: tuple | None = None):
    """Call `op` on `service` ({"url", "key"}); signer: (device key, iid, wid[,
    time in ms: the device's clock]), or (a group's posting key, time in ms).
    Raises ServiceError (the service said no) or FetchError (unreachable)."""
    if signer and len(signer) == 2:
        req = signed_by(signer[0], op, args or {}, signer[1])
    elif signer:
        device, iid, wid, *at = signer
        req = signed(device, iid, wid, op, args or {}, at[0] if at else None)
    else:
        req = {"op": op, "args": args or {}}
    body = encode(req)
    resp = decode(net(service["url"], body))
    if not isinstance(resp, dict):
        raise ServiceError("malformed answer")
    if "error" in resp:
        raise ServiceError(str(resp["error"]))
    if not verify_struct(service["key"], "service-response", {"op": op, "req": _h(body), "result": resp.get("result"),
                                                              "sig": resp.get("sig")}):
        raise ServiceError("the answer isn't signed by the service's key")
    return resp["result"]


# --- server side ------------------------------------------------------------------------


def op(fn):
    """Mark a service's method as an op its clients may call (by its name)."""
    fn.service_op = True
    return fn


_last = threading.local()


def took_op() -> str:
    """The op the last request handled on this thread asked for ("other": none it knows); cleared."""
    op, _last.op = getattr(_last, "op", None) or "other", None
    return op


class Service:
    """A service: `handle(request bytes) -> answer bytes`. Its state is in a
    key-value store (`coulomb.kv`, C.L.2), in small keys, so several
    processes can share one store; the default keeps it in memory."""

    kind = ""
    ops: ClassVar[dict[str, str]] = {}  # op -> method name: those marked @op, its own and inherited

    def __init_subclass__(cls, **kw):
        super().__init_subclass__(**kw)
        cls.ops = {n: n for n in dir(cls) if getattr(getattr(cls, n, None), "service_op", False)}
    max_request = MAX_REQUEST

    def __init__(self, key: SigningKey, kv: KV | None = None, clock: Callable[[], int] = now_ms, net=None):
        self.key, self.clock = key, clock
        self.kv = kv if kv is not None else MemoryKV(clock)
        self.net = net  # for calling other services (wake-ups); HTTP by default

    def _wake_all(self, ns: str, prefix: str):
        """Wake every device registered under `prefix` (best effort: a wake-up
        only makes a device sync sooner)."""
        net = self.net or HttpNet(timeout=3)
        for _, w in self.kv.scanc(ns, prefix):
            try:
                call(net, {"url": w["url"], "key": w["key"]}, "wake", {"token": w["token"]})
            except (ServiceError, FetchError, OSError, ValueError, KeyError, TypeError):
                pass

    def _watch(self, ns: str, prefix: str, wake, replaces=None, most: int = 0) -> bool:
        """Register a wake token ({"url", "key", "token"} of a push service);
        `replaces`: the device's earlier token, dropped (it changed channel)."""
        if not (isinstance(wake, dict) and set(wake) == {"url", "key", "token"} and isinstance(wake["url"], str)
                and len(wake["url"]) < 400 and isinstance(wake["key"], bytes) and isinstance(wake["token"], bytes)
                and len(wake["token"]) < 512):
            raise ServiceError("bad wake token")
        key = prefix + _h(wake["token"]).hex()
        if isinstance(replaces, bytes) and replaces != wake["token"]:
            self.kv.delete(ns, prefix + _h(replaces).hex())
        if self.kv.get(ns, key) is None and self.kv.count(ns, prefix) >= (most or WATCHERS_MAX):
            raise ServiceError("too many wake tokens")
        self.kv.putc(ns, key, wake, WATCH_TTL_MS)
        return True

    @property
    def public(self) -> dict:
        return {"kind": self.kind, "key": self.key.public}

    def handle(self, body: bytes) -> bytes:
        op = None
        try:
            if len(body) > self.max_request:
                raise ServiceError("request too large")
            req = decode(body)
            if not (isinstance(req, dict) and req.get("op") in self.ops and isinstance(req.get("args"), dict)):
                raise ServiceError("unknown request")
            op = req["op"]
            result = getattr(self, self.ops[op])(req)
        except ServiceError as e:
            return encode({"error": str(e)})
        except (ValueError, KeyError, TypeError, CryptoError) as e:
            return encode({"error": f"bad request: {e}"})
        finally:
            _last.op = op  # (once the op is done: the calls it made itself were counted before)
        return encode({"result": result,
                       "sig": self.key.sign("service-response", {"op": req["op"], "req": _h(body), "result": result})})

    def _fresh(self, req: dict):
        """Replay protection for signed requests: a recent time, a new nonce
        (claimed in the store, so it holds across processes)."""
        now, nonce = self.clock(), req.get("nonce")
        if not isinstance(req.get("at"), int) or abs(now - req["at"]) > CLOCK_SKEW_MS:
            raise ServiceError("request time is off (check the device clock)")
        if not isinstance(nonce, bytes) or not self.kv.add("nonces", nonce.hex(), b"", 2 * CLOCK_SKEW_MS):
            raise ServiceError("replayed request")


class Visitors:
    """For a service anyone may use: a device-signed request from any
    identity, checked against its authority, fetched from the locations the
    request names (`args["locations"]`) and kept a while (C.X.11)."""

    VISITOR_TTL_MS = 600_000

    def visitor(self, req: dict) -> tuple[bytes, bytes, VerifiedAuthority]:
        """(identity, wid, its authority) of the active device that signed `req`."""
        from .sync import SyncError, fetch_identity

        iid, locs = req.get("iid"), req["args"].get("locations")
        if not (isinstance(iid, bytes) and isinstance(locs, list) and 0 < len(locs) <= 4
                and all(isinstance(u, str) and len(u) < 400 for u in locs)):
            raise ServiceError("say who you are: your identity and its locations")
        cache = self.__dict__.setdefault("_visitors", {})
        got = cache.get(iid)
        if got is None or self.clock() - got[1] > self.VISITOR_TTL_MS or req.get("wid") not in got[0].writers:
            try:
                auth, _ = fetch_identity(Store(":memory:", owner=iid), iid, locs, self.fetcher, keep_file=False)
            except SyncError as e:
                raise ServiceError(f"can't verify the identity: {e}") from None
            if len(cache) > 10_000:
                cache.clear()
            cache[iid] = got = (auth, self.clock())
        grant = got[0].writers.get(req.get("wid")) or {}
        key = grant.get("device") if grant.get("end") is None else None
        if key is None or not verify_struct(key, "service-request", req):
            raise ServiceError("not signed by an active device of this identity")
        self._fresh(req)
        return iid, req["wid"], got[0]


@dataclass
class RoleContext:
    """What a role is made with (`make_roles`): the server's key, the store
    its roles share, its clock, how to call other services, how to fetch
    sites, and its public address."""

    key: SigningKey
    kv: KV
    clock: Callable[[], int]
    net: object
    fetcher: object
    public_url: str


_ROLES: dict[str, Callable[[RoleContext], Service]] = {}


def register_role(name: str, factory: Callable[[RoleContext], Service]):
    """A part's own live service, served at /<name> by a server that names it
    (`coulomb-serve --roles all,<name>`). Its name is a part's service kind
    ("nearby.presence"), as identities list it (C.X.11)."""
    from .identity import PART_SERVICE

    if not PART_SERVICE.fullmatch(name):
        raise ValueError(f"a part's role is named part.service: {name!r}")
    _ROLES[name] = factory


def role(name: str) -> Callable[[RoleContext], Service] | None:
    """A registered role, or one a part's package declares (entry points, group "coulomb.roles")."""
    if name not in _ROLES:
        from importlib.metadata import entry_points

        for ep in entry_points(group="coulomb.roles"):
            if ep.name == name:
                register_role(name, ep.load())
    return _ROLES.get(name)


class IdentityService(Service):
    """An identity's own service (its inbox, its prekeys), for any number of
    identities. Each is a tenant: configured by the operator (`tenants`), or
    enrolled by one of its devices (`enroll`) once its authority lists this
    service, when the service is `open` or `admits` it (an identity with a
    site on this server's content host: its invite listed these services).
    Device-signed requests are
    checked against the tenant's authority, fetched from its locations and
    kept monotonic (the highest version seen is stored)."""

    def __init__(self, key: SigningKey, fetcher, kv: KV | None = None, clock: Callable[[], int] = now_ms,
                 tenants=(), open: bool = False, max_tenants: int = TENANTS_MAX, net=None):
        super().__init__(key, kv, clock, net)
        self.fetcher, self.open, self.max_tenants = fetcher, open, max_tenants
        # Identities that may enroll without `open` (serve.make_roles: those with a site on the
        # content host beside it, whose invite handed out these services). None: only tenants.
        self.admits: Callable[[bytes], bool] | None = None
        self._auth: dict[bytes, tuple[VerifiedAuthority, None]] = {}
        for iid, locs in tenants:
            cur = self.kv.getc("tenants", iid.hex()) or {}
            self.kv.putc("tenants", iid.hex(), {**cur, "locations": list(locs)})

    def ns(self, iid: bytes) -> str:
        return f"{self.kind}/{iid.hex()}"

    def tenant(self, iid) -> dict:
        t = self.kv.getc("tenants", iid.hex()) if isinstance(iid, bytes) else None
        if t is None:
            raise ServiceError("not enrolled here (enroll first)")
        return t

    def _fetch(self, iid: bytes, locations, store: Store, seen) -> VerifiedAuthority:
        from .sync import SyncError, fetch_identity

        try:
            auth, _ = fetch_identity(store, iid, locations, self.fetcher, keep_file=False)
        except SyncError as e:
            raise ServiceError(f"can't verify the identity: {e}") from None
        if seen and [auth.gen, auth.rev] < list(seen):
            raise ServiceError("the identity's locations serve an older version than seen before")
        return auth

    def authority(self, iid: bytes, refresh: bool = False) -> VerifiedAuthority:
        cached = self._auth.get(iid)
        if cached is not None and not refresh:
            return cached[0]
        t = self.tenant(iid)
        store = Store(":memory:", owner=iid)  # (fresh: requests come on many threads; `seen` guards rollback)
        try:
            auth = self._fetch(iid, t["locations"], store, t.get("seen"))
        except ServiceError:
            if cached is None:
                raise
            auth = cached[0]
        if [auth.gen, auth.rev] != t.get("seen"):
            self.kv.putc("tenants", iid.hex(), {**t, "seen": [auth.gen, auth.rev]})
        self._auth[iid] = (auth, None)
        return auth

    def devices(self, iid: bytes) -> dict[bytes, bytes]:
        """{wid: device key} of the identity's active devices."""
        return {w: g["device"] for w, g in self.authority(iid).writers.items()
                if g.get("end") is None and g.get("device")}

    def device_of(self, req: dict) -> tuple[bytes, bytes]:
        """(identity, wid) of the tenant's active device that signed `req`."""
        iid = req.get("iid")
        key = self.devices(iid).get(req.get("wid"))
        if key is None:  # a device granted since we last looked?
            self.authority(iid, refresh=True)
            key = self.devices(iid).get(req.get("wid"))
        if key is None:
            raise ServiceError("not an active device of this identity")
        if not verify_struct(key, "service-request", req):
            raise ServiceError("bad request signature")
        self._fresh(req)
        return iid, req["wid"]

    @op
    def enroll(self, req):
        """A device enrolls its identity: the authority (fetched from the
        given locations) must list this service, by kind and key."""
        iid, locs = req.get("iid"), req["args"].get("locations")
        if not (isinstance(iid, bytes) and isinstance(locs, list) and 0 < len(locs) <= 8
                and all(isinstance(u, str) and len(u) < 400 for u in locs)):
            raise ServiceError("bad enrollment")
        known = self.kv.getc("tenants", iid.hex())
        if known is None and not self.open and not (self.admits is not None and self.admits(iid)):
            raise ServiceError("this service doesn't take new identities")
        if known is None and self.kv.count("tenants") >= self.max_tenants:
            raise ServiceError("this service is full")
        store = Store(":memory:", owner=iid)
        auth = self._fetch(iid, locs, store, (known or {}).get("seen"))
        if not any(s.get("kind") == self.kind and s.get("key") == self.key.public for s in auth.services):
            raise ServiceError("the identity doesn't list this service")
        dev = {w: g["device"] for w, g in auth.writers.items() if g.get("end") is None and g.get("device")}
        key = dev.get(req.get("wid"))
        if key is None or not verify_struct(key, "service-request", req):
            raise ServiceError("not signed by an active device of this identity")
        self._fresh(req)
        self.kv.putc("tenants", iid.hex(), {"locations": locs, "seen": [auth.gen, auth.rev]})
        self._auth[iid] = (auth, None)
        return True


class Inbox(IdentityService):
    """Keys (per tenant): "i/<id>" an item (expires after INBOX_TTL_MS),
    "t/<hash>" a delivery token, "strangers" recent unknown submissions,
    "p/<wid>/<id>" a note for one device from another of the identity's
    (`relay`: sealed between them, gone once collected or after
    RELAY_TTL_MS: a search asked of another device, its answer)."""

    kind = "inbox"

    @op
    def relay(self, req):
        """One of the identity's devices leaves a note for another (woken for it)."""
        iid, wid = self.device_of(req)
        to, data = req["args"].get("to"), req["args"].get("data")
        if not isinstance(data, bytes) or len(data) > INBOX_ITEM_MAX:
            raise ServiceError("bad note")
        if to not in self.devices(iid):
            raise ServiceError("not an active device of this identity")
        ns, prefix = self.ns(iid), f"p/{to.hex()}/"
        if self.kv.count(ns, prefix) >= RELAY_MAX:
            raise ServiceError("that device has too many notes waiting")
        self.kv.putc(ns, prefix + os.urandom(8).hex(), {"from": wid, "data": data, "at": self.clock()}, RELAY_TTL_MS)
        self._wake_all(ns, f"w/{to.hex()}/")
        return True

    @op
    def collect(self, req):
        """The notes left for the calling device (each given once)."""
        iid, wid = self.device_of(req)
        ns, out = self.ns(iid), []
        for k, v in self.kv.scanc(ns, f"p/{wid.hex()}/"):
            if self.kv.delete(ns, k):
                out.append({"from": v["from"], "data": v["data"], "at": v["at"]})
        return sorted(out, key=lambda x: x["at"])

    @op
    def watch(self, req):
        """A device registers its wake token: woken at each new item."""
        iid, wid = self.device_of(req)
        return self._watch(self.ns(iid), f"w/{wid.hex()}/", req["args"].get("wake"), req["args"].get("replaces"))

    def items(self, iid: bytes) -> dict[str, dict]:
        """{id hex: item} waiting for `iid`'s devices (for operators and tests)."""
        return {k[2:]: v for k, v in self.kv.scanc(self.ns(iid), "i/")}

    @op
    def submit(self, req):
        a = req["args"]
        to, data = a.get("to"), a.get("item")
        if not isinstance(data, bytes) or len(data) > INBOX_ITEM_MAX:
            raise ServiceError("bad item")
        self.tenant(to)
        ns, now, trusted = self.ns(to), self.clock(), False
        if "sig" in req:  # one of the identity's own devices (its own copy)
            if self.device_of(req)[0] != to:
                raise ServiceError("not a device of that identity")
            trusted = True
        tok = a.get("token")
        if isinstance(tok, bytes) and self.kv.get(ns, "t/" + _h(tok).hex()) is not None:
            trusted = True
        if not trusted:
            recent = [t for t in self.kv.getc(ns, "strangers", []) if now - t < 3600 * 1000]
            if len(recent) >= STRANGERS_PER_HOUR:
                from . import metrics

                metrics.limited("mailbox.strangers")
                raise ServiceError("too many messages from unknown senders; try again later")
            self.kv.putc(ns, "strangers", [*recent, now])
        mod = getattr(self, "moderation", None)  # (its "inbox.items" limit, where staff set limits: C.Q.9)
        most = mod.limits.value(to, "inbox.items") if mod is not None else INBOX_ITEMS_MAX
        if most != "unlimited" and self.kv.count(ns, "i/") >= most:
            raise ServiceError("inbox full")
        item_id, secret = _h(data), os.urandom(16)
        self.kv.putc(ns, "i/" + item_id.hex(), {"id": item_id, "data": data, "at": now, "request": not trusted,
                                                "acked": [], "unsend": _h(secret)}, INBOX_TTL_MS)
        self._wake_all(ns, "w/")
        return {"id": item_id, "unsend": secret}

    @op
    def fetch(self, req):
        iid, wid = self.device_of(req)
        return [{"id": it["id"], "data": it["data"], "at": it["at"], "request": it["request"]}
                for it in sorted(self.items(iid).values(), key=lambda x: x["at"]) if wid not in it["acked"]]

    @op
    def ack(self, req):
        iid, wid = self.device_of(req)
        ns, active, now, gone = self.ns(iid), set(self.devices(iid)), self.clock(), 0
        for i in req["args"].get("ids") or []:
            it = self.kv.getc(ns, "i/" + i.hex()) if isinstance(i, bytes) else None
            if it is None:
                continue
            if wid not in it["acked"]:
                it["acked"].append(wid)
            if active <= set(it["acked"]):
                gone += self.kv.delete(ns, "i/" + i.hex())
            else:
                self.kv.putc(ns, "i/" + i.hex(), it, max(1, INBOX_TTL_MS - (now - it["at"])))
        return {"deleted": gone}

    @op
    def unsend(self, req):
        a = req["args"]
        self.tenant(a.get("to"))
        ns, key = self.ns(a["to"]), "i/" + a["id"].hex()
        it = self.kv.getc(ns, key)
        if it is None or not isinstance(a.get("secret"), bytes) or _h(a["secret"]) != it["unsend"]:
            return {"deleted": False}  # (already fetched by every device, or never here)
        if it["acked"]:
            return {"deleted": False}  # a device already has it
        return {"deleted": self.kv.delete(ns, key)}

    @op
    def add_token(self, req):
        iid, _ = self.device_of(req)
        tok = req["args"]["token"]
        if not isinstance(tok, bytes) or len(tok) < 16:
            raise ServiceError("bad token")
        self.kv.putc(self.ns(iid), "t/" + _h(tok).hex(), self.clock())
        return True

    @op
    def revoke_token(self, req):
        iid, _ = self.device_of(req)
        self.kv.delete(self.ns(iid), "t/" + _h(req["args"]["token"]).hex())
        return True


class Prekeys(IdentityService):
    """Keys (per tenant): "k/<wid>/<n>" one one-time prekey pair each (a claim
    deletes it, and only the deleter gets it), "n/<wid>" the next n,
    "claims" recent claim times."""

    kind = "prekeys"

    def keys(self, iid: bytes, wid: bytes) -> list[tuple[str, dict]]:
        return self.kv.scanc(self.ns(iid), f"k/{wid.hex()}/")

    @op
    def upload(self, req):
        iid, wid = self.device_of(req)
        dev, ns = self.devices(iid)[wid], self.ns(iid)
        have = self.kv.count(ns, f"k/{wid.hex()}/")
        n = self.kv.getc(ns, "n/" + wid.hex(), 0)
        for k in req["args"].get("keys") or []:
            if not (isinstance(k, dict) and k.get("wid") == wid and verify_struct(dev, "onetime-prekey", k)):
                raise ServiceError("a prekey isn't signed by this device")
            if have < PREKEYS_PER_DEVICE:
                self.kv.putc(ns, f"k/{wid.hex()}/{n:012d}", k)
                n, have = n + 1, have + 1
        self.kv.putc(ns, "n/" + wid.hex(), n)
        return have

    @op
    def count(self, req):
        iid, wid = self.device_of(req)
        return self.kv.count(self.ns(iid), f"k/{wid.hex()}/")

    @op
    def claim(self, req):
        a = req["args"]
        iid, wid = a.get("iid"), a.get("wid")
        self.tenant(iid)
        if not isinstance(wid, bytes):
            raise ServiceError("bad device id")
        ns, now = self.ns(iid), self.clock()
        recent = [t for t in self.kv.getc(ns, "claims", []) if now - t < 60_000]
        if len(recent) >= CLAIMS_PER_MINUTE:
            from . import metrics

            metrics.limited("claims")
            raise ServiceError("too many claims; try again later")
        self.kv.putc(ns, "claims", [*recent, now])
        for _ in range(8):
            first = self.kv.scan(ns, f"k/{wid.hex()}/", limit=1)
            if not first:
                return None  # out: the sender uses the signed prekeys
            if self.kv.delete(ns, first[0][0]):
                return decode(first[0][1])
        return None


class Witness(Service):
    """The reader's witness: fetches an identity from a location, verifies it
    (monotonically: a rollback or a conflicting state is refused and
    remembered), and signs what it saw."""

    kind = "witness"

    def __init__(self, key: SigningKey, fetcher, kv: KV | None = None, clock: Callable[[], int] = now_ms):
        super().__init__(key, kv, clock)
        self.fetcher = fetcher
        self.store = Store(":memory:")

    @op
    def observe(self, req):
        from .sync import SyncError, fetch_identity

        a = req["args"]
        iid, loc = a.get("iid"), a.get("location")
        if not (isinstance(iid, bytes) and isinstance(loc, str)):
            raise ServiceError("bad request")
        try:
            auth, base = fetch_identity(self.store, iid, [loc], self.fetcher, keep_file=False)
        except SyncError as e:
            raise ServiceError(f"no valid identity there: {e}") from None
        if base != loc:
            raise ServiceError("that location didn't serve it")
        return observation(auth, loc, self.clock())


class Push(Service):
    """Wake-ups (design C.L.1, layer 1). It stores nothing about anyone:

      * `register(channel)` returns a wake token, the channel sealed under a
        key only this service has. Channels: {"kind": "mailbox", "id": 16
        random bytes} (the device long-polls `wait`), {"kind": "webhook",
        "url"} (a server gets an empty POST), and platform push (`add`: Web
        Push, APNs, FCM; see platform_push), so a phone or a browser is
        woken without holding a connection.
      * `wake(token)` opens the token and pokes the channel; for channels
        that cost something per delivery, wake-ups closer together than
        WAKE_EVERY_MS are merged (a mailbox just stays flagged).
      * `wait(id, timeout)` returns True once the mailbox was woken.

    A wake-up carries no content and no authority: a device that gets one
    runs an ordinary verified sync. Whoever holds a token can wake that
    device (that's the point), and learns nothing else from it. Mailbox
    flags and the merge window are the only state, short-lived, in the
    store (so several processes can share them)."""

    kind = "push"
    NS = "push"

    def __init__(self, key: SigningKey, kv: KV | None = None, clock: Callable[[], int] = now_ms, net=None,
                 sleep: Callable[[float], None] = time.sleep):
        super().__init__(key, kv, clock, net)
        self.sleep = sleep
        self.wait_max_ms = WAIT_MAX_MS  # (the longest `wait` holds a request: shorter where waiting is billed)
        self._k = hkdf(key.seed, b"coulomb-push-token/v1")
        self.dispatch: dict[str, Callable[[dict], None]] = {"mailbox": self._mailbox, "webhook": self._webhook}
        # (in the same process: told each mailbox woken, e.g. the web front end's signed-in accounts)
        self.on_mailbox: list[Callable[[bytes], None]] = []
        self.platforms: dict = {}  # kind -> sender (platform_push)

    def add(self, sender):
        """Wake devices through a platform: a sender has `kind`, `valid(channel)`, `send(channel)`."""
        self.platforms[sender.kind] = sender

        def send(ch, sender=sender):
            try:
                sender.send(ch)
            except Exception:  # noqa: BLE001,S110 -- gone or unreachable: the device syncs when it next runs
                pass

        self.dispatch[sender.kind] = send

    @op
    def register(self, req):
        ch = req["args"].get("channel")
        ok = isinstance(ch, dict) and ch.get("kind") in self.dispatch and (
            (ch["kind"] == "mailbox" and set(ch) == {"kind", "id"} and isinstance(ch["id"], bytes)
             and len(ch["id"]) == 16)
            or (ch["kind"] == "webhook" and set(ch) == {"kind", "url"} and isinstance(ch["url"], str)
                and ch["url"].startswith("https://") and len(ch["url"]) < 400)
            or (ch["kind"] in self.platforms and self.platforms[ch["kind"]].valid(ch))
            or ch["kind"] not in ("mailbox", "webhook", *self.platforms))
        if not ok or len(encode(ch)) > 400:
            raise ServiceError("bad channel")
        nonce = os.urandom(12)
        return nonce + chacha.seal(self._k, nonce, encode(ch), b"coulomb-push-token")

    @op
    def wake(self, req):
        tok = req["args"].get("token")
        if not isinstance(tok, bytes) or len(tok) < 13:
            raise ServiceError("bad token")
        try:
            ch = decode(chacha.open(self._k, tok[:12], tok[12:], b"coulomb-push-token"))
        except (CryptoError, ValueError):
            raise ServiceError("not a token of this service") from None
        # A mailbox flag is set again at no cost, so every wake-up counts (merging
        # could drop one that came just after the device took the last). Other
        # channels cost something per delivery: those within WAKE_EVERY_MS merge.
        if ch["kind"] != "mailbox" and not self.kv.add(self.NS, "r/" + _h(tok).hex(), b"", WAKE_EVERY_MS):
            return False
        self.dispatch[ch["kind"]](ch)
        return True

    def _mailbox(self, ch: dict):
        self.kv.put(self.NS, "m/" + ch["id"].hex(), b"", 2 * WAIT_MAX_MS)
        for f in list(self.on_mailbox):
            try:
                f(ch["id"])
            except Exception:  # noqa: BLE001,S110 -- a listener's trouble isn't the waker's
                pass

    def _webhook(self, ch: dict):
        try:
            public_request("POST", ch["url"], {"Content-Type": "application/cbor"}, encode({"t": "coulomb.wake"}), 3)
        except (FetchError, OSError):
            pass

    @op
    def wait(self, req):
        a = req["args"]
        mid, timeout = a.get("id"), a.get("timeout", 0)
        if not (isinstance(mid, bytes) and len(mid) == 16 and isinstance(timeout, int)):
            raise ServiceError("bad request")
        if timeout > 0:
            from . import metrics

            metrics.waiting()
        end = self.clock() + max(0, min(timeout, self.wait_max_ms))
        while True:
            if self.kv.delete(self.NS, "m/" + mid.hex()):
                return True
            if self.clock() >= end:
                return False
            self.sleep(0.25)


class Sequencer(Service):
    """One agreed order of each group's handshake messages. `post` is a
    compare-and-swap on the group's head: a commit made from an older
    state is refused, and its author fetches, applies and tries again.
    Keys: "g/<group>" the group (posting keys, head, chain), "e/<group>/<seq>"
    its entries; the next entry is claimed with `add`, so racing posts
    can't both win even across processes."""

    kind = "sequencer"
    NS = "sequencer"

    # Public rooms (design C.O): one agreed order of a room's messages, as
    # pointers. A message is a public record in its author's repository; a
    # pointer says which (`item`, whose id names its owner) and where its
    # author's site is (`loc`). Readers fetch and verify the record there, so
    # a pointer proves nothing by itself: posting one needs no signature
    # (a bad one points at nothing). Entries are signed and hash-chained
    # like a group's, so readers can tell if they're shown different orders.

    # Keys: "RH/<h>" a room's head (and where its owner's site is, once the
    # room record itself is pointed at), "RE/<h>/<seq>" its entries,
    # "RW/<h>/" its watchers; <h> is a hash of the room id.

    def _room(self, a: dict) -> tuple[bytes, str]:
        room = a.get("room")
        if not is_oid(room):
            raise ServiceError("bad room id")
        return room, _h(room)[:16].hex()

    mod = None  # this server's moderation (coulomb.moderation): rooms and items it doesn't carry

    def _carried(self, room: bytes, item: bytes | None = None):
        if self.mod is not None and (self.mod.withheld_room(room) or
                                     (item is not None and self.mod.withheld_object(item))):
            raise ServiceError("not available on this server")

    @op
    def room_post(self, req):
        a = req["args"]
        room, rh = self._room(a)
        item, loc = a.get("item"), a.get("loc")
        if not is_oid(item) or not (isinstance(loc, str) and loc.startswith(("https://", "http://"))
                                    and len(loc) < 400):
            raise ServiceError("bad pointer")
        self._carried(room, item)
        now = self.clock()
        r = self.kv.getc(self.NS, "RH/" + rh)
        if r is None:
            if self.kv.count(self.NS, "RH/") >= ROOMS_MAX:
                raise ServiceError("this sequencer is full")
            r = {"room": room, "head": 0, "base": 0, "chain": bytes(32), "minute": 0, "n": 0, "locs": [], "at": 0}
        minute = now // 60_000
        if r["minute"] == minute and r["n"] >= ROOM_POSTS_PER_MINUTE:
            raise ServiceError("this room is busy; try again in a minute")
        if self.mod is not None:  # (and each poster's own, across rooms: "room.posts", C.Q.9)
            from .ids import owner_of
            from .limits import LimitError

            try:
                self.mod.limits.take(owner_of(item), "room.posts")
            except LimitError:
                raise ServiceError("you've posted a lot just now; try again in a minute") from None
        r["minute"], r["n"] = minute, (r["n"] + 1 if r["minute"] == minute else 1)
        head = r["head"]
        h = _h(encode({"item": item, "loc": loc}))
        chain = _h(r["chain"] + h)
        entry = self.key.sign_struct("room-entry", {"room": room, "seq": head + 1, "item": item, "loc": loc,
                                                    "chain": chain, "at": now})
        if not self.kv.addc(self.NS, f"RE/{rh}/{head + 1:012d}", entry):
            raise ServiceError("busy; try again")
        r["head"], r["chain"], r["at"] = head + 1, chain, now
        if item == room and loc not in r["locs"] and len(r["locs"]) < 3:
            r["locs"].append(loc)  # the room record itself: where its owner's site is (for `room_list`; the
            # owner's comes first, at creation; a few more are kept, so a wrong one can't hide the room)
        while r["head"] - r["base"] > ROOM_ENTRIES_MAX:
            r["base"] += 1
            self.kv.delete(self.NS, f"RE/{rh}/{r['base']:012d}")
        self.kv.putc(self.NS, "RH/" + rh, r)
        self._wake_all(self.NS, f"RW/{rh}/")
        return {"seq": head + 1}

    @op
    def room_read(self, req):
        """Entries after `after` (0: from the oldest kept): {"base", "head", "entries"}."""
        a = req["args"]
        room, rh = self._room(a)
        self._carried(room)
        after = a.get("after", 0)
        if not isinstance(after, int) or after < 0:
            raise ServiceError("bad cursor")
        r = self.kv.getc(self.NS, "RH/" + rh) or {"head": 0, "base": 0}
        start = max(after, r["base"])
        entries = [e for _, e in self.kv.scanc(self.NS, f"RE/{rh}/", after=f"RE/{rh}/{start:012d}",
                                               limit=ROOM_FETCH_MAX)]
        return {"base": r["base"], "head": r["head"], "entries": entries}

    @op
    def room_list(self, req):
        """The rooms here whose owner pointed at the room itself, most recently
        active first: [{"room", "locs", "head", "at"}]. Unverified: what a
        room is called, and whether its owner wants it listed, is in its record."""
        n = req["args"].get("limit", ROOM_LIST_MAX)
        if not isinstance(n, int) or n < 1:
            raise ServiceError("bad limit")
        rooms = [r for _, r in self.kv.scanc(self.NS, "RH/") if r.get("locs")
                 and not (self.mod is not None and self.mod.withheld_room(r["room"]))]
        rooms.sort(key=lambda r: -r["at"])
        return [{"room": r["room"], "locs": r["locs"], "head": r["head"], "at": r["at"]}
                for r in rooms[:min(n, ROOM_LIST_MAX)]]

    @op
    def room_watch(self, req):
        """Be woken at each new entry of a room (anyone may: rooms are public)."""
        _, rh = self._room(req["args"])
        return self._watch(self.NS, f"RW/{rh}/", req["args"].get("wake"))

    # The relay (C.L.1, layer 3): a group's application messages, kept for
    # RELAY_TTL_MS, in arrival order. No agreed order is needed for them
    # (each sender's chain orders its own), so a post is never refused for
    # being behind. Posting needs the current posting key (only members of
    # the current epoch); reading, any key the group had (like `fetch`).
    # The sequencer sees ciphertext, sizes and times, never who sent what.

    @op
    def relay(self, req):
        self._group(req)
        a = req["args"]
        data, gx = a.get("data"), _gid(a).hex()
        if not isinstance(data, bytes) or len(data) > RELAY_ITEM_MAX:
            raise ServiceError("bad message")
        if self.kv.count(self.NS, f"r/{gx}/") >= RELAY_ITEMS_MAX:
            raise ServiceError("this group's relay is full; try again later")
        at = self.clock()
        key = f"r/{gx}/{at:015d}-{_h(data)[:8].hex()}"
        self.kv.putc(self.NS, key, {"at": at, "data": data}, RELAY_TTL_MS)
        self._wake_all(self.NS, f"w/{gx}/")
        return {"cursor": key}

    @op
    def relayed(self, req):
        """Messages after `after` (a cursor from an earlier answer, or "")."""
        self._group(req, any_key=True)
        a = req["args"]
        gx, after = _gid(a).hex(), a.get("after") or ""
        if not isinstance(after, str) or (after and not after.startswith(f"r/{gx}/")):
            raise ServiceError("bad cursor")
        return [{"cursor": k, "at": v["at"], "data": v["data"]}
                for k, v in self.kv.scanc(self.NS, f"r/{gx}/", after=after or None, limit=SEQ_FETCH_MAX)]

    @op
    def watch(self, req):
        """A member device registers its wake token (signed with any key the
        group had, like a fetch): woken at each new entry."""
        self._group(req, any_key=True)
        return self._watch(self.NS, f"w/{req['args']['group'].hex()}/", req["args"].get("wake"),
                           req["args"].get("replaces"))

    def entries(self, gid: bytes) -> list[tuple[str, dict]]:
        return self.kv.scanc(self.NS, f"e/{gid.hex()}/")

    def _group(self, req: dict, key: bytes | None = None, any_key: bool = False) -> dict | None:
        a = req["args"]
        gid = _gid(a)
        if not (isinstance(gid, bytes) and len(gid) == 16):
            raise ServiceError("bad group id")
        g = self.kv.getc(self.NS, "g/" + gid.hex())
        if key is None and g is None:
            raise ServiceError("no such group")
        keys = [key] if key is not None else (g["keys"] if any_key else [g["key"]])
        if not any(verify_struct(k, "service-request", req) for k in keys):
            raise ServiceError("bad request signature (a commit since changed the posting key?)")
        self._fresh(req)
        return g

    @op
    def create(self, req):
        key = req["args"].get("key")
        if not isinstance(key, bytes):
            raise ServiceError("bad posting key")
        if self._group(req, key) is not None:
            raise ServiceError("that group exists")
        if self.kv.count(self.NS, "g/") >= SEQ_GROUPS_MAX:
            raise ServiceError("this sequencer is full")
        g = {"key": key, "keys": [key], "head": 0, "base": 0, "chain": bytes(32)}
        if not self.kv.addc(self.NS, "g/" + _gid(req["args"]).hex(), g):
            raise ServiceError("that group exists")
        return {"seq": 0, "chain": bytes(32)}

    @op
    def post(self, req):
        g, a = self._group(req), req["args"]
        gx, head = _gid(a).hex(), g["head"]
        if a.get("after") != head:
            raise ServiceError(f"conflict: the group is at {head}")
        data, nxt = a.get("data"), a.get("next")
        if not isinstance(data, bytes) or len(data) > SEQ_ENTRY_MAX or not (nxt is None or isinstance(nxt, bytes)):
            raise ServiceError("bad entry")
        h = hashlib.sha256(data).digest()
        chain = hashlib.sha256(g["chain"] + h).digest()
        entry = self.key.sign_struct("sequencer-entry", {"group": _gid(a), "seq": head + 1, "h": h,
                                                         "chain": chain, "at": self.clock()})
        if not self.kv.addc(self.NS, f"e/{gx}/{head + 1:012d}", {**entry, "data": data}):
            raise ServiceError(f"conflict: the group is past {head}")
        if nxt is not None:  # a commit: the new epoch's posting key
            g["key"], g["keys"] = nxt, [*g["keys"], nxt][-SEQ_ENTRIES_MAX:]
        g["head"], g["chain"] = head + 1, chain
        while g["head"] - g["base"] > SEQ_ENTRIES_MAX:
            g["base"] += 1
            self.kv.delete(self.NS, f"e/{gx}/{g['base']:012d}")
        self.kv.putc(self.NS, "g/" + gx, g)
        self._wake_all(self.NS, f"w/{gx}/")
        return {"seq": head + 1}

    @op
    def fetch(self, req):
        g, after = self._group(req, any_key=True), req["args"].get("after")
        if not isinstance(after, int) or after < g["base"]:
            raise ServiceError(f"entries up to {g['base']} are gone")
        gx = _gid(req["args"]).hex()
        return [e for _, e in self.kv.scanc(self.NS, f"e/{gx}/", after=f"e/{gx}/{after:012d}", limit=SEQ_FETCH_MAX)]


class LogService(Sequencer):
    """The log service (design C.G.5; a server's "sequencer" role is one): the sequencer's halves -- a scope's agreed order (MLS
    handshakes, a circle's roster steps) and its relay (what members post, kept a week) -- as one
    API, `log_open`, `log_append`, `log_read`, `log_watch`, over the same keys. A scope (16 bytes:
    an MLS group's id, or a circle's `circle.log_scope`) is posted to with the current posting
    key, so whoever a roster step removed can't; it's read with any key it had. It holds
    pointers, ciphertext, steps and wake tokens, never a content key: it can delay or withhold,
    never read or forge. Everything it adds, members also have without it (pull-only, C.G.7)."""

    @op
    def log_open(self, req):
        """{"scope", "key"}, signed with `key`: a scope, its first posting key `key`. Opening one
        that exists with its current key is no error (whoever's first opens it)."""
        try:
            return self.create(req)
        except ServiceError as e:
            if "exists" not in str(e):
                raise
            cur = self.kv.getc(self.NS, "g/" + _gid(req["args"]).hex())
            if cur is None or cur["key"] != req["args"].get("key"):
                raise
            return {"seq": cur["head"], "chain": cur["chain"]}

    @op
    def log_append(self, req):
        """{"scope", "data", ?"after", ?"next"}, signed with the current posting key. With
        `after` (the head the author saw): ordered, refused if another got there first (a roster
        step: `next` is the next epoch's posting key) -> {"seq"}; without: relayed in arrival
        order, kept RELAY_TTL_MS -> {"cursor"}. Either wakes the scope's watchers."""
        return self.post(req) if "after" in req["args"] else self.relay(req)

    @op
    def log_read(self, req):
        """{"scope", ?"after": seq, ?"cursor"}, signed with any key the scope had -> {"head",
        "base", "entries": ordered ones after `after`, "items": relayed ones after `cursor`}."""
        st = self._group(req, any_key=True)
        a = req["args"]
        after = a.get("after", st["head"])
        if not isinstance(after, int) or after < 0:
            raise ServiceError("bad cursor")
        gx = _gid(a).hex()
        entries = [e for _, e in self.kv.scanc(self.NS, f"e/{gx}/", after=f"e/{gx}/{max(after, st['base']):012d}",
                                               limit=SEQ_FETCH_MAX)]
        cur = a.get("cursor") or ""
        if not isinstance(cur, str) or (cur and not cur.startswith(f"r/{gx}/")):
            raise ServiceError("bad cursor")
        items = [{"cursor": k, "at": v["at"], "data": v["data"]}
                 for k, v in self.kv.scanc(self.NS, f"r/{gx}/", after=cur or None, limit=SEQ_FETCH_MAX)]
        return {"head": st["head"], "base": st["base"], "entries": entries, "items": items}

    @op
    def log_watch(self, req):
        """{"scope", "wake", ?"replaces"}, signed with any key the scope had: woken at each append."""
        self._group(req, any_key=True)
        a = req["args"]
        return self._watch(self.NS, f"w/{_gid(a).hex()}/", a.get("wake"), a.get("replaces"))


def _gid(a: dict):
    """A request's group: "group" (an MLS group's ops), or "scope" (the log's, C.G.5)."""
    return a["group"] if "group" in a else a.get("scope")


def check_entry(service_key: bytes, group: bytes, prev_seq: int, prev_chain: bytes, entry: dict) -> bool:
    """Is `entry` the sequencer's signed next entry after (prev_seq, prev_chain)?"""
    if not isinstance(entry, dict) or not isinstance(entry.get("data"), bytes):
        return False
    body = {k: v for k, v in entry.items() if k != "data"}
    h = hashlib.sha256(entry["data"]).digest()
    return (body.get("group") == group and body.get("seq") == prev_seq + 1 and body.get("h") == h
            and body.get("chain") == hashlib.sha256(prev_chain + h).digest()
            and verify_struct(service_key, "sequencer-entry", body))


def check_room_entry(service_key: bytes, room: bytes, prev_seq: int, prev_chain: bytes | None, entry: dict) -> bool:
    """Is `entry` the sequencer's signed entry after (prev_seq, prev_chain)?
    prev_chain None: the first one read (older ones were dropped or skipped:
    only the signature and the numbering can be checked)."""
    if not isinstance(entry, dict) or entry.get("room") != room or entry.get("seq") != prev_seq + 1:
        return False
    if prev_chain is not None:
        h = _h(encode({"item": entry.get("item"), "loc": entry.get("loc")}))
        if entry.get("chain") != _h(prev_chain + h):
            return False
    return verify_struct(service_key, "room-entry", entry)


def observation(auth: VerifiedAuthority, location: str, at: int) -> dict:
    env = auth.envelope
    return {"iid": auth.id, "gen": auth.gen, "rev": auth.rev, "digest": auth.digest, "chain": auth.chain,
            "recovery": len(env.get("chain") or []), "location": location, "at": at}


def witnessed(net, witnesses: list[dict], auth: VerifiedAuthority, location: str, k: int) -> list[dict]:
    """First contact (C.B.9): ask our own witnesses ({"url", "key"}) what
    `location` serves for this identity; at least `k` must have seen exactly
    the authority we verified (or a newer one is out there: fetch again).
    Returns the agreeing observations; raises ServiceError otherwise."""
    agree, saw = [], []
    for w in witnesses:
        try:
            obs = call(net, {"url": w["url"], "key": w["key"]}, "observe", {"iid": auth.id, "location": location})
        except (ServiceError, FetchError) as e:
            saw.append(f"{w['url']}: {e}")
            continue
        if (obs.get("iid"), obs.get("gen"), obs.get("rev"), obs.get("digest")) == (auth.id, auth.gen, auth.rev,
                                                                                   auth.digest):
            agree.append(obs)
        else:
            saw.append(f"{w['url']}: saw gen {obs.get('gen')} rev {obs.get('rev')}")
    if len(agree) < k:
        raise ServiceError(f"only {len(agree)} of the {k} witnesses needed agree: " + "; ".join(saw))
    return agree


def verify_identity_offline(env, iid: bytes) -> VerifiedAuthority:
    """An identity envelope carried in a message (from a stranger)."""
    return verify_identity(env, iid, served=EVERY_LOCATION)


# --- serving: see coulomb.serve (one program, chosen roles) --------------------------------


def main(argv=None):  # pragma: no cover -- kept for `python -m coulomb.services`
    from .serve import main as serve_main

    serve_main(argv)


if __name__ == "__main__":  # pragma: no cover
    main()
