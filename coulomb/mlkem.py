"""ML-KEM-768 (FIPS 203): native (`cryptography`) when available, else pure
Python (not constant-time; `BACKEND` says which).

A decapsulation key is kept as its 64-byte seed d || z (FIPS 203 §7.1's
compact form, the same as `cryptography`'s `from_seed_bytes`); `keygen`
expands it. Encapsulation keys are 1184 bytes, ciphertexts 1088, shared
secrets 32.
"""

from __future__ import annotations

import hashlib
import os

from .crypto import CryptoError

Q, N, K = 3329, 256, 3
ETA1 = ETA2 = 2
DU, DV = 10, 4
EK_LEN, CT_LEN, SEED_LEN, SS_LEN = 384 * K + 32, 32 * (DU * K + DV), 64, 32


def _bitrev7(i):
    return int(f"{i:07b}"[::-1], 2)


ZETAS = [pow(17, _bitrev7(i), Q) for i in range(128)]
GAMMAS = [pow(17, 2 * _bitrev7(i) + 1, Q) for i in range(128)]


def _ntt(f):
    f = list(f)
    i, length = 1, 128
    while length >= 2:
        for start in range(0, N, 2 * length):
            z = ZETAS[i]
            i += 1
            for j in range(start, start + length):
                t = z * f[j + length] % Q
                f[j + length] = (f[j] - t) % Q
                f[j] = (f[j] + t) % Q
        length //= 2
    return f


def _intt(f):
    f = list(f)
    i, length = 127, 2
    while length <= 128:
        for start in range(0, N, 2 * length):
            z = ZETAS[i]
            i -= 1
            for j in range(start, start + length):
                t = f[j]
                f[j] = (t + f[j + length]) % Q
                f[j + length] = z * (f[j + length] - t) % Q
        length *= 2
    return [x * 3303 % Q for x in f]


def _mul(f, g):
    h = [0] * N
    for i in range(128):
        a0, a1, b0, b1 = f[2 * i], f[2 * i + 1], g[2 * i], g[2 * i + 1]
        h[2 * i] = (a0 * b0 + a1 * b1 * GAMMAS[i]) % Q
        h[2 * i + 1] = (a0 * b1 + a1 * b0) % Q
    return h


def _add(f, g):
    return [(a + b) % Q for a, b in zip(f, g, strict=True)]


def _encode(f, d):
    v = 0
    for i, a in enumerate(f):
        v |= a << (d * i)
    return v.to_bytes(32 * d, "little")


def _decode(b, d):
    v, m = int.from_bytes(b, "little"), (1 << d) - 1
    out = [(v >> (d * i)) & m for i in range(N)]
    return [a % Q for a in out] if d == 12 else out


def _compress(f, d):
    return [((x << (d + 1)) + Q) // (2 * Q) % (1 << d) for x in f]


def _decompress(f, d):
    return [(Q * y + (1 << (d - 1))) >> d for y in f]


def _sample_ntt(seed: bytes):
    out, n = [], 840
    while True:
        buf = hashlib.shake_128(seed).digest(n)
        out.clear()
        for i in range(0, n - 2, 3):
            d1 = buf[i] + 256 * (buf[i + 1] % 16)
            d2 = buf[i + 1] // 16 + 16 * buf[i + 2]
            if d1 < Q:
                out.append(d1)
            if d2 < Q and len(out) < N:
                out.append(d2)
            if len(out) == N:
                return out
        n *= 2


def _cbd(b: bytes, eta: int):
    bits = int.from_bytes(b, "little")
    f = []
    for i in range(N):
        x = sum((bits >> (2 * i * eta + j)) & 1 for j in range(eta))
        y = sum((bits >> (2 * i * eta + eta + j)) & 1 for j in range(eta))
        f.append((x - y) % Q)
    return f


def _prf(s: bytes, b: int, eta: int) -> bytes:
    return hashlib.shake_256(s + bytes([b])).digest(64 * eta)


def _g(b: bytes):
    h = hashlib.sha3_512(b).digest()
    return h[:32], h[32:]


def _h(b: bytes) -> bytes:
    return hashlib.sha3_256(b).digest()


def _matrix(rho):
    return [[_sample_ntt(rho + bytes([j, i])) for j in range(K)] for i in range(K)]


def _pke_keygen(d: bytes):
    rho, sigma = _g(d + bytes([K]))
    a = _matrix(rho)
    s = [_ntt(_cbd(_prf(sigma, i, ETA1), ETA1)) for i in range(K)]
    e = [_ntt(_cbd(_prf(sigma, K + i, ETA1), ETA1)) for i in range(K)]
    t = []
    for i in range(K):
        acc = e[i]
        for j in range(K):
            acc = _add(acc, _mul(a[i][j], s[j]))
        t.append(acc)
    return b"".join(_encode(x, 12) for x in t) + rho, b"".join(_encode(x, 12) for x in s)


def _pke_encrypt(ek: bytes, m: bytes, r: bytes) -> bytes:
    t = [_decode(ek[384 * i:384 * (i + 1)], 12) for i in range(K)]
    a = _matrix(ek[384 * K:])
    y = [_ntt(_cbd(_prf(r, i, ETA1), ETA1)) for i in range(K)]
    e1 = [_cbd(_prf(r, K + i, ETA2), ETA2) for i in range(K)]
    e2 = _cbd(_prf(r, 2 * K, ETA2), ETA2)
    u = []
    for i in range(K):
        acc = [0] * N
        for j in range(K):
            acc = _add(acc, _mul(a[j][i], y[j]))
        u.append(_add(_intt(acc), e1[i]))
    acc = [0] * N
    for i in range(K):
        acc = _add(acc, _mul(t[i], y[i]))
    v = _add(_add(_intt(acc), e2), _decompress(_decode(m, 1), 1))
    return b"".join(_encode(_compress(x, DU), DU) for x in u) + _encode(_compress(v, DV), DV)


def _pke_decrypt(dk: bytes, c: bytes) -> bytes:
    u = [_decompress(_decode(c[32 * DU * i:32 * DU * (i + 1)], DU), DU) for i in range(K)]
    v = _decompress(_decode(c[32 * DU * K:], DV), DV)
    s = [_decode(dk[384 * i:384 * (i + 1)], 12) for i in range(K)]
    acc = [0] * N
    for i in range(K):
        acc = _add(acc, _mul(s[i], _ntt(u[i])))
    w = [(a - b) % Q for a, b in zip(v, _intt(acc), strict=True)]
    return _encode(_compress(w, 1), 1)


def _py_expand(seed: bytes):
    """(ek, dk) from the 64-byte seed (ML-KEM.KeyGen_internal)."""
    d, z = seed[:32], seed[32:]
    ek, dk_pke = _pke_keygen(d)
    return ek, dk_pke + ek + _h(ek) + z


def _py_encaps(ek: bytes, m: bytes):
    key, r = _g(m + _h(ek))
    return key, _pke_encrypt(ek, m, r)


def _py_decaps(seed: bytes, c: bytes) -> bytes:
    ek, dk = _py_expand(seed)
    dk_pke, h, z = dk[:384 * K], dk[768 * K + 32:768 * K + 64], dk[768 * K + 64:]
    m = _pke_decrypt(dk_pke, c)
    key, r = _g(m + h)
    reject = hashlib.shake_256(z + c).digest(32)
    return key if _pke_encrypt(ek, m, r) == c else reject


def _check_ek(ek: bytes):
    if not isinstance(ek, bytes) or len(ek) != EK_LEN:
        raise CryptoError("an ML-KEM-768 encapsulation key is 1184 bytes")
    for i in range(K):  # modulus check (FIPS 203 §7.2)
        part = ek[384 * i:384 * (i + 1)]
        if _encode(_decode(part, 12), 12) != part:
            raise CryptoError("ML-KEM-768 encapsulation key out of range")


def _select():
    try:
        from cryptography.hazmat.primitives.asymmetric.mlkem import (
            MLKEM768PrivateKey,
            MLKEM768PublicKey,
        )
    except ImportError:
        return "python", None, None, None

    def public(seed):
        return MLKEM768PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw()

    def encaps(ek):
        return MLKEM768PublicKey.from_public_bytes(ek).encapsulate()

    def decaps(seed, c):
        return MLKEM768PrivateKey.from_seed_bytes(seed).decapsulate(c)

    return "cryptography", public, encaps, decaps


BACKEND, _n_public, _n_encaps, _n_decaps = _select()


def generate() -> bytes:
    return os.urandom(SEED_LEN)


def public(seed: bytes) -> bytes:
    """The encapsulation key of a 64-byte seed."""
    if not isinstance(seed, bytes) or len(seed) != SEED_LEN:
        raise CryptoError("an ML-KEM-768 seed is 64 bytes")
    return _n_public(seed) if _n_public else _py_expand(seed)[0]


def encaps(ek: bytes, m: bytes | None = None) -> tuple[bytes, bytes]:
    """(shared secret, ciphertext). `m`: 32 bytes of randomness, for
    deterministic tests only (forces the pure-Python path)."""
    _check_ek(ek)
    if m is None and _n_encaps:
        return _n_encaps(ek)
    return _py_encaps(ek, os.urandom(32) if m is None else m)


def decaps(seed: bytes, c: bytes) -> bytes:
    if not isinstance(c, bytes) or len(c) != CT_LEN:
        raise CryptoError("an ML-KEM-768 ciphertext is 1088 bytes")
    public(seed)  # checks the seed
    return _n_decaps(seed, c) if _n_decaps else _py_decaps(seed, c)
