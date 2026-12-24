"""Identity genesis, recovery policies and the recovery chain, authority
states, and envelope verification (design §3, §II.5, Appendix C.P).

Recovery (C.P): the genesis commits to the hash of a recovery *policy* (a
small threshold tree of shares, locations and the controller), never the
policy itself. A recovery event reveals the policy it uses, satisfies it,
names the new controller, and commits to the next policy: each policy is
used once. Copies of each policy are sealed to every share in it, so a share
holder can recover with nothing but the share."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass, field
from itertools import combinations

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
POLICY_DEPTH, POLICY_LEAVES, POLICY_LOCATIONS = 4, 16, 8
SERVICES_MAX, SERVICE_KINDS = 8, frozenset({"inbox", "prekeys", "sequencer", "release"})  # C.B.9 (witnesses are the reader's)
PART_SERVICE = re.compile(r"[a-z][a-z0-9]*(\.[a-z][a-z0-9-]*)+")  # a part's own kind ("nearby.presence", C.X.11)


def service_kind_ok(kind) -> bool:
    return isinstance(kind, str) and (kind in SERVICE_KINDS or (len(kind) <= 40 and PART_SERVICE.fullmatch(kind)))
AGGREGATE = ("index", "serve")  # C.A.1: what aggregation services may do (absent: nothing)
RECOVERY_MAX = 64  # recovery events per identity (each needs the owner's own factors)
BOX_PUB_MAX = 8192  # a box public key of any suite (suite 1: 1216 bytes)


EVERY_LOCATION = object()  # `served`: every location factor counts as met (our own envelope, before publishing)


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


# --- recovery policies ----------------------------------------------------------


def share(key: bytes) -> dict:
    return {"share": key}


def location(url: str) -> dict:
    return {"location": url}


CONTROLLER = {"controller": True}


def threshold(k: int, of: list) -> dict:
    return {"k": k, "of": list(of)}


def policy_digest(policy: dict) -> bytes:
    return tagged_hash("recovery-policy", encode(policy))


def policy_leaves(policy: dict) -> list:
    """The policy's factors in depth-first order (a signature names its
    factor by this index). Raises IdentityError for a malformed policy."""
    out: list = []

    def walk(p, depth):
        _require(isinstance(p, dict) and depth <= POLICY_DEPTH, "bad recovery policy")
        if set(p) == {"k", "of"}:
            _require(isinstance(p["of"], list) and p["of"] and isinstance(p["k"], int)
                     and 1 <= p["k"] <= len(p["of"]), "bad recovery threshold")
            for q in p["of"]:
                walk(q, depth + 1)
        elif set(p) == {"share"}:
            check_pubkey(p["share"])
            out.append(p)
        elif set(p) == {"location"}:
            _check_location(p["location"])
            out.append(p)
        elif p == CONTROLLER:
            out.append(p)
        else:
            _require(False, "unknown recovery factor")

    walk(policy, 0)
    _require(len(out) <= POLICY_LEAVES, "too many recovery factors")
    _require(sum("location" in f for f in out) <= POLICY_LOCATIONS, "too many recovery locations")
    shares = [f["share"] for f in out if "share" in f]
    _require(len(set(shares)) == len(shares), "a share appears twice")
    return out


def policy_satisfied(policy: dict, ok) -> bool:
    """Is the policy met when factor i is met iff ok(i)?"""
    counter = iter(range(POLICY_LEAVES + 1))

    def ev(p):
        if "of" in p:
            return sum([ev(q) for q in p["of"]]) >= p["k"]  # a list: evaluate every branch (indices)
        return bool(ok(next(counter)))

    return ev(policy)


def minimal_sets(policy: dict) -> list[frozenset]:
    """The smallest sets of factors (leaf indices) that satisfy the policy:
    what an attacker would need (the app explains these)."""
    n = len(policy_leaves(policy))
    found: list[frozenset] = []
    for size in range(1, n + 1):
        for combo in combinations(range(n), size):
            c = frozenset(combo)
            if not any(f <= c for f in found) and policy_satisfied(policy, c.__contains__):
                found.append(c)
    return found


def describe_policy(policy: dict, names: dict | None = None) -> list[str]:
    """Plain-language minimal sets, e.g. "share 1 + share 2 + klarh.github.io".
    names: optional {leaf index: label}."""
    leaves = policy_leaves(policy)
    share_no = {i: n + 1 for n, i in enumerate(i for i, f in enumerate(leaves) if "share" in f)}

    def label(i):
        if names and i in names:
            return names[i]
        f = leaves[i]
        if "share" in f:
            return f"recovery key {share_no[i]}"
        if "location" in f:
            return "publishing to " + f["location"].split("://", 1)[-1].rstrip("/")
        return "the controller device"

    return [" + ".join(label(i) for i in sorted(s)) for s in minimal_sets(policy)]


def policy_warnings(policy: dict) -> list[str]:
    """What's weak about a policy (advice; the owner decides)."""
    leaves = policy_leaves(policy)
    out = []
    for s in minimal_sets(policy):
        kinds = [next(iter(leaves[i])) for i in s]
        if kinds.count("share") == 1 and len(kinds) == 1:
            out.append("one recovery key alone can take over this identity: keep it somewhere safe and offline")
        if kinds and all(k == "location" for k in kinds):
            out.append("control of your hosting alone can take over this identity (no recovery key needed)")
        if kinds == ["controller"]:
            out.append("the controller device alone can replace itself")
    return list(dict.fromkeys(out))


def _policy_key(seed: bytes) -> bytes:
    return hmac.new(seed, b"coulomb-policy/v1", hashlib.sha256).digest()


def seal_policy(policy: dict, share_seeds: list[bytes]) -> list[bytes]:
    """One sealed copy of `policy` per share: a share holder recovers with
    the share alone, and the policy (its keys, its locations) stays private
    until it is used. Sorted, so the order says nothing."""
    from .vault import Vault  # standard library only (C.B.1's suite replaces it)

    data = encode(policy)
    return sorted(Vault(_policy_key(s)).seal(data, b"coulomb-policy/v1") for s in share_seeds)


def open_policy(sealed: list[bytes], seed: bytes) -> dict | None:
    from .vault import Vault, VaultError

    v = Vault(_policy_key(seed))
    for blob in sealed:
        try:
            return decode(v.unseal(blob, b"coulomb-policy/v1"))
        except (VaultError, ValueError):
            continue
    return None


def fresh_shares(policy: dict, spec=(1, ())) -> tuple[dict, list[SigningKey]]:
    """The same policy with every share replaced by a new key (rotation),
    made as `spec` says ((algorithm, light domains): coulomb.suites)."""
    keys: list[SigningKey] = []

    def walk(p):
        if "of" in p:
            return {"k": p["k"], "of": [walk(q) for q in p["of"]]}
        if "share" in p:
            keys.append(SigningKey.generate(*spec))
            return share(keys[-1].public)
        return dict(p)

    return walk(policy), keys


def make_genesis(policy: dict, controller, locations, at, share_seeds=(), nonce=None, alg=HASH_SHA256):
    """share_seeds: the policy's share keys (seeds), to seal it to each."""
    policy_leaves(policy)
    return {
        "t": "coulomb.genesis",
        "v": 2,
        "h": alg,
        "nonce": nonce or os.urandom(16),
        "next": policy_digest(policy),
        "sealed": seal_policy(policy, list(share_seeds)),
        "controller": controller,
        "locations": list(locations),
        "at": at,
    }


def identity_id(genesis: dict) -> bytes:
    return tagged_hash("identity-genesis", encode(genesis), genesis["h"])


def recovery_digest(event: dict) -> bytes:
    return struct_digest("recovery", event)


def make_recovery(iid: bytes, n: int, prev: bytes, policy: dict, controller: bytes, next_policy: dict,
                  next_seeds: list[bytes], at: int, signers: list[SigningKey], old_controller: SigningKey | None = None):
    """Recovery event n (the new controller generation n): reveals `policy`
    (which must hash to the previous commitment), signed by the share keys
    in `signers` (and the previous controller, if the policy names it);
    commits to `next_policy`, sealed to its shares."""
    leaves = policy_leaves(policy)
    policy_leaves(next_policy)
    body = {"t": "coulomb.recovery", "id": iid, "n": n, "prev": prev, "policy": policy, "controller": controller,
            "next": policy_digest(next_policy), "sealed": seal_policy(next_policy, next_seeds), "at": at}
    sigs = []
    for sk in signers:
        idx = next((i for i, f in enumerate(leaves) if f.get("share") == sk.public), None)
        if idx is None:
            raise IdentityError("that key isn't a share of this recovery policy")
        sigs.append([idx, sk.sign("recovery", body)])
    if old_controller is not None and CONTROLLER in leaves:
        sigs.append([leaves.index(CONTROLLER), old_controller.sign("recovery", body)])
    return {**body, "sigs": sorted(sigs)}


SELF_RECOVERY = "coulomb.self-recovery"


def make_self_recovery(iid: bytes, n: int, prev: bytes, controller: bytes, next_policy: dict,
                       next_seeds: list[bytes], at: int, old_controller: SigningKey) -> dict:
    """Self-recovery n (C.P.7): the current controller alone replaces the
    recovery commitment (the recovery key is lost) and names the next
    controller. Readers accept it, marked unchecked (`VerifiedAuthority.unchecked`),
    and a recovery that meets the commitment it replaced overrides it."""
    policy_leaves(next_policy)
    body = {"t": SELF_RECOVERY, "id": iid, "n": n, "prev": prev, "controller": controller,
            "next": policy_digest(next_policy), "sealed": seal_policy(next_policy, next_seeds), "at": at}
    return {**body, "sig": old_controller.sign("self-recovery", body)}


def is_self_recovery(ev) -> bool:
    return isinstance(ev, dict) and ev.get("t") == SELF_RECOVERY


def chain_locations(env: dict, after: int = 0) -> set[str]:
    """Location factors of the recovery events after position `after`: a
    reader must see each event served at these (C.P.3)."""
    out = set()
    for ev in (env.get("chain") or [])[after:]:
        if isinstance(ev, dict) and isinstance(ev.get("policy"), dict):
            try:
                out |= {f["location"] for f in policy_leaves(ev["policy"]) if "location" in f}
            except IdentityError:
                pass
    return out


def make_admin_cert(iid, gen, key, label, at, controller: SigningKey):
    """The controller of generation `gen` makes `key` an admin: it may sign
    authority states of that generation (one fixed level, no chains)."""
    body = {"t": "coulomb.admin", "id": iid, "gen": gen, "key": key, "label": label, "at": at}
    return controller.sign_struct("admin", body)


def make_writer_grant(key, label, at, end=None, inbox=None, scope=None, device=None, box=True):
    """inbox: locations this writer uploads its commits/objects to (builders
    pull from there; default: the identity's locations). scope: restricts
    which records the writer may introduce: {"types": [type or "prefix*"],
    "delete": bool}; ops outside it have no effect (Store.advance).
    device: the same device's publisher/admin key, so revoking the device
    revokes all of its keys at once. box=False: the device isn't trusted
    with the box (C.K.2): no box keyring, no messaging keys."""
    g = {"key": key, "label": label, "at": at, "end": end}
    if device is not None:
        g["device"] = device
    if inbox:
        g["inbox"] = list(inbox)
    if scope is not None:
        g["scope"] = {"types": sorted(scope.get("types", [])), "delete": bool(scope.get("delete", False))}
    if not box:
        g["box"] = False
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
                   revoked=(), box=None, services=None, aggregate=None, handles=None):
    """writers: {writer_id: grant}; publishers: {pubkey: [views]};
    retired: digest of the latest retired-writers link, if any; revoked: admin
    keys revoked in this generation; box: the identity's box key
    {"n", "suite", "pub", "tag"} (C.B.2). `controller`: the signing key -- the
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
    if box is not None:
        body["box"] = box
    if services:
        body["services"] = [dict(s) for s in services]
    if aggregate is not None:
        body["aggregate"] = aggregate
    if handles:
        body["handles"] = list(handles)
    return controller.sign_struct("authority", body)


def make_envelope(genesis, chain, authority, admin=None):
    env = {"genesis": genesis, "chain": list(chain or []), "auth": authority}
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
    chain: bytes | None = None  # digest of the latest recovery event (None: never recovered)
    unchecked: tuple = ()  # self-recoveries in the chain (C.P.7), oldest first: ({"n", "digest", "at"}, ...)
    box: dict | None = None  # the identity's box key {"n", "suite", "pub", "tag", "prev"?: [n, tag], "stale"?: True} (C.B.2, C.K.3)
    services: list = field(default_factory=list)  # live services [{"kind", "url", "key"}] (C.B.9)
    aggregate: str | None = None  # consent to aggregation (C.A.1): None, "index" or "serve"
    handles: list = field(default_factory=list)  # names it answers to (coulomb.handles), the preferred first

    def allows(self, what: str) -> bool:
        """May aggregation services do `what` ("index" or "serve") for this identity?"""
        return self.aggregate is not None and AGGREGATE.index(self.aggregate) >= AGGREGATE.index(what)

    def service(self, kind: str) -> dict | None:
        return next((s for s in self.services if s["kind"] == kind), None)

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
        return (self.gen, self.rev, self.digest, sorted(self.revoked), self.chain, self.anchor)

    @property
    def anchor(self) -> tuple | None:
        """(position, prev) of the first self-recovery in the chain (C.P.7): what a recovery
        meeting the commitment it replaced overrides."""
        if not self.unchecked:
            return None
        n = self.unchecked[0]["n"]
        return (n, self.envelope["chain"][n - 1]["prev"])


def valid_location(u) -> bool:
    """A canonical location: a base URL ending in "/", https; or, for
    development and trying things out, file: or plain http to this machine
    or a private network (a LAN, Tailscale): what's there verifies itself,
    and such addresses aren't reachable from the internet anyway."""
    if not (isinstance(u, str) and u.endswith("/")):
        return False
    if u.startswith(("https://", "file:")):
        return True
    return u.startswith("http://") and _private_host(u[7:].split("/", 1)[0])


def _private_host(netloc: str) -> bool:
    import ipaddress

    host = netloc.rsplit("@", 1)[-1]
    host = host[1:].split("]", 1)[0] if host.startswith("[") else host.rsplit(":", 1)[0] if host.count(":") == 1 \
        else host
    if host == "localhost" or host.endswith((".local", ".lan", ".internal", ".home.arpa", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")  # (Tailscale)


def _check_location(u):
    _require(isinstance(u, str), "location must be text")
    _require(valid_location(u), f"bad location {u!r}")


def _sorted_unique(pairs, what):
    keys = [p[0] for p in pairs]
    _require(keys == sorted(keys) and len(set(keys)) == len(keys), f"{what} not sorted/unique")


def check_box_key(box):
    """An authority's `box` entry (C.B.2). A suite this code doesn't know
    still passes: who someone is doesn't depend on knowing their
    cryptography; sealing to them does (coulomb.suites)."""
    _require(box is None or (isinstance(box, dict) and set(box) - {"prev", "stale"} == {"n", "suite", "pub", "tag"}
                             and box.get("stale", True) is True
                             and isinstance(box["n"], int) and box["n"] >= 1
                             and isinstance(box["suite"], int) and box["suite"] >= 1
                             and isinstance(box["pub"], bytes) and isinstance(box["tag"], bytes)
                             and (box["suite"] != 1 or (len(box["pub"]) == 1216 and len(box["tag"]) == 32))
                             and len(box["pub"]) <= BOX_PUB_MAX and len(box["tag"]) <= 64), "bad box key")


def verify_identity(env, expected_id: bytes, last_seen=None, served=None) -> VerifiedAuthority:
    """Verify an envelope (dict or bytes) against an expected IdentityId.

    last_seen: optional (gen, rev, digest[, revoked admin keys[, chain]])
    previously accepted for this identity.
    served: {location: [recovery event digests it serves]}, for the
    location factors of recovery events newer than last_seen (C.P.3): a
    factor is met when that location serves the same event. The caller
    fetches them (`sync.fetch_identity`); a device verifying what it is
    about to publish passes `served=EVERY_LOCATION`.
    Raises IdentityError / RollbackError / ConflictError.
    """
    if isinstance(env, (bytes, bytearray)):
        env = decode(env, ENVELOPE_MAX)
    _require(isinstance(env, dict) and set(env) in ({"genesis", "chain", "auth"}, {"genesis", "chain", "auth", "admin"}),
             "malformed envelope")
    g, chain, auth = env["genesis"], env["chain"], env["auth"]

    # 1. genesis names the identity
    _require(isinstance(g, dict) and g.get("t") == "coulomb.genesis" and g.get("v") == 2, "bad genesis")
    _require(g.get("h") == HASH_SHA256, "unsupported identity hash algorithm")
    _require(identity_id(g) == expected_id, "genesis does not match expected identity")
    _require(isinstance(g["next"], bytes) and len(g["next"]) >= 32, "bad recovery commitment")
    _require(isinstance(g["sealed"], list) and len(g["sealed"]) <= POLICY_LEAVES, "bad sealed policy")
    check_pubkey(g["controller"])
    for u in g["locations"]:
        _check_location(u)

    # 2. the recovery chain: each event reveals the committed policy and meets it
    _require(isinstance(auth, dict) and auth.get("t") == "coulomb.authority", "bad authority")
    gen = auth["gen"]
    _require(isinstance(chain, list) and len(chain) == gen and gen <= RECOVERY_MAX,
             "recovery chain does not match the generation")
    lgen = last_seen[0] if last_seen is not None else 0
    lchain = last_seen[4] if last_seen is not None and len(last_seen) > 4 else None
    # C.P.7: the first self-recovery this reader holds is overridden by a recovery at its place
    # that meets the commitment it replaced (the original recovery key wins)
    anchor = last_seen[5] if last_seen is not None and len(last_seen) > 5 else None
    overriding = bool(anchor) and len(chain) >= anchor[0] and isinstance(chain[anchor[0] - 1], dict) \
        and chain[anchor[0] - 1].get("t") == "coulomb.recovery" and chain[anchor[0] - 1].get("prev") == anchor[1]
    fresh = anchor[0] - 1 if overriding else lgen  # (events after this are new to the reader)
    controller, commitment, prev, head = g["controller"], g["next"], expected_id, None
    unchecked = []
    for n, ev in enumerate(chain, 1):
        if is_self_recovery(ev):
            _require(set(ev) == {"t", "id", "n", "prev", "controller", "next", "sealed", "at", "sig"}
                     and isinstance(ev["at"], int), "bad self-recovery")
            _require(ev["id"] == expected_id and ev["n"] == n and ev["prev"] == prev, "recovery event out of place")
            check_pubkey(ev["controller"])
            _require(isinstance(ev["next"], bytes) and len(ev["next"]) >= 32, "bad recovery commitment")
            _require(isinstance(ev["sealed"], list) and len(ev["sealed"]) <= POLICY_LEAVES, "bad sealed policy")
            head = recovery_digest(ev)
            if fresh >= n == lgen and lchain is not None and head != lchain:
                raise ConflictError("a different recovery at a position already seen")
            _require(verify(controller, "self-recovery", {k: v for k, v in ev.items() if k != "sig"}, ev["sig"]),
                     f"self-recovery {n} isn't signed by the controller")
            unchecked.append({"n": n, "digest": head, "at": ev["at"]})
            controller, commitment, prev = ev["controller"], ev["next"], head
            continue
        _require(isinstance(ev, dict) and set(ev) == {"t", "id", "n", "prev", "policy", "controller", "next",
                                                      "sealed", "at", "sigs"} and ev["t"] == "coulomb.recovery",
                 "bad recovery event")
        _require(ev["id"] == expected_id and ev["n"] == n and ev["prev"] == prev, "recovery event out of place")
        _require(policy_digest(ev["policy"]) == commitment, "recovery policy doesn't match its commitment")
        leaves = policy_leaves(ev["policy"])
        check_pubkey(ev["controller"])
        _require(isinstance(ev["next"], bytes) and len(ev["next"]) >= 32, "bad recovery commitment")
        _require(isinstance(ev["sealed"], list) and len(ev["sealed"]) <= POLICY_LEAVES, "bad sealed policy")
        head = recovery_digest(ev)
        body = {k: v for k, v in ev.items() if k != "sigs"}
        met = set()
        for idx, sig in ev["sigs"]:
            if not (isinstance(idx, int) and 0 <= idx < len(leaves)) or idx in met:
                continue
            f = leaves[idx]
            key = f.get("share") or (controller if f == CONTROLLER else None)
            if key is not None and verify(key, "recovery", body, sig):
                met.add(idx)
        if n > fresh:  # new to this reader: location factors are checked now (C.P.3)
            for i, f in enumerate(leaves):
                if "location" in f and (served is EVERY_LOCATION or head in (served or {}).get(f["location"], [])[n - 1:n]):
                    met.add(i)
        elif n == lgen and lchain is not None and head != lchain:
            raise ConflictError("a different recovery at a position already seen")
        if n > fresh or lchain is None:
            _require(policy_satisfied(ev["policy"], met.__contains__),
                     f"recovery {n} doesn't satisfy its policy")
        controller, commitment, prev = ev["controller"], ev["next"], head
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
        _require(set(grant) <= {"key", "label", "at", "end", "inbox", "scope", "device", "box"},
                 "unknown writer grant field")
        if "device" in grant:
            check_pubkey(grant["device"])
        _require(grant.get("box", False) is False, "bad writer box trust")  # (absent: trusted; else false)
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
    box = auth.get("box")
    check_box_key(box)
    if box is not None and "prev" in box:  # the previous tag key: readers still look under the old pair tags
        p = box["prev"]
        _require(isinstance(p, list) and len(p) == 2 and isinstance(p[0], int) and 1 <= p[0] < box["n"]
                 and isinstance(p[1], bytes) and len(p[1]) == 32, "bad previous box tag key")
    services = auth.get("services") or []
    _require(isinstance(services, list) and len(services) <= SERVICES_MAX, "bad services")
    for s in services:
        _require(isinstance(s, dict) and set(s) == {"kind", "url", "key"} and service_kind_ok(s["kind"])
                 and valid_location(s["url"]), "bad service")
        check_pubkey(s["key"])
    aggregate = auth.get("aggregate")
    _require(aggregate is None or aggregate in AGGREGATE, "bad aggregate")
    from .handles import HANDLES_MAX, is_claim

    handles = auth.get("handles") or []
    _require(isinstance(handles, list) and len(handles) <= HANDLES_MAX and all(map(is_claim, handles))
             and len(set(handles)) == len(handles), "bad handles")

    digest = struct_digest("authority", auth)

    # 5. monotonicity; within a generation, revoked admins stay revoked
    if last_seen is not None and not overriding:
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
        chain=head,
        unchecked=tuple(unchecked),
        box=box,
        services=list(services),
        aggregate=aggregate,
        handles=list(handles),
    )
