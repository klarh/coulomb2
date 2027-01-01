"""Posts about a page elsewhere (design C.LK): quoting or replying to a page by its address,
its canonical form, the card kept on the post, and finding other posts about the same page."""

import re
import urllib.parse

import pytest

from coulomb import webmention
from coulomb.ids import parse_object
from microblog import linkcard, schema, syndication
from microblog.app import App
from microblog.views import post_path
from tests.test_hosted import Browser, Server

PAGE = "https://blog.example/2026/notes.html"
HTML = ('<html><head><title>Notes &amp; more</title><meta property="og:title" content="Some notes">'
        '<meta property="og:site_name" content="A blog"><meta name="description" content="What I '
        'think\n  about   things"></head><body><meta property="og:title" content="not this"></body>')


def page(world, name, path):
    p = world.hosts[name].root / path
    return p.read_text() if p.exists() else None


@pytest.fixture
def ab(world):
    alice, bob = App(world.identity("alice"), world.fetcher), App(world.identity("bob"), world.fetcher)
    alice.set_profile("Alice", None)
    bob.set_profile("Bob", None)
    return world, alice, bob


# --- addresses -------------------------------------------------------------------------------------

@pytest.mark.parametrize("given, canonical", [
    ("https://Blog.Example/a?utm_source=x&b=1&fbclid=2#top", "https://blog.example/a?b=1"),
    ("https://blog.example:443", "https://blog.example/"),
    ("http://blog.example:80/a/?UTM_Medium=m", "http://blog.example/a/"),
    ("https://blog.example:8443/a?ref=1&gclid=x", "https://blog.example:8443/a?ref=1"),  # (ref: not on the list)
    ("https://www.blog.example/a/", "https://www.blog.example/a/"),  # (www and the slash may be other pages)
    ("https://[2001:db8::1]:443/x", "https://[2001:db8::1]/x"),
])
def test_canonical_addresses(given, canonical):
    assert syndication.canonical_url(given) == canonical
    assert syndication.canonical_url(canonical) == canonical


def test_not_addresses():
    for bad in ("javascript:alert(1)", "ftp://x.example/", "https://x.example/a b", "", None):
        assert syndication.canonical_url(bad) is None


# --- the record and the published site --------------------------------------------------------------

def test_quote_and_reply_to_a_page_with_its_card(ab):
    world, alice, _ = ab
    card = {"title": "Some notes", "site": "A blog", "description": "x" * 400, "extra": "dropped"}
    q = alice.post("", web=("quote", PAGE + "?utm_campaign=z"), card=card)  # (a quote may say nothing)
    r = alice.post("I disagree", web=("reply", PAGE), card={"title": "Some notes"})
    lk = alice.post("", web=("like", PAGE), card=card)  # (a like shows no card)
    with pytest.raises(ValueError):
        alice.post("", web=("reply", PAGE))  # (a reply says something)
    with pytest.raises(ValueError):
        alice.post("x", web=("quote", PAGE), quote=q)  # (a post quotes one thing)
    rec = alice.store.entity(q).record
    assert schema.link_targets(rec, "quote-url") == [PAGE]  # (the canonical address)
    assert rec["web_card"] == {"title": "Some notes", "site": "A blog", "description": "x" * 300}
    assert "web_card" not in alice.store.entity(lk).record
    assert alice.card(q)["web"] == {"rel": "quote", "url": PAGE, "card": rec["web_card"]}

    world.publish_app(alice, "alice")
    html = page(world, "alice", post_path(q))
    assert re.search(r'<div class="link-card h-cite u-quotation-of"><a class=u-url href="' + re.escape(PAGE), html)
    assert "<b class=p-name>Some notes</b>" in html and "A blog · blog.example" in html
    assert "Other posts on this link" not in html  # (a published site lists only its owner's)
    html = page(world, "alice", post_path(r))
    assert f'<div class="link-card h-cite u-in-reply-to"><a class=u-url href="{PAGE}"' in html
    got = webmention.parse(html, world.url("alice") + post_path(r), PAGE)  # (as the page's receiver reads it)
    assert got["wm-property"] == "in-reply-to" and got["url"] == world.url("alice") + post_path(r)
    assert got["author"]["name"] == "Alice" and got["content"]["text"] == "I disagree"
    assert "u-quotation-of" not in html


def test_editing_a_link_post_keeps_its_page_and_card(ab):
    _, alice, _ = ab
    q = alice.post("first", web=("quote", PAGE), card={"title": "Some notes"})
    alice.edit_post(q, "second")
    rec = alice.store.entity(q).record
    assert rec["text"] == "second" and schema.link_targets(rec, "quote-url") == [PAGE]
    assert rec["web_card"] == {"title": "Some notes"}
    lk = alice.post("", web=("repost", PAGE))
    alice.edit_post(lk, "")  # (a repost of a page has no words, edited or not)
    assert schema.link_targets(alice.store.entity(lk).record, "repost-url") == [PAGE]


def test_a_card_from_someone_else_is_cut_short_too():
    rec = {"links": [["quote-url", PAGE]], "web_card": {"title": "t\n" * 500, "site": 3, "evil": "<script>"}}
    assert schema.web_of(rec) == {"rel": "quote", "url": PAGE, "card": {"title": ("t " * 100)[:200]}}


# --- other posts about the same page -----------------------------------------------------------

def test_posts_about_a_page_from_me_and_those_i_follow(ab):
    world, alice, bob = ab
    a1 = alice.post("worth reading", web=("quote", PAGE + "?utm_source=feed"))
    a2 = alice.post("no", web=("reply", PAGE))
    alice.post("", web=("like", PAGE))  # (likes aren't listed)
    alice.post("another page", web=("quote", "https://blog.example/other.html"))
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    b1 = bob.post("me too", web=("quote", PAGE))
    got = [c["id"] for c in bob.about_link("https://BLOG.example/2026/notes.html#x")]
    ids = [parse_object(x) for x in got]
    assert ids == [b1, a2, a1]  # (newest first)
    bob.mute(alice.me)
    assert [parse_object(c["id"]) for c in bob.about_link(PAGE)] == [b1]
    assert bob.about_link("not an address") == []


# --- fetching cards -------------------------------------------------------------------------------

def test_parsing_a_pages_card():
    assert linkcard.parse(HTML) == {"title": "Some notes", "site": "A blog", "description": "What I think about things"}
    assert linkcard.parse("<title> Just a\n  title </title>") == {"title": "Just a title"}
    assert linkcard.parse("<p>nothing") is None
    assert linkcard.parse("<html><head><title>x") == {"title": "x"}  # (cut off: what was read)


NOTE = ('<html><head><title>Bob\'s notes</title><meta property="og:title" content="Sure, but the '
        'second…"><meta property="og:site_name" content="Bob\'s notes"></head><body>'
        '<header class=h-card><a class="p-name u-url" href="/">Bob Example</a></header>'
        '<article class=h-entry><div class="p-name e-content">Sure, but the <b>second</b> point\n'
        'is better.</div><a class=u-url href="/n/1"><time class=dt-published datetime="2026-12-30">'
        'Dec 30</time></a></article></body></html>')
ARTICLE = ('<html><body><article class=h-entry><h1 class=p-name>On gardens</h1><a class="p-author h-card" '
           'href="https://carol.example/">Carol</a><div class=e-content><p>Dig first.</p></div></article>')


def test_a_card_says_who_wrote_the_post_and_what_it_says(ab):
    """A page that marks up a post (h-entry) gives its author and its words, not just a title;
    a note's text isn't shown twice as a title; the card on a reply is its reply context (an
    h-cite), whose author and words are the page's, not the reply's."""
    assert linkcard.parse(NOTE) == {"site": "Bob's notes", "author": "Bob Example",
                                    "text": "Sure, but the second point is better."}
    assert linkcard.parse(ARTICLE) == {"title": "On gardens", "author": "Carol", "text": "Dig first."}
    world, alice, _ = ab
    r = alice.post("I think so too", web=("reply", PAGE), card=linkcard.parse(NOTE))
    q = alice.post("", web=("quote", PAGE), card=linkcard.parse(ARTICLE))
    world.publish_app(alice, "alice")
    html = page(world, "alice", post_path(r))
    card = html[html.index('<div class="link-card h-cite u-in-reply-to">'):]
    card = card[:card.index("</div>") + 6]
    assert card == (f'<div class="link-card h-cite u-in-reply-to"><a class=u-url href="{PAGE}" '
                    'rel="nofollow noopener noreferrer"><b class="p-author h-card">Bob Example</b>'
                    "<span class=site>Bob&#x27;s notes · blog.example</span></a>"
                    "<p class=e-content>Sure, but the second point is better.</p></div>")
    got = webmention.parse(html, world.url("alice") + post_path(r), PAGE)
    assert got["author"]["name"] == "Alice" and got["content"]["text"] == "I think so too"  # (its own, not Bob's)
    html = page(world, "alice", post_path(q))
    assert "<b class=p-name>On gardens</b><span class=site>Carol · blog.example</span>" in html
    assert '<p class=e-content>Dig first.</p>' in html  # (a quote's h-cite: its own microformats)
    feed = page(world, "alice", "feed.xml")
    assert "Bob Example&lt;/a&gt;&lt;br&gt;Sure, but the second point is better." in feed


def test_cards_are_kept_and_limited():
    fetched, now = [], [0.0]

    def fetch(url):
        fetched.append(url)
        return HTML

    cards = linkcard.Cards(fetch, clock=lambda: now[0])
    assert cards.card(PAGE + "?utm_source=x", b"alice")["title"] == "Some notes"
    assert cards.card(PAGE, b"bob")["title"] == "Some notes"  # (kept, by its canonical address)
    assert fetched == [PAGE]
    assert cards.card("http://blog.example/plain", b"alice") is None and len(fetched) == 1  # (https only)

    n, per = linkcard.PER_SITE
    for i in range(n - 1):
        assert cards.card(f"https://blog.example/{i}", b"alice") is not None
    assert cards.card("https://blog.example/one-too-many", b"alice") is None  # (that site, for now)
    now[0] += per
    assert cards.card("https://blog.example/later", b"alice") is not None

    n, per = linkcard.PER_ACCOUNT
    got = [cards.card(f"https://site{i}.example/", b"carol") for i in range(n + 1)]
    assert all(got[:n]) and got[n] is None  # (that account, for now)
    assert cards.card("https://site0.example/", b"carol") is not None  # (kept: no fetch, no limit)

    def broken(url):
        raise OSError("no network here")

    assert linkcard.Cards(broken).card(PAGE, b"alice") is None  # (best effort: no card)


def test_a_post_names_the_page_its_link_leads_to():
    """A reader's or a share's link is often a redirect, or another form of the page's address: a
    post about it names the page itself (where the redirects end, or the address the page gives
    itself on the same site), so its webmention reaches the page and its receiver takes it."""
    pages = {
        "https://feeds.example/~r/blog/1": ("https://blog.example/2026/notes.html?utm_source=rss", HTML),
        "https://blog.example/amp/notes": ("https://blog.example/amp/notes",
                                          '<head><link rel="canonical" href="/2026/notes.html"></head>'),
        "https://blog.example/n/1": ("https://blog.example/n/1", ('<article class=h-entry><a class=u-url '
                                     'href="https://blog.example/2026/notes.html">#</a><p class=e-content>hi</p>')),
        "https://copy.example/notes": ("https://copy.example/notes",
                                      '<head><link rel=canonical href="https://blog.example/2026/notes.html">'),
        "https://feeds.example/plain": ("http://blog.example/2026/notes.html", HTML),
    }
    cards = linkcard.Cards(lambda url: pages[url])
    for given in list(pages)[:3]:
        assert cards.address(given, b"alice") == PAGE, given
    assert cards.card("https://feeds.example/~r/blog/1", b"alice")["title"] == "Some notes"
    assert cards.address("https://copy.example/notes") == "https://copy.example/notes"  # (another site's: never)
    assert cards.address("https://feeds.example/plain") == "https://feeds.example/plain"  # (not to plain http)
    assert linkcard.Cards(lambda url: 1 / 0).address(PAGE + "#x") == PAGE + "#x"  # (not known: as given)


# --- the web app ----------------------------------------------------------------------------------

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(linkcard, "CARDS", linkcard.Cards(lambda url: HTML))
    s = Server(tmp_path)
    yield s
    s.web.stop()


def test_the_page_is_read_off_the_accounts_thread(tmp_path, monkeypatch):
    import threading

    where = []
    monkeypatch.setattr(linkcard, "CARDS", linkcard.Cards(lambda url: where.append(
        threading.current_thread().name) or HTML))
    s = Server(tmp_path)
    try:
        b = Browser(s)
        b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
        b.post("/app/post", text="", link_on="1", link=PAGE, link_as="quote")
        b.post("/app/preview", text="", **{"as": "post"}, link=PAGE + "?page=2")
        assert len(where) == 2 and not any(n.startswith("web-alice") for n in where)  # (a slow site holds no one up)
    finally:
        s.web.stop()


def test_the_link_button_and_the_link_page(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
    _, home = b.get("/app/")
    assert "name=link_on" in home and "name=link_as value=quote checked" in home
    b.post("/app/post", text="worth a read", link_on="1", link=PAGE + "?fbclid=1", link_as="quote")
    b.post("/app/post", text="", link_on="1", link=PAGE, link_as="quote")  # (a quote needs no words)
    b.post("/app/post", text="", link_on="1", link=PAGE, link_as="reply")  # (a reply does: refused)
    b.post("/app/post", text="unticked", link_on="", link=PAGE)  # (Link not ticked: an ordinary post)
    acct = server.web.accounts["alice"]
    posts = acct.run(lambda: [e.record for e in acct.p.app.timeline(10)])
    assert [schema.web_of(r) and schema.web_of(r)["rel"] for r in posts] == [None, "quote", "quote"]
    assert posts[1]["web_card"]["title"] == "Some notes"

    _, home = b.get("/app/")
    about = "/app/link?u=" + urllib.parse.quote(PAGE, safe="")
    assert "Other posts on this link" in home and f"href=\"{about}\"" in home
    _, linked = b.get(about)
    assert linked.count('class="link-card h-cite u-quotation-of"') == 2  # (each post's card)
    assert "<b class=p-name>Some notes</b>" in linked and "worth a read" in linked
    assert "name=link_on value=1 checked" in linked  # (the box below posts about this page)
    _, bad = b.get("/app/link?u=javascript:alert(1)")
    assert "isn't a page's address" in bad


def test_sharing_a_link_from_a_reader(tmp_path, monkeypatch):
    """A reader's "send to" (or the bookmarklet, or the share sheet) opens the link page on the
    page the link leads to, as a reply if it asks, without text that's only the page's title;
    posting names that page. Settings › App offers the bookmarklet and the address."""
    monkeypatch.setattr(linkcard, "CARDS", linkcard.Cards(
        lambda url: (PAGE, HTML) if url.startswith("https://feeds.example/") else (url, None)))
    s = Server(tmp_path)
    try:
        b = Browser(s)
        b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
        q = urllib.parse.urlencode({"url": "https://feeds.example/r/1", "as": "reply"})
        _, linked = b.get("/app/share?" + q)
        assert "name=link_as value=reply checked" in linked and f"value='{PAGE}'" in linked
        assert "feeds.example" not in linked
        q = urllib.parse.urlencode({"title": "Some notes", "text": "Some notes https://feeds.example/r/2"})
        _, linked = b.get("/app/share?" + q)
        assert "></textarea>" in linked and "name=link_as value=quote checked" in linked  # (only its title: left out)
        b.post("/app/post", text="I think so", link_on="1", link="https://feeds.example/r/3", link_as="reply")
        acct = s.web.accounts["alice"]
        rec = acct.run(lambda: acct.p.app.timeline(1)[0].record)
        assert schema.web_of(rec)["url"] == PAGE
        _, tab = b.get("/app/settings/app")
        assert "<div data-share-to hidden><h2>Post about a page</h2>" in tab and "data-bookmarklet" in tab
    finally:
        s.web.stop()


def test_the_preview_shows_the_card(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
    status, out = b.post("/app/preview", text="worth a read", link=PAGE + "?utm_source=x", link_as="quote",
                         **{"as": "post"})
    assert status == 200 and "worth a read" in out
    assert '<div class="link-card h-cite u-quotation-of">' in out and "<b class=p-name>Some notes</b>" in out
    assert f'href="{PAGE}"' in out and "Other posts on this link" not in out
    _, out = b.post("/app/preview", text="no", link=PAGE, link_as="reply", **{"as": "post"})
    assert '<div class="link-card h-cite u-in-reply-to">' in out
    _, out = b.post("/app/preview", text="x", link="javascript:alert(1)", **{"as": "post"})
    assert "isn't a page's http(s) address" in out and "link-card" not in out
    _, out = b.post("/app/preview", text="a message", link=PAGE)  # (not a post: no card)
    assert "link-card" not in out


def test_a_draft_keeps_its_link(ab):
    _, alice, _ = ab
    d = alice.save_draft("later", link=PAGE + "#x", link_as="reply")
    assert alice.drafts() == [(d, {"type": "microblog.draft@1", "text": "later", "link": PAGE, "link_as": "reply"})]
    with pytest.raises(ValueError):
        alice.save_draft("x", link="ftp://nope.example/")
    alice.save_draft("plain", draft=d)
    assert "link" not in alice.drafts()[0][1]


def test_the_link_page_follows_homes_order(server):
    """Posts about a page are in the order of the feed they're like (Home's, design C.RK)."""
    b = Browser(server)
    b.post("/app/signup", name="alice", display="Alice", password="correct horse alice")
    long = "A long look at it. " + "It goes on and on, as long reads do. " * 40
    b.post("/app/post", text=long, link_on="1", link=PAGE, link_as="quote")
    b.post("/app/post", text="short one", link_on="1", link=PAGE, link_as="quote")
    about = "/app/link?u=" + urllib.parse.quote(PAGE, safe="")
    _, linked = b.get(about)
    assert linked.index("short one") < linked.index("A long look")  # (Latest: newest first)
    b.post("/app/home-order", preset="long", back="/app/")
    _, linked = b.get(about)
    assert linked.index("A long look") < linked.index("short one")  # (Long reads: the long one first)
    acct = server.web.accounts["alice"]
    got = acct.run(lambda: acct.p.about_link(PAGE, ordered=True))
    assert got[0]["text"].startswith("A long look") and acct.run(lambda: acct.p.about_link(PAGE))[0]["text"] == "short one"
