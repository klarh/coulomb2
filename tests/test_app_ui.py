"""Smoke test of the Toga UI on Toga's dummy backend: set up an identity,
post (saved locally, then published by the flusher), visit every view,
manage destinations, add a second identity, switch, and remove one (the
client is tested separately)."""

import typing

import pytest

toga = pytest.importorskip("toga")
pytest.importorskip("toga_dummy")


def texts(widget):
    """Every label's text under a widget."""
    out = []
    for c in getattr(widget, "children", ()):
        if isinstance(c, toga.Label):
            out.append(c.text)
        out += texts(c)
    return out


def widgets(widget):
    for c in getattr(widget, "children", ()):
        yield c
        yield from widgets(c)


def test_app_flow(tmp_path, monkeypatch):
    from coulomb_app import app as appmod
    from coulomb_app.controller import Client
    from tests.fake_github import FakeGitHub

    monkeypatch.setenv("TOGA_BACKEND", "toga_dummy")
    monkeypatch.setenv("COULOMB_APP_DIR", str(tmp_path / "dev"))
    gh = FakeGitHub()
    real = Client.__init__
    monkeypatch.setattr(Client, "__init__", lambda self, base: real(self, base, None, gh))

    app = appmod.main()
    loop = app.loop
    run = loop.run_until_complete
    run(app.show_current())  # startup schedules it; run it to completion here
    assert app.screen == "setup"
    app.name_in.value = "Alice"
    app.loc_in.value = "https://alice.github.io/site/"
    app.repo_in.value = gh.repo
    app.token_in.value = "t0ken"
    run(app.on_setup(None))
    assert app.status.text == "", app.status.text
    assert app.screen == "recovery"
    run(app.flush_now())
    assert "index.html" in gh.files()

    app.go("home")
    run(app._home_loaded())
    assert app.sync_pill.text == "Published"
    assert "No posts yet" in " ".join(texts(app.page_box))
    app.compose.value = "hello from the app <b>not bold</b>"
    run(app.on_post(toga.Button("x")))
    assert app.status.text == "" and app.compose.value == ""
    assert app.sync_pill.text == "Publishing…"
    assert "hello from the app <b>not bold</b>" in texts(app.page_box)  # before it's published
    run(app.flush_now())
    assert "hello from the app" in gh.files()["index.html"].decode() and app.sync_pill.text == "Published"

    app.compose.value = "   "
    run(app.on_post(toga.Button("x")))  # ignored

    # every view renders
    for view in ("site", "people", "messages", "devices", "publish", "you"):
        app.go(view)
        assert app.screen == view
        settle(run)
    app.go("people")
    run(app._people_loaded())
    assert "Nobody yet." in texts(app.following_box)
    app.go("messages")
    run(app._chats_loaded())
    assert "Nothing here yet." in texts(app.chats_box)
    run(app.open_new_chat())
    assert "Follow someone first (under People)." in texts(app.root)
    buttons = [getattr(w, "text", None) for w in widgets(app.root)]
    assert "🔒 New group" in buttons and "🌐 New room" not in buttons  # (a group needs no sequencer; a room does)
    run(app.open_new_group())
    assert app.screen == "messages" and app.new_group_who == []
    assert any(t.startswith("It works through your sites alone.") for t in texts(app.root))
    run(app.on_create_group(None))  # nobody chosen: an error on the status line, not a crash
    assert app.status.text.startswith("Creating the group failed"), app.status.text
    app.go("messages")
    # the group screen, fed a canned group (its data path is tested in test_app_messages)
    real_run = app.run
    bob = {"identity": "c1ibob", "name": "Bob", "me": False}
    canned = {"group": {"id": "ab" * 16, "name": "Book club", "code": "0123456789",
                        "members": [{"identity": "c1ime", "name": "Me", "me": True}, bob],
                        "messages": [{"id": "01", "at": 1, "notice": "You joined, with Bob"},
                                     {"id": "02", "ref": "aa" * 32, "at": 2, "mine": False, "text": "page 40?",
                                      "from": "c1ibob", "name": "Bob", "edited": None, "deleted": False,
                                      "reactions": {"👍": {"n": 1, "mine": True, "names": ["Me"]}}, "reply": None},
                                     {"id": "03", "ref": "bb" * 32, "at": 3, "mine": True, "text": "yes",
                                      "from": "c1ime", "name": "Me", "edited": 4, "deleted": False, "reactions": {},
                                      "reply": {"ref": "aa" * 32, "name": "Bob", "text": "page 40?"}},
                                     {"id": "04", "ref": "cc" * 32, "at": 5, "mine": False, "text": "message deleted",
                                      "from": "c1ibob", "name": "Bob", "edited": None, "deleted": True,
                                      "reactions": {}, "reply": None},
                                     {"id": "0f", "at": 5, "notice": "A message from Bob couldn't be opened yet",
                                      "unopened": True}]},
              "mark_read": None, "chat_health": {"state": "waiting", "unopened": 1},
              "following": [bob, {"identity": "c1icarol", "name": "Carol"}]}

    async def fake_run(label, method, *args):
        return canned[method] if method in canned else await real_run(label, method, *args)

    app.run = fake_run
    app.open_group("ab" * 16)
    run(app._chat_loaded())
    assert "Book club 🔒" in texts(app.chat_title) and "page 40?" in texts(app.msg_list)
    shown = texts(app.msg_list)
    assert "↪ Bob: page 40?" in shown and "Message deleted" in shown and shown.count("Bob") == 2  # (once per run)
    assert "👍 1 ✓" in [getattr(w, "text", None) for w in widgets(app.msg_list) if isinstance(w, toga.Button)]
    assert any(t.endswith("· edited") for t in shown)
    assert "1 message not opened yet" in texts(app.chat_title)
    buttons = [getattr(w, "text", None) for w in widgets(app.root) if isinstance(w, toga.Button)]
    assert "Ask again" in buttons and "Dismiss" in buttons

    def press(box, label, nth=0):
        [w for w in widgets(box) if getattr(w, "text", None) == label][nth].on_press()

    press(app.msg_list, "…")  # (page 40?)
    press(app.msg_list, "Reply")
    assert any(t.startswith("Replying to Bob") for t in texts(app.msg_ctx["banner"]))
    press(app.msg_list, "…", 1)  # (yes: mine)
    press(app.msg_list, "Edit")
    assert app.msg_in.value == "yes" and "Editing your message" in texts(app.msg_ctx["banner"])
    # polling needs no live service: sooner while a conversation is open, slower after failures
    from coulomb_app.app import POLL
    assert app.poll_delay(0) == POLL[0] and app.poll_delay(1) == POLL[1] and app.poll_delay(9) == POLL[2]
    canned["group"]["messages"].append({"id": "05", "ref": "dd" * 32, "at": 6, "mine": False, "text": "new one",
                                        "from": "c1ibob", "name": "Bob", "edited": None, "deleted": False,
                                        "reactions": {}, "reply": None})
    assert run(app.background_sync()) and "new one" in texts(app.msg_list)
    assert app.status.text == ""  # quietly
    # live: a light check redraws only when something arrived; an open message menu waits
    canned["receive"] = {"changed": True, "unread": 2}
    real_call = app.call

    async def fake_call(method, *args):  # (the check is quiet: call, not run)
        return canned[method] if method == "receive" else await real_call(method, *args)

    app.call = fake_call
    canned["group"]["messages"].append({"id": "06", "ref": "ee" * 32, "at": 7, "mine": False, "text": "live one",
                                        "from": "c1ibob", "name": "Bob", "edited": None, "deleted": False,
                                        "reactions": {}, "reply": None})
    press(app.msg_list, "…")
    assert run(app.live_once()) and app.unread == 2 and app.nav_chat.text == "Chat 2"
    assert "live one" not in texts(app.msg_list) and app.live_stale
    press(app.msg_list, "…")  # (closing it lets the update in)
    settle(run)
    assert "live one" in texts(app.msg_list)
    shown = app.msg_list.children[0]
    canned["receive"] = {"changed": True, "unread": 0}
    run(app.live_once())
    assert app.msg_list.children[0] is shown and app.nav_chat.text == "Chat"  # (same messages: not redrawn)

    async def sending(label, method, *args):  # (what's sent shows before the call returns)
        if method == "send_group":
            assert "sending…" in texts(app.msg_list) and app.msg_in.value == ""
            return None
        return await fake_run(label, method, *args)

    app.run = sending
    app.msg_in.value = "hi all"
    run(app.on_send_message(None))
    app.run, app.call = fake_run, real_call
    # images: a message's are fetched and shown; the box sends them
    import base64

    from tests.test_media import png
    canned["message_image"] = {"data": base64.b64encode(png()).decode(), "mime": "image/png"}
    canned["group"]["messages"].append({"id": "07", "ref": "ff" * 32, "at": 8, "mine": False, "text": "",
                                        "from": "c1ibob", "name": "Bob", "edited": None, "deleted": False,
                                        "reactions": {}, "reply": None, "link": None,
                                        "images": [{"mime": "image/png", "alt": "a dot"}]})
    run(app._chat_loaded())
    settle(run)
    pic = next(w for w in widgets(app.msg_list) if isinstance(w, toga.Canvas))
    pic.on_press(10, 10)  # tapped: shown large, filling the window; a tap goes back
    assert app.main_window.content is not app.scroller
    big = next(w for w in widgets(app.main_window.content) if isinstance(w, toga.Canvas))
    big.on_press(5, 5)
    assert app.main_window.content is app.scroller
    sent = {}

    async def capture(label, method, *args):
        if method == "send_group":
            sent["args"] = args
            return None
        return await fake_run(label, method, *args)

    app.run = capture
    app._set_compose()  # (not editing any more)
    app.attach_to = (app.msg_ctx["images"], app.msg_ctx["attach"])
    app._add_images([("p.png", png())])
    run(app.on_send_message(None))
    assert sent["args"][-1][0]["data"] and app.msg_ctx["images"] == []
    app.run = fake_run
    # with a push service, the waker's long poll returns at a wake-up, and polling slows down
    from coulomb.crypto import SigningKey
    from coulomb.services import LocalNet, Push, call

    push = Push(SigningKey.generate())
    info = {"url": "https://push.example/push/", "key": push.key.public, "mailbox": bytes(16)}
    old_net, app.ctl.service_net = getattr(app.ctl, "service_net", None), LocalNet({info["url"]: push})
    tok = call(app.ctl.service_net, info, "register", {"channel": {"kind": "mailbox", "id": bytes(16)}})
    call(app.ctl.service_net, info, "wake", {"token": tok})
    assert app.wait_once(info) is True and app.wait_once({**info, "url": "https://gone/"}) is None
    app.ctl.service_net, app.push_on = old_net, True
    assert app.poll_delay(0) == POLL[1]
    app.push_on = False
    assert "You joined, with Bob · " in "".join(texts(app.msg_list))
    run(app.open_info())
    assert "Bob" in texts(app.grp_members) and any(t.startswith("Group code: 0123456789") for t in
                                                   texts(app.info_box))
    # a room: anyone can read it; a moderator can hide and ban
    canned["room"] = {"id": "c1oroom", "name": "Lobby", "about": "say hi", "code": "https://x/#c1oroom",
                      "owner": "c1ime", "ready": True, "listed": True, "mine": True, "mod": True,
                      "mods": [], "banned": [], "people": [bob], "messages": [
                          {"id": "c1o1", "from": "c1ibob", "name": "Bob", "at": 7, "text": "buy my stuff",
                           "edited": False, "mine": False, "reply": None, "reactions": {}, "hidden": True,
                           "new": True, "to_me": False}]}
    canned["mark_room_read"] = None
    app.open_room("c1oroom")
    run(app._chat_loaded())
    assert "Lobby 🌐" in texts(app.chat_title) and any("hidden by a moderator" in t for t in texts(app.msg_list))
    press(app.msg_list, "…")
    assert {"Unhide", "Ban Bob"} <= {getattr(w, "text", None) for w in widgets(app.msg_list)}
    run(app.open_info())
    assert "https://x/#c1oroom" in texts(app.info_box) and "Make moderator" in [
        getattr(w, "text", None) for w in widgets(app.info_box)]
    app.run = real_run
    app.go("messages")

    # drafts: sealed in the box, listed under the composer, posting one removes it
    app.go("home")
    settle(run)
    app.compose.value = "a draft for later"
    run(app.on_save_draft(None))
    assert app.status.text.startswith("Draft saved"), app.status.text
    assert "a draft for later" in texts(app.drafts_box)
    run(app.on_post(toga.Button("x")))
    run(app._drafts_loaded())
    assert texts(app.drafts_box) == []

    # destinations: add a folder mirror; it's published to on the next flush
    app.go("publish")
    app.add_kind.value = "Folder on this device"
    app._kind_changed(app.add_kind)
    app.folder_path.value = str(tmp_path / "mirror")
    app.add_serves.value = "https://alice.example/"  # it serves a second site address
    run(app.on_add_destination(None))
    assert app.status.text == "", app.status.text
    run(app.flush_now())
    mirror = tmp_path / "mirror"  # (page boundaries are content-defined: a post may be on an older page)
    assert "hello from the app" in "".join(p.read_text() for p in [mirror / "index.html", *mirror.glob("page/*.html")])
    run(app.refresh_destinations())
    assert texts(app.dest_list).count("Up to date") == 2
    assert {"https://alice.github.io/site/", "https://alice.example/"} <= set(texts(app.loc_list))
    run(app._loc_action("set_primary_location", "https://alice.example/")(None))
    assert app.status.text == "", app.status.text
    assert texts(app.loc_list)[0] == "https://alice.example/"
    app.go("people")
    run(app._people_loaded())
    assert "Site addresses (any of them works)" in texts(app.share_box)

    # a second identity with no destination yet
    app.go("you")
    app.show_setup()
    app.name_in.value = "Bob"
    app.loc_in.value = "https://bob.example/"
    app.dest_mode.value = appmod.LATER
    run(app.on_setup(None))
    bob = app.pid
    assert app.status.text == "" and len(app.ov["identities"]) == 2
    app.go("home")
    run(app._home_loaded())
    assert app.sync_pill.text == "Only on this device"

    # switch back to Alice from You
    app.go("you")
    alice = next(i["id"] for i in app.ov["identities"] if i["id"] != bob)
    run(app._switch(alice)(None))
    assert app.pid == alice and app.screen == "home"
    run(app.refresh_timeline())
    assert "hello from the app <b>not bold</b>" in texts(app.page_box)

    # remove Bob: a second step confirms
    run(app._switch(bob)(None))
    app.go("you")
    app._remove_confirm()
    assert any("Really remove" in t for t in texts(app.remove_box))
    run(app.on_remove(None))
    assert [i["id"] for i in app.ov["identities"]] == [alice] and app.pid == alice

    # a local-only identity set up with a folder (its address: the folder's file: URL)
    app.show_setup()
    app.name_in.value = "Carol"
    app.dest_mode.value = appmod.FOLDER
    app._dest_mode_changed(app.dest_mode)
    app.folder_path.value = str(tmp_path / "carol")
    run(app.on_setup(None))
    assert app.status.text == "", app.status.text
    run(app.flush_now())
    assert (tmp_path / "carol" / "index.html").exists()
    assert run(app.call("whoami", app.pid))["locations"][0] == (tmp_path / "carol").as_uri() + "/"
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "mine.txt").write_text("x")
    app.go("publish")
    app.add_kind.value = appmod.FOLDER
    app._kind_changed(app.add_kind)
    app.folder_path.value = str(tmp_path / "busy")
    run(app.on_add_destination(None))
    assert "already has files (mine.txt)" in app.status.text

    # errors go to the status line, not into the toolkit
    assert run(app.run("Joining", "join", "not an id", "https://x/", [])) is appmod.FAILED
    assert app.status.text.startswith("Joining failed")
    # no plaintext token on disk, and the UI knows the store isn't a keystore
    disk = b"".join(p.read_bytes() for p in (tmp_path / "dev").rglob("*") if p.is_file())
    assert b"t0ken" not in disk
    sec = run(app.call("security"))
    assert sec["store"] == "file" and not sec["secure"]


def make_app(tmp_path, monkeypatch):
    from coulomb_app import app as appmod
    from coulomb_app.controller import Client
    from tests.fake_github import FakeGitHub

    monkeypatch.setenv("TOGA_BACKEND", "toga_dummy")
    monkeypatch.setenv("COULOMB_APP_DIR", str(tmp_path / "dev"))
    gh = FakeGitHub()
    real = Client.__init__
    monkeypatch.setattr(Client, "__init__", lambda self, base: real(self, base, None, gh))
    app = appmod.main()
    run = app.loop.run_until_complete
    run(app.show_current())
    app.name_in.value = "Alice"
    app.loc_in.value = "https://alice.github.io/site/"
    app.repo_in.value = gh.repo
    app.token_in.value = "t0ken"
    run(app.on_setup(None))
    run(app.flush_now())
    return app, run, gh


def settle(run):
    """Let the UI's background tasks (loads, pictures) finish; the flusher and the syncer run forever."""
    import asyncio

    loop = run.__self__
    for _ in range(100):
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()
                   and not any(f in repr(t.get_coro()) for f in ("_flusher", "_syncer", "_waker", "_live", "_watch_pairing",
                                                                   "_auto_check"))]
        if not pending:
            return
        run(asyncio.wait(pending, timeout=2))


def walk(widget):
    yield widget
    for c in getattr(widget, "children", ()):
        yield from walk(c)


def press(run, widget, label):
    """Press the first button under `widget` whose text starts with `label`."""
    def find(w):
        if isinstance(w, toga.Button) and w.text.startswith(label):
            return w
        for c in getattr(w, "children", ()):
            if (b := find(c)) is not None:
                return b
        return None
    b = find(widget)
    assert b is not None, (label, texts(widget))
    b.on_press()  # the wrapped handler passes the widget itself
    settle(run)


def test_social_views(tmp_path, monkeypatch):
    """The app's views are the site's: post with an image, like, reply on
    the post's page, quote, tags, your site, delete, profile, devices."""
    from tests.test_media import png

    app, run, gh = make_app(tmp_path, monkeypatch)
    app.go("home")
    run(app._home_loaded())
    app._add_images([("p.png", png([(b"tEXt", b"where\0home")])), ("x.svg", b"<svg/>")])
    assert "x.svg: only PNG" in app.status.text and len(app.compose_ctx["images"]) == 1
    app.compose_ctx["images"][0]["alt"].value = "a red dot"
    app.compose.value = "first #hello"
    run(app.on_post(toga.Button("x")))
    settle(run)
    assert "first #hello" in texts(app.page_box) and "a red dot" in texts(app.page_box)
    first = app.page["cards"][0]
    assert first["embeds"][0]["held"] and first["embeds"][0]["id"] in app.blobs  # fetched and shown

    press(run, app.page_box, "React")  # (a row of emoji in place of the actions)
    press(run, app.page_box, "❤️")
    assert app.page["cards"][0]["my_reactions"] == ["❤️"] and app.page["cards"][0]["counts"]["react"] == {"❤️": 1}
    press(run, app.page_box, "React")
    press(run, app.page_box, "All emoji…")  # (the whole set, searchable)
    search = next(w for w in walk(app.page_box) if isinstance(w, toga.TextInput) and w.placeholder == "Search emoji")
    search.value = "rocket"
    press(run, app.page_box, "🚀")
    assert app.page["cards"][0]["counts"]["react"] == {"❤️": 1, "🚀": 1}
    press(run, app.page_box, "React")
    press(run, app.page_box, "All emoji…")
    search = next(w for w in walk(app.page_box) if isinstance(w, toga.TextInput) and w.placeholder == "Search emoji")
    search.value = "Thursday"  # (no emoji by that name) ... and Enter reacts with the text
    assert "No emoji by that name." in texts(app.page_box)
    search.on_confirm()
    settle(run)
    assert app.page["cards"][0]["counts"]["react"] == {"❤️": 1, "🚀": 1, "Thursday": 1}
    press(run, app.page_box, "Thursday 1 ✓")
    press(run, app.page_box, "🚀 1 ✓")
    press(run, app.page_box, "❤️ 1 ✓")  # (its chip takes it back)
    assert app.page["cards"][0]["counts"]["react"] == {}
    press(run, app.page_box, "React")
    press(run, app.page_box, "❤️")
    press(run, app.page_box, "Reply")  # the post's page, with a reply box
    assert app.route == ["post", first["id"]]
    app.compose.value = "half a thought"  # (what's being written survives what comes in meanwhile)
    real_call = app.call

    async def one_new(method, *args):
        return 1 if method == "sync" else await real_call(method, *args)

    app.call = one_new
    assert run(app.background_sync()) and app.compose.value == "half a thought" and app.page_stale
    app.call = real_call
    run(app.refresh_page())  # (and a redraw keeps it)
    assert app.compose.value == "half a thought"
    app.compose.value = "a reply"
    run(app.on_post(toga.Button("x")))
    assert [r["text"] for r in app.page["replies"]] == ["a reply"] and "Replies (1)" in texts(app.page_box)
    app.go_back()
    settle(run)
    assert app.route == ["home"]
    press(run, app.root, "Notifications")  # (only my own doings so far: none)
    assert app.route == ["notifications"] and "Nothing yet." in texts(app.page_box)
    app.go_back()
    settle(run)

    app.quote_post(next(c for c in app.page["cards"] if c["id"] == first["id"]))
    assert "Quoting" in texts(app.root)
    app.compose.value = "look at this"
    run(app.on_post(toga.Button("x")))
    q = app.page["cards"][0]
    assert q["text"] == "look at this" and q["quote"]["id"] == first["id"] and app.pending_quote is None

    # your site: index.html's data, its tags, a tag page
    app.go("site")
    settle(run)
    assert app.route == ["feed"] and "Alice" in texts(app.page_box)
    press(run, app.page_box, "Tags")
    assert app.route == ["tags"]
    press(run, app.page_box, "#hello")
    assert app.route == ["tag", "hello"] and [c["id"] for c in app.page["cards"]] == [first["id"]]
    run(app.flush_now())
    site = gh.files()
    assert "a reply" in site[f"post/{first['id']}.html"].decode() and "tag/hello.html" in site

    # delete (a second step confirms)
    app.go("home")
    settle(run)
    reply_card = next(c for c in app.page["cards"] if c.get("text") == "a reply")
    acts = app.card_actions(reply_card)
    app._delete_confirm(acts, reply_card)
    press(run, acts, "Delete")
    assert all(c.get("text") != "a reply" for c in app.page["cards"])

    # profile
    app.go("you")
    settle(run)
    app.prof_name.value = "Alice B."
    app.prof_bio.value = "sailing"
    app.new_avatar = png()
    run(app.on_save_profile(None))
    assert app.status.text.startswith("Saved") and app.identity()["name"] == "Alice B."
    run(app.flush_now())
    assert "Alice B." in gh.files()["index.html"].decode()

    # devices: this one, an admin, nothing to revoke
    app.go("devices")
    run(app._devices_loaded())
    assert any("this device" in t for t in texts(app.device_box))
    run(app._services_loaded())
    run(app._backup_loaded())
    assert "Not set up." in texts(app.backup_box)
    run(app.on_set_box_backup(None))
    key = next(w.value for w in widgets(app.root) if isinstance(w, toga.MultilineTextInput))
    app.go("devices")
    run(app._backup_loaded())
    assert "Set up." in texts(app.backup_box)
    app.backup_in.value = key
    run(app.on_restore_box(None))  # on a device that has the box already: nothing to add, and no error
    assert app.status.text.startswith("Box restored: 0 key(s)"), app.status.text
    assert "Witnesses" in texts(app.services_box)


def test_add_a_device_with_a_code(tmp_path, monkeypatch):
    """Devices → Add a device → Make a code; the new device (a client here)
    joins with it; without an inbox its request is pasted back, the words
    shown before granting; the new device's waiting screen shows them too."""
    from coulomb_app.controller import Client
    from tests.test_app_controller import Net

    orig = Client.__init__
    app, run, gh = make_app(tmp_path, monkeypatch)
    app.go("devices")
    settle(run)
    press(run, app.root, "Make a code")
    code = next(w.value for w in widgets(app.pair_box) if getattr(w, "value", "").startswith("coulomb-device:"))
    assert any(isinstance(w, toga.ImageView) for w in widgets(app.pair_box))  # the QR code
    code = code.upper()  # (as a camera reads it from the QR code)
    assert any("no inbox" in t for t in texts(app.pair_box))
    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            base = "https://alice.github.io/site/"
            return gh.files().get(url[len(base):]) if url.startswith(base) else None

    phone = Client.__new__(Client)
    orig(phone, tmp_path / "phone", Web(), Net(gh))
    joined = phone.join_with_code(code, "phone")
    assert not joined["sent"]
    app.grant_in.value = joined["request"]
    press(run, app.root, "Grant")
    assert joined["words"] in texts(app.grant_out)  # shown before granting
    press(run, app.grant_out, "Show emoji instead")  # the same check, as emoji
    shown = texts(app.grant_out)
    assert all(e in shown and name in shown for e, name in joined["emoji"]) and joined["words"] not in shown
    press(run, app.grant_out, "Show words instead")
    assert joined["words"] in texts(app.grant_out)
    press(run, app.grant_out, "Grant")
    assert any(t.startswith("Granted") for t in texts(app.grant_out))
    run(app.flush_now())
    assert phone.check_grant(joined["id"]) is True

    # the new device can read the code from a picture of the QR code
    from coulomb_app import qr

    shot = tmp_path / "code.png"
    shot.write_bytes(qr.png(qr.encode(code), scale=3))
    app.show_setup()
    app.mode.value = "Join my identity from another device"

    async def pick(dialog):
        return str(shot)

    monkeypatch.setattr(app.main_window, "dialog", pick)
    run(app.on_scan_picture(None))
    assert app.code_in.value == code and "Code read" in app.status.text
    app.check_emoji = True  # (the choice carries over to the other screen)
    app.show_waiting(None, joined["words"], sent=True, emoji=joined["emoji"])  # (how the new device's screen looks)
    assert joined["emoji"][0][1] in texts(app.root)
    app.check_emoji = False
    app.go("home")
    settle(run)


def test_circles_in_the_app(tmp_path, monkeypatch):
    """With a circle, a row of spaces: public and each circle; a circle's own
    feed, chat and members; the account's own views behind ⚙."""
    app, run, _gh = make_app(tmp_path, monkeypatch)
    app.go("home")
    run(app._home_loaded())
    settle(run)
    labels = lambda: [w.text for w in walk(app.root) if isinstance(w, toga.Button)]
    assert "🌐" not in labels() and "Devices" in labels()  # (no circles: as before)
    app.to_circles()
    settle(run)
    name = next(w for w in walk(app.page_box) if isinstance(w, toga.TextInput) and w.placeholder == "New circle")
    name.value = "Family Trip"
    press(run, app.page_box, "Create")
    assert app.route[0] == "circle" and app.space == app.route[1]
    shown = labels()
    assert {"🌐", "FT", "＋", "⚙", "Feed", "Chat", "Members"} <= set(shown)
    assert "Home" not in shown and "Devices" not in shown and "🔒 Family Trip" in texts(app.root)
    app.compose.value = "just us"
    run(app.on_post(toga.Button("x")))
    settle(run)
    card = app.page["cards"][0]
    assert card["text"] == "just us" and card["circle"]["name"] == "Family Trip"
    assert not any(t.startswith("Repost") for t in labels())
    press(run, app.root, "Members")
    assert app.route[0] == "circle-members" and "1 members" in texts(app.page_box)
    assert "Leave this circle" in labels()
    press(run, app.root, "Chat")
    assert app.chat["id"] == "circle-" + app.space and "Feed" in labels()
    press(run, app.root, "🌐")
    assert app.space is None and "Home" in labels() and "Feed" not in labels() and "Devices" not in labels()
    assert "just us" not in texts(app.page_box)  # (Home is public)
    press(run, app.root, "⚙")
    assert {"Devices", "Publish", "You"} <= set(labels()) and "Home" not in labels()
    press(run, app.root, "FT")
    settle(run)
    assert app.space == app.route[1] and "just us" in texts(app.page_box)
