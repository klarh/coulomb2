"""The compose Preview and someone's profile page on the web front end
(coulomb_app/hosted.py, web_social.py): a preview draws no more than a post or
message holds and asks the account's worker only to look up @handles; a profile
reads that one account's follow, not the whole list; and "Publishes to" links
only https addresses (and this server's own), since anyone can say any address."""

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


def test_preview_draws_at_most_what_a_post_holds(server):
    alice, _ = _pair(server)
    long = "#tag " + "x" * (3 * TEXT_MAX)
    status, out = alice.post("/app/preview", text=long, **{"as": "post"})
    assert status == 200 and "Too long to post" in out and f"{TEXT_MAX:,}" in out
    assert "x" * TEXT_MAX not in out and out.count("x") < TEXT_MAX  # (only the first TEXT_MAX drawn)
    status, out = alice.post("/app/preview", text=long)  # (a message: the rest isn't sent)
    assert status == 200 and f"Only the first {TEXT_MAX:,} characters are sent" in out
    assert out.count("x") < TEXT_MAX
    status, out = alice.post("/app/preview", text="x" * TEXT_MAX, **{"as": "post"})  # (exactly fits)
    assert status == 200 and "Too long" not in out and out.count("x") == TEXT_MAX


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
