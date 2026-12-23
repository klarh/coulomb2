"""HKDF (RFC 5869), the X-Wing hybrid KEM (X25519 + ML-KEM-768), and HPKE
base mode (RFC 9180) with suite 1 of the design (Appendix C.B.1):
KEM = X-Wing (0x647a), KDF = HKDF-SHA256, AEAD = ChaCha20-Poly1305.

X-Wing follows draft-connolly-cfrg-xwing-kem (the combiner with the label
last, as standardised for HPKE's "MLKEM768-X25519"): a private key is a
32-byte seed, expanded with SHAKE256 into an ML-KEM-768 seed and an X25519
key; public keys are 1216 bytes, ciphertexts 1120. The combiner and HPKE
schedule are checked against `cryptography`'s native HPKE in the tests.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import struct

from . import chacha, mlkem, x25519
from .crypto import CryptoError

SUITE = 1
KEM_ID, KDF_ID, AEAD_ID = 0x647A, 0x0001, 0x0003
XWING_LABEL = b"\\.//^\\"
SK_LEN, PK_LEN, ENC_LEN, SS_LEN = 32, mlkem.EK_LEN + 32, mlkem.CT_LEN + 32, 32


# --- HKDF ---------------------------------------------------------------------------


def hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()


def hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    if length > 255 * 32:
        raise CryptoError("HKDF output too long")
    out, t, i = b"", b"", 1
    while len(out) < length:
        t = hmac.new(prk, t + info + bytes([i]), hashlib.sha256).digest()
        out += t
        i += 1
    return out[:length]


def hkdf(ikm: bytes, info: bytes, length: int = 32, salt: bytes = b"") -> bytes:
    return hkdf_expand(hkdf_extract(salt, ikm), info, length)


# --- X-Wing -------------------------------------------------------------------------


def _expand(sk: bytes):
    if not isinstance(sk, bytes) or len(sk) != SK_LEN:
        raise CryptoError("an X-Wing private key is a 32-byte seed")
    e = hashlib.shake_256(sk).digest(96)
    return e[:64], e[64:]  # ML-KEM-768 seed (d || z), X25519 key


def xwing_generate() -> bytes:
    return os.urandom(SK_LEN)


def xwing_public(sk: bytes) -> bytes:
    m_seed, x_sk = _expand(sk)
    return mlkem.public(m_seed) + x25519.public(x_sk)


def _combine(ss_m, ss_x, ct_x, pk_x):
    return hashlib.sha3_256(ss_m + ss_x + ct_x + pk_x + XWING_LABEL).digest()


def xwing_encaps(pk: bytes, eseed: bytes | None = None) -> tuple[bytes, bytes]:
    """(shared secret, ciphertext). eseed (64 bytes): deterministic tests only."""
    if not isinstance(pk, bytes) or len(pk) != PK_LEN:
        raise CryptoError("an X-Wing public key is 1216 bytes")
    pk_m, pk_x = pk[:mlkem.EK_LEN], pk[mlkem.EK_LEN:]
    ek_x = eseed[32:] if eseed else x25519.generate()
    ct_x = x25519.public(ek_x)
    ss_x = x25519.shared(ek_x, pk_x)
    ss_m, ct_m = mlkem.encaps(pk_m, eseed[:32] if eseed else None)
    return _combine(ss_m, ss_x, ct_x, pk_x), ct_m + ct_x


def xwing_decaps(sk: bytes, ct: bytes) -> bytes:
    if not isinstance(ct, bytes) or len(ct) != ENC_LEN:
        raise CryptoError("an X-Wing ciphertext is 1120 bytes")
    m_seed, x_sk = _expand(sk)
    ct_m, ct_x = ct[:mlkem.CT_LEN], ct[mlkem.CT_LEN:]
    return _combine(mlkem.decaps(m_seed, ct_m), x25519.shared(x_sk, ct_x), ct_x, x25519.public(x_sk))


# --- HPKE base mode -----------------------------------------------------------------

_SUITE_ID = b"HPKE" + struct.pack(">HHH", KEM_ID, KDF_ID, AEAD_ID)


def _labeled_extract(salt: bytes, label: bytes, ikm: bytes) -> bytes:
    return hkdf_extract(salt, b"HPKE-v1" + _SUITE_ID + label + ikm)


def _labeled_expand(prk: bytes, label: bytes, info: bytes, length: int) -> bytes:
    return hkdf_expand(prk, struct.pack(">H", length) + b"HPKE-v1" + _SUITE_ID + label + info, length)


def _schedule(shared_secret: bytes, info: bytes) -> tuple[bytes, bytes, bytes]:
    """(key, base_nonce, exporter_secret) for mode_base (no PSK)."""
    ctx = b"\x00" + _labeled_extract(b"", b"psk_id_hash", b"") + _labeled_extract(b"", b"info_hash", info)
    secret = _labeled_extract(shared_secret, b"secret", b"")
    return (_labeled_expand(secret, b"key", ctx, chacha.KEY), _labeled_expand(secret, b"base_nonce", ctx, chacha.NONCE),
            _labeled_expand(secret, b"exp", ctx, 32))


def seal(pk: bytes, plaintext: bytes, info: bytes = b"", aad: bytes = b"", eseed: bytes | None = None
         ) -> tuple[bytes, bytes]:
    """Single-shot HPKE to an X-Wing public key: (enc, ciphertext)."""
    ss, enc = xwing_encaps(pk, eseed)
    key, nonce, _ = _schedule(ss, info)
    return enc, chacha.seal(key, nonce, plaintext, aad)


def open(sk: bytes, enc: bytes, ciphertext: bytes, info: bytes = b"", aad: bytes = b"") -> bytes:
    key, nonce, _ = _schedule(xwing_decaps(sk, enc), info)
    return chacha.open(key, nonce, ciphertext, aad)


def backends() -> dict:
    """Which implementation each primitive uses ("python" isn't constant-time)."""
    from .crypto import BACKEND as sig

    from .mldsa import BACKEND as mldsa

    return {"x25519": x25519.BACKEND, "chacha20poly1305": chacha.BACKEND, "mlkem768": mlkem.BACKEND,
            "ed25519": sig, "mldsa65": mldsa}
