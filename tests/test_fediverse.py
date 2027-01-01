"""Other sites, two ways, by webmention (design C.AP): new and edited posts
tell the pages they link to or act on; replies, likes and reposts that come
back are received (this server's own receiver, or webmention.io's feed),
shown in the app, and the ones the author chooses are shown on the site;
posts can reply to, like and repost a post elsewhere."""

import json
import re
import urllib.parse

import pytest

from coulomb.ids import object_text, parse_object
from coulomb.index import links_prefix
from coulomb.webmention import parse
from microblog import syndication
from microblog.app import App
from microblog.views import post_path
from tests.test_hosted import BASE, Browser, Server


def page(world, path):
    p = world.hosts["alice"].root / path
    return p.read_text() if p.exists() else None


@pytest.fixture
def alice(world, monkeypatch):
    from tests.test_syndication import fake_net

    sent = []
    fake_net(world, sent, monkeypatch)
    a = App(world.identity("alice"), world.fetcher)
    a.set_profile("Alice", "hi")
    a.sent = sent
    return a


def told(sent, endpoint):
    return [x[1]["source"] for x in sent if x[0] == endpoint]


# --- out: new and edited posts tell the pages they link to ----------------------------------------

def test_new_and_edited_posts_tell_the_pages_they_link_to(world, alice):
    target = world.url("bob") + "note.html"
    (world.host("bob").root / "note.html").write_text('<html><link rel="webmention" href="/wm"><p>bob')
    wm = world.url("bob") + "wm"
    old = alice.post(f"before turning it on {target}")
    world.publish_app(alice, "alice")
    alice.set_syndication(mentions=True)
    a, b = alice.post(f"first {target}"), alice.post(f"second {target}")
    world.publish_app(alice, "alice")
    base = world.url("alice")
    assert told(alice.sent, wm) == [base + post_path(a), base + post_path(b)]
    alice.sent.clear()
    world.publish_app(alice, "alice")
    assert alice.sent == []  # (nothing changed)

    alice.edit_post(a, f"first, edited {target}")  # (an older post: not the newest)
    world.publish_app(alice, "alice")
    assert told(alice.sent, wm) == [base + post_path(a)]
    alice.sent.clear()

    alice.set_profile("Alice B.", "hi")  # (every page changes, but no post did)
    world.publish_app(alice, "alice")
    assert alice.sent == []
    r = alice.post("a reply to myself", reply_to=b)  # (b didn't change, but it got a reply: Salmention)
    world.publish_app(alice, "alice")
    assert told(alice.sent, wm) == [base + post_path(b)]
    assert f'<div hidden><a class=u-comment href="../{post_path(r)}"></a></div></article>' in \
        page(world, post_path(b))  # (in its h-entry: what bob's page reads when told again)
    alice.sent.clear()

    alice.delete(b)
    world.publish_app(alice, "alice")
    assert page(world, post_path(b)) is None  # (gone: the page told of it hears so, and takes it down)
    assert told(alice.sent, wm) == [base + post_path(b)]
    alice.sent.clear()
    alice.edit_post(old, f"from before, edited {target}")
    world.publish_app(alice, "alice")
    assert told(alice.sent, wm) == [base + post_path(old)]  # (edited since it was turned on)


def test_another_device_tells_the_pages_a_post_it_changes_linked_to(world, alice):
    """What was sent is each device's own: a device that deletes (or edits) a post another one
    sent keeps the pages it links to as told of it first, so they hear of the change too."""
    from microblog.app import App as Microblog
    from tests.test_multidevice import join

    target = world.url("bob") + "note.html"
    (world.host("bob").root / "note.html").write_text('<html><link rel="webmention" href="/wm"><p>bob')
    wm, base = world.url("bob") + "wm", world.url("alice")
    alice.set_syndication(mentions=True)
    a = alice.post(f"first {target}")
    b = alice.post(f"second {target}")
    world.publish_app(alice, "alice")
    assert told(alice.sent, wm) == [base + post_path(a), base + post_path(b)]
    alice.sent.clear()

    phone = join(world, alice.repo, "phone")  # (it never published: nothing it sent)
    phone.bootstrap(world.fetcher)
    papp = Microblog(phone, world.fetcher)
    papp.edit_post(a, "first, no link now")
    papp.delete(b)
    world.publish_app(papp, "alice")
    assert page(world, post_path(b)) is None
    assert sorted(told(alice.sent, wm)) == sorted([base + post_path(a), base + post_path(b)])


def test_the_app_marks_how_a_posts_webmentions_went(world, alice, monkeypatch):
    """A small mark on my post in the app (never on my site): sending, sent, not taken, or not
    sent, with a line per page on hover; only the pages it links to now."""
    from types import SimpleNamespace

    from coulomb_app.web_social import Links
    from microblog import syndication

    bob, carol, dan = (world.url(n) + "note.html" for n in ("bob", "carol", "dan"))
    (world.host("bob").root / "note.html").write_text('<html><link rel="webmention" href="/wm"><p>bob')
    (world.host("carol").root / "note.html").write_text("<html><p>no endpoint")
    (world.host("dan").root / "note.html").write_text('<html><link rel="webmention" href="/wm"><p>dan')
    fetch = syndication.fetch

    def broken(method, url, headers, body, public):
        return (500, {}, b"") if method == "POST" and url.startswith(world.url("dan")) else \
            fetch(method, url, headers, body, public)

    monkeypatch.setattr(syndication, "fetch", broken)
    alice.set_syndication(mentions=True)
    links = Links(None, None, "/app/", SimpleNamespace(p=SimpleNamespace(app=alice)))

    def mark(eid):
        return links.sent({"id": object_text(eid), "mine": True})

    quiet = alice.post("no links")
    r = alice.post("a reply", web=("reply", bob))
    untaken = alice.post("a reply", web=("reply", carol))
    world.publish_app(alice, "alice")
    assert mark(quiet) == "" and mark(untaken) == ""  # (nothing sent: no mark)
    said = f"Webmention sent to {world.url('bob')[8:-1]}"
    assert mark(r) == (f"<details class='wm-st sent'><summary title='{said}' aria-label='{said}'>✓</summary>"
                       f"<span class=wm-say>{said}</span></details>")  # (on hover, or tapped)
    three = alice.post(f"see {carol} and {dan}", web=("reply", bob))
    world.publish_app(alice, "alice")
    got = mark(three)
    assert "wm-st failed" in got and ">!</summary>" in got  # (the worst of them)
    assert "doesn&#x27;t take webmentions" in got and "Couldn&#x27;t send a webmention to" in got
    assert "HTTP 500" in got and "Webmention sent to" in got
    alice.edit_post(three, f"only {carol} now")
    world.publish_app(alice, "alice")
    got = mark(three)  # (what it links to now: bob's, still its reply, and carol's)
    assert ">✓</summary>" in got and "doesn&#x27;t take webmentions" in got and world.url("dan")[8:-1] not in got
    assert "wm-st" not in page(world, post_path(r))  # (the app's alone)


def test_a_site_that_had_bridgy_fed_on_loses_it(world, alice):
    """Bridgy Fed was dropped (it needs a site at a whole domain): what was saved goes quietly."""
    alice._set_setting(syndication={"bridgy": True, "mentions": True})
    alice.store.set_config("microblog.bridgy", True)
    assert alice.settings()["syndication"] == {"mentions": True}
    alice._syndication_config(alice.settings()["syndication"])  # (as when the app opens)
    assert alice.store.config("microblog.bridgy") is None
    alice.post("hello")
    world.publish_app(alice, "alice")
    assert "u-bridgy-fed" not in page(world, "index.html") and "fed.brid.gy" not in page(world, "index.html")


# --- out: acting on posts elsewhere -----------------------------------------------------------

def test_reply_like_and_repost_a_post_elsewhere(world, alice):
    there = "https://mastodon.example/@bob/1"
    r = alice.post("good point", web=("reply", there))
    lk = alice.post("", web=("like", there))
    bo = alice.post("", web=("repost", there))
    with pytest.raises(ValueError):
        alice.post("", web=("reply", there))  # (a reply says something)
    with pytest.raises(ValueError):
        alice.post("x", web=("like", "javascript:alert(1)"))
    world.publish_app(alice, "alice")
    assert f'<div class="link-card h-cite u-in-reply-to"><a class=u-url href="{there}"' in page(world, post_path(r))
    assert parse(page(world, post_path(r)), world.url("alice") + post_path(r), there)["wm-property"] == "in-reply-to"
    assert f'class="u-like-of" href="{there}"' in page(world, post_path(lk))
    assert f'class="u-repost-of" href="{there}"' in page(world, post_path(bo))
    card = alice.card(r)
    assert card["web"] == {"rel": "reply", "url": there}


def test_webmentions_go_to_the_page_acted_on(world, alice):
    target = world.url("bob") + "note.html"
    (world.host("bob").root / "note.html").write_text('<html><link rel="webmention" href="/wm"><p>bob')
    alice.set_syndication(mentions=True)
    p = alice.post("", web=("like", target))
    world.publish_app(alice, "alice")
    assert (world.url("bob") + "wm", {"source": world.url("alice") + post_path(p), "target": target}) in alice.sent


# --- in: microformats ---------------------------------------------------------------------------

T = "https://alice.example/post/x.html"


def test_parsing_what_a_source_says():
    html = (f'<div class="h-entry"><a class="u-url" href="/r/1">#</a>'
            '<span class="p-author h-card"><a class="u-url p-name" href="https://m.example/@bob">Bob</a></span>'
            f'<a class="u-in-reply-to" href="{T}">re</a><div class="e-content"><p>Nice <b>post</b></p></div>'
            '<time class="dt-published" datetime="2026-12-01T10:00:00Z">then</time></div>')
    got = parse(html, "https://bridge.example/c/1", T)
    assert got["wm-property"] == "in-reply-to" and got["in-reply-to"] == T
    assert got["author"] == {"type": "card", "name": "Bob", "url": "https://m.example/@bob"}
    assert got["content"]["text"] == "Nice post" and got["url"] == "https://bridge.example/r/1"
    assert got["published"] == "2026-12-01T10:00:00Z"
    like = parse(f'<div class=h-entry><a class=u-like-of href="{T}/">♥</a></div>', "https://b.example/l", T)
    assert like["wm-property"] == "like-of"  # (a trailing slash is the same page)
    assert parse('<a href="https://elsewhere.example/">x</a>', "https://b.example/l", T) is None
    plain = parse(f'<p>see <a href="{T}">this</a></p>', "https://b.example/m", T)
    assert plain["wm-property"] == "mention-of"


# --- in: this server's receiver, shown in the app and on the site ------------------------------------

REPLY = ('<div class="h-entry"><span class="p-author h-card"><a class="u-url p-name" '
         'href="https://m.example/@bob">Bob</a></span><a class="u-in-reply-to" href="{t}">re</a>'
         '<a class="u-url" href="https://m.example/@bob/9">#</a><div class="e-content">Hi <script>x</script>'
         'there</div></div>')


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.web.stop()


def signup(server, name):
    b = Browser(server)
    b.post("/app/signup", name=name, display=name.title(), password="correct horse " + name)
    return b


def test_the_servers_receiver_from_receiving_to_the_site(server):
    alice = signup(server, "alice")
    alice.post("/app/post", text="what do you think?")
    _, home = alice.get("/app/")
    pid = re.search(r'id="p-(c1o[^"]+)"', home).group(1)
    assert respond_get_status(server, "/wm/alice/mentions.jf2") == 404  # (not chosen: not received)
    info = json.loads(respond_get(server, "/.well-known/coulomb.json"))
    assert info["roles"]["webmention"] == BASE + "wm/"  # (where it answers, not the role's name)
    alice.post("/app/syndication", read="1", receive="own", back="/app/settings/profile")
    acct = server.web.accounts["alice"]
    s = acct.run(lambda: acct.p.app.settings()["syndication"])
    assert s["receive"] == "own" and s["feed"] == BASE + "wm/alice/mentions.jf2"
    assert s["webmention"] == BASE + "wm/alice"
    target = BASE + "s/alice/" + post_path(parse_object(pid))
    acct.run(acct.p.flush)
    assert f'<link rel=webmention href="{BASE}wm/alice">' in server.roles["/host"].serve("alice/")[2].decode()

    pages = {}
    wm = server.roles["/webmention"]
    wm.fetch = lambda url: (200, pages[url].encode()) if url in pages else (410, b"")
    wm.spawn = lambda fn: fn()  # (checked before the answer, here: its status page says how)
    src = "https://fed.example/convert/1"

    def send(source, tgt):
        """How a webmention went: an error at once, else its status page's {"status", "summary"}."""
        from coulomb.serve import respond

        body = urllib.parse.urlencode({"source": source, "target": tgt}).encode()
        status, headers, msg = respond(server.roles, "POST", "/wm/alice", body,
                                       {"content-type": "application/x-www-form-urlencoded"})
        if status != 201:
            return status, msg
        assert msg == b"queued" and headers["Location"].startswith(BASE + "wm/alice/status/")
        return json.loads(respond_get(server, headers["Location"][len(BASE) - 1:]))

    assert send(src, "https://elsewhere.example/x")[0] == 400  # (not a page of this site)
    assert send(src, BASE + "s/bob/post/x.html")[0] == 400
    assert send("https://fed.example/none", target)["status"] == "rejected"  # (gone: nothing to keep)
    pages[src] = "<p>no link here</p>"
    assert send(src, target) == {"status": "rejected", "summary": "the source doesn't link to the target",
                                 "source": src, "target": target}
    pages[src] = REPLY.format(t=target)
    assert send(src, target)["status"] == "accepted"
    feed = json.loads(respond_get(server, "/wm/alice/mentions.jf2?sort-dir=up"))
    (e,) = feed["children"]
    assert e["wm-property"] == "in-reply-to" and e["content"]["text"] == "Hi there"  # (no script, no markup)
    assert e["author"]["name"] == "Bob" and e["wm-target"] == target

    _, notes = alice.get("/app/notifications")
    assert "From elsewhere" in notes and "Bob</a> replied" in notes and "Hi there" in notes
    _, thread = alice.get("/app/post/" + pid)
    assert "From elsewhere" in thread and "Show on my site" in thread
    assert f"href='{target}'" in thread and "Public page" in thread  # (my post's public address, to share)
    assert "Boost" not in thread and "value='like'" not in thread  # (coulomb's words: Repost, no Like)
    alice.post("/app/fedi-show", id=pid, item=e["wm-id"], back="/app/post/" + pid)
    _, thread = alice.get("/app/post/" + pid)
    assert "Take off my site" in thread and 'class="card remote h-cite"' in thread
    acct.run(acct.p.flush)
    site = server.roles["/host"].serve("alice/" + target.split("/s/alice/")[1])[2].decode()
    assert 'class="card remote h-cite"' in site and "Hi there" in site and "https://m.example/@bob/9" in site
    assert "1 reply" in site

    # a plain-text source that names the post's address: a mention (as the spec suggests)
    pages["https://text.example/note.txt"] = f"I wrote about this: {target}."
    assert send("https://text.example/note.txt", target)["status"] == "accepted"
    pages["https://text.example/other.txt"] = "nothing about it"
    assert send("https://text.example/other.txt", target)["status"] == "rejected"
    got = [x for x in json.loads(respond_get(server, "/wm/alice/mentions.jf2"))["children"]
           if x["url"] == "https://text.example/note.txt"]
    assert [x["wm-property"] for x in got] == ["mention-of"]
    del pages["https://text.example/note.txt"]
    assert send("https://text.example/note.txt", target)["status"] == "deleted"

    # its sender deletes it: the webmention comes again, and the source answers 410
    del pages[src]
    assert send(src, target)["status"] == "deleted"
    assert json.loads(respond_get(server, "/wm/alice/mentions.jf2"))["children"] == []
    acct.run(acct.p.app.fediverse._cache.clear)
    _, thread = alice.get("/app/post/" + pid)  # (looked at again: it's gone from my site too)
    assert 'class="card remote' not in thread
    acct.run(acct.p.flush)
    assert "Hi there" not in server.roles["/host"].serve("alice/" + target.split("/s/alice/")[1])[2].decode()


def test_a_reply_without_its_own_author_is_the_sites_owners():
    """A personal site often marks its owner once (an h-card in its header), not on each post."""
    html = ('<header><a class="h-card" href="https://dan.example/">Dan</a></header><main>'
            f'<article class="h-entry"><a class="u-in-reply-to" href="{T}">re</a>'
            '<p class="e-content">Agreed.</p></article></main>')
    got = parse(html, "https://dan.example/1", T)
    assert got["author"] == {"type": "card", "name": "Dan", "url": "https://dan.example/"}
    assert got["wm-property"] == "in-reply-to" and "Agreed." in got["content"]["text"]
    inner = ('<header><a class="h-card" href="https://dan.example/">Dan</a></header>'
             f'<article class="h-entry"><a class="p-author h-card" href="https://eve.example/">Eve</a>'
             f'<a class="u-in-reply-to" href="{T}">re</a></article>')
    assert parse(inner, "https://dan.example/2", T)["author"]["name"] == "Eve"  # (its own, when it says)


def test_plain_text_sources():
    from coulomb.webmention import parse_text

    assert parse_text(f"see {T}.", "https://a.example/n.txt", T)["wm-property"] == "mention-of"
    assert parse_text(f"see ({T})", "https://a.example/n.txt", T) is not None
    assert parse_text("see https://alice.example/post/y.html", "https://a.example/n.txt", T) is None
    assert parse_text(f"<p>see {T}</p>", "https://a.example/n.html", T) is None  # (HTML must link to it)


def respond_get(server, path):
    from coulomb.serve import respond

    status, _, out = respond(server.roles, "GET", path)
    assert status == 200
    return out


def test_the_receiver_limits_what_one_source_can_make_it_fetch(server):
    signup(server, "alice")
    wm = server.roles["/webmention"]
    wm.enable("alice")
    fetched = []
    wm.fetch = lambda url: fetched.append(url) or (410, b"")
    for i in range(40):
        status, _ = wm.receive("alice", f"https://spam.example/{i}", BASE + "s/alice/")
    assert len(fetched) == 30 and status == 429  # (WM_SOURCE_HOUR from one source host an hour)
    assert wm.receive("nobody", "https://a.example/", BASE + "s/nobody/")[0] == 404  # (no such site here)
    assert respond_get_status(server, "/wm/nobody/mentions.jf2") == 404


def test_the_receiver_answers_at_once_and_checks_after(server, monkeypatch):
    """A webmention is queued and answered 201 with its status page; checking it (fetching the
    source) happens on the receiver's own threads, so a slow source holds none of the server's
    requests. Sent again while it waits, it's the same one; too many waiting, 503."""
    import threading

    from coulomb import webmention

    signup(server, "alice")
    wm = server.roles["/webmention"]
    wm.enable("alice")
    target = BASE + "s/alice/post/x.html"
    gate, fetched = threading.Event(), []

    def slow(url):
        fetched.append(url)
        gate.wait(5)
        return 200, f'<a href="{target}">re</a>'.encode()

    wm.fetch = slow
    wm.spawn = None  # (its own threads, as when serving)
    status, msg, sid = wm.accept("alice", "https://slow.example/1", target)
    assert (status, msg) == (201, "queued")  # (answered while the source hasn't answered)
    assert wm.accept("alice", "https://slow.example/1", target) == (201, "queued", sid)
    st = json.loads(respond_get(server, f"/wm/alice/status/{sid}"))
    assert st["status"] == "queued"
    gate.set()
    wm._pool.shutdown(wait=True)
    wm._pool = None
    assert fetched == ["https://slow.example/1"]  # (once, though sent twice)
    assert json.loads(respond_get(server, f"/wm/alice/status/{sid}"))["status"] == "accepted"
    assert respond_get_status(server, "/wm/alice/status/nothere") == 404
    from coulomb.webmention import _h
    assert sid not in (_h("https://slow.example/1", target), _h("alice", "https://slow.example/1", target))

    def broken(url):  # (a check that breaks: its page doesn't say how)
        raise RuntimeError("/srv/coulomb/secret.py: 10.0.0.7 refused")

    wm.fetch, wm.spawn = broken, lambda fn: fn()
    _, _, sid2 = wm.accept("alice", "https://slow.example/2", target)
    st = json.loads(respond_get(server, f"/wm/alice/status/{sid2}"))
    assert (st["status"], st["summary"]) == ("rejected", "couldn't check it")

    held = []
    wm.spawn = held.append  # (checks that never start: the queue fills)
    monkeypatch.setattr(webmention, "PENDING_MAX", 5)
    for i in range(5):
        assert wm.accept("alice", f"https://many.example/{i}", target)[0] == 201
    assert wm.accept("alice", "https://one-more.example/", target)[:2] == \
        (503, "too many webmentions waiting: try again later")
    wm.enable("alice", False)
    assert wm.kv.getc("wm", f"st/alice/{sid}") is None  # (turned off: its statuses go too)


def respond_get_status(server, path):
    from coulomb.serve import respond

    return respond(server.roles, "GET", path)[0]


# --- in: webmention.io's feed -----------------------------------------------------------------------

def test_reading_webmention_io(world, alice, monkeypatch):
    base = world.url("alice")
    p = alice.post("hello fediverse")
    world.publish_app(alice, "alice")
    alice.set_syndication(**syndication.webmention_io("alice.example", "SeCrEt"))
    s = alice.settings()["syndication"]
    assert s["webmention"] == "https://webmention.io/alice.example/webmention" and s["token"] == "SeCrEt"
    world.publish_app(alice, "alice")
    assert '<link rel=webmention href="https://webmention.io/alice.example/webmention">' in page(world, "index.html")
    target = base + post_path(p)
    entries = [
        {"type": "entry", "author": {"name": "Bob", "url": "https://m.example/@bob"}, "url": "https://m.example/@bob/1",
         "content": {"text": "nice", "html": "<b>nice</b>"}, "in-reply-to": target, "wm-id": 1,
         "wm-property": "in-reply-to", "wm-received": "2026-12-19T10:00:00Z", "wm-source": "https://fed.example/r/1",
         "wm-target": target, "wm-private": False},
        {"type": "entry", "author": {"name": "Carol"}, "like-of": target, "wm-id": 2, "wm-property": "like-of",
         "wm-received": "2026-12-19T11:00:00Z", "wm-source": "https://fed.example/l/2", "wm-target": target},
        {"wm-id": 3, "wm-property": "in-reply-to", "wm-private": True, "wm-source": "https://x.example/",
         "wm-target": target},  # (private: never shown here)
    ]
    asked = []

    class Fetcher:
        def get(self, url, mutable=False):
            asked.append(url)
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
            got = [e for e in entries if q.get("target") in (None, e["wm-target"])
                   and e.get("wm-received", "") > (q.get("since") or "")] if "since" in q or "target" in q else entries
            return json.dumps({"type": "feed", "children": got}).encode()

    monkeypatch.setattr(type(alice), "fetcher", property(lambda self: Fetcher()))
    assert alice.fediverse.refresh() == 2
    assert alice.fediverse.refresh() == 0 and len(asked) == 1  # (not read again so soon)
    assert all("token=SeCrEt" in u and "domain=alice.example" in u for u in asked)
    recent = alice.fediverse.recent()
    assert [(x["kind"], x["author"]["name"]) for x in recent] == [("like", "Carol"), ("reply", "Bob")]
    assert alice.fediverse.refresh(force=True) == 0  # (read since the last: nothing new)
    items = alice.fediverse.for_post(p)
    assert [x["kind"] for x in items] == ["reply", "like"] and not items[0]["shown"]
    rid = alice.fediverse.show(p, "1")
    world.publish_app(alice, "alice")
    assert "nice" in page(world, post_path(p)) and "&lt;b&gt;" not in page(world, post_path(p))
    assert alice.fediverse.for_post(p)[0]["shown"] == rid
    with pytest.raises(ValueError):
        alice.fediverse.show(p, "2")  # (a like isn't shown as a reply)
    alice.fediverse.hide(rid)
    world.publish_app(alice, "alice")
    assert "nice" not in page(world, post_path(p))
    assert object_text(p)  # (still there)


def test_settings_check_what_they_are_given():
    with pytest.raises(ValueError):
        syndication.clean({"receive": "webmention.io", "feed": "https://webmention.io/api/mentions.jf2",
                           "token": "bad token!"})
    with pytest.raises(ValueError):
        syndication.clean({"webmention": "http://wm.example/"})  # (only one's own receiver may be http)
    own = syndication.clean(syndication.own_receiver("http://localhost:8080", "alice"))
    assert own["receive"] == "own" and own["feed"] == "http://localhost:8080/wm/alice/mentions.jf2"
    assert syndication.clean({"receive": "own"}) == {}  # (no feed: nothing to read)


def test_reading_is_each_accounts_choice_and_each_reply_can_be_hidden(server):
    alice = signup(server, "alice")
    alice.post("/app/post", text="thoughts?")
    _, home = alice.get("/app/")
    pid = re.search(r'id="p-(c1o[^"]+)"', home).group(1)
    acct = server.web.accounts["alice"]
    alice.post("/app/syndication", read="1", receive="own", display="all", back="/app/settings/profile")
    assert acct.run(lambda: acct.p.app.settings()["syndication"]["display"]) == "all"
    acct.run(acct.p.flush)
    target = BASE + "s/alice/" + post_path(parse_object(pid))
    wm = server.roles["/webmention"]
    pages = {}
    wm.fetch = lambda url: (200, pages[url].encode()) if url in pages else (410, b"")
    for i, who in ((1, "bob"), (2, "bob"), (3, "carol")):
        src = f"https://fed.example/c/{i}"
        pages[src] = (REPLY.format(t=target).replace("@bob", "@" + who).replace(">Bob<", f">{who.title()}<")
                      .replace("/9", f"/{i}").replace("Hi ", f"Reply {i} "))
        assert wm.receive("alice", src, target)[0] == 202

    # "all": every reply is on my site as soon as it's read
    alice.get("/app/notifications")
    acct.run(acct.p.flush)
    site = lambda: server.roles["/host"].serve("alice/" + target.split("/s/alice/")[1])[2].decode()
    assert all(f"Reply {i} " in site() for i in (1, 2, 3))

    # hide one: off my site, out of the app, and not shown again
    items = acct.run(lambda: acct.p.fediverse_of(pid))
    one = next(x for x in items if "Reply 1" in x["text"])
    alice.post("/app/fedi-hide-item", item=one["id"], id=pid, back="/app/post/" + pid)
    acct.run(acct.p.flush)
    assert "Reply 1 " not in site() and "Reply 2 " in site()
    _, thread = alice.get("/app/post/" + pid)
    assert "Hidden: " in thread and "Unhide" in thread
    acct.run(acct.p.app.fediverse._cache.clear)
    alice.get("/app/post/" + pid)  # (read again: still hidden)
    acct.run(acct.p.flush)
    assert "Reply 1 " not in site()
    assert "Reply 1" not in alice.get("/app/elsewhere")[1].split("<h2>Hidden")[0]

    # everything from one author
    two = next(x for x in acct.run(lambda: acct.p.fediverse_of(pid)) if "Reply 2" in x["text"])
    alice.post("/app/fedi-hide-item", item=two["id"], id=pid, author="1", back="/app/post/" + pid)
    acct.run(acct.p.flush)
    assert "Reply 2 " not in site() and "Reply 3 " in site()
    hidden = acct.run(acct.p.fediverse_hidden)
    assert {"key": "https://m.example/@bob", "who": True, "public": True} in hidden
    marks = acct.run(acct.p.app.hidden_marks)  # (presentation records of alice's: "hidden")
    assert marks["https://m.example/@bob"] == {"value": "all", "public": True}

    # unhide: back on my site when it's next read
    alice.post("/app/fedi-unhide", key=one["source"], back="/app/elsewhere")
    acct.run(acct.p.app.fediverse._cache.clear)
    alice.get("/app/post/" + pid)
    acct.run(acct.p.flush)
    assert "Reply 1 " not in site()  # (bob is still hidden as a whole)
    alice.post("/app/fedi-unhide", key="https://m.example/@bob", back="/app/elsewhere")
    acct.run(acct.p.app.fediverse._cache.clear)
    alice.get("/app/post/" + pid)
    acct.run(acct.p.flush)
    assert "Reply 1 " in site() and "Reply 2 " in site()

    # stop reading: off my site, and the server's receiver stops taking them for this site
    alice.post("/app/syndication", back="/app/settings/profile")
    acct.run(acct.p.flush)
    assert "Reply 3 " not in site()
    assert respond_get_status(server, "/wm/alice/mentions.jf2") == 404
    assert wm.receive("alice", "https://fed.example/c/1", target)[0] == 404


# --- hiding a coulomb account's reply to my post --------------------------------------------------

def test_hiding_someones_reply_to_my_post(world, alice):
    bob = App(world.identity("bob"), world.fetcher)
    bob.set_profile("Bob")
    p = alice.post("my post")
    world.publish_app(alice, "alice")
    bob.follow(alice.me, world.url("alice"))
    bob.sync()
    r = bob.post("rude reply", reply_to=p)
    under = bob.post("and more", reply_to=r)
    ok = bob.post("kind reply", reply_to=p)
    world.publish_app(bob, "bob")
    alice.follow(bob.me, world.url("bob"))
    alice.sync()
    world.publish_app(alice, "alice")
    assert "rude reply" in page(world, post_path(p)) and "3 replies" in page(world, post_path(p))
    assert {x.entity.id for x in alice.notifications()} >= {r, ok}

    with pytest.raises(ValueError):
        alice.hide_reply(under)  # (a reply to bob's post: not mine to hide)
    mine = alice.post("me too", reply_to=p)
    with pytest.raises(ValueError):
        alice.hide_reply(mine)  # (my own: delete it instead)
    alice.hide_reply(r)
    world.publish_app(alice, "alice")
    got = page(world, post_path(p))
    assert "rude reply" not in got and "and more" not in got and "kind reply" in got
    assert "2 replies" in got and "3 replies" not in got  # (kind reply and mine: the hidden branch isn't counted)
    assert r not in {x.entity.id for x in alice.notifications()}
    v = alice.view(["post", object_text(p)])
    assert [c["text"] for c in v["hidden"]] == ["rude reply"]
    assert "rude reply" not in json.dumps(v["tree"]) and r not in [x.id for x in alice.thread(p)[2]]
    assert bob.store.entity(r).live  # (it's still bob's)

    from microblog.schema import PRESENTATION

    (pres,) = [e for e in alice._mine("links", links_prefix("style", r), PRESENTATION)]
    assert pres.record["hints"] == {"hidden": True}  # (a presentation record about it, public like any)

    alice.hide_reply(r, on=False)
    world.publish_app(alice, "alice")
    assert "rude reply" in page(world, post_path(p)) and "and more" in page(world, post_path(p))
    assert not alice._mine("links", links_prefix("style", r), PRESENTATION)

    # in my app only: the site keeps it, my app leaves it out
    alice.hide_reply(r, public=False)
    world.publish_app(alice, "alice")
    assert "rude reply" in page(world, post_path(p))
    v = alice.view(["post", object_text(p)])
    assert "rude reply" not in json.dumps(v["tree"]) and v["hidden"][0]["public"] is False
    assert r not in {x.entity.id for x in alice.notifications()}
    alice.hide_reply(r, on=False)
    assert alice.hidden_marks() == {}


def test_hiding_a_reply_in_the_web_app(server):
    from tests.test_hosted import follow_by_name

    alice, bob = signup(server, "alice"), signup(server, "bob")
    alice.post("/app/post", text="alice's post")
    pid = re.search(r'id="p-(c1o[^"]+)"', alice.get("/app/")[1]).group(1)
    follow_by_name(bob, "alice")
    server.web.sync_all(wait=True)
    bob.post("/app/post", text="bob's reply", reply_to=pid, back="/app/post/" + pid)
    follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    _, thread = alice.get("/app/post/" + pid)
    rid = next(m for m in re.findall(r'id="p-(c1o[^"]+)"', thread) if m != pid)
    assert "action=/app/hide-reply" in thread
    alice.post("/app/hide-reply", id=rid, back="/app/post/" + pid)
    _, thread = alice.get("/app/post/" + pid)
    assert "Hidden by you" in thread and f'id="p-{rid}"' not in thread and "Unhide" in thread
    alice.post("/app/hide-reply", id=rid, on="0", back="/app/post/" + pid)
    _, thread = alice.get("/app/post/" + pid)
    assert f'id="p-{rid}"' in thread and "Hidden by you" not in thread
    _, own = bob.get("/app/post/" + pid)
    assert "action=/app/hide-reply" not in own  # (bob's own reply, on alice's post: not his to hide)
