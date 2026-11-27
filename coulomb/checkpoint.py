"""Signed current-state checkpoints (design §6, §II.10)."""

from __future__ import annotations

from .codec import decode
from .crypto import SigningKey, check_digest, struct_digest, verify_struct
from .identity import VerifiedAuthority
from .tree import SCHEMA

CHECKPOINT_MAX = 256 * 1024
# @2: compact archive entries, entry-carrying core indexes.
# @3: precedence (at, op_id); live value = max over creates and edits; orphan
#     edits are never covered -- the archive is a sufficient statistic, so
#     devices can fold on top of a checkpoint (see fold.py).
RULE_MINE = "coulomb.mine@3"
RULE_FULL = "coulomb.full@3"
SUPPORTED_RULES = {RULE_MINE, RULE_FULL}


class CheckpointError(ValueError):
    pass


class SiblingCheckpoint(CheckpointError):
    """A different checkpoint at the seq already seen: a parallel push by
    another publisher (v4). Not newer -- keep what we have."""


def make_checkpoint(
    auth: VerifiedAuthority,
    view: str,
    seq: int,
    prev: bytes | None,
    rule: str,
    frontier: dict,  # writer_id -> (seq, digest|None)
    sources: list,  # [[identity, view, seq, digest], ...]
    roots: dict,  # map name -> root digest
    at: int,
    key: SigningKey,
) -> dict:
    body = {
        "t": "coulomb.checkpoint",
        "id": auth.id,
        "view": view,
        "seq": seq,
        "prev": prev,
        "rule": rule,
        "schema": SCHEMA,
        "auth": [auth.gen, auth.rev, auth.digest],
        "frontier": [[w, s, d] for w, (s, d) in sorted(frontier.items())],
        "sources": sorted(sources),
        "roots": dict(roots),
        "at": at,
        "signer": key.public,
    }
    return key.sign_struct("checkpoint", body)


def checkpoint_digest(cp: dict) -> bytes:
    return struct_digest("checkpoint", cp)


FIELDS = {"t", "id", "view", "seq", "prev", "rule", "schema", "auth", "frontier", "sources", "roots", "at", "signer", "sig"}


def verify_checkpoint(cp, auth: VerifiedAuthority, view: str | None = None, last_seen=None) -> tuple[dict, bytes]:
    """last_seen: optional (seq, digest) previously accepted for this (identity, view)."""
    if isinstance(cp, (bytes, bytearray)):
        cp = decode(cp, CHECKPOINT_MAX)
    if not isinstance(cp, dict) or set(cp) != FIELDS or cp["t"] != "coulomb.checkpoint":
        raise CheckpointError("malformed checkpoint")
    if cp["id"] != auth.id:
        raise CheckpointError("checkpoint for a different identity")
    if view is not None and cp["view"] != view:
        raise CheckpointError("unexpected view")
    if cp["rule"] not in SUPPORTED_RULES or cp["schema"] != SCHEMA:
        raise CheckpointError("unsupported rule or schema")
    if not auth.publisher_may_sign(cp["signer"], cp["view"]):
        raise CheckpointError("signer is not an authorized publisher for this view")
    if not verify_struct(cp["signer"], "checkpoint", cp):
        raise CheckpointError("bad checkpoint signature")
    gen, rev, _ = cp["auth"]
    if (gen, rev) > (auth.gen, auth.rev):
        raise CheckpointError("checkpoint claims a newer authority than verified")
    if not isinstance(cp["roots"], dict):
        raise CheckpointError("bad roots")
    for r in cp["roots"].values():
        check_digest(r)
    digest = checkpoint_digest(cp)
    if last_seen is not None:
        lseq, ldig = last_seen
        if cp["seq"] < lseq:
            raise CheckpointError(f"checkpoint rollback: seq {cp['seq']} < seen {lseq}")
        if cp["seq"] == lseq and digest != ldig:
            raise SiblingCheckpoint("a sibling of the checkpoint already seen at this seq")
    return cp, digest


def frontier_of(cp: dict) -> dict:
    return {w: (s, d) for w, s, d in cp["frontier"]}
