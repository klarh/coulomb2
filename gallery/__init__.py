"""The gallery: a projection of its own (design C.H.6), for pictures. Its own records
(gallery.schema): picture posts, comments on them (one level of answers) and reactions,
which the microblog never shows, and which show nowhere but here.

On my site, at gallery/ beside the microblog's pages: my picture posts as a grid, newest
first, in pages bounded like the microblog's, and a page for each picture post with every
picture, its caption, its reactions and the comments held (mine and those of the people I
follow). A tile is its cover (the picture whose role is "cover", else its first), or one
tile per picture when `gallery.stack` is off. How a tile looks comes from the same cascade
as a card (microblog.look), read through the gallery's own schema: `gallery.span` (1x1,
2x1, 1x2, 2x2, guessed from the cover's shape), `gallery.stack`, and each picture's `fit`
(square here unless said) and `focus`.

As a reader it reads, of each person followed, their picture posts, comments and reactions;
its views (`feed`, `photo`) are what an app's Gallery tab shows (coulomb_app.web_gallery).

    gal = gallery.attach(app)   # optional: an app without it has no gallery and no Pictures link
"""

from .part import GALLERY, NAV, Gallery, attach, photo_path, unpublish
from .schema import COMMENT, PHOTO, REACT

__all__ = ["COMMENT", "GALLERY", "NAV", "PHOTO", "REACT", "Gallery", "attach", "photo_path", "unpublish"]
