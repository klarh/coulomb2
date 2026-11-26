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


@index_rule("archive")
def archive_rule(e: Entity):
    value = e.entry if e.src is None else {**e.entry, "src": e.src}
    yield entity_key(e.id), value


@index_rule("time")
def time_rule(e: Entity):
    if e.live and e.record and isinstance(e.type, str):
        yield ckey(e.type, e.created, *entity_elems(e)), None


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
        yield ckey(rel, *elems, e.created, *entity_elems(e)), None


CORE_RULES = (archive_rule, time_rule, links_rule)


# --- helpers for apps building keys/prefixes --------------------------------------


def links_prefix(rel: str, target=None) -> bytes:
    """Prefix for links-index queries, e.g. links_prefix("reply", alice_id) for
    replies to anything of Alice's, or links_prefix("reply", post_id)."""
    return ckey(rel) if target is None else ckey(rel, *link_target_elems(target))


def time_prefix(type_: str) -> bytes:
    return ckey(type_)
