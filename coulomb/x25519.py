"""X25519 (RFC 7748): native (`cryptography`) when available, else pure Python.

Keys are 32-byte strings. `shared` refuses an all-zero result (a small-order
peer key), so every exchange is contributory. The pure-Python ladder is not
constant-time: it is the fallback for platforms with nothing native
(`BACKEND` says which one is in use).
"""

from __future__ import annotations

import os

from .crypto import CryptoError

P = 2**255 - 19
A24 = 121665
BASE = (9).to_bytes(32, "little")


def _clamp(k: bytes) -> int:
    b = bytearray(k)
    b[0] &= 248
    b[31] &= 127
    b[31] |= 64
    return int.from_bytes(b, "little")


def _ladder(k: bytes, u: bytes) -> bytes:
    """RFC 7748 §5, the Montgomery ladder."""
    n = _clamp(k)
    x1 = (int.from_bytes(u, "little") & ((1 << 255) - 1)) % P
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (n >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a, b = (x2 + z2) % P, (x2 - z2) % P
        aa, bb = a * a % P, b * b % P
        e = (aa - bb) % P
        c, d = (x3 + z3) % P, (x3 - z3) % P
        da, cb = d * a % P, c * b % P
        x3 = (da + cb) ** 2 % P
        z3 = x1 * (da - cb) ** 2 % P
        x2 = aa * bb % P
        z2 = e * (aa + A24 * e) % P
    if swap:
        x2, z2 = x3, z3
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


def _select():
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import (
            X25519PrivateKey,
            X25519PublicKey,
        )
    except ImportError:
        return "python", _ladder

    def native(k: bytes, u: bytes) -> bytes:
        try:
            return X25519PrivateKey.from_private_bytes(k).exchange(X25519PublicKey.from_public_bytes(u))
        except ValueError:  # OpenSSL refuses an all-zero result itself
            return bytes(32)

    return "cryptography", native


BACKEND, _scalarmult = _select()


def generate() -> bytes:
    return os.urandom(32)


def public(sk: bytes) -> bytes:
    _check(sk)
    return _scalarmult(sk, BASE)


def shared(sk: bytes, pk: bytes) -> bytes:
    _check(sk)
    _check(pk)
    out = _scalarmult(sk, pk)
    if out == bytes(32):
        raise CryptoError("X25519 with a small-order key")
    return out


def _check(k):
    if not isinstance(k, bytes) or len(k) != 32:
        raise CryptoError("X25519 keys are 32 bytes")
