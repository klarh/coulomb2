"""Algorithm registry, domain-separated hashing and signing (design §II.1, §II.3)."""

from __future__ import annotations

import hashlib
import os

from . import ed25519
from .codec import encode

BACKEND, _Signer, _verify = ed25519.select()  # PyNaCl, cryptography, or pure Python

HASH_SHA256 = 0x01
SIG_ED25519 = 0x01

HASH_LEN = {HASH_SHA256: 32}
KEY_LEN = {SIG_ED25519: 32}
SIG_LEN = {SIG_ED25519: 64}

DOMAINS = frozenset(
    {
        "identity-genesis",
        "object",
        "recovery-policy",
        "recovery",
        "authority",
        "commit",
        "checkpoint",
        "tree-node",
        "tree-boundary",
        "pack",
        "retired",
        "admin",
        "devkeys",
        "box-proposal",
        "onetime-prekey",
        "service-request",
        "ephemeral",
        "service-response",
        "mls-commit",
        "mls-group-info",
        "mls-message",
        "sequencer-entry",
        "room-entry",
        "moderation-log",
    }
)


class CryptoError(ValueError):
    pass


def _prefix(domain: str) -> bytes:
    if domain not in DOMAINS:
        raise CryptoError(f"unregistered domain {domain!r}")
    return b"coulomb/v1\x00" + domain.encode("ascii") + b"\x00"


def hasher(domain: str, alg: int = HASH_SHA256):
    """Streaming tagged hash; call .update() then digest_of(h)."""
    if alg != HASH_SHA256:
        raise CryptoError(f"unsupported hash algorithm {alg}")
    h = hashlib.sha256()
    h.update(_prefix(domain))
    return h


def tagged_hash(domain: str, data: bytes, alg: int = HASH_SHA256) -> bytes:
    h = hasher(domain, alg)
    h.update(data)
    return bytes([alg]) + h.digest()


def check_digest(d: bytes) -> int:
    if not isinstance(d, bytes) or len(d) < 1 or HASH_LEN.get(d[0]) != len(d) - 1:
        raise CryptoError("malformed or unsupported digest")
    return d[0]


def check_pubkey(k: bytes) -> None:
    if not isinstance(k, bytes) or len(k) < 1 or KEY_LEN.get(k[0]) != len(k) - 1:
        raise CryptoError("malformed or unsupported public key")


def struct_digest(domain: str, struct: dict, alg: int = HASH_SHA256) -> bytes:
    return tagged_hash(domain, encode(struct), alg)


def _sig_message(domain: str, body: dict) -> bytes:
    _prefix(domain)  # validates the domain
    return b"coulomb-sig/v1\x00" + domain.encode("ascii") + b"\x00" + encode(body)


class SigningKey:
    """Ed25519 signing key. Stored as 32-byte seed."""

    def __init__(self, seed: bytes):
        self._sk = _Signer(bytes(seed))
        self.seed = bytes(seed)
        self.public = bytes([SIG_ED25519]) + self._sk.public

    @classmethod
    def generate(cls) -> SigningKey:
        return cls(os.urandom(32))

    def sign(self, domain: str, body: dict) -> bytes:
        return bytes([SIG_ED25519]) + self._sk.sign(_sig_message(domain, body))

    def sign_struct(self, domain: str, body: dict, field: str = "sig") -> dict:
        if field in body:
            raise CryptoError("body already has a signature field")
        return {**body, field: self.sign(domain, body)}


def verify(public: bytes, domain: str, body: dict, sig: bytes) -> bool:
    try:
        check_pubkey(public)
    except CryptoError:
        return False
    if not isinstance(sig, bytes) or len(sig) != 1 + SIG_LEN[SIG_ED25519] or sig[0] != SIG_ED25519:
        return False
    return _verify(public[1:], _sig_message(domain, body), sig[1:])


def verify_struct(public: bytes, domain: str, struct: dict, field: str = "sig") -> bool:
    if field not in struct:
        return False
    body = {k: v for k, v in struct.items() if k != field}
    return verify(public, domain, body, struct[field])
