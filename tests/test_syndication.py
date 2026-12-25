"""Open-web syndication (microblog.syndication, design C.L.4): feeds and
microformats always; a WebSub hub, a webmention receiver and outgoing
webmentions only when turned on."""

import json
import urllib.parse

import pytest

from coulomb.transport import FetchError
from microblog import syndication
from microblog.app import App
from microblog.views import post_path


def page(world, path):
    return (world.hosts["alice"].root / path).read_text()


@pytest.fixture
def alice(world, monkeypatch):
    sent = []

    def request(method, url, headers, body, timeout, allow=None):
        sent.append((url, dict(urllib.parse.parse_qsl(body.decode()))))
        return 202, b""

    monkeypatch.setattr(syndication, "http_request", request)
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
    real = syndication.http_request
    alice.set_syndication("https://hub.example/")
    monkeypatch.setattr(syndication, "http_request", lambda *a, **k: (503, b""))
    alice.post("hello")
    world.publish_app(alice, "alice")
    monkeypatch.setattr(syndication, "http_request", real)
    jobs = []
    alice.syndicate(spawn=jobs.append)
    jobs[0]()
    assert [u for u, _ in alice.sent] == ["https://hub.example/"] * 2


def test_a_failed_send_never_fails_the_publish(world, alice, monkeypatch):
    def down(*a, **k):
        raise FetchError("down")

    alice.set_syndication("https://hub.example/", mentions=True)
    monkeypatch.setattr(syndication, "http_request", down)
    alice.post("hello")
    world.publish_app(alice, "alice")
    assert "hello" in page(world, "index.html")


def test_endpoints_obey_the_fetch_policy(monkeypatch):
    monkeypatch.setattr(syndication, "http_request", lambda *a, **k: pytest.fail("sent"))
    with pytest.raises(FetchError):
        syndication.send("https://a/1", "https://b/", "http://10.0.0.1/wm", allow=lambda u: "10.0.0" not in u)
