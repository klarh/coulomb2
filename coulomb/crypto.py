"""Algorithm registry, domain-separated hashing and signing (design §II.1, §II.3).

Signature algorithms (keys and signatures start with their algorithm byte):
  1  Ed25519
  2  Ed25519 + ML-DSA-65 (hybrid): both halves must verify. A key also carries
     its *light* domains, a bitmask over LIGHT_DOMAINS: for those, the key may
     sign with its Ed25519 half alone (an algorithm-1 signature), the rest
     need the hybrid signature. Domains outside LIGHT_DOMAINS (identity
     records: authority, admin certs, recovery, devkeys, box proposals) are
     always hybrid. The mask is in the key, so whoever publishes the key
     (an authority, a devkeys record) fixes it, and a verifier needs nothing
     else; changing it is a new key. `suites.SIGNING` lists what this code
     verifies, `suites.SIGN_PRESETS` the masks an identity can choose.
"""

from __future__ import annotations

import hashlib
import os

from . import ed25519
from .codec import encode

BACKEND, _Signer, _verify = ed25519.select()  # PyNaCl, cryptography, or pure Python

HASH_SHA256 = 0x01
SIG_ED25519 = 0x01
SIG_HYBRID = 0x02  # Ed25519 + ML-DSA-65

MASK_LEN = 4  # a hybrid key's light-domain mask
ML_PK_LEN, ML_SIG_LEN = 1952, 3309  # (coulomb.mldsa, imported when first used: it imports this module)
HASH_LEN = {HASH_SHA256: 32}
KEY_LEN = {SIG_ED25519: 32, SIG_HYBRID: MASK_LEN + 32 + ML_PK_LEN}
SIG_LEN = {SIG_ED25519: 64, SIG_HYBRID: 64 + ML_SIG_LEN}
HYBRID_CTX = b"coulomb-sig/v2"  # (the ML-DSA context of a hybrid signature)

DOMAINS = frozenset(
    {
        "identity-genesis",
        "object",
        "recovery-policy",
        "recovery",
        "self-recovery",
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
        "moderation-head",
    }
)


# Domains a hybrid key may sign with its Ed25519 half alone, if its mask says so.
# Append only: a domain's position is its bit in every key's mask.
LIGHT_DOMAINS = (
    "commit",
    "checkpoint",
    "mls-commit",
    "mls-group-info",
    "mls-message",
    "ephemeral",
    "onetime-prekey",
    "service-request",
    "service-response",
    "sequencer-entry",
    "room-entry",
    "moderation-log",
)


class CryptoError(ValueError):
    pass


def light_mask(light) -> bytes:
    bits = 0
    for d in light:
        if d not in LIGHT_DOMAINS:
            raise CryptoError(f"{d!r} can't be signed with Ed25519 alone (identity records always take the hybrid)")
        bits |= 1 << LIGHT_DOMAINS.index(d)
    return bits.to_bytes(MASK_LEN, "little")


def light_of(mask: bytes) -> frozenset:
    bits = int.from_bytes(mask, "little")
    if bits >> len(LIGHT_DOMAINS):
        raise CryptoError("a light-domain mask names domains this version doesn't know")
    return frozenset(d for i, d in enumerate(LIGHT_DOMAINS) if bits >> i & 1)


def key_spec(public: bytes) -> tuple[int, frozenset]:
    """(algorithm, light domains) of a public key: what a key made alike would be."""
    check_pubkey(public)
    if public[0] == SIG_HYBRID:
        return SIG_HYBRID, light_of(public[1:1 + MASK_LEN])
    return public[0], frozenset()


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
    if not isinstance(k, bytes) or len(k) < 1:
        raise CryptoError("malformed public key")
    if k[0] not in KEY_LEN:
        from .suites import why_not_sign

        raise CryptoError(why_not_sign(k[0]))
    if KEY_LEN[k[0]] != len(k) - 1:
        raise CryptoError("malformed public key")
    if k[0] == SIG_HYBRID:
        light_of(k[1:1 + MASK_LEN])


def struct_digest(domain: str, struct: dict, alg: int = HASH_SHA256) -> bytes:
    return tagged_hash(domain, encode(struct), alg)


def _sig_message(domain: str, body: dict, version: bytes = b"v1") -> bytes:
    _prefix(domain)  # validates the domain
    return b"coulomb-sig/" + version + b"\x00" + domain.encode("ascii") + b"\x00" + encode(body)


def _mldsa():
    from . import mldsa

    return mldsa


def _ml_seed(seed: bytes) -> bytes:
    """A hybrid key's ML-DSA seed, from the same 32-byte seed as its Ed25519
    half (one secret to keep; Ed25519's own key is a hash of the seed too,
    so solving its discrete log yields neither the seed nor this)."""
    return hashlib.shake_256(b"coulomb-mldsa65/v1\x00" + seed).digest(32)


class SigningKey:
    """A signing key, stored as a 32-byte seed. `alg` and `light` say what it
    is (see the module docstring); the same seed makes the same keys."""

    def __init__(self, seed: bytes, alg: int = SIG_ED25519, light=()):
        self._sk = _Signer(bytes(seed))
        self.seed = bytes(seed)
        self.ed_public = bytes([SIG_ED25519]) + self._sk.public
        self.alg = alg
        if alg == SIG_ED25519:
            if light:
                raise CryptoError("an Ed25519 key has no light domains")
            self.light, self.public = frozenset(), self.ed_public
        elif alg == SIG_HYBRID:
            self.light = frozenset(light)
            self.public = (bytes([SIG_HYBRID]) + light_mask(self.light) + self._sk.public
                           + _mldsa().public(_ml_seed(self.seed)))
        else:
            from .suites import why_not_sign

            raise CryptoError(why_not_sign(alg))

    @property
    def spec(self) -> tuple[int, frozenset]:
        return self.alg, self.light

    @classmethod
    def from_file(cls, data: bytes) -> SigningKey:
        """A key as `key_file` writes it (a bare 32-byte seed: Ed25519)."""
        if not isinstance(data, bytes) or len(data) not in (32, 32 + 1 + MASK_LEN):
            raise CryptoError("not a signing key")
        if len(data) == 32:
            return cls(data)
        return cls(data[:32], data[32], light_of(data[33:]))

    @classmethod
    def generate(cls, alg: int = SIG_ED25519, light=()) -> SigningKey:
        return cls(os.urandom(32), alg, light)

    @classmethod
    def like(cls, seed: bytes, public: bytes) -> SigningKey:
        """The key of `seed` that is `public` (its algorithm and mask taken from
        it). Raises CryptoError if the seed doesn't make that key."""
        alg, light = key_spec(public)
        k = cls(seed, alg, light)
        if k.public != public:
            raise CryptoError("that seed doesn't make this key")
        return k

    def sign(self, domain: str, body: dict) -> bytes:
        if self.alg == SIG_ED25519 or domain in self.light:
            return bytes([SIG_ED25519]) + self._sk.sign(_sig_message(domain, body))
        msg = _sig_message(domain, body, b"v2")
        return (bytes([SIG_HYBRID]) + self._sk.sign(msg)
                + _mldsa().sign(_ml_seed(self.seed), msg, HYBRID_CTX))

    def sign_struct(self, domain: str, body: dict, field: str = "sig") -> dict:
        if field in body:
            raise CryptoError("body already has a signature field")
        return {**body, field: self.sign(domain, body)}


def key_file(key: SigningKey) -> bytes:
    """A key to keep in a file or a variable: its seed, and (unless it's
    Ed25519, kept as the bare seed as before) its algorithm and light mask."""
    if key.alg == SIG_ED25519:
        return key.seed
    return key.seed + bytes([key.alg]) + light_mask(key.light)


def verify(public: bytes, domain: str, body: dict, sig: bytes) -> bool:
    """A hybrid key's signature must be hybrid, unless `domain` is one of the
    key's light domains: then its Ed25519 half alone may sign (algorithm 1)."""
    try:
        alg, light = key_spec(public)
    except CryptoError:
        return False
    if not isinstance(sig, bytes) or len(sig) < 1 or SIG_LEN.get(sig[0]) != len(sig) - 1:
        return False
    if alg == SIG_ED25519:
        return sig[0] == SIG_ED25519 and _verify(public[1:], _sig_message(domain, body), sig[1:])
    ed = public[1 + MASK_LEN:1 + MASK_LEN + 32]
    if sig[0] == SIG_ED25519:
        return domain in light and _verify(ed, _sig_message(domain, body), sig[1:])
    msg = _sig_message(domain, body, b"v2")
    return (sig[0] == SIG_HYBRID and _verify(ed, msg, sig[1:65])
            and _mldsa().verify(public[1 + MASK_LEN + 32:], msg, sig[65:], HYBRID_CTX))


def verify_struct(public: bytes, domain: str, struct: dict, field: str = "sig") -> bool:
    if field not in struct:
        return False
    body = {k: v for k, v in struct.items() if k != field}
    return verify(public, domain, body, struct[field])
