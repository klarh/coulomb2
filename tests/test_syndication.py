"""Open-web syndication (microblog.syndication, design C.L.4): feeds and
microformats always; a WebSub hub, a webmention receiver and outgoing
webmentions only when turned on."""

import json
import urllib.parse

import pytest

from coulomb.ids import object_text
from coulomb.transport import FetchError
from microblog import syndication
from microblog.app import App
from microblog.views import post_path


def page(world, path):
    return (world.hosts["alice"].root / path).read_text()


def fake_net(world, sent, monkeypatch):
    """Pages read from the world's hosts; what's posted, kept in `sent`."""

    def request(method, url, headers, body, public):
        assert public  # (an app sends only to public addresses unless its fetcher says otherwise)
        if method == "GET":
            got = world.fetcher.get(url)
            return (200, {"content-type": "text/html"}, got) if got is not None else (404, {}, b"")
        sent.append((url, dict(urllib.parse.parse_qsl(body.decode()))))
        return 202, {}, b""

    monkeypatch.setattr(syndication, "fetch", request)
    monkeypatch.setattr(syndication, "ENDPOINTS", syndication.Endpoints())
    return request


@pytest.fixture
def alice(world, monkeypatch):
    sent = []
    fake_net(world, sent, monkeypatch)
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice", "hi")
    a.sent = sent
    return a


def test_off_by_default_feeds_and_microformats(world, alice):
    p = alice.post("hello https://example.com/x")
    world.publish_app(alice, "alice")
    home, base = page(world, "index.html"), world.url("alice")
    assert 'class="site h-card"' in home and 'h-entry"' in home and "e-content" in home
    assert "u-url" in home and "dt-published" in home
    assert "rel=webmention" not in home and "u-bridgy-fed" not in home
    feed = json.loads(page(world, "feed.json"))
    assert feed["version"] == "https://jsonfeed.org/version/1.1" and feed["feed_url"] == base + "feed.json"
    assert [i["url"] for i in feed["items"]] == [base + post_path(p)] and "hubs" not in feed
    atom = page(world, "feed.xml")
    assert f'<link rel="self" href="{base}feed.xml"/>' in atom and 'rel="hub"' not in atom
    assert alice.sent == []  # (nothing leaves unless turned on)


def test_hub_receiver_and_mentions(world, alice):
    old = alice.post("before turning it on")
    world.publish_app(alice, "alice")
    with pytest.raises(ValueError):
        alice.set_syndication(websub="http://hub.example/")
    alice.set_syndication("https://hub.example/", "https://wm.example/alice", mentions=True)
    target = world.url("bob") + "page.html"  # (a page that names its receiver)
    (world.hosts.setdefault("bob", world.host("bob")).root / "page.html").write_text(
        '<html><link rel="webmention" href="/wm"><p>bob')
    p = alice.post(f"see {target}")
    world.publish_app(alice, "alice")
    base = world.url("alice")
    home = page(world, "index.html")
    assert '<link rel=webmention href="https://wm.example/alice">' in home
    assert '<link rel="hub" href="https://hub.example/"/>' in page(world, "feed.xml")
    assert json.loads(page(world, "feed.json"))["hubs"] == [{"type": "WebSub", "url": "https://hub.example/"}]
    src = base + post_path(p)
    assert alice.sent == [
        ("https://hub.example/", {"hub.mode": "publish", "hub.url": base + "feed.xml"}),
        ("https://hub.example/", {"hub.mode": "publish", "hub.url": base + "feed.json"}),
        (world.url("bob") + "wm", {"source": src, "target": target})]
    assert base + post_path(old) not in json.dumps(alice.sent)  # (from when it was turned on)
    alice.sent.clear()
    world.publish_app(alice, "alice")
    assert alice.sent == []  # (nothing new: nothing sent, the hub not pinged again)


def test_the_sending_runs_elsewhere_after_being_marked_done(world, alice):
    alice.set_syndication("https://hub.example/", mentions=True)
    target = world.url("bob") + "page.html"
    (world.hosts.setdefault("bob", world.host("bob")).root / "page.html").write_text(
        '<html><link rel="webmention" href="/wm"><p>bob')
    world.publish_app(alice, "alice")
    alice.sent.clear()
    alice.post(f"see {target}")
    world.publish_app(alice, "alice")
    alice.sent.clear()
    alice.post(f"again {target}")
    alice.after_publish = lambda: None  # (published; syndicated below, as Profile.flush does)
    world.publish_app(alice, "alice")
    jobs = []
    alice.syndicate(spawn=jobs.append)
    assert alice.sent == [] and len(jobs) == 1  # (the account's thread doesn't wait on the sites)
    alice.syndicate(spawn=jobs.append)
    assert len(jobs) == 1  # (one run at a time)
    alice._syndicating = None  # (a restart, before it ran: what was due is still kept, and goes)
    alice.syndicate(spawn=jobs.append)
    jobs[1]()
    wm = world.url("bob") + "wm"
    assert [u for u, _ in alice.sent] == ["https://hub.example/", "https://hub.example/", wm]
    alice.sent.clear()
    alice.syndicate(spawn=jobs.append)  # (done: taken off, the hub's feed noted)
    assert len(jobs) == 2 and alice.sent == []


def test_a_hub_that_failed_is_pinged_again(world, alice, monkeypatch):
    real = syndication.fetch
    alice.set_syndication("https://hub.example/")
    monkeypatch.setattr(syndication, "fetch", lambda *a, **k: (503, {}, b""))
    alice.post("hello")
    world.publish_app(alice, "alice")
    monkeypatch.setattr(syndication, "fetch", real)
    jobs = []
    alice.syndicate(spawn=jobs.append)
    jobs[0]()
    assert [u for u, _ in alice.sent] == ["https://hub.example/"] * 2


def test_a_failed_send_never_fails_the_publish(world, alice, monkeypatch):
    def down(*a, **k):
        raise FetchError("down")

    alice.set_syndication("https://hub.example/", mentions=True)
    monkeypatch.setattr(syndication, "fetch", down)
    alice.post("hello")
    world.publish_app(alice, "alice")
    assert "hello" in page(world, "index.html")


def test_endpoints_are_public_addresses_checked_on_the_connection():
    for endpoint in ("http://10.0.0.1/wm", "https://10.0.0.1/wm", "https://127.0.0.1/wm", "https://[::1]/wm",
                     "https://169.254.169.254/latest", "https://[::ffff:127.0.0.1]/wm"):
        with pytest.raises(FetchError):  # (no request made: refused before connecting)
            syndication.send("https://a.example/1", "https://b.example/", endpoint, public=True)
        with pytest.raises(FetchError):
            syndication.discover(endpoint, public=True)


def test_endpoint_discovery_as_the_recommendation_asks():
    find = syndication.endpoint_in
    page = "https://b.example/a/post?x=1"
    assert find(page, {"link": '<https://wm.example/x>; rel="webmention"'}, b"<link rel=webmention href=/no>") \
        == "https://wm.example/x"  # (the header first)
    assert find(page, {"link": '<https://x.example/>; rel="other", </wm?k=v>; rel="webmention other"'}, b"") \
        == "https://b.example/wm?k=v"  # (one of several, its rel a list; relative, query kept)
    assert find(page, {"link": "</wm>; rel=webmention"}, b"") == "https://b.example/wm"  # (unquoted)
    html = b'<!-- <link rel="webmention" href="/commented"> --><a rel="webmention nofollow" href="wm2">x</a>' \
           b'<link rel="webmention" href="/later">'
    assert find(page, {"content-type": "text/html; charset=utf-8"}, html) == "https://b.example/a/wm2"
    assert find(page, {}, b'<link rel="webmention" href="">') == page  # (empty: the page itself)
    assert find(page, {"content-type": "application/json"}, b'<link rel="webmention" href="/x">') is None
    assert find(page, {}, b'<link rel="webmention" href="javascript:x">') is None


def test_discovery_follows_redirects_from_the_final_address(monkeypatch):
    seen = []

    def request(method, url, headers, body, public):
        seen.append(url)
        if url == "https://b.example/old":
            return 301, {"location": "/new/"}, b""
        return 200, {"content-type": "text/html"}, b'<link rel="webmention" href="wm">'

    monkeypatch.setattr(syndication, "fetch", request)
    assert syndication.discover("https://b.example/old", True) == "https://b.example/new/wm"
    assert seen == ["https://b.example/old", "https://b.example/new/"]
    monkeypatch.setattr(syndication, "fetch", lambda *a: (302, {"location": "https://b.example/loop"}, b""))
    assert syndication.discover("https://b.example/loop", True) is None  # (too many redirects)


def test_lookups_are_kept_and_limited():
    calls = []
    clock = [0.0]
    ep = syndication.Endpoints(find=lambda t, public: calls.append(t) or "https://wm.example/", clock=lambda: clock[0])
    pages = [f"https://b.example/{i}" for i in range(12)]
    assert ep.which(pages, True, b"me") == pages[:10]  # (at most LINKS_MAX looked at)
    assert ep.endpoint(pages[11], True, b"me") is None and len(calls) == 10  # (10 a minute from one site)
    assert ep.endpoint(pages[11], True, limited=False) == "https://wm.example/"  # (sending isn't limited)
    assert ep.which(pages[:3], True, b"me") == pages[:3] and len(calls) == 11  # (kept a day)
    clock[0] += 61
    assert ep.endpoint("https://b.example/x", True, b"me") and len(calls) == 12


def test_draft_lookups_answer_at_once_and_failures_wait():
    """The composer's lookups (Endpoints.takes) answer from what's kept at once and look up the
    rest in the background (pending: asked again); a failure isn't tried again by them for a few
    minutes, but sending tries; held back by the limits: not known, nor pending."""
    from coulomb.transport import FetchError

    calls, jobs, clock = [], [], [0.0]

    def find(t, public):
        calls.append(t)
        if "down" in t:
            raise FetchError("unreachable")
        return "https://wm.example/" if "takes" in t else None

    ep = syndication.Endpoints(find=find, clock=lambda: clock[0], spawn=jobs.append)
    pages = ["https://takes.example/a", "https://not.example/b", "https://down.example/c"]
    assert ep.takes(pages, True, b"me") == {"takes": [], "sure": False, "pending": True} and calls == []
    assert ep.takes(pages, True, b"me")["pending"] and len(jobs) == 3  # (already under way: not again)
    for job in jobs:
        job()
    assert ep.takes(pages, True, b"me") == {"takes": [pages[0]], "sure": False, "pending": False}
    assert ep.takes(pages[:2], True, b"me") == {"takes": [pages[0]], "sure": True, "pending": False}
    assert len(calls) == 3 and len(jobs) == 3  # (kept; the failure too, for now)
    with pytest.raises(FetchError):
        ep.endpoint(pages[2], True, b"me")  # (Preview: failed a moment ago)
    with pytest.raises(FetchError):
        ep.endpoint(pages[2], True, limited=False)  # (sending tries again)
    assert len(calls) == 4
    clock[0] += ep.FAILED_KEEP_S + 1
    assert ep.takes([pages[2]], True, b"me")["pending"] and len(jobs) == 4  # (a few minutes on: tried again)

    held = syndication.Endpoints(find=find, clock=lambda: clock[0], spawn=jobs.append)
    held.PER_SITE = (0, 60)
    assert held.takes(["https://other.example/x"], True, b"me") == {"takes": [], "sure": False, "pending": False}
    inline = syndication.Endpoints(find=find, clock=lambda: clock[0], spawn=lambda fn: fn())
    assert inline.takes(pages[:2], True, b"me") == {"takes": [pages[0]], "sure": True, "pending": False}


def bob_page(world, name="page.html", html='<html><link rel="webmention" href="/wm"><p>bob'):
    (world.hosts.setdefault("bob", world.host("bob")).root / name).write_text(html)
    return world.url("bob") + name


def test_each_post_as_chosen_when_written(world, alice):
    target, wm = bob_page(world), world.url("bob") + "wm"
    alice.post(f"settings off, nothing chosen {target}")
    p = alice.post(f"settings off, chosen on {target}", webmentions=True)
    world.publish_app(alice, "alice")
    src = world.url("alice") + post_path(p)
    assert alice.sent == [(wm, {"source": src, "target": target})]
    assert alice.webmentions_for(p) and not alice.webmentions_for()  # (a new one starts with the setting)
    alice.sent.clear()
    alice.set_syndication(mentions=True)
    alice.post(f"settings on, chosen off {target}", webmentions=False)
    a = alice.article("Settings on", f"nothing chosen {target}")
    world.publish_app(alice, "alice")
    assert alice.sent == [(wm, {"source": world.url("alice") + post_path(a), "target": target})]


def test_an_edit_tells_every_page_told_before_and_a_delete_tells_them_its_gone(world, alice):
    one, two = bob_page(world, "one.html"), bob_page(world, "two.html")
    wm, mine = world.url("bob") + "wm", world.url("alice")
    p = alice.post(f"see {one} and {mine}x.html", webmentions=True)  # (my own site isn't told)
    world.publish_app(alice, "alice")
    src = mine + post_path(p)
    assert alice.sent == [(wm, {"source": src, "target": one})]
    alice.sent.clear()
    alice.edit_post(p, f"see {two} instead")
    world.publish_app(alice, "alice")
    assert sorted(t["target"] for _, t in alice.sent) == [one, two]  # (one, so it can take it down)
    alice.sent.clear()
    world.publish_app(alice, "alice")
    assert alice.sent == []
    alice.delete(p)
    world.publish_app(alice, "alice")
    assert not (world.hosts["alice"].root / post_path(p)).exists()  # (its page gone: it answers 404)
    assert alice.sent == [(wm, {"source": src, "target": two})]
    alice.sent.clear()
    world.publish_app(alice, "alice")
    assert alice.sent == []


def test_feeds_show_a_post_as_a_reader_should(world, alice):
    """A reader sees what the site shows: pictures, links made absolute, what a reply answers
    (in words and as thr:in-reply-to), a quoted post; a short post has no title of its own
    words; an edit keeps the first publishing time; the feeds say who they're by."""
    from .test_look import png

    base = world.url("alice")
    alice.set_profile(avatar=png(8, 8))
    bob = App(world.identity("bob"), world.fetcher)
    bob.set_profile("Bob", "")
    bp = bob.post("bob's thought")
    world.publish_app(bob, "bob")
    alice.follow(bob.me, world.url("bob"))
    pic = alice.post("a *short* one with #tag", images=[(png(4, 4), "image/png", "a dot")])
    reply = alice.post("so true", reply_to=bp)
    alice.post("look", quote=pic)
    alice.post("nice page", web=("reply", "https://example.com/page"))
    alice.edit_post(pic, "a *short* one with #tag, edited")
    world.publish_app(alice, "alice")

    feed = json.loads(page(world, "feed.json"))
    items = {i["url"]: i for i in feed["items"]}
    first = items[base + post_path(pic)]
    assert "title" not in first and f'<img src="{base}coulomb/o/' in first["content_html"]
    assert 'alt="a dot"' in first["content_html"] and f'href="{base}tag/' in first["content_html"]
    assert first["date_modified"] > first["date_published"]
    answer = items[base + post_path(reply)]
    assert answer["content_html"].startswith(f'<p>In reply to <a href="{world.url("bob")}post/')
    assert answer["_coulomb"]["in_reply_to"].endswith(post_path(bp))
    quoting = next(i for i in feed["items"] if i["content_html"].startswith("<p>look</p>"))
    assert "<blockquote><p><a" in quoting["content_html"] and ">Alice</a>:</p>" in quoting["content_html"]
    page_reply = next(i for i in feed["items"] if "nice page" in i["content_html"])
    assert page_reply["content_html"].count("example.com/page</a>") == 1  # (no card: said once)
    assert feed["icon"].startswith(base) and feed["authors"][0]["avatar"] == feed["icon"]

    atom = page(world, "feed.xml")
    assert 'xmlns:thr="http://purl.org/syndication/thread/1.0"' in atom and "<title></title>" in atom
    assert f'<thr:in-reply-to ref="urn:coulomb:{object_text(bp)}" href="{world.url("bob")}' in atom
    assert '<thr:in-reply-to ref="https://example.com/page"' in atom and "<published>" in atom
    assert f"<icon>{feed['icon']}</icon>" in atom and "<subtitle>hi</subtitle>" in atom

    home = page(world, "index.html")
    assert 'type="application/atom+xml" title="Alice" href="feed.xml"' in home
    assert 'title="Alice (JSON Feed)" href="feed.json"' in home and "articles.xml" not in home
    alice.article("An article", "Its text.")
    world.publish_app(alice, "alice")
    assert 'title="Alice · Articles" href="articles.xml"' in page(world, "articles.html")
    assert "articles.xml" not in page(world, "index.html")


def test_feeds_hold_a_number_of_posts_and_a_span_of_days(world, alice):
    """A feed holds at least the last N posts and every post from the D days before the newest
    (the site's SITE record; 20 and 14 unless it says), FEED_MOST at most: a burst doesn't push
    posts out before readers see them, and a quiet site still shows its last N."""
    from microblog.schema import FEED_MOST, FEED_SPAN

    day = 86_400_000

    def held():
        return len(json.loads(page(world, "feed.json"))["items"])

    assert alice.feed_span() == FEED_SPAN == {"posts": 20, "days": 14}
    for _ in range(30):  # (a quiet site: a post a month)
        world.clock.t += 30 * day
        alice.post("monthly")
    world.publish_app(alice, "alice")
    assert held() == 20
    world.clock.t += 30 * day
    for _ in range(40):  # (a burst: forty in an hour, all within the days)
        world.clock.t += 60_000
        alice.post("busy")
    world.publish_app(alice, "alice")
    assert held() == 40  # (more than 20: everything from the 14 days before the newest)

    alice.set_feed_span(5, 1)
    world.publish_app(alice, "alice")
    assert alice.feed_span() == {"posts": 5, "days": 1} and held() == 40
    world.clock.t += 2 * day
    alice.post("later")  # (the burst is now more than a day before the newest)
    world.publish_app(alice, "alice")
    assert held() == 5

    alice.set_feed_span(FEED_MOST, 365)
    for _ in range(FEED_MOST):
        alice.post("flood")
    world.publish_app(alice, "alice")
    assert held() == FEED_MOST  # (the most a feed holds, whatever the days take in)
    for bad in ((0, 14), (20, 0), (FEED_MOST + 1, 14), (20, 366), (True, 14)):
        with pytest.raises(ValueError):
            alice.set_feed_span(*bad)


def test_draft_lookups_run_on_their_own_threads():
    """A slow page is looked up on the lookups' threads: the composer's request answers at once."""
    import threading

    go, done = threading.Event(), threading.Event()

    def slow(t, public):
        go.wait(5)
        done.set()
        return "https://wm.example/"

    ep = syndication.Endpoints(find=slow)
    assert ep.takes(["https://slow.example/a"], True, b"me")["pending"]  # (returned while it waits)
    go.set()
    assert done.wait(5)
    for _ in range(100):
        if not ep.takes(["https://slow.example/a"], True, b"me")["pending"]:
            break
        threading.Event().wait(0.01)
    assert ep.takes(["https://slow.example/a"], True, b"me") == {"takes": ["https://slow.example/a"], "sure": True,
                                                                "pending": False}
