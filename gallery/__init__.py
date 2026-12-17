"""The gallery: my posts' pictures as a grid, its own projection of the same records
(design C.H.6), at gallery/ beside the microblog's pages.

It lists my posts and articles that have an image (their ["media", "image"] link), newest
first, in pages bounded like the microblog's. Each item is a tile linking to its post's page:
its cover (the image whose role is "cover", else its first), or one tile per image when
`gallery.stack` is off. How a tile looks comes from the same cascade as a card (look.py),
read through the gallery's own schema: `gallery.span` (1x1, 2x1, 1x2, 2x2, guessed from the
cover's shape), `gallery.stack`, and each image's `fit` (square here unless said) and
`focus`. Hints for other projections are ignored here, and the gallery's are ignored there.

    gal = gallery.attach(app)   # after microblog.attach(app); renders with every publish
"""

from .part import GALLERY, Gallery, attach

__all__ = ["GALLERY", "Gallery", "attach"]
