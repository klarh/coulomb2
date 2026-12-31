"""The compose Preview and someone's profile page on the web front end
(coulomb_app/hosted.py, web_social.py): a preview draws no more than a post or
message holds and asks the account's worker only to look up @handles; a profile
reads that one account's follow, not the whole list; and "Publishes to" links
only https addresses (and this server's own), since anyone can say any address."""

import json
import re
import urllib.parse

import pytest

from coulomb.follows import FOLLOW
from coulomb.ids import parse_identity
from coulomb_app.web_social import _whereabout
from microblog.schema import TEXT_MAX

from .test_hosted import BASE, Browser, Server, follow_by_name


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.web.stop()


def _pair(server):
    alice, bob = Browser(server), Browser(server)
    bob.post("/app/signup", name="bob", password="correct horse")
    alice.post("/app/signup", name="alice", password="correct horse")
    return alice, bob


def _run(page):
    """The longest run of x drawn (a count of every x would count the page's random tokens too)."""
    return max(map(len, re.findall("x+", page)), default=0)


def test_preview_draws_at_most_what_a_post_holds(server):
    alice, _ = _pair(server)
    long = "#tag " + "x" * (3 * TEXT_MAX)
    status, out = alice.post("/app/preview", text=long, **{"as": "post"})
    assert status == 200 and "Too long to post" in out and f"{TEXT_MAX:,}" in out
    assert _run(out) < TEXT_MAX  # (only the first TEXT_MAX drawn)
    status, out = alice.post("/app/preview", text=long)  # (a message: the rest isn't sent)
    assert status == 200 and f"Only the first {TEXT_MAX:,} characters are sent" in out
    assert _run(out) < TEXT_MAX
    status, out = alice.post("/app/preview", text="x" * TEXT_MAX, **{"as": "post"})  # (exactly fits)
    assert status == 200 and "Too long" not in out and _run(out) == TEXT_MAX


def test_preview_asks_the_worker_only_for_handles(server, monkeypatch):
    alice, _ = _pair(server)
    bob_id = follow_by_name(alice, "bob")
    acct = server.web.accounts["alice"]
    runs = []
    real = acct.run
    monkeypatch.setattr(acct, "run", lambda fn, *a, **kw: runs.append(fn) or real(fn, *a, **kw))

    status, out = alice.post("/app/preview", text="hello #Rust, mail me at a@b.example", **{"as": "post"})
    assert status == 200 and runs == []  # (no @handle: nothing to look up on its worker)
    assert f"/app/people/{urllib.parse.quote(acct.identity)}/tags/rust\"" in out  # (tags still linked)

    status, out = alice.post("/app/preview", text="hi @bob #Rust", **{"as": "post"})
    assert status == 200 and len(runs) == 1  # (a handle: looked up, once)
    assert f"href=\"/app/people/{urllib.parse.quote(bob_id)}\"" in out and "/tags/rust\"" in out

    status, out = alice.post("/app/preview", text="hi @bob")  # (a message: drawn plain, no lookup)
    assert status == 200 and len(runs) == 1 and "@bob" in out


def test_followed_reads_one_account(server):
    alice, _ = _pair(server)
    carol = Browser(server)
    carol.post("/app/signup", name="carol", password="correct horse")
    bob_id = follow_by_name(alice, "bob")
    carol_id = server.web.accounts["carol"].identity
    acct = server.web.accounts["alice"]
    p = acct.p
    f, whole = acct.run(lambda: (p.followed(bob_id), {x["identity"]: x for x in p.following()}))
    assert f is not None and {k: f[k] for k in whole[bob_id]} == whole[bob_id]  # (as the list has it)
    assert f["locations"] == [BASE + "s/bob/"]
    assert acct.run(lambda: (p.followed(carol_id), p.followed(acct.identity))) == (None, None)

    def flip():  # (moved to the other kind of record: still found, the same)
        p.app.set_public_follows(not f["public"])
        return p.followed(bob_id), {x["identity"]: x for x in p.following()}[bob_id]
    g, listed = acct.run(flip)
    assert g is not None and g["public"] is not f["public"] and g["locations"] == f["locations"]
    assert {k: g[k] for k in listed} == listed
    assert acct.run(lambda: (p.unfollow(bob_id), p.followed(bob_id))[1]) is None


def test_profile_page_skips_the_follow_list(server, monkeypatch):
    alice, _ = _pair(server)
    bob_id = follow_by_name(alice, "bob")
    p = server.web.accounts["alice"].p

    def whole_list(*a, **kw):
        raise AssertionError("the whole follow list was read")

    monkeypatch.setattr(p, "following", whole_list)
    monkeypatch.setattr(p.app, "following", whole_list)
    status, page = alice.get("/app/people/" + bob_id)
    assert status == 200 and ">Unfollow<" in page and f"href='{BASE}s/bob/'" in page
    carol = Browser(server)
    carol.post("/app/signup", name="carol", password="correct horse")
    status, page = alice.get("/app/people/" + server.web.accounts["carol"].identity)
    assert status == 200 and ">Follow<" in page and ">Unfollow<" not in page


def test_publishes_to_links_only_https(server):
    alice, _ = _pair(server)
    bob_id = follow_by_name(alice, "bob")
    acct = server.web.accounts["alice"]
    p = acct.p

    def say():  # (what bob says: any addresses at all)
        follows = p.app.host.follows
        for eid, who, _ in follows._private() + follows._public():
            if who == parse_identity(bob_id):
                p.repo.delete(eid)
        follows._box().put({"type": FOLLOW, "follow": parse_identity(bob_id), "locations": [
            "http://elsewhere.example/bob/", "https://bob.example/", BASE + "s/bob/", "javascript:alert(1)//"]})
    acct.run(say)
    _, page = alice.get("/app/people/" + bob_id)
    where = re.search(r"<dt>Publishes to</dt><dd>(.*?)</dd>", page).group(1)
    assert "href='https://bob.example/'" in where  # (https: linked)
    assert f"href='{BASE}s/bob/'" in where  # (this server's own address: linked, http or not)
    assert "elsewhere.example" in where and "href='http://elsewhere.example" not in where  # (shown, not linked)
    assert "javascript" not in where


def test_whereabout():
    ours = ("http://localhost:8080/",)
    assert _whereabout("https://a.example/", ours).startswith("<li><a href='https://a.example/'")
    assert "<a " in _whereabout("http://localhost:8080/s/a/", ours)
    assert "<a " not in _whereabout("http://localhost:8080.evil.example/", ours)
    assert "<a " not in _whereabout("http://a.example/", ours) and "a.example" in _whereabout("http://a.example/")
    assert _whereabout("ftp://a.example/") == "" and _whereabout("data:text/html,x") == ""
    assert "&#x27;" in _whereabout("https://a.example/'onmouseover='x")  # (escaped)


def test_webmentions_chosen_per_post_the_setting_its_default(server, monkeypatch):
    from microblog import syndication

    found = []
    monkeypatch.setattr(syndication, "ENDPOINTS", syndication.Endpoints(
        find=lambda t, public: found.append((t, public)) or ("https://wm.example/" if "takes" in t else None),
        spawn=lambda fn: fn()))  # (the composer's lookups, at once)
    alice, _ = _pair(server)
    acct = server.web.accounts["alice"]
    status, home = alice.get("/app/")
    assert "name=wm_asked" in home and "name=wm value=1>" in home  # (unticked: the setting is off)
    acct.run(lambda: acct.p.set_syndication(mentions=True))
    status, home = alice.get("/app/")
    assert "name=wm value=1 checked>" in home

    status, out = alice.post("/app/preview", text="see https://takes.example/a and https://not.example/b",
                             wm="1", **{"as": "post"})
    assert status == 200 and "<p class=muted>Webmentions to takes.example</p>" in out
    assert found == [("https://takes.example/a", True), ("https://not.example/b", True)]  # (public only)
    status, out = alice.post("/app/preview", text="see https://not.example/b", wm="1", **{"as": "post"})
    assert "No linked page takes webmentions" in out and len(found) == 2  # (kept)
    status, out = alice.post("/app/preview", text="see https://takes.example/a", **{"as": "post"})
    assert "Webmention" not in out  # (unticked: not looked up)

    # as it's written (app.js): which linked sites take them, from the same day-long answers
    status, out = alice.post("/app/webmention-pages", text="see https://takes.example/a and https://not.example/b")
    assert status == 200 and json.loads(out) == {"hosts": ["takes.example"], "sure": True, "pending": False}
    assert len(found) == 2
    got = json.loads(alice.post("/app/webmention-pages", text="just https://not.example/b")[1])
    assert got == {"hosts": [], "sure": True, "pending": False}  # (none: the box isn't shown)
    got = json.loads(alice.post("/app/webmention-pages", text="", link="https://Takes.example/c#x")[1])
    assert got["hosts"] == ["takes.example"] and found[-1] == ("https://takes.example/c", True)
    assert json.loads(alice.post("/app/webmention-pages", text="no links")[1]) == {"hosts": [], "sure": True,
                                                                                   "pending": False}
    held = syndication.Endpoints(find=lambda t, public: None)
    held.PER_SITE = (0, 60)  # (every lookup held back: not known, so the box shows as before)
    monkeypatch.setattr(syndication, "ENDPOINTS", held)
    got = json.loads(alice.post("/app/webmention-pages", text="see https://other.example/x")[1])
    assert got == {"hosts": [], "sure": False, "pending": False}
    monkeypatch.setattr(syndication, "ENDPOINTS", syndication.Endpoints(
        find=lambda t, public: found.append((t, public)) or ("https://wm.example/" if "takes" in t else None)))

    alice.post("/app/post", text="not this one https://takes.example/a", wm_asked="1", back="/app/")
    alice.post("/app/post", text="nothing chosen https://takes.example/a", back="/app/")
    chosen = acct.run(lambda: {c["text"].split(" https")[0]: acct.p.webmentions_default(c["id"])
                               for c in acct.p.view(["home"])["cards"]})
    assert chosen == {"not this one": False, "nothing chosen": True}
