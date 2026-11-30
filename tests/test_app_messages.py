"""Messages in the app, headless: two identities on their own fake GitHub
sites follow each other and talk; nothing readable is published."""

from coulomb_app.controller import Client
from tests.fake_github import FakeGitHub
from tests.test_app_controller import Net, github

A_LOC, B_LOC = "https://alice.github.io/site/", "https://bob.github.io/site/"


class Web:
    """Both Pages sites."""

    def __init__(self, sites):
        self.sites = sites

    def get(self, url, mutable=False):
        for base, gh in self.sites.items():
            if url.startswith(base):
                return gh.files().get(url[len(base):])
        return None


def test_two_people_message_each_other(tmp_path):
    gha, ghb = FakeGitHub(repo="alice/site"), FakeGitHub(repo="bob/site")
    web = Web({A_LOC: gha, B_LOC: ghb})
    alice = Client(tmp_path / "alice", web, Net(gha))
    bob = Client(tmp_path / "bob", web, Net(ghb))
    a = alice.create("Alice", A_LOC, [github(gha)])["id"]
    b = bob.create("Bob", B_LOC, [github(ghb)])["id"]
    alice.sync(a)  # publishes this device's message keys with the first flush
    bob.sync(b)
    alice.flush()
    bob.flush()
    alice.follow(a, bob.whoami(b)["identity"], B_LOC)
    bob.follow(b, alice.whoami(a)["identity"], A_LOC)
    alice.sync(a)
    bob.sync(b)

    alice.send_message(a, bob.whoami(b)["identity"], "hi Bob, just us")
    alice.flush()
    bob.sync(b)
    convs = bob.conversations(b)
    assert [(c["name"], c["last"]) for c in convs] == [("Alice", "hi Bob, just us")]
    bob.send_message(b, convs[0]["identity"], "hi Alice")
    bob.flush()
    alice.sync(a)
    conv = alice.conversation(a, bob.whoami(b)["identity"])
    assert [(m["mine"], m["text"]) for m in conv] == [(True, "hi Bob, just us"), (False, "hi Alice")]
    for gh in (gha, ghb):
        blob = b"".join(gh.files().values())
        assert b"just us" not in blob and b"hi Alice" not in blob
    assert alice.set_message_backup(a, True)["message_backup"]


def test_inbox_service_and_witnesses_from_the_app(tmp_path):
    from coulomb.crypto import SigningKey
    from coulomb.ids import b32, parse_identity
    from coulomb.services import Inbox, LocalNet, Witness

    gha, ghb = FakeGitHub(repo="alice/site"), FakeGitHub(repo="bob/site")
    web = Web({A_LOC: gha, B_LOC: ghb})
    net = LocalNet()
    alice = Client(tmp_path / "alice", web, Net(gha))
    bob = Client(tmp_path / "bob", web, Net(ghb))
    alice.service_net = bob.service_net = net
    a = alice.create("Alice", A_LOC, [github(gha)])["id"]
    b = bob.create("Bob", B_LOC, [github(ghb)])["id"]
    bob_id = bob.whoami(b)["identity"]
    inbox = Inbox(SigningKey.generate(), parse_identity(bob_id), [B_LOC], web)
    net.services["https://inbox.bob.example/"] = inbox
    sv = bob.set_services(b, [{"kind": "inbox", "url": "https://inbox.bob.example/", "key": b32(inbox.key.public)}])
    assert [s["kind"] for s in sv["services"]] == ["inbox"] and sv["admin"]
    for c, i in ((alice, a), (bob, b)):
        c.sync(i)
        c.flush()

    # alice checks bob's identity with her own witnesses before following
    w = Witness(SigningKey.generate(), web)
    net.services["https://w.example/"] = w
    alice.set_witnesses(a, [{"url": "https://w.example/", "key": b32(w.key.public)}], 1)
    alice.follow(a, bob_id, B_LOC)
    bob.follow(b, alice.whoami(a)["identity"], A_LOC)
    alice.sync(a)
    bob.sync(b)
    assert alice.delivery(a, bob_id) == {"mode": "live", "inbox": True}

    alice.send_message(a, bob_id, "by inbox")
    assert inbox.state["items"]
    bob.sync(b)
    assert [m["text"] for m in bob.conversation(b, alice.whoami(a)["identity"])] == ["by inbox"]
    assert alice.conversation(a, bob_id)[0]["via"] == "inbox" and inbox.state["items"] == {}
