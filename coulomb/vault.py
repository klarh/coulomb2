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
        base = hmac.new(self._enc, digestmod=hashlib.sha256)  # (keyed once; copied per block)
        out = bytearray()
        for i in range((n + 31) // 32):
            h = base.copy()
            h.update(nonce + i.to_bytes(8, "big"))
            out += h.digest()
        return bytes(out[:n])

    def _xor(self, data: bytes, nonce: bytes) -> bytes:
        """data XOR the keystream: as whole integers (a byte at a time is ~15x slower)."""
        if not data:
            return b""
        ks = self._stream(nonce, len(data))
        return (int.from_bytes(data, "big") ^ int.from_bytes(ks, "big")).to_bytes(len(data), "big")

    def _tag(self, aad: bytes, nonce: bytes, ct: bytes) -> bytes:
        return hmac.new(self._mac, MAGIC + len(aad).to_bytes(4, "big") + aad + nonce + ct, hashlib.sha256).digest()

    def name_key(self, label: bytes) -> bytes:
        """A key for keyed hashes of names (`label`: what they're for), from this vault's master."""
        return hmac.new(self._mac, b"coulomb-vault/v1/names/" + label, hashlib.sha256).digest()

    def seal(self, data: bytes, aad: bytes = b"") -> bytes:
        nonce = os.urandom(NONCE)
        ct = self._xor(data, nonce)
        return MAGIC + nonce + ct + self._tag(aad, nonce, ct)

    def unseal(self, blob: bytes, aad: bytes = b"") -> bytes:
        if len(blob) < len(MAGIC) + NONCE + TAG or not blob.startswith(MAGIC):
            raise VaultError("not a sealed blob")
        nonce, ct, tag = blob[3:3 + NONCE], blob[3 + NONCE:-TAG], blob[-TAG:]
        if not hmac.compare_digest(tag, self._tag(aad, nonce, ct)):
            raise VaultError("wrong key, or the data was altered")
        return self._xor(ct, nonce)


def same_key(a: Vault, b: Vault) -> bool:
    """Do two vaults seal under the same master key?"""
    return hmac.compare_digest(a._mac, b._mac)


def write_atomic(path, data: bytes, mode: int = 0o600):
    """Write a file whole and durably, so a crash never leaves half a secret (`coulomb.durable`)."""
    from .durable import write_atomic as durable

    durable(path, data, mode)


# --- the command line's vault: device keys sealed under a passphrase ------------------------

KDF_ITERATIONS = 300_000
# {"kdf": "pbkdf2-sha256", "salt": hex, "iterations": n, "wrapped": hex}: the
# vault's random key, sealed under PBKDF2(passphrase), so the passphrase can
# change (`change_passphrase`) without resealing anything. (Older: no
# "wrapped", the vault key being PBKDF2(passphrase) itself; a change converts.)
KDF_FILE = "keys.kdf"
_WRAP_AAD = b"coulomb-vault/v1/wrapped"


def _kdf(passphrase: str, p: dict) -> bytes:
    if len(passphrase) < 8:
        raise VaultError("use a passphrase of at least 8 characters")
    if p.get("kdf") != "pbkdf2-sha256":
        raise VaultError(f"unknown key derivation {p.get('kdf')!r}")
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode(), bytes.fromhex(p["salt"]), int(p["iterations"]), 32)


def _wrap(path, key: bytes, passphrase: str):
    import json
    from pathlib import Path

    p = {"kdf": "pbkdf2-sha256", "salt": os.urandom(16).hex(), "iterations": KDF_ITERATIONS}
    p["wrapped"] = Vault(_kdf(passphrase, p)).seal(key, _WRAP_AAD).hex()
    write_atomic(Path(path) / KDF_FILE, json.dumps(p).encode(), 0o600)


def _vault_key(path, passphrase: str) -> bytes:
    import json
    from pathlib import Path

    f = Path(path) / KDF_FILE
    if not f.exists():
        raise VaultError(f"no {KDF_FILE} in {path}")
    p = json.loads(f.read_text())
    k = _kdf(passphrase, p)
    if "wrapped" not in p:
        return k
    try:
        return Vault(k).unseal(bytes.fromhex(p["wrapped"]), _WRAP_AAD)
    except VaultError:
        raise VaultError("wrong passphrase") from None


def passphrase_vault(path, passphrase: str, create: bool = False) -> Vault:
    """The vault for the device directory `path`, opened with the
    passphrase (a new one, with `keys.kdf`, if `create` and there's none).
    A wrong passphrase raises VaultError."""
    from pathlib import Path

    if create and not (Path(path) / KDF_FILE).exists():
        if len(passphrase) < 8:
            raise VaultError("use a passphrase of at least 8 characters")
        Path(path).mkdir(parents=True, exist_ok=True)
        key = os.urandom(32)
        _wrap(path, key, passphrase)
        return Vault(key)
    return Vault(_vault_key(path, passphrase))


def change_passphrase(path, old: str, new: str):
    """A new passphrase for the device directory `path`: only keys.kdf is
    rewritten. A wrong `old` raises VaultError."""
    key = _vault_key(path, old)
    if len(new) < 8:
        raise VaultError("use a passphrase of at least 8 characters")
    _wrap(path, key, new)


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
