"""Platform push for the push service (design C.L.1, layer 1): Web Push,
APNs and FCM channels, so phones and browsers are woken by their platform
instead of holding a connection open. A wake-up is empty (Web Push: no
payload, so nothing to encrypt; APNs: a background notification; FCM: a
data message), as every wake-up is: the device then runs an ordinary
verified sync.

Channels, as a device registers them (`Push.register`):
  {"kind": "webpush", "endpoint": "https://..."}  (a PushSubscription's endpoint,
      subscribed with the service's VAPID key: GET /.well-known/coulomb.json)
  {"kind": "apns", "token": "<hex>", "sandbox": False}
  {"kind": "fcm", "token": "<registration token>"}

Each sender is configured by the operator (`coulomb-serve --apns-key ...`);
Web Push needs nothing but a contact, its VAPID key coming from the service's
own key. Standard library only: APNs speaks HTTP/2, so a minimal client for
one request at a time is here too."""

from __future__ import annotations

import base64
import json
import socket
import ssl
import time
import urllib.parse
from collections.abc import Callable
from typing import ClassVar

from . import der, p256, rsa
from .hpke import hkdf
from .transport import FetchError, http_request, public_request

WAKE = {"t": "coulomb.wake"}


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwt(header: dict, claims: dict, sign: Callable[[bytes], bytes]) -> str:
    head = b64url(json.dumps(header, separators=(",", ":")).encode())
    body = b64url(json.dumps(claims, separators=(",", ":")).encode())
    return f"{head}.{body}.{b64url(sign(f'{head}.{body}'.encode()))}"


class Gone(Exception):
    """The platform says this device's token or subscription is no more."""


# --- Web Push (RFC 8030, VAPID: RFC 8292) ------------------------------------------------------------


class WebPush:
    kind = "webpush"
    TTL_S = 12 * 3600  # how long a VAPID token is good for (the most push services take is 24 h)
    KEEP_S = 4 * 3600  # how long the push service keeps a wake-up for a device that's away (asleep, offline)

    def __init__(self, seed: bytes, contact: str, clock: Callable[[], float] = time.time, request=public_request):
        self._d = p256.from_seed(hkdf(seed, b"coulomb-vapid/v1"))
        self.public = p256.public_key(self._d)  # (applicationServerKey, for subscribing)
        self.contact, self.clock, self.request = contact, clock, request
        self._tokens: dict[str, tuple[float, str]] = {}  # audience -> (expiry, token)

    @staticmethod
    def valid(ch: dict) -> bool:
        e = ch.get("endpoint")
        return set(ch) == {"kind", "endpoint"} and isinstance(e, str) and e.startswith("https://") and len(e) < 1000

    def _token(self, endpoint: str) -> str:
        u = urllib.parse.urlsplit(endpoint)
        aud, now = f"{u.scheme}://{u.netloc}", self.clock()
        got = self._tokens.get(aud)
        if got is None or got[0] - now < 3600:
            exp = int(now) + self.TTL_S
            got = (exp, jwt({"typ": "JWT", "alg": "ES256"}, {"aud": aud, "exp": exp, "sub": self.contact},
                            lambda m: p256.sign(self._d, m)))
            self._tokens[aud] = got
        return got[1]

    def send(self, ch: dict):
        headers = {"TTL": str(self.KEEP_S), "Urgency": "high", "Content-Length": "0",
                   "Topic": "wake",  # (one kept for a device that's away: a newer replaces it)
                   "Authorization": f"vapid t={self._token(ch['endpoint'])}, k={b64url(self.public)}"}
        status, out = self.request("POST", ch["endpoint"], headers, b"", 5)
        if status in (404, 410):
            raise Gone(f"web push: {status}")
        if status >= 300:
            raise FetchError(f"web push: HTTP {status} {out[:200]!r}")


# --- APNs (HTTP/2, provider token) -----------------------------------------------------------------------


class APNs:
    kind = "apns"
    HOSTS: ClassVar[dict] = {False: "api.push.apple.com", True: "api.sandbox.push.apple.com"}
    TOKEN_S = 50 * 60  # Apple wants a provider token renewed after 20 to 60 minutes

    def __init__(self, key_pem: str, key_id: str, team_id: str, topic: str, clock: Callable[[], float] = time.time,
                 post=None):
        kind, self._d = der.private_key(key_pem)
        if kind != "ec":
            raise ValueError("an APNs key is an EC P-256 key (the .p8 file)")
        self.key_id, self.team_id, self.topic, self.clock = key_id, team_id, topic, clock
        self.post = post or h2_post
        self._token: tuple[float, str] | None = None

    @staticmethod
    def valid(ch: dict) -> bool:
        t = ch.get("token")
        return (set(ch) <= {"kind", "token", "sandbox"} and isinstance(t, str) and 32 <= len(t) <= 200
                and all(c in "0123456789abcdefABCDEF" for c in t) and isinstance(ch.get("sandbox", False), bool))

    def _bearer(self) -> str:
        now = self.clock()
        if self._token is None or now - self._token[0] > self.TOKEN_S:
            self._token = (now, jwt({"alg": "ES256", "kid": self.key_id}, {"iss": self.team_id, "iat": int(now)},
                                    lambda m: p256.sign(self._d, m)))
        return self._token[1]

    def send(self, ch: dict):
        host = self.HOSTS[bool(ch.get("sandbox"))]
        status, out = self.post(host, 443, f"/3/device/{ch['token']}", {
            "authorization": f"bearer {self._bearer()}", "apns-topic": self.topic,
            "apns-push-type": "background", "apns-priority": "5", "content-type": "application/json"},
            json.dumps({"aps": {"content-available": 1}, **WAKE}).encode())
        if status == 200:
            return
        reason = ""
        try:
            reason = json.loads(out or b"{}").get("reason", "")
        except ValueError:
            pass
        if status == 410 or reason in ("BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"):
            raise Gone(f"apns: {reason or status}")
        raise FetchError(f"apns: HTTP {status} {reason}")


# --- FCM (HTTP v1, a service account's OAuth token) --------------------------------------------------------


class FCM:
    kind = "fcm"
    SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
    BASE = "https://fcm.googleapis.com/v1/projects/"

    def __init__(self, account: dict, clock: Callable[[], float] = time.time, request=http_request, base=BASE):
        kind, self._key = der.private_key(account["private_key"])
        if kind != "rsa":
            raise ValueError("a Firebase service account's key is an RSA key")
        self.email, self.key_id = account["client_email"], account.get("private_key_id")
        self.token_uri = account.get("token_uri") or "https://oauth2.googleapis.com/token"
        self.url = f"{base}{account['project_id']}/messages:send"
        self.clock, self.request = clock, request
        self._access: tuple[float, str] | None = None

    @staticmethod
    def valid(ch: dict) -> bool:
        t = ch.get("token")
        return set(ch) == {"kind", "token"} and isinstance(t, str) and 0 < len(t) <= 4096

    def _bearer(self) -> str:
        now = self.clock()
        if self._access is None or self._access[0] - now < 60:
            head = {"alg": "RS256", "typ": "JWT", **({"kid": self.key_id} if self.key_id else {})}
            assertion = jwt(head, {"iss": self.email, "scope": self.SCOPE, "aud": self.token_uri,
                                   "iat": int(now), "exp": int(now) + 3600}, lambda m: rsa.sign(self._key, m))
            body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                           "assertion": assertion}).encode()
            status, out = self.request("POST", self.token_uri, {"Content-Type": "application/x-www-form-urlencoded"},
                                       body, 10)
            if status != 200:
                raise FetchError(f"fcm token: HTTP {status} {out[:200]!r}")
            got = json.loads(out)
            self._access = (now + int(got.get("expires_in", 3600)), got["access_token"])
        return self._access[1]

    def send(self, ch: dict):
        msg = {"message": {"token": ch["token"], "data": WAKE, "android": {"priority": "HIGH"}}}
        status, out = self.request("POST", self.url, {"Authorization": f"Bearer {self._bearer()}",
                                                      "Content-Type": "application/json"},
                                   json.dumps(msg).encode(), 10)
        if status in (404, 410) or (status == 400 and b"UNREGISTERED" in out):
            raise Gone(f"fcm: {status}")
        if status >= 300:
            raise FetchError(f"fcm: HTTP {status} {out[:200]!r}")


# --- a minimal HTTP/2 client (one request per connection) ---------------------------------------------------

_STATIC_STATUS = {8: 200, 9: 204, 10: 206, 11: 304, 12: 400, 13: 404, 14: 500}  # HPACK's static table


def _frame(kind: int, flags: int, stream: int, payload: bytes = b"") -> bytes:
    return len(payload).to_bytes(3, "big") + bytes([kind, flags]) + stream.to_bytes(4, "big") + payload


def _hpack_int(n: int, prefix: int, first: int = 0) -> bytes:
    top = (1 << prefix) - 1
    if n < top:
        return bytes([first | n])
    out, n = bytearray([first | top]), n - top
    while n >= 128:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _hpack_literal(name: str, value: str) -> bytes:
    """A header as "literal, not indexed, new name", without Huffman coding."""
    n, v = name.encode(), value.encode()
    return b"\x00" + _hpack_int(len(n), 7) + n + _hpack_int(len(v), 7) + v


def _status_of(block: bytes) -> int | None:
    """The :status of a response's first header (indexed, or a literal of
    :status without Huffman coding); None when it can't be told."""
    if not block:
        return None
    b = block[0]
    if b & 0x80:
        return _STATIC_STATUS.get(b & 0x7F)
    prefix = 6 if b & 0x40 else 4
    if (b & ((1 << prefix) - 1)) != 8 or len(block) < 2 or block[1] & 0x80:
        return None
    n = block[1] & 0x7F
    try:
        return int(block[2:2 + n])
    except ValueError:
        return None


def h2_post(host: str, port: int, path: str, headers: dict, body: bytes, timeout: float = 10,
            tls: bool = True) -> tuple[int, bytes]:
    """One POST over HTTP/2: (status, body); 0 for a status that can't be told."""
    raw = socket.create_connection((host, port), timeout=timeout)
    try:
        if tls:
            ctx = ssl.create_default_context()
            ctx.set_alpn_protocols(["h2"])
            sock = ctx.wrap_socket(raw, server_hostname=host)
            if sock.selected_alpn_protocol() != "h2":
                raise FetchError(f"{host}: no HTTP/2")
        else:
            sock = raw
        block = b"".join(_hpack_literal(k, v) for k, v in [
            (":method", "POST"), (":scheme", "https"), (":path", path), (":authority", host),
            *((k.lower(), v) for k, v in headers.items())])
        sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + _frame(4, 0, 0)
                     + _frame(1, 0x4, 1, block) + _frame(0, 0x1, 1, body))
        buf, status, out = b"", None, b""

        def read(n):
            nonlocal buf
            while len(buf) < n:
                chunk = sock.recv(65536)
                if not chunk:
                    raise FetchError(f"{host}: the connection closed")
                buf += chunk
            got, buf = buf[:n], buf[n:]
            return got

        while True:
            h = read(9)
            n, kind, flags, stream = int.from_bytes(h[:3], "big"), h[3], h[4], int.from_bytes(h[5:9], "big") & 0x7FFFFFFF
            payload = read(n)
            if kind == 4 and not flags & 0x1:  # SETTINGS: acknowledged
                sock.sendall(_frame(4, 0x1, 0))
            elif kind == 6 and not flags & 0x1:  # PING
                sock.sendall(_frame(6, 0x1, 0, payload))
            elif kind == 7:  # GOAWAY
                raise FetchError(f"{host}: GOAWAY {payload[8:200]!r}")
            elif stream == 1 and kind == 3:  # RST_STREAM
                raise FetchError(f"{host}: the request was reset")
            elif stream == 1 and kind in (0, 1, 9):
                if flags & 0x8:  # PADDED
                    payload = payload[1:len(payload) - payload[0]]
                if kind == 1 and flags & 0x20:  # PRIORITY
                    payload = payload[5:]
                if kind == 0:
                    out += payload
                elif status is None:
                    status = _status_of(payload) or 0
                if flags & 0x1:  # END_STREAM
                    return status or 0, out
    finally:
        raw.close()
