"""Handles (coulomb.handles): names for an identity, checked both ways; mentions by them,
with their own text; lookups kept few and small; look-alikes flagged."""

import json
import re
import urllib.parse

import pytest

from coulomb import handles
from coulomb.handles import Budget, Checker, key, kind, odd, shown
from coulomb.identity import (
    IdentityError,
    make_authority,
    make_envelope,
    verify_identity,
)
from coulomb.ids import identity_text
from coulomb.repo import RepoError
from microblog.text import render_text

from .test_hosted import BASE, Browser, Server, first_id, follow_by_name

HOST = "localhost:8080"  # (BASE's)


def test_the_grammar():
    assert key("Alice@Social.Example.com") == "alice@social.example.com"
    assert key("x@Bücher.example") == "x@xn--bcher-kva.example"
    assert key("alice@localhost:8080") == "alice@localhost:8080"
    assert key("bob") == "bob" and key("a.example") == "a.example"
    for bad in ("alice@10.0.0.1", "alice@nodots", "-x", "alice@a..b", "a@b@c.example", "alice@ex_ample.com"):
        assert key(bad) is None, bad
    assert [kind(h) for h in ("bob", "a@b.example", "a.example", "j.smith")] == ["local", "server", "domain", "domain"]
    assert handles.is_claim("a@b.example") and handles.is_claim("a.example") and not handles.is_claim("bob")
    assert handles.url_of("a@b.example") == "https://b.example/.well-known/coulomb-handle?name=a"
    assert handles.url_of("a.example") == "https://a.example/.well-known/coulomb-handle"
    assert handles.url_of("a@localhost:8080").startswith("http://localhost:8080/")


def test_look_alikes_are_flagged():
    assert shown("a@xn--bcher-kva.example") == ("a@bücher.example", False)  # (one script, not imitating)
    assert shown("a@xn--80ak6aa92e.com")[1]  # (Cyrillic: kept as xn--, flagged)
    assert shown("xn--pple-43d.com") == ("xn--pple-43d.com", True)  # (a Cyrillic "а" among Latin)
    assert shown("a@xn--bcher-kva.example", {"a@bucher.example"})[1]  # (reads as one already known)
    assert shown("rnatthew@x.example", {"matthew@x.example"})[1] and not shown("matthew@x.example")[1]
    assert odd("Аlice") and not odd("Alice") and not odd("東京さん")  # (Han and kana: written together)


def test_an_identity_lists_its_handles(world):
    from microblog.app import App

    a = App(world.identity("alice"), world.fetcher)
    a.repo.set_handles(["alice@social.example", "alice.example"])
    assert a.repo.authority.handles == ["alice@social.example", "alice.example"]
    with pytest.raises(RepoError):
        a.repo.set_handles(["bob"])  # (a name only people one knows answer to: not a claim)
    with pytest.raises(RepoError):
        a.repo.set_handles([f"a{i}.example" for i in range(handles.HANDLES_MAX + 1)])
    cur, env = a.repo.authority, a.repo.store.envelope(a.repo.iid)
    bad = make_authority(cur.id, cur.gen, cur.rev + 1, cur.locations, cur.writers,
                         {k: sorted(v) for k, v in cur.publishers.items()}, cur.digest, 0,
                         a.repo._key("controller"), handles=["Not A Handle"])
    with pytest.raises(IdentityError, match="handles"):
        verify_identity(make_envelope(env["genesis"], env["chain"], bad), cur.id)


class _Auth:
    def __init__(self, hs):
        self.handles = hs


def _checker(answers: dict, claims: list, calls: list):
    def fetch(url, most):
        calls.append(url)
        return answers.get(url)

    return Checker(fetch, verify=lambda iid, locs, f: _Auth(claims))


def test_a_handle_counts_only_both_ways():
    iid = b"\x01" + b"a" * 32
    said = handles.answer(identity_text(iid), ["https://s.example/alice/"])
    calls = []
    c = _checker({handles.url_of("alice@s.example"): said}, ["alice@s.example"], calls)
    assert c.lookup("alice@s.example") == iid
    assert c.lookup("alice@s.example") == iid and len(calls) == 1  # (remembered)
    c = _checker({handles.url_of("alice@s.example"): said}, ["alice@other.example"], [])
    assert c.lookup("alice@s.example") is None  # (the identity doesn't claim it back)
    assert c.lookup("bob") is None  # (a local name: never looked up)


def test_lookups_are_few_and_failures_are_remembered():
    calls = []
    c = _checker({}, [], calls)
    budget = Budget(3)
    for i in range(6):
        c.lookup(f"x{i}.example", budget)
    assert len(calls) == 3  # (failures count)
    c.lookup("x0.example", Budget())
    assert len(calls) == 3  # (a failure, remembered a while)
    c.forget("x0.example")
    c.lookup("x0.example", Budget())
    assert len(calls) == 4


def test_a_big_or_broken_answer_isnt_one():
    iid = b"\x01" + b"a" * 32
    big = json.dumps({"id": identity_text(iid), "pad": "x" * handles.ANSWER_MAX}).encode()
    assert _checker({handles.url_of("a.example"): big}, ["a.example"], []).lookup("a.example") is None
    assert _checker({handles.url_of("a.example"): b"{nope"}, ["a.example"], []).lookup("a.example") is None


def test_mentions_with_their_own_text():
    at = {"bob": "B", "alice@s.example": "A"}

    def href(h):
        return "/p/" + at[h] if h in at else None

    out = render_text("[Alice B.](@alice@s.example) and [bob@evil.example](@bob) and [Аlice](@bob) [x](@nobody)",
                      at_href=href)
    assert '<a class="mention h-card u-url" href="/p/A" title="@alice@s.example">Alice B.</a> and' in out
    assert ">bob@evil.example</a> <span class=handle>(@bob)</span>" in out  # (text posing as a handle: the real one too)
    assert 'class="mention h-card u-url odd" href="/p/B" title="@bob">Аlice</a>' in out  # (mixed scripts)
    assert out.endswith(" x</p>")  # (no one: its text only)
    assert render_text("@Alice@S.Example", at_href=href) == \
        '<p><a class="mention h-card u-url" href="/p/A">@alice@s.example</a></p>'


# --- on a server ---------------------------------------------------------------------------------

@pytest.fixture
def two(tmp_path):
    s = Server(tmp_path)
    a, b = Browser(s), Browser(s)
    a.post("/app/signup", name="alice", password="correct horse")
    b.post("/app/signup", name="bob", password="battery staple")
    s.web.sync_all(wait=True)
    yield s, a, b
    s.web.stop()


def _iid(s, name):
    return s.roles["/host"].kv.getc("host", f"site/{name}")["iid"]


def _handles(s, name):
    acct = s.web.accounts[name]
    return acct.run(lambda: list(acct.p.repo.authority.handles))


def test_a_server_answers_for_its_sites(two):
    s, _a, _b = two
    assert _handles(s, "alice") == [f"alice@{HOST}"]
    st, out = Browser(s).get("/.well-known/coulomb-handle?name=alice")
    got = json.loads(out)
    assert st == 200 and got["id"] == identity_text(_iid(s, "alice")) and got["locations"] == [BASE + "s/alice/"]
    assert Browser(s).get("/.well-known/coulomb-handle?name=nobody")[0] == 404
    assert s.web.handles.lookup(f"bob@{HOST}") == _iid(s, "bob")  # (both ways: in-process)


def test_mentions_by_handle_and_by_domain(two):
    s, a, b = two
    a.post("/app/post", text=f"hi @bob@{HOST} and [the boss](@bob@{HOST})", back="/app/")
    page = a.get("/app/")[1]
    assert f">@bob@{HOST}</a>" in page and f'title="@bob@{HOST}">the boss</a>' in page

    # bob adds a domain of his own: it counts once the domain answers too
    b.post("/app/handles", do="add", handle="bob.example", back="/app/settings/profile")
    _, settings = b.get("/app/settings/profile")
    assert "@bob.example</td><td>—" in settings and "https://bob.example/.well-known/coulomb-handle" in settings
    s.web.sync_all(wait=True)
    served = {handles.url_of("bob.example"): handles.answer(identity_text(_iid(s, "bob")), [BASE + "s/bob/"])}
    inner = s.web.handles.fetch
    s.web.handles.fetch = lambda url, most: served.get(url) or inner(url, most)
    b.post("/app/handles", do="check", handle="bob.example", back="/app/settings/profile")
    assert "@bob.example</td><td>✓" in b.get("/app/settings/profile")[1]
    a.post("/app/post", text="and [Bob](@bob.example)", back="/app/")
    assert 'title="@bob.example">Bob</a>' in a.get("/app/")[1]

    # preferred first; the server's own can't be removed
    b.post("/app/handles", do="prefer", handle="bob.example", back="/app/settings/profile")
    b.post("/app/handles", do="remove", handle=f"bob@{HOST}", back="/app/settings/profile")
    assert _handles(s, "bob") == ["bob.example", f"bob@{HOST}"]


def test_a_post_looks_up_a_few_handles_at_most(two):
    s, a, _b = two
    asked = []
    s.web.handles.fetch = lambda url, most: asked.append(url)
    a.post("/app/post", text=" ".join(f"@x{i}.example" for i in range(15)), back="/app/")
    assert 0 < len(asked) <= handles.LOOKUPS_MAX
    asked.clear()
    a.post("/app/preview", text="almost @someone@far.examp", **{"as": "post"})
    assert not asked  # (a handle still being typed: not looked up)


def test_someones_page_by_name(two):
    s, a, b = two
    b.post("/app/post", text="hello from bob #cats", back="/app/")
    s.web.sync_all(wait=True)
    bob = identity_text(_iid(s, "bob"))
    for path in ("/@bob", "/@Bob", f"/@bob@{HOST}"):
        st, page = a.get(path)
        assert st == 200 and "hello from bob" in page and bob in page, path
    _, page = a.get("/@bob")
    assert "href='/@bob/tags'" in page  # (its tabs stay at the name)
    assert "#cats" in a.get("/@bob/tags")[1] and "hello from bob" in a.get("/@bob/tags/cats")[1]
    assert "No one by that name." in a.get("/@nobody")[1] and "No one by that name." in a.get("/@-x")[1]
    asked = []
    s.web.handles.fetch = lambda url, most: asked.append(url)
    assert "No one by that name." in a.get("/@bob@elsewhere.example")[1] and len(asked) == 1
    a.post("/app/move/rename", name="alicia")
    assert "Edit profile" in a.get("/@alice")[1]  # (an old name still leads there)
    st, page = Browser(s).get("/@bob")
    assert st == 200 and "hello from bob" not in page  # (signed out: the welcome)


def test_a_rename_takes_its_handle_along(two):
    s, a, _b = two
    a.post("/app/move/rename", name="alicia")
    hs = _handles(s, "alicia")
    assert hs[0] == f"alicia@{HOST}" and f"alice@{HOST}" not in hs


def test_text_mentions_still_parse_as_before():
    from coulomb.mentions import written

    assert written("@bob, mail a@b.example, see https://x.example/@c") == ["bob"]
    assert re.search(r"@bob", render_text("@bob", at_href=lambda h: None))


def test_who_an_at_may_mean(two):
    """A compose box's suggestions (POST /app/mentions): handles that would link, by handle or
    display name, never oneself."""
    import json

    s, a, _b = two
    c = Browser(s)
    c.post("/app/signup", name="cat", display="Bobby Tables", password="correct horse")
    s.web.sync_all(wait=True)

    def ask(q):
        st, page = a.post("/app/mentions", q=q)
        assert st == 200
        return [x["handle"] for x in json.loads(page)]

    assert ask("bo") == ["bob", "cat"]  # (cat: by its display name; a handle that starts so first)
    assert ask("ca") == ["cat"] and ask("al") == [] and "bob" in ask("")
    got = json.loads(a.post("/app/mentions", q="bob")[1])
    assert got[0]["identity"] == identity_text(_iid(s, "bob"))
    _, page = a.get("/app/")
    assert "data-mention" in page
    assert "application/json" not in Browser(s).post("/app/mentions", q="b")[1]  # (signed out: no)
    # (built once, and again only when what it's from changes: not at every letter)
    acct = s.web.accounts["alice"]
    app = acct.p.app
    first = acct.run(app._mention_index)
    ask("b"), ask("bo")
    assert acct.run(app._mention_index) is first
    follow_by_name(a, "bob")
    assert acct.run(app._mention_index) is not first


def test_suggested_in_the_gallery_alone(tmp_path):
    """A server with only the gallery suggests the same people (its captions and comments
    link @handles as posts do)."""
    import json

    s = Server(tmp_path, apps=("gallery",))
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        b.post("/app/signup", name="bob", password="battery staple")
        s.web.sync_all(wait=True)
        assert [x["handle"] for x in json.loads(a.post("/app/mentions", q="b")[1])] == ["bob"]
        assert "data-mention" in a.get("/app/gallery")[1]
    finally:
        s.web.stop()


def test_mentions_in_chat(tmp_path):
    """Messages, group messages and rooms' say whom their @handles mean as posts do: linked
    where they're shown, and a chat's members suggested first."""
    import json

    from .test_hosted import _group_form, _three

    s = Server(tmp_path)
    try:
        bs, ids = _three(s)
        alice, bob = bs["alice"], bs["bob"]
        link = 'href="/app/people/{}"'

        alice.post("/app/send", identity=ids["bob"], text="ask @carol", back="/app/messages")
        _, page = alice.get("/app/messages/" + ids["bob"])
        assert link.format(ids["carol"]) in page and "data-mention='identity:" in page
        ref = re.search(r"data-ref='([^']+)'", page).group(1)
        alice.post("/app/messages/edit", conv=ids["bob"], ref=ref, text="ask @bob", back="/app/messages")
        _, page = alice.get("/app/messages/" + ids["bob"])
        assert link.format(ids["bob"]) in page and link.format(ids["carol"]) not in page

        _, page = alice.post("/app/groups/new", **_group_form(alice, "Club", ids, ["bob", "carol"], "mls"),
                             back="/app/groups/new")
        gid = re.search(r"name=group value='([^']+)'", page).group(1)
        alice.post("/app/groups/send", group=gid, text="@bob your turn", back="/app/groups/" + gid)
        s.web.sync_all(wait=True)
        assert link.format(ids["bob"]) in bob.get("/app/groups/" + gid)[1]
        got = json.loads(alice.post("/app/mentions", q="", **{"in": "group:" + gid})[1])
        assert {x["handle"] for x in got[:2]} == {"bob", "carol"}

        _, page = alice.post("/app/rooms/new", name="Lobby", about="", listed="1", back="/app/rooms/new")
        rid = re.search(r"name=room value='([^']+)'", page).group(1)
        alice.post("/app/rooms/say", room=rid, text="hi @carol", back="/app/rooms/" + rid)
        _, page = alice.get("/app/rooms/" + rid)
        assert link.format(ids["carol"]) in page and f"data-mention='room:{rid}'" in page
    finally:
        s.web.stop()


def test_lookups_within_an_accounts_limits(two):
    """How many handles elsewhere one message looks up is an account limit ("lookups.text",
    coulomb.limits), staff's to change, unlimited included."""
    from coulomb.limits import UNLIMITED

    s, a, _b = two
    seen = []
    s.web.handles._check = lambda h: seen.append(h)
    lim = s.roles["/host"].mod.limits
    alice = _iid(s, "alice")
    text = " ".join(f"@{c}@x{n}.example" for n, c in enumerate("pqrstuvwxyz"))
    a.post("/app/post", text=text, back="/app/")
    assert len(seen) == 8  # (the default)
    seen.clear()
    a.post("/app/post", text=text.replace(".example", ".net"), back="/app/")
    assert seen == []  # (a minute's lookups: a message's worth at once, used up)
    lim.set_override(None, alice, "lookups.minute", UNLIMITED)
    lim.set_override(None, alice, "lookups.text", 2)
    a.post("/app/post", text=text.replace(".example", ".test"), back="/app/")
    assert len(seen) == 2
    lim.set_override(None, alice, "lookups.text", UNLIMITED)
    seen.clear()
    a.post("/app/post", text=text.replace(".example", ".org"), back="/app/")
    assert len(seen) == 11


def test_visitors_lookups_are_rated(tmp_path):
    """Someone's page by a handle elsewhere, for someone not signed in: a few lookups from one
    address, then a few a minute (hosted.VISITOR_LOOKUPS; --web-visitor-lookups-*)."""
    for limits, n in ((None, 3), ((60, 5), 5), ((0, 0), 0)):
        s = Server(tmp_path / str(n), public_pages=True, web_extra={"visitor_lookups": limits} if limits else None)
        try:
            seen = []
            s.web.handles._check = lambda h, seen=seen: seen.append(h)
            v = Browser(s)
            for i in range(6):
                assert "No one by that name." in v.get(f"/@who{i}@x.example")[1]
            assert len(seen) == n
        finally:
            s.web.stop()


def test_short_names_for_people_whose_profile_isnt_held(tmp_path):
    """Someone I don't hold the profile of: @name if their site is here, @name@their.server
    if I know where it is, else a short tag (not the long start of their identity: its first
    five characters are everyone's)."""
    import os

    from coulomb.mentions import location_handle, short_id, short_name, stand_in

    iid = bytes([1]) + os.urandom(32)
    t = identity_text(iid)
    assert short_id(iid) == "c1i…" + t[5:11]
    assert short_name(iid, "Bob", lambda i: "bob") == "Bob"  # (theirs, when known)
    assert short_name(iid, stand_in(iid), lambda i: "bob") == "@bob"
    assert short_name(iid, stand_in(iid), lambda i: None, lambda i: "https://other.example/s/bob/") == "@bob@other.example"
    assert short_name(iid, stand_in(iid)) == short_id(iid)
    assert location_handle("https://bob.example/") == "@bob.example"
    assert location_handle("https://Here.Example/s/bob/", "here.example") == "@bob"
    assert location_handle("not a url") is None

    s = Server(tmp_path)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        acct = s.web.accounts["alice"]
        app = acct.p.app
        assert acct.run(lambda: app.shown_name(iid)) == short_id(iid)
        acct.run(lambda: app.store.set_config("microblog.location:" + iid.hex(), "https://other.example/s/bob/"))
        acct.run(app.engine.refresh)
        assert acct.run(lambda: app.shown_name(iid)) == "@bob@other.example"
        bob = Browser(s)
        bob.post("/app/signup", name="bob", display="Bob", password="correct horse")
        bob_iid = s.web.accounts["bob"].p.repo.iid
        assert acct.run(lambda: app.name(bob_iid)) == stand_in(bob_iid)  # (alice doesn't follow bob)
        assert acct.run(lambda: app.shown_name(bob_iid)) == "@bob"

        # a reply to someone not followed: "replying to @alice", not the start of her identity
        _, page = a.post("/app/post", text="hello", back="/app/")
        pid = first_id(page)
        bob.post("/app/post", text="hi there", reply_to=pid, back="/app/")
        page = bob.get("/app/")[1]
        assert re.search(r"replying to <a [^>]*>@alice</a>", page)
        assert stand_in(acct.p.repo.iid) not in page
    finally:
        s.web.stop()


def test_the_published_site_names_unknown_people_by_where_they_are(tmp_path):
    """On the published site (read anywhere: no "here"), someone whose profile isn't held is
    @name@host where their site is known; else the long form, as before."""
    from coulomb.mentions import stand_in

    s = Server(tmp_path)
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        b.post("/app/signup", name="bob", display="Bob", password="correct horse")
        _, page = a.post("/app/post", text="hello", back="/app/")
        b.post("/app/post", text="hi there", reply_to=first_id(page), back="/app/")
        alice, bob = s.web.accounts["alice"].p.repo.iid, s.web.accounts["bob"]
        app = bob.p.app

        def site():
            return bob.run(lambda: b"".join(v for k, v in app.site_files().items() if k.endswith(".html")).decode())

        assert bob.run(lambda: app.engine.get("microblog.location@1", alice)) is None  # (http here: not taken)
        assert stand_in(alice) in site()  # (not known: the long form)
        bob.run(lambda: app.store.set_config("microblog.location:" + alice.hex(), "https://social.example/s/alice/"))
        bob.run(app.engine.refresh)
        html = site()
        assert re.search(r"replying to <(a|span) [^>]*>@alice@social\.example</(a|span)>", html)
        assert stand_in(alice) not in html
    finally:
        s.web.stop()


def test_follow_by_whatever_one_has(two):
    """Following takes one box: a handle (@ or not; a bare name: someone here), a page of theirs
    on a server (server/@name), or their site's address -- each found, checked, followed at
    their site."""
    s, a, _b = two
    acct = s.web.accounts["alice"]
    bob = identity_text(_iid(s, "bob"))
    host = BASE.split("://")[1].rstrip("/")
    for who in ("bob", "@bob", f"bob@{host}", f"@bob@{host}", f"{BASE}@bob", f"{BASE}@bob@{host}",
                f"{BASE}s/bob/", f"{BASE}s/bob"):
        a.post("/app/follow", who=who, back="/app/people")
        got = acct.run(lambda: [(f["identity"], f["location"]) for f in acct.p.following()])
        assert got == [(bob, BASE + "s/bob/")], who
        a.post("/app/unfollow", identity=bob, back="/app/people")
    _, page = a.post("/app/follow", who="nobody", back="/app/people")
    assert "No one found at nobody@" in page
    assert acct.run(lambda: acct.p.following()) == []
    _, page = a.get("/app/people")
    assert "name=who" in page and "Their site address" not in page  # (one box)


def test_people_search_takes_handles_and_links(two):
    """A search that's a handle or a link (not a name) shows whom it names, to follow or message."""
    s, a, _b = two
    acct = s.web.accounts["alice"]
    bob = identity_text(_iid(s, "bob"))
    host = BASE.split("://")[1].rstrip("/")
    for q in (f"bob@{host}", f"@bob@{host}", f"{BASE}@bob", f"{BASE}s/bob/"):
        _, page = a.get("/app/people?" + urllib.parse.urlencode({"q": q}))
        assert f"@bob@{host}" in page and "value='http://localhost:8080/s/bob/'" in page, q
        assert ">Follow</button>" in page and f"/app/messages/{bob}" in page, q
    a.post("/app/follow", identity=bob, location=BASE + "s/bob/", back="/app/people")
    _, page = a.get("/app/people?" + urllib.parse.urlencode({"q": f"bob@{host}"}))
    assert ">Unfollow</button>" in page
    _, page = a.get("/app/people?" + urllib.parse.urlencode({"q": "nobody@" + host}))
    assert "No one found at nobody@" in page
    _, page = a.get("/app/people?q=bob")  # (a name: searched as words, as before)
    assert "No one found" not in page and acct is not None
