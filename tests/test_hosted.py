"""The browser front end on coulomb-serve (coulomb_app/hosted.py): sign up
(by invite, or open), sign in (remembered across a restart), post with
images, reply, repost, like, quote, follow, message, sync in the
background, and add an app as a second device, all through HTTP requests,
with each account a real identity on the content host."""

import base64
import html
import json
import os
import re
import urllib.parse
from datetime import UTC

import pytest

from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV
from coulomb.serve import invite_for, make_roles, respond
from coulomb.services import now_ms
from coulomb_app.controller import Client
from coulomb_app.hosted import LoopFetcher, Web

BASE = "http://localhost:8080/"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==")


class Browser:
    def __init__(self, server):
        self.server, self.cookie, self.csrf, self.last = server, "", "", ""

    def go(self, method, path, form=None, files=None, headers=None):
        fields = {**({"csrf": self.csrf} if self.csrf else {}), **(form or {})}
        headers = {"cookie": self.cookie, **(headers or {})}
        if files is not None:
            bound = "xXbOuNdXx"
            parts = [f'--{bound}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                     for k, v in fields.items()]
            parts += [f'--{bound}\r\nContent-Disposition: form-data; name="{(f[2:] or ["images"])[0]}"; '
                      f'filename="{f[0]}"\r\nContent-Type: image/png\r\n\r\n'.encode() + f[1] + b"\r\n"
                      for f in files]  # ((name, data) for images, or (name, data, field))
            body = b"".join(parts) + f"--{bound}--\r\n".encode()
            headers["content-type"] = f"multipart/form-data; boundary={bound}"
        else:
            body = urllib.parse.urlencode(fields).encode()
            headers["content-type"] = "application/x-www-form-urlencoded"
        status, h, out = respond(self.server.roles, method, path, body if method == "POST" else b"", headers,
                                 self.server.web)
        if "Set-Cookie" in h:
            self.cookie = h["Set-Cookie"].split(";")[0]
        if status == 303:
            return self.go("GET", h["Location"].split("#")[0])  # (a browser keeps the #fragment to itself)
        if not h.get("Content-Type", "").startswith("text/html"):
            return status, out
        text = out.decode()
        m = re.search(r"name=csrf value='([^']+)'", text)
        self.csrf = m.group(1) if m else self.csrf
        self.last = text
        return status, text

    def get(self, path):
        return self.go("GET", path)

    def post(self, path, files=None, **form):
        return self.go("POST", path, form, files)


class Server:
    def __init__(self, tmp, open_signup=True, remember_days=30, public=BASE, apps=("social", "chat"),
                 browser_device=False, open=True, public_pages=False, noindex=False, web_extra=None, **host):
        fetcher = LoopFetcher({}, public)
        self.tmp, self.remember, self.public, self.apps = tmp, remember_days, public, apps
        self.public_pages, self.noindex, self.web_extra = public_pages, noindex, web_extra or {}
        self.browser_device = browser_device
        self.roles = make_roles(SigningKey.generate(), MemoryKV(now_ms), fetcher, open=open, public_url=public,
                                open_signup=open_signup, **host)
        fetcher.roles = self.roles
        self.web = self._web()

    def _web(self):
        return Web(self.roles, self.public, self.tmp / "web", self.remember, background=False, apps=self.apps,
                   browser_device=self.browser_device, public_pages=self.public_pages, noindex=self.noindex,
                   **self.web_extra)

    def restart(self):
        """The web front end starts over (sessions in memory are gone)."""
        self.web.stop()
        self.web = self._web()


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.web.stop()


def first_id(page):
    return re.search(r'<article class="card[^"]*" id="p-([^"]+)"', page).group(1)


def card_of(page, cid):
    """The HTML of one card on a page."""
    return re.search(rf'<article class="card[^"]*" id="p-{re.escape(cid)}">.*?</article>', page, re.DOTALL).group(0)


def follow_by_name(b, name):
    _, page = b.get("/app/people?q=" + name)
    row = next(c for c in re.findall(r"<li class=person-card>.*?</li>", page) if f"@{name}<" in c)
    ident = re.search(r"name=identity value='([^']+)'", row).group(1)
    loc = re.search(r"name=location value='([^']+)'", row)
    b.post("/app/follow", identity=ident, location=loc.group(1) if loc else BASE + f"s/{name}/", back="/app/people")
    return ident


def test_sign_up_post_follow_message(server):
    alice, bob = Browser(server), Browser(server)
    status, page = alice.get("/")
    assert status == 200 and "Sign up" in page
    _, page = alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    words = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)  # (the recovery key, shown once)
    from coulomb_app.profile import parse_recovery_key

    assert parse_recovery_key(words) and words not in alice.get("/app/recovery")[1]  # (then never again)
    _, page = alice.get("/app/")
    assert "Your site" not in page
    me = re.search(r"href='/app/people/(c1i[^']+)'", page).group(1)
    _, page = alice.get("/app/people/" + me)  # (their profile: the ID and where it's published)
    assert f"<code>{me}</code>" in page and f"href='{BASE}s/alice/'" in page
    alice.post("/app/post", text="hello <b>world</b>\nsecond line")
    _, page = alice.get("/app/")
    assert "hello &lt;b&gt;world&lt;/b&gt;<br>second line" in page  # escaped
    assert b"hello" in respond(server.roles, "GET", "/s/alice/")[2]  # published on the host

    bob.post("/app/signup", name="bob", password="battery staple")
    ident = follow_by_name(bob, "alice")
    assert f"href='{BASE}s/alice/'" in bob.get("/app/people/" + ident)[1]  # (followed: where they publish)
    server.web.sync_all(wait=True)  # (the background sync, run now)
    _, page = bob.get("/app/")
    assert "hello &lt;b&gt;world" in page

    bob.post("/app/send", identity=ident, text="hi alice", back="/app/messages")
    alice_acct = server.web.accounts["alice"]
    alice_acct.pool.submit(lambda: None).result()  # (the nudge bob's message gave alice's account)
    _, page = alice.get("/app/")
    assert "Chat</span> <b class=dot>1</b>" in page  # unread, in the menu
    _, page = alice.get("/app/messages")
    assert "hi alice" in page and "<span class=chat-name>@bob" in page  # (named by the site, though alice doesn't follow bob)
    bob_ident = re.search(r"/app/messages/([^']+)'", page).group(1)
    _, page = alice.get("/app/messages/" + bob_ident)
    assert "hi alice" in page and "Send" in page and "Follow bob" in page
    assert "<b class=dot>" not in alice.get("/app/")[1]  # read now


def test_a_profile_picture_shows_everywhere(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.get("/app/settings/profile")
    assert "Remove the picture" not in page and "name=picture" in page
    _, page = alice.post("/app/profile", name="Alice A.", bio="sails", files=[("me.png", PNG, "picture")],
                         back="/app/settings/profile")
    assert "Remove the picture" in page and "sails</textarea>" in page
    pic = re.search(r"<a class=me[^>]*><img class=avatar src='(/app/media/[^']+)'", page).group(1)  # (the header)
    assert alice.get(pic) == (200, PNG) and "<b>Alice A.</b>" in page
    _, page = alice.post("/app/profile", name="Alice A.", bio="sails", remove="1", back="/app/settings/profile")
    assert "Remove the picture" not in page and "<svg class=avatar" in page.split("</header>")[0]
    alice.post("/app/profile", name="Alice A.", bio="sails", files=[("me.png", PNG, "picture")],
               back="/app/settings/profile")
    assert "Edit profile" in alice.get(re.search(r"<a class=me href='([^']+)'", page).group(1))[1]

    bob.post("/app/signup", name="bob", password="battery staple")
    ident = follow_by_name(bob, "alice")
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=ident, text="hi alice", back="/app/messages")
    _, page = bob.get("/app/messages")
    row = re.search(r"<a class='chat-row[^>]*>.*?</a>", page, re.DOTALL).group(0)
    src = re.search(r"<span class=pic><img class=avatar src='(/app/media/[^']+)'", row).group(1)
    assert "Alice A." in row and bob.get(src) == (200, PNG)  # (fetched from her site, the first time)
    _, page = bob.get("/app/messages/" + ident)
    assert re.search(r"<div class=chat-head>.*?<img class=avatar src='/app/media/", page, re.DOTALL)


def test_reply_tree_reactions_repost_quote_and_images(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.post("/app/post", text="with a picture", alt="a red dot", files=[("dot.png", PNG)])
    m = re.search(r'<img class="embed u-photo" src="(/app/media/[^"]+)" alt="a red dot"', page)
    assert m
    status, data = alice.get(m.group(1))
    assert status == 200 and data.startswith(b"\x89PNG")
    _, page = alice.post("/app/post", text="not a picture", files=[("x.png", b"hello")])
    assert "only PNG, JPEG" in page
    post_id = first_id(page)

    bob.post("/app/signup", name="bob", password="battery staple")
    follow_by_name(bob, "alice")
    bob.post("/app/refresh")
    _, page = bob.get("/app/")
    assert "with a picture" in page
    status, data = bob.get(re.search(r'<img class="embed u-photo" src="(/app/media/[^"]+)"', page).group(1))
    assert status == 200 and data == PNG  # alice's image, fetched from her site when shown

    # reactions: any emoji, several per account, counted per account; a like is a ❤️
    bob.post("/app/react", id=post_id, key="👍", on="1", back="/app/")
    bob.post("/app/react", id=post_id, custom=" 🦀 ", on="1", back="/app/")
    bob.post("/app/react", id=post_id, key="👍", on="1", back="/app/")  # (twice is still one)
    acct = server.web.accounts["bob"]
    acct.run(lambda: acct.p.like(post_id))  # (an app's like)
    card = card_of(bob.get("/app/")[1], post_id)
    for k in ("👍", "🦀", "❤️"):
        assert f"<button class='chip mine' title='Take back your {k}'>{k} 1</button>" in card
    assert "class=add-react" in card and "name=custom" in card
    bob.post("/app/react", id=post_id, key="❤️", on="", back="/app/")  # taking ❤️ back takes the like back
    card = card_of(bob.get("/app/")[1], post_id)
    assert "❤️" not in card.split("class=palette")[0] and "🦀 1" in card
    assert acct.run(lambda: acct.p.view(["post", post_id])["focus"]["liked"]) is False

    bob.post("/app/repost", id=post_id, back="/app/")
    _, page = bob.post("/app/post", text="first reply", reply_to=post_id, back="/app/post/" + post_id)
    reply = first_id(page.split("class=tree>")[1])
    # a reply to the reply, from the reply box under it: it nests under it
    _, page = bob.post("/app/post", text="reply to the reply", reply_to=reply,
                       back=f"/app/post/{post_id}#p-{reply}")
    tree = page.split("class=tree>")[1]
    assert "2 replies</h2>" in page  # (the whole thread)
    assert tree.index("first reply") < tree.index("<div class=replies>") < tree.index("reply to the reply")
    assert "class=reply-box" in card_of(page, reply) and "replying to" not in card_of(page, reply)
    box = card_of(page, reply).split("class=reply-box")[1]
    assert "enctype=multipart/form-data" in box and "name=images" in box  # (a reply takes images too)
    _, page = bob.post("/app/post", reply_to=reply, alt="a dot in reply", files=[("dot.png", PNG)],
                       back=f"/app/post/{post_id}#p-{reply}")
    assert 'alt="a dot in reply"' in page.split("class=tree>")[1]
    _, page = bob.get("/app/quote/" + post_id)
    assert "with a picture" in page and "name=quote" in page
    _, page = bob.post("/app/post", text="look at this", quote=post_id)
    assert "look at this" in page and "class=quote" in page
    assert "bob reposted" in page and "Reposted 1" in page

    # alice sees the tree once bob's site is fetched (she follows him back), and so does her site
    follow_by_name(alice, "bob")
    alice.post("/app/refresh")
    _, page = alice.get("/app/post/" + post_id)
    assert "first reply" in page and "reply to the reply" in page and "👍 1" in page
    site = respond(server.roles, "GET", f"/s/alice/post/{post_id}.html")[2].decode()
    tree = site.split("class=tree>")[1]
    assert tree.index("first reply") < tree.index("<div class=replies>") < tree.index("reply to the reply")
    assert "<span class=chip>👍 1</span>" in site and "<details class=branch open>" in site
    # the same cards: the site's and the web front end's differ only in links and buttons
    web_card, site_card = card_of(page, reply), card_of(site, reply)
    assert re.search(r"<div class=\"text e-content\">.*?</div>", web_card).group(0) == \
        re.search(r"<div class=\"text e-content\">.*?</div>", site_card).group(0)
    status, css = alice.get("/app/style.css")
    site_css = respond(server.roles, "GET", "/s/alice/style.css")[2].decode()
    assert status == 200 and css.decode().startswith(site_css.split("span.avatar.me{background-image")[0])


def test_the_whole_emoji_set_and_words(server):
    a = Browser(server)
    a.post("/app/signup", name="fay", password="12345678")
    _, page = a.post("/app/post", text="lunch: Thursday or Friday?")
    pid = first_id(page)
    more = re.search(r"<a class=more-emoji href='([^']+)'>All emoji…</a>", card_of(page, pid)).group(1)
    _, page = a.get(html.unescape(more))
    assert "lunch: Thursday" in page and "Smileys &amp; Emotion</h3>" in page and "title='grinning face'>😀" in page
    assert page.count("<a href='/app/emoji/") >= 9 + 6  # (groups and skin tones)
    here = f"/app/emoji/{pid}"
    _, page = a.get(here + "?q=rocket&back=/app/")
    assert "Results for “rocket”" in page and ">🚀</button>" in page and ">😀</button>" not in page
    _, page = a.get(here + "?g=people&tone=3&back=/app/")
    assert ">👍🏽</button>" in page and ">👍</button>" not in page and ">🧠</button>" in page  # (no tone for some)
    assert "No emoji by that name" in a.get(here + "?q=zzzz")[1]
    _, page = a.post("/app/react", id=pid, key="🚀", on="1", back=f"/app/#p-{pid}")
    assert "🚀 1</button>" in card_of(page, pid)
    _, page = a.get(here + "?back=/app/")
    assert "Recently used" in page.split("Smileys &amp; Emotion</h3>")[0]
    quick = re.search(r"class=palette><form[^>]*>(.*?)</form>", card_of(a.get("/app/")[1], pid)).group(1)
    assert quick.index("🚀") < quick.index("👍")  # (recently used first in the quick row)
    # the text bar: emoji.js shows matching emoji as you type (needing the list, and the policy to allow it);
    # Enter submits with React, which comes before the candidates
    status, js = a.get("/app/emoji.js")
    assert status == 200 and b"data-emoji-search" in js
    status, raw = a.get("/app/emoji.json")
    listed = json.loads(raw)
    assert status == 200 and listed[0] == ["😀", "grinning face", 0] and ["👍", "thumbs up", 1] in listed
    headers = respond(server.roles, "GET", "/app/", b"", {"cookie": a.cookie}, server.web)[1]
    assert "script-src 'self'" in headers["Content-Security-Policy"]
    for page_ in (a.get("/app/")[1], a.get(here)[1]):
        bar = re.search(r"<form method=post action=/app/react class='?custom.*?</form>", page_, re.DOTALL).group(0)
        assert "data-emoji-search" in bar
        assert bar.index("<button>React</button>") < re.search(r"class='?candidates", bar).start()
    # a few words instead
    _, page = a.post("/app/react", id=pid, custom="  Thursday ", on="1", back="/app/")
    assert "Thursday 1</button>" in card_of(page, pid)
    _, page = a.post("/app/react", id=pid, custom="far too long for a reaction", on="1", back="/app/")
    assert "at most 16 characters" in page
    assert "maxlength=16" in card_of(page, pid)
    assert a.get(here + "?back=https://evil.example/")[1].count("value='/app/'") >= 1  # (back stays here)


def test_sign_in_out_remembered_and_forms(server):
    a = Browser(server)
    a.post("/app/signup", name="carol", password="12345678")
    a.post("/app/post", text="before")
    server.restart()
    _, page = a.get("/app/")
    assert "before" in page and "Sign out" in page  # remembered across the restart
    files = list((server.tmp / "web" / "_sessions").glob("*.json"))
    assert len(files) == 1 and b"12345678" not in files[0].read_bytes()
    a.post("/app/logout")
    assert not list((server.tmp / "web" / "_sessions").glob("*.json"))
    assert "Sign in" in a.get("/app/")[1]
    _, page = a.post("/app/login", name="carol", password="wrong password")
    assert "wrong password" in page
    _, page = a.post("/app/login", name="carol", password="12345678")
    assert "before" in page
    # a session file is no use without the cookie's token
    stolen = Browser(server)
    stolen.cookie = "coulomb_session=" + "x" * 43
    assert "Sign in" in stolen.get("/app/")[1]
    # a form from elsewhere (no or a wrong CSRF token) does nothing
    a.csrf = "forged"
    assert a.post("/app/post", text="forged")[0] == 403
    # a taken name, a short password; "back" stays on this site
    b = Browser(server)
    assert "taken" in b.post("/app/signup", name="carol", password="12345678")[1]
    assert "at least 8" in b.post("/app/signup", name="dave", password="short")[1]
    from coulomb_app.hosted import _back

    assert _back({"back": "https://evil.example/"}) == "/app/" and _back({"back": "//evil"}) == "/app/"


def test_not_remembered(tmp_path):
    srv = Server(tmp_path, remember_days=0)
    a = Browser(srv)
    a.post("/app/signup", name="dan", password="12345678")
    srv.restart()
    assert "Sign in" in a.get("/app/")[1]
    assert "Sign out" in a.post("/app/login", name="dan", password="12345678")[1]
    srv.web.stop()


def test_add_an_app_as_a_second_device(server):
    a = Browser(server)
    a.post("/app/signup", name="erin", password="12345678")
    _, page = a.post("/app/devices/code", back="/app/settings/devices")
    assert "data:image/png;base64," in page and "<noscript><meta http-equiv=refresh" in page  # (the script: events)
    assert "data-wait=device" in page
    server.web.events_wait = 0.05
    assert json.loads(a.get("/app/events?c=devices")[1])["devices"] == 0
    code = re.search(r"<textarea readonly rows=4>([^<]+)</textarea>", page).group(1)

    phone = Client(server.tmp / "phone", server.web.fetcher, master=None)
    phone.service_net = server.web.net
    got = phone.join_with_code(code, "phone", passphrase="phone pass")
    assert got["sent"]
    _, page = a.get("/app/settings/devices")
    assert got["words"] in page and "They match" in page
    pair_id = re.search(r"name=pair_id value='([^']+)'", page).group(1)
    req = re.search(r"name=request value='([^']+)'", page).group(1)
    _, page = a.post("/app/devices/approve", pair_id=pair_id, request=req, back="/app/settings/devices")
    assert "Added phone" in page
    pid = got["id"]
    assert phone.profile(pid).check_grant() is True  # (what the app's waiting screen does)
    assert phone.profile(pid).state() == "ready"
    phone.profile(pid).post("from the phone")
    phone.profile(pid).flush()
    assert "phone" in a.get("/app/settings/devices")[1]
    phone.profile(pid).close()


def test_invite_needed_without_open_signup(tmp_path):
    srv = Server(tmp_path, open_signup=False)
    b = Browser(srv)
    assert "needs an invite" in b.post("/app/signup", name="erin", password="12345678")[1]
    assert "action=/app/signup" not in b.get("/")[1]  # (signing up takes an invite link)
    link = invite_for(srv.roles, BASE, "erin")
    path = "/" + link[len(BASE):].split("#")[0]
    _, page = b.get(path)
    assert "value='erin' pattern" in page and "readonly" not in page and "name=code" in page  # (suggested)
    code = re.search(r"name=code value='([^']+)'", page).group(1)
    b.post("/app/signup", code=code, name="erin-b", password="12345678")  # (another name of theirs)
    assert BASE + "s/erin-b/" in b.get("/app/people/" + re.search(r"href='/app/people/(c1i[^']+)'", b.get("/app/")[1]).group(1))[1]
    b2 = Browser(srv)
    assert "used or has expired" in b2.get(path)[1]
    assert "used or has expired" in b2.post("/app/signup", code=code, name="x", password="12345678")[1]
    open_link = invite_for(srv.roles, BASE, None)  # (any free name: the visitor picks)
    _, page = b2.get("/" + open_link[len(BASE):].split("#")[0])
    assert "readonly" not in page and "name=code" in page
    srv.web.stop()


def test_change_password(server):
    a, other = Browser(server), Browser(server)
    a.post("/app/signup", name="erin", password="12345678")
    other.post("/app/login", name="erin", password="12345678")  # (signed in elsewhere too)
    _, page = a.get("/app/settings/sign-in")
    assert "Change password" in page
    _, page = a.post("/app/password", old="wrong one", new="abcdefgh", back="/app/settings/sign-in")
    assert "isn&#x27;t right" in page or "isn't right" in page
    _, page = a.post("/app/password", old="12345678", new="abcdefgh", back="/app/settings/sign-in")
    assert "Password changed." in page
    assert "Sign out" in a.get("/app/")[1]  # (this sign-in carries on)
    assert "Sign in" in other.get("/app/")[1]  # (the other one ended)
    server.restart()
    assert "Sign out" in a.get("/app/")[1]  # (remembered, still)
    b = Browser(server)
    assert "wrong password" in b.post("/app/login", name="erin", password="12345678")[1]
    assert "Sign out" in b.post("/app/login", name="erin", password="abcdefgh")[1]


def kdf_of(b, name):
    status, out = b.post("/app/kdf", name=name)
    assert status == 200
    return json.loads(out)


def test_the_password_stays_in_the_browser(server):
    """What kdf.js sends: keys derived from the password, never the password."""
    from coulomb_app.secrets import new_web_kdf, web_keys

    a = Browser(server)
    kdf = new_web_kdf()
    a.post("/app/signup", name="hal", kdf=json.dumps(kdf), key=web_keys("12345678", kdf)[0].hex())
    assert "Sign out" in a.last
    disk = (server.tmp / "web" / "hal" / "master.web").read_text()
    assert json.loads(disk)["kdf"]["salt"] == kdf["salt"]

    b = Browser(server)
    got = kdf_of(b, "hal")
    assert got == json.loads(disk)["kdf"]
    assert "wrong password" in b.post("/app/login", name="hal", key=web_keys("nope nope", got)[0].hex())[1]
    assert "wrong password" in b.post("/app/login", name="hal", key="zz")[1]
    assert "Sign out" in b.post("/app/login", name="hal", key=web_keys("12345678", got)[0].hex())[1]
    assert "Sign out" in Browser(server).post("/app/login", name="hal", password="12345678")[1]  # (no JS)

    # no such account: params all the same, and the same each time
    nobody = kdf_of(b, "nobody")
    assert nobody.keys() == got.keys() and nobody == kdf_of(Browser(server), "nobody") and nobody != got

    # a new password, from the browser
    new = new_web_kdf()
    _, page = b.post("/app/password", old_key=web_keys("12345678", got)[0].hex(), kdf=json.dumps(new),
                     new_key=web_keys("abcdefgh", new)[0].hex(), back="/app/settings/sign-in")
    assert "Password changed." in page and f"&quot;{new['salt']}&quot;" in page  # (the form's current params)
    assert "Sign out" in Browser(server).post("/app/login", name="hal", password="abcdefgh")[1]
    _, page = b.post("/app/signup", name="ivy", kdf=json.dumps({**new, "n": 2}), key="00" * 32)
    assert "Something went wrong" in page  # (weaker params aren't taken)


def test_an_account_from_before_converts_at_sign_in(server):
    from coulomb_app.secrets import PassphraseMaster

    a = Browser(server)
    a.post("/app/signup", name="jo", password="12345678")
    a.post("/app/logout")
    base = server.tmp / "web" / "jo"
    key = server.web._unwrap("jo", {"password": "12345678"})
    PassphraseMaster(base, "12345678").rewrap(key)  # (as accounts were wrapped before)
    (base / "master.web").unlink()
    server.restart()
    assert kdf_of(a, "jo") == {"kdf": "password"}
    assert "Sign out" in a.post("/app/login", name="jo", password="12345678")[1]
    assert (base / "master.web").exists() and not (base / "master.wrapped").exists()
    assert kdf_of(a, "jo")["kdf"] == "scrypt"


def test_kdf_js_derives_what_the_server_does(tmp_path):
    import shutil
    import subprocess
    from pathlib import Path

    from coulomb_app.secrets import new_web_kdf, web_keys

    node = shutil.which("node")
    if node is None:
        pytest.skip("no node")
    js = Path(__file__).parent.parent / "coulomb_app" / "kdf.js"
    run = tmp_path / "run.mjs"
    run.write_text("""import {readFileSync} from "fs";
globalThis.window = globalThis; globalThis.document = {addEventListener() {}};
(0, eval)(readFileSync(process.argv[2], "utf8"));
const k = await window.coulombWebKeys(process.argv[4], JSON.parse(process.argv[3]));
const hex = (u) => [...u].map((v) => v.toString(16).padStart(2, "0")).join("");
console.log(hex(k.server), hex(k.browser));
""")
    kdf = new_web_kdf()
    out = subprocess.run([node, str(run), str(js), json.dumps(kdf), "pässwörd ☃"], capture_output=True, text=True,
                         check=True).stdout.split()
    assert out == [k.hex() for k in web_keys("pässwörd ☃", kdf)]


def test_settings_by_what_they_are_about(server):
    a = Browser(server)
    a.post("/app/signup", name="hal", password="12345678")
    _, page = a.get("/app/settings")
    assert "class=on>Profile</a>" in page and "name=bio" in page and "Aggregators" not in page
    for tab, has, hasnt in (("devices", "Add a device", "name=bio"), ("labels", "Labelers", "Add a device"),
                            ("sign-in", "Change password", "Labelers"), ("sharing", "Aggregators", "name=bio"),
                            ("sign-in", "Check your recovery key", "Add a device")):
        page = a.get("/app/settings/" + tab)[1]
        assert has in page and hasnt not in page, tab
    assert "Add a device" in a.get("/app/devices")[1]  # (the old addresses lead there)
    assert "Labelers" not in a.get("/app/people")[1]
    page = a.get("/app/settings/chat")[1]  # (a part's own tab)
    assert "class=on>Chat</a>" in page and "Rooms in the chat list" in page and "Search on this device" in page
    assert "<span>Apps</span>" in page and page.count("<section class=card-set>") >= 3  # (grouped; a card each)
    page = a.get("/app/settings/sign-in")[1]  # (password managers fill sign-ins only, not keys and codes)
    assert re.search(r"<input name=key [^>]*data-1p-ignore", page)
    assert not re.search(r"<input name=old [^>]*data-1p-ignore", page)
    page = a.get("/app/messages")[1]
    assert "href=/app/settings/chat" in page and "rooms-in-list" not in page  # (a gear, not the forms)


def test_consent_to_aggregators(server):
    a = Browser(server)
    a.post("/app/signup", name="gil", password="12345678")
    _, page = a.get("/app/settings/sharing")
    assert "<option value='' selected>Off</option>" in page
    a.post("/app/aggregate", level="serve", back="/app/settings/sharing")
    assert "<option value='serve' selected>" in a.get("/app/settings/sharing")[1]
    acct = server.web.accounts["gil"]
    assert acct.run(lambda: acct.p.repo.authority.aggregate) == "serve"
    a.post("/app/aggregate", level="", back="/app/settings/devices")
    assert acct.run(lambda: acct.p.repo.authority.aggregate) is None


def test_replies_from_others_through_the_servers_aggregator(tmp_path):
    from coulomb.aggregate import Aggregator, TrustedSet
    from coulomb.ids import parse_identity
    from coulomb.serve import ROLES

    agg = Aggregator(TrustedSet(), None)
    s = Server(tmp_path, roles=(*ROLES, "heads", "query"), agg=agg)
    agg.fetcher = s.web.fetcher
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="12345678")
        bob.post("/app/signup", name="bob", password="12345678")
        alice.post("/app/post", text="anyone there?")
        _, page = alice.get("/app/")
        pid = first_id(page)
        bob.post("/app/aggregate", level="index", back="/app/settings/devices")
        bob.post("/app/post", text="I am, though you don't follow me", reply_to=pid)
        b = s.web.accounts["bob"]
        agg.trusted.explicit = [(parse_identity(b.identity), [b.site])]
        agg.run(agg.refresh_members, True)
        agg.check_all()
        _, page = alice.get("/app/post/" + pid)
        assert "From others" in page and "you don&#x27;t follow me" in page.replace("&#39;", "&#x27;")
    finally:
        s.web.stop()
        agg.close()


def test_gallery_comments_from_others_through_the_servers_aggregator(tmp_path):
    from coulomb.aggregate import Aggregator, TrustedSet
    from coulomb.ids import parse_identity
    from coulomb.serve import ROLES

    agg = Aggregator(TrustedSet(), None)
    s = Server(tmp_path, roles=(*ROLES, "heads", "query"), agg=agg, apps=("social", "chat", "gallery"))
    agg.fetcher = s.web.fetcher
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="12345678")
        bob.post("/app/signup", name="bob", display="Bob B", password="12345678")
        _, page = alice.post("/app/gallery/post", text="a dot", alt="the dot", files=[("dot.png", PNG)])
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        here = "/app/gallery/p/" + pid
        bob.post("/app/aggregate", level="index", back="/app/settings/devices")
        bob.post("/app/gallery/comment", on=pid, text="a fine dot, from a stranger", back="/app/gallery")
        bob.post("/app/gallery/react", id=pid, on="1", key="🔥", back="/app/gallery")
        b = s.web.accounts["bob"]
        agg.trusted.explicit = [(parse_identity(b.identity), [b.site])]
        agg.run(agg.refresh_members, True)
        agg.check_all()
        a = s.web.accounts["alice"]
        a.run(lambda: a.p.gallery._more.clear())  # (what the aggregator said a moment ago: none yet)
        _, page = alice.get(here)
        assert "a fine dot, from a stranger" in page and "Bob B" in page and "🔥 1" in page
        cid = a.run(lambda: a.p.photo(pid)["thread"][0]["id"])
        _, page = alice.post("/app/gallery/comment", on=pid, text="thank you", reply_to=cid, back=here)
        assert "thank you" in page  # (an answer to someone not followed)
    finally:
        s.web.stop()
        agg.close()


def test_everyone_through_the_servers_query_service(tmp_path):
    """With a query service of its own, Everyone and people not followed
    come from it: only those who consented, nothing copied whole."""
    from coulomb.aggregate import Aggregator, TrustedSet
    from coulomb.search import SearchIndex
    from coulomb.serve import ROLES

    agg = Aggregator(TrustedSet(), None, search=SearchIndex())
    s = Server(tmp_path, roles=(*ROLES, "heads", "query", "cache"), agg=agg)
    agg.fetcher = s.web.fetcher
    host = s.roles["/host"]
    agg.trusted.local = lambda: [(x["iid"], [host.site_url(x["name"])]) for x in host.sites() if x["published"]]
    try:
        alice, bob, carol = Browser(s), Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="12345678")
        bob.post("/app/signup", name="bob", display="Bob B", password="12345678")
        carol.post("/app/signup", name="carol", password="12345678")
        bob.post("/app/aggregate", level="serve", back="/app/settings/devices")
        bob.post("/app/post", text="bob, aggregated", files=[("x.png", PNG)])
        carol.post("/app/post", text="carol, not aggregated")
        agg.run(agg.refresh_members, True)
        agg.check_all()
        social = next(p for p in s.web.parts if p.name == "social")
        assert social.directory is None  # (nobody's site read whole)
        _, page = alice.get("/app/everyone")
        assert "bob, aggregated" in page and "carol, not aggregated" not in page and "Bob B" in page
        img = re.search(r'src="(/app/media/[^"]+)"', card_of(page, first_id(page))).group(1)
        st, _ = alice.get(img)
        assert st == 200
        b = s.web.accounts["bob"]
        _, page = alice.get("/app/people/" + urllib.parse.quote(b.identity))
        assert "bob, aggregated" in page and "Bob B" in page
        pid = first_id(page)
        _, page = alice.get("/app/post/" + pid)
        assert "bob, aggregated" in page
        assert s.web.accounts["alice"].run(lambda: s.web.accounts["alice"].p.app.store.entity(
            __import__("coulomb.ids").ids.parse_object(pid))) is None  # (looked up, not imported)
        # searching
        _, page = alice.get("/app/everyone")
        assert "<form method=get action='/app/everyone' class=view-search role=search>" in page
        _, page = alice.get("/app/everyone?q=aggregated")
        assert "bob, aggregated" in page and "carol" not in page.split("class=view-search")[1].split("</form>", 1)[1]
        assert "Nothing found." in alice.get("/app/everyone?q=zebra")[1]
    finally:
        s.web.stop()
        agg.close()


def test_labelers_and_reports(server):
    alice, mod, carol = Browser(server), Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="12345678")
    mod.post("/app/signup", name="mod", password="12345678")
    carol.post("/app/signup", name="carol", password="12345678")
    carol.post("/app/post", text="something rude")
    pid = first_id(carol.get("/app/")[1])
    follow_by_name(alice, "carol")
    server.web.sync_all(wait=True)
    _, page = alice.get(f"/app/report/{urllib.parse.quote(pid)}")
    assert "To this server" in page and "<select name=reason>" not in page  # (no labelers of her own yet)
    m = server.web.accounts["mod"]
    alice.post("/app/labeler", identity=m.identity, location=m.site, back="/app/settings/labels")
    assert "Labelers" in alice.get("/app/settings/labels")[1]
    _, page = alice.get("/app/post/" + pid)
    assert f"/app/report/{urllib.parse.quote(pid)}" in page
    _, page = alice.get(f"/app/report/{urllib.parse.quote(pid)}")
    assert "<select name=reason>" in page and "something rude" in page
    _, page = alice.post("/app/report", subject=pid, reason="abuse", note="not nice", back="/app/post/" + pid)
    assert "Reported." in page
    server.web.sync_all(wait=True)
    _, page = mod.get("/app/settings/labels")
    assert "Reports to you" in page and "abuse: not nice" in page and f"/app/post/{urllib.parse.quote(pid)}" in page

    # mod labels it (from the report); alice's view hides it
    assert f"/app/label/{urllib.parse.quote(pid)}" in page
    _, page = mod.get("/app/post/" + pid)
    assert ">Label</a>" not in page  # (labeling is opt-in)
    mod.post("/app/labeling", on="1", back="/app/settings/labels")
    _, page = mod.get("/app/post/" + pid)
    assert f"/app/label/{urllib.parse.quote(pid)}" in page
    _, page = mod.get(f"/app/label/{urllib.parse.quote(pid)}?back=/app/")
    assert "<datalist id=label-values>" in page and "something rude" in page
    mod.post("/app/label", subject=pid, value="!hide", back="/app/")
    assert "Withdraw" in mod.get(f"/app/label/{urllib.parse.quote(pid)}?back=/app/")[1]
    server.web.sync_all(wait=True)
    _, page = alice.get("/app/post/" + pid)
    assert "Hidden: !hide" in page and "something rude" not in page
    # withdrawn: shown again
    mod.post("/app/label", subject=pid, value="!hide", on="0", back="/app/")
    assert "Withdraw" not in mod.get(f"/app/label/{urllib.parse.quote(pid)}?back=/app/")[1]
    server.web.sync_all(wait=True)
    assert "something rude" in alice.get("/app/post/" + pid)[1]
    mod.post("/app/label", subject=pid, value="!hide", back="/app/")
    server.web.sync_all(wait=True)
    assert "something rude" not in alice.get("/app/post/" + pid)[1]
    alice.post("/app/unlabeler", identity=m.identity, back="/app/people")
    assert "something rude" in alice.get("/app/post/" + pid)[1]


def test_everyone_and_people_not_followed(server):
    alice, bob, carol = Browser(server), Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    carol.post("/app/signup", name="carol", password="12345678")
    alice.post("/app/post", text="alice was here", alt="a dot", files=[("dot.png", PNG)])
    bob.post("/app/post", text="bob too")
    server.web.sync_all(wait=True)

    _, page = carol.get("/app/everyone")  # (carol follows no one)
    assert "alice was here" in page and "bob too" in page and "<span>Everyone</span>" in page
    assert page.index("bob too") < page.index("alice was here")  # newest first
    acid = re.search(r'id="p-([^"]+)">(?:(?!</article>).)*alice was here', page, re.DOTALL).group(1)
    img = re.search(r'src="(/app/media/[^"]+)" alt="a dot"', card_of(page, acid))
    assert img and respond(server.roles, "GET", img.group(1), b"", {"cookie": carol.cookie}, server.web)[0] == 200
    assert carol.get("/app/")[1].count("<article") == 0  # (her own home stays hers)

    # a person's page, from the People list or a card's name
    card = next(c for c in re.findall(r"<li class=person-card>.*?</li>", carol.get("/app/people")[1]) if "@alice<" in c)
    ident = re.search(r"name=identity value='([^']+)'", card).group(1)
    assert "href='/@alice'" in card and "<b>Alice</b>" in card
    _, page = carol.get("/app/people/" + ident)
    assert "<h2>Alice</h2>" in page and "alice was here" in page and "bob too" not in page and ">Follow<" in page

    # a thread of someone not followed: readable, and reactions and replies work
    _, page = carol.get("/app/everyone")
    cid = re.search(r'id="p-([^"]+)">(?:(?!</article>).)*alice was here', page, re.DOTALL).group(1)
    _, page = carol.get("/app/post/" + cid)
    assert "alice was here" in page and "Write a reply" in page
    carol.post("/app/react", id=cid, key="🎉", on="1", back="/app/everyone")
    carol.post("/app/post", text="hi alice", reply_to=cid, back="/app/post/" + cid)
    server.web.sync_all(wait=True)
    _, page = carol.get("/app/post/" + cid)
    assert "🎉 1" in page and "chip mine" in page and "hi alice" in page

    # mutes apply
    carol_acct = server.web.accounts["carol"]
    from coulomb.ids import parse_identity

    carol_acct.run(lambda: carol_acct.p.app.mute(parse_identity(ident)))
    assert "alice was here" not in carol.get("/app/everyone")[1]
    assert "bob too" in carol.get("/app/everyone")[1]



def test_a_site_as_our_own_pages(server, monkeypatch):
    """Someone's site is shown as the front end's own pages (posts, tags, a
    tag), never their published HTML; a browser opening that goes there."""
    from coulomb_app import web_social
    from microblog.views import tag_slug

    alice, carol = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    carol.post("/app/signup", name="carol", password="12345678")
    for text in ("one #cats", "two #cats #été", "three"):
        alice.post("/app/post", text=text)
    server.web.sync_all(wait=True)
    ident = server.web.accounts["alice"].identity
    base = "/app/people/" + ident

    texts = lambda page: [re.sub("<[^>]+>", "", t) for t in re.findall(r"class=\"text e-content\">(.*?)</div>", page)]
    _, page = carol.get(base + "/tags")
    assert f"<a href='{base}/tags/cats'>#cats</a> (2)" in page and "#été</a> (1)" in page
    _, page = carol.get(base + "/tags/cats")
    assert "<h2>#cats</h2>" in page and [t[:3] for t in texts(page)] == ["two", "one"]
    assert f'href="{base}/tags/cats"' in page and ">Site<" not in page  # (a card's #tag: here too)

    monkeypatch.setattr(web_social, "PAGE", 2)
    _, page = carol.get(base)
    assert texts(page) == ["three", "two #cats #été"]
    older = re.search(r"href='([^']+)'>older →", page).group(1)
    _, page = carol.get(older)
    assert texts(page) == ["one #cats"] and "older →" not in page
    assert f"<a class=me href='{base}'" in alice.get("/app/")[1]

    # a browser opening alice's published pages lands on ours; readers get the files
    post = re.search(r'id="p-([^"]+)"', page).group(1)
    doc = {"sec-fetch-dest": "document"}
    at = "/@alice"  # (their page by name)
    for path, to in (("", at), ("index.html", at), ("tags.html", at + "/tags"),
                     ("tag/cats.html", at + "/tags/cats"),
                     (f"tag/{tag_slug('été')}.html", at + "/tags/%C3%A9t%C3%A9"),
                     (f"post/{post}.html", "/app/post/" + post)):
        status, h, _ = respond(server.roles, "GET", "/s/alice/" + path, b"", doc, server.web)
        assert (status, h.get("Location")) == (303, to), path
    assert respond(server.roles, "GET", "/s/alice/tags.html", b"", {}, server.web)[0] == 200
    assert respond(server.roles, "GET", "/s/alice/style.css", b"", doc, server.web)[0] == 200

# --- the parts it runs (--web-apps) ----------------------------------------------------------


def test_only_chat(tmp_path):
    s = Server(tmp_path, apps=("chat",))
    try:
        alice, bob = Browser(s), Browser(s)
        _, page = alice.post("/app/signup", name="alice", password="correct horse")
        assert "<span>Chat</span></a>" in page and "Everyone" not in page and "Home" not in page
        bob.post("/app/signup", name="bob", password="battery staple")
        ident = follow_by_name(bob, "alice")  # (follows are the shell's: who may message whom)
        assert ">Message</a>" in bob.last
        assert bob.get("/app/everyone")[0] == 404 and bob.go("POST", "/app/post", {"text": "hi"})[0] == 404
        s.web.sync_all(wait=True)  # (bob reads alice's device keys)
        bob.post("/app/send", identity=ident, text="hi alice", back="/app/messages")
        s.web.accounts["alice"].pool.submit(lambda: None).result()
        _, page = alice.get("/app/messages")
        assert "hi alice" in page
    finally:
        s.web.stop()


def test_only_social(tmp_path):
    s = Server(tmp_path, apps=("social",))
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        alice.post("/app/post", text="just posts here")
        _, page = bob.post("/app/signup", name="bob", password="battery staple")
        assert "Messages" not in page and "Everyone" in page
        follow_by_name(bob, "alice")
        assert ">Message</a>" not in bob.last
        s.web.sync_all(wait=True)
        assert "just posts here" in bob.get("/app/")[1]
        assert bob.get("/app/messages")[0] == 404
        assert bob.go("POST", "/app/send", {"identity": "x", "text": "hi"})[0] == 404
    finally:
        s.web.stop()


def test_every_view_has_the_same_head_and_pictures_step(tmp_path):
    """Posts, the gallery and chat each open with one row of tools, under their views as tabs
    (but the posts': the menu has them) (webpage.view_head); a picture post's page steps to
    the same person's either side."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        for path, on, tools in (("/app/", None, ("Search posts", "gear")),  # (the posts' views: the menu's)
                                ("/app/articles", None, ("href='/app/write'>Write</a>", "gear")),
                                ("/app/notifications", None, ("gear",)),
                                ("/app/gallery", "Following", ("gear",)),
                                ("/app/gallery/tags", "Tags", ("gear",)),
                                ("/app/messages", "All", ("Search messages", "href='/app/new-chat'>New</a>", "gear"))):
            page = a.get(path)[1]
            head = page.split("<div class=view-head>", 1)[1].split("</div></div>", 1)[0]
            assert (f"class=on>{on}</a>" in head) if on else "<nav" not in head, path
            assert all(t in head for t in tools), path
        ids = []
        for i in range(3):
            _, page = a.post("/app/gallery/post", text=f"p{i}", alt=f"pic {i}", files=[("p.png", PNG)])
            ids.append(re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1))
        page = a.get("/app/gallery/p/" + ids[1])[1]
        assert f"<a rel=prev href='/app/gallery/p/{ids[2]}'>" in page
        assert f"<a rel=next href='/app/gallery/p/{ids[0]}'>" in page
        assert "class=on>Following" not in page  # (no view's own: it's one person's)
        page = a.get("/app/gallery/p/" + ids[2])[1]
        assert "rel=prev" not in page and f"<a rel=next href='/app/gallery/p/{ids[1]}'>" in page
    finally:
        s.web.stop()


def test_the_gallery_tab(tmp_path):
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        alice, bob = Browser(s), Browser(s)
        _, page = alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        assert "<span>Gallery</span></a>" in page
        alice.post("/app/post", text="a feed post", alt="feed pic", files=[("f.png", PNG)])
        _, page = alice.post("/app/gallery/post", text="a gallery post", alt="the dot", files=[("dot.png", PNG)])
        assert "a gallery post" in page and "alt='the dot'" in page  # (its own page)
        status, data = alice.get(re.search(r"<img [^>]*src='([^']+)'", page).group(1))
        assert status == 200 and data == PNG
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        _, grid = alice.get("/app/gallery")
        assert grid.count("class='g-tile") == 1 and "feed pic" not in grid  # (the feed's posts aren't here)
        assert "a gallery post" not in alice.get("/app/")[1]  # (nor its posts in the feed)
        bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
        follow_by_name(bob, "alice")
        s.web.sync_all(wait=True)
        _, grid = bob.get("/app/gallery")
        assert f"/app/gallery/p/{pid}" in grid and "Alice" in grid
        here = "/app/gallery/p/" + pid
        bob.post("/app/gallery/comment", on=pid, text="nice dot", back=here)
        _, page = bob.post("/app/gallery/react", id=pid, on="1", key="❤️", back=here)
        assert "nice dot" in page and "❤️" in page
        follow_by_name(alice, "bob")
        s.web.sync_all(wait=True)
        _, page = alice.get(here)
        assert "nice dot" in page and "Bob" in page
        assert "commented on your picture post" not in alice.get("/app/notifications")[1]  # (the gallery's own)
        _, page = alice.get("/app/")
        assert re.search(r"<span>Gallery</span> <b class=dot>2</b>", page)  # (its nav link's dot)
        _, events = alice.get("/app/events")
        assert json.loads(events)["dots"] == {"/app/gallery": 2}
        _, page = alice.get("/app/gallery/notifications")
        assert "commented on your picture post" in page and "nice dot" in page and f"/app/gallery/p/{pid}" in page
        assert "reacted ❤️" in page
        assert json.loads(alice.get("/app/events")[1])["dots"] == {"/app/gallery": 0}  # (seen)
        _, page = alice.post("/app/gallery/delete", id=pid, photo="1", back=here)
        assert "No pictures yet" in page
    finally:
        s.web.stop()


def test_the_gallery_turned_off(server):
    a = Browser(server)
    _, page = a.post("/app/signup", name="alice", password="correct horse")  # (social and chat only)
    assert "Gallery" not in page
    assert a.get("/app/gallery")[0] == 404
    assert a.go("POST", "/app/gallery/post", {"text": "hi"})[0] == 404
    acct = server.web.accounts["alice"]
    import gallery
    assert acct.pool.submit(lambda: acct.p.app.host.part(gallery.Gallery)).result() is None
    assert acct.pool.submit(lambda: acct.p.gallery_on()).result() is False


def test_the_gallery_in_full(tmp_path):
    """The gallery has what the feed has, for pictures: #tags and @mentions linked to its own
    pages, a draft's preview, edited comments and posts (and each picture's look), the whole
    emoji set, people's pages with their follow and mute, labels and reports, and its settings."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
        a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
        s.web.sync_all(wait=True)
        _, page = alice.get("/app/gallery")
        assert re.search(r"<form [^>]*action=/app/gallery/post [^>]*data-outbox>", page)
        assert "data-preview=gallery hidden" in page and "<div class=view-head>" in page
        status, out = alice.post("/app/preview", text="sunset #Beach with @bob", **{"as": "gallery"})
        assert status == 200 and 'href="/app/gallery/tag/beach"' in out
        assert f'href="/app/gallery/people/{urllib.parse.quote(b_id)}"' in out
        assert alice.get("/app/gallery")[1].count("class='g-tile") == 0  # (a preview posts nothing)

        _, page = alice.post("/app/gallery/post", text="sunset #beach with @bob", alt="the sun",
                             files=[("s.png", PNG)])
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        here = "/app/gallery/p/" + pid
        assert 'href="/app/gallery/tag/beach"' in page
        assert f'href="/app/gallery/people/{urllib.parse.quote(b_id)}"' in page
        s.web.sync_all(wait=True)
        _, page = bob.get("/app/gallery/notifications")
        assert "mentioned you" in page and f"href='{here}'" in page
        assert "#beach" in bob.get("/app/gallery/tags")[1]
        assert f"/app/gallery/p/{pid}" in bob.get("/app/gallery/tag/beach")[1]

        # comments: answered, edited, deleted; reactions from the whole set
        bob.post("/app/gallery/comment", on=pid, text="lovely", back=here)
        _, page = bob.get(here)
        cid = re.search(r"\?edit=([^#']+)#", page).group(1)
        _, page = bob.post("/app/gallery/edit-comment", id=cid, text="lovely light #gold", back=here)
        assert "lovely light" in page and " · edited" in page and 'href="/app/gallery/tag/gold"' in page
        status, page = bob.get(f"/app/gallery/emoji/{pid}?back={urllib.parse.quote(here)}")
        assert status == 200 and "action=/app/gallery/react class=emoji-grid" in page and "Search emoji" in page
        _, page = bob.post("/app/gallery/react", id=pid, on="1", key="🌅", back=here)
        assert "🌅 1" in page
        s.web.sync_all(wait=True)
        _, page = alice.get(here)
        assert "lovely light" in page and "🌅 1" in page
        _, page = alice.post("/app/gallery/comment", on=pid, reply_to=cid, text="thanks!", back=here)
        assert "thanks!" in page and "class=g-replies" in page
        _, page = alice.get(here)
        mine = re.findall(r"\?edit=([^#']+)#", page)
        assert len(mine) == 1  # (only alice's own comment can be edited by her)
        _, page = alice.post("/app/gallery/delete", id=mine[0], back=here)
        assert "thanks!" not in page and "lovely light" in page

        # the post itself: its caption, its tile, each picture's look
        _, page = alice.get(f"/app/gallery/edit/{pid}")
        assert "name=fit0" in page and "name=focus0" in page and "name=span" in page
        assert "Not a picture post of yours" in bob.get(f"/app/gallery/edit/{pid}")[1]
        _, page = alice.post("/app/gallery/edit", id=pid, text="sunset, again #beach", span="2x1", stack="1",
                             fit0="original", focus0="l-t", back=here)
        assert "sunset, again" in page and " · edited" in page and "g-fit-original g-focus-l-t" in page
        assert "class='g-tile g-span-2x1'" in alice.get("/app/gallery")[1]

        # people: their profile, follow and mute
        base = f"/app/gallery/people/{urllib.parse.quote(a_id)}"
        _, page = bob.get(base)
        assert "<h2>Alice</h2>" in page and ">Unfollow</button>" in page and ">Mute</button>" in page
        assert f"/app/gallery/p/{pid}" in page and ">Message</a>" in page
        assert f"<a href='/app/people/{urllib.parse.quote(a_id)}'>Posts</a>" in page
        assert "class=on aria-current=page>Pictures</a>" in page
        bob.post("/app/gallery/mute", identity=a_id, on="1", back=base)
        assert f"/app/gallery/p/{pid}" not in bob.get("/app/gallery")[1]
        assert ">Unmute</button>" in bob.get(base)[1]
        bob.post("/app/gallery/mute", identity=a_id, on="0", back=base)
        assert f"/app/gallery/p/{pid}" in bob.get("/app/gallery")[1]
        assert "Edit profile" in alice.get(base)[1]

        # labels and reports
        assert f"/app/gallery/report/{urllib.parse.quote(pid)}" in bob.get(here)[1]
        bob.post("/app/labeling", on="1", back="/app/settings/labels")
        _, page = bob.get(here)
        assert f"/app/gallery/label/{urllib.parse.quote(pid)}" in page
        lab = f"/app/gallery/label/{urllib.parse.quote(pid)}?back={urllib.parse.quote(here)}"
        _, page = bob.post("/app/gallery/label", subject=pid, value="spoiler", back=lab)
        assert "spoiler" in page and ">Withdraw</button>" in page and "class=g-grid" in page
        status, page = bob.get(f"/app/gallery/report/{urllib.parse.quote(pid)}?back={urllib.parse.quote(here)}")
        assert status == 200 and "class=g-grid" in page
        assert "<button>Report</button>" in page or "No one to report to" in page

        # settings: how my pictures' tiles show
        _, page = alice.get("/app/settings/gallery")
        assert "My pictures' tiles" in page and "/app/settings/gallery class=on" in page
        _, page = alice.post("/app/gallery/look", span="2x2", stack="1", back="/app/settings/gallery")
        assert "<option value='2x2' selected>" in page
        alice.post("/app/gallery/post", text="another", alt="b", files=[("b.png", PNG)])
        assert alice.get("/app/gallery")[1].count("class='g-tile g-span-2x2'") == 1  # (the new one's default)

        _, page = alice.post("/app/gallery/delete", id=pid, photo="1", back=here)
        assert f"/app/gallery/p/{pid}" not in page
    finally:
        s.web.stop()


@pytest.mark.parametrize("social", [True, False])
def test_the_gallerys_circles(tmp_path, social):
    """A circle's picture posts: posted to it (sealed), in its own grid and space, opened only by
    its members; with the social part off, circles are made and kept in the gallery."""
    s = Server(tmp_path, apps=("social", "chat", "gallery") if social else ("chat", "gallery"))
    try:
        bs, ids = _three(s)
        a, b, c = bs["alice"], bs["bob"], bs["carol"]
        _, page = a.get("/app/gallery/circles")
        if social:
            assert "Make a circle, or join one" in page
            _, page = a.post("/app/circles/create", name="Family Trip", back="/app/circles")
        else:
            assert "/app/circle/" not in page and "placeholder='New circle'" in page
            _, page = a.post("/app/circles/create", name="Family Trip", back="/app/gallery/circles")
            assert re.search(r"/app/gallery/circle/[0-9a-f]{32}", page)
        cid = re.search(r"/app/(?:gallery/)?circle/([0-9a-f]{32})", page).group(1)
        members = f"/app/circle/{cid}/members" if social else f"/app/gallery/circle/{cid}/members"
        _, page = a.post("/app/circles/add", id=cid, pick=ids["bob"], history="1", back=members)
        assert "2 members" in page
        home = f"/app/gallery/circle/{cid}"
        _, page = a.get(home)
        side = re.search(r"<header class='site app'[^>]*>.*?</header>", page, re.DOTALL).group(0)
        assert f"href={home}" in side and "<span class=space-title>🔒 Family Trip</span>" in page
        assert f"{members}" in side
        assert "name=circle value='" + cid + "'" in page
        _, page = a.get("/app/gallery")
        main = re.search(r"<main.*?</main>", page, re.DOTALL).group(0)
        assert "name=circle" not in main and "Family Trip" not in main  # (made in the circle, not chosen here)
        assert "Its posts" not in a.get(home)[1]  # (the space's own navigation has its feed and members)
        _, page = a.post("/app/gallery/post", text="just us #trip", alt="us", circle=cid, files=[("u.png", PNG)])
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        here = f"{home}/p/{pid}"
        assert "just us" in page and "🔒 Family Trip" in page
        src = re.search(r"<img [^>]*src='(/app/gallery/sealed/[^']+)'", page).group(1)
        assert a.get(src)[1] == PNG
        s.web.sync_all(wait=True)
        assert f"/p/{pid}" not in b.get("/app/gallery")[1]  # (the grid is public: the circle's are in its own)
        _, page = b.get(home)
        assert f"{here}'" in page and "Family Trip" in page
        _, page = b.get(here)
        assert "just us" in page and "🔒 Family Trip" in page and "/report/" not in page
        assert b.get(src)[1] == PNG
        assert "isn't here" in b.get(f"/app/gallery/p/{pid}")[1]  # (only under its circle)
        b.post("/app/gallery/comment", on=pid, text="miss you", back=here)
        b.post("/app/gallery/react", id=pid, on="1", key="❤️", back=here)
        s.web.sync_all(wait=True)
        _, page = a.get("/app/gallery/notifications")
        assert "commented on your picture post" in page and f"href='{here}'" in page
        _, page = a.get(here)
        assert "miss you" in page and "❤️ 1" in page
        _, page = a.post("/app/gallery/edit", id=pid, text="just us, edited", stack="1", back=here)
        assert "just us, edited" in page
        # carol isn't in it
        assert "Not a circle of yours" in c.get(home)[1]
        assert "isn't here" in c.get(here)[1] and c.get(src)[0] == 404
        _, page = a.post("/app/gallery/delete", id=pid, photo="1", circle=cid, back=here)
        assert f"/p/{pid}" not in page and "No pictures here yet" in page
    finally:
        s.web.stop()


def test_unknown_part(tmp_path):
    with pytest.raises(ValueError, match="social, chat, gallery"):
        Server(tmp_path, apps=("forum",))



# --- groups ------------------------------------------------------------------------------------


def _three(s):
    """alice, bob and carol, each following the other two."""
    bs = {n: Browser(s) for n in ("alice", "bob", "carol")}
    for n, b in bs.items():
        b.post("/app/signup", name=n, password="correct horse " + n)
    ids = {}
    for n, b in bs.items():
        for m in bs:
            if m != n:
                ids[m] = follow_by_name(b, m)
    s.web.sync_all(wait=True)
    return bs, ids


def _group_form(b, name, ids, who, schedule=None):
    _, page = b.get("/app/groups/new")
    boxes = dict(re.findall(r"name=(who-\d+) value='([^']+)'", page))
    assert ("value=mls" in page) == (schedule == "mls")  # (offered with a log service among one's services)
    return {"name": name, **{k: v for k, v in boxes.items() if v in {ids[w] for w in who}},
            **({"schedule": schedule} if schedule else {})}


@pytest.mark.parametrize("sequencer", [True, False])
def test_groups(tmp_path, sequencer):
    from coulomb.serve import ROLES

    roles = ROLES if sequencer else tuple(r for r in ROLES if r != "sequencer")
    s = Server(tmp_path, roles=roles)
    try:
        bs, ids = _three(s)
        alice, bob, carol = bs["alice"], bs["bob"], bs["carol"]
        _, page = alice.post("/app/groups/new", **_group_form(alice, "Book club", ids, ["bob"],
                                                              "mls" if sequencer else None),
                             back="/app/groups/new")
        assert "<h2>Book club <span" in page and "2 in the group" in page
        gid = re.search(r"name=group value='([^']+)'", page).group(1)
        _, info = alice.get("/app/info/group/" + gid)
        assert ("Group code" in info) == sequencer  # (MLS: one agreed order; static: none)
        alice.post("/app/groups/send", group=gid, text="first chapter?", back="/app/groups/" + gid)
        s.web.sync_all(wait=True)
        _, page = bob.get("/app/messages")
        assert "Book club" in page
        _, page = bob.get("/app/groups/" + gid)
        assert "first chapter?" in page and "<div class=sender>alice</div>" in page
        ref = re.search(r"data-ref='([^']+)'", page).group(1)
        bob.post("/app/messages/react", conv=gid, ref=ref, key="🎉", on="1", back="/app/groups/" + gid)
        bob.post("/app/groups/send", group=gid, text="sure", reply=ref, back="/app/groups/" + gid)
        _, page = bob.get(f"/app/groups/{gid}?reply={urllib.parse.quote(ref)}")
        assert "Replying to alice: first chapter?" in page and f"name=reply value='{ref}'" in page
        _, info = bob.get("/app/info/group/" + gid)
        assert "carol</option>" in info
        bob.post("/app/groups/add", group=gid, identity=ids["carol"], back="/app/info/group/" + gid)
        for _ in range(2):
            s.web.sync_all(wait=True)
        _, page = carol.get("/app/groups/" + gid)
        assert "3 in the group" in page and "Message the group" in page
        _, page = alice.get("/app/groups/" + gid)
        assert "sure" in page and "3 in the group" in page
        assert "🎉 1" in page and "<div class=msg-reply>You: first chapter?</div><p>sure" in page
        _, page = carol.post("/app/groups/leave", group=gid, back="/app/messages")
        assert "You left the group." in page and "Book club" not in page
        for _ in range(2):
            s.web.sync_all(wait=True)
        assert "2 in the group" in alice.get("/app/groups/" + gid)[1]
    finally:
        s.web.stop()


def test_message_reply_react_edit_delete(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=a_id, text="lunch?", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    ref = re.search(r"data-ref='([^']+)'", page).group(1)
    alice.post("/app/send", identity=b_id, text="yes, noon", reply=ref, back="/app/messages/" + b_id)
    alice.post("/app/messages/react", conv=b_id, ref=ref, key="👍", on="1", back="/app/messages/" + b_id)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    _, page = bob.get("/app/messages/" + a_id)
    assert "<div class=msg-reply>You: lunch?</div><p>yes, noon" in page
    assert "👍 1" in page
    mine = re.search(r"<div class='msg mine[^']*' id=m-\S+ data-ref='([^']+)'", page, re.DOTALL).group(1)
    bob.post("/app/messages/edit", conv=a_id, ref=mine, text="lunch at noon?", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    assert "lunch at noon?" in page and "edited" in page
    bob.post("/app/messages/delete", conv=a_id, ref=mine, back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    assert "lunch at noon?" not in page and "<i>deleted</i>" in page


def test_a_message_that_couldnt_be_opened(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=a_id, text="one", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    alice.post("/app/send", identity=b_id, text="two", back="/app/messages/" + b_id)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    bob.get("/app/messages/" + a_id)

    dm = server.web.accounts["alice"].p.repo.dm
    dm.st["sessions"] = {}  # alice's account loses its sessions
    dm.st["resets"] = {}
    bob.post("/app/send", identity=a_id, text="lost", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    assert "A message from bob couldn&#x27;t be opened yet" in page or "A message from bob couldn't be opened yet" in page
    assert "1 message not opened yet" in page and "Ask again" in page and "Dismiss" in page
    # alice's reset named it: bob's account sends it again, and it takes the placeholder's place
    server.web.sync_all(wait=True)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    server.web.sync_all(wait=True)
    _, page = alice.get("/app/messages/" + b_id)
    assert "lost" in page and "not opened yet" not in page and "Dismiss" not in page

    # given up on: gone, and not tried again
    dm.st["sessions"], dm.st["resets"] = {}, {}
    bob.post("/app/send", identity=a_id, text="lost again", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    mid = re.search(r"name=id value='([0-9a-f]+)'", page).group(1)
    alice.post("/app/messages/fix", conv=b_id, back="/app/messages/" + b_id)
    _, page = alice.post("/app/messages/dismiss", id=mid, back="/app/messages/" + b_id)
    assert "not opened yet" not in page and "Dismiss" not in page


def test_public_rooms(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    _, page = alice.post("/app/rooms/new", name="Lobby", about="say hi", back="/app/rooms/new")
    assert "<h2>Lobby <span" in page and "say hi" in page
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.post("/app/rooms/say", room=rid, text="welcome, everyone", back="/app/rooms/" + rid)
    code = html.unescape(re.search(r"<p><span class=copyable><code>([^<]+)</code>", alice.get("/app/info/room/" + rid)[1]).group(1))

    _, page = bob.get("/app/rooms/join?" + urllib.parse.urlencode({"code": code}))
    assert html.escape(code, quote=True) in page
    _, page = bob.post("/app/rooms/join", code=code, back="/app/rooms/join")  # (bob doesn't follow alice)
    assert "<h2>Lobby <span" in page and "welcome, everyone" in page and "<div class=sender>alice</div>" in page
    ref = re.search(r"data-ref='([^']+)'", page).group(1)
    bob.post("/app/rooms/say", room=rid, text="hi alice", reply=ref, back="/app/rooms/" + rid)
    bob.post("/app/rooms/react", room=rid, msg=ref, key="👋", on="1", back="/app/rooms/" + rid)
    server.web.accounts["alice"].pool.submit(lambda: None).result()  # (the nudge bob's message gave alice)
    _, page = alice.get("/app/rooms/" + rid)
    assert "<div class=msg-reply>You: welcome, everyone</div><p>hi alice" in page and "👋 1" in page
    _, page = alice.get("/app/messages")
    assert "<span class=chat-name>Lobby" in page and "🌐" in page
    bob_msg = re.findall(r"data-ref='([^']+)'", bob.get("/app/rooms/" + rid)[1])
    mine = re.search(r"<div class='msg mine[^']*' id=m-\S+ data-ref='([^']+)'", bob.last, re.DOTALL).group(1)
    assert mine in bob_msg
    bob.post("/app/rooms/edit", room=rid, msg=mine, text="hi alice!", back="/app/rooms/" + rid)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    assert "hi alice!" in alice.get("/app/rooms/" + rid)[1]
    _, page = bob.post("/app/rooms/leave", room=rid, back="/app/messages")
    assert "You left the room." in page and "Lobby" not in page


def test_room_list_and_moderation(server):
    alice, bob, carol = Browser(server), Browser(server), Browser(server)
    for b, n in ((alice, "alice"), (bob, "bob"), (carol, "carol")):
        b.post("/app/signup", name=n, password="correct horse " + n)
    _, page = alice.post("/app/rooms/new", name="Lobby", about="say hi", listed="1", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.post("/app/rooms/new", name="Back office", back="/app/rooms/new")  # (not listed)
    _, page = bob.get("/app/rooms/browse")
    assert "Lobby" in page and "say hi" in page and "Back office" not in page
    code = html.unescape(re.search(r"name=code value='([^']+)'", page).group(1))
    for b in (bob, carol):
        _, page = b.post("/app/rooms/join", code=code, back="/app/rooms/browse")
        assert "<h2>Lobby <span" in page and "Moderators" not in b.get("/app/info/room/" + rid)[1]
    carol.post("/app/rooms/say", room=rid, text="buy my stuff", back="/app/rooms/" + rid)
    bob.post("/app/rooms/say", room=rid, text="hello", back="/app/rooms/" + rid)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/info/room/" + rid)
    assert "Moderators" in page and "Make moderator" in page
    bob_id = re.search(r"<option value='([^']+)'>bob</option>", page).group(1)
    alice.post("/app/rooms/mod", room=rid, identity=bob_id, on="1", back="/app/rooms/" + rid)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    _, page = bob.get("/app/info/room/" + rid)
    assert "Moderators" in page and "Make moderator" not in page  # (a moderator, not the owner)
    _, page = bob.get("/app/rooms/" + rid)
    spam = re.search(r"data-ref='([^']+)'>(?:(?!data-ref).)*?buy my stuff", page, re.DOTALL).group(1)
    menu = f"/app/menu/room/{rid}?m={urllib.parse.quote(spam)}"
    _, page = bob.get(menu)  # (a message's actions: a page of its own without the script)
    carol_id = re.search(r"name=identity value='([^']+)'><input type=hidden name=on value='1'>"
                         r"<input type=hidden name=back value='[^']+'><button class='quiet'>Ban carol", page).group(1)
    bob.post("/app/rooms/hide", room=rid, msg=spam, on="1", back="/app/rooms/" + rid)
    _, page = bob.get("/app/rooms/" + rid)
    assert "hidden by a moderator" in page and "Unhide" in bob.get(menu)[1]  # (moderators still see it)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/rooms/" + rid)
    assert "buy my stuff" in page and "hidden by a moderator" in page  # (the owner moderates too)
    _, page = bob.post("/app/rooms/ban", room=rid, identity=carol_id, on="1", back="/app/info/room/" + rid)
    assert "Banned." in page and "Unban" in page


def test_one_list_of_chats(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    follow_by_name(bob, "alice")
    b_id = follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    _, page = alice.post("/app/rooms/new", name="Lobby", listed="1", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.post("/app/rooms/say", room=rid, text="welcome", back="/app/rooms/" + rid)
    bob.post("/app/rooms/join", code=html.unescape(re.search(
        r"name=code value='([^']+)'", bob.get("/app/rooms/browse")[1]).group(1)), back="/app/rooms/browse")
    bob.post("/app/rooms/say", room=rid, text="hi", back="/app/rooms/" + rid)
    alice.post("/app/send", identity=b_id, text="psst", back="/app/messages/" + b_id)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    _, page = bob.get("/app/messages")
    rows = re.findall(r"<span class=chat-name>([^< ]+)", page)
    assert rows == ["alice", "Lobby"]  # (newest first; the 🔒 one and the 🌐 one)
    assert [re.findall(r"<span class=chat-name>([^< ]+)", bob.get(f"/app/messages?f={f}")[1])
            for f in ("people", "rooms", "groups")] == [["alice"], ["Lobby"], []]
    # rooms only when something's for me
    bob.post("/app/chat/rooms-in-list", mode="to_me", back="/app/messages")
    assert re.findall(r"<span class=chat-name>([^< ]+)", bob.get("/app/messages")[1]) == ["alice"]
    _, page = bob.get("/app/rooms/" + rid)
    mine = re.search(r"<div class='msg mine[^']*' id=m-\S+ data-ref='([^']+)'", page, re.DOTALL).group(1)
    alice.post("/app/rooms/say", room=rid, text="hey bob", reply=mine, back="/app/rooms/" + rid)
    server.web.accounts["bob"].pool.submit(lambda: None).result()
    _, page = bob.get("/app/messages")
    assert re.findall(r"<span class=chat-name>([^< ]+)", page) == ["Lobby", "alice"] and "<b class=count>1</b>" in page
    # a conversation, with the list beside it; editing in the box at the bottom
    _, page = bob.get(f"/app/rooms/{rid}?edit={urllib.parse.quote(mine)}")
    assert "class=chat-aside" in page and "Editing your message" in page and ">hi</textarea>" in page
    assert "action=/app/rooms/edit" in page


def test_events_say_what_changed(server):
    """GET /app/events: the open page's long poll (app.js)."""
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    alice.get("/app/messages")
    status, body = alice.get("/app/events")
    assert status == 200
    now = json.loads(body)
    server.web.events_wait = 0.05
    assert json.loads(alice.get(f"/app/events?chat={now['chat']}&posts={now['posts']}")[1]) == now  # (nothing new)
    assert now["unseen"] == 0 and "devices" not in now
    bob.post("/app/send", identity=a_id, text="psst", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    got = json.loads(alice.get(f"/app/events?chat={now['chat']}&posts={now['posts']}")[1])
    assert got["chat"] > now["chat"] and got["unread"] == 1
    assert re.search(r"<script src=/app/app.js\?v=[0-9a-f]{10} defer>", alice.get("/app/")[1])
    _, page = alice.get("/app/messages/" + b_id)
    assert f"data-chat='person/{b_id}'" in page and "<div class=compose-wrap>" in page


def test_fragments(server):
    """X-Part: the pieces of a chat page its script asks for, or the whole page."""
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=a_id, text="lunch?", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    here = "/app/messages/" + b_id

    def get(b, path, part):
        _, headers, body = server.web.handle("GET", path, b"", {"cookie": b.cookie, "x-part": part})
        return headers, body.decode()

    headers, body = get(alice, here, f"person/{b_id}|chat,aside")
    assert headers.get("X-Fragment") == "1" and headers["X-Unread"] == "0"
    assert "lunch?" in body and "class=chat-rows" in body and "header" not in body and "compose-wrap" not in body
    ref = re.search(r"data-ref='([^']+)'", body).group(1)
    headers, body = get(alice, f"{here}?reply={urllib.parse.quote(ref)}", f"person/{b_id}|compose")
    assert "Replying to bob: lunch?" in body and "class=thread" not in body
    headers, body = get(alice, here, f"person/{a_id}|chat")  # (another page: the whole page)
    assert "X-Fragment" not in headers and "<header class='site app' data-synced=" in body
    headers, body = get(alice, "/app/messages", "list|rows")
    assert headers.get("X-Fragment") == "1" and body.startswith("<div class=chat-rows>")
    # a form's answer, through its redirect, keeps asking: the flash comes along
    status, headers, _ = server.web.handle("POST", "/app/messages/react", urllib.parse.urlencode(
        {"csrf": alice.csrf, "conv": b_id, "ref": ref, "key": "", "on": "1", "back": here}).encode(),
        {"cookie": alice.cookie, "origin": BASE.rstrip("/"), "x-part": f"person/{b_id}|chat,aside"})
    assert status == 303
    _, body = get(alice, headers["Location"], f"person/{b_id}|chat,aside")
    assert body.startswith("<p class='flash err'>choose a reaction</p>")


def test_a_message_menu_and_the_newest_messages(server, monkeypatch):
    """A message carries a link to its actions, not the actions: a page of
    their own, or (X-Part "<chat>|menu") just the menu. A chat shows its
    newest messages, and more on asking."""
    from coulomb_app import web_chat

    monkeypatch.setattr(web_chat, "WINDOW", 3)
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    for i in range(5):
        bob.post("/app/send", identity=a_id, text=f"message {i}", back="/app/messages/" + a_id)
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    here = "/app/messages/" + b_id
    _, page = alice.get(here)
    shown = re.findall(r"message (\d)", page)
    assert shown[-3:] == ["2", "3", "4"] and "0" not in shown[:-1] and "Earlier messages" in page
    assert "<form method=post action=/app/messages/react class=picks>" not in page  # (no menus in the page)
    earlier = re.search(r"class=earlier href='([^']+)' data-before='([^']+)'", page)
    _, older = alice.get(earlier.group(1))  # (a page of older ones; the script puts them above)
    def thread(page):
        return re.findall(r"message (\d)", page.split("<div class=thread>", 1)[1].split("<form", 1)[0])

    assert thread(older) == ["0", "1"] and "Earlier messages" not in older and "Latest messages" in older
    _, page = alice.get(here + "?from=" + urllib.parse.quote(earlier.group(2)))  # (what's shown, refreshed)
    assert thread(page) == ["2", "3", "4"] and "Earlier messages" in page
    ref = re.findall(r"data-ref='([^']+)'", page)[-1]
    link = f"/app/menu/person/{urllib.parse.quote(b_id)}?m={urllib.parse.quote(ref)}"
    assert f"<a class=more href='{link}'" in page
    _, page = alice.get(link)
    assert "message 4" in page and "class=msg-menu" in page and "Reply</a>" in page and "Edit</a>" not in page
    _, headers, body = server.web.handle("GET", link, b"", {"cookie": alice.cookie, "x-part": f"person/{b_id}|menu"})
    assert headers.get("X-Fragment") == "1" and body.decode().startswith("<div class=msg-menu>")
    assert "message 4" not in body.decode()
    _, page = alice.get(f"/app/menu/person/{urllib.parse.quote(b_id)}?m=nope")
    assert "That message isn't here." in page


def test_notifications_home_pages_edit_mute(server, monkeypatch):
    from microblog import app as mb

    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    alice.post("/app/post", text="first of alice")
    bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
    alice_ident = follow_by_name(bob, "alice")
    follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    _, page = bob.get("/app/")
    pid = first_id(page)
    bob.post("/app/post", text="a reply from bob", reply_to=pid, back="/app/")
    bob.post("/app/react", id=pid, key="🎉", on="1", back="/app/")
    server.web.sync_all(wait=True)

    _, page = alice.get("/app/")
    assert "Notifications</span> <b class=dot>2</b>" in page  # (counted at the sync)
    _, page = alice.get("/app/notifications")
    assert "Bob</a> replied" in page and "a reply from bob" in page
    assert "Bob</a> reacted 🎉" in page and "first of alice" in page
    _, page = alice.get("/app/")
    assert "<b class=dot>" not in page.split("Notifications</span>")[1][:20]  # (seen)

    # editing a post of one's own
    _, page = alice.get("/app/edit/" + pid)
    assert "first of alice</textarea>" in page
    alice.post("/app/edit", id=pid, text="first of alice, edited", back="/app/")
    _, page = alice.get("/app/")
    assert "first of alice, edited" in page
    _, page = bob.get("/app/edit/" + pid)  # (not someone else's)
    assert "textarea" not in page and "Not a post of yours" in page

    # muting hides them from Home
    _, page = bob.get("/app/people/" + alice_ident)
    assert ">Mute</button>" in page
    bob.post("/app/mute", identity=alice_ident, on="1", back="/app/people")
    assert "first of alice" not in bob.get("/app/")[1]
    bob.post("/app/mute", identity=alice_ident, on="0", back="/app/people")

    # older pages of Home
    monkeypatch.setattr(mb.Microblog, "view", _small_pages(mb.Microblog.view))
    _, page = alice.get("/app/")
    older = re.search(r"href='/app/\?before=([0-9a-f]+)'>older", page).group(1)
    _, page = alice.get(f"/app/?before={older}")
    assert "What's happening" not in page and 'class="card' in page
    _, page = alice.get("/app/notifications")
    first = "replied" if "replied" in page else "reacted"
    older = re.search(r"href='/app/notifications\?before=([0-9a-f-]+)'>older", page).group(1)
    _, page = alice.get(f"/app/notifications?before={older}")
    assert first not in page and ("replied" in page or "reacted" in page)


def _small_pages(view):
    def small(self, route, n=50, **kw):
        return view(self, route, 1, **kw)
    return small


def test_images_markdown_and_times_in_chats(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    alice.post("/app/post", text="worth a look")
    pid = first_id(alice.get("/app/")[1])
    server.web.sync_all(wait=True)

    # an image (sealed), **markdown**, and a post named in the message
    bob.go("POST", "/app/send", {"identity": a_id, "text": f"**see** this {pid}", "alt": "a dot",
                                  "back": "/app/messages/" + a_id}, files=[("x.png", PNG)])
    server.web.accounts["alice"].pool.submit(lambda: None).result()
    _, page = alice.get("/app/messages/" + b_id)
    assert "<p><strong>see</strong> this" in page and "class=msg-link" in page and "worth a look" in page
    src = re.search(r"<img src='(/app/chat-media/[^']+)' alt='a dot'", page).group(1)
    status, data = alice.get(src)
    assert status == 200 and data.startswith(b"\x89PNG")
    assert src.endswith("/0") and alice.get(src[:-1] + "7")[0] == 404  # (no such image)
    mine = re.search(r"<img src='(/app/chat-media/[^']+)'", bob.get("/app/messages/" + a_id)[1]).group(1)
    assert bob.get(mine)[1] == data  # (the sender's own, from its device)

    # in a room: public, from the author's site
    _, page = alice.post("/app/rooms/new", name="Pics", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.go("POST", "/app/rooms/say", {"room": rid, "text": "", "back": "/app/rooms/" + rid}, files=[("y.png", PNG)])
    _, page = alice.get("/app/rooms/" + rid)
    src = re.search(r"<img src='(/app/chat-media/[^']+)'", page).group(1)
    assert alice.get(src)[1].startswith(b"\x89PNG")

    # times in the reader's zone (the page's script names it in a cookie)
    alice.cookie += "; coulomb_tz=Asia%2FKolkata"  # (+05:30: never the same minutes as UTC)
    _, page = alice.get("/app/messages/" + b_id)
    t = re.search(r'<time datetime="([^"]+)" data-f=hm>([^<]+)</time>', page)
    from datetime import datetime, timedelta

    utc = datetime.fromisoformat(t.group(1))
    assert t.group(2) == (utc + timedelta(hours=5, minutes=30)).astimezone(UTC).strftime("%H:%M")


def test_circles(server):
    bs, ids = _three(server)
    a, b, c = bs["alice"], bs["bob"], bs["carol"]
    _, page = a.get("/app/")
    assert "nav class=rail" not in page and "<span>Circles</span></a>" in page  # (no circles yet)
    _, page = a.post("/app/circles/create", name="Family Trip", back="/app/circles")
    cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
    # spaces: public and each circle in a rail; the sidebar is the space's
    assert "<nav class=rail" in page and ">FT</a>" in page and "class='space pub" in page
    assert "<span class=space-title>🔒 Family Trip</span>" in page
    assert "<span class=rail-title aria-hidden=true>🔒 Family Trip</span>" in page  # (narrow: beside its square)
    assert "<title>🔒" not in page  # (the page's own title, not the space's)
    side = re.search(r"<header class='site app'[^>]*>.*?</header>", page, re.DOTALL).group(0)
    assert f"/app/circle/{cid}/members" in side and f"/app/groups/circle-{cid}" in side
    assert "Everyone" not in side and "Notifications" not in side and "People" not in side
    _, page = a.get("/app/")
    side = re.search(r"<header class='site app'[^>]*>.*?</header>", page, re.DOTALL).group(0)
    assert "Everyone" in side and "Members" not in side and "class='space pub on'" in page
    assert "title=Settings" in page and "/app/devices" not in side  # (the account's own: ⚙ in the rail)

    a.post("/app/circles/add", id=cid, pick=ids["bob"], history="1", back=f"/app/circle/{cid}/members")
    a.post("/app/post", files=[("dot.png", PNG)], text="family only", circle=cid, alt="a dot",
           back=f"/app/circle/{cid}")
    server.web.sync_all(wait=True)
    _, page = b.get("/app/")
    assert "family only" not in page and ">FT</a>" in page  # (Home is public: the circle's are in its space)
    _, page = b.get(f"/app/circle/{cid}")
    assert "family only" in page and re.search(r"class='space c\d on'", page)
    card = card_of(page, first_id(page))
    assert "Repost" not in card and f'href="/app/circle/{cid}">🔒 Family Trip' in card
    src = re.search(r'<img class="embed u-photo" src="(/app/media/[^"]+)"', card).group(1)
    assert b.get(src)[1] == PNG
    pid = first_id(page)
    b.post("/app/post", reply_to=pid, text="see you there", back=f"/app/post/{pid}")
    server.web.sync_all(wait=True)
    _, page = a.get(f"/app/post/{pid}")
    assert "see you there" in page and "<span class=space-title>🔒 Family Trip</span>" in page  # (in its space)
    _, page = c.get("/app/")
    assert "family only" not in page and "nav class=rail" not in page
    assert "Not a circle of yours" in c.get(f"/app/circle/{cid}")[1]
    _, page = b.get(f"/app/circle/{cid}/members")
    assert "2 members" in page and "Make admin" not in page  # (bob isn't an admin)

    # the circle's own chat, in its space (not among the account's chats)
    b.post("/app/groups/send", group=f"circle-{cid}", text="hi family", back=f"/app/groups/circle-{cid}")
    server.web.sync_all(wait=True)
    assert "FT<b class=dot>1</b>" in a.get("/app/")[1]  # (new in its chat: on its square)
    _, page = a.get(f"/app/groups/circle-{cid}")
    assert "hi family" in page and "chat-split alone" in page and f"href=/app/circle/{cid} title='Back'" in page
    assert "Family Trip" not in a.get("/app/messages")[1].split("<main")[1]
    a.post("/app/circles/rotation", id=cid, ms="0", back=f"/app/circle/{cid}/members")
    _, page = a.post("/app/circles/remove", id=cid, identity=ids["bob"], back=f"/app/circle/{cid}/members")
    assert "1 members" in page


def test_circle_rooms_web(server):
    """Rooms in a circle's chat (C.G.3): tabs above it, a page to make one,
    public (every member) or private (only those picked), kept in the space."""
    bs, ids = _three(server)
    a, b, c = bs["alice"], bs["bob"], bs["carol"]
    _, page = a.post("/app/circles/create", name="Family Trip", back="/app/circles")
    cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
    for who in ("bob", "carol"):
        a.post("/app/circles/add", id=cid, pick=ids[who], history="1", back=f"/app/circle/{cid}/members")
    server.web.sync_all(wait=True)
    gid = f"circle-{cid}"
    _, page = a.get(f"/app/groups/{gid}")
    assert "chat-rooms" in page and f"href='/app/groups/new-room/{gid}'>+ Room</a>" in page
    _, page = a.get(f"/app/groups/new-room/{gid}")
    assert "Create room" in page and "<span class=space-title>🔒 Family Trip</span>" in page  # (in the space)
    boxes = dict(re.findall(r"name=(who-\d+) value='([^']+)'", page))
    assert set(boxes.values()) == {ids["bob"], ids["carol"]}

    # a room every member sees
    _, page = a.post("/app/groups/new-room", group=gid, name="Planning", about="dates and tickets",
                     back=f"/app/groups/new-room/{gid}")
    rid = re.search(r"name=group value='([^']+)'", page).group(1)
    assert rid.startswith(gid + ".") and "chat-split alone" in page and "Planning" in page
    assert f"<a href='/app/groups/{rid}' class=on># Planning</a>" in page
    a.post("/app/groups/send", group=rid, text="flights on friday?", back="/app/groups/" + rid)

    # a private one: alice and bob only
    bob_box = next(k for k, v in boxes.items() if v == ids["bob"])
    _, page = a.post("/app/groups/new-room", group=gid, name="Surprise", private="1",
                     **{bob_box: ids["bob"]}, back=f"/app/groups/new-room/{gid}")
    pid = re.search(r"name=group value='([^']+)'", page).group(1)
    assert pid != gid and "# 🔒 Surprise" in page
    assert "<span class=space-title>🔒 Family Trip</span>" in page  # (still in the space)
    a.post("/app/groups/send", group=pid, text="cake for mom", back="/app/groups/" + pid)
    for _ in range(2):
        server.web.sync_all(wait=True)

    _, page = b.get(f"/app/groups/{gid}")
    assert "# Planning" in page and "# 🔒 Surprise" in page
    _, page = b.get("/app/groups/" + rid)
    assert "flights on friday?" in page
    _, page = b.get("/app/groups/" + pid)
    assert "cake for mom" in page
    assert "Surprise" not in b.get("/app/messages")[1].split("<main")[1]  # (a space's rooms stay in it)

    _, page = c.get(f"/app/groups/{gid}")
    assert "# Planning" in page and "Surprise" not in page
    assert "flights on friday?" in c.get("/app/groups/" + rid)[1]
    assert "cake for mom" not in c.get("/app/groups/" + pid)[1]

    # only in a circle's own group
    _, page = a.get(f"/app/groups/new-room/{rid}")
    assert "Rooms are made in a circle" in page


def test_one_post_of_a_page(server):
    """X-Part "#<id>": just that element of the page (a reaction asks for its post)."""
    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    alice.post("/app/post", text="first", back="/app/")
    alice.post("/app/post", text="second", back="/app/")
    _, page = alice.get("/app/")
    pid = first_id(page)
    _, headers, body = server.web.handle("POST", "/app/react", urllib.parse.urlencode(
        {"csrf": alice.csrf, "id": pid, "key": "🎉", "on": "1", "back": "/app/"}).encode(),
        {"cookie": alice.cookie, "origin": BASE.rstrip("/"), "x-part": f"#p-{pid}",
         "content-type": "application/x-www-form-urlencoded"})
    loc = headers["Location"]
    _, headers, body = server.web.handle("GET", loc, b"", {"cookie": alice.cookie, "x-part": f"#p-{pid}"})
    body = body.decode()
    assert headers.get("X-Fragment") == "1" and body.startswith(("<article", "<p class='flash"))
    assert body.count("<article") == 1 and "second" in body and "first" not in body and "🎉 1" in body
    _, headers, body = server.web.handle("GET", "/app/", b"", {"cookie": alice.cookie, "x-part": "#p-nope"})
    assert "X-Fragment" not in headers and b"<header" in body  # (not on the page: the whole page)


def test_signed_in_accounts_close_when_idle(server):
    """With no page open a while, a signed-in account is closed (its files, thread and
    memory let go); a wake-up opens it to sync and closes it again; a page opens it."""
    import os
    import time

    from coulomb_app import hosted

    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id = follow_by_name(bob, "alice")
    web = server.web
    web.sync_all(wait=True)

    def open_files():
        return len(os.listdir("/proc/self/fd"))

    now = time.time()
    web.accounts["alice"].seen = now - hosted.RESIDENT_S - 1
    web.sweep(now)
    assert "alice" not in web.accounts and "alice" in web._closed and "bob" in web.accounts
    assert any(s.name == "alice" for s in web.sessions.values())  # (still signed in)

    # a message wakes her mailbox: opened, synced, closed again
    bob.post("/app/send", identity=a_id, text="while away", back="/app/messages")
    assert web._closed["alice"]["woken"]
    web.sync_due(time.time(), wait=True)
    assert "alice" not in web.accounts and not web._closed["alice"]["woken"]
    assert web.notifier._last["alice"]["unread"] == 1  # (it counted the unread chat: a push would go)

    # her page opens it again, with the message already there
    assert "while away" in alice.get("/app/messages")[1]
    assert "alice" in web.accounts and "alice" not in web._closed

    # signing out and in again leaves nothing open behind (chat.history kept its repo alive; its items weren't closed)
    before = None
    for _ in range(4):
        alice.post("/app/logout")
        alice.post("/app/login", name="alice", password="correct horse")
        alice.get("/app/messages")
        before = before or open_files()
    assert open_files() <= before

    # signed out while closed: forgotten
    web.accounts["alice"].seen = 0
    web.sweep(time.time() + hosted.RESIDENT_S)
    assert "alice" in web._closed
    for s in [s for s in web.sessions.values() if s.name == "alice"]:
        web._end(s)
    web.sweep()
    assert "alice" not in web._closed and "alice" not in web._indexed


def test_sync_when_due_or_woken(server):
    """Accounts sync often only with a page open, else rarely; a wake-up syncs
    at once: a site they follow here changed, or their push mailbox was woken."""
    import time

    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id = follow_by_name(bob, "alice")
    server.web.sync_all(wait=True)
    web, now = server.web, time.time()
    accts = web.accounts
    assert web.sync_due(now) == []  # (just synced)
    accts["alice"].seen, accts["bob"].seen = 0, now  # (alice: no page open; bob: one open)
    for a in accts.values():
        a.synced = now - 100
    assert web.sync_due(now, wait=True) == ["bob"]  # (100 s: past the open page's 20, short of the idle 600)
    accts["alice"].synced = now - web.idle_every - 1
    assert web.sync_due(now, wait=True) == ["alice"]

    # a followed site here changes: its followers are woken (not by the clock)
    accts["bob"].seen = 0
    alice.post("/app/post", text="fresh news", back="/app/")
    assert accts["bob"].woken
    assert "bob" in web.sync_due(time.time(), wait=True)
    assert "fresh news" in bob.get("/app/")[1]

    # a message: the sender wakes the recipient's push mailbox (alice doesn't follow bob)
    accts["alice"].woken = False
    bob.post("/app/send", identity=a_id, text="psst", back="/app/messages")
    assert accts["alice"].woken and server.web._indexed["alice"][0] is not None
    web.sync_due(time.time(), wait=True)
    assert "psst" in alice.get("/app/messages")[1]


class FakeS3:
    """Just enough S3 to keep objects: PUT, GET, DELETE, DeleteObjects (path style), over
    kept-open connections (`connections`: how many were opened; `delay`: seconds each request
    takes; `fail`: requests answered 500 while true)."""

    def __init__(self):
        import re as _re
        import threading
        import time as _time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        objects = self.objects = {}
        fake = self
        self.connections, self.requests, self.delay, self.fail = 0, [], 0.0, False

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                fake.connections += 1

            def _body(self):
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _answer(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self._headers_buffer.append(b"\r\n" + body)  # (one write: no wait for a delayed ACK)
                self.flush_headers()

            def _start(self, method):
                fake.requests.append((method, self.path))
                if fake.delay:
                    _time.sleep(fake.delay)
                if fake.fail:
                    self._body()
                    self._answer(500, b"<Error>down</Error>")
                    return False
                return True

            def do_PUT(self):
                if not self._start("PUT"):
                    return
                assert self.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
                objects[self.path] = (self._body(), self.headers.get("Cache-Control"), self.headers.get("Content-Type"))
                self._answer(200)

            def do_GET(self):
                if not self._start("GET"):
                    return
                got = objects.get(self.path)
                self._answer(200 if got else 404, got[0] if got else b"")

            def do_DELETE(self):
                if not self._start("DELETE"):
                    return
                objects.pop(self.path, None)
                self._answer(204)

            def do_POST(self):  # (?delete: DeleteObjects)
                if not self._start("POST"):
                    return
                bucket = self.path.split("?")[0]
                assert self.path.endswith("?delete") and self.headers.get("Content-MD5")
                for key in _re.findall(r"<Key>([^<]+)</Key>", self._body().decode()):
                    objects.pop(f"{bucket}/{key}", None)
                self._answer(200, b"<DeleteResult/>")

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def test_sites_in_object_storage(tmp_path):
    """--sites-s3: a site's files in a bucket, read from its own address (a CDN's);
    heads and identities in the store too, everything else only in the bucket."""
    from coulomb.transport import S3Target

    s3 = FakeS3()
    server = Server(tmp_path, sites_url="https://sites.test/", bucket=S3Target(s3.url, "b", "AK", "SK", prefix="p/"))
    try:
        alice, bob = Browser(server), Browser(server)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(bob, "alice")
        alice.post("/app/post", files=[("dot.png", PNG)], text="from the bucket", alt="a dot", back="/app/")
        server.web.sync_all(wait=True)
        page = bob.get("/app/")[1]
        assert "from the bucket" in page  # (read back through the bucket)
        host, kv = server.roles["/host"], server.roles["/host"].kv
        keys = [k for k in s3.objects if k.startswith("/b/p/alice/")]
        assert "/b/p/alice/coulomb/views/mine/head.cbor" in keys and "/b/p/alice/coulomb/identity.cbor" in keys
        objs = [k for k in keys if "/coulomb/o/" in k]
        assert objs and all(kv.get("site/alice", k[len("/b/p/alice/"):]) is None for k in objs)  # (bucket only)
        assert kv.get("site/alice", "coulomb/views/mine/head.cbor") is not None  # (heads: the store too)
        assert s3.objects["/b/p/alice/coulomb/views/mine/head.cbor"][1] == "no-cache"
        assert any(s3.objects[k][0] == PNG for k in keys)  # (the image, as the site's blob)
        site = next(x for x in host.sites() if x["name"] == "alice")
        assert site["bytes"] >= sum(len(s3.objects[k][0]) for k in objs)  # (the quota counts the bucket's)
        pid = first_id(page)

        # no index pages in a bucket: a folder's address without its slash is a page sending it on
        body, _, ctype = s3.objects["/b/p/alice"]
        assert ctype.startswith("text/html") and 'url=alice/"' in body.decode()
        host._folder_redirect("alice", "notes/2026/index.html", True)
        assert 'url=2026/"' in s3.objects["/b/p/alice/notes/2026"][0].decode()
        host._folder_redirect("alice", "notes/2026/index.html", False)
        assert "/b/p/alice/notes/2026" not in s3.objects

        alice.post("/app/delete", id=pid, back="/app/")
        assert not any(k in s3.objects for k in [f"/b/p/alice/{layout_obj(pid)}"])
        assert host.drop("bob") and not any(k.startswith("/b/p/bob") for k in s3.objects)
    finally:
        server.web.stop()
        s3.srv.shutdown()


def test_a_sites_folders_without_their_slash(server):
    """The host's own sites: a folder's address without its slash (and the site's) is sent on to it,
    so its pages' relative links work; what isn't there is still not found."""
    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    alice.post("/app/post", text="hello", back="/app/")
    server.web.sync_all(wait=True)
    host = server.roles["/host"]
    status, headers, _ = host.serve("alice")
    assert status == 301 and headers["Location"] == "alice/"
    folder = "notes/2026"
    host.kv.put("site/alice", folder + "/index.html", b"<p>notes")  # (a folder of its site's own)
    status, headers, _ = host.serve("alice/" + folder)
    assert status == 301 and headers["Location"] == folder.rpartition("/")[2] + "/"
    assert host.serve("alice/" + folder + "/")[0] == 200
    assert host.serve("alice/no-such-page")[0] == 404


def layout_obj(pid: str) -> str:
    from coulomb import layout
    from coulomb.ids import parse_object

    return layout.obj(parse_object(pid))


def test_added_to_a_circle_by_someone_not_followed(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    b_id = follow_by_name(alice, "bob")  # (bob doesn't follow alice)
    server.web.sync_all(wait=True)
    _, page = alice.post("/app/circles/create", name="Family Trip", back="/app/circles")
    cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
    alice.post("/app/circles/add", id=cid, pick=b_id, history="1", back=f"/app/circle/{cid}/members")
    alice.post("/app/post", text="family only", circle=cid, back=f"/app/circle/{cid}")
    server.web.sync_all(wait=True)
    _, page = bob.get("/app/circles")
    assert "Family Trip" in page and "Join" in page and "alice" in page
    assert "Circles</span> <b class=dot>1</b>" in bob.get("/app/")[1]
    who = re.search(r"action=/app/circles/join.*?name=id value='([0-9a-f]{32})'", page, re.DOTALL).group(1)
    bob.post("/app/circles/join", id=who, back="/app/circles")
    server.web.sync_all(wait=True)
    _, page = bob.get(f"/app/circle/{cid}")
    assert "family only" in page
    _, page = bob.get("/app/circles")
    assert "action=/app/circles/join" not in page


def test_mention_someone_on_this_server(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    bob.post("/app/post", text="hello @alice")  # (not followed: a site on this server)
    _, page = bob.get("/app/")
    ident = server.web.accounts["alice"].identity
    assert f'<a class="mention h-card u-url" href="/app/people/{ident}">@alice</a>' in page


def test_what_cant_be_undone_is_asked_first(server):
    """A form with data-confirm is asked about first (app.js); reversible ones aren't."""
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.post("/app/post", text="to be deleted")
    card = card_of(page, first_id(page))
    assert re.search(r"<form method=post action=/app/delete class=inline data-confirm='Delete this post\?'>", card)
    assert not re.search(r"action=/app/(repost|react)[^>]*data-confirm", card)

    bob.post("/app/signup", name="bob", password="battery staple")
    ident = follow_by_name(bob, "alice")
    _, page = bob.get("/app/people/" + ident)
    assert "action=/app/unfollow class=inline>" in page  # (following again is one click)
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=ident, text="oops", back="/app/messages")
    _, page = bob.get("/app/messages/" + ident)
    menu = re.search(r"<a class=more href='(/app/menu/[^']+)'", page).group(1).replace("&amp;", "&")
    assert "data-confirm='Delete this message for everyone?'" in bob.get(menu)[1]
    bob.post("/app/groups/new", name="g", **{"who-1": ident}, back="/app/messages")
    gid = server.web.accounts["bob"].last_group
    _, page = bob.get("/app/info/group/" + urllib.parse.quote(gid))
    assert "data-confirm='Leave this group?'" in page and "data-confirm='Remove alice from the group?'" in page


def test_moving_to_a_new_server_with_archives(tmp_path):
    """Export on one server, import on another (a new version's): bob moves
    first, so his reply to alice and his follow wait until she moves too."""
    old = Server(tmp_path / "old")
    try:
        alice, bob = Browser(old), Browser(old)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        alice.post("/app/post", text="from the old server")
        _, page = alice.get("/app/")
        pid = first_id(page)
        bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
        follow_by_name(bob, "alice")
        old.web.sync_all(wait=True)
        bob.post("/app/post", text="bob replies", reply_to=pid, back="/app/post/" + pid)
        _, page = alice.get("/app/settings/archive")
        assert "Download archive" in page and "Import" in page
        status, a_file = alice.post("/app/archive/export", passphrase="moving day")
        assert status == 200 and isinstance(a_file, bytes) and b"from the old server" not in a_file
        _, b_file = bob.post("/app/archive/export", passphrase="moving day")
        _, page = bob.post("/app/archive/export", passphrase="short")
        assert "at least 8" in page
    finally:
        old.web.stop()

    new = Server(tmp_path / "new")
    try:
        alice, bob = Browser(new), Browser(new)
        bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
        _, page = bob.post("/app/archive/import", passphrase="wrong one", back="/app/settings/archive",
                           files=[("bob.archive", b_file, "archive")])
        assert "wrong passphrase" in page
        _, page = bob.post("/app/archive/import", passphrase="moving day", back="/app/settings/archive",
                           files=[("bob.archive", b_file, "archive")])
        assert "Imported: 1 posts." in page and "Waiting for people to move here: 2" in page
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        _, page = alice.post("/app/archive/import", passphrase="moving day", back="/app/settings/archive",
                             files=[("alice.archive", a_file, "archive")])
        assert "Imported: 1 posts." in page
        _, page = alice.get("/app/")
        new_pid = first_id(page)
        assert "from the old server" in page and new_pid != pid
        _, page = bob.get("/app/settings/archive")  # (bob's waiting links: alice is here now)
        assert "Waiting for people" not in page
        new.web.sync_all(wait=True)
        _, page = bob.get("/app/post/" + new_pid)
        assert "from the old server" in page, page[-3000:]
        assert "bob replies" in page
    finally:
        new.web.stop()


def test_an_export_in_parts(tmp_path, monkeypatch):
    """An export over archive.PART_MAX downloads in parts; they're imported one at a time, in
    any order, and a wrong passphrase at the end leaves them for another try."""
    from coulomb.codec import decode
    from coulomb_app import archive

    monkeypatch.setattr(archive, "PART_MAX", 256)
    old = Server(tmp_path / "old")
    try:
        alice = Browser(old)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        alice.post("/app/post", text="from the old server", alt="a red dot", files=[("dot.png", PNG)])
        _, page = alice.post("/app/archive/export", passphrase="moving day")
        n = int(re.search(r"In (\d+) parts", page).group(1))
        assert n > 1
        parts = [alice.post("/app/archive/export/part", k=str(k))[1] for k in range(1, n + 1)]
        assert all(decode(p)["kind"] == "export" for p in parts)
    finally:
        old.web.stop()
    new = Server(tmp_path / "new")
    try:
        alice = Browser(new)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        for p in reversed(parts[1:]):
            _, page = alice.post("/app/archive/import", passphrase="moving day", back="/app/settings/archive",
                                 files=[("a.part", p, "archive")])
        assert f"{n - 1} of {n} parts here" in page
        _, page = alice.post("/app/archive/import", passphrase="wrong one", back="/app/settings/archive",
                             files=[("a.part", parts[0], "archive")])
        assert "wrong passphrase" in page
        _, page = alice.post("/app/archive/import", passphrase="moving day", back="/app/settings/archive")
        assert "Imported: 1 posts." in page
        assert not list((tmp_path / "new" / "web" / "alice" / archive.IMPORTS).iterdir())
        _, page = alice.get("/app/")
        assert "from the old server" in page
    finally:
        new.web.stop()


def test_a_deep_move_makes_its_site_parts_in_the_background(tmp_path, monkeypatch):
    from coulomb_app import archive

    monkeypatch.setattr(archive, "PART_MAX", 4096)
    old = Server(tmp_path / "old", public="http://localhost:8101/")
    old.web.background = True  # (as a server: the parts are made on a thread of their own)
    alice = Browser(old)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    alice.post("/app/post", text="with a picture", files=[("dot.png", PNG)])
    old.web.sync_all(wait=True)
    _, page = alice.post("/app/move/away", depth="deep")
    t = re.search(r"name=t value='([^']+)'", page).group(1)
    old.web.moves._started["alice"].join()
    _, page = Browser(old).post("/app/moved", name="alice", t=t, get="status")
    assert re.search(r"name=get value=home-\d+", page) and "Making them" not in page
    old.web.stop()


def _identity(b):
    b.get("/app/")
    sess = b.server.web._session({"cookie": b.cookie})
    return b.server.web.accounts[sess.name].identity


def test_renaming_an_account(server):
    """The same identity, under a new name: its old name still serves the
    site, and signs in; the new address is the primary one."""
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
    alice.post("/app/post", text="before the rename")
    follow_by_name(bob, "alice")
    who = _identity(alice)
    _, page = alice.post("/app/move/rename", name="alicia", back="/app/settings/archive")
    assert "You&#x27;re alicia now." in page
    alice.post("/app/post", text="after the rename")
    server.web.sync_all(wait=True)
    assert _identity(alice) == who
    for name in ("alice", "alicia"):
        assert b"after the rename" in respond(server.roles, "GET", f"/s/{name}/")[2]
    acct = server.web.accounts["alicia"]
    assert acct.run(lambda: acct.p.repo.authority.locations) == [BASE + "s/alicia/", BASE + "s/alice/"]
    _, page = bob.get("/app/")
    assert "after the rename" in page
    again = Browser(server)
    _, page = again.post("/app/login", name="alice", password="correct horse")  # (the old name finds it)
    assert "after the rename" in again.get("/app/")[1]
    _, page = Browser(server).post("/app/signup", name="alice", password="another password")
    assert "taken" in page
    _, page = alice.post("/app/move/rename", name="bob", back="/app/settings/archive")
    assert "bob is taken." in page


def test_moving_to_another_server(tmp_path):
    """The account's folder as it is: the same identity on the new server,
    signing in with the same password; its new site is the primary address."""
    old = Server(tmp_path / "old", public="http://localhost:8101/")
    try:
        alice, bob = Browser(old), Browser(old)
        bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        alice.post("/app/post", text="from the old server")
        who = _identity(alice)
        status, h, data = respond(old.roles, "POST", "/app/move/away", urllib.parse.urlencode(
            {"csrf": alice.csrf}).encode(), {"cookie": alice.cookie, "origin": "http://localhost:8101",
                                             "content-type": "application/x-www-form-urlencoded"}, old.web)
        assert status == 200 and "alice.account" in h["Content-Disposition"]
        _, page = Browser(old).post("/app/login", name="alice", password="correct horse")
        assert "This account moved to another server." in page
    finally:
        old.web.stop()

    new = Server(tmp_path / "new", public="http://localhost:8102/")
    try:
        alice = Browser(new)
        _, page = alice.post("/app/move-in", name="alice", files=[("alice.account", data, "account")])
        assert "data-kdf=open" in page and "Moving here as alice" in page
        token = re.search(r"name=token value='([^']+)'", page).group(1)
        _, page = alice.post("/app/move-in/open", token=token, old="not it")
        assert "That isn&#x27;t its password." in page
        _, page = alice.post("/app/move-in/open", token=token, old="correct horse")
        assert "Moved here." in page
        assert _identity(alice) == who and "from the old server" in alice.get("/app/")[1]
        acct = new.web.accounts["alice"]
        locs, dests = acct.run(lambda: (acct.p.repo.authority.locations, acct.p.destinations()))
        assert locs == ["http://localhost:8102/s/alice/", "http://localhost:8101/s/alice/"]
        assert [(d["url"], d["home"], d["required"]) for d in dests] == [
            ("http://localhost:8101/host/", False, False), ("http://localhost:8102/host/", True, True)]
        alice.post("/app/post", text="from the new server")
        new.web.sync_all(wait=True)
        assert b"from the new server" in respond(new.roles, "GET", "/s/alice/")[2]
        again = Browser(new)
        again.post("/app/login", name="alice", password="correct horse")
        assert "from the new server" in again.get("/app/")[1]
    finally:
        new.web.stop()


class _Via:
    """The new server's way to the old one's sites (`up`: or it doesn't answer)."""

    def __init__(self, old, base):
        self.old, self.base, self.up, self.log = old, base, True, []

    def get(self, url, mutable=False):
        if not self.up:
            raise OSError("no answer")
        if not url.startswith(self.base):
            return None
        status, _, out = respond(self.old.roles, "GET", "/" + urllib.parse.unquote(url[len(self.base):].split("?")[0]))
        return out if status == 200 else None


def _moved_from(tmp_path, monkeypatch=None, part_max=None, depth="shallow"):
    """alice, with a picture, moved away from an old server: (old server, the file's response, the
    paths its site kept for it)."""
    from coulomb_app import archive

    if part_max:
        monkeypatch.setattr(archive, "PART_MAX", part_max)
    old = Server(tmp_path / "old", public="http://localhost:8101/")
    alice = Browser(old)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    alice.post("/app/post", text="with a picture", alt="a red dot", files=[("dot.png", PNG)])
    for i in range(3):
        alice.post("/app/post", text=f"post {i}")
    old.web.sync_all(wait=True)
    folder = tmp_path / "old" / "web" / "alice"
    kept = {r: archive.at_home(folder / r / "index.sqlite") for r in archive.repositories(folder)}
    assert any(p.startswith("coulomb/o/") for ps in kept.values() for p in ps)  # (the picture: at its site)
    got = respond(old.roles, "POST", "/app/move/away", urllib.parse.urlencode(
        {"csrf": alice.csrf, "depth": depth}).encode(),
                  {"cookie": alice.cookie, "origin": "http://localhost:8101",
                   "content-type": "application/x-www-form-urlencoded"}, old.web)
    old.web.stop()
    return old, got, kept


def _move_in(new, data, name="alice"):
    alice = Browser(new)
    _, page = alice.post("/app/move-in", name=name, files=[(f"{name}.account", data, "account")])
    token = re.search(r"name=token value='([^']+)'", page).group(1)
    _, page = alice.post("/app/move-in/open", token=token, old="correct horse")
    assert "Moved here." in page
    return alice


def test_a_move_copies_the_site_from_where_it_was(tmp_path):
    """The file leaves out what the old site has (the picture, pages, packs): the new server
    reads those from there as they're needed, and copies them all in the background."""
    old, (status, _h, data), kept = _moved_from(tmp_path)
    assert status == 200 and PNG not in bytes(data)
    new = Server(tmp_path / "new", public="http://localhost:8102/")
    try:
        new.web.fetcher.http = _Via(old, "http://localhost:8101/")
        alice = _move_in(new, data)
        st = new.web.moves.moving("alice")
        assert st is not None and st["total"] == sum(len(p) for p in kept.values())
        _, page = alice.get("/app/")
        m = re.search(r'<img class="embed u-photo" src="([^"]+)" alt="a red dot"', page)
        assert m and alice.get(m.group(1))[1] == PNG  # (read from the old site, before it's copied)
        assert "copied from where it was" in alice.get("/app/settings/archive")[1]
        new.web.sync_all(wait=True)
        assert new.web.moves.moving("alice") is None
        host = new.web.host
        assert all(host.has_file(host.resolve("alice"), p) for ps in kept.values() for p in ps)
        assert "copied from where it was" not in alice.get("/app/settings/archive")[1]
        alice.post("/app/post", text="from the new server")
        new.web.sync_all(wait=True)
        assert b"from the new server" in respond(new.roles, "GET", "/s/alice/")[2]
    finally:
        new.web.stop()


def test_a_move_from_a_site_gone_takes_its_parts(tmp_path, monkeypatch):
    """The old server can't be reached: its site's files come in parts (any order, a file
    in pieces across them), and its file too, each part uploaded on its own."""
    from coulomb.codec import decode
    from coulomb_app import archive

    old, (status, h, page), kept = _moved_from(tmp_path, monkeypatch, part_max=4096)
    page = page.decode()
    assert status == 200 and "Its file, in " in page and "Set-Cookie" in h
    t = re.search(r"name=t value='([^']+)'", page).group(1)
    n = int(re.search(r"Its file, in (\d+) parts", page).group(1))

    def get(what):
        return respond(old.roles, "POST", "/app/moved", urllib.parse.urlencode(
            {"name": "alice", "t": t, "get": what}).encode(),
            {"origin": "http://localhost:8101", "content-type": "application/x-www-form-urlencoded"}, old.web)

    pieces = [get(f"account-{k}")[2] for k in range(1, n + 1)]
    assert all(decode(p)["kind"] == "account" for p in pieces)
    page = get("make")[2].decode()
    homes = [get(f"home-{k}")[2] for k in range(1, len(re.findall(r"name=get value=home-", page)) + 1)]
    assert len(homes) > 1 and any(e[2] or e[3] > len(e[4]) for h_ in homes for e in decode(h_)["entries"])
    assert get("home-1")[2] == homes[0]  # (made once)
    status, _, out = respond(old.roles, "POST", "/app/moved", urllib.parse.urlencode(
        {"name": "alice", "t": "not it", "get": "account-1"}).encode(),
        {"origin": "http://localhost:8101", "content-type": "application/x-www-form-urlencoded"}, old.web)
    assert b"sign in again" in out

    new = Server(tmp_path / "new", public="http://localhost:8102/")
    try:
        via = new.web.fetcher.http = _Via(old, "http://localhost:8101/")
        via.up = False
        alice = Browser(new)
        _, page = alice.post("/app/move-in", name="alice", files=[("p1", pieces[0], "account")])
        assert f"Its file: 1 of {n} parts." in page
        token = re.search(r"name=token value='([^']+)'", page).group(1)
        for p in reversed(pieces[1:]):
            _, page = alice.post("/app/move-in", token=token, files=[("p", p, "account")])
        _, page = alice.post("/app/move-in/open", token=token, old="correct horse")
        assert "Moved here." in page
        new.web.sync_all(wait=True)
        st = new.web.moves.moving("alice")
        assert st is not None and st["missing"]
        _, page = alice.get("/app/settings/archive")
        assert "couldn't be" in page and "Download and move" not in page
        _, page = alice.post("/app/move/parts", files=[("x", pieces[0], "part")])
        assert "isn&#x27;t a part of this account" in page
        for h_ in reversed(homes):
            alice.post("/app/move/parts", files=[("h", h_, "part")])
        assert new.web.moves.moving("alice") is None
        host = new.web.host
        assert all(host.has_file(host.resolve("alice"), p) for ps in kept.values() for p in ps)
        assert not (tmp_path / "new" / "web" / "alice" / archive.PARTS_IN).exists()
        _, page = alice.get("/app/")
        m = re.search(r'<img class="embed u-photo" src="([^"]+)" alt="a red dot"', page)
        assert m and alice.get(m.group(1))[1] == PNG
    finally:
        new.web.stop()


def test_a_deep_move_carries_everything_in_parts(tmp_path, monkeypatch):
    """A deep move: the account's file and its site's files, all in parts at once; on the new
    server, all of them before the password, in any order, and nothing read from the old site."""
    import random

    old, (status, _h, page), kept = _moved_from(tmp_path, monkeypatch, part_max=4096, depth="deep")
    page = page.decode()
    assert status == 200 and "<h2>Its site's files</h2>" in page
    t = re.search(r"name=t value='([^']+)'", page).group(1)
    wanted = re.findall(r"name=get value=((?:account|home)-\d+)", page)
    assert any(w.startswith("home-") for w in wanted) and any(w.startswith("account-") for w in wanted)
    parts = [respond(old.roles, "POST", "/app/moved", urllib.parse.urlencode(
        {"name": "alice", "t": t, "get": w}).encode(),
        {"origin": "http://localhost:8101", "content-type": "application/x-www-form-urlencoded"}, old.web)[2]
        for w in wanted]
    random.Random(7).shuffle(parts)
    new = Server(tmp_path / "new", public="http://localhost:8102/")
    try:
        new.web.fetcher.http = _Via(old, "http://localhost:8101/")
        new.web.fetcher.http.up = False
        alice = Browser(new)
        _, page = alice.post("/app/move-in", name="alice", files=[("p", parts[0], "account")])
        token = re.search(r"name=token value='([^']+)'", page).group(1)
        for p in parts[1:]:
            _, page = alice.post("/app/move-in", token=token, files=[("p", p, "account")])
        assert "Its site's files: " in page and "data-kdf=open" in page
        _, page = alice.post("/app/move-in/open", token=token, old="correct horse")
        assert "Moved here." in page
        host = new.web.host
        assert all(host.has_file(host.resolve("alice"), p) for ps in kept.values() for p in ps)
        new.web.sync_all(wait=True)
        assert new.web.moves.moving("alice") is None
        _, page = alice.get("/app/")
        m = re.search(r'<img class="embed u-photo" src="([^"]+)" alt="a red dot"', page)
        assert m and alice.get(m.group(1))[1] == PNG
    finally:
        new.web.stop()


def test_a_site_file_from_elsewhere_is_what_its_name_says():
    from coulomb import layout
    from coulomb.ids import object_id
    from coulomb.pack import make_pack, pack_path
    from coulomb_app import archive

    owner = b"\x01" + bytes(32)
    oid = object_id(owner, "blob", PNG)
    assert archive.checks_out(layout.obj(oid), PNG, owner)
    assert not archive.checks_out(layout.obj(oid), PNG + b"x", owner)
    d, pack = make_pack([("record", b"r")])
    assert archive.checks_out(pack_path(d), pack, owner) and not archive.checks_out(pack_path(d), b"x", owner)
    assert archive.checks_out("index.html", b"anything", owner)  # (pages: taken)
    assert not archive.checks_out("coulomb/n/aa/bb", b"x", owner)


def test_an_older_version_s_account_moves_at_sign_in(tmp_path):
    """A folder an older version left (a restored backup): at sign-in, that
    version opens it (the server's archive opener), and a new account takes
    its name, holding what it had."""
    import sys

    from coulomb_app import archive

    srv = Server(tmp_path)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        alice.post("/app/post", text="kept across versions")
        who = _identity(alice)
        srv.restart()
        (tmp_path / "web" / "alice" / archive.FORMAT_FILE).write_text("coulomb-account@0")
        alice = Browser(srv)
        _, page = alice.post("/app/login", name="alice", password="correct horse")
        assert "Couldn&#x27;t open this account" in page and "needs the version of coulomb" in page
        srv.web.archive_opener = [sys.executable, "-m", "coulomb_app.cli"]
        _, page = alice.post("/app/login", name="alice", password="correct horse")
        assert "<pre class=key>" in page  # (a new identity: its recovery words)
        assert _identity(alice) != who
        assert "kept across versions" in alice.get("/app/")[1]
        assert list((tmp_path / "web" / "_old").iterdir())  # (the old folder, put aside)
        srv.web.sync_all(wait=True)
        assert b"kept across versions" in respond(srv.roles, "GET", "/s/alice/")[2]
        again = Browser(srv)
        again.post("/app/login", name="alice", password="correct horse")
        assert "kept across versions" in again.get("/app/")[1]
    finally:
        srv.web.stop()


def test_an_older_version_s_account_moves_in_from_another_server(tmp_path):
    import sys

    from coulomb.codec import decode, encode
    from coulomb_app import archive

    old = Server(tmp_path / "old")
    try:
        alice = Browser(old)
        alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
        alice.post("/app/post", text="from an older version")
        old.web.stop()
        outer = decode(archive.keyless(tmp_path / "old" / "web" / "alice", "alice",
                                        lambda iid, path: old.web.host.own_file("alice", iid, path)))
    finally:
        old.web.stop()
    content = decode(outer["plain"])
    content["account"]["data_format"] = "coulomb-account@0"
    data = encode({**outer, "plain": encode(content)})
    new = Server(tmp_path / "new")
    new.web.archive_opener = [sys.executable, "-m", "coulomb_app.cli"]
    try:
        alice = Browser(new)
        _, page = alice.post("/app/move-in", name="alicia", files=[("a.account", data, "account")])
        token = re.search(r"name=token value='([^']+)'", page).group(1)
        _, page = alice.post("/app/move-in/open", token=token, old="correct horse")
        assert "<pre class=key>" in page  # (a new identity)
        assert "from an older version" in alice.get("/app/")[1]
    finally:
        new.web.stop()


def test_a_renamed_site_answers_to_every_name_it_had(server):
    host = server.web.host
    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    host.rename("alice", "alicia")
    host.rename("alicia", "ali")
    assert {s["name"] for s in host.sites()} == {"ali"} and host.resolve("alicia") == "alice"
    assert host.taken("alicia") and host.taken("alice")
    with pytest.raises(ValueError, match="taken"):
        host.invite("alicia")
    host.rename("ali", "alice")  # (back to the first)
    assert {s["name"] for s in host.sites()} == {"alice"} and host.resolve("ali") == "alice"
    assert host.drop("ali") and not host.taken("alicia") and not host.taken("alice")


def test_sharing_a_link_to_the_app(server):
    """The app as a share target (Android): what's shared lands on its link's page, the rest of
    its text in the post box, signed in first if need be; nothing without a link."""
    import json as _json

    from coulomb_app.hosted import shared

    m = _json.loads(Browser(server).get("/app/manifest.webmanifest")[1])
    assert m["share_target"] == {"action": "/app/share", "method": "GET",
                                 "params": {"title": "title", "text": "text", "url": "url"}}
    assert shared({"title": "A page", "url": "https://example.com/a", "text": "so good"}) == \
        "/app/link?u=https%3A%2F%2Fexample.com%2Fa&t=so+good"
    assert shared({"title": "A page", "text": "Look: https://example.com/a?x=1."}) == \
        "/app/link?u=https%3A%2F%2Fexample.com%2Fa%3Fx%3D1&t=Look%3A"
    assert shared({"text": "https://example.com/"}) == "/app/link?u=https%3A%2F%2Fexample.com%2F"
    assert shared({"text": "no link here", "url": "javascript:alert(1)"}) is None
    assert shared({"title": "A  page", "text": "A page — https://example.com/a"}) == \
        "/app/link?u=https%3A%2F%2Fexample.com%2Fa"  # (only the title: the card shows it)
    assert shared({"url": "https://t.example/x", "as": "reply"}, lambda u: "https://example.com/a") == \
        "/app/link?u=https%3A%2F%2Fexample.com%2Fa&as=reply"

    a = Browser(server)
    a.post("/app/signup", name="sharer", password="12345678")
    q = urllib.parse.urlencode({"title": "A page", "text": "Look at this https://example.com/a"})
    _, page = a.get("/app/share?" + q)
    assert ">Look at this</textarea>" in page and "example.com/a" in page and "action=/app/post" in page
    _, page = a.get("/app/share?text=nothing")
    assert "no link in what was shared" in page

    a.post("/app/logout")
    _, page = a.get("/app/share?" + q)  # (signed out: signed in, then there)
    assert "name=next value='/app/link?u=https%3A%2F%2Fexample.com%2Fa&amp;t=Look+at+this'" in page
    _, page = a.post("/app/login", name="sharer", password="wrong", next="/app/link?u=x")
    assert "name=next value='/app/link?u=x'" in page  # (kept through a wrong try)
    _, page = a.post("/app/login", name="sharer", password="12345678",
                     next="/app/link?u=https%3A%2F%2Fexample.com%2Fa&t=Look+at+this")
    assert ">Look at this</textarea>" in page
    a.post("/app/logout")
    for bad in ("https://evil.example/", "//evil.example/", "/app//evil.example", "/app/\\evil"):
        a.post("/app/login", name="sharer", password="12345678", next=bad)
        assert a.last and "Sign out" in a.last and "<textarea name=text" in a.last  # (home, not there)
        a.post("/app/logout")


def test_the_front_end_installs_as_an_app(server, tmp_path):
    """A manifest, icons, a service worker on every server, and an offline
    page: what it keeps is hashed files and that page, never a page itself."""
    import json as _json
    import struct

    a = Browser(server)
    _, page = a.get("/app/")
    assert "<link rel=manifest href=/app/manifest.webmanifest crossorigin=use-credentials>" in page and "apple-touch-icon" in page
    _, headers, _ = respond(server.roles, "GET", "/app/", b"", {}, server.web)
    assert "manifest-src 'self'" in headers.get("Content-Security-Policy", "")
    status, data = a.get("/app/manifest.webmanifest")
    m = _json.loads(data)
    assert status == 200 and m["start_url"] == "/app/" and m["display"] == "standalone"
    assert {"maskable", "any"} <= {i["purpose"] for i in m["icons"]}
    for i in m["icons"] + [{"src": "/app/icon-180.png", "sizes": "180x180"}]:
        status, png = a.get(i["src"])
        side = int(i["sizes"].split("x")[0])
        assert status == 200 and png[:8] == b"\x89PNG\r\n\x1a\n" and struct.unpack(">II", png[16:24]) == (side, side)
    # each projection is an app of its own: its manifest on its pages, opening at its page, its icons
    every = Server(tmp_path / "every", apps=("social", "chat", "gallery"))
    b = Browser(every)
    b.post("/app/signup", name="installer", password="12345678")
    seen = set()
    for path, app, start in (("/app/", "", "/app/"), ("/app/messages", "-chat", "/app/messages"),
                             ("/app/gallery", "-gallery", "/app/gallery")):
        _, page = b.get(path)
        assert f"<link rel=manifest href=/app/manifest{app}.webmanifest crossorigin=use-credentials>" in page, path
        assert f"<link rel=apple-touch-icon href=/app/icon{app}-180.png>" in page, path
        m = _json.loads(b.get(f"/app/manifest{app}.webmanifest")[1])
        assert m["start_url"] == start and m["scope"] == "/app/" and "id" not in m  # (its id: where it opens)
        assert ("share_target" in m) == (app == "")  # (sharing makes a post: the social app's)
        for i in m["icons"]:
            status, png = b.get(i["src"])
            assert status == 200 and png[:8] == b"\x89PNG\r\n\x1a\n" and i["src"].startswith(f"/app/icon{app}-")
            seen.add(png)
    assert len(seen) == 6 and len({_json.loads(b.get(f"/app/manifest{x}.webmanifest")[1])["name"]
                                   for x in ("", "-chat", "-gallery")}) == 3
    every.web.stop()
    status, sw = a.get("/app/sw.js")  # (without browser devices too)
    sw = sw.decode() if isinstance(sw, bytes) else sw
    style = re.search(r"/app/style\.css\?v=\w+", page).group(0)
    assert status == 200 and sw.startswith(f'const PRECACHE = ["/app/offline", "{style}"];')
    status, off = a.get("/app/offline")
    assert status == 200 and "You're offline" in (off.decode() if isinstance(off, bytes) else off) and style in str(off)


def test_each_image_has_its_own_alt_text(server):
    """The compose forms' picker (app.js): a button, a list it fills, and alt0, alt1, ... per image."""
    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.get("/app/")
    assert "class=add-pics" in page and "class=pic-list" in page and "<summary>Images" not in page
    _, page = alice.post("/app/post", text="two pictures", alt0="first dot", alt1="second dot",
                         files=[("a.png", PNG), ("b.png", PNG)])
    assert 'alt="first dot"' in page and 'alt="second dot"' in page


def test_notifications_in_the_browser(server):
    """A browser turns them on (its push endpoint); something new after a
    sync pushes to it, and its service worker asks what (web_notify)."""
    sent = []
    server.roles["/push"].platforms["webpush"].request = \
        lambda method, url, headers, body, timeout: (sent.append((url, headers)), (201, b""))[1]
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    _, page = alice.get("/app/settings/app")
    assert "data-install" in page and "data-push='" in page and "Turn on in this browser" in page
    _, page = alice.post("/app/notify/on", endpoint="http://not-https.example/x", back="/app/settings/app")
    assert "can&#x27;t get notifications" in page or "can't get notifications" in page
    alice.post("/app/notify/on", endpoint="https://push.example/alice-1", back="/app/settings/app")
    _, page = alice.get("/app/settings/app")
    assert "Browsers getting them: 1" in page
    assert json.loads(alice.get("/app/notify/what")[1]) == {}

    # a test: pushed now, and its notification says so (once)
    _, page = alice.post("/app/notify/test", endpoint="https://push.example/alice-1", back="/app/settings/app")
    assert "Test sent." in page and "data-push-test" in page
    assert [u for u, _ in sent] == ["https://push.example/alice-1"]
    assert json.loads(alice.get("/app/notify/what")[1])["test"] is True
    assert json.loads(alice.get("/app/notify/what")[1]) == {}
    _, page = alice.post("/app/notify/test", endpoint="https://push.example/elsewhere", back="/app/settings/app")
    assert "no notifications on for this browser" in page and len(sent) == 1
    _, page = alice.post("/app/notify/test", endpoint="https://push.example/alice-1", back="/app/settings/app")
    assert "wait half a minute" in page and len(sent) == 1  # (one test per browser every 30 s)
    server.web.notifier._tested.clear()
    push = server.roles["/push"].platforms["webpush"]
    real, push.request = push.request, lambda *a: (401, b"bad VAPID")
    _, page = alice.post("/app/notify/test", endpoint="https://push.example/alice-1", back="/app/settings/app")
    assert "didn&#x27;t take it: web push: HTTP 401" in page or "didn't take it: web push: HTTP 401" in page
    push.request = real
    sent.clear()

    bob.post("/app/send", identity=a_id, text="lunch?", back="/app/messages/" + a_id)
    server.web.sync_all(wait=True)
    assert [u for u, _ in sent] == ["https://push.example/alice-1"] and sent[0][1]["Authorization"].startswith("vapid ")
    what = json.loads(alice.get("/app/notify/what")[1])
    chat = "/app/messages/" + urllib.parse.quote(b_id)
    assert what == {"title": "New message", "body": "1 unread chat", "url": chat}  # (by default: no more)
    server.web.sync_all(wait=True)  # (nothing more: no push again)
    assert len(sent) == 1
    _, page = alice.get("/app/settings/chat")
    assert "<option value=none selected>" in page
    alice.post("/app/chat/previews", mode="who", back="/app/settings/chat")
    bob_name = json.loads(alice.get("/app/notify/what")[1])["title"]
    assert bob_name not in ("New message", "") and b"lunch" not in alice.get("/app/notify/what")[1]
    alice.post("/app/chat/previews", mode="text", back="/app/settings/chat")
    assert json.loads(alice.get("/app/notify/what")[1]) == {"title": bob_name, "body": "lunch?", "url": chat}
    alice.post("/app/chat/previews", mode="none", back="/app/settings/chat")

    server.roles["/push"].platforms["webpush"].request = lambda *a: (410, b"")  # (the browser unsubscribed)
    bob.post("/app/send", identity=a_id, text="still there?", back="/app/messages/" + a_id)
    _, page = alice.get("/app/messages")  # (read: fewer unread)
    server.web.sync_all(wait=True)
    alice.get("/app/messages/" + b_id)
    server.web.sync_all(wait=True)
    bob.post("/app/send", identity=a_id, text="hello?", back="/app/messages/" + a_id)
    server.web.sync_all(wait=True)
    _, page = alice.get("/app/settings/app")
    assert "Browsers getting them" not in page  # (gone: taken off)
    alice.post("/app/notify/on", endpoint="https://push.example/alice-2", back="/app/settings/app")
    alice.post("/app/notify/off", back="/app/settings/app")  # (every browser)
    assert server.web.notifier.endpoints("alice") == []


def test_gallery_notifications_in_the_browser(tmp_path):
    """Something new in the gallery (a comment on my picture post) pushes too, and the
    notification says it's the gallery's, linking to its notifications."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        sent = []
        s.roles["/push"].platforms["webpush"].request = \
            lambda method, url, headers, body, timeout: (sent.append(url), (201, b""))[1]
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(bob, "alice")
        follow_by_name(alice, "bob")
        s.web.sync_all(wait=True)
        alice.post("/app/notify/on", endpoint="https://push.example/alice-1", back="/app/settings/app")
        _, page = alice.post("/app/gallery/post", text="a dot", alt="the dot", files=[("d.png", PNG)])
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        s.web.sync_all(wait=True)
        assert sent == []
        bob.post("/app/gallery/comment", on=pid, text="nice", back="/app/gallery/p/" + pid)
        s.web.sync_all(wait=True)
        assert sent == ["https://push.example/alice-1"]
        assert json.loads(alice.get("/app/notify/what")[1]) == {
            "title": "Gallery", "body": "1 new", "url": "/app/gallery/notifications"}
        s.web.sync_all(wait=True)  # (nothing more: no push again)
        assert len(sent) == 1
        alice.get("/app/gallery/notifications")
        assert json.loads(alice.get("/app/notify/what")[1]) == {}
    finally:
        s.web.stop()


def test_the_menu_marks_this_page(server):
    """Each link in the menu is an icon and its name; the one for this page is marked (the
    longest that leads to it; Home only itself)."""
    a = Browser(server)
    a.post("/app/signup", name="alice", password="correct horse")
    _, page = a.get("/app/")
    assert "<a href=/app/ aria-current=page title='Home' data-key=home><svg" in page and page.count("aria-current") == 1
    _, page = a.get("/app/settings/app")
    assert "<a href=/app/settings aria-current=page " in page and "<a href=/app/ aria-current" not in page
    _, page = a.get("/app/people")
    assert "<a href=/app/people aria-current=page title='People' data-key=people>" in page and page.count("aria-current") == 1


def test_the_site_front_page_shows_replies(server, monkeypatch):
    """The published site's list pages show each post with its newest replies under it, as the
    app's feed does: followed people's and the owner's, nested; the rest behind a link to the
    post's page; a reply under a post there isn't listed again on its own."""
    from microblog import views

    # (pages end where a key's hash says, about one in 16: all of these on one page)
    monkeypatch.setattr(views.make_engine, "__defaults__", (1 << 16,))
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", display="Alice", password="correct horse")
    bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
    follow_by_name(alice, "bob")
    follow_by_name(bob, "alice")
    alice.post("/app/post", text="hello world", back="/app/")
    pid = first_id(alice.get("/app/")[1])
    server.web.sync_all(wait=True)
    for i in range(4):
        bob.post("/app/post", text=f"bob reply {i}", reply_to=pid, back="/app/")
    server.web.sync_all(wait=True)
    _, page = alice.get("/app/post/" + pid)
    last = re.findall(r'id="p-([^"]+)"', page.split("class=tree>")[1])
    newest = next(c for c in last if "bob reply 3" in card_of(page, c))
    alice.post("/app/post", text="alice answers", reply_to=newest, back="/app/")
    server.web.sync_all(wait=True)
    home = respond(server.roles, "GET", "/s/alice/")[2].decode()
    thread = home.split(f'id="t-{pid}"')[1]
    for i in (1, 2, 3):
        assert f"bob reply {i}" in thread  # (the newest three)
    assert "bob reply 0" not in home and "1 more reply" in thread and "post/" in thread
    assert "alice answers" in thread and home.count("alice answers") == 1  # (under bob's, not again on its own)
    assert "<details class=branch open>" in thread


def test_sent_again_from_the_outbox(tmp_path):
    """A post or message sent again from the browser's outbox (app.js: its answer was lost) is
    done once: the server keeps the ids it has done (client_id)."""
    srv = Server(tmp_path)
    try:
        alice = Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        page = alice.get("/app/")[1]
        assert "data-me='alice'" in page and re.search(r"<form [^>]*action=/app/post[^>]*data-outbox", page)
        for _ in range(3):
            alice.post("/app/post", text="only once", client_id="0f8e2a4c-1b7d-4e55-9a3c-2d6f8b1e7c90", back="/app/")
        alice.post("/app/post", text="only once", client_id="0f8e2a4c-1b7d-4e55-9a3c-2d6f8b1e7c91", back="/app/")
        srv.web.sync_all(wait=True)
        assert alice.get("/app/")[1].count("only once</p>") == 2  # (two ids: two posts)
        bob = Browser(srv)
        bob.post("/app/signup", name="bob", password="correct horse")
        bob.post("/app/post", text="bob's own", client_id="0f8e2a4c-1b7d-4e55-9a3c-2d6f8b1e7c90", back="/app/")
        assert "bob&#x27;s own" in bob.get("/app/")[1]  # (an id is the account's own)
    finally:
        srv.web.stop()


def test_a_draft_previewed(server):
    """A compose form's Preview (app.js): the draft drawn by the posts' own renderer, with a
    post's #tags and @mentions linked as they'll be; a message's plain, as messages are."""
    alice, bob = Browser(server), Browser(server)
    bob.post("/app/signup", name="bob", password="correct horse")
    alice.post("/app/signup", name="alice", password="correct horse")
    page = alice.get("/app/")[1]
    assert re.search(r"<form [^>]*action=/app/post.*?data-preview=post hidden>Preview</button>", page, re.DOTALL)
    bob_id = follow_by_name(alice, "bob")
    draft = "**hi** #Rust @bob <script>x</script>\n\n> said"
    status, out = alice.post("/app/preview", text=draft, **{"as": "post"})
    assert status == 200 and "<strong>hi</strong>" in out and "&lt;script&gt;" in out and "<blockquote>" in out
    assert f"href=\"/app/people/{urllib.parse.quote(bob_id)}\"" in out and "/tags/rust\"" in out
    assert "<script>" not in out
    status, out = alice.post("/app/preview", text=draft)
    assert status == 200 and "<strong>hi</strong>" in out and "/tags/" not in out and "@bob" in out
    assert "<strong>hi</strong>" not in alice.get("/app/")[1]  # (nothing was posted)
    assert "data-preview hidden" in alice.get("/app/messages/" + urllib.parse.quote(bob_id))[1]


def test_open_page_syncs_ask_the_inbox_only_when_woken(server, monkeypatch):
    """An account woken here for each inbox item (its push mailbox on this server)
    doesn't ask its inbox, notes and prekey count at every routine sync; a message
    wakes it, and the next sync reads it."""
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    a_id = follow_by_name(bob, "alice")
    follow_by_name(alice, "bob")
    server.web.sync_all(wait=True)
    acct = server.web.accounts["alice"]
    dm = acct.p.repo.dm
    assert dm.woken_inbox
    asked = []
    for op in ("fetch_inbox", "replenish_prekeys"):
        real = getattr(dm, op)
        monkeypatch.setattr(dm, op, lambda *a, real=real, op=op, **k: asked.append(op) or real(*a, **k))
    server.web.sync_all(wait=True)
    server.web.sync_all(wait=True)
    assert asked == []  # (nothing came: nothing asked)

    bob.post("/app/send", identity=a_id, text="hi alice", back="/app/messages")
    acct.pool.submit(lambda: None).result()
    assert dm._woke_at > 0
    server.web.sync_all(wait=True)
    assert "fetch_inbox" in asked and "replenish_prekeys" in asked
    _, page = alice.get("/app/")
    assert "Chat</span> <b class=dot>1</b>" in page  # (unread, in the menu)


def test_accounts_enroll_on_a_server_without_open_enrollment(tmp_path):
    """Its own accounts (a site on its content host) use its inbox and prekeys with
    --open off, as a deploy has it by default; another identity still can't enroll."""
    s = Server(tmp_path, open=False)
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        a_id = follow_by_name(bob, "alice")
        s.web.sync_all(wait=True)
        inbox, prekeys = s.roles["/inbox"], s.roles["/prekeys"]
        hosted = {site["iid"].hex() for site in s.roles["/host"].sites()}
        assert len(hosted) == 2
        assert {k for k, _ in inbox.kv.scan("tenants")} == hosted
        assert not inbox.admits(os.urandom(32)) and not prekeys.admits(os.urandom(32))
        bob.post("/app/send", identity=a_id, text="by her inbox", back="/app/messages")
        s.web.accounts["alice"].pool.submit(lambda: None).result()
        _, page = alice.get("/app/messages")
        assert "by her inbox" in page
        acct = s.web.accounts["alice"]
        assert acct.run(lambda: acct.p.repo.dm.st["push"]["watched"].get("inbox"))  # (woken for each item now)
    finally:
        s.web.stop()


def test_a_refused_enrollment_isnt_asked_again_each_sync(tmp_path, monkeypatch):
    s = Server(tmp_path, open=False)
    try:
        inbox, prekeys = s.roles["/inbox"], s.roles["/prekeys"]
        inbox.admits = prekeys.admits = None  # (a server that doesn't take this account)
        asked = []
        for svc in (inbox, prekeys):
            real = svc.enroll
            monkeypatch.setattr(svc, "enroll", lambda req, real=real, kind=svc.kind: (asked.append(kind), real(req))[1])
        alice = Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        s.web.sync_all(wait=True)
        first = len(asked)
        assert first and set(asked) == {"inbox", "prekeys"}
        for _ in range(3):
            s.web.sync_all(wait=True)
        assert len(asked) == first  # (refused: not asked again for a while)
    finally:
        s.web.stop()


def test_pages_and_events_name_the_build(server):
    """An open page reloads itself (app.js) when the server's build is newer than the one that drew it."""
    from coulomb_app.hosted import page_build

    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    build = page_build()
    assert re.fullmatch(r"[0-9a-f]{12}", build) and server.web.build == build == page_build()
    assert f"<meta name=coulomb-build content={build}>" in alice.get("/app/")[1]
    assert json.loads(alice.get("/app/events")[1])["build"] == build
    server.web.build = "newer"  # (as after a deploy)
    assert json.loads(alice.get("/app/events")[1])["build"] == "newer"


def test_a_posts_look_chosen_when_drafted_and_edited(tmp_path):
    """A post's look (feed and gallery): chosen in the compose form (the post's under Look,
    each image's in its row: the form's template) and changed on its Edit page."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        alice = Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        _, page = alice.get("/app/")
        assert "<details class=look><summary>Display options</summary>" in page and "<template class=pic-look>" in page
        assert "name=weight" in page and "name=fit>" in page and "Not in the grid" not in page

        _, page = alice.post("/app/post", text="a big one", alt="dot", weight="glance", feature="1",
                             fit0="square", focus0="r-b", role0="cover", files=[("dot.png", PNG)])
        pid = first_id(page)
        card = card_of(page, pid)
        assert "l-feature" in card and "l-weight-glance" in card and "l-fit-square l-focus-r-b" in card
        _, page = alice.post("/app/post", text="x", weight="huge")
        assert "not a kind of post" in page

        _, page = alice.get(f"/app/edit/{pid}")
        assert "<option value='glance' selected>" in page and "name=feature value=1 checked" in page
        assert "data-embed" not in page  # (a post's images aren't in its text)
        assert "<option value='square' selected>" in page and "<option value='r-b' selected>" in page
        _, page = alice.post("/app/edit", id=pid, text="a big one", collapse="always", fit0="", back="/app/")
        card = card_of(page, pid)
        assert "l-feature" not in card and "l-fit-square" not in card and "short" in card
        _, page = alice.get(f"/app/edit/{pid}")
        assert "<option value='always' selected>" in page and "<option value='cover' selected>" not in page

        _, page = alice.get("/app/gallery")
        assert "name=span" in page and "<template class=pic-look>" in page and "Not in the grid" in page
        _, page = alice.post("/app/gallery/post", text="tall", alt="dot", span="1x2", stack="0",
                             fit0="16:9", files=[("dot.png", PNG)])
        gid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        assert "g-fit-16x9" in page and "class='g-tile g-span-1x2'" in alice.get("/app/gallery")[1]
        _, page = alice.get(f"/app/gallery/edit/{gid}")
        assert "<option value='1x2' selected>" in page and "<option value='0' selected>" in page
        alice.post("/app/gallery/edit", id=gid, text="tall", span="", stack="", back="/app/gallery")
        _, page = alice.get(f"/app/gallery/edit/{gid}")
        assert "<option value='1x2' selected>" not in page and "<option value='0' selected>" not in page
    finally:
        s.web.stop()


def test_each_parts_look_settings(tmp_path):
    """Settings for how things look where they say nothing: Posts (collapsed in feeds, the
    pictures' fit, the site's formatting), Gallery (its tiles' fit) and Chat (math, pictures)."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        a_id, b_id = follow_by_name(bob, "alice"), follow_by_name(alice, "bob")
        s.web.sync_all(wait=True)

        _, page = alice.get("/app/settings/posts")
        assert "action=/app/post-look" in page and "name=feature_math value=1 checked" in page
        alice.post("/app/post-look", collapse="always", fit="square", feature_headings="1",
                   back="/app/settings/posts")
        _, page = alice.get("/app/settings/posts")
        assert "<option value='always' selected>" in page and "<option value='square' selected>" in page
        assert "name=feature_headings value=1 checked" in page and "name=feature_math value=1>" in page
        _, page = alice.post("/app/post", text="pic", alt="dot", files=[("dot.png", PNG)])
        card = card_of(page, first_id(page))
        assert "l-fit-square" in card and " short " in card
        _, page = alice.post("/app/post", text="mine", alt="dot", fit0="original", collapse="never",
                             files=[("dot.png", PNG)])
        card = card_of(page, first_id(page))
        assert "l-fit-square" not in card and " short " not in card  # (the post says otherwise)

        alice.post("/app/gallery/look", fit="original", stack="1", back="/app/settings/gallery")
        assert "<option value='original' selected>" in alice.get("/app/settings/gallery")[1]
        alice.post("/app/gallery/post", text="grid", alt="dot", files=[("dot.png", PNG)])
        assert "g-fit-original" in alice.get("/app/gallery")[1]
        page = alice.get("/app/settings/posts")[1]
        assert page.count("' selected>") == 3 and "<option value=in selected>" in page  # (the gallery's kept the posts'; and Reading's "As each post says")

        alice.post("/app/chat/look", math="1", fit="square", back="/app/settings/chat")
        _, page = alice.get("/app/settings/chat")
        assert "name=math value=1 checked" in page and "<option value=square selected>" in page
        bob.go("POST", "/app/send", {"identity": a_id, "text": "so $x^2$", "alt": "a dot",
                                      "back": "/app/messages/" + a_id}, files=[("x.png", PNG)])
        s.web.accounts["alice"].pool.submit(lambda: None).result()
        _, page = alice.get("/app/messages/" + b_id)
        assert "<math" in page and "class='msg-images fit-square'" in page
        _, page = bob.get("/app/messages/" + a_id)
        assert "<math" not in page and "fit-square" not in page  # (bob's own settings)
    finally:
        s.web.stop()


@pytest.fixture
def every_part(tmp_path):
    """A server with all its parts: social, chat and gallery."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    yield s
    s.web.stop()


def test_an_article_written_previewed_and_edited(every_part):
    """An article: a title, long text, its pictures placed in it; previewed with the site's
    formatting; collapsed in the feed, whole on its own page; its title edited."""
    alice = Browser(every_part)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.get("/app/")
    assert "href='/app/write'>" in page
    _, page = alice.get("/app/write")
    assert "action=/app/article" in page and "name=title" in page and "data-preview=article" in page
    assert "data-place>Place in text</button>" in page and "data-max=16" in page and "name=weight" not in page

    text = "The start.\n\n## Part two\n\n![the dot](embed:0)\n\nMore, with $x^2$."
    status, out = alice.post("/app/preview", text=text, **{"as": "article"})
    assert status == 200 and "<h3>Part two</h3>" in out and "<math" in out
    assert "<figure class=inline data-embed=0>" in out
    alice.post("/app/post-look", feature_headings="1", feature_images="1", feature_footnotes="1",
               back="/app/settings/posts")  # (math off)
    assert "<math" not in alice.post("/app/preview", text=text, **{"as": "article"})[1]

    _, page = alice.post("/app/article", title="My long read", text=text, alt0="the dot", fit0="square",
                         back="/app/", files=[("dot.png", PNG)])
    assert "<h2 class=\"title p-name\">My long read</h2>" in page and "Published." in page
    assert '<figure class=inline><img class="embed u-photo l-fit-square"' in page and "Part two</h3>" in page
    aid = first_id(page)
    card = card_of(alice.get("/app/")[1], aid)
    assert "Read more" in card and "Part two" not in card  # (collapsed in the feed)
    _, page = alice.post("/app/article", title=" ", text="x", back="/app/")
    assert "needs a title" in page

    _, page = alice.get(f"/app/edit/{aid}")
    assert "value='My long read'" in page and "data-preview=article" in page
    assert "<fieldset class=pic-look data-embed=0 data-alt='the dot'>" in page  # (dragged into the text)
    _, page = alice.post("/app/edit", id=aid, title="A shorter read", text=text, back=f"/app/post/{aid}")
    assert "A shorter read</h2>" in page and "My long read" not in page

    # their sections, as their site's: Articles with only those
    me = re.search(r"href='/app/people/([^'/]+)'", alice.get("/app/")[1]).group(1)
    _, page = alice.get(f"/app/people/{me}")
    assert f"<a href='/app/people/{me}/articles'>Articles</a>" in page and ">Pictures</a>" in page
    alice.post("/app/post", text="just a post")
    _, page = alice.get(f"/app/people/{me}/articles")
    assert "class=on aria-current=page>Articles</a>" in page and "A shorter read" in page
    assert "just a post" not in page
    assert f"<a href='/app/people/{me}/articles'>Articles</a>" in alice.get(f"/app/gallery/people/{me}")[1]

    # everyone's articles, under Articles in the menu; kept apart from the posts, as on the site
    _, page = alice.get("/app/articles")
    assert "href=/app/articles title='Articles' data-key=article aria-current=page" not in page  # (marked in order)
    assert "data-key=article" in page and "A shorter read" in page and "just a post" not in page
    assert "href='/app/write'>Write</a>" in page
    assert "A shorter read" in alice.get(f"/app/people/{me}")[1] and "A shorter read" in alice.get("/app/")[1]
    alice.post("/app/post-look", articles="apart", back="/app/settings/posts")
    assert "<option value=apart selected>" in alice.get("/app/settings/posts")[1]
    assert "A shorter read" not in alice.get(f"/app/people/{me}")[1] and "A shorter read" not in alice.get("/app/")[1]
    assert "A shorter read" in alice.get("/app/articles")[1] and "A shorter read" in alice.get(f"/app/people/{me}/articles")[1]
    # what the site's feeds hold at least: posts and days (left empty: as they were)
    assert "name=feed_posts min=1 max=100 value=20 " in alice.get("/app/settings/posts")[1]
    alice.post("/app/post-look", feed_posts="50", feed_days="", back="/app/settings/posts")
    _, page = alice.get("/app/settings/posts")
    assert "name=feed_posts min=1 max=100 value=50 " in page and "name=feed_days min=1 max=365 value=14 " in page
    _, page = alice.post("/app/post-look", feed_posts="lots", back="/app/settings/posts")
    assert "Enter a whole number." in page and "value=50 " in alice.get("/app/settings/posts")[1]


def test_home_order_chosen_from_presets_or_weights(server):
    """Home's order (design C.RK): the presets above it, and a weight per axis in Settings ›
    Posts; on this device."""
    a = Browser(server)
    a.post("/app/signup", name="orderly", password="12345678")
    _, page = a.get("/app/")
    assert "<title>Home · Coulomb</title>" in page  # (and not the space's name)
    assert "<details class=order>" in page and "<span>Latest</span></summary>" in page
    assert "<button class='quiet on'>Latest</button>" in page and "action=/app/refresh" not in page  # (its tab: app.js)
    _, page = a.post("/app/home-order", preset="best", back="/app/")
    assert "<span>Best of</span></summary>" in page and "<button class='quiet on'>Best of</button>" in page
    _, page = a.get("/app/settings/posts")
    assert "name=w_reactions min=-1 max=1 step=0.1 value='0.8'" in page
    _, page = a.post("/app/home-order", custom="1", w_length="0.5", w_rate="-1", w_reactions="",
                     back="/app/settings/posts")
    assert "value='0.5'" in page and "value='-1'" in page
    page = a.get("/app/")[1]
    assert "<span>Custom</span></summary>" in page and "<a href=/app/settings/posts#order class=on>Custom…</a>" in page
    _, page = a.post("/app/home-order", custom="1", w_length="2", back="/app/settings/posts")
    assert "from -1 to 1" in page
    _, page = a.post("/app/home-order", custom="1", w_length="lots", back="/app/settings/posts")
    assert "a weight is a number" in page

    # the site's own Top section (design C.RK)
    assert "action=/app/site-rank" in page and "name=w_closeness" not in page.split("action=/app/site-rank")[1].split("</form>")[0]
    _, page = a.post("/app/site-rank", w_reactions="0.7", w_length="", back="/app/settings/posts")
    assert "Saved." in page and "name=w_reactions min=-1 max=1 step=0.1 value='0.7'" in page
    _, page = a.post("/app/site-rank", w_reactions="0", back="/app/settings/posts")
    assert "name=w_reactions min=-1 max=1 step=0.1 value='0'" in page


def test_everyone_pages_and_orders_for_its_reader(server, monkeypatch):
    """Everyone (the server's directory): paged by time as Home is, each page ordered by the
    reader's choice; orders about the reader are about whoever reads (design C.RK)."""
    from coulomb_app import web_social

    monkeypatch.setattr(web_social, "PAGE", 3)
    alice, bob, carol = Browser(server), Browser(server), Browser(server)
    bob.post("/app/signup", name="bob", password="battery staple")
    alice.post("/app/signup", name="alice", password="correct horse")
    carol.post("/app/signup", name="carol", password="12345678")
    for text in ("bob one", "bob two"):
        bob.post("/app/post", text=text, back="/app/")
    for text in ("alice one", "alice two", "alice three"):
        alice.post("/app/post", text=text, back="/app/")
    server.web.sync_all(wait=True)

    def texts(page):
        return re.findall(r"(alice one|alice two|alice three|bob one|bob two)", page)

    _, page = carol.get("/app/everyone")
    assert texts(page) == ["alice three", "alice two", "alice one"] and "← newest" not in page
    assert "<details class=order>" in page and "<span>Latest</span></summary>" in page
    older = re.search(r"href='([^']+)'>older →", page).group(1)
    _, page = carol.get(older)
    assert texts(page) == ["bob two", "bob one"] and "<a href=/app/everyone>← newest</a>" in page
    assert "<details class=order>" not in page  # (the order's chosen on the first page)

    follow_by_name(carol, "bob")
    server.web.sync_all(wait=True)
    monkeypatch.setattr(web_social, "PAGE", 10)
    _, page = carol.post("/app/everyone-order", preset="close", back="/app/everyone")
    assert "<span>Close circle</span></summary>" in page
    assert texts(page)[0] == "bob two"  # (carol follows bob: closer to her; his next, a step down for variety)
    assert texts(alice.get("/app/everyone")[1])[0] == "alice three"  # (alice's own order: still Latest)


def test_home_pages_back_to_its_newest(server):
    a = Browser(server)
    a.post("/app/signup", name="pager", password="12345678")
    acct = server.web.accounts["pager"]
    acct.run(lambda: [acct.p.app.post(f"post {i}") for i in range(52)])
    _, page = a.get("/app/")
    assert "← newest" not in page
    _, page = a.get(re.search(r"href='([^']+)'>older →", page).group(1))
    assert "post 0" in page and "<a href=/app/>← newest</a>" in page


def test_change_signatures(server):
    a = Browser(server)
    _, page = a.post("/app/signup", name="sig", password="12345678")
    words = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)
    _, page = a.get("/app/settings/sign-in")
    assert "<h2>Signatures</h2>" in page and "Now: Post-quantum for your identity and checkpoints" in page
    _, page = a.post("/app/devices/signing", preset="all", key=words, back="/app/settings/sign-in")
    fresh = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)  # (the new recovery key, shown once)
    assert fresh != words and "Your signatures changed" in page
    assert "Now: Post-quantum for everything" in a.get("/app/settings/sign-in")[1]
    assert "already used" in a.post("/app/devices/signing", preset="classic", key=words,
                                    back="/app/settings/devices")[1]
    a.post("/app/post", text="still posting")
    assert "still posting" in a.get("/app/")[1]


def test_the_app_with_no_server_from_here(tmp_path):
    """--web-static-app: a guide, the zip, and the files copies are
    updated from, to anyone (CORS); without it, none of them."""
    import io
    import json
    import zipfile

    from coulomb_app.deploy import fetch_app

    s = Server(tmp_path, web_extra={"static_app": True})
    try:
        status, _, page = s.web.handle("GET", "/static-app/", b"", {})
        assert status == 200 and b"coulomb-app.zip" in page
        status, headers, data = s.web.handle("GET", "/static-app/coulomb-app.zip", b"", {})
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            assert "404.html" in z.namelist() and "app.js" in z.namelist()  # (files alone: GitHub's uploader)
            m = json.loads(z.read("version.json"))
        assert m["source"] == BASE + "static-app/"
        status, headers, _ = s.web.handle("GET", "/static-app/version.json", b"", {})
        assert status == 200 and headers["Access-Control-Allow-Origin"] == "*"
        # (a file whose name doesn't say its content is asked for anew: a copy updated just after a
        # redeploy gets the new one, not a cached one that fails the version check)
        assert s.web.handle("GET", "/static-app/app.js", b"", {})[1]["Cache-Control"] == "no-cache"
        bundle = next(n for n in m["files"] if n.endswith(".zip"))
        assert "immutable" in s.web.handle("GET", f"/static-app/{bundle}", b"", {})[1]["Cache-Control"]

        def get(url):
            st, _, body = s.web.handle("GET", url.removeprefix(BASE.rstrip("/")), b"", {})
            return body if st == 200 else None

        shared, source = fetch_app(BASE + "static-app/", get)
        assert source == BASE + "static-app/" and "app.js" in shared and "index.html" not in shared
    finally:
        s.web.stop()
    from coulomb.serve import respond

    s = Server(tmp_path / "off")
    try:
        assert respond(s.roles, "GET", "/static-app/version.json", b"", {}, web=s.web)[0] == 404
    finally:
        s.web.stop()


def test_the_head_relay_hears_whom_accounts_here_follow_and_wakes_them(tmp_path):
    """The web front end tells the server's head relay which sites elsewhere its accounts follow
    (those it may carry, if they name it), and wakes those accounts when it sees one publish."""
    from coulomb.aggregate import Aggregator, TrustedSet
    from coulomb.serve import ROLES

    agg = Aggregator(TrustedSet(), None)
    agg.followers_min = 1
    s = Server(tmp_path, roles=(*ROLES, "heads"), agg=agg)
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="12345678")
        bob.post("/app/signup", name="bob", password="12345678")
        follow_by_name(alice, "bob")
        s.web.sync_all(wait=True)
        assert agg.trusted.followed() == []  # (bob's site is here: the relay has it already)
        far = bytes(32)
        s.web._follows["alice"] = {**s.web._follows["alice"], far: ["https://far.example/s/x/"]}
        assert agg.trusted.followed() == [(far, ["https://far.example/s/x/"])]
        a = s.web.accounts["alice"]
        a.woken = False
        for f in agg.on_head:
            f(far)
        assert a.woken and not s.web.accounts["bob"].woken
    finally:
        s.web.stop()
        agg.close()


def test_this_devices_display(server):
    """Column width, text size and theme: kept in the browser (display.js, before the page draws),
    chosen in Settings → App; nothing is sent."""
    alice = Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    _, page = alice.get("/app/settings/app")
    assert "<form data-display" in page and "<option value=wide>Wide</option>" in page and "name=theme" in page
    assert re.search(r"<script src=/app/display\.js\?v=\w+></script><link rel=stylesheet", page)
    status, headers, js = respond(server.roles, "GET", "/app/display.js", web=server.web)
    assert status == 200 and b"coulomb-display" in js and "javascript" in headers["Content-Type"]
    css = respond(server.roles, "GET", "/app/style.css", web=server.web)[2]
    assert b"html.dw-wide main{max-width:58rem}" in css and b"html.dt-dark{color-scheme:dark" in css


def test_new_message_is_a_to_field_over_who_you_follow(server):
    alice, bob = Browser(server), Browser(server)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", display="Bob", password="battery staple")
    _, page = alice.get("/app/new-chat")
    assert "Find people" in page and "name=to" in page  # (following no one: where to find them)
    bob_id = follow_by_name(alice, "bob")
    _, page = alice.get("/app/messages/" + bob_id)  # (held, Send previews: app.js; a phone has no Preview)
    assert "<button data-hold=preview>Send</button>" in page and "data-preview" in page
    _, page = alice.get("/app/new-chat")
    assert "<title>New message · Coulomb</title>" in page and "<label>To " in page
    assert ">@bob</a></li>" in page and "New group" in page and "Join a room by address" in page
    _, page = alice.get("/app/new-chat?to=BO")  # (without scripts: the form narrows it)
    assert ">@bob</a></li>" in page and "to-none' hidden" in page
    _, page = alice.get("/app/new-chat?to=zz")
    assert ">@bob</a>" not in page and "No one by that name." in page and "to-none' hidden" not in page
