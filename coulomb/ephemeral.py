"""Short-lived signed statements (design C.X.11): what a device says for a
while and never writes to its repository -- where it is, that it's online.

A statement is signed by one of the identity's devices (its device key, as
for service requests) and says when it stops being true (`until`, at most
`TTL_MAX` after it was made). A live service keeps it until then and hands
it to whoever asks; they check it themselves against the identity's
authority, so the service can drop or withhold statements but can't make
or change one.

    st = statement(repo, "nearby.at@1", {"cell": "u4pruy"}, ttl_ms=3_600_000)
    ok = check(st, authority, now)
"""

from __future__ import annotations

from .crypto import SigningKey, verify_struct

DOMAIN = "ephemeral"
TTL_MAX = 24 * 3_600_000
SKEW_MS = 5 * 60_000  # (a device's clock may be this far ahead)
BODY_MAX = 4096


class StatementError(ValueError):
    pass


def make(device: SigningKey, iid: bytes, wid: bytes, kind: str, body: dict, now: int, ttl_ms: int) -> dict:
    if not (0 < ttl_ms <= TTL_MAX):
        raise StatementError(f"a statement lasts up to {TTL_MAX // 3_600_000} hours")
    return device.sign_struct(DOMAIN, {"kind": kind, "body": body, "iid": iid, "wid": wid, "at": now,
                                       "until": now + ttl_ms})


def statement(repo, kind: str, body: dict, ttl_ms: int) -> dict:
    """A statement by this device of `repo`'s identity."""
    return make(SigningKey(repo.keys["publisher"]), repo.iid, repo.keys["wid"], kind, body, repo.clock(), ttl_ms)


def shape_ok(st) -> bool:
    from .codec import encode

    return (isinstance(st, dict) and set(st) == {"kind", "body", "iid", "wid", "at", "until", "sig"}
            and isinstance(st["kind"], str) and len(st["kind"]) <= 64 and isinstance(st["body"], dict)
            and isinstance(st["iid"], bytes) and isinstance(st["wid"], bytes)
            and isinstance(st["at"], int) and isinstance(st["until"], int)
            and 0 < st["until"] - st["at"] <= TTL_MAX and len(encode(st["body"])) <= BODY_MAX)


def check(st, authority, now: int, kind: str | None = None) -> bool:
    """Whether `st` is a statement of `kind`, true now, signed by an active
    device of `authority` (the identity's, verified: `VerifiedAuthority`)."""
    if not shape_ok(st) or (kind is not None and st["kind"] != kind) or st["iid"] != authority.id:
        return False
    if not (st["at"] <= now + SKEW_MS and now < st["until"]):
        return False
    grant = authority.writers.get(st["wid"]) or {}
    key = grant.get("device") if grant.get("end") is None else None
    return key is not None and verify_struct(key, DOMAIN, st)
