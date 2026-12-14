"""Static hosting layout (design §II.11). Paths are relative to a location base URL."""

from __future__ import annotations

from .ids import b32, split_oid

ROOT = "coulomb/"
IDENTITY = ROOT + "identity.cbor"
MUTABLE_SUFFIX = "head.cbor"


def view_head(view: str) -> str:
    return f"{ROOT}views/{view}/head.cbor"


def view_checkpoint(view: str, digest: bytes) -> str:
    """Content-addressed (v4): parallel publishers' siblings never collide."""
    return f"{ROOT}views/{view}/cp/{b32(digest)}.cbor"


def writer_head(wid: bytes) -> str:
    return f"{ROOT}w/{b32(wid)}/head.cbor"


def commit(wid: bytes, seq: int) -> str:
    return f"{ROOT}w/{b32(wid)}/c/{seq}.cbor"


def _sharded(kind: str, digest: bytes) -> str:
    t = b32(digest)
    return f"{ROOT}{kind}/{t[2:4]}/{t}"  # t[0:2] is the alg byte prefix; shard on hash bits


def retired(digest: bytes) -> str:
    """A link of the retired-writers chain (immutable, content-addressed)."""
    return f"{ROOT}retired/{b32(digest)}.cbor"


def node(digest: bytes) -> str:
    return _sharded("n", digest)


def obj(oid: bytes) -> str:
    """Object path within its owner's repository (owner implied by the location)."""
    return _sharded("o", split_oid(oid)[1])


def source_prefix(iid: bytes) -> str:
    """Imported evidence for another identity is served under this prefix, using
    the same sub-layout as that identity's own repository."""
    return f"{ROOT}src/{b32(iid)}/"


def is_mutable(path: str) -> bool:
    return path.endswith((MUTABLE_SUFFIX, "identity.cbor", "/catalog.cbor"))


EDGE_HEAD_S = 5  # (a purging CDN: heads at the edge; readers' fetches share windows this long)


def cache_control(path: str, edge: bool = False) -> str:
    """Caching policy per path class (design §10): mutable pointers must be
    revalidated; content-addressed artifacts are immutable; objects are
    immutable in content but removable on erasure, so cache them briefly.
    `edge`: a CDN in front purges what changes (`coulomb.cdn`), so shared
    caches keep everything until then (`s-maxage`; browsers as before), and
    heads for a few seconds."""
    if is_mutable(path):
        return f"public, max-age=0, s-maxage={EDGE_HEAD_S}" if edge else "no-cache"
    if path.startswith(ROOT + "o/") or "/o/" in path:
        return "public, max-age=300" + (", s-maxage=31536000" if edge else "")
    if path.startswith(ROOT):
        return "public, max-age=31536000, immutable"
    return "public, max-age=60" + (", s-maxage=31536000" if edge else "")


def content_type(path: str) -> str:
    if path.endswith(".html"):
        return "text/html; charset=utf-8"
    if path.endswith(".css"):
        return "text/css"
    # (a bucket serves what it was given: a script needs its type to run under nosniff, a feed
    # to open in a reader, not download)
    if path.endswith(".js"):
        return "text/javascript; charset=utf-8"
    if path.endswith(".json"):
        return "application/json"
    if path.endswith(".xml"):
        return "application/atom+xml" if path.rpartition("/")[2] == "feed.xml" else "application/xml"
    if path.endswith(".cbor") or path.startswith(ROOT + "n/"):
        return "application/cbor"
    return "application/octet-stream"
