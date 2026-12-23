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
