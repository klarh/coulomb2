"""The limits worth adding next (design C.Q.9), built: periods shorter than a month, New accounts
(their first days, in place of Everyone), a site's files and writes an hour, open sign-up bounded
(an hour, an address a day, the server's budget) while invites still work, invites that put the
account in groups, a web account's posts an hour and uploads a day, and its inbox."""

import pytest

from coulomb.host import invite_link, parse_invite, resolve_invite
from coulomb.keep import MB as KEEP_MB
from coulomb.keep import policy
from coulomb.kv import MemoryKV, open_kv
from coulomb.limits import DAY_MS, GB, NEW, LimitError, Limits, period
from coulomb.services import ServiceError

from .conftest import Clock
from .test_host import BASE, Server
from .test_host import hosted as host_site
from .test_hosted import PNG
from .test_limits import iid_of, web  # noqa: F401

HOUR = 3_600_000


def make():
    clock = Clock()
    return Limits(MemoryKV(clock), clock), clock


def test_periods_and_a_count_an_hour():
    assert period(0) == "1970-01" and period(0, "day") == "1970-01-01"
    assert period(5 * HOUR + 7 * 60_000, "hour") == "1970-01-01T05"
    assert period(5 * HOUR + 7 * 60_000, "minute") == "1970-01-01T05:07"
    lim, clock = make()
    a = b"a" * 32
    lim.set_override(None, a, "host.writes", 2)
    lim.take(a, "host.writes")
    lim.take(a, "host.writes")
    with pytest.raises(LimitError, match="an hour"):
        lim.take(a, "host.writes")
    clock.t += HOUR
    lim.take(a, "host.writes")  # (the next hour's)
    lim.set_override(None, a, "host.writes", "unlimited")
    for _ in range(5):
        lim.take(a, "host.writes")


def test_new_accounts_get_new_accounts_values_for_their_first_days():
    lim, clock = make()
    new, old = b"n" * 32, b"o" * 32
    born = {new: clock(), old: clock() - 30 * DAY_MS}
    lim.born = born.get
    lim.edit_group(None, "everyone", None, {"web.posts": 60, "invites.month": 2})
    assert lim.value(new, "web.posts") == 60  # (New accounts sets nothing yet)
    lim.edit_group(None, NEW, None, {"web.posts": 5}, days=7)
    assert lim.value(new, "web.posts") == 5 and lim.value(old, "web.posts") == 60  # (less, though "generous")
    assert lim.value(new, "invites.month") == 2  # (Everyone's, where New accounts sets nothing)
    assert lim.explain(new)["web.posts"] == (5, "New accounts")
    gid = lim.make_group(None, "Supporters", {"web.posts": 100})
    lim.add(None, gid, new)
    assert lim.value(new, "web.posts") == 100  # (other groups still give more)
    lim.remove(None, gid, new)
    clock.t += 7 * DAY_MS
    assert lim.value(new, "web.posts") == 60  # (a week on: Everyone's again, without anything changing)
    assert lim.value(b"x" * 32, "web.posts") == 60  # (no site here: never new)
    with pytest.raises(LimitError):
        lim.add(None, NEW, old)  # (it's by age, not by membership)
    with pytest.raises(LimitError):
        lim.edit_group(None, NEW, None, {}, days=0)
    assert [g["id"] for g in lim.groups()] == [gid]


def test_a_site_keeps_at_most_its_files_and_its_writes_an_hour(world, tmp_path):
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock))
    _, ta = host_site(world, srv, "alice")
    h = srv.host
    lim, iid = h.mod.limits, h.kv.getc(h.NS, "site/alice")["iid"]
    assert h.born(iid) is not None  # (when it was made: New accounts goes by it)
    have = h.usage("alice")["files"]
    assert have == h.kv.count("site/alice") + h.kv.count("size/alice") > 0
    lim.set_override(None, iid, "host.files", have + 2)
    ta._call("apply", {"ops": [["put", "a.bin", b"1"], ["put", "b.bin", b"2"]]})
    with pytest.raises(ServiceError, match="files"):
        ta._call("apply", {"ops": [["put", "c.bin", b"3"]]})
    assert ta.read("c.bin") is None
    ta._call("apply", {"ops": [["put", "a.bin", b"11"]]})  # (a file replaced: none more)
    ta._call("apply", {"ops": [["delete", "a.bin"], ["put", "c.bin", b"3"]]})  # (one goes, one comes)
    assert h.usage("alice")["files"] == have + 2 == h.kv.count("site/alice") + h.kv.count("size/alice")
    site = h.kv.getc(h.NS, "site/alice")  # (a site from before files were counted: counted from its rows)
    h.kv.putc(h.NS, "site/alice", {k: v for k, v in site.items() if k != "files"})
    assert h.usage("alice")["files"] == have + 2
    ta._call("apply", {"ops": [["delete", "c.bin"]]})
    assert h.kv.getc(h.NS, "site/alice")["files"] == have + 1

    lim.set_override(None, iid, "host.writes", lim.used(iid, "host.writes") + 1)
    ta._call("apply", {"ops": [["put", "b.bin", b"22"]]})
    with pytest.raises(ServiceError, match="too many writes"):
        ta._call("apply", {"ops": [["put", "b.bin", b"222"]]})
    world.clock.t += HOUR
    ta._call("apply", {"ops": [["put", "b.bin", b"222"]]})


def test_open_sign_up_is_bounded_and_invites_still_work(world):
    srv = Server(world, open_signup=True, signups_hour=2, signups_source_day=1)
    h = srv.host
    h.take_signup("here")
    with pytest.raises(ServiceError, match="from here"):
        h.take_signup("here")
    h.take_signup("there")
    with pytest.raises(ServiceError, match="this hour"):
        h.take_signup("elsewhere")  # (refused: not counted against "elsewhere")
    world.clock.t += HOUR
    h.take_signup("elsewhere")
    h.budget, h._total = 0, None  # (the sites keep all the server takes: closed, but for invites)
    with pytest.raises(ServiceError, match="full"):
        h.take_signup("new")
    assert h.signup_closed() is not None
    host_site(world, srv, "alice")  # (with an invite)


def test_an_invite_puts_its_account_in_groups(world):
    srv = Server(world)
    h = srv.host
    lim = h.mod.limits
    gid = lim.make_group(None, "Supporters", {"host.bytes": 5 * GB})
    code = h.mod.invite(None, h, "carol", DAY_MS, groups=[gid])
    with pytest.raises(Exception, match="no such group"):
        h.mod.invite(None, h, None, DAY_MS, groups=["0" * 16])
    srv.invite = lambda name=None: resolve_invite(parse_invite(invite_link(BASE, h.key.public, code, name)),
                                                  world.fetcher)
    repo, _ = host_site(world, srv, "carol")
    assert [g["name"] for g in lim.groups_of(repo.iid)] == ["Supporters"]
    assert lim.value(repo.iid, "host.bytes") == 5 * GB
    assert h.used_invites()[0]["groups"] == [gid]


def test_a_web_account_posts_and_uploads_within_its_limits(web):  # noqa: F811
    s, alice, _ = web
    lim = s.roles["/host"].mod.limits
    me = iid_of(s, "alice")
    lim.set_override(None, me, "web.posts", 2)
    for i in range(2):
        alice.post("/app/post", text=f"post {i}", back="/app/")
    _, page = alice.post("/app/post", text="one too many", back="/app/")
    assert "posts an hour" in page and lim.used(me, "web.posts") == 2
    acct = s.web.accounts["alice"]
    assert "one too many" not in str(acct.run(lambda: acct.p.view(["home"])))
    lim.set_override(None, me, "web.posts", 100)
    _, page = alice.post("/app/post", text="", back="/app/")  # (refused by the action: given back)
    assert lim.used(me, "web.posts") == 2

    lim.set_override(None, me, "web.media", 10)
    _, page = alice.post("/app/post", text="a picture", files=[("a.png", PNG)], back="/app/")
    assert "uploads a day" in page.lower() and lim.used(me, "web.media") == 0


def test_a_web_account_keeps_at_most_its_web_keep(web):  # noqa: F811
    s, _, _ = web
    lim = s.roles["/host"].mod.limits
    acct = s.web.accounts["alice"]
    store = acct.p.repo.store
    assert acct.run(lambda: policy(store))["public_media"]["mb"] is None  # (unlimited by default)
    lim.set_override(None, iid_of(s, "alice"), "web.keep", 200 * KEEP_MB)
    got = acct.run(lambda: policy(store))
    assert got["public_media"]["mb"] == 200 and got["public_text"]["mb"] is None  # (sizes only)
    acct.run(lambda: acct.p.set_storage("public_media", None, 50))
    assert acct.run(lambda: policy(store))["public_media"]["mb"] == 50  # (less is the account's to choose)


def test_an_inbox_holds_at_most_its_inbox_items_and_posts_in_rooms_a_minute(world):
    from coulomb.crypto import SigningKey
    from coulomb.moderation import Moderation
    from coulomb.services import Inbox, Sequencer

    key = SigningKey.generate()
    mod = Moderation(key, MemoryKV(world.clock), world.clock)
    bob = world.identity("bob")
    inbox = Inbox(key, world.fetcher, clock=world.clock, tenants=[(bob.iid, [world.url("bob")])])
    inbox.moderation = mod
    mod.limits.set_override(None, bob.iid, "inbox.items", 2)
    for i in range(2):
        inbox.submit({"args": {"to": bob.iid, "item": f"sealed {i}".encode()}})
    with pytest.raises(ServiceError, match="inbox full"):
        inbox.submit({"args": {"to": bob.iid, "item": b"sealed 2"}})

    seq = Sequencer(key, clock=world.clock)
    seq.mod = mod
    room = bob.create({"type": "chat.room@1", "name": "lobby", "time": world.clock()})
    mod.limits.set_override(None, bob.iid, "room.posts", 1)
    seq.room_post({"args": {"room": room, "item": room, "loc": world.url("bob")}})
    with pytest.raises(ServiceError, match="a lot just now"):
        seq.room_post({"args": {"room": room, "item": room, "loc": world.url("bob")}})
    world.clock.t += 60_000
    seq.room_post({"args": {"room": room, "item": room, "loc": world.url("bob")}})
