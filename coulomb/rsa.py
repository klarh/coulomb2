"""RSA signatures, PKCS #1 v1.5 with SHA-256 (RS256), in pure Python: what a
Firebase service account signs its token requests with. Signing only, with
the private key's CRT parts."""

from __future__ import annotations

import hashlib

SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")  # the DigestInfo before the hash


def sign(key: tuple, msg: bytes) -> bytes:
    """`key`: (n, e, d, p, q, dp, dq, qinv), as `der.private_key` gives it."""
    n, _e, _d, p, q, dp, dq, qinv = key
    k = (n.bit_length() + 7) // 8
    t = SHA256_PREFIX + hashlib.sha256(msg).digest()
    if k < len(t) + 11:
        raise ValueError("the RSA key is too short")
    m = int.from_bytes(b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t, "big")
    m1, m2 = pow(m, dp, p), pow(m, dq, q)
    s = m2 + q * (qinv * (m1 - m2) % p)
    return s.to_bytes(k, "big")


def verify(n: int, e: int, msg: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    t = SHA256_PREFIX + hashlib.sha256(msg).digest()
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    return len(sig) == k and em == b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
