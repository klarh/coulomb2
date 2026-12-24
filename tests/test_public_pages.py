"""Public pages (web_public, --web-public): what's public here, for anyone not signed in,
read-only and a page at a time; off unless the server says so."""

import re

import pytest

from coulomb.ids import parse_object
from coulomb_app import web_public

from .test_hosted import PNG, Browser, Server


def _text(page):
    return page if isinstance(page, str) else page.decode()


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(web_public, "PAGE", 2)
    s = Server(tmp_path, apps=("social", "chat", "gallery"), public_pages=True)
    a = Browser(s)
    a.post("/app/signup", name="alice", password="correct horse")
    for i in range(3):
        a.post("/app/post", text=f"post {i} #cats", back="/app/")
    s.web.sync_all(wait=True)
    yield s, a
    s.web.stop()


def test_off_unless_turned_on(tmp_path):
    s = Server(tmp_path)
    try:
        Browser(s).post("/app/signup", name="alice", password="correct horse")
        for path in ("/app/everyone", "/@alice", "/app/articles"):
            page = Browser(s).get(path)[1]
            assert "Sign up" in page and "Everyone" not in page, path
    finally:
        s.web.stop()


def test_everyone_pages_read_only(site):
    s, _a = site
    v = Browser(s)
    _, page = v.get("/app/everyone")
    assert "post 2" in page and "post 1" in page and "post 0" not in page
    assert "method=post" not in page and "Sign in</a>" in page and "aria-current=page title='Everyone'" in page
    older = re.search(r"href='([^']+)'>older →", page).group(1)
    _, page = v.get(older)
    assert "post 0" in page and "post 2" not in page and "<a href=/app/everyone>← newest</a>" in page
    pid = re.search(r'id="p-([^"]+)"', page).group(1)
    _, page = v.get("/app/post/" + pid)
    assert "post 0" in page and "<form" not in page
    assert v.post("/app/post", text="sneaky", back="/app/")[1].count("sneaky") == 0  # (no posting)
    assert "Sign up" in v.get("/app/settings")[1]  # (the rest: sign in first)


def test_someones_pages(site):
    s, a = site
    a.post("/app/article", title="My long read", text="words words", back="/app/")
    s.web.sync_all(wait=True)
    v = Browser(s)
    _, page = v.get("/@alice")
    assert "post 2" in page and "href='/@alice/tags'" in page and "href='/@alice/articles'" in page
    assert re.search(r"href='/@alice\?before=[0-9a-f]+'>older →", page)
    assert "#cats" in v.get("/@alice/tags")[1]
    assert "post 1" in v.get("/@alice/tags/cats")[1]
    assert "My long read" in v.get("/@alice/articles")[1] and "My long read" in v.get("/app/articles")[1]
    assert "No one by that name." in v.get("/@nobody")[1]


def test_the_gallery(site):
    s, a = site
    a.post("/app/gallery/post", text="a dot #dots", alt="the dot", files=[("dot.png", PNG)])
    _, page = a.get("/app/gallery")
    pid = re.search(r"href='/app/gallery/p/([^']+)'", page).group(1)
    a.post("/app/gallery/comment", on=pid, text="nice one", back="/app/gallery")
    s.web.sync_all(wait=True)
    v = Browser(s)
    assert "the dot" in v.get("/app/gallery")[1] and "the dot" in v.get("/app/gallery/tag/dots")[1]
    assert "#dots" in v.get("/app/gallery/tags")[1]
    _, page = v.get("/app/gallery/p/" + pid)
    assert "nice one" in page and "<form method=post" not in page
    src = re.search(r"<img class='[^']*' src='([^']+)'", page).group(1)
    st, data = v.get(src)
    assert st == 200 and data == PNG


def test_listed_rooms(site, monkeypatch):
    s, a = site
    _, page = a.post("/app/rooms/new", name="Lobby", about="say hi", listed="1", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    for i in range(3):
        a.post("/app/rooms/say", room=rid, text=f"line {i}", back="/app/rooms/" + rid)
    s.web.sync_all(wait=True)
    v = Browser(s)
    assert "Lobby" in v.get("/app/rooms")[1]
    _, page = v.get("/app/rooms/" + rid)
    assert "line 2" in page and "line 1" in page and "line 0" not in page and "<form" not in page
    older = re.search(r"href='([^']+)'>← older", page).group(1)
    _, page = v.get(older)
    assert "line 0" in page and "line 2" not in page


def test_what_isnt_carried_isnt_shown(site):
    s, _a = site
    mod = s.roles["/host"].mod
    v = Browser(s)
    pid = re.search(r'id="p-([^"]+)"', v.get("/app/everyone")[1]).group(1)
    mod.act(None, "withhold", "object", parse_object(pid), "Rule 3")
    _, page = v.get("/app/everyone")
    assert "post 2" not in page and "post 1" in page
    assert "isn't here" in v.get("/app/post/" + pid)[1]
    alice = s.roles["/host"].kv.getc("host", "site/alice")["iid"]
    mod.act(None, "suspend", "identity", alice, "Rule 1")
    assert "Not available on this server." in v.get("/@alice")[1]
    assert "post 1" not in v.get("/app/everyone")[1]


def test_noindex_when_asked(tmp_path):
    from coulomb.serve import respond

    s = Server(tmp_path, apps=("social", "gallery"), public_pages=True, noindex=True)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        a.post("/app/gallery/post", text="a dot", alt="the dot", files=[("dot.png", PNG)])
        s.web.sync_all(wait=True)
        _, h, page = respond(s.roles, "GET", "/app/gallery", b"", {}, s.web)
        assert h["X-Robots-Tag"] == "noindex, nofollow"
        src = re.search(r"<img class='[^']*' src='([^']+)'", page.decode()).group(1)
        assert respond(s.roles, "GET", src, b"", {}, s.web)[1]["X-Robots-Tag"] == "noindex, nofollow"
    finally:
        s.web.stop()
    s = Server(tmp_path / "2", public_pages=True)
    try:
        assert "X-Robots-Tag" not in respond(s.roles, "GET", "/app/everyone", b"", {}, s.web)[1]
    finally:
        s.web.stop()


def test_someone_out_of_the_public_index(site):
    from coulomb.serve import respond

    s, a = site
    b = Browser(s)
    b.post("/app/signup", name="bob", password="battery staple")
    b.post("/app/post", text="bob was here", back="/app/")
    a.post("/app/gallery/post", text="alice's dot", alt="the dot", files=[("dot.png", PNG)])
    _, form = a.get("/app/settings/profile")
    assert "name=index value=1 checked> Public index" in form
    a.post("/app/profile", name="alice", bio="", index_shown="1", back="/app/settings/profile")  # (unticked)
    s.web.sync_all(wait=True)
    assert "name=index value=1> Public index" in a.get("/app/settings/profile")[1]

    # her own site's pages ask search engines not to index them, and the host's headers too
    host = s.roles["/host"]
    page = host.serve("alice/")[2].decode()
    assert '<meta name=robots content="noindex">' in page and host.serve("alice/")[1]["X-Robots-Tag"]
    assert '<meta name=robots content="noindex">' in host.serve("alice/gallery/")[2].decode()
    assert "X-Robots-Tag" not in host.serve("bob/")[1] and "noindex" not in host.serve("bob/")[2].decode()

    # the signed-out lists leave her out; her own pages are there, unindexed
    v = Browser(s)
    page = v.get("/app/everyone")[1]
    assert "bob was here" in page and "post 2" not in page
    assert "the dot" not in v.get("/app/gallery")[1]
    st, h, page = respond(s.roles, "GET", "/@alice", b"", {}, s.web)
    assert st == 200 and b"post 2" in page and h["X-Robots-Tag"] == "noindex, nofollow"
    assert "X-Robots-Tag" not in respond(s.roles, "GET", "/@bob", b"", {}, s.web)[1]
    # (signed in: as before)
    assert "post 2" in a.get("/app/everyone")[1]

    a.post("/app/profile", name="alice", bio="", index_shown="1", index="1", back="/app/settings/profile")
    s.web.sync_all(wait=True)
    assert "post 2" in v.get("/app/everyone")[1] and "X-Robots-Tag" not in host.serve("alice/")[1]
    assert "noindex" not in host.serve("alice/")[2].decode()


def test_the_operators_words(tmp_path):
    """[text] and the pages folder (server_text): nothing unless set; then on their pages, and
    the pages linked from every page's foot."""
    from coulomb.serve import SECURITY_TXT, respond

    s = Server(tmp_path, public_pages=True)
    try:
        page = Browser(s).get("/app/")[1]
        assert "server-text" not in page and "<footer" not in page
        assert Browser(s).get("/app/about/rules")[1].count("Sign in") >= 1  # (no such page: the welcome)
        assert respond(s.roles, "GET", SECURITY_TXT, b"", {}, s.web)[0] == 404
    finally:
        s.web.stop()
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "rules.md").write_text("# Rules\n\n1. Be **kind**\n2. See [the terms](/app/about/terms)\n")
    (pages / "terms.md").write_text("Terms here.\n")
    (pages / "02-Code-of-conduct.md").write_text("Be good.\n")
    (pages / "1_FAQ.md").write_text("Questions.\n")
    (pages / "notes.txt").write_text("not a page\n")
    s = Server(tmp_path / "2", public_pages=True, web_extra={
        "texts": {"welcome": "Hi from **here**", "banner": "Down Sunday", "footer": "Run by @alice",
                  "visitors": "Look around"},
        "pages": str(pages), "security_contact": "mailto:abuse@example.com"})
    try:
        v = Browser(s)
        page = v.get("/app/")[1]
        assert "Hi from <strong>here</strong>" in page or "Hi from <b>here</b>" in page
        assert "Down Sunday" in page and ("<a href=/app/about/faq>FAQ</a> · <a href=/app/about/code-of-conduct>"
                                          "Code of conduct</a> · <a href=/app/about/rules>Rules</a> · "
                                          "<a href=/app/about/terms>Terms</a></nav>") in page
        assert "Privacy" not in page and "Run by" in page
        st, page = v.get("/app/about/rules")
        assert st == 200 and "<h2>Rules</h2>" in page and "kind" in page and s.web.public + "app/about/terms" in page
        assert "Look around" in v.get("/app/everyone")[1]
        assert "Be good." in v.get("/app/about/code-of-conduct")[1] and "notes" not in page
        (pages / "1_FAQ.md").rename(pages / "03-FAQ.md")  # (moved last, without a restart)
        assert "Code of conduct</a> · <a href=/app/about/faq>FAQ</a> · <a href=/app/about/rules>" in v.get("/app/")[1]
        st, _h, body = respond(s.roles, "GET", SECURITY_TXT, b"", {}, s.web)
        assert st == 200 and b"Contact: mailto:abuse@example.com" in body and b"Expires: " in body
        a = Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        assert "Down Sunday" in a.get("/app/")[1] and "Rules</a>" in a.get("/app/settings")[1]
    finally:
        s.web.stop()
