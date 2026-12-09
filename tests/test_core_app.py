"""The core's app and its parts (`coulomb.app`, design C.X.9)."""

from coulomb.app import App


def test_parts_render_their_own_folders(world):
    """Each part that renders says where in the site: the longest match owns
    a path, so no part overwrites another's pages, or the protocol's files."""
    import pytest

    from microblog import attach

    app = App(world.identity("alice"), world.fetcher)
    blog = attach(app)

    class Gallery:
        site = "gallery/"

        def render(self):
            app.write_site(self, {"gallery/index.html": b"<h1>photos</h1>"})

    g = app.add(Gallery())
    blog.post("hello")
    app.render()
    files = set(app.store.files.list(""))
    assert {"gallery/index.html", "index.html"} <= files
    with pytest.raises(ValueError, match="Microblog's"):
        app.write_site(g, {"index.html": b"mine now"})
    with pytest.raises(ValueError, match="Gallery's"):
        app.write_site(blog, {"gallery/index.html": b"mine now"})
    with pytest.raises(ValueError, match="protocol's"):
        app.write_site(blog, {"coulomb/identity.cbor": b"x"})
    for bad in ("gallery/", "coulomb/", "/x/", "x"):
        with pytest.raises(ValueError):
            app.add(type("P", (), {"site": bad})())
