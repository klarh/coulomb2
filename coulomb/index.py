"""Entities and index rules (design §II.9).

An index rule maps one entity to a set of (key, value) entries. The engine
diffs emissions per entity, producing additions and retractions, and maintains
one authenticated tree per index. Rules must be pure functions of the entity.

Convention required for selective sync: every index key ends with the
entity's two ckey elements (owner, digest), so any matched key identifies its
entity (`ids.entity_of_key`). `archive` is the special index whose key is
exactly that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable

from .crypto import check_digest
from .ids import ckey, entity_key, is_oid, split_oid


@dataclass(frozen=True)
class Entity:
    id: bytes
    owner: bytes
    entry: dict  # ArchiveEntry: {"s": "live", ...} | {"s": "del", ...}
    record: dict | None  # current payload (None if deleted or unavailable)
    src: bytes | None = None  # checkpoint digest for imported entities; None = own

    @property
    def live(self) -> bool:
        return self.entry["s"] == "live"

    @property
    def created(self) -> int | None:
        return self.entry.get("c")

    @property
    def type(self) -> str | None:
        return self.record.get("type") if self.record else None


@dataclass(frozen=True)
class IndexRule:
    name: str  # map name, also the key in checkpoint roots
    version: str  # bump to force re-emission when the function changes
    fn: Callable[[Entity], Iterable[tuple[bytes, object]]]


def index_rule(name: str, version: str = "1"):
    def deco(fn):
        return IndexRule(name, version, fn)

    return deco


def link_target_elems(target) -> tuple:
    """Key elements for a link target: ObjectId -> (owner, digest); IdentityId or
    other bytes -> (bytes,); text (URL, tag) -> (text,)."""
    if isinstance(target, bytes):
        return split_oid(target) if is_oid(target) else (target,)
    if isinstance(target, str):
        return (target,)
    raise ValueError("link target must be bytes or text")


def entity_elems(e: Entity) -> tuple[bytes, bytes]:
    return split_oid(e.id)


# --- archive entries on the wire (rule coulomb.mine@2 / coulomb.full@2) ---------------
#
# Locally an entry is expanded: {"s": "live", "v": oid, "c", "m", "op": oid} or
# {"s": "del", "op": oid, "d"}. On the wire every id is owned by the entity's
# owner, so only digests are stored, and defaults are omitted (exactly one
# encoding per state):
#   live: {"c": created, "op": digest, ["m": modified if != c], ["v": digest if != entity]}
#   del:  {"d": deleted_at, "op": digest}
# plus "src": checkpoint digest on imported entities in a full view.


class EntryError(ValueError):
    pass


def wire_entry(eid: bytes, entry: dict, src: bytes | None = None) -> dict:
    owner, digest = split_oid(eid)
    if entry["s"] == "del":
        out = {"d": entry["d"], "op": split_oid(entry["op"])[1]}
    else:
        out = {"c": entry["c"], "op": split_oid(entry["op"])[1]}
        if entry["m"] != entry["c"]:
            out["m"] = entry["m"]
        if entry["v"] != eid:
            out["v"] = split_oid(entry["v"])[1]
    if src is not None:
        out["src"] = src
    return out


def _time(x) -> int:
    if not isinstance(x, int) or isinstance(x, bool) or x < 0:
        raise EntryError("bad time in archive entry")
    return x


def _dig(x) -> bytes:
    try:
        check_digest(x)
    except (ValueError, TypeError) as e:
        raise EntryError("bad digest in archive entry") from e
    return x


def parse_entry(eid: bytes, value) -> tuple[dict, bytes | None]:
    """Wire value -> (expanded entry, src). Rejects non-canonical forms."""
    if not isinstance(value, dict):
        raise EntryError("archive entry must be a map")
    owner, digest = split_oid(eid)
    src = _dig(value["src"]) if "src" in value else None
    keys = set(value) - {"src"}
    if keys == {"d", "op"}:
        return {"s": "del", "op": owner + _dig(value["op"]), "d": _time(value["d"])}, src
    if not ({"c", "op"} <= keys <= {"c", "op", "m", "v"}):
        raise EntryError("malformed archive entry")
    c = _time(value["c"])
    m = _time(value["m"]) if "m" in value else c
    if "m" in value and m <= c:
        raise EntryError("non-canonical archive entry (m)")
    v = _dig(value["v"]) if "v" in value else digest
    if "v" in value and v == digest:
        raise EntryError("non-canonical archive entry (v)")
    return {"s": "live", "v": owner + v, "c": c, "m": m, "op": owner + _dig(value["op"])}, src


def entry_value(e: Entity) -> dict:
    """Index value carrying the entity's archive entry. Core `time` and `links`
    use it, and app rules may too: a selective reader then gets the verified
    current state from the matched index entry itself and skips the archive
    lookup (and re-checks), since any edit changes the value."""
    return wire_entry(e.id, e.entry)


@index_rule("archive")
def archive_rule(e: Entity):
    yield entity_key(e.id), wire_entry(e.id, e.entry, e.src)


SEALED_TYPE = "coulomb.sealed@1"  # (coulomb.box.SEALED)


@index_rule("time")
def time_rule(e: Entity):
    """By type and creation time; sealed records by type, tag, time (design
    C.B.4): a reader selects one pair's records by their tag, and a tag says
    nothing to anyone outside the pair."""
    if e.live and e.record and isinstance(e.type, str):
        tag = e.record.get("tag") if e.type == SEALED_TYPE else None
        if isinstance(tag, bytes) and len(tag) == 16:
            yield ckey(e.type, tag, e.created, *entity_elems(e)), entry_value(e)
        else:
            yield ckey(e.type, e.created, *entity_elems(e)), entry_value(e)


@index_rule("links")
def links_rule(e: Entity):
    if not (e.live and e.record):
        return
    links = e.record.get("links") or []
    for link in links:
        if not (isinstance(link, list) and len(link) == 2 and isinstance(link[0], str)):
            continue
        rel, target = link
        try:
            elems = link_target_elems(target)
        except ValueError:
            continue
        yield ckey(rel, *elems, e.created, *entity_elems(e)), entry_value(e)


CORE_RULES = (archive_rule, time_rule, links_rule)


def core_keys(e: Entity) -> list[tuple[str, bytes]]:
    """Every core-index key under which a source checkpoint carries this
    entity's entry, computable from the entry and record alone. Any one proof
    authenticates an import (`sync.verify_import`); readers keep only the
    paths they actually walked as evidence."""
    return [(r.name, k) for r in CORE_RULES for k, _ in r.fn(e)]


# --- helpers for apps building keys/prefixes --------------------------------------


def links_prefix(rel: str, target=None) -> bytes:
    """Prefix for links-index queries, e.g. links_prefix("reply", alice_id) for
    replies to anything of Alice's, or links_prefix("reply", post_id)."""
    return ckey(rel) if target is None else ckey(rel, *link_target_elems(target))


def time_prefix(type_: str) -> bytes:
    return ckey(type_)


def tag_prefix(tag: bytes) -> bytes:
    """Sealed records with one tag, oldest first."""
    return ckey(SEALED_TYPE, tag)
