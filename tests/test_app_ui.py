"""Smoke test of the Toga UI on Toga's dummy backend: set up an identity,
post (saved locally, then published by the flusher), manage destinations,
add a second identity and switch (the client is tested separately)."""

import pytest

toga = pytest.importorskip("toga")
pytest.importorskip("toga_dummy")


def test_create_post_destinations_identities(tmp_path, monkeypatch):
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
    assert hasattr(app, "name_in")  # the setup screen
    app.name_in.value = "Alice"
    app.loc_in.value = "https://alice.github.io/site/"
    app.repo_in.value = gh.repo
    app.token_in.value = "t0ken"
    run(app.on_setup(None))
    assert app.status.text == "", app.status.text
    run(app.flush_now())
    assert "index.html" in gh.files()

    app.show_main()
    run(app._main_loaded())
    assert app.sync_label.text == "Published"
    app.compose.value = "hello from the app"
    run(app.on_post(toga.Button("x")))
    assert app.status.text == "" and app.compose.value == ""
    labels = [w.text for box in app.timeline_box.children for w in box.children]
    assert "hello from the app" in labels  # in the timeline before it's published
    run(app.flush_now())
    assert "hello from the app" in gh.files()["index.html"].decode() and app.sync_label.text == "Published"

    app.compose.value = "   "
    run(app.on_post(toga.Button("x")))  # ignored

    # destinations: add a folder mirror; it's published to on the next flush
    app.show_destinations()
    app.add_kind.value = "Folder"
    app._kind_changed(app.add_kind)
    app.add_inputs["path"].value = str(tmp_path / "mirror")
    run(app.on_add_destination(None))
    assert app.status.text == "", app.status.text
    run(app.flush_now())
    assert "hello from the app" in (tmp_path / "mirror" / "index.html").read_text()
    run(app.refresh_destinations())
    states = [w.text for box in app.dest_list.children for w in box.children if isinstance(w, toga.Label)]
    assert states.count("up to date") == 2

    # a second identity with no destination yet; switch between them
    app.show_setup()
    app.name_in.value = "Bob"
    app.loc_in.value = "https://bob.example/"
    app.dest_mode.value = app.dest_mode.items[1].value
    run(app.on_setup(None))
    bob = app.pid
    assert app.status.text == "" and len(app.ov["identities"]) == 2
    app.show_main()
    run(app._main_loaded())
    assert app.sync_label.text.startswith("Saved on this device only")
    sw = app._switch_ids
    alice = next(pid for pid in sw.values() if pid != bob)
    app.pid = alice
    app.show_main()
    run(app.refresh_timeline())
    labels = [w.text for box in app.timeline_box.children for w in box.children]
    assert "hello from the app" in labels

    # errors go to the status line, not into the toolkit
    assert run(app.run("Joining", "join", "not an id", "https://x/", [])) is appmod.FAILED
    assert app.status.text.startswith("Joining failed")
    # no plaintext token on disk, and the UI knows the store isn't a keystore
    disk = b"".join(p.read_bytes() for p in (tmp_path / "dev").rglob("*") if p.is_file())
    assert b"t0ken" not in disk
    assert run(app.call("security")) == {"store": "file", "secure": False}
