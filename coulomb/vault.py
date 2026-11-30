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


# --- the command line's vault: device keys sealed under a passphrase ------------------------

KDF_ITERATIONS = 300_000
KDF_FILE = "keys.kdf"  # {"kdf": "pbkdf2-sha256", "salt": hex, "iterations": n}: no secret


def passphrase_vault(path, passphrase: str, create: bool = False) -> Vault:
    """A vault from PBKDF2(passphrase) for the device directory `path`; the
    salt and work factor are kept in `keys.kdf` (created if `create`)."""
    import json
    from pathlib import Path

    if len(passphrase) < 8:
        raise VaultError("use a passphrase of at least 8 characters")
    f = Path(path) / KDF_FILE
    if f.exists():
        p = json.loads(f.read_text())
    elif create:
        Path(path).mkdir(parents=True, exist_ok=True)
        p = {"kdf": "pbkdf2-sha256", "salt": os.urandom(16).hex(), "iterations": KDF_ITERATIONS}
        write_atomic(f, json.dumps(p).encode(), 0o644)
    else:
        raise VaultError(f"no {KDF_FILE} in {path}")
    if p.get("kdf") != "pbkdf2-sha256":
        raise VaultError(f"unknown key derivation {p.get('kdf')!r}")
    return Vault(hashlib.pbkdf2_hmac("sha256", passphrase.encode(), bytes.fromhex(p["salt"]),
                                     int(p["iterations"]), 32))


def cli_vault(path, create: bool = False, confirm: bool = False) -> Vault | None:
    """The vault for a device directory used from the command line: the
    passphrase from COULOMB_PASSPHRASE, or asked on the terminal. None for a
    directory whose keys are plaintext (made with --plaintext, or before
    sealing: `coulomb seal`)."""
    import getpass
    import sys
    from pathlib import Path

    if not create and not (Path(path) / KDF_FILE).exists():
        return None
    pw = os.environ.get("COULOMB_PASSPHRASE")
    if pw is None:
        if not sys.stdin.isatty():
            raise VaultError("this device's keys are sealed: set COULOMB_PASSPHRASE or run in a terminal")
        pw = getpass.getpass("Passphrase for this device's keys: ")
        if confirm and getpass.getpass("Again: ") != pw:
            raise VaultError("the passphrases differ")
    return passphrase_vault(path, pw, create)
