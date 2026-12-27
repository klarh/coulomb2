"""The server's side of a web account's browser device (design C.L.7):
its sealed state under a lease, its inbox, what it reads, and its feed.
The browser device is played here by an ordinary Repo."""

import urllib.parse

import pytest

from coulomb.box import SEALED
from coulomb.codec import decode, encode
from coulomb.ids import b32
from coulomb.index import time_prefix
from coulomb.repo import Repo
from coulomb.serve import respond
from coulomb.sync import Selection, subscriptions
from coulomb_app.page_device import Recorder

from .test_hosted import Browser, Server


@pytest.fixture
def web(tmp_path):
    s = Server(tmp_path, browser_device=True)
    yield s
    s.web.stop()


def call(b, web, op, **req):
    status, _, out = respond(web.roles, "POST", f"/app/private/{op}", encode(req),
                             {"cookie": b.cookie, "x-csrf": b.csrf, "content-type": "application/cbor"}, web.web)
    return status, decode(out) if out[:1] != b"f" else out


def signed_up(web, name="alice", level="posts"):
    """level: how much the account trusts the server (posts: its messages are the browser device's)."""
    b = Browser(web)
    b.post("/app/signup", name=name, password="correct horse battery", password2="correct horse battery",
           level=level)
    b.get("/app/")
    return b


def test_lease_state_inbox_and_feed(web, tmp_path):
    server = web
    b = signed_up(server)
    acct = server.web.accounts["alice"]
    on = acct.run  # (the account's repo lives on its own thread)
    repo = on(lambda: acct.p.repo)

    status, got = call(b, server, "lease")
    assert status == 200 and got["version"] == 0 and got["chunks"] == {} and got["wid"] is None
    token, inbox = got["token"], got["inbox"]

    # the browser device: granted by the server's device, trusted with the box, writing to its inbox
    dev = Repo.join(tmp_path / "page", repo.iid, on(lambda: repo.envelope_bytes), "browser")
    status, got = call(b, server, "device", token=token, request=dev.device_request())
    assert status == 200
    wid = got["wid"]
    auth = on(lambda: repo.authority)
    g = auth.writers[wid]
    assert g["inbox"] == [inbox] and g.get("box", True) is not False and g["device"] not in auth.publishers
    dev.store.save_identity(auth)
    dev.keys["wid"] = wid

    note = dev.create({"type": "note", "text": "from the page"})
    sent = Recorder()
    dev.publish(sent)
    assert sent.files and all(p.startswith(("_c/", "coulomb/")) for p in sent.files)
    status, got = call(b, server, "change", token=token, version=0, put={"state": b"sealed state v1"},
                       files=sent.files)
    assert status == 200 and got["version"] == 1, got
    assert on(lambda: repo.store.entity(note).record["text"]) == "from the page"  # (pulled by the server's device)
    any_path = next(iter(sent.files))
    status, _, served = respond(server.roles, "GET", f"/app/inbox/alice/{any_path}", b"", {}, server.web)
    assert status == 200 and served == sent.files[any_path]

    # one change per version, from the lease's holder only
    assert call(b, server, "change", token=token, version=0, put={"state": b"stale"})[0] == 409
    assert call(b, server, "chunks", token=token, names=["state"])[1]["chunks"] == {"state": b"sealed state v1"}
    status, got = call(b, server, "lease")
    assert got["version"] == 1 and got["chunks"] == {"state": len(b"sealed state v1")} and got["wid"] == wid
    assert call(b, server, "chunks", token=token, names=["state"])[0] == 409  # (the old lease ended)
    token = got["token"]

    # the feed: the identity's sealed records, then only what's new
    on(lambda: repo.own_box.put({"type": "note", "text": "in the own box"}))  # (the box: the browser's now)
    status, feed = call(b, server, "feed", token=token, since=0)
    sealed = [i for i in feed["items"] if decode(i["record"] or encode({})).get("type") == SEALED]
    assert status == 200 and feed["reset"] and sealed and b32(repo.iid) in feed["envelopes"]
    on(lambda: repo.own_box.put({"type": "note", "text": "later"}))
    status, newer = call(b, server, "feed", token=token, since=feed["cursor"])
    assert not newer["reset"] and len([i for i in newer["items"]
                                       if decode(i["record"] or encode({})).get("type") == SEALED]) == 1

    # what the browser asks to have read is read with the follows
    signed_up(server, "bob")
    bob_iid = server.web.accounts["bob"].run(lambda: server.web.accounts["bob"].p.repo.iid)
    sel = Selection("time", time_prefix(SEALED)).to_cbor()
    status, _ = call(b, server, "change", token=token, version=1,
                     reads={b32(bob_iid): {"locations": [server.public + "s/bob/"], "selections": [sel]}})
    assert status == 200
    on(lambda: acct.p.sync())
    assert bob_iid in on(lambda: subscriptions(repo.store))


def page_device(web, b, path, key=b"\x07" * 32):
    """The browser device, as the page's worker runs it (here in-process)."""
    from coulomb_app.page_device import PageDevice

    def to_server(op, req):
        status, out = call(b, web, op, **req)
        if status == 409:
            return {"stale": True, "error": out["error"]}
        assert status == 200, out
        return out

    acct = web.web.accounts[b.name]
    return PageDevice(to_server, key, path, acct.run(lambda: acct.client.fetcher), net=web.web.net)


def test_a_message_reaches_the_browser_device(web, tmp_path):
    """Bob's server-side messaging reaches Alice's browser device: it
    published its device keys through the server, the server read Bob under
    the tags it asked for, and the feed brought his message to the page.
    Its state survives as sealed blocks; a second page takes over."""
    from coulomb_app.page_device import Stale

    from .test_hosted import follow_by_name

    alice, bob = signed_up(web, "alice"), signed_up(web, "bob")
    alice.name, bob.name = "alice", "bob"
    follow_by_name(alice, "bob")
    follow_by_name(bob, "alice")
    a, z = web.web.accounts["alice"], web.web.accounts["bob"]
    alice_id = a.run(lambda: a.p.whoami()["identity"])

    dev = page_device(web, alice, tmp_path / "page")
    dev.start()  # (granted: the switch-over, the server's device drops the box and messaging)
    assert a.run(lambda: not a.p.repo.box_trusted() and a.p.repo.authority.box.get("stale"))
    assert "data-device>" in alice.get("/app/messages")[1]  # (the server's page: only the page's device can draw it)
    assert "data-device>" not in alice.get("/app/people")[1]
    dev.sync()  # (its device keys, a new box key proposed, what to read: sent)
    a.run(lambda: web.web._sync(a))  # (adopted; the server's background sync)
    dev.sync()  # (its box key taken up: pair tags from it)
    assert dev.repo.authority.box["n"] in dev.repo.box_keyring() and not dev.repo.authority.box.get("stale")
    a.run(lambda: web.web._sync(a))
    assert a.run(lambda: set(a.p.repo.dm.devkeys(a.p.repo.iid))) == {dev.repo.keys["wid"]}  # (DMs: the page's)
    assert web.web._by_mailbox.get(web.web.devices["alice"].mailbox) == "alice" # (its wake-ups: this account's)
    a.woken, seen = False, a.versions["chat"]
    z.run(lambda: (z.p.sync(), z.p.send_message(alice_id, "hello, page"), z.p.flush()))
    assert a.woken and a.versions["chat"] > seen  # (Bob's delivery woke the page's device: open pages look)
    a.run(lambda: web.web._sync(a))
    looked, changed = [], dev._changed
    dev._changed = lambda: looked.append(changed()) or looked[-1]
    dev.sync()
    texts = [x["inner"].get("text") for x in dev.repo.items.newest(20)]
    assert "hello, page" in texts
    assert any(r.startswith("private/items/i/") for r in looked[-1])  # (the new item's file: sent)
    dev.sync()
    assert dev.sync() == {"files": 0, "blocks": 0, "handback": False, "done": False}  # (an idle sync changes nothing: sends nothing)
    assert not any(r.startswith("private/items/") for r in looked[-1])  # (... and looks at no item's file)
    del dev._changed
    assert not dev.call("feed", token=dev.token, since=dev.cursor)["reset"]  # (the feed: only what's new)

    # the message pages, drawn by the device; a reply sent from it reaches Bob
    from coulomb_app.page_shell import Shell

    bob_id = z.run(lambda: z.p.whoami()["identity"])
    shell = Shell(dev, dev.web, alice.csrf)
    # both shells carry what a part may ask of one (webpage's Shell* protocols)
    from coulomb_app import webpage as wp

    sess = next(iter(web.web.sessions.values()))
    for got, proto in ((shell.web, wp.ShellWeb), (shell.web.host, wp.ShellHost), (shell.acct, wp.ShellAccount),
                       (shell.sess, wp.ShellSession), (web.web, wp.ShellWeb), (web.web.host, wp.ShellHost),
                       (a, wp.ShellAccount), (sess, wp.ShellSession)):
        assert wp.missing(got, proto) == [], (type(got).__name__, proto.__name__)
    listed = shell.render("/app/messages")
    assert "hello, page" in listed["main"] and listed["wide"]
    # a notification's preview: drawn here, as the chat settings say; the server's says nothing
    assert shell.chat.notice(shell.p)["body"] == "1 unread chat"
    assert "<option value=none selected>" in shell.render("/app/settings/chat")["main"]
    shell.act("chat/previews", {"mode": "text", "back": "/app/settings/chat"})
    got = shell.chat.notice(shell.p)
    assert got["body"] == "hello, page" and got["url"] == "/app/messages/" + urllib.parse.quote(bob_id)
    assert web.web.notifier.what(a) == {}
    page = shell.render("/app/messages/" + bob_id)
    assert "hello, page" in page["main"] and "chat-compose" in page["main"]
    assert shell.render("/app/people") is None  # (the server's)
    found = shell.render("/app/messages?q=HELLO pa")["main"]  # (searched by the page's own index)
    assert "hello, page" in found and "?from=" in found
    assert "Nothing found" in shell.render("/app/messages?q=goodbye")["main"]
    assert dev.app.following()  # (Alice's follows, made by the server's device, reach the page's)
    assert "data-notify" in listed["main"] and dev.vapid  # (this server sends Web Push: notifications offered)
    went = shell.act("send", {"identity": bob_id, "text": "hello back, from the page",
                              "back": "/app/messages/" + bob_id})
    assert went == {"go": "/app/messages/" + bob_id}
    assert "hello back, from the page" in shell.render(went["go"])["main"]

    # an image from Bob: opened by the page's device (the server can't)
    import base64
    import re

    from .test_hosted import PNG

    z.run(lambda: (z.p.send_message(alice_id, "a picture", None, [{"data": base64.b64encode(PNG).decode(),
                                                                     "alt": ""}]), z.p.flush()))
    dev.sync()
    src = re.search(r"src='?(/app/chat-media/[^'\s>]+)", shell.render("/app/messages/" + bob_id)["main"]).group(1)
    got = shell.media(src)
    assert got["type"] == "image/png" and base64.b64decode(got["data"]) == PNG
    a.run(lambda: (a.p.sync(), a.p.flush()))  # (the server's device pulls and publishes the page's commits)
    z.run(lambda: z.p.sync())
    assert "hello back, from the page" in [m["text"] for m in z.run(lambda: z.p.conversation(alice_id))]

    # circles: their keys are the page's device's now; their pages and actions are drawn and done there
    went = shell.act("circles/create", {"name": "friends", "back": "/app/circles"})
    cid = went["go"].rsplit("/", 1)[1]
    assert "friends" in shell.render("/app/circles")["main"]
    shell.act("post", {"text": "only for friends", "circle": cid, "back": went["go"]})
    assert "only for friends" in shell.render(went["go"])["main"]
    assert shell.act("post", {"text": "public", "back": "/app/"}) is None  # (the server's)
    shell.act("circles/add", {"id": cid, "identity": bob_id, "back": went["go"] + "/members"})
    a.run(lambda: web.web._sync(a))
    z.run(lambda: z.p.sync())
    if cid in [v["id"] for v in z.run(lambda: z.p.circle_invites())]:
        z.run(lambda: z.p.circle_join(cid))
    assert cid in [c["id"] for c in z.run(lambda: z.p.circles())]  # (Bob's in: the page's device let him in)
    z.run(lambda: (z.p.post("from bob, in the circle", circle=cid), z.p.flush()))
    dev.sync()  # (what it reads: the circle's tags too)
    a.run(lambda: web.web._sync(a))
    dev.sync()
    assert "from bob, in the circle" in shell.render(went["go"])["main"]
    assert shell.act("chat/rooms-in-list", {"mode": "to_me", "back": "/app/messages"}) == {"go": "/app/messages"}
    assert "/app/settings/chat" in shell.render("/app/messages")["main"]  # (a gear to its settings)
    got = shell.render("/app/settings/chat")  # (drawn here: this device's search and storage)
    assert "Kept on this device" in got["main"] and "class=on>Chat</a>" in got["main"]
    assert shell.act("chat/storage", {"private_text.days": "90", "private_text.mb": "",
                                      "private_media.days": "", "private_media.mb": "500",
                                      "back": "/app/messages"}) == {"go": "/app/messages"}
    again = page_device(web, alice, tmp_path / "page2")
    again.start()  # (restored from the sealed blocks; the first page's lease is over)
    assert "hello, page" in [x["inner"].get("text") for x in again.repo.items.newest(20)]
    assert again.repo.keys["wid"] == dev.repo.keys["wid"]
    assert Shell(again, again.web, alice.csrf).p.preferences()["rooms_in_list"] == "to_me"  # (kept: the own box)
    kept = Shell(again, again.web, alice.csrf).p.storage()["policy"]  # (kept: the private tier)
    assert kept["private_text"] == {"days": 90, "mb": None} and kept["private_media"] == {"days": None, "mb": 500}
    with pytest.raises(Stale):
        dev.commit()

    # notifications: woken through this browser's Web Push subscription instead of the mailbox
    again.notify("https://push.example.test/sub/1")
    assert again.repo.dm.st["push"]["channel"] == {"kind": "webpush", "endpoint": "https://push.example.test/sub/1"}

    # a new password: the state key is wrapped for it too, then taken up by it
    again.stage_rewrap(b"\x08" * 32)
    moved = page_device(web, alice, tmp_path / "page3", key=b"\x08" * 32)
    moved.start()
    moved.commit()
    assert "hello, page" in [x["inner"].get("text") for x in moved.repo.items.newest(20)]
    with pytest.raises(Stale):
        page_device(web, alice, tmp_path / "page4").start()  # (the old password's key: no longer)


def test_pages_carry_the_browser_device(tmp_path, monkeypatch):
    """With browser devices on: pages load page.js and carry the session's
    token, the worker script names Pyodide and our Python, and the worker's
    Python (run here, its XHR answered by the server) starts the device."""
    import io
    import json
    import zipfile

    import coulomb.webio
    from coulomb_app import page_worker

    s = Server(tmp_path)
    s.web.stop()
    s.web = type(s.web)(s.roles, s.public, tmp_path / "web2", background=False, browser_device=True,
                        pyodide="https://example.test/pyodide/")
    try:
        b = signed_up(s)
        assert "/app/page.js" in b.last and "<meta name=csrf content='" + b.csrf + "'>" in b.last
        assert respond(s.roles, "GET", "/app/sw.js", b"", {}, s.web)[0] == 200
        status, _, js = respond(s.roles, "GET", "/app/page-worker.js", b"", {}, s.web)
        assert status == 200 and b'"pyodide": "https://example.test/pyodide/"' in js
        url = json.loads(js.split(b";\n", 1)[0][len(b"const CONFIG = "):])["bundle"]
        status, _, zipped = respond(s.roles, "GET", url, b"", {}, s.web)
        names = zipfile.ZipFile(io.BytesIO(zipped)).namelist()
        assert "coulomb_app/page_worker.py" in names and "coulomb/repo.py" in names

        def xhr(method, url, headers, body, timeout):
            status, _, out = respond(s.roles, method, url, body, {"cookie": b.cookie, **headers}, s.web)
            return status, out

        monkeypatch.setattr(coulomb.webio, "xhr_request", xhr)
        monkeypatch.setattr(page_worker, "DEVICE_DIR", str(tmp_path / "worker-device"))
        acct = s.web.accounts["alice"]
        monkeypatch.setattr("coulomb.transport.HttpFetcher", lambda: acct.run(lambda: acct.client.fetcher))
        hello = json.loads(page_worker.handle("hello", json.dumps([b.csrf])))["ok"]
        assert not hello["key"] and not hello["started"] and "messages" in hello["routes"]
        assert "error" in json.loads(page_worker.handle("sync", "[]"))  # (no key yet)
        page_worker.handle("key", json.dumps(["07" * 32]))
        got = json.loads(page_worker.handle("sync", "[]"))
        assert "ok" in got, got
        assert json.loads(page_worker.handle("conversations", "[]"))["ok"] == []
        drawn = json.loads(page_worker.handle("render", json.dumps(["/app/settings/chat"])))["ok"]
        assert "<" in drawn["main"] and b.csrf in drawn["main"]
    finally:
        page_worker._s.update(csrf=None, key=None, dev=None)
        s.web.stop()


def test_how_much_the_server_is_trusted(web, tmp_path):
    """Trusting the server fully, an account's pages run no browser device;
    "posts only" switches it over at the device's grant; trusting the server
    again, the browser device hands back the box and its history, and is
    revoked."""
    from .test_hosted import follow_by_name

    alice, bob = signed_up(web, "alice", "full"), signed_up(web, "bob", "full")
    alice.name, bob.name = "alice", "bob"
    follow_by_name(alice, "bob")
    follow_by_name(bob, "alice")
    a, z = web.web.accounts["alice"], web.web.accounts["bob"]
    alice_id = a.run(lambda: a.p.whoami()["identity"])
    page = alice.get("/app/messages")[1]
    assert "data-device>" not in page and "<meta name=csrf" not in page  # (the server draws; no device runs)
    assert call(alice, web, "device", token=call(alice, web, "lease")[1]["token"],
                request={"key": b"x"})[0] != 200  # (no switch-over the account didn't choose)
    assert "How much do you trust it?" in alice.get("/app/settings/devices")[1]

    alice.post("/app/devices/trust", level="posts", back="/app/settings/devices")
    page = alice.get("/app/messages")[1]
    assert "data-device>" in page and "<meta name=csrf" in page
    dev = page_device(web, alice, tmp_path / "page")
    dev.start()
    assert a.run(lambda: a.p.repo.box_refused())
    dev.sync()
    a.run(lambda: web.web._sync(a))
    dev.sync()
    a.run(lambda: web.web._sync(a))
    z.run(lambda: (z.p.sync(), z.p.send_message(alice_id, "to the page"), z.p.flush()))
    a.run(lambda: web.web._sync(a))
    dev.sync()
    assert "to the page" in [x["inner"].get("text") for x in dev.repo.items.newest(20)]

    n = dev.repo.authority.box["n"]
    alice.post("/app/devices/trust", level="full", back="/app/settings/devices")
    assert a.run(lambda: a.p.repo.box_trusted())
    assert "data-device>" not in alice.get("/app/messages")[1]  # (the server draws again)
    for _ in range(4):  # (its keyring delivered, the history sealed to it, then handed)
        if dev.sync()["done"]:
            break
        a.run(lambda: web.web._sync(a))
    assert dev.done
    assert a.run(lambda: not any(d["active"] and not d["this"] for d in a.p.devices()))  # (the page's: revoked)
    assert "<meta name=csrf" not in alice.get("/app/messages")[1]
    a.run(lambda: web.web._sync(a))
    assert a.run(lambda: a.p.repo.authority.box["n"]) > n  # (a box key the page's device never held)
    texts = a.run(lambda: [x["inner"].get("text") for x in a.p.repo.items.newest(20)])
    assert "to the page" in texts  # (the history came back with it)
    z.run(lambda: (z.p.sync(), z.p.send_message(alice_id, "to the server again"), z.p.flush()))
    for _ in range(2):  # (sealed to the page's device, which Bob still knew: a reset, then sent again)
        a.run(lambda: web.web._sync(a))
        z.run(lambda: (z.p.sync(), z.p.flush()))
    a.run(lambda: web.web._sync(a))
    assert "to the server again" in alice.get("/app/messages/" + z.run(lambda: z.p.whoami()["identity"]))[1]
    found = alice.get("/app/messages?q=again")[1]  # (searched by the server's device, trusted again)
    assert "to the server again" in found and "to the page" not in found
    assert "to the page" in alice.get("/app/messages?q=page")[1]  # (the history handed back: indexed too)


def test_rooms_from_the_browser_device(web, tmp_path):
    """What the browser device says in a room reaches the room: its commits
    published by the server, the sequencer then told by the device itself.
    Its rooms' logs and read marks are in its private tier: sealed, and
    back after a reload."""
    import html
    import re
    import urllib.parse

    from coulomb_app.page_shell import Shell

    alice, bob = signed_up(web, "alice"), signed_up(web, "bob", level="full")  # (bob: his server's device)
    alice.name, bob.name = "alice", "bob"
    a, z = web.web.accounts["alice"], web.web.accounts["bob"]
    _, page = bob.post("/app/rooms/new", name="Lobby", about="", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    bob.post("/app/rooms/say", room=rid, text="welcome", back="/app/rooms/" + rid)
    code = html.unescape(re.search(r"<p><span class=copyable><code>([^<]+)</code>", bob.get("/app/info/room/" + rid)[1]).group(1))

    dev = page_device(web, alice, tmp_path / "page")
    dev.start()
    dev.sync()
    a.run(lambda: web.web._sync(a))
    dev.sync()
    shell = Shell(dev, dev.web, alice.csrf)
    assert shell.act("rooms/join", {"code": code, "back": "/app/rooms/join"})["go"].endswith(rid)
    a.run(lambda: web.web._sync(a))
    dev.sync()
    assert "welcome" in shell.render("/app/rooms/" + rid)["main"]
    shell.act("rooms/say", {"room": rid, "text": "hello from the page", "back": "/app/rooms/" + rid})
    assert dev.repo.items.config("chat.rooms.outbox") == []  # (published by the server, then announced)
    z.run(lambda: z.p.sync())
    _, page = bob.get("/app/rooms/" + rid)
    assert "hello from the page" in page

    # its log and read mark: in the private tier (nothing of the room in the clear), and kept on the server
    dev.sync()
    shell.render("/app/rooms/" + rid)
    room_id = dev.chat.rooms.joined()
    assert room_id and dev.chat.rooms.summary(next(iter(room_id)))["new"] == 0
    raw = b"".join(f.read_bytes() for f in (dev.path / "cache").rglob("*") if f.is_file())
    assert urllib.parse.unquote(rid).encode() not in raw and not list((dev.path / "cache").rglob("*room*"))
    again = page_device(web, alice, tmp_path / "page2")
    again.start()
    rooms = again.chat.rooms
    r = next(iter(rooms.joined()))
    assert rooms._log(r)["seq"] >= 2 and rooms.summary(r)["new"] == 0  # (read here before: still read)


def test_the_gallery_with_a_browser_device(tmp_path):
    """The gallery is the server's device's, as the posts are: its tab works the same."""
    import re

    from .test_hosted import PNG

    s = Server(tmp_path, browser_device=True, apps=("social", "chat", "gallery"))
    try:
        b = signed_up(s)
        assert "<span>Gallery</span></a>" in b.get("/app/")[1]
        _, page = b.post("/app/gallery/post", text="from the gallery", alt="the dot", files=[("dot.png", PNG)])
        assert "from the gallery" in page and "alt='the dot'" in page
        pid = re.search(r"action=/app/gallery/comment.*?name=on value='([^']+)'", page).group(1)
        _, page = b.post("/app/gallery/comment", on=pid, text="my own comment", back="/app/gallery/p/" + pid)
        assert "my own comment" in page
        assert f"/app/gallery/p/{pid}" in b.get("/app/gallery")[1]
    finally:
        s.web.stop()


def test_a_gallery_circle_from_the_browser_device(tmp_path):
    """A circle's picture posts are the browser device's, as its circles are: posted, drawn,
    opened (its pictures too), answered and reacted to there; what isn't a circle's (the
    public grid, posts to it) stays the server's. A member whose server opens circles
    sees it on the server's pages."""
    import base64
    import re
    import urllib.parse

    from coulomb_app.page_shell import Shell

    from .test_hosted import PNG, follow_by_name

    s = Server(tmp_path, browser_device=True, apps=("social", "chat", "gallery"))
    try:
        alice, bob = signed_up(s, "alice"), signed_up(s, "bob", level="full")
        alice.name, bob.name = "alice", "bob"
        bob_id = follow_by_name(alice, "bob")
        follow_by_name(bob, "alice")
        a, z = s.web.accounts["alice"], s.web.accounts["bob"]
        dev = page_device(s, alice, tmp_path / "page")
        dev.start()
        dev.sync()
        a.run(lambda: s.web._sync(a))
        dev.sync()
        shell = Shell(dev, dev.web, alice.csrf)
        assert shell.gallery is not None and dev.gallery is not None
        assert shell.render("/app/gallery") is None  # (the public grid: the server's)
        assert shell.render("/app/gallery/p/x") is None and shell.render("/app/settings/gallery") is None

        went = shell.act("circles/create", {"name": "family", "back": "/app/circles"})
        cid = went["go"].rsplit("/", 1)[1]
        home = f"/app/gallery/circle/{cid}"
        assert "data-device>" in alice.get(home)[1]  # (the server can't draw it: only the page's device)
        assert home in shell.render("/app/gallery/circles")["main"]
        got = shell.render(home)["main"]
        assert "family" in got and f"name=circle value='{cid}'" in got and "No pictures here yet" in got
        pic = [("images", "dot.png", base64.b64encode(PNG).decode())]
        assert shell.act("gallery/post", {"text": "public", "back": "/app/gallery"}, pic) is None  # (the server's)
        went = shell.act("gallery/post", {"text": "just us #home", "circle": cid, "back": home}, pic)
        assert went["go"].startswith(home + "/p/")
        here = went["go"]
        pid = urllib.parse.unquote(here.rsplit("/", 1)[1])
        got = shell.render(here)["main"]
        assert "just us" in got and "🔒 family" in got
        src = re.search(r"<img [^>]*src='(/app/gallery/sealed/[^']+)'", got).group(1)
        opened = shell.media(src)
        assert opened["type"] == "image/png" and base64.b64decode(opened["data"]) == PNG
        assert here in shell.render(home)["main"]
        shell.act("gallery/comment", {"on": pid, "text": "a note to us", "back": here})
        shell.act("gallery/react", {"id": pid, "on": "1", "key": "🌅", "back": here})
        got = shell.render(here)["main"]
        assert "a note to us" in got and "🌅 1" in got
        went = shell.act("gallery/edit", {"id": pid, "text": "just us, again", "stack": "1", "back": here})
        assert went == {"go": here} and "just us, again" in shell.render(here)["main"]
        assert "just us" not in alice.get("/app/gallery")[1]

        # Bob, let in: his server opens circles, and draws it on its own pages
        shell.act("circles/add", {"id": cid, "identity": bob_id, "history": "1", "back": home + "/members"})
        a.run(lambda: (s.web._sync(a), a.p.sync(), a.p.flush()))
        z.run(lambda: z.p.sync())
        if cid in [v["id"] for v in z.run(lambda: z.p.circle_invites())]:
            z.run(lambda: z.p.circle_join(cid))
        dev.sync()
        a.run(lambda: (s.web._sync(a), a.p.sync(), a.p.flush()))
        z.run(lambda: z.p.sync())
        _, page = bob.get(home)
        assert "just us, again" in page
        _, page = bob.get(f"{home}/p/{pid}")
        assert "a note to us" in page
        bob.post("/app/gallery/comment", on=pid, text="from bob", back=f"{home}/p/{pid}")
        z.run(lambda: z.p.flush())
        a.run(lambda: s.web._sync(a))
        dev.sync()
        assert "from bob" in shell.render(here)["main"]

        went = shell.act("gallery/delete", {"id": pid, "photo": "1", "circle": cid, "back": here})
        assert went == {"go": home} and here not in shell.render(home)["main"]
    finally:
        s.web.stop()


def test_gallery_circles_without_the_social_part(tmp_path):
    """With no social part, the gallery keeps the circles: made and drawn by the browser device there."""
    from coulomb_app.page_shell import Shell

    s = Server(tmp_path, browser_device=True, apps=("chat", "gallery"))
    try:
        alice = signed_up(s, "alice")
        alice.name = "alice"
        dev = page_device(s, alice, tmp_path / "page")
        dev.start()
        shell = Shell(dev, dev.web, alice.csrf)
        assert "/app/circle/" not in shell.render("/app/gallery/circles")["main"]
        went = shell.act("circles/create", {"name": "family", "back": "/app/gallery/circles"})
        assert went["go"].startswith("/app/gallery/circle/")
        cid = went["go"].rsplit("/", 1)[1]
        assert "family" in shell.render("/app/gallery/circles")["main"]
        assert "1 member" in shell.render(f"/app/gallery/circle/{cid}/members")["main"]
        went = shell.act("circles/leave", {"id": cid, "back": f"/app/gallery/circle/{cid}"})
        assert went["go"] == "/app/gallery/circles"
    finally:
        s.web.stop()
