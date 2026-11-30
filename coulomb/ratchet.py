"""PQXDH and the Double Ratchet with header encryption (design C.B.7).

Pure functions over a session state: a dict of bytes/ints/lists that
encodes as CBOR, so a device can seal it at rest. Follows Signal's
specifications (PQXDH rev. 3, without one-time prekeys on the static tier;
the Double Ratchet §3.5 with header encryption, §4) with these choices:

  * KDF_RK_HE = HKDF-SHA256(salt=RK, ikm=DH output) -> RK, CK, NHK (96 bytes)
  * KDF_CK: HMAC-SHA256(CK, 0x01) is the message key, HMAC(CK, 0x02) the
    next chain key
  * ENCRYPT(mk, pt, ad) = ChaCha20-Poly1305 with key and nonce from
    HKDF(mk, "coulomb-ratchet/v1 msg", 44)
  * HENCRYPT(hk, header) = random 12-byte nonce || ChaCha20-Poly1305(hk)
  * the header is cbor [dh, pn, n]

A decrypt works on a copy and returns (new state, plaintext), so a forged
or garbled message never changes the session. None means the header didn't
open with any of this session's keys: the slot is someone else's.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import os

from . import chacha, mlkem, x25519
from .codec import decode, encode
from .crypto import CryptoError
from .hpke import hkdf

PQXDH_INFO = b"coulomb-pqxdh/v1"
MAX_SKIP = 1000  # per chain
MAX_SKIPPED = 2000  # per session
SKIP_TTL_MS = 30 * 86400 * 1000


class RatchetError(ValueError):
    pass


# --- KDFs and AEADs ---------------------------------------------------------------------


def _kdf_rk(rk: bytes, dh_out: bytes) -> tuple[bytes, bytes, bytes]:
    out = hkdf(dh_out, b"coulomb-ratchet/v1 rk", 96, salt=rk)
    return out[:32], out[32:64], out[64:]


def _kdf_ck(ck: bytes) -> tuple[bytes, bytes]:
    return hmac.new(ck, b"\x02", hashlib.sha256).digest(), hmac.new(ck, b"\x01", hashlib.sha256).digest()


def _encrypt(mk: bytes, pt: bytes, ad: bytes) -> bytes:
    kn = hkdf(mk, b"coulomb-ratchet/v1 msg", 44)
    return chacha.seal(kn[:32], kn[32:], pt, ad)


def _decrypt(mk: bytes, ct: bytes, ad: bytes) -> bytes:
    kn = hkdf(mk, b"coulomb-ratchet/v1 msg", 44)
    return chacha.open(kn[:32], kn[32:], ct, ad)


def _hencrypt(hk: bytes, header: list) -> bytes:
    nonce = os.urandom(12)
    return nonce + chacha.seal(hk, nonce, encode(header), b"coulomb-header/v1")


def _hdecrypt(hk: bytes | None, data: bytes) -> list | None:
    if hk is None or not isinstance(data, bytes) or len(data) < 12 + 16:
        return None
    try:
        h = decode(chacha.open(hk, data[:12], data[12:], b"coulomb-header/v1"))
    except (CryptoError, ValueError):
        return None
    if not (isinstance(h, list) and len(h) == 3 and isinstance(h[0], bytes) and len(h[0]) == 32
            and all(isinstance(x, int) and 0 <= x < 2**32 for x in h[1:])):
        return None
    return h


# --- PQXDH ------------------------------------------------------------------------------


def _session_keys(dh1, dh2, dh3, ss, s_wid, r_wid, extra=b"") -> tuple[bytes, bytes, bytes]:
    """SK -> (root key, Alice's header key HKA, Bob's next header key NHKB).
    extra: DH4 || SS2 when a one-time prekey pair was used (C.B.9)."""
    sk = hkdf(b"\xff" * 32 + dh1 + dh2 + dh3 + extra + ss, PQXDH_INFO + s_wid + r_wid, 96)
    return sk[:32], sk[32:64], sk[64:]


def _ad(s_ik: bytes, r_ik: bytes, s_wid: bytes, r_wid: bytes) -> bytes:
    return b"coulomb-dm/v1" + s_ik + r_ik + s_wid + r_wid


def initiate(ik_sk: bytes, s_wid: bytes, r_wid: bytes, bundle: dict) -> dict:
    """(Sender device.) A new session to the device whose verified prekey
    bundle is `bundle` ({"ik", "spk": [id, pub], "pqspk": [id, pub]}, and
    "otk": [id, x25519 pub, ML-KEM pub] when a prekey service handed out a
    verified one-time pair). The state carries `init`, sent with every
    message until the first reply."""
    ek = x25519.generate()
    spk_id, spk = bundle["spk"]
    pq_id, pqspk = bundle["pqspk"]
    ss, ct = mlkem.encaps(pqspk)
    extra, otk = b"", bundle.get("otk")
    if otk:
        ss2, ct2 = mlkem.encaps(otk[2])
        extra = x25519.shared(ek, otk[1]) + ss2
    rk, hka, nhkb = _session_keys(x25519.shared(ik_sk, spk), x25519.shared(ek, bundle["ik"]),
                                  x25519.shared(ek, spk), ss, s_wid, r_wid, extra)
    s_ik = x25519.public(ik_sk)
    dhs = x25519.generate()
    rk, cks, nhks = _kdf_rk(rk, x25519.shared(dhs, spk))
    ek_pub = x25519.public(ek)
    return {"id": ek_pub, "ad": _ad(s_ik, bundle["ik"], s_wid, r_wid),
            "dhs": dhs, "dhr": spk, "rk": rk, "cks": cks, "ckr": None,
            "hks": hka, "hkr": None, "nhks": nhks, "nhkr": nhkb, "ns": 0, "nr": 0, "pn": 0, "skipped": [],
            "init": {"to": r_wid, "from": s_wid, "ik": s_ik, "ek": ek_pub, "spk": spk_id, "pqspk": pq_id,
                     "ct": ct, **({"otk": otk[0], "ct2": ct2} if otk else {})}}


def respond(ik_sk: bytes, spk_sk: bytes, pq_seed: bytes, init: dict, r_wid: bytes,
            otk: tuple[bytes, bytes] | None = None) -> dict:
    """(Recipient device.) The session an `init` starts, from our identity
    key and the signed prekeys it names (and the one-time pair `otk` =
    (x25519 key, ML-KEM seed) if it names one: the caller deletes it). The
    caller checks that init["ik"] is the sender device's identity key."""
    try:
        dh1 = x25519.shared(spk_sk, init["ik"])
        dh2 = x25519.shared(ik_sk, init["ek"])
        dh3 = x25519.shared(spk_sk, init["ek"])
        ss = mlkem.decaps(pq_seed, init["ct"])
        extra = b""
        if "otk" in init:
            if otk is None:
                raise RatchetError("the one-time prekey it names is gone (used, or handed out twice)")
            extra = x25519.shared(otk[0], init["ek"]) + mlkem.decaps(otk[1], init["ct2"])
    except (CryptoError, KeyError, TypeError) as e:
        raise RatchetError(f"bad session init: {e}") from None
    rk, hka, nhkb = _session_keys(dh1, dh2, dh3, ss, init["from"], r_wid, extra)
    return {"id": init["ek"], "ad": _ad(init["ik"], x25519.public(ik_sk), init["from"], r_wid),
            "dhs": spk_sk, "dhr": None, "rk": rk, "cks": None, "ckr": None,
            "hks": None, "hkr": None, "nhks": nhkb, "nhkr": hka, "ns": 0, "nr": 0, "pn": 0, "skipped": [],
            "init": None}


# --- the ratchet ------------------------------------------------------------------------


def can_send(state: dict) -> bool:
    return state.get("cks") is not None


def encrypt(state: dict, plaintext: bytes, ad: bytes = b"") -> tuple[dict, bytes, bytes]:
    """(new state, encrypted header, ciphertext)."""
    if not can_send(state):
        raise RatchetError("this session can't send before it has received")
    st = copy.deepcopy(state)
    st["cks"], mk = _kdf_ck(st["cks"])
    h = _hencrypt(st["hks"], [x25519.public(st["dhs"]), st["pn"], st["ns"]])
    st["ns"] += 1
    return st, h, _encrypt(mk, plaintext, st["ad"] + ad + h)


def _skip(st: dict, until: int, now: int):
    if st["nr"] + MAX_SKIP < until:
        raise RatchetError("too many skipped messages")
    if st["ckr"] is None:
        return
    while st["nr"] < until:
        st["ckr"], mk = _kdf_ck(st["ckr"])
        st["skipped"].append([st["hkr"], st["nr"], mk, now])
        st["nr"] += 1
    del st["skipped"][:-MAX_SKIPPED]


def _dh_ratchet(st: dict, header: list):
    st["pn"], st["ns"], st["nr"] = st["ns"], 0, 0
    st["hks"], st["hkr"] = st["nhks"], st["nhkr"]
    st["dhr"] = header[0]
    st["rk"], st["ckr"], st["nhkr"] = _kdf_rk(st["rk"], x25519.shared(st["dhs"], st["dhr"]))
    st["dhs"] = x25519.generate()
    st["rk"], st["cks"], st["nhks"] = _kdf_rk(st["rk"], x25519.shared(st["dhs"], st["dhr"]))


def decrypt(state: dict, header: bytes, ct: bytes, ad: bytes = b"", now: int = 0) -> tuple[dict, bytes] | None:
    """(new state, plaintext); None if the header isn't for this session.
    Raises RatchetError if it is, but the message doesn't open."""
    st = copy.deepcopy(state)
    st["skipped"] = [s for s in st["skipped"] if not now or now - s[3] < SKIP_TTL_MS]
    for i, (hk, n, mk, _at) in enumerate(st["skipped"]):
        h = _hdecrypt(hk, header)
        if h is not None and h[2] == n:
            try:
                pt = _decrypt(mk, ct, st["ad"] + ad + header)
            except CryptoError:
                raise RatchetError("a message failed to open") from None
            del st["skipped"][i]
            st["init"] = None
            return st, pt
    h = _hdecrypt(st["hkr"], header)
    ratchet = False
    if h is None:
        h = _hdecrypt(st["nhkr"], header)
        if h is None:
            return None
        ratchet = True
    try:
        if ratchet:
            _skip(st, h[1], now)
            _dh_ratchet(st, h)
        _skip(st, h[2], now)
        if st["ckr"] is None:
            raise RatchetError("no receiving chain")
        st["ckr"], mk = _kdf_ck(st["ckr"])
        st["nr"] += 1
        pt = _decrypt(mk, ct, st["ad"] + ad + header)
    except (CryptoError, ValueError) as e:
        raise RatchetError(f"a message failed to open: {e}") from None
    st["init"] = None  # the other side has our session: no more inits
    return st, pt
