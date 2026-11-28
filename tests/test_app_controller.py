"""The app's client (coulomb_app), headless, against the fake GitHub: a
laptop creates an identity, a phone joins it, both post and publish; posts
land locally first and go out on flush (also after being offline); mirrors
(required and optional); several identities on one client; and the move
from the single-identity layout."""

import json

import pytest

from coulomb import layout
from coulomb.repo import Repo
from coulomb.transport import DirFetcher, FetchError
from coulomb_app.controller import Client
from coulomb_app.destinations import DestinationError
from tests.fake_github import FakeGitHub

LOC = "https://alice.github.io/site/"


class Net:
    """The fake GitHub behind a switch: offline, every request fails like a dropped connection."""

    def __init__(self, gh):
        self.gh, self.up, self.status = gh, True, None

    def __call__(self, *a):
        if not self.up:
            raise FetchError("network is unreachable")
        if self.status:  # the API answers with an error (e.g. 401: bad credentials)
            return self.status, {"message": "Bad credentials"}
        return self.gh(*a)


def github(gh, **kw):
    return {"kind": "github", "repo": gh.repo, "branch": "gh-pages", "token": "t", **kw}


def setup(tmp_path):
    gh = FakeGitHub()
    net = Net(gh)
    lap = Client(tmp_path / "lap", DirFetcher({}), net)
    return gh, net, lap


def test_create_join_grant_post(tmp_path):
    gh, net, lap = setup(tmp_path)
    assert lap.overview()["state"] == "new"
    made = lap.create("Alice", LOC, [github(gh)], bio="hi")
    a, rec = made["id"], made["recovery"]
    assert len(rec) == 1 and len(rec[0]) == 64
    ov = lap.overview()
    assert ov["state"] == "ready" and ov["active"] == a and ov["identities"][0]["name"] == "Alice"

    # local first: nothing is published until a flush
    lap.post(a, "hello from the laptop #coulomb")
    assert gh.files() == {} and lap.status(a)["pending"]
    st = lap.flush()[a]
    assert st["published"] and not st["pending"] and st["summary"] == "Published"
    site = gh.files()
    assert "hello from the laptop" in site["index.html"].decode() and layout.view_head("mine") in site

    # the phone joins through the published identity (read via the GitHub API, not the CDN)
    phone = Client(tmp_path / "phone", _github_reader(gh), net)
    joined = phone.join(lap.whoami(a)["identity"], LOC, [github(gh)])
    p = joined["id"]
    assert phone.status(p)["summary"].startswith("Waiting") and not phone.check_grant(p)
    cert = lap.grant(a, joined["request"], True)
    lap.flush(a)
    assert phone.check_grant(p) and phone.overview()["identities"][0]["state"] == "ready"
    assert phone.overview()["identities"][0]["name"] == "Alice"
    phone.install_admin(p, cert)
    who = phone.whoami(p)
    assert who["admin"] and who["publisher"] and who["identity"] == lap.whoami(a)["identity"]

    assert phone.post(p, "hello from the phone #coulomb").startswith("c1o")
    assert phone.flush(p)[p]["published"]
    site = gh.files()
    assert "hello from the phone" in site["index.html"].decode()
    assert "hello from the phone" in site["tag/coulomb.html"].decode()
    assert [x.text for x in phone.timeline(p, 1)] == ["hello from the phone #coulomb"]

    # the laptop posts again: its round merges the phone's head first
    lap.post(a, "laptop again")
    lap.flush()
    files = gh.files()
    home = files["index.html"].decode()
    feed = home + "".join(v.decode() for k, v in files.items() if k.startswith("page/"))  # boundaries are random
    assert "laptop again" in home and "hello from the phone" in feed
    assert {x.text for x in lap.timeline(a)} >= {"laptop again", "hello from the phone #coulomb"}


def test_offline_posts_wait_then_publish(tmp_path):
    gh, net, lap = setup(tmp_path)
    net.up = False
    a = lap.create("Alice", LOC, [github(gh)])["id"]  # creating needs no network
    lap.post(a, "written on a plane")
    assert [x.text for x in lap.timeline(a)] == ["written on a plane"]  # in the timeline at once
    st = lap.flush(a)[a]
    assert st["pending"] and st["retry"] and not st["published"]
    row = st["destinations"][0]
    assert row["error_kind"] == "offline" and "offline" in st["summary"]
    # a restart doesn't lose track: pending lives in the journal
    lap2 = Client(tmp_path / "lap", DirFetcher({}), net)
    assert lap2.status(a)["pending"]
    net.up = True
    st = lap2.flush()[a]
    assert st["published"] and st["destinations"][0]["error"] is None
    assert "written on a plane" in gh.files()["index.html"].decode()
    n = len(gh.calls)
    assert lap2.flush()[a]["published"]  # nothing left: no round, no request
    assert len(gh.calls) == n


def test_bad_token_is_not_retried(tmp_path):
    gh, net, lap = setup(tmp_path)
    net.status = 401
    a = lap.create("Alice", LOC, [github(gh, token="wrong")])["id"]
    st = lap.flush(a)[a]
    assert st["destinations"][0]["error_kind"] == "auth" and not st["retry"]
    assert "credentials refused" in st["summary"]
    home = st["destinations"][0]["id"]
    lap.update_destination(a, home, {"token": "right"})
    net.status = None
    assert lap.profile(a).target(lap.destinations(a)[0]).token == "right"
    assert lap.flush(a)[a]["published"]


def test_mirrors_required_and_optional(tmp_path):
    gh, net, lap = setup(tmp_path)
    a = lap.create("Alice", LOC, [github(gh)])["id"]
    req_dir, opt_dir = tmp_path / "mirror-req", tmp_path / "mirror-opt"
    m1 = lap.add_destination(a, {"kind": "dir", "path": str(req_dir), "required": True})
    m2 = lap.add_destination(a, {"kind": "dir", "path": str(opt_dir), "required": False})
    with pytest.raises(DestinationError):
        lap.add_destination(a, {"kind": "dir", "path": str(req_dir)})  # already there
    with pytest.raises(DestinationError):
        lap.add_destination(a, {"kind": "github"})  # no repo
    lap.post(a, "everywhere")

    # the home is down: mirrors wait (they only ever get confirmed state)
    net.up = False
    st = lap.flush(a)[a]
    rows = {r["id"]: r for r in st["destinations"]}
    assert rows[m1]["error_kind"] == "waiting" and not req_dir.exists()

    # the home is back, the optional mirror is broken: still published
    net.up = True
    opt_dir.write_text("not a directory")
    st = lap.flush(a)[a]
    rows = {r["id"]: r for r in st["destinations"]}
    assert st["published"] and not rows[m1]["pending"] and rows[m2]["pending"] and rows[m2]["error"]
    assert "everywhere" in (req_dir / "index.html").read_text()
    assert st["summary"].startswith("Published (")

    # a required mirror that fails keeps the change pending
    opt_dir.unlink()
    lap.update_destination(a, m2, {"required": True})
    (req_dir / "index.html").unlink()
    req_dir.rename(tmp_path / "moved")
    req_dir.write_text("blocked")
    lap.post(a, "second")
    st = lap.flush(a)[a]
    assert not st["published"] and st["pending"]
    assert "second" in (opt_dir / "index.html").read_text()

    # the home can move, but not be removed while mirrors exist
    home = next(r["id"] for r in st["destinations"] if r["home"])
    with pytest.raises(DestinationError):
        lap.remove_destination(a, home)
    lap.remove_destination(a, m1)
    lap.update_destination(a, m2, {"home": True})
    assert [d["id"] for d in lap.destinations(a) if d["home"]] == [m2]
    lap.remove_destination(a, home)
    assert [d["id"] for d in lap.destinations(a)] == [m2]


def test_several_identities_on_one_client(tmp_path):
    gh, net, lap = setup(tmp_path)
    gh2 = FakeGitHub(repo="bob/site")
    net2 = Net(gh2)

    def request(*a):  # one client, two hosts: route by repository
        return (net2 if "bob/site" in a[1] else net)(*a)

    lap.github_request = request
    a = lap.create("Alice", LOC, [github(gh, token="ta")])["id"]
    b = lap.create("Bob", "https://bob.github.io/site/", [github(gh2, token="tb")])["id"]
    assert a != b and lap.overview()["active"] == b
    lap.use(a)
    assert [i["name"] for i in lap.overview()["identities"]] == ["Alice", "Bob"]
    assert lap.overview()["active"] == a
    lap.post(a, "alice speaking")
    lap.post(b, "bob speaking")
    out = lap.flush()
    assert out[a]["published"] and out[b]["published"]
    assert "alice speaking" in gh.files()["index.html"].decode()
    assert "bob speaking" in gh2.files()["index.html"].decode()
    assert "bob" not in gh.files()["index.html"].decode()
    assert [x.text for x in lap.timeline(b)] == ["bob speaking"]
    assert lap.whoami(a)["identity"] != lap.whoami(b)["identity"]
    # secrets are per identity and bound to it
    pa, pb = lap.profile(a), lap.profile(b)
    assert pa.secrets() != pb.secrets()
    (pa.base / "secrets.sealed").write_bytes((pb.base / "secrets.sealed").read_bytes())
    with pytest.raises(ValueError):
        pa.secrets()
    # forgetting one leaves the other
    lap.remove_identity(b)
    assert [i["id"] for i in lap.overview()["identities"]] == [a] and not pb.base.exists()


def test_empty_post_and_no_destination(tmp_path):
    _gh, _net, lap = setup(tmp_path)
    a = lap.create("Alice", LOC, [])["id"]
    with pytest.raises(ValueError):
        lap.post(a, "   ")
    lap.post(a, "only here")
    st = lap.flush(a)[a]
    assert not st["published"] and st["summary"].startswith("Saved on this device only")
    with pytest.raises(ValueError):
        lap.create("X", "", [])
    with pytest.raises(DestinationError):  # a bad destination: nothing is created
        lap.create("Y", LOC, [{"kind": "ftp"}])
    assert len(lap.ids()) == 1


def test_single_identity_layout_is_adopted(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "old"
    Repo.new(base / "device", [LOC])  # a device from before identities were scoped (and before the vault)
    (base / "app.json").write_text(json.dumps(
        {"target": {"kind": "github", "repo": gh.repo, "token": "ghp_OLD"}, "ready": True}))
    c = Client(base, DirFetcher({}), gh)
    ov = c.overview()
    assert ov["state"] == "ready" and len(ov["identities"]) == 1 and ov["identities"][0]["identity"].startswith("c1i")
    pid = ov["active"]
    assert not (base / "device").exists() and not (base / "app.json").exists()
    d = c.destinations(pid)[0]
    assert d["home"] and "token" not in d
    assert c.profile(pid).target(d).token == "ghp_OLD"
    disk = b"".join(p.read_bytes() for p in base.rglob("*") if p.is_file())
    assert b"ghp_OLD" not in disk and Repo.keys_sealed(c.profile(pid).dir)
    c.post(pid, "after the move")
    assert c.flush()[pid]["published"]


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
