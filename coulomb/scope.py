"""Scopes (design C.G.1): where a projection's records live and who reads them.

Circles are a core feature, not an app's. Any projection (the microblog,
chat, a photo feed, whatever comes next) writes the same records in either
scope:

- **public:** the record as published, indexed by the core's public maps
  (`time`, `links`) in the store;
- **circle:** the same record sealed to a circle (`Circles.seal`), links
  and all inside the seal. Members' devices open it into private items (app
  "circle"), and `rules` below indexes those items into private maps shaped
  like the public ones, in whichever sealed engine (over `repo.items`) a
  projection builds:

      {p}.time     (type, at, iid)            every record, by type and time
      {p}.time.by  (circle, type, at, iid)    ... one circle's
      {p}.links    (rel, target, at, iid)     records linking to a target
      {p}.blobs    (oid, iid)                 keys of sealed blobs in embeds

(Each entry's value is {"id", "circle", "from", "type", "at"}; a blob's adds "key".)

A projection that wants a circle scope reads these through `Scoped` instead
of writing indexes of its own. Which circles a projection shows is up to it:
a circle's `kind` only says where an app's UI lists the circle ("posts": the
Circles page, as a space; "chat": Messages; "room": inside its parent's
chat), never what records it can hold.
"""

from __future__ import annotations

from .circle import APP as CIRCLE
from .derive import Engine, Items

PREFIX = "scope"


def _links(inner: dict) -> list[tuple[str, bytes | str]]:
    out = []
    for x in inner.get("links") or []:
        if isinstance(x, list) and len(x) == 2 and isinstance(x[0], str) and isinstance(x[1], (bytes, str)):
            out.append((x[0], x[1]))
    return list(dict.fromkeys(out))


def rules(eng: Engine, prefix: str = PREFIX):
    """Register the circle scope's private maps (above) in a sealed engine."""
    circle = Items(CIRCLE)

    def opened(ctx, iid):
        x = ctx.item(iid)
        return x if x is not None and isinstance(x.get("inner"), dict) and isinstance(
            x["inner"].get("type"), str) else None

    def val(x, iid):
        return {"id": iid, "circle": x["circle"], "from": x["from"], "type": x["inner"]["type"], "at": x["at"]}

    @eng.index(f"{prefix}.time", circle)
    def time(ctx, iid):
        x = opened(ctx, iid)
        return [((x["inner"]["type"], x["at"], iid), val(x, iid))] if x else []

    @eng.index(f"{prefix}.time.by", circle)
    def time_by(ctx, iid):
        x = opened(ctx, iid)
        return [((x["circle"], x["inner"]["type"], x["at"], iid), val(x, iid))] if x else []

    @eng.index(f"{prefix}.links", circle)
    def links(ctx, iid):
        x = opened(ctx, iid)
        return [((rel, t, x["at"], iid), val(x, iid)) for rel, t in _links(x["inner"])] if x else []

    @eng.index(f"{prefix}.blobs", circle)
    def blobs(ctx, iid):
        x = opened(ctx, iid)
        out = {}
        for emb in (x["inner"].get("embeds") or []) if x is not None else ():
            if isinstance(emb, dict) and isinstance(emb.get("id"), bytes) and isinstance(emb.get("key"), bytes):
                out[emb["id"]] = emb["key"]
        return [((oid, iid), {**val(x, iid), "key": k}) for oid, k in out.items()]


class Scoped:
    """Reads of the circle scope's maps in a built engine. Entries are
    {"id", "circle", "from", "type", "at"}."""

    def __init__(self, eng: Engine, prefix: str = PREFIX):
        self.eng, self.p = eng, prefix

    def latest(self, type_: str, circle: bytes | None = None, before: int | None = None,
               limit: int | None = None) -> list[dict]:
        """Records of a type, newest first (of one circle, or every one I
        read), at most `limit`, all from before time `before`."""
        m, prefix = (f"{self.p}.time", (type_,)) if circle is None else (f"{self.p}.time.by", (circle, type_))
        return [v for _, v in self.eng.scan(m, prefix, before=(before,) if before is not None else None,
                                            reverse=True, limit=limit)]

    def linking(self, rel: str, target, type_: str | None = None) -> list[dict]:
        """Records with a `rel` link to `target`, oldest first."""
        return [v for _, v in self.eng.scan(f"{self.p}.links", (rel, target)) if type_ is None or v["type"] == type_]

    def blob_key(self, oid: bytes) -> bytes | None:
        got = self.eng.scan(f"{self.p}.blobs", (oid,), limit=1)
        return got[0][1]["key"] if got else None
