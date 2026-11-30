"""Identity genesis, controller certificates, authority states, and constant-depth
envelope verification (design §3, §II.5)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from .codec import decode, encode
from .crypto import (
    HASH_SHA256,
    SigningKey,
    check_pubkey,
    struct_digest,
    tagged_hash,
    verify,
    verify_struct,
)

ENVELOPE_MAX = 256 * 1024
WRITER_ID_LEN = 16


class IdentityError(ValueError):
    pass


class RollbackError(IdentityError):
    """Envelope is older than one already seen."""


class ConflictError(IdentityError):
    """Same (generation, revision) as a seen state but different content."""


def _require(cond, msg):
    if not cond:
        raise IdentityError(msg)


# --- construction -------------------------------------------------------------


def make_genesis(recovery_keys, k, controller, locations, at, nonce=None, alg=HASH_SHA256):
    return {
        "t": "coulomb.genesis",
        "v": 1,
        "h": alg,
        "nonce": nonce or os.urandom(16),
        "recovery": {"keys": list(recovery_keys), "k": k},
        "controller": controller,
        "locations": list(locations),
        "at": at,
    }


def identity_id(genesis: dict) -> bytes:
    return tagged_hash("identity-genesis", encode(genesis), genesis["h"])


def make_controller_cert(iid, gen, key, at, recovery_signers):
    """recovery_signers: list of (index into genesis recovery keys, SigningKey)."""
    body = {"t": "coulomb.controller", "id": iid, "gen": gen, "key": key, "at": at}
    sigs = sorted([i, sk.sign("controller-cert", body)] for i, sk in recovery_signers)
    return {**body, "sigs": sigs}


def make_admin_cert(iid, gen, key, label, at, controller: SigningKey):
    """The controller of generation `gen` makes `key` an admin: it may sign
    authority states of that generation (one fixed level, no chains)."""
    body = {"t": "coulomb.admin", "id": iid, "gen": gen, "key": key, "label": label, "at": at}
    return controller.sign_struct("admin", body)


def make_writer_grant(key, label, at, end=None, inbox=None, scope=None, device=None):
    """inbox: locations this writer uploads its commits/objects to (builders
    pull from there; default: the identity's locations). scope: restricts
    which records the writer may introduce: {"types": [type or "prefix*"],
    "delete": bool}; ops outside it have no effect (Store.advance).
    device: the same device's publisher/admin key, so revoking the device
    revokes all of its keys at once."""
    g = {"key": key, "label": label, "at": at, "end": end}
    if device is not None:
        g["device"] = device
    if inbox:
        g["inbox"] = list(inbox)
    if scope is not None:
        g["scope"] = {"types": sorted(scope.get("types", [])), "delete": bool(scope.get("delete", False))}
    return g


def make_retired(iid: bytes, prev: bytes | None, writers: dict) -> tuple[bytes, dict]:
    """A link in the chain of retired writers: writers whose every accepted
    commit is covered by a signed checkpoint, dropped from the authority so it
    (and every checkpoint frontier) stays proportional to *active* writers.
    Kept for auditors replaying history. Returns (digest, body)."""
    body = {"t": "coulomb.retired", "id": iid, "prev": prev, "writers": [[w, writers[w]] for w in sorted(writers)]}
    return retired_digest(body), body


def retired_digest(body: dict) -> bytes:
    return tagged_hash("retired", encode(body))


def make_authority(iid, gen, rev, locations, writers, publishers, prev, at, controller: SigningKey, retired=None,
                   revoked=()):
    """writers: {writer_id: grant}; publishers: {pubkey: [views]};
    retired: digest of the latest retired-writers link, if any; revoked: admin
    keys revoked in this generation. `controller`: the signing key -- the
    controller, or an admin (then the envelope must carry its AdminCert)."""
    body = {
        "t": "coulomb.authority",
        "id": iid,
        "gen": gen,
        "rev": rev,
        "locations": list(locations),
        "writers": [[w, writers[w]] for w in sorted(writers)],
        "publishers": [[p, {"views": sorted(publishers[p])}] for p in sorted(publishers)],
        "prev": prev,
        "at": at,
    }
    if retired is not None:
        body["retired"] = retired
    if revoked:
        body["revoked"] = sorted(set(revoked))
    return controller.sign_struct("authority", body)


def make_envelope(genesis, cert, authority, admin=None):
    env = {"genesis": genesis, "cert": cert, "auth": authority}
    if admin is not None:
        env["admin"] = admin
    return env


# --- verification -------------------------------------------------------------


@dataclass
class VerifiedAuthority:
    id: bytes
    gen: int
    rev: int
    digest: bytes
    locations: list
    writers: dict  # writer_id -> grant
    publishers: dict  # pubkey -> set(views)
    controller: bytes
    envelope: dict = field(repr=False)
    retired: bytes | None = None
    revoked: frozenset = frozenset()  # admin keys revoked in this generation
    signer: bytes | None = None  # key that signed the authority (controller or an admin)

    def may_sign_authority(self, key: bytes, cert: dict | None) -> bool:
        """Can `key` sign the next authority state (with `cert` if an admin)?"""
        if key == self.controller:
            return True
        return cert is not None and cert["key"] == key and cert["gen"] == self.gen and key not in self.revoked

    def publisher_may_sign(self, key: bytes, view: str) -> bool:
        views = self.publishers.get(key)
        return views is not None and ("*" in views or view in views)

    @property
    def seen(self) -> tuple:
        return (self.gen, self.rev, self.digest, sorted(self.revoked))


def valid_location(u) -> bool:
    """A canonical location: a base URL ending in "/", https (or a local
    address / file: for development)."""
    return isinstance(u, str) and u.endswith("/") and u.startswith(
        ("https://", "http://localhost", "http://127.0.0.1", "file:"))


def _check_location(u):
    _require(isinstance(u, str), "location must be text")
    _require(valid_location(u), f"bad location {u!r}")


def _sorted_unique(pairs, what):
    keys = [p[0] for p in pairs]
    _require(keys == sorted(keys) and len(set(keys)) == len(keys), f"{what} not sorted/unique")


def verify_identity(env, expected_id: bytes, last_seen=None) -> VerifiedAuthority:
    """Verify an envelope (dict or bytes) against an expected IdentityId.

    last_seen: optional (gen, rev, digest[, revoked admin keys]) previously
    accepted for this identity. Raises IdentityError / RollbackError / ConflictError.
    """
    if isinstance(env, (bytes, bytearray)):
        env = decode(env, ENVELOPE_MAX)
    _require(isinstance(env, dict) and set(env) in ({"genesis", "cert", "auth"}, {"genesis", "cert", "auth", "admin"}),
             "malformed envelope")
    g, cert, auth = env["genesis"], env["cert"], env["auth"]

    # 1. genesis names the identity
    _require(isinstance(g, dict) and g.get("t") == "coulomb.genesis" and g.get("v") == 1, "bad genesis")
    _require(g.get("h") == HASH_SHA256, "unsupported identity hash algorithm")
    _require(identity_id(g) == expected_id, "genesis does not match expected identity")
    rec = g["recovery"]
    _require(1 <= rec["k"] <= len(rec["keys"]), "bad recovery threshold")
    for k in rec["keys"]:
        check_pubkey(k)
    for u in g["locations"]:
        _check_location(u)

    # 2. current controller
    _require(isinstance(auth, dict) and auth.get("t") == "coulomb.authority", "bad authority")
    gen = auth["gen"]
    if gen == 0:
        _require(cert is None, "generation 0 must not carry a controller certificate")
        controller = g["controller"]
    else:
        _require(isinstance(cert, dict) and cert.get("t") == "coulomb.controller", "missing controller cert")
        _require(cert["id"] == expected_id and cert["gen"] == gen, "controller cert does not match")
        body = {k: v for k, v in cert.items() if k != "sigs"}
        good = set()
        for idx, sig in cert["sigs"]:
            if 0 <= idx < len(rec["keys"]) and verify(rec["keys"][idx], "controller-cert", body, sig):
                good.add(idx)
        _require(len(good) >= rec["k"], "insufficient recovery signatures")
        controller = cert["key"]
    check_pubkey(controller)

    # 3. authority signed by the controller, or by an admin it certified
    _require(auth["id"] == expected_id, "authority for a different identity")
    revoked = auth.get("revoked", [])
    _require(isinstance(revoked, list) and revoked == sorted(set(revoked)), "revoked not sorted/unique")
    for k in revoked:
        check_pubkey(k)
    signer = controller
    adm = env.get("admin")
    if adm is not None:
        _require(isinstance(adm, dict) and adm.get("t") == "coulomb.admin"
                 and set(adm) == {"t", "id", "gen", "key", "label", "at", "sig"}, "bad admin cert")
        _require(adm["id"] == expected_id and adm["gen"] == gen, "admin cert does not match")
        _require(verify_struct(controller, "admin", adm), "bad admin cert signature")
        check_pubkey(adm["key"])
        _require(adm["key"] not in revoked, "authority signed by a revoked admin")
        signer = adm["key"]
    _require(verify_struct(signer, "authority", auth), "bad authority signature")

    # 4. well-formedness
    _sorted_unique(auth["writers"], "writers")
    _sorted_unique(auth["publishers"], "publishers")
    writers = {}
    for wid, grant in auth["writers"]:
        _require(isinstance(wid, bytes) and len(wid) == WRITER_ID_LEN, "bad writer id")
        check_pubkey(grant["key"])
        end = grant.get("end")
        _require(
            end is None or end == "none" or (isinstance(end, list) and len(end) == 2 and end[0] >= 1),
            "bad writer end",
        )
        _require(set(grant) <= {"key", "label", "at", "end", "inbox", "scope", "device"},
                 "unknown writer grant field")
        if "device" in grant:
            check_pubkey(grant["device"])
        if "inbox" in grant:
            _require(isinstance(grant["inbox"], list) and grant["inbox"], "bad writer inbox")
            for u in grant["inbox"]:
                _check_location(u)
        if "scope" in grant:
            sc = grant["scope"]
            _require(isinstance(sc, dict) and set(sc) == {"types", "delete"} and isinstance(sc["delete"], bool)
                     and isinstance(sc["types"], list) and all(isinstance(t, str) for t in sc["types"]),
                     "bad writer scope")
        writers[wid] = grant
    publishers = {}
    for key, scope in auth["publishers"]:
        check_pubkey(key)
        publishers[key] = set(scope["views"])
    for u in auth["locations"]:
        _check_location(u)
    retired = auth.get("retired")
    _require(retired is None or (isinstance(retired, bytes) and len(retired) >= 32), "bad retired digest")

    digest = struct_digest("authority", auth)

    # 5. monotonicity; within a generation, revoked admins stay revoked
    if last_seen is not None:
        lgen, lrev, ldig = last_seen[:3]
        if (gen, auth["rev"]) < (lgen, lrev):
            raise RollbackError(f"authority {(gen, auth['rev'])} older than seen {(lgen, lrev)}")
        if (gen, auth["rev"]) == (lgen, lrev) and digest != ldig:
            raise ConflictError("conflicting authority states at the same revision")
        seen_revoked = set(last_seen[3]) if len(last_seen) > 3 and lgen == gen else set()
        if signer in seen_revoked or not seen_revoked <= set(revoked):
            raise RollbackError("authority signed by, or un-revoking, an admin seen revoked")

    return VerifiedAuthority(
        id=expected_id,
        gen=gen,
        rev=auth["rev"],
        digest=digest,
        locations=list(auth["locations"]),
        writers=writers,
        publishers=publishers,
        controller=controller,
        envelope=env,
        retired=retired,
        revoked=frozenset(revoked),
        signer=signer,
    )
