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

