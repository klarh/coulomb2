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
import time
from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

from .codec import decode, encode
from .crypto import CryptoError, SigningKey, verify_struct
from .identity import EVERY_LOCATION, VerifiedAuthority, verify_identity
from .store import Store
from .transport import FetchError, http_request

MAX_REQUEST = 1024 * 1024
CLOCK_SKEW_MS = 5 * 60 * 1000
INBOX_TTL_MS = 30 * 86400 * 1000
INBOX_ITEM_MAX = 400 * 1024
INBOX_ITEMS_MAX = 10_000
STRANGERS_PER_HOUR = 20
PREKEYS_PER_DEVICE = 200
CLAIMS_PER_MINUTE = 30
SEQ_GROUPS_MAX = 10_000
SEQ_ENTRIES_MAX = 1000  # per group: older entries are dropped (a member that far behind rejoins)
SEQ_ENTRY_MAX = 512 * 1024
SEQ_FETCH_MAX = 100


class ServiceError(Exception):
    pass


def now_ms() -> int:
    return int(time.time() * 1000)


def _h(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


# --- client side ------------------------------------------------------------------------


class HttpNet:
    """POST cbor to a service URL."""

    def __init__(self, timeout: float = 15):
        self.timeout = timeout

    def __call__(self, url: str, body: bytes) -> bytes:
        status, data = http_request("POST", url, {"Content-Type": "application/cbor"}, body, self.timeout)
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


class Service:
    """A service: `handle(request bytes) -> answer bytes`. State is a dict,
    saved (cbor) to `state_path` after each change if given."""

    kind = ""
    ops: ClassVar[dict[str, str]] = {}  # op -> method name

    def __init__(self, key: SigningKey, clock: Callable[[], int] = now_ms, state_path: str | Path | None = None):
        self.key, self.clock = key, clock
        self.path = Path(state_path) if state_path else None
        self.state = decode(self.path.read_bytes()) if self.path and self.path.exists() else self.initial()
        self._nonces: dict[bytes, int] = {}

    def initial(self) -> dict:
        return {}

    def save(self):
        if self.path:
            from .vault import write_atomic

            write_atomic(self.path, encode(self.state))

    @property
    def public(self) -> dict:
        return {"kind": self.kind, "key": self.key.public}

    def handle(self, body: bytes) -> bytes:
        try:
            if len(body) > MAX_REQUEST:
                raise ServiceError("request too large")
            req = decode(body)
            if not (isinstance(req, dict) and req.get("op") in self.ops and isinstance(req.get("args"), dict)):
                raise ServiceError("unknown request")
            result = getattr(self, self.ops[req["op"]])(req)
        except ServiceError as e:
            return encode({"error": str(e)})
        except (ValueError, KeyError, TypeError, CryptoError) as e:
            return encode({"error": f"bad request: {e}"})
        return encode({"result": result,
                       "sig": self.key.sign("service-response", {"op": req["op"], "req": _h(body), "result": result})})

    def _fresh(self, req: dict):
        """Replay protection for signed requests: a recent time, a new nonce."""
        now = self.clock()
        if not isinstance(req.get("at"), int) or abs(now - req["at"]) > CLOCK_SKEW_MS:
            raise ServiceError("request time is off (check the device clock)")
        self._nonces = {n: t for n, t in self._nonces.items() if now - t <= 2 * CLOCK_SKEW_MS}
        if req.get("nonce") in self._nonces:
            raise ServiceError("replayed request")
        self._nonces[req["nonce"]] = now


class IdentityService(Service):
    """A service of one identity (its inbox, its prekeys): device-signed
    requests are checked against that identity's authority, fetched from
    its locations and kept monotonic (`authority`)."""

    def __init__(self, key: SigningKey, iid: bytes, locations: list[str], fetcher, **kw):
        super().__init__(key, **kw)
        self.iid, self.locations, self.fetcher = iid, list(locations), fetcher
        self.store = Store(":memory:", owner=iid)
        self._auth: VerifiedAuthority | None = None

    def authority(self, refresh: bool = False) -> VerifiedAuthority:
        if self._auth is None or refresh:
            from .sync import SyncError, fetch_identity

            try:
                self._auth, _ = fetch_identity(self.store, self.iid, self.locations, self.fetcher, keep_file=False)
            except SyncError as e:
                if self._auth is None:
                    raise ServiceError(f"can't verify the identity: {e}") from None
        return self._auth

    def devices(self) -> dict[bytes, bytes]:
        """{wid: device key} of the identity's active devices."""
        return {w: g["device"] for w, g in self.authority().writers.items() if g.get("end") is None and g.get("device")}

    def device_of(self, req: dict) -> bytes:
        """The wid of the identity's active device that signed `req`."""
        if req.get("iid") != self.iid:
            raise ServiceError("not this service's identity")
        key = self.devices().get(req.get("wid"))
        if key is None:  # a device granted since we last looked?
            self.authority(refresh=True)
            key = self.devices().get(req.get("wid"))
        if key is None:
            raise ServiceError("not an active device of this identity")
        if not verify_struct(key, "service-request", req):
            raise ServiceError("bad request signature")
        self._fresh(req)
        return req["wid"]


class Inbox(IdentityService):
    kind = "inbox"
    ops: ClassVar[dict[str, str]] = {"submit": "submit", "fetch": "fetch", "ack": "ack", "unsend": "unsend", "add_token": "add_token",
           "revoke_token": "revoke_token"}

    def initial(self):
        return {"items": {}, "tokens": {}, "strangers": []}

    def _expire(self):
        now = self.clock()
        items = self.state["items"]
        for k in [k for k, it in items.items() if now - it["at"] > INBOX_TTL_MS]:
            del items[k]

    def submit(self, req):
        a = req["args"]
        data = a.get("item")
        if not isinstance(data, bytes) or len(data) > INBOX_ITEM_MAX:
            raise ServiceError("bad item")
        self._expire()
        now, st = self.clock(), self.state
        trusted = False
        if "sig" in req:  # one of the identity's own devices (its own copy)
            self.device_of(req)
            trusted = True
        tok = a.get("token")
        if isinstance(tok, bytes) and _h(tok).hex() in st["tokens"]:
            trusted = True
        if not trusted:
            st["strangers"] = [t for t in st["strangers"] if now - t < 3600 * 1000]
            if len(st["strangers"]) >= STRANGERS_PER_HOUR:
                raise ServiceError("too many messages from unknown senders; try again later")
            st["strangers"].append(now)
        if len(st["items"]) >= INBOX_ITEMS_MAX:
            raise ServiceError("inbox full")
        iid_ = _h(data)
        secret = os.urandom(16)
        st["items"][iid_.hex()] = {"id": iid_, "data": data, "at": now, "request": not trusted, "acked": [],
                                   "unsend": _h(secret)}
        self.save()
        return {"id": iid_, "unsend": secret}

    def fetch(self, req):
        wid = self.device_of(req)
        self._expire()
        return [{"id": it["id"], "data": it["data"], "at": it["at"], "request": it["request"]}
                for it in sorted(self.state["items"].values(), key=lambda x: x["at"]) if wid not in it["acked"]]

    def ack(self, req):
        wid = self.device_of(req)
        active = set(self.devices())
        gone = 0
        for i in req["args"].get("ids") or []:
            it = self.state["items"].get(i.hex()) if isinstance(i, bytes) else None
            if it is None:
                continue
            if wid not in it["acked"]:
                it["acked"].append(wid)
            if active <= set(it["acked"]):
                del self.state["items"][i.hex()]
                gone += 1
        self.save()
        return {"deleted": gone}

    def unsend(self, req):
        a = req["args"]
        it = self.state["items"].get(a["id"].hex())
        if it is None or not isinstance(a.get("secret"), bytes) or _h(a["secret"]) != it["unsend"]:
            return {"deleted": False}  # (already fetched by every device, or never here)
        if it["acked"]:
            return {"deleted": False}  # a device already has it
        del self.state["items"][a["id"].hex()]
        self.save()
        return {"deleted": True}

    def add_token(self, req):
        self.device_of(req)
        tok = req["args"]["token"]
        if not isinstance(tok, bytes) or len(tok) < 16:
            raise ServiceError("bad token")
        self.state["tokens"][_h(tok).hex()] = self.clock()
        self.save()
        return True

    def revoke_token(self, req):
        self.device_of(req)
        self.state["tokens"].pop(_h(req["args"]["token"]).hex(), None)
        self.save()
        return True


class Prekeys(IdentityService):
    kind = "prekeys"
    ops: ClassVar[dict[str, str]] = {"upload": "upload", "claim": "claim", "count": "count"}

    def initial(self):
        return {"keys": {}, "claims": []}

    def upload(self, req):
        wid = self.device_of(req)
        dev = self.devices()[wid]
        keys = self.state["keys"].setdefault(wid.hex(), [])
        for k in req["args"].get("keys") or []:
            if not (isinstance(k, dict) and k.get("wid") == wid and verify_struct(dev, "onetime-prekey", k)):
                raise ServiceError("a prekey isn't signed by this device")
            if len(keys) < PREKEYS_PER_DEVICE:
                keys.append(k)
        self.save()
        return len(keys)

    def count(self, req):
        wid = self.device_of(req)
        return len(self.state["keys"].get(wid.hex(), []))

    def claim(self, req):
        wid = req["args"].get("wid")
        now = self.clock()
        self.state["claims"] = [t for t in self.state["claims"] if now - t < 60_000]
        if len(self.state["claims"]) >= CLAIMS_PER_MINUTE:
            raise ServiceError("too many claims; try again later")
        self.state["claims"].append(now)
        keys = self.state["keys"].get(wid.hex() if isinstance(wid, bytes) else "", [])
        if not keys:
            return None  # out: the sender uses the signed prekeys
        k = keys.pop(0)
        self.save()
        return k


class Witness(Service):
    """The reader's witness: fetches an identity from a location, verifies it
    (monotonically: a rollback or a conflicting state is refused and
    remembered), and signs what it saw."""

    kind = "witness"
    ops: ClassVar[dict[str, str]] = {"observe": "observe"}

    def __init__(self, key: SigningKey, fetcher, **kw):
        super().__init__(key, **kw)
        self.fetcher = fetcher
        self.store = Store(":memory:")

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


class Sequencer(Service):
    """One agreed order of each group's handshake messages. `post` is a
    compare-and-swap on the group's head: a commit made from an older
    state is refused, and its author fetches, applies and tries again."""

    kind = "sequencer"
    ops: ClassVar[dict[str, str]] = {"create": "create", "post": "post", "fetch": "fetch"}

    def initial(self):
        return {"groups": {}}

    def _group(self, req: dict, key: bytes | None = None, any_key: bool = False) -> dict:
        a = req["args"]
        gid = a.get("group")
        if not (isinstance(gid, bytes) and len(gid) == 16):
            raise ServiceError("bad group id")
        g = self.state["groups"].get(gid.hex())
        if key is None and g is None:
            raise ServiceError("no such group")
        keys = [key] if key is not None else (g["keys"] if any_key else [g["key"]])
        if not any(verify_struct(k, "service-request", req) for k in keys):
            raise ServiceError("bad request signature (a commit since changed the posting key?)")
        self._fresh(req)
        return g

    def create(self, req):
        key = req["args"].get("key")
        if not isinstance(key, bytes):
            raise ServiceError("bad posting key")
        if self._group(req, key) is not None:
            raise ServiceError("that group exists")
        if len(self.state["groups"]) >= SEQ_GROUPS_MAX:
            raise ServiceError("this sequencer is full")
        self.state["groups"][req["args"]["group"].hex()] = {"key": key, "keys": [key], "entries": [], "base": 0,
                                                            "chain": bytes(32)}
        self.save()
        return {"seq": 0, "chain": bytes(32)}

    def post(self, req):
        g, a = self._group(req), req["args"]
        head = g["base"] + len(g["entries"])
        if a.get("after") != head:
            raise ServiceError(f"conflict: the group is at {head}")
        data, nxt = a.get("data"), a.get("next")
        if not isinstance(data, bytes) or len(data) > SEQ_ENTRY_MAX or not (nxt is None or isinstance(nxt, bytes)):
            raise ServiceError("bad entry")
        if nxt is not None:  # a commit: the new epoch's posting key
            g["key"] = nxt
            g["keys"] = [*g["keys"], nxt][-SEQ_ENTRIES_MAX:]
        h = hashlib.sha256(data).digest()
        chain = hashlib.sha256(g["chain"] + h).digest()
        entry = self.key.sign_struct("sequencer-entry", {"group": a["group"], "seq": head + 1, "h": h,
                                                         "chain": chain, "at": self.clock()})
        g["entries"].append({**entry, "data": data})
        g["chain"] = chain
        drop = len(g["entries"]) - SEQ_ENTRIES_MAX
        if drop > 0:
            del g["entries"][:drop]
            g["base"] += drop
        self.save()
        return {"seq": head + 1}

    def fetch(self, req):
        g, after = self._group(req, any_key=True), req["args"].get("after")
        if not isinstance(after, int) or after < g["base"]:
            raise ServiceError(f"entries up to {g['base']} are gone")
        return g["entries"][after - g["base"]:after - g["base"] + SEQ_FETCH_MAX]


def check_entry(service_key: bytes, group: bytes, prev_seq: int, prev_chain: bytes, entry: dict) -> bool:
    """Is `entry` the sequencer's signed next entry after (prev_seq, prev_chain)?"""
    if not isinstance(entry, dict) or not isinstance(entry.get("data"), bytes):
        return False
    body = {k: v for k, v in entry.items() if k != "data"}
    h = hashlib.sha256(entry["data"]).digest()
    return (body.get("group") == group and body.get("seq") == prev_seq + 1 and body.get("h") == h
            and body.get("chain") == hashlib.sha256(prev_chain + h).digest()
            and verify_struct(service_key, "sequencer-entry", body))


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


# --- serving over HTTP ------------------------------------------------------------------


def serve(service: Service, host: str = "127.0.0.1", port: int = 8080):  # pragma: no cover -- a real socket
    """Run `service` over HTTP (POST any path). Put it behind TLS."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Lock

    lock = Lock()

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_REQUEST:
                self.send_error(413)
                return
            body = self.rfile.read(n)
            with lock:
                out = service.handle(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/cbor")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer((host, port), H).serve_forever()


def main(argv=None):  # pragma: no cover -- a server entry point
    """python -m coulomb.services inbox|prekeys|witness|sequencer --key FILE --state FILE
    [--identity ID --location URL ...] [--port N]"""
    import argparse

    from .ids import parse_identity
    from .transport import HttpFetcher

    p = argparse.ArgumentParser(prog="coulomb.services")
    p.add_argument("kind", choices=["inbox", "prekeys", "witness", "sequencer"])
    p.add_argument("--key", required=True, help="the service's signing key (created if missing)")
    p.add_argument("--state", required=True)
    p.add_argument("--identity")
    p.add_argument("--location", action="append", default=[])
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    a = p.parse_args(argv)
    kp = Path(a.key)
    if not kp.exists():
        kp.write_bytes(os.urandom(32))
        kp.chmod(0o600)
    key = SigningKey(kp.read_bytes())
    if a.kind == "witness":
        svc = Witness(key, HttpFetcher(), state_path=a.state)
    elif a.kind == "sequencer":
        svc = Sequencer(key, state_path=a.state)
    else:
        cls = Inbox if a.kind == "inbox" else Prekeys
        svc = cls(key, parse_identity(a.identity), a.location, HttpFetcher(), state_path=a.state)
    from .ids import b32

    print(f"{a.kind} service key: {b32(key.public)}")
    serve(svc, a.host, a.port)


if __name__ == "__main__":  # pragma: no cover
    main()
