"""ML-DSA-65 (FIPS 204): native (`cryptography`) when available, else pure
Python (not constant-time; `BACKEND` says which).

A signing key is kept as its 32-byte seed xi (FIPS 204's KeyGen input, the
same as `cryptography`'s `from_seed_bytes`); public keys are 1952 bytes,
signatures 3309. Signing is "pure" ML-DSA (the message itself, with a
context string), hedged: each signature draws fresh randomness, so two
signatures of one message differ; both verify.
"""

from __future__ import annotations

import hashlib
import os

from .crypto import CryptoError

Q, N, D = 8380417, 256, 13
K, L = 6, 5
ETA, TAU, OMEGA = 4, 49, 55
GAMMA1, GAMMA2 = 1 << 19, (Q - 1) // 32
BETA = TAU * ETA
CT_LEN = 48  # lambda / 4
SEED_LEN, PK_LEN, SIG_LEN = 32, 32 + 32 * K * 10, CT_LEN + L * 32 * 20 + OMEGA + K
CTX_MAX = 255


def _brv8(i):
    return int(f"{i:08b}"[::-1], 2)


ZETAS = [pow(1753, _brv8(i), Q) for i in range(256)]
N_INV = 8347681  # 256^-1 mod q


# --- arithmetic ---------------------------------------------------------------------------


def _ntt(w):
    w = list(w)
    m, length = 0, 128
    while length >= 1:
        for start in range(0, N, 2 * length):
            m += 1
            z = ZETAS[m]
            for j in range(start, start + length):
                t = z * w[j + length] % Q
                w[j + length] = (w[j] - t) % Q
                w[j] = (w[j] + t) % Q
        length //= 2
    return w


def _intt(w):
    w = list(w)
    m, length = 256, 1
    while length < N:
        for start in range(0, N, 2 * length):
            m -= 1
            z = Q - ZETAS[m]
            for j in range(start, start + length):
                t = w[j]
                w[j] = (t + w[j + length]) % Q
                w[j + length] = z * (t - w[j + length]) % Q
        length *= 2
    return [x * N_INV % Q for x in w]


def _pmul(a, b):
    return [x * y % Q for x, y in zip(a, b, strict=True)]


def _padd(a, b):
    return [(x + y) % Q for x, y in zip(a, b, strict=True)]


def _psub(a, b):
    return [(x - y) % Q for x, y in zip(a, b, strict=True)]


def _mat_vec(a_hat, v_hat):
    """A^ o v^ (both in the NTT domain), back out of it."""
    out = []
    for row in a_hat:
        acc = [0] * N
        for a, v in zip(row, v_hat, strict=True):
            acc = _padd(acc, _pmul(a, v))
        out.append(_intt(acc))
    return out


def _centered(r, alpha):
    r %= alpha
    return r - alpha if r > alpha // 2 else r


def _norm(vec):
    """||v||_inf over a vector of polynomials (coefficients mod q)."""
    return max(abs(_centered(c, Q)) for p in vec for c in p)


def _power2round(r):
    r %= Q
    r0 = _centered(r, 1 << D)
    return (r - r0) >> D, r0


def _decompose(r):
    r %= Q
    r0 = _centered(r, 2 * GAMMA2)
    if r - r0 == Q - 1:
        return 0, r0 - 1
    return (r - r0) // (2 * GAMMA2), r0


def _high(r):
    return _decompose(r)[0]


def _low(r):
    return _decompose(r)[1]


def _use_hint(h, r):
    r1, r0 = _decompose(r)
    if h:
        return (r1 + 1) % 16 if r0 > 0 else (r1 - 1) % 16
    return r1


# --- sampling -----------------------------------------------------------------------------


def _rej_ntt_poly(seed: bytes):
    xof = hashlib.shake_128(seed)
    out, n = [], 840
    while True:
        buf = xof.digest(n)
        out = []
        for i in range(0, n - 2, 3):
            c = buf[i] | buf[i + 1] << 8 | (buf[i + 2] & 0x7F) << 16
            if c < Q:
                out.append(c)
                if len(out) == N:
                    return out
        n *= 2


def _expand_a(rho: bytes):
    return [[_rej_ntt_poly(rho + bytes([s, r])) for s in range(L)] for r in range(K)]


def _rej_bounded_poly(seed: bytes):
    xof = hashlib.shake_256(seed)
    n = 272
    while True:
        out = []
        for z in xof.digest(n):
            for b in (z & 15, z >> 4):
                if b < 9:
                    out.append((ETA - b) % Q)
                    if len(out) == N:
                        return out
        n *= 2


def _expand_s(rho1: bytes):
    s1 = [_rej_bounded_poly(rho1 + r.to_bytes(2, "little")) for r in range(L)]
    s2 = [_rej_bounded_poly(rho1 + (r + L).to_bytes(2, "little")) for r in range(K)]
    return s1, s2


def _bit_unpack(data: bytes, a: int, bits: int):
    """Coefficients packed as b - w (each `bits` bits): back to w mod q."""
    v = int.from_bytes(data, "little")
    mask = (1 << bits) - 1
    return [(a - ((v >> (bits * i)) & mask)) % Q for i in range(N)]


def _expand_mask(rho2: bytes, kappa: int):
    return [_bit_unpack(hashlib.shake_256(rho2 + (kappa + r).to_bytes(2, "little")).digest(640), GAMMA1, 20)
            for r in range(L)]


def _sample_in_ball(ct: bytes):
    xof = hashlib.shake_256(ct)
    buf = xof.digest(8 + 4 * TAU + 256)
    while True:
        signs, pos, c, ok = int.from_bytes(buf[:8], "little"), 8, [0] * N, True
        for i in range(N - TAU, N):
            while pos < len(buf) and buf[pos] > i:
                pos += 1
            if pos >= len(buf):
                ok = False
                break
            j = buf[pos]
            pos += 1
            c[i] = c[j]
            c[j] = Q - 1 if (signs >> (i + TAU - N)) & 1 else 1
        if ok:
            return c
        buf = xof.digest(2 * len(buf))


# --- encodings ----------------------------------------------------------------------------


def _simple_pack(polys, bits):
    v, shift = 0, 0
    for p in polys:
        for c in p:
            v |= c << shift
            shift += bits
    return v.to_bytes(shift // 8, "little")


def _pack_signed(polys, a, bits):
    v, shift = 0, 0
    for p in polys:
        for c in p:
            v |= ((a - _centered(c, Q)) % (1 << bits)) << shift
            shift += bits
    return v.to_bytes(shift // 8, "little")


def _pk_encode(rho, t1):
    return rho + _simple_pack(t1, 10)


def _pk_decode(pk: bytes):
    rho, v = pk[:32], int.from_bytes(pk[32:], "little")
    t1 = [[(v >> (10 * (N * i + j))) & 1023 for j in range(N)] for i in range(K)]
    return rho, t1


def _hint_pack(h):
    y, idx = bytearray(OMEGA + K), 0
    for i, p in enumerate(h):
        for j, b in enumerate(p):
            if b:
                y[idx] = j
                idx += 1
        y[OMEGA + i] = idx
    return bytes(y)


def _hint_unpack(y: bytes):
    h, idx = [[0] * N for _ in range(K)], 0
    for i in range(K):
        end = y[OMEGA + i]
        if end < idx or end > OMEGA:
            return None
        first = idx
        while idx < end:
            if idx > first and y[idx - 1] >= y[idx]:
                return None
            h[i][y[idx]] = 1
            idx += 1
    if any(y[idx:OMEGA]):
        return None
    return h


def _sig_decode(sig: bytes):
    ct = sig[:CT_LEN]
    z = [_bit_unpack(sig[CT_LEN + 640 * i:CT_LEN + 640 * (i + 1)], GAMMA1, 20) for i in range(L)]
    return ct, z, _hint_unpack(sig[CT_LEN + 640 * L:])


def _w1_encode(w1):
    return _simple_pack(w1, 4)


def _h(data: bytes, n: int) -> bytes:
    return hashlib.shake_256(data).digest(n)


# --- the scheme (pure Python) -------------------------------------------------------------


def _keygen(xi: bytes):
    e = _h(xi + bytes([K, L]), 128)
    rho, rho1, key = e[:32], e[32:96], e[96:]
    a_hat = _expand_a(rho)
    s1, s2 = _expand_s(rho1)
    t = [_padd(x, y) for x, y in zip(_mat_vec(a_hat, [_ntt(p) for p in s1]), s2, strict=True)]
    t1, t0 = [], []
    for p in t:
        hi, lo = zip(*(_power2round(c) for c in p), strict=True)
        t1.append(list(hi))
        t0.append([c % Q for c in lo])
    pk = _pk_encode(rho, t1)
    return pk, (rho, key, _h(pk, 64), s1, s2, t0, a_hat)


def _sign(sk, mp: bytes, rnd: bytes) -> bytes:
    rho, key, tr, s1, s2, t0, a_hat = sk
    s1h, s2h, t0h = [_ntt(p) for p in s1], [_ntt(p) for p in s2], [_ntt(p) for p in t0]
    mu = _h(tr + mp, 64)
    rho2 = _h(key + rnd + mu, 64)
    kappa = 0
    while True:
        y = _expand_mask(rho2, kappa)
        kappa += L
        w = _mat_vec(a_hat, [_ntt(p) for p in y])
        w1 = [[_high(c) for c in p] for p in w]
        ct = _h(mu + _w1_encode(w1), CT_LEN)
        ch = _ntt(_sample_in_ball(ct))
        cs1 = [_intt(_pmul(ch, p)) for p in s1h]
        cs2 = [_intt(_pmul(ch, p)) for p in s2h]
        z = [_padd(a, b) for a, b in zip(y, cs1, strict=True)]
        wcs2 = [_psub(a, b) for a, b in zip(w, cs2, strict=True)]
        if _norm(z) >= GAMMA1 - BETA or max(abs(_low(c)) for p in wcs2 for c in p) >= GAMMA2 - BETA:
            continue
        ct0 = [_intt(_pmul(ch, p)) for p in t0h]
        if _norm(ct0) >= GAMMA2:
            continue
        h = [[int(_high(r) != _high(r + c)) for r, c in zip(rp, cp, strict=True)]
             for rp, cp in zip((_padd(a, b) for a, b in zip(wcs2, ct0, strict=True)),
                               ([(-c) % Q for c in p] for p in ct0), strict=True)]
        if sum(map(sum, h)) > OMEGA:
            continue
        return ct + _pack_signed(z, GAMMA1, 20) + _hint_pack(h)


def _verify(pk: bytes, mp: bytes, sig: bytes) -> bool:
    rho, t1 = _pk_decode(pk)
    ct, z, h = _sig_decode(sig)
    if h is None or _norm(z) >= GAMMA1 - BETA:
        return False
    a_hat = _expand_a(rho)
    mu = _h(_h(pk, 64) + mp, 64)
    ch = _ntt(_sample_in_ball(ct))
    az = _mat_vec(a_hat, [_ntt(p) for p in z])
    ct1 = [_intt(_pmul(ch, _ntt([c << D for c in p]))) for p in t1]
    w = [_psub(a, b) for a, b in zip(az, ct1, strict=True)]
    w1 = [[_use_hint(hb, c) for hb, c in zip(hp, wp, strict=True)] for hp, wp in zip(h, w, strict=True)]
    return _h(mu + _w1_encode(w1), CT_LEN) == ct


def _prefix(ctx: bytes) -> bytes:
    if not isinstance(ctx, bytes) or len(ctx) > CTX_MAX:
        raise CryptoError("an ML-DSA context is at most 255 bytes")
    return bytes([0, len(ctx)]) + ctx


_PY_KEYS: dict[bytes, tuple] = {}  # (keygen expands A and the secrets: kept per seed, a few at most)


def _py_key(seed):
    got = _PY_KEYS.get(seed)
    if got is None:
        if len(_PY_KEYS) >= 8:
            _PY_KEYS.clear()
        got = _PY_KEYS[seed] = _keygen(seed)
    return got


def _py_public(seed):
    return _py_key(seed)[0]


def _py_sign(seed, msg, ctx, rnd=None):
    return _sign(_py_key(seed)[1], _prefix(ctx) + msg, os.urandom(32) if rnd is None else rnd)


def _py_verify(pk, msg, sig, ctx):
    return _verify(pk, _prefix(ctx) + msg, sig)


# --- backend selection --------------------------------------------------------------------


def _select():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey
    except ImportError:
        return "python", _py_public, _py_sign, _py_verify

    def n_public(seed):
        return MLDSA65PrivateKey.from_seed_bytes(seed).public_key().public_bytes_raw()

    def n_sign(seed, msg, ctx, rnd=None):
        if rnd is not None:  # (deterministic: tests only, and only the pure path takes it)
            return _py_sign(seed, msg, ctx, rnd)
        return MLDSA65PrivateKey.from_seed_bytes(seed).sign(msg, ctx)

    def n_verify(pk, msg, sig, ctx):
        try:
            MLDSA65PublicKey.from_public_bytes(pk).verify(sig, msg, ctx)
            return True
        except (InvalidSignature, ValueError):
            return False

    return "cryptography", n_public, n_sign, n_verify


BACKEND, _public, _signf, _verifyf = _select()


def generate() -> bytes:
    return os.urandom(SEED_LEN)


def public(seed: bytes) -> bytes:
    if not isinstance(seed, bytes) or len(seed) != SEED_LEN:
        raise CryptoError("an ML-DSA-65 key is a 32-byte seed")
    return _public(seed)


def sign(seed: bytes, msg: bytes, ctx: bytes = b"") -> bytes:
    if not isinstance(seed, bytes) or len(seed) != SEED_LEN:
        raise CryptoError("an ML-DSA-65 key is a 32-byte seed")
    _prefix(ctx)
    return _signf(seed, msg, ctx)


def verify(pk: bytes, msg: bytes, sig: bytes, ctx: bytes = b"") -> bool:
    if not (isinstance(pk, bytes) and len(pk) == PK_LEN and isinstance(sig, bytes) and len(sig) == SIG_LEN):
        return False
    if not isinstance(ctx, bytes) or len(ctx) > CTX_MAX:
        return False
    return _verifyf(pk, msg, sig, ctx)
