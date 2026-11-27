"""Per-device commits and inline operations (design §4, §II.6)."""

from __future__ import annotations

from .codec import decode, encode
from .crypto import SigningKey, struct_digest, verify_struct
from .identity import WRITER_ID_LEN, VerifiedAuthority
from .ids import object_id, owner_of, split_oid

COMMIT_MAX = 1024 * 1024
MAX_OPS = 4096


class CommitError(ValueError):
    pass


def op_create(value: bytes, at: int) -> dict:
    return {"op": "create", "v": value, "at": at}


def op_edit(entity: bytes, value: bytes, at: int) -> dict:
    return {"op": "edit", "e": entity, "v": value, "at": at}


def op_delete(entity: bytes, at: int) -> dict:
    return {"op": "delete", "e": entity, "at": at}


def op_id(owner: bytes, op: dict) -> bytes:
    return object_id(owner, "op", encode(op))


def op_entity(op: dict) -> bytes:
    """The entity an op is about (a create's entity is its value)."""
    return op["v"] if op["op"] == "create" else op["e"]


_OP_FIELDS = {
    "create": {"op", "v", "at"},
    "edit": {"op", "e", "v", "at"},
    "delete": {"op", "e", "at"},
}


def check_op(owner: bytes, op) -> None:
    if not isinstance(op, dict) or op.get("op") not in _OP_FIELDS or set(op) != _OP_FIELDS[op["op"]]:
        raise CommitError(f"malformed op {op!r}")
    if not isinstance(op["at"], int) or op["at"] < 0:
        raise CommitError("op time must be a non-negative integer")
    for f in ("v", "e"):
        if f in op:
            try:
                split_oid(op[f])
            except ValueError as e:
                raise CommitError(f"bad object id in op field {f}") from e
            if owner_of(op[f]) != owner:
                raise CommitError("op references an object of another owner")


def make_commit(owner, writer_id, seq, prev, at, ops, key: SigningKey) -> dict:
    body = {
        "t": "coulomb.commit",
        "id": owner,
        "w": writer_id,
        "seq": seq,
        "prev": prev,
        "at": at,
        "ops": list(ops),
    }
    for op in body["ops"]:
        check_op(owner, op)
    return key.sign_struct("commit", body)


def commit_digest(commit: dict) -> bytes:
    return struct_digest("commit", commit)


def check_commit(commit, auth: VerifiedAuthority) -> tuple[dict, bytes]:
    """Stateless checks: shape, owner, writer grant, signature, ops.
    Chain linkage and terminals are checked by `accepted_limit` / the store."""
    if isinstance(commit, (bytes, bytearray)):
        commit = decode(commit, COMMIT_MAX)
    if not isinstance(commit, dict) or commit.get("t") != "coulomb.commit":
        raise CommitError("not a commit")
    if set(commit) != {"t", "id", "w", "seq", "prev", "at", "ops", "sig"}:
        raise CommitError("commit has wrong fields")
    if commit["id"] != auth.id:
        raise CommitError("commit for a different identity")
    w = commit["w"]
    if not isinstance(w, bytes) or len(w) != WRITER_ID_LEN:
        raise CommitError("bad writer id")
    grant = auth.writers.get(w)
    if grant is None:
        raise CommitError("writer not granted by current authority")
    if grant.get("end") == "none":
        raise CommitError("writer revoked with no accepted commits")
    if not isinstance(commit["seq"], int) or commit["seq"] < 1:
        raise CommitError("bad seq")
    if (commit["seq"] == 1) != (commit["prev"] is None):
        raise CommitError("prev must be null exactly at seq 1")
    if not isinstance(commit["ops"], list) or len(commit["ops"]) > MAX_OPS:
        raise CommitError("bad ops list")
    if not verify_struct(grant["key"], "commit", commit):
        raise CommitError("bad commit signature")
    for op in commit["ops"]:
        check_op(auth.id, op)
    return commit, commit_digest(commit)


def accepted_limit(grant: dict, chain: dict[int, bytes], fork_seq: int | None, base: int = 0) -> int:
    """Highest seq accepted for a writer.

    chain: seq -> digest of the contiguous, prev-linked commits we hold (base..n).
    fork_seq: lowest seq at which conflicting signed commits were seen, if any.
    base: seq covered by the checkpoint the device is anchored on (its commits
    below are not held, and were accepted by that checkpoint's builder).
    """
    n = base
    while n + 1 in chain:
        n += 1
    if fork_seq is not None:
        n = min(n, fork_seq - 1)
    end = grant.get("end")
    if end == "none":
        return 0
    if end is not None:
        tseq, tdig = end
        if chain.get(tseq) == tdig:
            n = min(n, tseq)
        else:
            # Terminal names a commit we don't hold (or another branch): accept only
            # the part that is certainly shared, i.e. before any known fork.
            n = min(n, tseq - 1, (fork_seq - 1) if fork_seq else 0)
    return n
