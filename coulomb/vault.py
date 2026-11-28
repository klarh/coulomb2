"""Device secrets at rest: authenticated encryption under a device master key.

A device's signing keys (`keys.cbor`) and an app's publish credentials must
not sit in plaintext. The master key lives in the platform's keystore
(Android Keystore, iOS Keychain, the desktop keyring) or is derived from a
passphrase (a browser); see `coulomb_app.secrets`. This module only seals.

Construction (standard library only, so it runs on every platform including
Pyodide): encrypt-then-MAC with keys derived from the master key,
    k_enc = HMAC-SHA256(master, "coulomb-vault/v1/enc")
    k_mac = HMAC-SHA256(master, "coulomb-vault/v1/mac")
    keystream block i = HMAC-SHA256(k_enc, nonce || i as 8 bytes BE)
    tag = HMAC-SHA256(k_mac, "CV1" || len(aad) || aad || nonce || ciphertext)
    sealed = "CV1" || nonce(16) || ciphertext || tag(32)
HMAC-SHA256 as a PRF gives a secure stream cipher in counter mode; the tag
covers the associated data (e.g. the file's role, so sealed files can't be
swapped).
"""

from __future__ import annotations

import hashlib
import hmac
import os

MAGIC = b"CV1"
NONCE = 16
TAG = 32


class VaultError(ValueError):
    """Wrong master key, or the sealed data was altered."""


class Vault:
    def __init__(self, master: bytes):
        if not isinstance(master, bytes) or len(master) < 32:
            raise VaultError("master key must be at least 32 bytes")
        self._enc = hmac.new(master, b"coulomb-vault/v1/enc", hashlib.sha256).digest()
        self._mac = hmac.new(master, b"coulomb-vault/v1/mac", hashlib.sha256).digest()

    def _stream(self, nonce: bytes, n: int) -> bytes:
        out = bytearray()
        i = 0
        while len(out) < n:
            out += hmac.new(self._enc, nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
            i += 1
        return bytes(out[:n])

    def _tag(self, aad: bytes, nonce: bytes, ct: bytes) -> bytes:
        return hmac.new(self._mac, MAGIC + len(aad).to_bytes(4, "big") + aad + nonce + ct, hashlib.sha256).digest()

    def seal(self, data: bytes, aad: bytes = b"") -> bytes:
        nonce = os.urandom(NONCE)
        ct = bytes(a ^ b for a, b in zip(data, self._stream(nonce, len(data))))
        return MAGIC + nonce + ct + self._tag(aad, nonce, ct)

    def unseal(self, blob: bytes, aad: bytes = b"") -> bytes:
        if len(blob) < len(MAGIC) + NONCE + TAG or not blob.startswith(MAGIC):
            raise VaultError("not a sealed blob")
        nonce, ct, tag = blob[3:3 + NONCE], blob[3 + NONCE:-TAG], blob[-TAG:]
        if not hmac.compare_digest(tag, self._tag(aad, nonce, ct)):
            raise VaultError("wrong key, or the data was altered")
        return bytes(a ^ b for a, b in zip(ct, self._stream(nonce, len(ct))))


def write_atomic(path, data: bytes, mode: int = 0o600):
    """Write via a temporary file and rename, so a crash never leaves half a secret."""
    from pathlib import Path

    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    os.replace(tmp, p)
