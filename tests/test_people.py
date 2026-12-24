"""People (hosted._people): everyone here as a card -- picture, names, bio -- a page at a
time, by name, and found by name or bio."""

import re

from coulomb_app import hosted

from .test_hosted import PNG, Browser, Server


def test_people_as_cards_paged_and_searched(tmp_path, monkeypatch):
    monkeypatch.setattr(hosted, "PEOPLE_PAGE", 2)
    s = Server(tmp_path)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        a.post("/app/profile", name="Alice A.", bio="sails <b>boats</b>", files=[("me.png", PNG, "picture")],
               back="/app/settings/profile")
        for n in ("bob", "carol", "dave"):
            Browser(s).post("/app/signup", name=n, password="correct horse")
        s.web.sync_all(wait=True)
        s.web._directory().sync()

        page = a.get("/app/people")[1]
        cards = re.findall(r"<li class=person-card>.*?</li>", page)
        assert len(cards) == 2 and "Alice A.</b>" in cards[0] and "@alice" in cards[0] and "you" in cards[0]
        assert "sails &lt;b&gt;boats&lt;/b&gt;" in cards[0] and "<img class=avatar" in cards[0]
        assert "@bob" in cards[1] and "Follow" in cards[1] and "<svg" in cards[1]
        more = re.search(r"href='([^']+)'>more →", page).group(1)
        page = a.get(more.replace("&amp;", "&"))[1]
        assert "@carol" in page and "@dave" in page and "@alice" not in page and "← first" in page
        assert "more →" not in page

        page = a.get("/app/people?q=boats")[1]
        assert "Alice A." in page and "@bob" not in page
        page = a.get("/app/people?q=car")[1]
        assert "@carol" in page and "@alice" not in page and "Followed elsewhere" not in page
        assert "No one by that name." in a.get("/app/people?q=zed")[1]
    finally:
        s.web.stop()


def test_searching_posts_and_pictures_here(tmp_path):
    """With no query service, the directory searches what's here (Directory.search): posts on
    Everyone, captions in the gallery's; signed out, only those in the public index."""
    from .test_hosted import PNG

    s = Server(tmp_path, apps=("social", "chat", "gallery"), public_pages=True)
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        b.post("/app/signup", name="bob", password="correct horse")
        a.post("/app/post", text="the herons are back on the marsh", back="/app/")
        a.post("/app/article", title="Herons, a field guide", text="long legs", back="/app/")
        b.post("/app/post", text="heronry spotted, and a kingfisher", back="/app/")
        b.post("/app/gallery/post", text="a heron at dawn", alt="grey bird", files=[("h.png", PNG)])
        s.web.sync_all(wait=True)
        s.web._directory().sync()

        page = a.get("/app/everyone?q=heron")[1]
        assert "Search posts here" in page and "marsh" in page and "kingfisher" in page
        assert "field guide" in page and "at dawn" not in page  # (pictures: the gallery's)
        assert "kingfisher" not in a.get("/app/everyone?q=marsh")[1]
        assert "Nothing found." in a.get("/app/everyone?q=zebra")[1]
        _, page = a.get("/app/gallery/everyone?q=grey+bird")
        assert "Search captions" in page and "a heron at dawn" in page
        assert ">Everyone</a>" in a.get("/app/gallery")[1]  # (no query service: the directory's)

        v = Browser(s)
        assert "kingfisher" in v.get("/app/everyone?q=heron")[1]
        assert "a heron at dawn" in v.get("/app/gallery?q=dawn")[1]
        assert "@bob" in v.get("/app/people")[1] and "<span>People</span>" in v.get("/app/everyone")[1]

        # bob out of the public index: out of what anyone not signed in finds, not signed-in searches
        b.post("/app/profile", name="bob", bio="", index_shown="1", back="/app/settings/profile")
        s.web.sync_all(wait=True)
        s.web._directory().sync()
        page = v.get("/app/everyone?q=heron")[1]
        assert "marsh" in page and "kingfisher" not in page
        assert "a heron at dawn" not in v.get("/app/gallery?q=dawn")[1]
        page = v.get("/app/people")[1]
        assert "@alice" in page and "@bob" not in page and "method=post" not in page
        assert "kingfisher" in a.get("/app/everyone?q=heron")[1] and "@bob" in a.get("/app/people")[1]

        # a post deleted leaves the index
        pid = re.search(r'id="p-([^"]+)"', a.get("/app/everyone?q=marsh")[1]).group(1)
        a.post("/app/delete", id=pid, back="/app/")
        s.web.sync_all(wait=True)
        s.web._directory().sync()
        assert "Nothing found." in a.get("/app/everyone?q=marsh")[1]
    finally:
        s.web.stop()


def test_a_gallery_server_alone_has_everyone_and_people(tmp_path):
    from .test_hosted import PNG

    s = Server(tmp_path, apps=("gallery",))
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        b.post("/app/signup", name="bob", password="correct horse")
        b.post("/app/gallery/post", text="moss on stone", alt="green", files=[("m.png", PNG)])
        s.web.sync_all(wait=True)
        s.web._directory().sync()
        page = a.get("/app/gallery/everyone")[1]
        assert "moss on stone" in page
        src = re.search(r"<img class='[^']*' src='([^']+)'", page).group(1)
        assert a.get(src)[0] == 200
        assert "moss on stone" in a.get("/app/gallery/everyone?q=moss")[1]
        card = next(c for c in re.findall(r"<li class=person-card>.*?</li>", a.get("/app/people")[1]) if "@bob<" in c)
        assert "href='/app/gallery/people/" in card
    finally:
        s.web.stop()


def test_searches_not_signed_in_have_their_own_limits(tmp_path):
    """Someone not signed in: a few searches from one address (then a few a minute), from
    visitors' own share of what the index takes, so those signed in are never refused for
    them; the same search again soon is answered from before, at no cost."""
    from coulomb import search
    from coulomb.serve import PEER

    s = Server(tmp_path, apps=("social", "chat"), public_pages=True,
               web_extra={"visitor_searches": (0, 2)})  # (two, then none)
    try:
        a, v = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        a.post("/app/post", text="the herons are back on the marsh", back="/app/")
        s.web.sync_all(wait=True)
        d = s.web._directory()
        d.sync()
        at = "203.0.113.9"

        def find(q):
            return v.go("GET", "/app/everyone?q=" + q, headers={PEER: at})[1]

        for _ in range(5):  # (the same search: once from the address's two)
            assert "marsh" in find("heron")
        assert "Nothing found." in find("zebra")
        assert "busy" in find("kingfisher")  # (a third: refused)
        assert "busy" in find("Kingfisher")
        at = "2001:db8::1"
        assert "Nothing found." in find("kingfisher")  # (another address)
        at = "2001:db8::2"  # (the same /64)
        assert "Nothing found." in find("egret")
        assert "busy" in find("heronry")

        # visitors past their share: those signed in still search
        s.web.visitor_searches, s.web._visitors_rates = (600, 100), {}
        d._visitors = (int(search.time.monotonic()), 10**6)  # (this second's taken)
        at = "198.51.100.7"
        assert "busy" in find("stork")
        assert "marsh" in a.get("/app/everyone?q=heron")[1]

        # a read of every site: what was kept is asked again
        d.sync()
        assert not d._found
    finally:
        s.web.stop()


def test_what_i_do_shows_at_once_on_cards_the_directory_draws(tmp_path, monkeypatch):
    """Everyone (and search, threads, people's pages) are drawn from the server's directory,
    which reads what I did only once my site is published and read again: my reaction, like
    or repost shows on them at once anyway, from my own store, with the counts to match."""
    from coulomb_app.directory import Directory

    s = Server(tmp_path, apps=("social", "chat"))
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        b.post("/app/signup", name="bob", password="correct horse")
        b.post("/app/post", text="a heron, at last", back="/app/")
        s.web.sync_all(wait=True)
        d = s.web._directory()
        d.sync()
        monkeypatch.setattr(Directory, "sync_soon", lambda self, only=None: None)  # (it doesn't read mine again)
        pid = re.search(r'id="p-([^"]+)"', a.get("/app/everyone")[1]).group(1)

        a.post("/app/react", id=pid, key="🎉", on="1", back="/app/everyone")
        a.post("/app/react", id=pid, key="❤️", on="1", back="/app/everyone")
        for page in (a.get("/app/everyone")[1], a.get("/app/everyone?q=heron")[1], a.get("/app/post/" + pid)[1]):
            card = re.search(rf'<article class="card[^"]*" id="p-{pid}">.*?</article>', page, re.DOTALL).group(0)
            assert re.search(r"class='?chip mine'?[^>]*>🎉 1<", card) and re.search(r"chip mine'?[^>]*>❤️ 1<", card)
        assert "chip mine" not in b.get("/app/everyone")[1]  # (only mine, for me)

        a.post("/app/react", id=pid, key="🎉", on="", back="/app/everyone")
        card = re.search(rf'id="p-{pid}">.*?</article>', a.get("/app/everyone")[1], re.DOTALL).group(0)
        assert not re.search(r"chip[^>]*>🎉 ", card) and re.search(r"chip mine'?[^>]*>❤️ 1<", card)

        # my replies too: under the post on Everyone (its replies under it, as Home's) and on its page
        a.post("/app/post", text="where exactly?", reply_to=pid, back="/app/everyone")
        page = a.get("/app/everyone")[1]
        rid = re.search(r'id="p-([^"]+)"[^>]*>(?:(?!</article>).)*where exactly\?', page, re.DOTALL).group(1)
        assert f'id="t-{pid}"' in page and page.index(f'id="p-{pid}"') < page.index(f'id="p-{rid}"')
        a.post("/app/post", text="(and when?)", reply_to=rid, back="/app/everyone")
        for page in (a.get("/app/everyone")[1], a.get("/app/post/" + pid)[1]):
            assert page.count("where exactly?") == 1 and "(and when?)" in page
            assert page.index("where exactly?") < page.index("(and when?)")
        assert "where exactly?" not in b.get("/app/everyone")[1]  # (bob: once the directory reads it)
        monkeypatch.undo()
        d.sync()
        page = b.get("/app/everyone")[1]
        assert "where exactly?" in page and "(and when?)" in page
        assert a.get("/app/everyone")[1].count("where exactly?") == 1  # (read: not twice)
    finally:
        s.web.stop()
