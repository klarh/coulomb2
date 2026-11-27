"""Ed25519 (RFC 8032) with libsodium's strict verification rules, in pure
Python, plus the backend selection for `crypto`.

Every backend must accept exactly the same signatures, or two devices could
disagree about what an identity signed. libsodium's
`crypto_sign_verify_detached` is the reference:
  * S must be canonical (S < L);
  * A (public key) and R must be canonical encodings (y < p) of points that
    are not of small order;
  * the equation is cofactorless: encode([S]B - [k]A) == R.
`strict_precheck` applies the encoding/order rules in Python for backends
that don't (OpenSSL via `cryptography`); the pure-Python path implements all
of it. It is slow (milliseconds per operation) but has no native code, so it
runs anywhere CPython or Pyodide does.
"""

from __future__ import annotations

import hashlib

P = 2**255 - 19
L = 2**252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, P - 2, P) % P
SQRT_M1 = pow(2, (P - 1) // 4, P)

# extended coordinates (X, Y, Z, T), x = X/Z, y = Y/Z, xy = T/Z
_BY = 4 * pow(5, P - 2, P) % P
IDENT = (0, 1, 1, 0)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= P:
        return None
    x2 = (y * y - 1) * pow(D * y * y + 1, P - 2, P) % P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (P + 3) // 8, P)
    if (x * x - x2) % P != 0:
        x = x * SQRT_M1 % P
    if (x * x - x2) % P != 0:
        return None
    if (x & 1) != sign:
        x = P - x
    return x


_BX = _recover_x(_BY, 0)
BASE = (_BX, _BY, 1, _BX * _BY % P)


def _add(p, q):
    a = (p[1] - p[0]) * (q[1] - q[0]) % P
    b = (p[1] + p[0]) * (q[1] + q[0]) % P
    c = 2 * p[3] * q[3] * D % P
    d = 2 * p[2] * q[2] % P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % P, g * h % P, f * g % P, e * h % P)


def _double(p):
    a = p[0] * p[0] % P
    b = p[1] * p[1] % P
    c = 2 * p[2] * p[2] % P
    h = a + b
    e = h - (p[0] + p[1]) ** 2
    g = a - b
    f = c + g
    return (e * f % P, g * h % P, f * g % P, e * h % P)


def _mul(s: int, p):
    q = IDENT
    while s > 0:
        if s & 1:
            q = _add(q, p)
        p = _double(p)
        s >>= 1
    return q


def _encode(p) -> bytes:
    zi = pow(p[2], P - 2, P)
    x, y = p[0] * zi % P, p[1] * zi % P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decode(s: bytes):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % P)


def _is_identity(p) -> bool:
    return p[0] % P == 0 and (p[1] - p[2]) % P == 0


def _h(*parts: bytes) -> int:
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little")


def strict_precheck(public: bytes, msg: bytes, sig: bytes) -> bool:
    """The encoding and order rules libsodium applies before the equation."""
    if len(public) != 32 or len(sig) != 64:
        return False
    if int.from_bytes(sig[32:], "little") >= L:
        return False
    for enc in (public, sig[:32]):
        pt = _decode(enc)
        if pt is None or _is_identity(_mul(8, pt)):  # non-canonical, not on the curve, or small order
            return False
    return True


# --- pure-Python backend ------------------------------------------------------------------


def _expand(seed: bytes) -> tuple[int, bytes]:
    h = hashlib.sha512(seed).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


class PureSigner:
    def __init__(self, seed: bytes):
        self._a, self._prefix = _expand(seed)
        self.public = _encode(_mul(self._a, BASE))

    def sign(self, msg: bytes) -> bytes:
        r = _h(self._prefix, msg) % L
        R = _encode(_mul(r, BASE))
        k = _h(R, self.public, msg) % L
        return R + int.to_bytes((r + k * self._a) % L, 32, "little")


def pure_verify(public: bytes, msg: bytes, sig: bytes) -> bool:
    if not strict_precheck(public, msg, sig):
        return False
    A = _decode(public)
    k = _h(sig[:32], public, msg) % L
    s = int.from_bytes(sig[32:], "little")
    neg_a = (P - A[0], A[1], A[2], P - A[3])
    return _encode(_add(_mul(s, BASE), _mul(k, neg_a))) == sig[:32]


# --- backend selection --------------------------------------------------------------------


def _nacl():
    import nacl.exceptions
    import nacl.signing

    class Signer:
        def __init__(self, seed):
            self._sk = nacl.signing.SigningKey(seed)
            self.public = bytes(self._sk.verify_key)

        def sign(self, msg):
            return self._sk.sign(msg).signature

    def verify(public, msg, sig):
        try:
            nacl.signing.VerifyKey(public).verify(msg, sig)  # libsodium: the strict reference
            return True
        except (nacl.exceptions.BadSignatureError, ValueError):
            return False

    return "nacl", Signer, verify


def _cryptography():
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    raw = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)

    class Signer:
        def __init__(self, seed):
            self._sk = Ed25519PrivateKey.from_private_bytes(seed)
            self.public = self._sk.public_key().public_bytes(*raw)

        def sign(self, msg):
            return self._sk.sign(msg)

    def verify(public, msg, sig):
        if not strict_precheck(public, msg, sig):  # OpenSSL accepts small-order points
            return False
        try:
            Ed25519PublicKey.from_public_bytes(public).verify(sig, msg)
            return True
        except (InvalidSignature, ValueError):
            return False

    return "cryptography", Signer, verify


def select(prefer: str | None = None):
    """(name, Signer class, verify function): PyNaCl, else `cryptography`,
    else pure Python. COULOMB_CRYPTO=nacl|cryptography|pure forces one."""
    import os

    prefer = prefer or os.environ.get("COULOMB_CRYPTO")
    order = [prefer] if prefer else ["nacl", "cryptography", "pure"]
    for name in order:
        try:
            if name == "nacl":
                return _nacl()
            if name == "cryptography":
                return _cryptography()
        except ImportError:
            continue
        if name == "pure":
            return "pure", PureSigner, pure_verify
    raise ImportError(f"crypto backend {prefer!r} unavailable")
