"""The presence service ("nearby.presence"): who said they're where, until
when. It keeps each identity's latest statement (one at a time) under its
map cell, for as long as the statement says, and tells those who've said
where they are who's in the cells around theirs."""

from __future__ import annotations

from coulomb import ephemeral
from coulomb.services import (
    RoleContext,
    Service,
    ServiceError,
    Visitors,
    op,
    register_role,
)

from . import geo

KIND = "nearby.presence"
AT = "nearby.at@1"  # a statement's kind: {"cell": precision CELL, "lat", "lon": in 1/SCALE degrees (whole: ~1 km)}
CELL, SCALE = 5, 100  # (cells ~5 km across; points to ~1 km)
PER_CELL = 100


def body_ok(body: dict) -> bool:
    lat, lon, cell = body.get("lat"), body.get("lon"), body.get("cell")
    return (set(body) == {"cell", "lat", "lon"} and type(lat) is int and type(lon) is int
            and -90 * SCALE <= lat <= 90 * SCALE and -180 * SCALE <= lon <= 180 * SCALE
            and cell == geo.encode(lat / SCALE, lon / SCALE, CELL))


class Presence(Service, Visitors):
    kind = KIND

    def __init__(self, key, fetcher, kv=None, clock=None, net=None):
        super().__init__(key, kv, *([clock] if clock else []), net=net)
        self.fetcher = fetcher

    @op
    def announce(self, req):
        """Where I am, until when: {"locations", "statement"} (a statement of kind AT)."""
        iid, _, auth = self.visitor(req)
        st, now = req["args"].get("statement"), self.clock()
        if not (ephemeral.check(st, auth, now, AT) and body_ok(st["body"])):
            raise ServiceError("not a good statement of where you are")
        self._forget(iid)
        ttl = st["until"] - now
        self.kv.putc("cells", f"{st['body']['cell']}/{iid.hex()}", {"st": st, "locations": req["args"]["locations"]}, ttl)
        self.kv.putc("who", iid.hex(), st["body"]["cell"], ttl)
        return True

    @op
    def withdraw(self, req):
        iid, _, _ = self.visitor(req)
        self._forget(iid)
        return True

    @op
    def around(self, req):
        """Statements in my cell and those around it: [{"statement", "locations"}] (theirs to check)."""
        iid, _, _ = self.visitor(req)
        mine = self.kv.getc("who", iid.hex())
        if mine is None:
            raise ServiceError("say where you are first")
        out = []
        for c in geo.around(mine):
            out += [{"statement": v["st"], "locations": v["locations"]}
                    for _, v in self.kv.scanc("cells", c + "/", limit=PER_CELL) if v["st"]["iid"] != iid]
        return out

    def _forget(self, iid: bytes):
        cell = self.kv.getc("who", iid.hex())
        if cell is not None:
            self.kv.delete("cells", f"{cell}/{iid.hex()}")
            self.kv.delete("who", iid.hex())


def role(ctx: RoleContext) -> Presence:
    return Presence(ctx.key, ctx.fetcher, ctx.kv, ctx.clock, ctx.net)


register_role(KIND, role)
