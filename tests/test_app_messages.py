"""Messages in the app, headless: two identities on their own fake GitHub
sites follow each other and talk; nothing readable is published."""

import time

import pytest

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
    assert bob.receive(b) == {"changed": False, "unread": 0}  # (the light check: only who bob talks with)
    assert bob.receive(b, True) == {"changed": True, "unread": 1}  # (and everyone he follows)
    assert bob.receive(b) == {"changed": False, "unread": 1}
    bob.sync(b)
    convs = bob.conversations(b)
    assert [(c["name"], c["last"]) for c in convs] == [("Alice", "hi Bob, just us")]
    bob.send_message(b, convs[0]["identity"], "hi Alice")
    bob.flush()
    assert alice.receive(a) == {"changed": True, "unread": 1}  # (now they talk: the light check reads bob)
    conv = alice.conversation(a, bob.whoami(b)["identity"])
    assert [(m["mine"], m["text"]) for m in conv] == [(True, "hi Bob, just us"), (False, "hi Alice")]
    for gh in (gha, ghb):
        blob = b"".join(gh.files().values())
        assert b"just us" not in blob and b"hi Alice" not in blob
    assert alice.set_message_backup(a, True)["message_backup"]

    # replies, reactions, edits, deletions (C.V), and unread counts
    bob_id, alice_id = bob.whoami(b)["identity"], alice.whoami(a)["identity"]
    ref = conv[1]["ref"]
    assert alice.conversations(a)[0]["unread"] == 1
    alice.mark_read(a, bob_id)
    assert alice.conversations(a)[0]["unread"] == 0
    alice.react_message(a, bob_id, ref, "👍")
    alice.send_message(a, bob_id, "replying", ref)
    alice.flush()
    bob.sync(b)
    bc = bob.conversation(b, alice_id)
    assert bc[1]["reactions"] == {"👍": {"n": 1, "mine": False, "names": ["Alice"]}}
    assert bc[2]["reply"] == {"ref": ref, "name": "You", "text": "hi Alice"}
    bob.edit_message(b, alice_id, ref, "hi Alice!")
    bob.flush()
    alice.sync(a)
    m = alice.conversation(a, bob_id)[1]
    assert m["text"] == "hi Alice!" and m["edited"] and m["reactions"]["👍"]["mine"]
    bob.delete_message(b, alice_id, ref)
    bob.flush()
    alice.sync(a)
    m = alice.conversation(a, bob_id)[1]
    assert m["deleted"] and m["text"] == "message deleted"
    assert alice.conversation(a, bob_id)[2]["reply"]["text"] == "message deleted"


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
    inbox = Inbox(SigningKey.generate(), web, tenants=[(parse_identity(bob_id), [B_LOC])])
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

    # a push service for this device (anyone's; optional): it registers at once
    from coulomb.services import Push

    push = Push(SigningKey.generate())
    net.services["https://push.example/push/"] = push
    assert alice.services(a)["push"] is None
    sv = alice.set_push(a, "https://push.example/push/", b32(push.key.public))
    assert sv["push"]["url"] == "https://push.example/push/" and alice.push_info(a)["mailbox"]
    assert alice.set_push(a)["push"] is None

    alice.send_message(a, bob_id, "by inbox")
    assert inbox.items(parse_identity(bob_id))
    bob.sync(b)
    assert [m["text"] for m in bob.conversation(b, alice.whoami(a)["identity"])] == ["by inbox"]
    assert alice.conversation(a, bob_id)[0]["via"] == "inbox" and inbox.items(parse_identity(bob_id)) == {}


@pytest.mark.parametrize("kind", ["mls", "circle", "static"])
def test_groups_from_the_app(tmp_path, kind):
    """Alice starts a group with Bob and Carol, who don't follow each other:
    each still reads the other's messages (the group says where they are).
    With a sequencer it's an MLS group; without, a static-tier group: the
    same, with no live service at all."""
    from coulomb.crypto import SigningKey
    from coulomb.ids import b32
    from coulomb.services import LocalNet, Sequencer

    C_LOC = "https://carol.github.io/site/"
    ghs = {n: FakeGitHub(repo=f"{n}/site") for n in ("alice", "bob", "carol")}
    web = Web({A_LOC: ghs["alice"], B_LOC: ghs["bob"], C_LOC: ghs["carol"]})
    net = LocalNet()
    seq = Sequencer(SigningKey.generate())
    net.services["https://seq.example/"] = seq
    cl, ids, me = {}, {}, {}
    for n, loc in (("alice", A_LOC), ("bob", B_LOC), ("carol", C_LOC)):
        cl[n] = Client(tmp_path / n, web, Net(ghs[n]))
        cl[n].service_net = net
        ids[n] = cl[n].create(n.title(), loc, [github(ghs[n])])["id"]
        me[n] = cl[n].whoami(ids[n])["identity"]

    def sync(*names):
        for n in names:
            cl[n].sync(ids[n])
            cl[n].flush()

    sync("alice", "bob", "carol")
    for a, b, loc in (("alice", "bob", B_LOC), ("alice", "carol", C_LOC), ("bob", "alice", A_LOC),
                      ("carol", "alice", A_LOC)):
        cl[a].follow(ids[a], me[b], loc)
    sync("alice", "bob", "carol")
    A, a = cl["alice"], ids["alice"]
    assert A.groups(a)["can_create"] and A.groups(a)["kind"] == "circle"  # no sequencer: still groups
    assert "mls" not in A.groups(a)["schedules"]
    if kind == "mls":
        A.set_services(a, [{"kind": "sequencer", "url": "https://seq.example/", "key": b32(seq.key.public)}])
        assert A.groups(a)["schedules"] == ["epoch", "mls", "pairwise"]  # (a group's key schedule: chosen)
    gid = A.create_group(a, "Trio", [me["bob"], me["carol"]], {"mls": "mls", "circle": "epoch", "static": "pairwise"}[kind])["id"]
    A.flush()
    sync("bob", "carol", "bob")
    assert [(g["name"], g["kind"]) for g in cl["bob"].groups(ids["bob"])["groups"]] == [("Trio", kind)]
    assert (A.group(a, gid)["code"] is None) == (kind != "mls")

    cl["carol"].send_group(ids["carol"], gid, "hi from carol")
    sync("carol", "bob")
    g = cl["bob"].group(ids["bob"], gid)
    assert [(m.get("name"), m.get("text")) for m in g["messages"] if "text" in m] == [("Carol", "hi from carol")]
    assert {m["name"] for m in g["members"]} == {"Alice", "Bob", "Carol"}
    assert any("You joined" in m.get("notice", "") for m in g["messages"])
    cl["bob"].send_group(ids["bob"], gid, "hi carol, from bob")
    sync("bob", "carol", "alice")
    texts = [m["text"] for m in A.group(a, gid)["messages"] if "text" in m]
    assert texts == ["hi from carol", "hi carol, from bob"]
    assert [m["text"] for m in cl["carol"].group(ids["carol"], gid)["messages"] if "text" in m] == texts
    for gh in ghs.values():
        assert b"hi from carol" not in b"".join(gh.files().values())

    # carol leaves; alice (MLS: the group's first device) carries it out at her next sync
    cl["carol"].leave_group(ids["carol"], gid)
    cl["carol"].flush()  # (static: the others learn it from her site; MLS: from the sequencer)
    assert cl["carol"].groups(ids["carol"])["groups"] == []
    sync("alice", "bob")
    g = A.group(a, gid)
    assert [m["name"] for m in g["members"]] == ["Alice", "Bob"]
    assert any(m.get("notice") == "Carol left" for m in g["messages"])
    A.group_remove(a, gid, me["bob"])
    assert A.group(a, gid)["members"] == [{"identity": me["alice"], "name": "Alice", "me": True}]


def test_images_and_posts_in_messages(tmp_path):
    """Images in a conversation are sealed blobs (C.B.3): the ciphertext is
    on the sender's site, the key only in the message; deleting the message
    erases it. A post named in a message comes with it."""
    import base64

    from tests.test_media import png

    gha, ghb = FakeGitHub(repo="alice/site"), FakeGitHub(repo="bob/site")
    web = Web({A_LOC: gha, B_LOC: ghb})
    alice = Client(tmp_path / "alice", web, Net(gha))
    bob = Client(tmp_path / "bob", web, Net(ghb))
    a = alice.create("Alice", A_LOC, [github(gha)])["id"]
    b = bob.create("Bob", B_LOC, [github(ghb)])["id"]
    for c, p in ((alice, a), (bob, b)):
        c.sync(p)
        c.flush()
    ai, bi = alice.whoami(a)["identity"], bob.whoami(b)["identity"]
    alice.follow(a, bi, B_LOC)
    bob.follow(b, ai, A_LOC)
    post = alice.post(a, "a post worth sharing")
    for c, p in ((alice, a), (bob, b)):
        c.sync(p)
        c.flush()
    bob.sync(b)

    pic = png([(b"tEXt", b"where\0home")])
    alice.send_message(a, bi, "look **here** " + post, None, [{"data": base64.b64encode(pic).decode(), "alt": "a dot"}])
    alice.flush()
    bob.receive(b, True)
    m = bob.conversation(b, ai)[-1]
    assert m["images"] == [{"mime": "image/png", "alt": "a dot"}] and m["link"]["text"] == "a post worth sharing"
    got = bob.message_image(b, ai, m["ref"], 0)
    data = base64.b64decode(got["data"])
    assert got["mime"] == "image/png" and data.startswith(b"\x89PNG") and b"where" not in data  # (cleaned)
    site = b"".join(gha.files().values())
    assert data not in site and b"a dot" not in site  # (only the sealed blob is there)
    from coulomb import layout
    from coulomb.ids import parse_identity

    x = alice.profile(a).chat._find(parse_identity(bi), bytes.fromhex(m["ref"]))
    path = layout.obj(x["inner"]["embeds"][0]["id"])
    assert path in gha.files() and len(gha.files()[path]) % 4096 == 16  # (padded, then the tag)

    alice.delete_message(a, bi, m["ref"])
    alice.flush()
    later = time.time() + 61  # (GitHub: erasures go with the next round's commit, or alone after a minute)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("coulomb.repo.time.time", lambda: later)
        alice.flush()
    assert path not in gha.files()  # (erased from her site)
    bob.receive(b, True)
    assert bob.message_image(b, ai, m["ref"], 0) is None
    assert alice.conversation(a, bi)[-1]["images"] == []
