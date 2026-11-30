"""ChaCha20-Poly1305 AEAD (RFC 8439): native (`cryptography`) when available,
else pure Python (not constant-time; `BACKEND` says which)."""

from __future__ import annotations

import hmac
import struct

from .crypto import CryptoError

KEY, NONCE, TAG = 32, 12, 16
_MASK = 0xFFFFFFFF


def _rotl(v, c):
    return ((v << c) & _MASK) | (v >> (32 - c))


def _block(key: bytes, counter: int, nonce: bytes) -> bytes:
    s = [0x61707865, 0x3320646E, 0x79622D32, 0x6B206574, *struct.unpack("<8I", key), counter,
         *struct.unpack("<3I", nonce)]
    x = list(s)

    def qr(a, b, c, d):
        x[a] = (x[a] + x[b]) & _MASK
        x[d] = _rotl(x[d] ^ x[a], 16)
        x[c] = (x[c] + x[d]) & _MASK
        x[b] = _rotl(x[b] ^ x[c], 12)
        x[a] = (x[a] + x[b]) & _MASK
        x[d] = _rotl(x[d] ^ x[a], 8)
        x[c] = (x[c] + x[d]) & _MASK
        x[b] = _rotl(x[b] ^ x[c], 7)

    for _ in range(10):
        qr(0, 4, 8, 12), qr(1, 5, 9, 13), qr(2, 6, 10, 14), qr(3, 7, 11, 15)
        qr(0, 5, 10, 15), qr(1, 6, 11, 12), qr(2, 7, 8, 13), qr(3, 4, 9, 14)
    return struct.pack("<16I", *((a + b) & _MASK for a, b in zip(x, s, strict=True)))


def _chacha20(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    for i in range(0, len(data), 64):
        ks = _block(key, counter + i // 64, nonce)
        chunk = data[i:i + 64]
        out += bytes(a ^ b for a, b in zip(chunk, ks, strict=False))
    return bytes(out)


def _poly1305(key: bytes, msg: bytes) -> bytes:
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key[16:], "little")
    p, acc = (1 << 130) - 5, 0
    for i in range(0, len(msg), 16):
        acc = (acc + int.from_bytes(msg[i:i + 16] + b"\x01", "little")) * r % p
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def _mac_data(aad: bytes, ct: bytes) -> bytes:
    def pad(b):
        return b"\0" * (-len(b) % 16)

    return aad + pad(aad) + ct + pad(ct) + struct.pack("<QQ", len(aad), len(ct))


def _py_seal(key, nonce, pt, aad):
    ct = _chacha20(key, 1, nonce, pt)
    return ct + _poly1305(_block(key, 0, nonce)[:32], _mac_data(aad, ct))


def _py_open(key, nonce, data, aad):
    ct, tag = data[:-TAG], data[-TAG:]
    if not hmac.compare_digest(tag, _poly1305(_block(key, 0, nonce)[:32], _mac_data(aad, ct))):
        raise CryptoError("decryption failed")
    return _chacha20(key, 1, nonce, ct)


def _select():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    except ImportError:
        return "python", _py_seal, _py_open

    def n_open(key, nonce, data, aad):
        try:
            return ChaCha20Poly1305(key).decrypt(nonce, data, aad)
        except InvalidTag:
            raise CryptoError("decryption failed") from None

    return "cryptography", lambda key, nonce, pt, aad: ChaCha20Poly1305(key).encrypt(nonce, pt, aad), n_open


BACKEND, _seal, _open = _select()


def _check(key, nonce):
    if not (isinstance(key, bytes) and len(key) == KEY and isinstance(nonce, bytes) and len(nonce) == NONCE):
        raise CryptoError("ChaCha20-Poly1305 takes a 32-byte key and a 12-byte nonce")


def seal(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """ciphertext || 16-byte tag."""
    _check(key, nonce)
    return _seal(key, nonce, bytes(plaintext), bytes(aad))


def open(key: bytes, nonce: bytes, data: bytes, aad: bytes = b"") -> bytes:
    """The plaintext; raises CryptoError if anything was altered."""
    _check(key, nonce)
    if len(data) < TAG:
        raise CryptoError("decryption failed")
    return _open(key, nonce, bytes(data), bytes(aad))
