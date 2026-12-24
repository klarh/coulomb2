"""Passkeys (WebAuthn) on the web front end: another way to sign in, and so to choose a new
password when the old one's forgotten.

A passkey is registered from Settings → Sign-in (passkey.js). The browser gives its public key
as SPKI (`getPublicKey()`), so no CBOR is read here; ES256 (P-256), EdDSA (Ed25519) and RS256
are accepted, "none" attestation (who made the authenticator isn't asked).

With the PRF extension (most passkeys now), the passkey also gives the browser a secret only it
can make: a key derived from it wraps a copy of the account's master key (`FILE`), as the
password's server key does (`secrets.WebMaster`). Signing in with the passkey sends that
secret, the copy is opened, and the person is in: any account, the server keeping no way in.
Without PRF, a passkey signs in only to an account the server stands in for (its copy of the
master key: coulomb_app.standin).

Each account's passkeys are in its folder (`FILE`: public keys, labels, and the wrapped copies),
so any worker reads them. Challenges are one-time, a few minutes, in the host's store.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import urllib.parse
from pathlib import Path

from coulomb.vault import Vault, VaultError, write_atomic

FILE = "passkeys.json"
AAD = b"coulomb-web/passkey"
CHALLENGE_S = 300
MAX = 10  # (passkeys an account may have)
NS = "passkey-challenge"
FRESH_S = 600  # (a passkey is added only this soon after signing in: a stolen session can't make itself one)

ES256, EDDSA, RS256 = -7, -8, -257


class PasskeyError(ValueError):
    pass


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    if not isinstance(s, str):
        raise PasskeyError("bad encoding")
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        raise PasskeyError("bad encoding") from None


# --- public keys and signatures ------------------------------------------------------------

_P256_SPKI = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")
_ED25519_SPKI = bytes.fromhex("302a300506032b6570032100")


def public_key(spki: bytes, alg: int) -> dict:
    """{"alg", "key"} from the SPKI the browser gave: P-256's point (65 bytes, uncompressed),
    Ed25519's 32 bytes, or RSA's [n, e]."""
    if alg == ES256 and len(spki) == 91 and spki.startswith(_P256_SPKI) and spki[26] == 4:
        return {"alg": alg, "key": b64u(spki[26:])}
    if alg == EDDSA and len(spki) == 44 and spki.startswith(_ED25519_SPKI):
        return {"alg": alg, "key": b64u(spki[12:])}
    if alg == RS256:
        n, e = _rsa_spki(spki)
        if n.bit_length() < 2048:
            raise PasskeyError("RSA key too short")
        return {"alg": alg, "key": [b64u(n.to_bytes((n.bit_length() + 7) // 8, "big")), e]}
    raise PasskeyError("unsupported passkey")


def _der(b: bytes, i: int) -> tuple[int, int, int]:
    """(tag, start of contents, end) of the DER element at i."""
    tag, n = b[i], b[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(b[i:i + k], "big")
        i += k
    if i + n > len(b):
        raise PasskeyError("bad DER")
    return tag, i, i + n


def _rsa_spki(spki: bytes) -> tuple[int, int]:
    try:
        _, s, _ = _der(spki, 0)  # SubjectPublicKeyInfo
        _, _, after_alg = _der(spki, s)  # AlgorithmIdentifier (rsaEncryption, checked by the shape)
        tag, bs, _ = _der(spki, after_alg)  # BIT STRING
        if tag != 3 or spki[bs] != 0:
            raise PasskeyError("bad RSA key")
        _, ks, _ = _der(spki, bs + 1)  # RSAPublicKey
        tag, ns, ne = _der(spki, ks)
        tag2, es, ee = _der(spki, ne)
        if tag != 2 or tag2 != 2:
            raise PasskeyError("bad RSA key")
        return int.from_bytes(spki[ns:ne], "big"), int.from_bytes(spki[es:ee], "big")
    except IndexError:
        raise PasskeyError("bad RSA key") from None


# P-256 (verification only: nothing secret, so plain arithmetic is fine)
_P = 2**256 - 2**224 + 2**192 + 2**96 - 1
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
      0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)


def _add(p, q):
    if p is None:
        return q
    if q is None:
        return p
    if p[0] == q[0]:
        if (p[1] + q[1]) % _P == 0:
            return None
        m = 3 * (p[0] * p[0] - 1) * pow(2 * p[1], -1, _P)  # (a = -3)
    else:
        m = (q[1] - p[1]) * pow(q[0] - p[0], -1, _P)
    x = (m * m - p[0] - q[0]) % _P
    return x, (m * (p[0] - x) - p[1]) % _P


def _mul(k: int, p):
    out = None
    while k:
        if k & 1:
            out = _add(out, p)
        p, k = _add(p, p), k >> 1
    return out


def _p256_verify(point: bytes, msg: bytes, sig_der: bytes) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        try:
            ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point).verify(
                sig_der, msg, ec.ECDSA(hashes.SHA256()))
            return True
        except (InvalidSignature, ValueError):
            return False
    except ImportError:
        pass
    try:
        _, s, _ = _der(sig_der, 0)
        _, rs, re_ = _der(sig_der, s)
        _, ss, se = _der(sig_der, re_)
        r, s_ = int.from_bytes(sig_der[rs:re_], "big"), int.from_bytes(sig_der[ss:se], "big")
    except (IndexError, PasskeyError):
        return False
    x, y = int.from_bytes(point[1:33], "big"), int.from_bytes(point[33:65], "big")
    if not (0 < r < _N and 0 < s_ < _N) or (y * y - (x * x * x - 3 * x + _B)) % _P:
        return False
    e = int.from_bytes(hashlib.sha256(msg).digest(), "big")
    w = pow(s_, -1, _N)
    pt = _add(_mul(e * w % _N, _G), _mul(r * w % _N, (x, y)))
    return pt is not None and pt[0] % _N == r


def _rsa_verify(n: int, e: int, msg: bytes, sig: bytes) -> bool:
    k = (n.bit_length() + 7) // 8
    if len(sig) != k:
        return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(msg).digest()
    return hmac.compare_digest(em, b"\x00\x01" + b"\xff" * (k - 3 - len(digest_info)) + b"\x00" + digest_info)


def verify(pk: dict, msg: bytes, sig: bytes) -> bool:
    if pk["alg"] == ES256:
        return _p256_verify(unb64u(pk["key"]), msg, sig)
    if pk["alg"] == EDDSA:
        from coulomb.ed25519 import select

        return select()[2](unb64u(pk["key"]), msg, sig)
    if pk["alg"] == RS256:
        return _rsa_verify(int.from_bytes(unb64u(pk["key"][0]), "big"), int(pk["key"][1]), msg, sig)
    return False


# --- ceremonies -----------------------------------------------------------------------------


def client_data(raw: bytes, kind: str, challenge: str, origin: str) -> None:
    try:
        cd = json.loads(raw)
    except ValueError:
        raise PasskeyError("bad client data") from None
    if not isinstance(cd, dict) or cd.get("type") != kind or cd.get("challenge") != challenge \
            or cd.get("origin") != origin:
        raise PasskeyError("this passkey answer isn't for this page")


def auth_data(raw: bytes, rp_id: str) -> int:
    """The flags, once the relying party and user presence are checked."""
    if len(raw) < 37 or not hmac.compare_digest(raw[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("this passkey is for another site")
    if not raw[32] & 1:
        raise PasskeyError("the passkey wasn't used in person")
    return raw[32]


def prf_key(secret: bytes) -> bytes:
    return hmac.new(secret, AAD, hashlib.sha256).digest()


class Passkeys:
    """One account's passkeys: [{"id", "alg", "key", "label", "at", "used", "wrapped"?, "salt"?}]."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / FILE

    def all(self) -> list[dict]:
        try:
            got = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return []
        return got if isinstance(got, list) else []

    def _save(self, keys: list[dict]):
        write_atomic(self.path, json.dumps(keys).encode(), mode=0o600)

    def find(self, cred_id: str) -> dict | None:
        return next((k for k in self.all() if k.get("id") == cred_id), None)

    def add(self, cred_id: str, pk: dict, label: str, master: bytes | None, secret: bytes | None, salt: str):
        keys = [k for k in self.all() if k.get("id") != cred_id]
        if len(keys) >= MAX:
            raise PasskeyError(f"at most {MAX} passkeys")
        rec = {"id": cred_id, **pk, "label": label[:60] or "passkey", "at": int(time.time() * 1000), "used": None}
        if master is not None and secret:
            rec.update(salt=salt, wrapped=b64u(Vault(prf_key(secret)).seal(master, AAD + cred_id.encode())))
        self._save(keys + [rec])

    def remove(self, cred_id: str):
        self._save([k for k in self.all() if k.get("id") != cred_id])

    def used(self, cred_id: str):
        self._save([{**k, "used": int(time.time() * 1000)} if k.get("id") == cred_id else k for k in self.all()])

    @staticmethod
    def open(rec: dict, secret: bytes) -> bytes | None:
        if not rec.get("wrapped") or not secret:
            return None
        try:
            return Vault(prf_key(secret)).unseal(unb64u(rec["wrapped"]), AAD + rec["id"].encode())
        except (VaultError, PasskeyError):
            return None


def new_challenge(kv, purpose: str, name: str) -> str:
    c = b64u(secrets.token_bytes(32))
    kv.put(NS, c, json.dumps({"purpose": purpose, "name": name}).encode(), CHALLENGE_S * 1000)
    return c


def take_challenge(kv, c: str, purpose: str) -> dict:
    """The challenge's record, once (a used or stale one: PasskeyError)."""
    raw = kv.get(NS, c) if isinstance(c, str) and c else None
    if raw is None or not kv.delete(NS, c):  # (once: two answers with it, one wins)
        raise PasskeyError("that took too long: try again")
    got = json.loads(raw)
    if got.get("purpose") != purpose:
        raise PasskeyError("that passkey answer isn't for this")
    return got


class PasskeyPages:
    """/app/passkey/*: JSON for passkey.js. "options" (a challenge: "add" and "prf" signed in,
    "login" not), "add" (signed in: a new passkey, its key copy wrapped by its PRF secret),
    "login" (signs in; then a new password may be chosen without the old one, for a while:
    Session.passkey_at), "remove" is an ordinary form action (Web)."""

    def __init__(self, web):
        self.web = web
        u = urllib.parse.urlsplit(web.public)
        self.rp_id, self.origin = u.hostname or "localhost", f"{u.scheme}://{u.netloc}"

    def handle(self, route: str, body: bytes, sess, peer: str | None):
        try:
            req = json.loads(body or b"{}")
            if not isinstance(req, dict):
                raise PasskeyError("bad request")
            if route == "login":
                return self._login(req, peer)
            if route == "options" and req.get("purpose") == "login":
                if not self.web._visitor_rate(peer or "-", "lookups").take():
                    raise PasskeyError("Too many tries: wait a minute.")
                return self._json({"challenge": new_challenge(self.web.host.kv, "login", ""), "rp_id": self.rp_id})
            if sess is None or not hmac.compare_digest(str(req.get("csrf", "")), sess.csrf):
                return self._json({"error": "Sign in first."}, 403)
            if route == "options" and req.get("purpose") == "add" and time.time() - sess.started > FRESH_S:
                return self._json({"error": "Sign out and in again first: a passkey is added only just after."}, 403)
            if route == "options":
                return self._options(req, sess)
            if route == "add":
                return self._add(req, sess)
        except PasskeyError as e:
            return self._json({"error": str(e)}, 400)
        except (ValueError, KeyError, TypeError):
            return self._json({"error": "Something went wrong: reload the page and try again."}, 400)
        return self._json({"error": "not found"}, 404)

    @staticmethod
    def _json(v: dict, status: int = 200, headers: dict | None = None):
        return status, {"Content-Type": "application/json", "Cache-Control": "no-store", **(headers or {})}, \
            json.dumps(v).encode()

    def _options(self, req: dict, sess):
        purpose = req.get("purpose")
        if purpose not in ("add", "prf"):
            raise PasskeyError("bad request")
        acct = self.web.accounts.get(sess.name)
        name = (acct.about.get("name") if acct is not None else None) or sess.name
        keys = Passkeys(self.web.base / sess.name).all()
        return self._json({"challenge": new_challenge(self.web.host.kv, purpose, sess.name), "rp_id": self.rp_id,
                           "rp_name": self.rp_id, "user_id": b64u(sess.name.encode()), "user_name": sess.name,
                           "user_display": name, "exclude": [k["id"] for k in keys]})

    def _add(self, req: dict, sess):
        got = take_challenge(self.web.host.kv, req["challenge"], "add")
        if got["name"] != sess.name:
            raise PasskeyError("that passkey answer isn't for this")
        client_data(unb64u(req["client"]), "webauthn.create", req["challenge"], self.origin)
        auth_data(unb64u(req["auth"]), self.rp_id)
        pk = public_key(unb64u(req["spki"]), int(req["alg"]))
        cred = req["id"]
        unb64u(cred)
        secret = unb64u(req["prf"]) if req.get("prf") else None
        Passkeys(self.web.base / sess.name).add(cred, pk, str(req.get("label") or ""), sess.key, secret, "")
        msg = "Passkey added." if secret else "Passkey added. This one signs in only while the server stands in " \
            "for you." if self.web.stand.on(sess.name) else "Passkey added, but it can't open your account: " \
            "this passkey doesn't support that. Remove it, or try another."
        sess.flash = ("ok" if secret or self.web.stand.on(sess.name) else "err", msg)
        return self._json({"go": "/app/settings/sign-in"})

    def _login(self, req: dict, peer: str | None):
        web = self.web
        take_challenge(web.host.kv, req["challenge"], "login")
        name = web.moves.now_called(unb64u(req.get("user") or "").decode("utf-8", "replace"))
        bad = PasskeyError("That passkey isn't one this server knows.")
        if not name or not (web.base / name).is_dir():
            raise bad
        keys = Passkeys(web.base / name)
        rec = keys.find(req["id"])
        if rec is None:
            raise bad
        raw_client, raw_auth = unb64u(req["client"]), unb64u(req["auth"])
        client_data(raw_client, "webauthn.get", req["challenge"], self.origin)
        auth_data(raw_auth, self.rp_id)
        if not verify(rec, raw_auth + hashlib.sha256(raw_client).digest(), unb64u(req["sig"])):
            raise bad
        key = Passkeys.open(rec, unb64u(req["prf"]) if req.get("prf") else b"")
        if key is None and web.stand.on(name):
            key = (web.stand.read(name) or {}).get("master")
        if key is None:
            raise PasskeyError("This passkey can't open your account: sign in with your password.")
        gone = web.admin.suspension(name)
        if gone is not None or web.moves.away(name) or not web.moves.current(name):
            raise PasskeyError("Sign in with your password.")
        keys.used(rec["id"])
        web._load(name, lambda c: c.unlock_key(key))
        _, headers, _ = web._start(name, key, to="/app/settings/sign-in", passkey=True,
                                   flash=("ok", "Signed in with a passkey. You can choose a new password."))
        return self._json({"go": headers["Location"]}, headers={"Set-Cookie": headers["Set-Cookie"]})
