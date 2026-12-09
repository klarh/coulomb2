"""Nearby as a part of an identity's app (`coulomb.app.App`)."""

from __future__ import annotations

from coulomb import ephemeral
from coulomb.services import call
from coulomb.store import Store
from coulomb.sync import SyncError, fetch_identity

from . import geo
from .service import AT, CELL, KIND, SCALE


def attach(app, service: dict) -> Nearby:
    """Nearby, through a presence service ({"url", "key"})."""
    return app.add(Nearby(app, service))


class Nearby:
    def __init__(self, app, service: dict):
        self.app, self.service = app, service

    def _call(self, op: str, args: dict):
        repo = self.app.repo
        return call(self.app.net, self.service, op, {**args, "locations": list(repo.authority.locations)},
                    repo.signer())

    def share(self, lat: float, lon: float, hours: float = 2):
        """Say where I am (to ~1 km) for `hours` (never written to my site)."""
        la, lo = round(lat * SCALE), round(lon * SCALE)
        st = ephemeral.statement(self.app.repo, AT, {"cell": geo.encode(la / SCALE, lo / SCALE, CELL), "lat": la, "lon": lo},
                                 int(hours * 3_600_000))
        self._call("announce", {"statement": st})

    def stop(self):
        self._call("withdraw", {})

    def around(self, lat: float, lon: float) -> list[dict]:
        """Who's near: [{"identity", "name", "km"}], nearest first; each
        statement checked against its identity (the service can't make one up)."""
        now, out = self.app.repo.clock(), []
        for x in self._call("around", {}):
            st = x.get("statement")
            if not ephemeral.shape_ok(st):
                continue
            try:
                auth, _ = fetch_identity(Store(":memory:", owner=st["iid"]), st["iid"], x.get("locations") or [],
                                         self.app.fetcher, keep_file=False)
            except SyncError:
                continue
            if not ephemeral.check(st, auth, now, AT):
                continue
            d = geo.km((lat, lon), (st["body"]["lat"] / SCALE, st["body"]["lon"] / SCALE))
            out.append({"identity": st["iid"], "name": self.app.name(st["iid"]), "km": geo.band(d)})
        return sorted(out, key=lambda r: r["km"])


__all__ = ["KIND", "Nearby", "attach"]
