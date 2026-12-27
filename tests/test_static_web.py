"""The web front end with no server (static_web): one browser's own device
draws the pages, holds the keys behind a passphrase, and publishes."""

import html
import json
import re
import typing
import urllib.parse

import pytest

from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV
from coulomb.serve import invite_for, make_roles, respond
from coulomb.services import LocalNet, now_ms
from coulomb_app.controller import Client
from coulomb_app.static_web import StaticWeb
from tests.fake_github import FakeGitHub
from tests.test_app_controller import Net

BASE = "https://svc.example/"
PASS = "correct horse battery"


def server():
    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            if not url.startswith(BASE):
                return None
            status, _, out = respond(roles, "GET", "/" + url[len(BASE):])
            return out if status == 200 else None

    roles = make_roles(SigningKey.generate(), MemoryKV(now_ms), Web(), open=True, public_url=BASE)
    net = LocalNet({BASE + p.strip("/") + "/": s for p, s in roles.items()})
    return roles, net, Web()


def browser(path, fetcher, net=None, github=None) -> StaticWeb:
    c = Client(path, fetcher, github, master=None)  # (a browser: the passphrase is the master)
    if net is not None:
        c.service_net = net
    return StaticWeb(c)


def get(w: StaticWeb, path: str, **headers) -> str:
    status, h, body = w.handle("GET", path, b"", headers)
    if status == 303:
        return get(w, h["Location"], **headers)
    assert status == 200, (path, status, body[:300])
    return body.decode()


def post(w: StaticWeb, route: str, published: bool = True, **form) -> str:
    """A form sent, its redirect followed: the page it lands on; `published`: and what it saved
    published, as the worker's next tick does."""
    body = urllib.parse.urlencode({"csrf": w.sess.csrf, "back": "/app/", **form}).encode()
    status, h, out = w.handle("POST", "/app/" + route, body, {"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 303, (route, status, out[:300])
    page = get(w, h["Location"])
    if published:
        ticked(w)
    return page


def ticked(w: StaticWeb):
    """The worker's background work until nothing saved is left to publish (a sync may come first;
    no wait for more to go with it: BATCH_S)."""
    was, w.batch_quiet, w.batch_most = (w.batch_quiet, w.batch_most), 0, 0
    try:
        for _ in range(3):
            if w.state() != "ready" or not w.accounts["me"].p.status()["pending"]:
                return
            w.retry_at = 0.0
            w.tick()
    finally:
        w.batch_quiet, w.batch_most = was


def test_set_up_post_lock_unlock(tmp_path):
    roles, net, web = server()
    w = browser(tmp_path / "b", web, net)
    assert "Start" in get(w, "/app/") and w.state() == "new"
    page = post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"),
                passphrase=PASS, again=PASS)
    assert "Your recovery key" in page and w.state() == "ready"
    assert "Your recovery key" not in get(w, "/app/recovery")  # (shown once)
    post(w, "post", text="hello from a static page")
    assert "hello from a static page" in web.get(BASE + "s/alice/index.html").decode()  # (published)
    assert "hello from a static page" in get(w, "/app/")
    assert "<span>Settings</span></a>" in get(w, "/app/") and "Everyone" not in get(w, "/app/")
    page = get(w, "/app/share?text=" + urllib.parse.quote("so good https://example.com/a"))  # (shared to it)
    assert ">so good</textarea>" in page and "example.com/a" in page

    assert "Unlock" in post(w, "lock") and w.state() == "locked"
    status, _, page = w.handle("GET", "/app/messages?f=people", b"", {})  # (an address opened while locked:
    assert status == 200 and b"Passphrase" in page and b"hello" not in page  # nothing but the passphrase,
    assert b"name=back value='/app/messages?f=people'" in page  # and then that page)
    assert w.handle("POST", "/app/post", b"", {})[0] == 403
    page = post(w, "setup/unlock", passphrase="wrong guess")
    assert "flash err" in page and w.state() == "locked"
    assert "Chat" in post(w, "setup/unlock", passphrase=PASS, back="/app/messages?f=people")
    assert w.state() == "ready" and "hello from a static page" in get(w, "/app/")


def test_another_browser_joins_and_they_message(tmp_path):
    roles, net, web = server()
    a = browser(tmp_path / "a", web, net)
    post(a, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    b = browser(tmp_path / "b", web, net)
    post(b, "setup/create", name="Bob", invite=invite_for(roles, BASE, "bob"), passphrase=PASS, again=PASS)

    # Alice's second browser, with a code from her first
    post(a, "devices/code", back="/app/settings/devices")
    code = a.sess.pairing["code"]
    a2 = browser(tmp_path / "a2", web, net)
    page = post(a2, "setup/join", code=code, label="laptop", passphrase=PASS, again=PASS)
    assert "Waiting for your other device" in page and a2.state() == "waiting"
    req = a.accounts["me"].p.device_requests()[0]
    assert req["words"] in page
    post(a, "devices/approve", pair_id=req["id"], request=req["request"], back="/app/settings/devices")
    a2.tick()
    assert a2.state() == "ready"
    post(a2, "post", text="from the second browser")
    assert "from the second browser" in web.get(BASE + "s/alice/index.html").decode()

    # Bob follows Alice and they message
    alice = a.accounts["me"].identity
    post(b, "follow", identity=alice, location=BASE + "s/alice/", back="/app/people")
    b.tick(now=10**10)  # (her name comes with the first sync)
    assert "Alice" in get(b, "/app/people") and "person-card" in get(b, "/app/people")
    assert "Alice" in get(b, "/app/people?q=ali") and "No one by that name." in get(b, "/app/people?q=zed")
    chat = get(b, f"/app/messages/{urllib.parse.quote(alice)}")
    action = re.search(r"<form[^>]*chat-compose[^>]*>", chat).group(0)
    route = re.search(r"action=['\"]?/app/([^'\" >]+)", action).group(1)
    fields = dict(re.findall(r"<input type=hidden name=(\w+) value='([^']*)'",
                             chat[chat.index(action):chat.index("</form>", chat.index(action))]))
    post(b, route, **{**fields, "text": "hi Alice"})
    a.tick(now=10**10)
    assert "hi Alice" in get(a, f"/app/messages/{urllib.parse.quote(b.accounts['me'].identity)}")


def test_github_destination(tmp_path):
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    w = browser(tmp_path / "b", Web(), github=Net(gh))
    post(w, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    before = len(gh.commits)
    post(w, "post", published=False, text="on GitHub Pages")  # (the page back at once: saved, not sent)
    post(w, "post", published=False, text="and again")
    assert b"on GitHub Pages" not in gh.files()["index.html"] and len(gh.commits) == before
    ticked(w)  # (the worker's next tick: both, in one commit)
    assert b"on GitHub Pages" in gh.files()["index.html"] and b"and again" in gh.files()["index.html"]
    assert len(gh.commits) == before + 1
    page = get(w, "/app/settings/publish")
    assert "GitHub alice/alice.github.io" in page and "Published" in page


def test_every_page_of_a_github_pages_app_opens_and_it_syncs(tmp_path):
    """Each page linked from the app opens (none of the server's: moving, its limits), and a
    sync goes through, as a browser on GitHub Pages has it."""
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    w = browser(tmp_path / "b", Web(), github=Net(gh))
    post(w, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    post(w, "post", text="on GitHub Pages #pages")
    w.tick(now=10**10)
    assert w.accounts["me"].sync_error is None
    seen, todo = set(), ["/app/"]
    while todo:
        path = todo.pop(0)
        if path in seen or path.startswith(("/app/lock", "/app/recovery", "/app/emoji/")):
            continue
        seen.add(path)
        status, _, body = w.handle("GET", path, b"", {})
        assert status in (200, 303), (path, status, body[:300])
        todo += [html.unescape(h).split("#")[0] for h in re.findall(r"<a [^>]*href=['\"]?(/app/[^'\"\s>#]*)", body.decode())]
    assert len(seen) > 30 and "/app/settings/devices" in seen
    assert "Your domain" in get(w, "/app/settings")  # (Profile: a handle of one's own)
    assert "/app/settings/archive" not in seen and "/app/settings/limits" not in seen
    assert w.handle("GET", "/app/settings/limits", b"", {})[0] == 303


def test_the_files_for_a_folder(tmp_path):
    import json
    import zipfile

    from coulomb_app.static_build import build

    out = build(tmp_path / "web", base="/coulomb/")
    names = {p.name for p in out.iterdir()}
    assert {"index.html", "404.html", "app.js", "static.js", "worker.js", "style.css", ".nojekyll"} <= names
    page = (out / "index.html").read_text()
    assert page == (out / "404.html").read_text() and 'window.coulombBase = "/coulomb/"' in page
    assert "src='/coulomb/static.js'" in page
    assert "display.js" in names and page.index("src='/coulomb/display.js'") < page.index("style.css")  # (before it draws)
    config = json.loads((out / "worker.js").read_text().split("\n", 1)[0][len("const CONFIG = "):-1])
    zipped = config["bundle"]  # (beside the worker, wherever the folder is)
    assert zipped in names
    m = json.loads((out / "version.json").read_text())
    assert set(m["files"]) == names - {"index.html", "404.html", "version.json"} and "source" not in m
    anywhere = build(tmp_path / "anywhere")  # (the pages find their folder: every file the same anywhere)
    assert (out / "worker.js").read_bytes() == (anywhere / "worker.js").read_bytes()
    assert "coulombBase" in (anywhere / "404.html").read_text() and "/coulomb/" not in (anywhere / "404.html").read_text()
    assert (anywhere / "index.html").read_bytes() != (anywhere / "404.html").read_bytes()  # (only index.html notes it)
    with zipfile.ZipFile(out / zipped) as z:
        assert "coulomb_app/static_worker.py" in z.namelist() and "coulomb/repo.py" in z.namelist()
        assert "gallery/part.py" in z.namelist()
    assert "apps" not in config  # (all of them)
    out = build(tmp_path / "web2", base="/", apps=["social", "chat"])
    config = json.loads((out / "worker.js").read_text().split("\n", 1)[0][len("const CONFIG = "):-1])
    assert config["apps"] == ["social", "chat"]
    with pytest.raises(ValueError):
        build(tmp_path / "web3", apps=["gallery"])


def post_files(w: StaticWeb, route: str, files: dict, **form) -> str:
    """A multipart form (files: {field: bytes}), its redirect followed."""
    bound = "xXbOuNdXx"
    fields = {"csrf": w.sess.csrf, "back": "/app/", **form}
    body = b"".join(f'--{bound}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += b"".join(f'--{bound}\r\nContent-Disposition: form-data; name="{k}"; filename="x.png"\r\n'
                     f"Content-Type: image/png\r\n\r\n".encode() + d + b"\r\n" for k, d in files.items())
    body += f"--{bound}--\r\n".encode()
    status, h, out = w.handle("POST", "/app/" + route, body,
                              {"Content-Type": f"multipart/form-data; boundary={bound}"})
    assert status == 303, (route, status, out[:300])
    page = get(w, h["Location"])
    ticked(w)
    return page


def test_devices(tmp_path):
    from coulomb_app import qr

    roles, net, web = server()
    a = browser(tmp_path / "a", web, net)
    page = post(a, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS,
                again=PASS)
    recovery = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)

    # a second browser joins with a picture of the code (the QR the Devices page shows)
    post(a, "devices/code", back="/app/settings/devices")
    picture = qr.png(qr.encode(a.sess.pairing["code"].upper()), scale=4)
    a2 = browser(tmp_path / "a2", web, net)
    blank = qr.png([[False] * 21 for _ in range(21)], scale=4)
    assert "No code found" in post_files(a2, "setup/join", {"picture": blank}, label="laptop", passphrase=PASS,
                                         again=PASS)
    page = post_files(a2, "setup/join", {"picture": picture}, label="laptop", passphrase=PASS, again=PASS)
    assert a2.state() == "waiting"
    req = a.accounts["me"].p.device_requests()[0]
    post(a, "devices/approve", pair_id=req["id"], request=req["request"], back="/app/settings/devices")
    a2.tick()
    assert a2.state() == "ready"

    # trusted with messages or not, revoked: from an admin device (not from the other)
    page = get(a, "/app/settings/devices")
    row = re.search(r"<tr><td><b>laptop</b>.*?</tr>", page).group(0)
    wid = re.search(r"name=wid value='([^']+)'", row).group(1)
    assert "data-confirm='Revoke laptop?'" in row
    assert "devices/revoke" not in get(a2, "/app/settings/devices")  # (not an admin)
    assert "posts only" in re.search(r"<tr><td><b>laptop</b>.*?</tr>",
                                     post(a, "devices/box", wid=wid, on="", back="/app/settings/devices")).group(0)
    page = post(a, "devices/revoke", wid=wid, back="/app/settings/devices")
    assert "Revoked." in page and "revoked" in re.search(r"<tr><td><b>laptop</b>.*?</tr>", page).group(0)

    # a limited device: shown as such, and its limits aren't changed by a button
    post(a, "devices/code", may="posts", back="/app/settings/devices")
    from coulomb_app.controller import Client

    script = Client(tmp_path / "script", web)
    script.service_net = net
    script.join_with_code(a.sess.pairing["code"], "script")
    req = a.accounts["me"].p.device_requests()[0]
    page = post(a, "devices/approve", pair_id=req["id"], request=req["request"], back="/app/settings/devices")
    row = re.search(r"<tr><td><b>script</b>.*?</tr>", page).group(0)
    assert "limited" in row and "devices/box" not in row

    # a box backup key: shown once, and it opens the box
    page = post(a, "devices/backup", back="/app/settings/devices")
    key = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)
    assert "<pre class=key>" not in get(a, "/app/box-key")
    assert "Restored" in post(a, "devices/restore", key=key, back="/app/settings/devices")

    # the device Alice started on is lost: a third one takes over with the recovery key
    post(a, "devices/code", back="/app/settings/devices")
    a3 = browser(tmp_path / "a3", web, net)
    post(a3, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    req = a.accounts["me"].p.device_requests()[0]
    post(a, "devices/approve", pair_id=req["id"], request=req["request"], back="/app/settings/devices")
    a3.tick()
    assert "flash err" in post(a3, "devices/controller", key="not a key", back="/app/settings/devices")
    page = post(a3, "devices/controller", key=recovery, back="/app/settings/devices")
    assert "Your recovery key" in page and recovery not in page  # (a new one)
    assert "admin" in re.search(r"<tr><td><b>phone</b>.*?</tr>", get(a3, "/app/settings/devices")).group(0)


def _send_picture(w: StaticWeb, caption: str, data: bytes, alt: str) -> str:
    bound = "xXbOuNdXx"
    fields = {"csrf": w.sess.csrf, "back": "/app/gallery", "text": caption, "alt": alt}
    body = b"".join(f'--{bound}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{bound}\r\nContent-Disposition: form-data; name="images"; filename="p.png"\r\n'
             f"Content-Type: image/png\r\n\r\n").encode() + data + b"\r\n" + f"--{bound}--\r\n".encode()
    status, h, out = w.handle("POST", "/app/gallery/post", body,
                              {"Content-Type": f"multipart/form-data; boundary={bound}"})
    assert status == 303, (status, out[:300])
    page = get(w, h["Location"])
    ticked(w)
    return page


def test_the_gallery_in_a_static_app(tmp_path):
    from tests.test_hosted import PNG

    roles, net, web = server()
    w = browser(tmp_path / "b", web, net)
    post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    assert "<span>Gallery</span></a>" in get(w, "/app/")
    page = _send_picture(w, "a static picture", PNG, "the dot")
    assert "a static picture" in page and "alt='the dot'" in page
    src = re.search(r"<img [^>]*src='([^']+)'", page).group(1)
    status, _, data = w.handle("GET", src, b"", {})
    assert status == 200 and data == PNG
    w.tick(now=10**10)
    assert 'alt="the dot"' in web.get(BASE + "s/alice/gallery/index.html").decode()  # (published)


def test_a_static_app_without_the_gallery(tmp_path):
    roles, net, web = server()
    c = Client(tmp_path / "b", web, None, master=None)
    c.service_net = net
    w = StaticWeb(c, apps=("social", "chat"))
    post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    assert "Gallery" not in get(w, "/app/")
    assert w.handle("GET", "/app/gallery", b"", {})[0] == 404


def test_the_gallery_in_full_in_a_static_app(tmp_path):
    """The static app's gallery is the server's: its notifications (with the nav's dot and the
    page's live counts), comments, reactions, and circles with their sealed pictures."""
    import json

    from tests.test_hosted import PNG

    roles, net, web = server()
    a = browser(tmp_path / "a", web, net)
    post(a, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    b = browser(tmp_path / "b", web, net)
    post(b, "setup/create", name="Bob", invite=invite_for(roles, BASE, "bob"), passphrase=PASS, again=PASS)
    alice, bob = a.accounts["me"].identity, b.accounts["me"].identity
    post(b, "follow", identity=alice, location=BASE + "s/alice/", back="/app/people")
    post(a, "follow", identity=bob, location=BASE + "s/bob/", back="/app/people")
    page = _send_picture(a, "a static picture", PNG, "the dot")
    pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
    here = "/app/gallery/p/" + pid
    b.tick(now=10**10)
    assert here in get(b, "/app/gallery")
    post(b, "gallery/comment", on=pid, text="lovely", back=here)
    post(b, "gallery/react", id=pid, on="1", key="🌅", back=here)
    a.tick(now=10**10)
    events = lambda: json.loads(a.handle("GET", "/app/events", b"", {})[2])
    assert events()["dots"] == {"/app/gallery": 2}
    assert "<span>Gallery</span> <b class=dot>2</b>" in get(a, "/app/")
    page = get(a, "/app/gallery/notifications")
    assert "commented on your picture post" in page and "lovely" in page and "reacted 🌅" in page
    assert events()["dots"] == {"/app/gallery": 0}
    page = get(a, here)
    assert "lovely" in page and "🌅 1" in page

    # a circle: its picture posts sealed to it, opened by its members' own devices
    page = post(a, "circles/create", name="Family", back="/app/circles")
    cid = re.search(r"/app/circle/([0-9a-f]{32})", page).group(1)
    post(a, "circles/add", id=cid, pick=bob, history="1", back=f"/app/circle/{cid}/members")
    bound = "xXbOuNdXx"
    fields = {"csrf": a.sess.csrf, "back": f"/app/gallery/circle/{cid}", "text": "just us", "alt": "us",
              "circle": cid}
    body = b"".join(f'--{bound}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                    for k, v in fields.items())
    body += (f'--{bound}\r\nContent-Disposition: form-data; name="images"; filename="p.png"\r\n'
             f"Content-Type: image/png\r\n\r\n").encode() + PNG + b"\r\n" + f"--{bound}--\r\n".encode()
    status, h, _ = a.handle("POST", "/app/gallery/post", body, {"Content-Type": f"multipart/form-data; boundary={bound}"})
    assert status == 303 and h["Location"].startswith(f"/app/gallery/circle/{cid}/p/")
    page = get(a, h["Location"])
    assert "just us" in page and "🔒 Family" in page
    src = re.search(r"<img [^>]*src='(/app/gallery/sealed/[^']+)'", page).group(1)
    assert a.handle("GET", src, b"", {})[2] == PNG
    assert "just us" not in get(a, "/app/gallery")  # (the grid is public: the circle's are in its own)
    ticked(a)
    b.tick(now=10**10)
    if cid in [v["id"] for v in b.accounts["me"].p.circle_invites()]:
        b.accounts["me"].p.circle_join(cid)
    b.tick(now=10**10)
    page = get(b, f"/app/gallery/circle/{cid}")
    assert h["Location"] in page
    page = get(b, h["Location"])
    assert "just us" in page and b.handle("GET", src, b"", {})[2] == PNG


def test_chat_between_sites_on_github_pages(tmp_path):
    """Three browsers, each with its own GitHub Pages site and nothing else: they message,
    have a group (sealed to its members), and a public room (no sequencer: read from the
    sites of the people in it)."""
    repos = {}

    class Pages:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            for name, gh in repos.items():
                if url.startswith(f"https://{name}.github.io/"):
                    return gh.files().get(url[len(f"https://{name}.github.io/"):])
            return None

    def user(name):
        gh = repos[name] = FakeGitHub(repo=f"{name}/{name}.github.io")
        w = browser(tmp_path / name, Pages(), github=Net(gh))
        post(w, "setup/create", name=name.title(), repo=gh.repo, branch="gh-pages", token="t",
             location=f"https://{name}.github.io/", passphrase=PASS, again=PASS)
        return w

    def tick():
        for w in ws.values():
            w.tick(now=10**10)
            assert w.accounts["me"].sync_error is None

    def say(w, path, text):
        page = get(w, path)
        form = re.search(r"<form[^>]*chat-compose[^>]*>.*?</form>", page, re.DOTALL).group(0)
        route = re.search(r"action=['\"]?/app/([^'\" >]+)", form).group(1)
        post(w, route, **dict(re.findall(r"<input type=hidden name=(\w+) value='([^']*)'", form)), text=text)

    ws = {n: user(n) for n in ("alice", "bob", "carol")}
    a, b, c = ws["alice"], ws["bob"], ws["carol"]
    ids = {n: w.accounts["me"].identity for n, w in ws.items()}
    for n, w in ws.items():
        for m in ws:
            if m != n:
                post(w, "follow", identity=ids[m], location=f"https://{m}.github.io/", back="/app/people")
    tick()

    say(b, "/app/messages/" + urllib.parse.quote(ids["alice"]), "hi Alice")
    tick()
    assert "hi Alice" in get(a, "/app/messages/" + urllib.parse.quote(ids["bob"]))

    page = post(a, "groups/new", name="Trio", **{"who-0": ids["bob"], "who-1": ids["carol"]}, back="/app/groups/new")
    group = "/app/groups/" + re.search(r"data-chat='group/([^']+)'", page).group(1)
    say(a, group, "hello trio")
    tick()
    say(c, group, "carol here")
    tick()
    assert all("hello trio" in get(w, group) and "carol here" in get(w, group) for w in ws.values())

    assert "/app/rooms/new" in get(a, "/app/new-chat") and "rooms/browse" not in get(a, "/app/new-chat")
    page = post(a, "rooms/new", name="Porch", back="/app/rooms/new")
    room = "/app/rooms/" + re.search(r"data-chat='room/([^']+)'", page).group(1)
    rid = urllib.parse.unquote(room.rsplit("/", 1)[1])
    say(a, room, "welcome")
    code = a.accounts["me"].p.rooms()["rooms"][0]["code"]
    for w in (b, c):
        post(w, "rooms/join", code=code, back="/app/rooms/join")
    tick()
    assert "welcome" in get(b, room) and "Ask someone in the room to add you" in get(b, room)
    info = get(a, "/app/info/room/" + urllib.parse.quote(rid))
    assert "1 in the room" in info and "On this server" not in info
    post(a, "rooms/add", room=rid, identity=ids["bob"], back=room)
    tick()
    say(b, room, "thanks")
    post(b, "rooms/add", room=rid, identity=ids["carol"], back=room)
    tick()
    say(c, room, "me too")
    tick()
    assert all(t in get(w, room) for w in ws.values() for t in ("welcome", "thanks", "me too"))
    assert "3 in the room" in get(c, "/app/info/room/" + urllib.parse.quote(rid))


def test_a_copy_set_up_from_its_zip_and_updated(tmp_path):
    """The guide's way: one repository made on GitHub (a README, Pages from main), the zip's
    files uploaded to its root (no folders), a token for it with Contents only (Pages settings
    out of its reach). At Start the app moves into app/ and the site is published in its place;
    the app is updated from where the zip came from, with the site's token, when you choose."""
    import io
    import json
    import zipfile

    from coulomb_app import static_build
    from tests.fake_github import FakeGitHubAccount

    UP = "https://coulomb.example/static-app/"
    upstream = static_build.files(source=UP)
    gh = FakeGitHubAccount("alice")
    r = gh.repos["alice/blog"] = FakeGitHub("alice/blog")
    r.init("main")
    r.pages, r.pages_forbidden = {"branch": "main", "path": "/"}, True
    with zipfile.ZipFile(io.BytesIO(static_build.zipped(upstream))) as z:
        assert not [n for n in z.namelist() if "/" in n]  # (files alone: the uploader takes no folders)
        for n in z.namelist():  # (Add file -> Upload files: hidden files left out)
            r.push_file("main", n, z.read(n) if not n.startswith(".") else b"\n")  # (or made there: not empty)
    SITE = "https://alice.github.io/blog/"

    class Pages:
        def get(self, url, mutable=False):
            url = url.split("?")[0]  # (as a static host: the query's ignored)
            if url.startswith(UP):
                return upstream.get(url[len(UP):])
            if url.startswith(SITE):
                return r.files("main").get(url[len(SITE):] or "index.html")
            return None

    w = StaticWeb(Client(tmp_path / "mine", Pages(), gh, master=None), here=SITE)
    start = get(w, "/app/")
    assert "value='alice/blog'" in start and f"value='{SITE}'" in start  # (from where it is)
    assert f"<a href='{SITE}'>" in start and f"<a href='{UP}'>Make your own</a>" in start
    steps = []
    w.step = lambda text, done=None, total=None: steps.append((text, done, total))
    page = post(w, "setup/create", name="Alice", repo="alice/blog", token="t", branch="main",
                location=SITE, passphrase=PASS, again=PASS)
    said = list(dict.fromkeys(t for t, _, _ in steps))  # (what the page is shown, as it goes)
    assert said == ["Reading the app", "Moving it to app/", "Making your keys", "Publishing your site",
                    "Checking GitHub Pages"]
    for counted in ("Reading the app", "Moving it to app/", "Publishing your site"):  # (with a bar)
        assert any(t == counted and n for t, _, n in steps), counted
    assert "Pages" not in page  # (on already, as the guide has them: nothing to say)
    assert f"<a href='{SITE}app/'>I've written it down</a>" in page  # (where it is now)
    files = r.files("main")
    assert b"Alice" in files["index.html"] and files["README.md"] == b"# readme"
    assert {"app/app.js", "app/index.html", "app/version.json", "404.html"} <= set(files)
    assert not {"app.js", "worker.js", "version.json", "emoji.json"} & set(files)  # (moved, not left behind)
    assert files["app/index.html"] == static_build.pages()["index.html"]

    w = StaticWeb(Client(tmp_path / "mine", Pages(), gh, master=None), here=SITE + "app/")  # (opened there)
    assert w.state() == "locked"
    post(w, "setup/unlock", passphrase=PASS)

    v = json.loads(upstream["version.json"])["version"]
    assert f"Version {v[:8]}, from {UP}" in get(w, "/app/settings/publish")
    assert "Up to date." in post(w, "app/check", back="/app/settings/publish")

    # a newer version upstream: a new bundle among its files
    old_zip = next(n for n in upstream if n.endswith(".zip"))
    shared = {k: v for k, v in static_build.shared_of(upstream).items() if k != old_zip}
    shared["coulomb-0123456789ab.zip"], shared["app.js"] = b"newer bundle", upstream["app.js"] + b"\n// newer"
    was = json.loads(upstream["version.json"])["built"]
    upstream.clear()
    upstream.update({**shared, **static_build.pages(), "version.json": static_build.manifest(shared, UP, built=was + 60)})
    page = post(w, "app/check", back="/app/settings/publish")
    new = json.loads(upstream["version.json"])["version"]
    update = page[page.index("action=/app/app/update"):]
    assert f"Version {new[:8]} is there." in page and "Update alice/blog" in update and "name=token" not in update
    post(w, "app/update", back="/app/settings/publish")
    files = r.files("main")
    assert files["app/app.js"].endswith(b"// newer") and f"app/{old_zip}" not in files
    assert "app/coulomb-0123456789ab.zip" in files and b"Alice" in files["index.html"]  # (the site's left)
    m = json.loads(files["app/version.json"])
    assert (m["version"], m["repo"], m["branch"], m["source"]) == (new, "alice/blog", "main", UP)
    assert files["404.html"] == static_build.pages()["404.html"]
    assert "Up to date." in post(w, "app/check", back="/app/settings/publish")

    # a newer zip's files uploaded to the root again, over the site: opened there, it moves back
    site_before = {n: files[n] for n in ("index.html", "style.css")}
    newer = {**static_build.shared_of(upstream), "app.js": upstream["app.js"] + b"\n// newest"}
    newer = {**newer, **static_build.pages(), "version.json": static_build.manifest(newer, UP, built=was + 120)}
    for n, data in newer.items():
        r.push_file("main", n, data)
    assert r.files("main")["index.html"] == newer["index.html"]  # (the site's front page is the app's now)
    w = StaticWeb(Client(tmp_path / "mine", Pages(), gh, master=None), here=SITE)  # (opened at the site's address)
    post(w, "setup/unlock", passphrase=PASS)
    assert f"It's at <a href='{SITE}app/'>" in get(w, "/app/")
    files = r.files("main")
    assert files["index.html"] == site_before["index.html"] and files["style.css"] == site_before["style.css"]
    assert not {"app.js", "worker.js", "version.json"} & set(files)
    assert files["app/app.js"].endswith(b"// newest")
    assert json.loads(files["app/version.json"])["version"] == json.loads(newer["version.json"])["version"]

    # and an older copy over the root, with app/ opened as ever: app/ stays, the site's own come back
    # (its stylesheet among them: the rule for its picture)
    newest = {**static_build.shared_of(upstream), "app.js": upstream["app.js"] + b"\n// older"}
    newest = {**newest, **static_build.pages(), "version.json": static_build.manifest(newest, UP, built=1)}
    for n, data in newest.items():
        r.push_file("main", n, data)
    w = StaticWeb(Client(tmp_path / "mine", Pages(), gh, master=None), here=SITE + "app/")
    post(w, "setup/unlock", passphrase=PASS)
    files = r.files("main")
    assert files["index.html"] == site_before["index.html"] and files["style.css"] == site_before["style.css"]
    assert b"span.avatar.me" in files["style.css"] and "version.json" not in files
    assert files["app/app.js"].endswith(b"// newest") and "app.js" not in files

    # a newer one over the root (made later), app/ opened: the newer goes to app/, and the page says so
    built = json.loads(files["app/version.json"])["built"]
    assert isinstance(built, int) and built > 1
    later = {**static_build.shared_of(upstream), "app.js": upstream["app.js"] + b"\n// later"}
    later = {**later, **static_build.pages(), "version.json": static_build.manifest(later, UP, built=built + 60)}
    for n, data in later.items():
        r.push_file("main", n, data)
    w = StaticWeb(Client(tmp_path / "mine", Pages(), gh, master=None), here=SITE + "app/")
    page = post(w, "setup/unlock", passphrase=PASS)
    assert f"It's at <a href='{SITE}app/'>" in page
    files = r.files("main")
    assert files["app/app.js"].endswith(b"// later") and "app.js" not in files
    assert json.loads(files["app/version.json"])["built"] == built + 60
    assert files["style.css"] == site_before["style.css"]
    assert "It's at" not in get(w, "/app/")


def test_deploy_makes_the_repository_and_turns_pages_on():
    """static_build --deploy: the first copy, straight to a repository of one's own."""
    import json

    from coulomb_app import static_build
    from coulomb_app.deploy import GitHub
    from tests.fake_github import FakeGitHubAccount

    gh = FakeGitHubAccount("alice")
    shared = static_build.shared_of(static_build.files())
    assert GitHub("t", gh).update("alice/blog", shared, make=True) == "https://alice.github.io/blog/app/"
    r = gh.repos["alice/blog"]
    assert r.pages == {"branch": "main", "path": "/"}
    files = r.files("main")
    assert json.loads(files["app/version.json"])["repo"] == "alice/blog"
    assert files["404.html"] == static_build.pages()["404.html"]


def test_one_commit_a_post_and_none_while_idle(tmp_path):
    """Each commit is a Pages build: a post is one (what it made, and what the post before left to
    take out), and an idle app makes none -- even through a browser's cache, which keeps a GET's
    answer by its address (the branch is read at a new one each time)."""
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"
    cache: dict = {}

    def cached(method, path, body=None):
        if method == "GET" and path in cache:
            return cache[path]
        out = gh(method, path, body)
        if method == "GET":
            cache[path] = out
        return out

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    w = browser(tmp_path / "b", Web(), github=Net(cached))
    post(w, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    for i in range(4):
        n = len(gh.commits)
        post(w, "post", text=f"post {i}")
        assert len(gh.commits) == n + 1, i
    n = len(gh.commits)
    for i in range(12):  # (a minute of the worker's ticks, nothing done)
        w.retry_at = 0.0
        w.tick(now=10**10 + i * 5)
    assert len(gh.commits) == n

    # posts a few seconds apart: one commit, once they've stopped for a while (BATCH_S)
    t = 10**10 + 100
    w.accounts["me"].synced = t + 10**6  # (no syncs in the way)
    for i in range(3):
        post(w, "post", published=False, text=f"quick {i}")
        for _ in range(2):  # (the worker's ticks between them)
            t += 2
            w.tick(now=t)
    assert len(gh.commits) == n
    t += w.batch_quiet
    w.tick(now=t)
    assert len(gh.commits) == n + 1 and not w.accounts["me"].p.status()["pending"]
    # and one that keeps on: out once the first has waited long enough
    for i in range(20):
        post(w, "post", published=False, text=f"steady {i}")
        t += 5
        w.tick(now=t)
        if len(gh.commits) > n + 1:
            break
    assert len(gh.commits) == n + 2 and (i + 1) * 5 >= w.batch_most


def test_each_part_installs_from_a_copy(tmp_path):
    """A copy's folder has each projection's manifest and icons (addressed from the folder,
    wherever it is) and a service worker; its pages link theirs (static.js points /app/ at it)."""
    import json

    from coulomb_app import static_build

    got = static_build.files(apps=["social", "chat"])
    m = json.loads(got["manifest-chat.webmanifest"])
    assert m["start_url"] == "./messages" and m["scope"] == "./" and m["name"] == "Coulomb Chat"
    assert all(i["src"].startswith("./icon-chat-") and i["src"][2:] in got for i in m["icons"])
    assert json.loads(got["manifest.webmanifest"])["share_target"]["action"] == "./share"
    assert "manifest-gallery.webmanifest" not in got and "sw.js" in got  # (only the parts it has)
    assert {"sw.js", "icon-chat-180.png", "manifest-chat.webmanifest"} <= set(json.loads(got["version.json"])["files"])
    roles, net, web = server()
    w = browser(tmp_path / "b", web, net)
    post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    assert "<link rel=manifest href=/app/manifest-chat.webmanifest" in get(w, "/app/messages")
    assert "<link rel=manifest href=/app/manifest.webmanifest" in get(w, "/app/")


def test_a_second_browser_joins_a_github_pages_identity(tmp_path, monkeypatch):
    """No inbox (nothing but GitHub Pages): the request and the grant's note go by the repository's
    pairing branch, sealed; the code is scanned, the words compared, one tap. The new browser needn't
    stay open: it finishes when next opened. Nothing readable, and no token, goes to GitHub."""
    from coulomb_app import profile

    monkeypatch.setattr(profile, "MAIL_EVERY_S", 0.0)
    token = "github_pat_DO_NOT_PUBLISH_0123456789"
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    def restarted(name):
        w = browser(tmp_path / name, Web(), github=Net(gh))
        post(w, "setup/unlock", passphrase=PASS)
        return w

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token=token, location=loc,
         passphrase=PASS, again=PASS)
    page = post(a, "devices/code", admin="1", back="/app/settings/devices")
    assert "<details><summary>Or paste" in page  # (it comes back by itself: pasting, if not)
    a2 = browser(tmp_path / "a2", Web(), github=Net(gh))
    page = post(a2, "setup/join", code=a.sess.pairing["code"], label="laptop", passphrase=PASS, again=PASS)
    assert "Waiting for your other device" in page and "Paste this" not in page
    words = html.unescape(re.search(r"class=check-words>([^<]+)<", page).group(1))
    note = gh.files("coulomb-pairing")
    assert len(note) == 1 and b"laptop" not in next(iter(note.values()))  # (sealed)
    assert ".github" not in "".join(note)  # (an orphan branch: nothing of the site's, no workflows)

    a = restarted("a")  # (the first device reloaded meanwhile: the code and its request are still there)
    page = get(a, "/app/settings/devices")
    assert "laptop" in page and words in page and "They match" in page
    pages_before = gh.refs["gh-pages"]
    page = post(a, "devices/approve", pair_id=a.sess.pairing["id"], request=re.search(
        r"name=request value='([^']+)'", page).group(1), back="/app/settings/devices")
    assert "Added laptop" in page and "Let laptop manage" not in page  # (the certificate went by the branch)
    assert gh.refs["gh-pages"] != pages_before  # (the grant published at once, not with the next batch)

    a2 = restarted("a2")  # (closed after joining, opened later: it finishes by itself)
    asked = lambda: json.loads(a2.handle("GET", "/app/events?c=devices", b"", {})[2])["devices"]
    assert asked() == 0  # (the waiting page's ask: answered in JSON, not sent to the setup page)
    a2.tick(now=10**10)
    assert a2.state() == "ready" and a2.accounts["me"].p.whoami()["admin"]
    assert asked() == 1 and asked() == 0  # (told once: the waiting page reloads)
    assert "coulomb-pairing" not in gh.refs  # (the branch is gone once read)
    post(a2, "post", text="from the second browser")
    assert b"from the second browser" in gh.files()["index.html"]
    assert not any(token.encode() in b for b in gh.blobs.values())  # (the token never reached GitHub)


def test_a_second_browser_joins_a_github_pages_identity_by_pasting(tmp_path, monkeypatch):
    """No inbox and the pairing branch out of reach: the new browser's request is pasted on the
    first, and the admin certificate back on the new one. Each restarts between steps (a reload where
    the device runs in the page): what's shown is kept."""
    from coulomb_app.profile import Profile

    monkeypatch.setattr(Profile, "_mailbox", lambda self: None)
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    def restarted(name):
        w = browser(tmp_path / name, Web(), github=Net(gh))
        post(w, "setup/unlock", passphrase=PASS)
        return w

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    page = post(a, "devices/code", admin="1", back="/app/settings/devices")
    code = a.sess.pairing["code"]
    a = restarted("a")
    page = get(a, "/app/settings/devices")
    assert "name=request" in page and "<details><summary>Or paste" not in page  # (no inbox: the box, open)
    assert a.sess.pairing["code"] == code
    a2 = browser(tmp_path / "a2", Web(), github=Net(gh))
    post(a2, "setup/join", code=code, label="laptop", passphrase=PASS, again=PASS)
    a2 = restarted("a2")
    page = get(a2, "/app/")
    assert "Waiting for your other device" in page and "Paste this on your other device" in page
    request = html.unescape(re.search(r"<textarea[^>]*>([^<]+)</textarea>", page).group(1))
    words = html.unescape(re.search(r"class=check-words>([^<]+)<", page).group(1))
    page = post(a, "devices/pasted", request=request[:40] + "\n" + request[40:], back="/app/settings/devices")
    assert words in page and "They match" in page
    page = post(a, "devices/approve", pair_id=a.sess.pairing["id"], request=request, back="/app/settings/devices")
    assert "Added laptop" in page and "Let laptop manage devices" in page
    a = restarted("a")
    page = get(a, "/app/settings/devices")
    assert "Make a code" in page  # (the code's used: none open)
    cert = html.unescape(re.search(r"Let laptop manage devices.*?<textarea[^>]*>([^<]+)</textarea>", page,
                                   re.DOTALL).group(1))
    a2.tick(now=10**10)
    assert a2.state() == "ready"
    page = get(a2, "/app/settings/devices")
    assert "Manage devices from here" in page
    page = post(a2, "devices/admin", cert=cert, back="/app/settings/devices")
    assert "may manage devices now" in page and "Manage devices from here" not in page
    assert "Let laptop" not in post(a, "devices/cert-done", back="/app/settings/devices")
    assert "Let laptop" not in get(restarted("a"), "/app/settings/devices")
    post(a2, "post", text="from the second browser")
    assert b"from the second browser" in gh.files()["index.html"]


def test_a_waiting_browser_starts_over(tmp_path, monkeypatch):
    """A join that won't finish (its code gone, the other device changed): "Start over" forgets
    this browser's half, and a new code works."""
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    post(a, "devices/code", back="/app/settings/devices")
    phone = browser(tmp_path / "phone", Web(), github=Net(gh))
    page = post(phone, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    assert "action=/app/setup/forget" in page
    from coulomb_app.profile import Profile

    def fails(self):
        raise OSError("GitHub said 401")

    with monkeypatch.context() as m:
        m.setattr(Profile, "check_grant", fails)
        phone.tick(now=10**10)
    page = get(phone, "/app/")
    assert "GitHub said 401" in page and "Checked <time" in page  # (a check that fails says so)
    post(a, "devices/cancel", back="/app/settings/devices")  # (that code's gone: it can't finish)
    phone = browser(tmp_path / "phone", Web(), github=Net(gh))
    post(phone, "setup/unlock", passphrase=PASS)
    page = post(phone, "setup/forget")
    assert phone.state() == "new" and "Add this browser to my identity" in page
    post(a, "devices/code", back="/app/settings/devices")
    page = post(phone, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    assert "Waiting for your other device" in page and phone.state() == "waiting"


def test_the_opening_screen_says_its_version(tmp_path):
    """The running Python's version at the foot (its bundle's hash), and the site's when it has
    another: this browser hasn't picked the new one up yet."""
    w = browser(tmp_path / "w", None)
    assert "class='muted version'" not in get(w, "/app/")  # (not known: nothing said)
    w.bundle, w.here = "coulomb-734c3d9ca9c9.zip", "https://alice.github.io/app/"
    site = {"files": ["app.js", "coulomb-734c3d9ca9c9.zip"]}
    w.fetch_url = lambda url: json.dumps(site).encode() if url.endswith("version.json") else None
    page = get(w, "/app/")
    assert "Version 734c3d9c</p>" in page and "data-reload-app" in page
    site["files"] = ["coulomb-9a8b7c6d5e4f.zip"]
    w._site_bundle = (0.0, None)  # (a minute later)
    assert "Version 734c3d9c · on the site: 9a8b7c6d" in get(w, "/app/")
    # a running copy notices by itself (its tick, every UPDATE_S): open pages are told (/events)
    site["files"] = ["coulomb-734c3d9ca9c9.zip"]
    w._site_bundle = (0.0, None)
    w.tick()
    assert w.update() is None
    site["files"] = ["coulomb-fedcba987654.zip"]
    w.tick()
    assert w.update() is None  # (not looked at again yet)
    w._site_bundle = (0.0, w._site_bundle[1])  # (UPDATE_S later)
    w.tick()
    assert w.update() == "fedcba98"


def test_check_now_and_an_approval_not_yet_published(tmp_path, monkeypatch):
    """The phone's "Check now" says what it finds: not approved, approved but not on the site yet
    (the desktop's publish failed: it says so too), or set up. Requests left by joins given up
    don't stay on the pairing branch."""
    from coulomb_app import profile

    monkeypatch.setattr(profile, "MAIL_EVERY_S", 0.0)
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    post(a, "devices/code", back="/app/settings/devices")
    old = browser(tmp_path / "old", Web(), github=Net(gh))  # (a join given up)
    post(old, "setup/join", code=a.sess.pairing["code"], label="old", passphrase=PASS, again=PASS)
    post(a, "devices/cancel", back="/app/settings/devices")
    phone = browser(tmp_path / "phone", Web(), github=Net(gh))
    post(a, "devices/code", back="/app/settings/devices")  # (a new code: the old request is cleared away)
    assert "coulomb-pairing" not in gh.refs  # (nothing else on it: the branch went too)

    page = post(phone, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    assert "Check now" in page
    assert "Not approved yet" in post(phone, "setup/check")

    page = get(a, "/app/settings/devices")
    request = re.search(r"name=request value='([^']+)'", page).group(1)
    real = profile.Profile.flush
    monkeypatch.setattr(profile.Profile, "flush", lambda self: {**self.status(), "published": False})
    page = post(a, "devices/approve", published=False, pair_id=a.sess.pairing["id"], request=request,
                back="/app/settings/devices")
    assert "Added phone, but your site doesn't have it yet" in html.unescape(page)
    assert "doesn't list this browser yet" in html.unescape(post(phone, "setup/check"))
    monkeypatch.setattr(profile.Profile, "flush", real)
    ticked(a)  # (the desktop publishes after all)
    post(phone, "setup/check")
    assert phone.state() == "ready"
    phone.tick(now=10**10)  # (the note picked up: the branch is gone)
    assert "coulomb-pairing" not in gh.refs


def test_a_join_cut_short_carries_on(tmp_path, monkeypatch):
    """The grant seen and the device's start from its checkpoint begun, then the network gone
    before the pull: the next check goes on from there ("bootstrap needs a fresh device", stuck
    for good, before)."""
    from coulomb.repo import Repo
    from coulomb_app import profile

    monkeypatch.setattr(profile, "MAIL_EVERY_S", 0.0)
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    post(a, "post", text="before the phone")
    post(a, "devices/code", back="/app/settings/devices")
    phone = browser(tmp_path / "phone", Web(), github=Net(gh))
    post(phone, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    page = get(a, "/app/settings/devices")
    post(a, "devices/approve", pair_id=a.sess.pairing["id"],
         request=re.search(r"name=request value='([^']+)'", page).group(1), back="/app/settings/devices")

    def offline(self, *args, **kw):
        raise OSError("network went")

    with monkeypatch.context() as m:
        m.setattr(Repo, "pull", offline)
        phone.tick(now=10**10)
    assert phone.state() == "waiting" and "network went" in get(phone, "/app/")
    phone = browser(tmp_path / "phone", Web(), github=Net(gh))  # (reopened later)
    post(phone, "setup/unlock", passphrase=PASS)
    post(phone, "setup/check")
    assert phone.state() == "ready"
    assert "before the phone" in get(phone, "/app/")


def test_devices_of_one_identity_see_each_others_posts(tmp_path, monkeypatch, caplog):
    """Two browsers of one GitHub Pages identity: what one publishes the other has at its next sync
    (from the site, as anyone reads it), not only once it publishes itself."""
    from coulomb_app import profile

    monkeypatch.setattr(profile, "MAIL_EVERY_S", 0.0)
    monkeypatch.setattr(profile, "OWN_EVERY_S", 0)
    gh = FakeGitHub(repo="alice/alice.github.io")
    loc = "https://alice.github.io/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            self.log.append(url)
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    a = browser(tmp_path / "a", Web(), github=Net(gh))
    post(a, "setup/create", name="Alice", repo=gh.repo, branch="gh-pages", token="t", location=loc,
         passphrase=PASS, again=PASS)
    post(a, "devices/code", admin="1", back="/app/settings/devices")
    b = browser(tmp_path / "b", Web(), github=Net(gh))
    post(b, "setup/join", code=a.sess.pairing["code"], label="phone", passphrase=PASS, again=PASS)
    page = get(a, "/app/settings/devices")
    post(a, "devices/approve", pair_id=a.sess.pairing["id"], request=re.search(
        r"name=request value='([^']+)'", page).group(1), back="/app/settings/devices")
    b.tick(now=10**10)
    assert b.state() == "ready"
    post(a, "post", text="from the desktop")
    reads, calls = len(Web.log), len(gh.calls)
    b.accounts["me"].p.sync()
    assert gh.calls[calls:] == []  # (the site as anyone reads it, not the API)
    assert "from the desktop" in get(b, "/app/")
    b.accounts["me"].p.sync()  # (nothing new: the head alone, unchanged)
    heads = [u for u in Web.log[reads:] if "/views/mine/" in u]
    assert gh.calls[calls:] == [] and len(heads) == 2
    monkeypatch.setattr(profile, "OWN_EVERY_S", 300)
    b.accounts["me"].p.sync()
    b.accounts["me"].p.sync()  # (not due again yet)
    assert len([u for u in Web.log[reads:] if "/views/mine/" in u]) == 3
    monkeypatch.setattr(profile, "OWN_EVERY_S", 0)
    post(b, "post", text="from the phone")
    a.accounts["me"].p.sync()
    assert "from the phone" in get(a, "/app/")
    # out of reach: said (logged, and kept for the page), and asked again later, not at every sync
    monkeypatch.setattr(profile, "OWN_EVERY_S", 300)
    p = b.accounts["me"].p
    p._own.clear()
    monkeypatch.setattr(Web, "get", lambda self, url, mutable=False: (_ for _ in ()).throw(OSError("offline")))
    with caplog.at_level("WARNING", logger="coulomb.sync"):
        p.sync()
    assert p.own_errors["other devices"] == "offline" and "offline" in caplog.text
    assert p._own["other devices"][1] == 300
    p._own["other devices"] = (0.0, 300.0)
    p.sync()
    assert p._own["other devices"][1] == 600  # (twice as long)
    acct = b.accounts["me"]
    acct.seen = 0.0
    b.handle("GET", "/app/events?hidden=1", b"", {})  # (a hidden tab: not someone using it)
    assert acct.seen == 0.0
    b.handle("GET", "/app/events", b"", {})
    assert acct.seen > 0
