"""The app controller (coulomb_app), headless: a laptop creates the identity
and publishes to GitHub; a phone joins, is granted, posts and publishes the
pages its post affects; the laptop picks it up. All against the fake GitHub."""

import pytest

from coulomb import layout
from coulomb.transport import DirFetcher
from coulomb_app.controller import Controller
from tests.fake_github import FakeGitHub

LOC = "https://alice.github.io/site/"


def devices(tmp_path):
    gh = FakeGitHub()
    fetcher = DirFetcher({})  # nothing outside the identity's own location is fetched
    target = {"kind": "github", "repo": gh.repo, "branch": "gh-pages", "token": "t"}
    lap = Controller(tmp_path / "lap", fetcher, gh)
    phone = Controller(tmp_path / "phone", fetcher, gh)
    return gh, target, lap, phone


def test_create_join_grant_post(tmp_path):
    gh, target, lap, phone = devices(tmp_path)
    assert lap.state() == "new"
    rec = lap.create("Alice", LOC, target, bio="hi")
    assert len(rec) == 1 and len(rec[0]) == 64 and lap.state() == "ready"
    lap.post("hello from the laptop #coulomb")
    site = gh.files()
    assert "hello from the laptop" in site["index.html"].decode()
    assert layout.view_head("mine") in site

    # the phone joins through the published identity (read via the GitHub API, not the CDN)
    phone.fetcher = _github_reader(gh)
    req = phone.join(lap.whoami()["identity"], LOC, target)
    assert phone.state() == "waiting" and not phone.check_grant()
    cert = lap.grant(req, admin=True)
    assert phone.check_grant() and phone.state() == "ready"
    phone.install_admin(cert)
    who = phone.whoami()
    assert who["admin"] and who["publisher"] and who["identity"] == lap.whoami()["identity"]

    rep = phone.post("hello from the phone #coulomb")
    assert rep.startswith("c1o")
    site = gh.files()
    assert "hello from the phone" in site["index.html"].decode()
    assert "hello from the phone" in site["tag/coulomb.html"].decode()
    assert [p.text for p in phone.timeline(1)] == ["hello from the phone #coulomb"]

    # the laptop posts again: its round merges the phone's head first
    lap.post("laptop again")
    files = gh.files()
    home = files["index.html"].decode()
    feed = home + "".join(v.decode() for k, v in files.items() if k.startswith("page/"))  # boundaries are random
    assert "laptop again" in home and "hello from the phone" in feed
    assert {p.text for p in lap.timeline()} >= {"laptop again", "hello from the phone #coulomb"}
    # both devices write; nobody is special
    assert phone.repo.is_admin and lap.repo.is_admin


def test_empty_post_and_missing_target(tmp_path):
    _gh, _target, lap, _ = devices(tmp_path)
    lap.create("Alice", LOC, {})
    with pytest.raises(ValueError):
        lap.post("   ")
    with pytest.raises(ValueError):
        lap.post("no target configured")


def _github_reader(gh):
    """A fetcher serving LOC from the fake GitHub's branch (like the Pages site)."""
    class F:
        def __init__(self):
            self.log = []

        def get(self, url, mutable=False):
            if url.startswith(LOC):
                return gh.files().get(url[len(LOC):])
            return None

    return F()
