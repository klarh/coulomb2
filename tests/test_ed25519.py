"""Every Ed25519 backend accepts exactly the same signatures (libsodium's
strict rules), including adversarial encodings."""

import hashlib
import os

import pytest

from coulomb import ed25519
from coulomb.ed25519 import L, P, PureSigner, pure_verify

BACKENDS = []
for name in ("nacl", "cryptography", "pure"):
    try:
        BACKENDS.append(ed25519.select(name))
    except ImportError:
        pass

# RFC 8032 §7.1 test 2
SEED = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
PUB = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
SIG = bytes.fromhex("92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
                    "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00")
MSG = bytes.fromhex("72")


def test_rfc8032_vector():
    s = PureSigner(SEED)
    assert s.public == PUB and s.sign(MSG) == SIG
    for _, signer, verify in BACKENDS:
        assert signer(SEED).public == PUB and signer(SEED).sign(MSG) == SIG
        assert verify(PUB, MSG, SIG) and not verify(PUB, b"\x73", SIG)


def cases():
    out = []
    for i in range(12):
        seed = hashlib.sha256(b"k%d" % i).digest()
        s = PureSigner(seed)
        msg = os.urandom(i * 7)
        sig = s.sign(msg)
        out.append((s.public, msg, sig))
        bad = bytearray(sig)
        bad[i % 64] ^= 1 << (i % 8)
        out.append((s.public, msg, bytes(bad)))
        # non-canonical S (S + L): libsodium rejects
        S = int.from_bytes(sig[32:], "little") + L
        if S < 2**256:
            out.append((s.public, msg, sig[:32] + S.to_bytes(32, "little")))
    # small-order public key (the identity point) with R = identity, S = 0:
    ident = (1).to_bytes(32, "little")
    out.append((ident, b"anything", ident + bytes(32)))
    # non-canonical y >= p encodings of a point
    out.append(((P + 1).to_bytes(32, "little"), b"m", ident + bytes(32)))
    # a small-order point of order 8 as R
    r8 = bytes.fromhex("c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a")
    seed = hashlib.sha256(b"x").digest()
    out.append((PureSigner(seed).public, b"m", r8 + bytes(32)))
    return out


@pytest.mark.parametrize("backend", BACKENDS, ids=[b[0] for b in BACKENDS])
def test_backends_agree(backend):
    _, _, verify = backend
    for pub, msg, sig in cases():
        assert verify(pub, msg, sig) == pure_verify(pub, msg, sig), (pub.hex(), sig.hex())
