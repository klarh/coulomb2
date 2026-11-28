"""Smoke test of the Toga UI on Toga's dummy backend: set up an identity,
post, and see it in the timeline (the controller is tested separately)."""

import pytest

toga = pytest.importorskip("toga")
pytest.importorskip("toga_dummy")


def test_create_and_post(tmp_path, monkeypatch):
    from coulomb_app import app as appmod
    from coulomb_app.controller import Controller
    from tests.fake_github import FakeGitHub

    monkeypatch.setenv("TOGA_BACKEND", "toga_dummy")
    monkeypatch.setenv("COULOMB_APP_DIR", str(tmp_path / "dev"))
    gh = FakeGitHub()
    real = Controller.__init__
    monkeypatch.setattr(Controller, "__init__", lambda self, base: real(self, base, None, gh))

    app = appmod.main()
    loop = app.loop
    loop.run_until_complete(app.show_current())  # startup schedules it; run it to completion here
    assert hasattr(app, "name_in")  # the setup screen
    app.name_in.value = "Alice"
    app.loc_in.value = "https://alice.github.io/site/"
    app.repo_in.value = gh.repo
    app.token_in.value = "t0ken"
    loop.run_until_complete(app.on_setup(None))
    assert app.status.text == "", app.status.text
    assert app.ctl.state() == "ready" and "index.html" in gh.files()

    app.show_main()
    app.compose.value = "hello from the app"
    loop.run_until_complete(app.on_post(toga.Button("x")))
    assert app.status.text == "" and app.compose.value == ""
    assert "hello from the app" in gh.files()["index.html"].decode()
    labels = [w.text for box in app.timeline_box.children for w in box.children]
    assert "hello from the app" in labels

    app.compose.value = "   "
    loop.run_until_complete(app.on_post(toga.Button("x")))  # ignored

    # errors go to the status line, not into the toolkit
    assert loop.run_until_complete(app.run("Joining", "join", "not an id", "https://x/", {})) is appmod.FAILED
    assert app.status.text.startswith("Joining failed")
    # the device's secrets: no plaintext token on disk, and the UI knows the store isn't a keystore
    disk = b"".join(p.read_bytes() for p in (tmp_path / "dev").rglob("*") if p.is_file())
    assert b"t0ken" not in disk
    assert loop.run_until_complete(app.call("security")) == {"store": "file", "secure": False}
