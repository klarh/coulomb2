"""Nearby: who's near, for a while (an example part of an identity's app,
design C.X.11). Where you are is never written to your site: a device says
it in a short-lived signed statement (`coulomb.ephemeral`) to a presence
service, which keeps it until it stops being true and answers "who's near
this cell" to others who've said where they are. Whoever asks checks every
statement against its identity, and sees distances in bands, not points.

    near = nearby.attach(app, service)   # service: {"url", "key"} of a presence service
    near.share(lat, lon, hours=2)
    near.around(lat, lon)                # [{"identity", "name", "km"}], nearest first
    near.stop()
"""

from .part import Nearby, attach

__all__ = ["Nearby", "attach"]
