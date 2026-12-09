"""A Twitter-like app built on the Coulomb core: a part of an identity's
app (`coulomb.app.App`, design C.X.9).

Everything here is a downstream projection: record schemas (`schema`), pure
derived views over the core's verified indexes (`views`), and an owner-side
workflow (`app`, `cli`). The core is not modified for any of it; the core
`time` and `links` indexes answer every query the app needs.
"""

from .app import App, Microblog, attach

__all__ = ["App", "Microblog", "attach"]
