"""ECDSA on P-256 with SHA-256 (FIPS 186-4), deterministic nonces (RFC 6979),
in pure Python: what Web Push's VAPID and APNs's provider tokens are signed
with (ES256). Only the push service signs with it, rarely (a token lasts
hours), so plain affine arithmetic is fast enough.

Keys are integers (private) and 65-byte uncompressed points (public);
signatures are r || s, 32 bytes each (the JOSE form)."""

from __future__ import annotations

import hashlib
import hmac

P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
A = P - 3
B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
     0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    (x1, y1), (x2, y2) = p1, p2
    if x1 == x2:
        if (y1 + y2) % P == 0:
            return None
        lam = (3 * x1 * x1 + A) * pow(2 * y1, -1, P) % P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, P) % P
    x3 = (lam * lam - x1 - x2) % P
    return x3, (lam * (x1 - x3) - y1) % P


def _mul(k: int, pt=G):
    out = None
    while k:
        if k & 1:
            out = _add(out, pt)
        pt = _add(pt, pt)
        k >>= 1
    return out


def _on_curve(pt) -> bool:
    x, y = pt
    return 0 <= x < P and 0 <= y < P and (y * y - (x * x * x + A * x + B)) % P == 0


def public_key(d: int) -> bytes:
    """The uncompressed point (0x04 || X || Y) of private key `d`."""
    if not 0 < d < N:
        raise ValueError("not a P-256 private key")
    x, y = _mul(d)
    return b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")


def from_seed(seed: bytes) -> int:
    """A private key from 32+ random bytes (reduced into [1, N-1])."""
    return int.from_bytes(hashlib.sha512(seed).digest(), "big") % (N - 1) + 1


def _rfc6979_k(d: int, h1: bytes):
    """The nonces RFC 6979 §3.2 derives (with HMAC-SHA-256), in order."""
    x, h = d.to_bytes(32, "big"), (int.from_bytes(h1, "big") % N).to_bytes(32, "big")
    v, k = b"\x01" * 32, b"\x00" * 32
    k = hmac.new(k, v + b"\x00" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    k = hmac.new(k, v + b"\x01" + x + h, hashlib.sha256).digest()
    v = hmac.new(k, v, hashlib.sha256).digest()
    while True:
        v = hmac.new(k, v, hashlib.sha256).digest()
        t = int.from_bytes(v, "big")
        if 0 < t < N:
            yield t
        k = hmac.new(k, v + b"\x00", hashlib.sha256).digest()
        v = hmac.new(k, v, hashlib.sha256).digest()


def sign(d: int, msg: bytes) -> bytes:
    """ES256: r || s over SHA-256(msg)."""
    if not 0 < d < N:
        raise ValueError("not a P-256 private key")
    h1 = hashlib.sha256(msg).digest()
    e = int.from_bytes(h1, "big")
    for k in _rfc6979_k(d, h1):
        r = _mul(k)[0] % N
        if r == 0:
            continue
        s = pow(k, -1, N) * (e + r * d) % N
        if s:
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")
    raise AssertionError("unreachable")


def verify(pub: bytes, msg: bytes, sig: bytes) -> bool:
    if len(pub) != 65 or pub[0] != 4 or len(sig) != 64:
        return False
    q = (int.from_bytes(pub[1:33], "big"), int.from_bytes(pub[33:], "big"))
    r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
    if not (_on_curve(q) and 0 < r < N and 0 < s < N):
        return False
    w = pow(s, -1, N)
    e = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    pt = _add(_mul(e * w % N), _mul(r * w % N, q))
    return pt is not None and pt[0] % N == r
