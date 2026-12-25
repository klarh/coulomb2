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
    assert "bob speaking" not in gh.files()["index.html"].decode()  # ("bob" alone can turn up in an id)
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


def test_site_addresses_evolve(tmp_path):
    """Alice starts on GitHub Pages, adds her own domain, makes it primary
    and the home, retires the old address, then stops updating it. A
    follower from before the move, and a newcomer who only has the old link,
    both keep finding her."""
    gh, _net, lap = setup(tmp_path)
    new = "https://alice.example/"
    mirror = tmp_path / "alice.example"

    class Web:  # what readers see: the Pages site and the new domain
        def __init__(self):
            self.log = []

        def get(self, url, mutable=False):
            if url.startswith(LOC):
                return gh.files().get(url[len(LOC):])
            if url.startswith(new):
                p = mirror / url[len(new):]
                return p.read_bytes() if p.is_file() else None
            return None

    a = lap.create("Alice", LOC, [github(gh)])["id"]
    lap.post(a, "from the old address")
    lap.flush()
    assert [x["url"] for x in lap.locations(a)] == [LOC]
    assert lap.locations(a)[0]["destinations"][0]["home"]

    bob = Client(tmp_path / "bob", Web(), Net(FakeGitHub(repo="bob/site")))
    b = bob.create("Bob", "https://bob.example/", [])["id"]
    bob.follow(b, lap.whoami(a)["identity"], LOC)
    bob.sync(b)
    assert "from the old address" in {x.text for x in bob.timeline(b)}

    # 1. her own domain: a destination serving it, listed as a site address
    m = lap.add_destination(a, {"kind": "dir", "path": str(mirror), "location": new, "list": True})
    assert [x["url"] for x in lap.locations(a)] == [LOC, new]
    assert lap.flush(a)[a]["published"]
    assert (mirror / "coulomb/identity.cbor").exists() and "from the old address" in (mirror / "index.html").read_text()
    with pytest.raises(DestinationError):  # the home must serve a listed address
        lap.add_destination(a, {"kind": "dir", "path": str(tmp_path / "x"), "location": "https://x.example/",
                                "home": True})

    # 2. the new domain becomes primary and the home; the old address is retired
    lap.set_primary_location(a, new)
    with pytest.raises(DestinationError):  # still the home's address
        lap.remove_location(a, LOC)
    lap.update_destination(a, m, {"home": True})
    lap.remove_location(a, LOC)
    with pytest.raises(ValueError):
        lap.remove_location(a, new)  # never none
    locs = lap.locations(a)
    assert [(x["url"], x["canonical"]) for x in locs] == [(new, True), (LOC, False)]
    assert lap.whoami(a)["locations"] == [new]
    lap.post(a, "from the new domain")
    assert lap.flush(a)[a]["published"]
    assert "from the new domain" in gh.files()["index.html"].decode()  # retired, still updated

    # 3. stop updating the old address: it goes stale
    old = next(d["id"] for d in lap.destinations(a) if not d["home"])
    lap.remove_destination(a, old)
    lap.post(a, "only on the new domain")
    assert lap.flush(a)[a]["published"]
    assert "only on the new domain" not in gh.files()["index.html"].decode()
    assert "only on the new domain" in (mirror / "index.html").read_text()

    # the follower from before the move: they learned the new address
    bob.sync(b)
    assert {"from the new domain", "only on the new domain"} <= {x.text for x in bob.timeline(b)}

    # a newcomer with only the old link: the stale copy points to the new address
    carol = Client(tmp_path / "carol", Web(), Net(FakeGitHub(repo="carol/site")))
    c = carol.create("Carol", "https://carol.example/", [])["id"]
    carol.follow(c, lap.whoami(a)["identity"], LOC)
    carol.sync(c)
    assert "only on the new domain" in {x.text for x in carol.timeline(c)}


def test_only_admins_change_addresses(tmp_path):
    gh, net, lap = setup(tmp_path)
    a = lap.create("Alice", LOC, [github(gh)])["id"]
    lap.flush()
    phone = Client(tmp_path / "phone", _github_reader(gh), net)
    joined = phone.join(lap.whoami(a)["identity"], LOC, [github(gh)])
    p = joined["id"]
    lap.grant(a, joined["request"])
    lap.flush()
    assert phone.check_grant(p)
    assert phone.locations(p)[0]["destinations"][0]["home"]  # its home serves the address it joined with
    with pytest.raises(PermissionError):
        phone.add_location(p, "https://alice.example/")
    with pytest.raises(DestinationError):  # a shallow device can't fill a new destination
        phone.add_destination(p, {"kind": "dir", "path": str(tmp_path / "m")})


def test_a_site_names_a_relay_and_pings_it_as_it_publishes(tmp_path):
    """A GitHub site names a server's head relay (from the server's address), and each publish
    tells it the new head's seq, once."""
    from coulomb.crypto import SigningKey
    from coulomb.ids import b32
    from coulomb.services import Service, op

    pings = []

    class Relay(Service):
        kind = "heads"

        @op
        def ping(self, req):
            pings.append(req["args"])
            return True

    relay = Relay(SigningKey.generate())
    srv = tmp_path / "srv"
    (srv / ".well-known").mkdir(parents=True)
    (srv / ".well-known" / "coulomb.json").write_text(json.dumps(
        {"roles": {"heads": "https://relay.example/heads/"}, "key": b32(relay.key.public)}))
    gh = FakeGitHub()
    lap = Client(tmp_path / "lap", DirFetcher({"https://relay.example/": srv}), Net(gh))
    lap.service_net = lambda url, body: relay.handle(body)
    a = lap.create("Alice", LOC, [github(gh)])["id"]
    lap.flush()
    with pytest.raises(ValueError):
        lap.set_relay(a, "nowhere.example")
    assert lap.set_relay(a, "relay.example") == "https://relay.example/heads/"
    assert lap.relay(a) == "https://relay.example/heads/"
    lap.flush()
    lap.post(a, "hello")
    lap.flush()
    seqs = [p["seq"] for p in pings]
    assert len(seqs) == 2 and seqs[0] < seqs[1]  # (naming it was a publish too)
    lap.flush()
    assert len(pings) == 2  # (nothing new: not told again)
    assert lap.set_relay(a, "") is None
