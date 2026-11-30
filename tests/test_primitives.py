"""Encryption primitives (design C.B.1): published RFC vectors, and every
pure-Python implementation checked against the native one in both
directions -- including HPKE with X-Wing against `cryptography`'s own HPKE
("MLKEM768-X25519"), which checks the combiner and the key schedule."""

import hashlib
import os

import pytest

from coulomb import chacha, hpke, mlkem, x25519
from coulomb.crypto import CryptoError

native = pytest.importorskip("cryptography.hazmat.primitives.hpke")


@pytest.fixture
def pure(monkeypatch):
    """Force every primitive onto its pure-Python path."""
    monkeypatch.setattr(x25519, "_scalarmult", x25519._ladder)
    monkeypatch.setattr(chacha, "_seal", chacha._py_seal)
    monkeypatch.setattr(chacha, "_open", chacha._py_open)
    for name in ("_n_public", "_n_encaps", "_n_decaps"):
        monkeypatch.setattr(mlkem, name, None)


def test_x25519_rfc7748(pure):
    k = bytes.fromhex("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4")
    u = bytes.fromhex("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c")
    assert x25519.shared(k, u).hex() == "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552"
    a, b = os.urandom(32), os.urandom(32)
    assert x25519.shared(a, x25519.public(b)) == x25519.shared(b, x25519.public(a))
    with pytest.raises(CryptoError, match="small-order"):
        x25519.shared(a, bytes(32))


def test_x25519_native_agrees():
    for _ in range(5):
        a, b = os.urandom(32), os.urandom(32)
        assert x25519._ladder(a, x25519.public(b)) == x25519.shared(a, x25519.public(b))


def test_chacha20poly1305_rfc8439(pure):
    key = bytes(range(0x80, 0xA0))
    nonce = bytes.fromhex("070000004041424344454647")
    aad = bytes.fromhex("50515253c0c1c2c3c4c5c6c7")
    pt = (b"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, "
          b"sunscreen would be it.")
    out = chacha.seal(key, nonce, pt, aad)
    assert out[:16].hex() == "d31a8d34648e60db7b86afbc53ef7ec2"
    assert out[-16:].hex() == "1ae10b594f09e26a7e902ecbd0600691"
    assert chacha.open(key, nonce, out, aad) == pt
    for bad in (out[:-1] + bytes([out[-1] ^ 1]), bytes([out[0] ^ 1]) + out[1:]):
        with pytest.raises(CryptoError):
            chacha.open(key, nonce, bad, aad)
    with pytest.raises(CryptoError):
        chacha.open(key, nonce, out, aad + b"x")


def test_chacha_native_agrees():
    for n in (0, 1, 63, 64, 65, 300):
        key, nonce, pt, aad = os.urandom(32), os.urandom(12), os.urandom(n), os.urandom(n % 7)
        assert chacha._py_seal(key, nonce, pt, aad) == chacha.seal(key, nonce, pt, aad)


def test_hkdf_rfc5869():
    okm = hpke.hkdf(bytes([0x0B] * 22), bytes(range(0xF0, 0xFA)), 42, salt=bytes(range(13)))
    assert okm.hex() == ("3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                         "34007208d5b887185865")


def test_mlkem_pure_and_native_agree():
    from cryptography.hazmat.primitives.asymmetric.mlkem import (
        MLKEM768PrivateKey,
        MLKEM768PublicKey,
    )

    for _ in range(3):
        seed = os.urandom(64)
        ek, _dk = mlkem._py_expand(seed)
        nat = MLKEM768PrivateKey.from_seed_bytes(seed)
        assert ek == nat.public_key().public_bytes_raw() == mlkem.public(seed)
        ss, ct = MLKEM768PublicKey.from_public_bytes(ek).encapsulate()
        assert mlkem._py_decaps(seed, ct) == ss
        k2, c2 = mlkem._py_encaps(ek, os.urandom(32))
        assert nat.decapsulate(c2) == k2
        bad = bytes([c2[5] ^ 1]).join([c2[:5], c2[6:]])  # implicit rejection must agree too
        assert mlkem._py_decaps(seed, bad) == nat.decapsulate(bad) != k2
    with pytest.raises(CryptoError, match="range"):
        mlkem.encaps(b"\xff" * mlkem.EK_LEN)


def _native_key(sk):
    from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    m_seed, x_sk = hpke._expand(sk)
    return native.MLKEM768X25519PrivateKey(MLKEM768PrivateKey.from_seed_bytes(m_seed),
                                           X25519PrivateKey.from_private_bytes(x_sk))


SUITE = native.Suite(native.KEM.MLKEM768_X25519, native.KDF.HKDF_SHA256, native.AEAD.CHACHA20_POLY1305) \
    if hasattr(native, "Suite") else None


@pytest.mark.parametrize("backend", ["native", "pure"])
def test_hpke_xwing_interoperates_with_native(backend, request):
    if backend == "pure":
        request.getfixturevalue("pure")
    sk = hpke.xwing_generate()
    pk = hpke.xwing_public(sk)
    assert len(pk) == hpke.PK_LEN == 1216
    enc, ct = hpke.seal(pk, b"follow c1i...", info=b"coulomb-box/v1")
    assert len(enc) == hpke.ENC_LEN == 1120
    assert SUITE.decrypt(enc + ct, _native_key(sk), info=b"coulomb-box/v1") == b"follow c1i..."
    theirs = SUITE.encrypt(b"from native", _native_key(sk).public_key(), info=b"i")
    assert hpke.open(sk, theirs[:hpke.ENC_LEN], theirs[hpke.ENC_LEN:], info=b"i") == b"from native"
    with pytest.raises(CryptoError):
        hpke.open(sk, enc, ct, info=b"another context")
    with pytest.raises(CryptoError):
        hpke.open(hpke.xwing_generate(), enc, ct, info=b"coulomb-box/v1")


def test_hpke_regression_vector(pure):
    """Deterministic (fixed key and encapsulation randomness): any change to
    the suite shows up here. Regenerate only on purpose."""
    sk, eseed = bytes(range(32)), bytes(range(64, 128))
    pk = hpke.xwing_public(sk)
    enc, ct = hpke.seal(pk, b"coulomb", info=b"coulomb-box/v1", aad=b"a", eseed=eseed)
    assert hpke.open(sk, enc, ct, info=b"coulomb-box/v1", aad=b"a") == b"coulomb"
    digest = hashlib.sha256(pk + enc + ct).hexdigest()
    assert digest == REGRESSION, digest


REGRESSION = "02f1df21c0f65c4a26453c789b4d4659a3815ec122722bba829ee6605366ac81"
