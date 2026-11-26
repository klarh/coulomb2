"""A Twitter-like app built on the Coulomb core.

Everything here is a downstream projection: record schemas (`schema`), pure
derived views over the core's verified indexes (`views`), and an owner-side
workflow (`app`, `cli`). The core is not modified for any of it; the core
`time` and `links` indexes answer every query the app needs.
"""
