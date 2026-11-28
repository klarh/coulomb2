"""Smoke test of the Toga UI on Toga's dummy backend: set up an identity,
post (saved locally, then published by the flusher), visit every view,
manage destinations, add a second identity, switch, and remove one (the
client is tested separately)."""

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
    assert "No posts yet" in " ".join(texts(app.timeline_box))
    app.compose.value = "hello from the app <b>not bold</b>"
    run(app.on_post(toga.Button("x")))
    assert app.status.text == "" and app.compose.value == ""
    assert app.sync_pill.text == "Publishing…"
    assert "hello from the app <b>not bold</b>" in texts(app.timeline_box)  # before it's published
    run(app.flush_now())
    assert "hello from the app" in gh.files()["index.html"].decode() and app.sync_pill.text == "Published"

    app.compose.value = "   "
    run(app.on_post(toga.Button("x")))  # ignored

    # every view renders
    for view in ("people", "devices", "publish", "you"):
        app.go(view)
        assert app.screen == view
    app.go("people")
    run(app._people_loaded())
    assert "Nobody yet." in texts(app.following_box)

    # destinations: add a folder mirror; it's published to on the next flush
    app.go("publish")
    app.add_kind.value = "Folder"
    app._kind_changed(app.add_kind)
    app.add_inputs["path"].value = str(tmp_path / "mirror")
    app.add_serves.value = "https://alice.example/"  # it serves a second site address
    run(app.on_add_destination(None))
    assert app.status.text == "", app.status.text
    run(app.flush_now())
    assert "hello from the app" in (tmp_path / "mirror" / "index.html").read_text()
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
    app.dest_mode.value = app.dest_mode.items[1].value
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
    assert "hello from the app <b>not bold</b>" in texts(app.timeline_box)

    # remove Bob: a second step confirms
    run(app._switch(bob)(None))
    app.go("you")
    app._remove_confirm()
    assert any("Really remove" in t for t in texts(app.remove_box))
    run(app.on_remove(None))
    assert [i["id"] for i in app.ov["identities"]] == [alice] and app.pid == alice

    # errors go to the status line, not into the toolkit
    assert run(app.run("Joining", "join", "not an id", "https://x/", [])) is appmod.FAILED
    assert app.status.text.startswith("Joining failed")
    # no plaintext token on disk, and the UI knows the store isn't a keystore
    disk = b"".join(p.read_bytes() for p in (tmp_path / "dev").rglob("*") if p.is_file())
    assert b"t0ken" not in disk
    assert run(app.call("security")) == {"store": "file", "secure": False}
