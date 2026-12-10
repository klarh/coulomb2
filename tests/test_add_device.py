"""Adding a device with one code (coulomb.pairing, design C.B.10): the
device you have makes a code; the new device pastes it and its request comes
back through the identity's inbox (or is pasted back, without one); both
show the same check words; granting is one tap; an admin certificate goes
back by itself."""

import typing

import pytest

from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV
from coulomb.pairing import parse_code
from coulomb.serve import invite_for, make_roles, respond
from coulomb.services import LocalNet, now_ms
from coulomb_app.controller import Client
from tests.fake_github import FakeGitHub
from tests.test_app_controller import Net, github

BASE = "https://svc.example/"


def server():
    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            if not url.startswith(BASE):
                return None
            status, _, out = respond(roles, "GET", "/" + url[len(BASE):])
            return out if status == 200 else None

    roles = make_roles(SigningKey.generate(), MemoryKV(now_ms), Web(), open=True, public_url=BASE)
    net = LocalNet({BASE + p.strip("/") + "/": s for p, s in roles.items()})
    return roles, net, Web()


def client(path, web, net):
    c = Client(path, web)
    c.service_net = net
    return c


@pytest.mark.parametrize("admin", [False, True])
def test_one_code_and_a_tap(tmp_path, admin):
    roles, net, web = server()
    laptop = client(tmp_path / "laptop", web, net)
    a = laptop.create_from_invite("Alice", invite_for(roles, BASE, "alice"))["id"]
    laptop.sync(a)
    laptop.flush()
    laptop.post(a, "from the laptop")
    laptop.flush()

    made = laptop.add_device_code(a, admin, True)
    assert made["inbox"] and made["code"].startswith("coulomb-device:")
    phone = client(tmp_path / "phone", web, net)
    joined = phone.join_with_code(made["code"], "phone")
    assert joined["sent"]
    p = joined["id"]
    assert phone.check_grant(p) is False

    reqs = laptop.device_requests(a)
    assert [(r["label"], r["words"], r["emoji"]) for r in reqs] == [("phone", joined["words"], joined["emoji"])]
    out = laptop.approve_device(a, reqs[0]["id"], reqs[0]["request"])
    assert out == {"label": "phone", "cert": None}  # (a certificate, if any, went back by itself)
    assert laptop.device_requests(a) == []  # the code is spent
    laptop.flush()

    assert phone.check_grant(p) is True
    assert phone.whoami(p)["admin"] is admin
    phone.post(p, "from the phone")
    assert phone.flush()[p]["published"]
    site = web.get(BASE + "s/alice/index.html").decode()
    assert "from the phone" in site  # (the laptop's earlier post may be on the "older" page)


def test_without_an_inbox_the_request_is_pasted_back(tmp_path):
    gh = FakeGitHub(repo="alice/site")
    loc = "https://alice.github.io/site/"

    class Web:
        log: typing.ClassVar[list] = []

        def get(self, url, mutable=False):
            return gh.files().get(url[len(loc):]) if url.startswith(loc) else None

    laptop = Client(tmp_path / "laptop", Web(), Net(gh))
    a = laptop.create("Alice", loc, [github(gh)])["id"]
    laptop.flush()
    made = laptop.add_device_code(a, True, False)
    assert not made["inbox"]
    phone = Client(tmp_path / "phone", Web(), Net(gh))
    joined = phone.join_with_code(made["code"], "phone")  # the code carried the GitHub token too
    assert not joined["sent"]
    info = laptop.inspect_request(a, joined["request"])
    assert info == {"label": "phone", "words": joined["words"], "emoji": joined["emoji"]}
    cert = laptop.grant(a, joined["request"], True)
    laptop.flush()
    assert phone.check_grant(joined["id"]) is True
    phone.install_admin(joined["id"], cert)
    assert phone.whoami(joined["id"])["admin"]
    phone.post(joined["id"], "published with the token from the code")
    assert phone.flush()[joined["id"]]["published"]


def test_codes_are_checked(tmp_path):
    roles, net, web = server()
    laptop = client(tmp_path / "laptop", web, net)
    a = laptop.create_from_invite("Alice", invite_for(roles, BASE, "alice"))["id"]
    laptop.flush()
    with pytest.raises(ValueError, match="isn't an add-device code"):
        client(tmp_path / "x", web, net).join_with_code("hello")
    made = laptop.add_device_code(a)
    laptop.cancel_device_code(a, made["id"])
    phone = client(tmp_path / "phone", web, net)
    phone.join_with_code(made["code"], "phone")
    assert laptop.device_requests(a) == []  # cancelled: its requests aren't shown
    with pytest.raises(ValueError, match="already on this device"):
        laptop.join_with_code(made["code"])


def test_how_much_a_device_is_trusted(tmp_path):
    """A device added "with posts only" posts but holds no messaging keys;
    trusted later, it gets them; one device can't drop the last trust."""
    roles, net, web = server()
    laptop = client(tmp_path / "laptop", web, net)
    a = laptop.create_from_invite("Alice", invite_for(roles, BASE, "alice"))["id"]
    laptop.sync(a)
    laptop.flush()
    made = laptop.add_device_code(a, False, True, False)
    phone = client(tmp_path / "phone", web, net)
    p = phone.join_with_code(made["code"], "phone")["id"]
    reqs = laptop.device_requests(a)
    laptop.approve_device(a, reqs[0]["id"], reqs[0]["request"])
    laptop.flush()
    assert phone.check_grant(p) is True
    devs = {d["label"]: d for d in laptop.devices(a)}
    assert devs["phone"]["box"] is False and devs["phone"]["active"]
    phone.post(p, "posts only")
    phone.sync(p)
    assert phone.profile(p).repo.box_keyring() == {} and phone.profile(p).repo.box_refused()

    laptop.set_device_box(a, devs["phone"]["wid"], True)  # trusted after all
    laptop.flush()
    laptop.sync(a)
    laptop.flush()
    phone.flush()  # (its own identity, with the other devices: the publish round pulls them)
    phone.sync(p)
    assert phone.profile(p).repo.box_trusted() and phone.profile(p).repo.box_keyring()

    me = next(d for d in laptop.devices(a) if d["this"])["wid"]
    laptop.set_device_box(a, devs["phone"]["wid"], False)
    with pytest.raises(Exception, match="no other device"):
        laptop.set_device_box(a, me, False)


def test_a_bot_posts_through_its_own_inbox(tmp_path):
    """A bot's code carries no credentials; the bot gets a writer limited to
    posts (no deleting, no publishing, no messages) and uploads to a place
    of its own, which the identity's devices read on their next sync (C.L.9)."""
    roles, net, web = server()
    box = tmp_path / "bot-inbox"
    BOT = "https://bot.example/"

    class Web2(type(web)):
        def get(self, url, mutable=False):
            if url.startswith(BOT):
                f = box / url[len(BOT):]
                return f.read_bytes() if f.is_file() else None
            return super().get(url, mutable)

    web = Web2()
    laptop = client(tmp_path / "laptop", web, net)
    a = laptop.create_from_invite("Alice", invite_for(roles, BASE, "alice"))["id"]
    laptop.sync(a)
    laptop.flush()
    made = laptop.add_device_code(a, bot="posts")
    assert parse_code(made["code"])["destinations"] == []  # nothing to publish the site with
    bot = client(tmp_path / "bot", web, net)
    with pytest.raises(ValueError, match="for a bot"):
        bot.join_with_code(made["code"], "bot")
    joined = bot.join_with_code(made["code"], "bot", inbox={"kind": "dir", "path": str(box), "location": BOT})
    reqs = laptop.device_requests(a)
    assert [r["label"] for r in reqs] == ["bot"]
    laptop.approve_device(a, reqs[0]["id"], reqs[0]["request"])
    laptop.flush()

    b = joined["id"]
    assert bot.check_grant(b) is True
    who = bot.whoami(b)
    assert not who["admin"]
    beep = bot.post(b, "beep from the bot")
    assert bot.flush()[b]["published"]
    assert not any("s/alice" in str(p) for p in box.rglob("*"))
    laptop.sync(a)
    laptop.flush()
    assert "beep from the bot" in web.get(BASE + "s/alice/index.html").decode()
    # what it may not write is dropped by every reader: its profile, deleting
    bot.set_profile(b, name="Mallory")
    bot.delete(b, beep)
    bot.flush()
    laptop.sync(a)
    laptop.flush()
    assert laptop.profile_of(a, laptop.whoami(a)["identity"])["name"] == "Alice"
    assert "beep from the bot" in web.get(BASE + "s/alice/index.html").decode()
