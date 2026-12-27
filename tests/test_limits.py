"""Limits per account (coulomb.limits, design C.Q): groups and overrides, the most generous group
wins, end dates; the host's byte count (reserved before a write, settled after); invites counted
by the month; and the pages staff and accounts use."""

import html
import re

import pytest

from coulomb.kv import MemoryKV, open_kv
from coulomb.limits import (
    ATTRS,
    EVERYONE,
    GB,
    MB,
    UNLIMITED,
    LimitError,
    Limits,
    parse,
    show,
)
from coulomb.moderation import ModerationError
from coulomb.services import ServiceError

from .conftest import Clock
from .test_host import Server
from .test_host import hosted as host_site
from .test_hosted import Browser
from .test_hosted import Server as WebServer

DAY = 86400 * 1000


def make():
    clock = Clock()
    return Limits(MemoryKV(clock), clock), clock


def _two(values):
    """Storage and invites, of an account's values (the attributes these tests are about)."""
    return {k: values[k] for k in ("host.bytes", "invites.month")}


def test_values_as_staff_type_them():
    storage, invites = ATTRS[:2]
    assert parse(storage, "") is None and parse(storage, " unlimited ") == UNLIMITED
    assert parse(storage, "2 GB") == parse(storage, "2g") == 2 * GB
    assert parse(storage, "500") == parse(storage, "500 MB") == 500 * MB  # (nobody means 500 bytes)
    assert parse(storage, "1.5 GB") == int(1.5 * GB) and parse(storage, "0") == 0
    assert parse(invites, "5") == 5
    for bad in ("lots", "-1", "5 apples"):
        with pytest.raises(LimitError):
            parse(storage, bad)
    with pytest.raises(LimitError):
        parse(invites, "2 GB")
    assert show(storage, GB) == "1 GB" and show(storage, UNLIMITED) == "unlimited" and show(invites, 3) == "3"


def test_the_most_generous_group_wins_and_an_override_wins_over_all():
    lim, _ = make()
    a, b = b"a" * 32, b"b" * 32
    assert _two(lim.resolve(a)) == {"host.bytes": GB, "invites.month": 0}  # (the defaults)
    lim.edit_group(None, EVERYONE, None, {"host.bytes": 2 * GB})
    assert lim.value(a, "host.bytes") == 2 * GB
    small = lim.make_group(None, "Small", {"host.bytes": MB, "invites.month": 2})
    big = lim.make_group(None, "Big", {"host.bytes": 5 * GB})
    lim.add(None, small, a)
    # a smaller group's value doesn't take away from Everyone's; its invites (unset elsewhere) count
    assert _two(lim.explain(a)) == {"host.bytes": (2 * GB, "Everyone"), "invites.month": (2, "Small")}
    lim.add(None, big, a)
    assert lim.explain(a)["host.bytes"] == (5 * GB, "Big")
    lim.edit_group(None, small, "Small", {"host.bytes": UNLIMITED, "invites.month": 2})
    assert lim.value(a, "host.bytes") == UNLIMITED  # (unlimited beats any number)
    lim.set_override(None, a, "host.bytes", 100 * MB)
    assert lim.explain(a)["host.bytes"] == (100 * MB, "override")  # (less than its groups give: staff's call)
    lim.set_override(None, a, "host.bytes", None)
    assert lim.value(a, "host.bytes") == UNLIMITED
    assert lim.value(b, "host.bytes") == 2 * GB and lim.groups_of(b) == []
    # the names: unique, and not Everyone's
    with pytest.raises(LimitError, match="already"):
        lim.make_group(None, "big", {})
    with pytest.raises(LimitError, match="already"):
        lim.make_group(None, "everyone", {})
    lim.drop_group(None, big)
    assert [g["name"] for g in lim.groups_of(a)] == ["Small"] and lim.size_of(big) == 0


def test_memberships_and_overrides_end():
    lim, clock = make()
    a = b"a" * 32
    g = lim.make_group(None, "Trial", {"invites.month": 3})
    with pytest.raises(LimitError, match="future"):
        lim.add(None, g, a, until=clock() - 1)
    lim.add(None, g, a, until=clock.t + DAY)
    lim.set_override(None, a, "host.bytes", 10 * MB, until=clock.t + 2 * DAY)
    assert _two(lim.resolve(a)) == {"host.bytes": 10 * MB, "invites.month": 3}  # (cached now)
    clock.t += DAY + 1
    assert _two(lim.resolve(a)) == {"host.bytes": 10 * MB, "invites.month": 0}  # (the cache knew when to stop)
    assert lim.members(g) == []
    clock.t += DAY
    assert lim.resolve(a)["host.bytes"] == GB


def test_another_process_sees_changes():
    """Two processes share the store: one's cached answers are checked against the other's changes."""
    clock = Clock()
    kv = MemoryKV(clock)
    one, two = Limits(kv, clock), Limits(kv, clock)
    a = b"a" * 32
    assert two.value(a, "invites.month") == 0
    g = one.make_group(None, "Friends", {"invites.month": 4})
    one.add(None, g, a)
    assert two.value(a, "invites.month") == 4
    one.set_override(None, a, "invites.month", 1)
    assert two.value(a, "invites.month") == 1


def test_counted_by_the_month():
    lim, clock = make()
    a = b"a" * 32
    with pytest.raises(LimitError, match="can't"):
        lim.take(a, "invites.month")
    lim.set_override(None, a, "invites.month", 2)
    lim.take(a, "invites.month")
    lim.take(a, "invites.month")
    assert lim.left(a, "invites.month") == 0
    with pytest.raises(LimitError, match="used"):
        lim.take(a, "invites.month")
    lim.give_back(a, "invites.month")
    assert lim.left(a, "invites.month") == 1
    clock.t += 32 * DAY  # (a new month)
    assert lim.left(a, "invites.month") == 2


def test_the_host_counts_a_batch_refused_partway(world, tmp_path):
    """A batch that's over the limit is refused before anything is written, so nothing goes
    uncounted (it used to keep the files before the one that went over, and not count them)."""
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock), quota=200_000)
    _, ta = host_site(world, srv, "alice")
    h = srv.host
    before = h.kv.getc(h.NS, "site/alice")["bytes"]
    with pytest.raises(ServiceError, match="full"):
        ta._call("apply", {"ops": [["put", f"f{i}.bin", bytes(150_000)] for i in range(5)]})
    assert h.kv.getc(h.NS, "site/alice")["bytes"] == before
    assert ta.read("f0.bin") is None
    [(name, was, now)] = h.recount("alice")
    assert name == "alice" and was == now == before
    # under the limit: counted
    ta._call("apply", {"ops": [["put", "ok.bin", bytes(1000)]]})
    assert h.kv.getc(h.NS, "site/alice")["bytes"] == before + 1000 == h.recount("alice")[0][2]
    use = h.usage("alice")
    assert {k: use[k] for k in ("bytes", "limit")} == {"bytes": before + 1000, "limit": 200_000}
    assert use["files"] == h.kv.count("site/alice") + h.kv.count("size/alice")


def test_a_full_site_can_still_move_its_head(world, tmp_path):
    """At its limit a site can still write what keeps it working (its head, a little past the
    limit), not more files."""
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock), quota=200_000)
    _, ta = host_site(world, srv, "alice")
    h = srv.host
    have = h.kv.getc(h.NS, "site/alice")["bytes"]
    ta._call("apply", {"ops": [["put", "fill.bin", bytes(200_000 - have)]]})
    with pytest.raises(ServiceError, match="full"):
        ta._call("apply", {"ops": [["put", "more.bin", bytes(10)]]})
    head = next(p for p in h._paths("alice") if p.endswith("head.cbor"))
    assert ta.put_if(head, b"x" * 100, ta.read(head))


def test_a_group_raises_a_sites_limit(world, tmp_path):
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock), quota=200_000)
    _, ta = host_site(world, srv, "alice")
    h, lim = srv.host, srv.host.mod.limits
    iid = h.kv.getc(h.NS, "site/alice")["iid"]
    with pytest.raises(ServiceError, match="full"):
        ta._call("apply", {"ops": [["put", "big.bin", bytes(300_000)]]})
    g = lim.make_group(None, "Big", {"host.bytes": 2 * MB})
    lim.add(None, g, iid)
    ta._call("apply", {"ops": [["put", "big.bin", bytes(300_000)]]})
    assert h.usage("alice")["limit"] == 2 * MB
    # in the log, about her
    assert [e["what"] for e in srv.host.mod.log_about(iid)][-1] == "assign"


# --- the web --------------------------------------------------------------------------------


@pytest.fixture
def web(tmp_path):
    s = WebServer(tmp_path)
    a, b = Browser(s), Browser(s)
    a.post("/app/signup", name="alice", password="correct horse")
    b.post("/app/signup", name="bob", password="battery staple")
    s.web.sync_all(wait=True)
    yield s, a, b
    s.web.stop()


def iid_of(s, name):
    return s.roles["/host"].kv.getc("host", "site/" + name)["iid"]


def test_staff_set_limits_from_the_web(web):
    """Moderation → Limits: everyone's values, a group made, accounts added by typing their
    names, one account's own limit; no identity is pasted, no list of every account."""
    s, alice, _ = web
    host = s.roles["/host"]
    mod, lim = host.mod, host.mod.limits
    mod.grant(None, iid_of(s, "alice"), "admin")
    status, page = alice.get("/app/admin/limits")
    assert status == 200 and "href=/app/admin/limits class=on" in page
    _, page = alice.post("/app/admin/limits/everyone", **{"a.host.bytes": "2 GB", "a.invites.month": "",
                                                          "back": "/app/admin/limits"})
    assert lim.group(EVERYONE)["attrs"] == {"host.bytes": 2 * GB}
    alice.post("/app/admin/limits/group-new", name="Friends", **{"a.invites.month": "3", "a.host.bytes": "",
                                                                  "back": "/app/admin/limits"})
    [g] = lim.groups()
    assert g["name"] == "Friends" and g["attrs"] == {"invites.month": 3}
    # a name that isn't a site: none are added, and it says which
    _, page = alice.post("/app/admin/limits/members-add", group=g["id"], names="bob, nobody",
                         back=f"/app/admin/limits/group/{g['id']}")
    assert "nobody" in html.unescape(page) and lim.size_of(g["id"]) == 0
    _, page = alice.post("/app/admin/limits/members-add", group=g["id"], names="bob", until="",
                         back=f"/app/admin/limits/group/{g['id']}")
    assert lim.value(iid_of(s, "bob"), "invites.month") == 3 and "/app/admin/limits/account/bob" in page
    # finding an account: by the start of its name
    _, page = alice.get("/app/admin/limits?q=bo")
    assert "/app/admin/limits/account/bob" in page and "/account/alice" not in page
    _, page = alice.get("/app/admin/limits/account/bob")
    assert "Friends" in page and "Storage" in page
    alice.post("/app/admin/limits/override", identity=bob_text(s), until="2099-01-01",
               **{"a.host.bytes": "10 MB", "a.invites.month": "", "back": "/app/admin/limits/account/bob"})
    assert lim.explain(iid_of(s, "bob"))["host.bytes"] == (10 * MB, "override")
    assert lim.overrides(iid_of(s, "bob"))["host.bytes"]["until"] > 0
    # the log says what changed
    _, page = alice.get("/app/admin/log")
    assert "into Friends" in page and "Storage: 10 MB" in page
    alice.post("/app/admin/limits/member-remove", group=g["id"], identity=bob_text(s),
               back="/app/admin/limits/account/bob")
    assert lim.value(iid_of(s, "bob"), "invites.month") == 0


def bob_text(s):
    from coulomb.ids import identity_text

    return identity_text(iid_of(s, "bob"))


def test_moderators_assign_but_only_admins_change_groups(web):
    s, alice, bob = web
    lim = s.roles["/host"].mod.limits
    s.roles["/host"].mod.grant(None, iid_of(s, "alice"), "moderator")
    g = lim.make_group(None, "Friends", {"invites.month": 3})
    status, page = alice.get("/app/admin/limits")
    assert status == 200 and "/app/admin/limits/everyone" not in page and "group-new" not in page
    _, page = alice.post("/app/admin/limits/everyone", **{"a.host.bytes": "9 GB", "back": "/app/admin/limits"})
    assert lim.group(EVERYONE)["attrs"] == {} and "only owners and admins" in page
    alice.post("/app/admin/limits/members-add", group=g, names="bob", back="/app/admin/limits")
    assert lim.size_of(g) == 1
    # an account that isn't staff: no pages, and the actions refused
    assert bob.get("/app/admin/limits")[0] == 404
    bob.post("/app/admin/limits/override", identity=bob_text(s), **{"a.host.bytes": "unlimited", "back": "/app/"})
    assert lim.overrides(iid_of(s, "bob")) == {}


def test_an_account_sees_its_limits_and_makes_its_invites(web):
    """Settings → Limits: the limits alone (not where they come from), and invites when its
    month allows."""
    s, _, bob = web
    lim = s.roles["/host"].mod.limits
    status, page = bob.get("/app/settings/limits")
    assert status == 200 and "used of 1 GB" in page and "Invite someone" not in page
    g = lim.make_group(None, "Friends", {"invites.month": 1})
    lim.add(None, g, iid_of(s, "bob"))
    _, page = bob.get("/app/settings/limits")
    assert "1 left this month" in page and "Friends" not in page
    _, page = bob.post("/app/limits/invite", days="7", note="for my sister", back="/app/settings/limits")
    link = html.unescape(re.search(r"<pre class=key>([^<]+)</pre><button type=button class=copy data-copy", page).group(1))
    assert "/app/join/" in link and "all your invites for this month" in page
    _, page = bob.post("/app/limits/invite", days="7", back="/app/settings/limits")
    assert "used your invites" in html.unescape(page)
    assert len(s.roles["/host"].invites()) == 1


def test_invites_beyond_the_month_are_refused(web):
    s, _, _ = web
    host, mod = s.roles["/host"], s.roles["/host"].mod
    me = iid_of(s, "bob")
    with pytest.raises(ModerationError, match="only admins"):
        mod.invite(me, host, None, DAY, "")
    mod.limits.set_override(None, me, "invites.month", 1)
    mod.invite(me, host, None, DAY, "")
    with pytest.raises(ModerationError, match="used"):
        mod.invite(me, host, None, DAY, "")


def test_staff_see_who_is_near_their_limits(world, tmp_path):
    """The list of accounts near a limit is kept as they write: in at 80%, out again below it,
    and a refusal (a site too full for a write) is counted for the month."""
    srv = Server(world, kv=open_kv(f"sqlite:///{tmp_path}/host.db", world.clock), quota=200_000)
    _, ta = host_site(world, srv, "alice")
    h, lim = srv.host, srv.host.mod.limits
    iid = h.kv.getc(h.NS, "site/alice")["iid"]
    have = h.kv.getc(h.NS, "site/alice")["bytes"]
    assert lim.near("host.bytes") == []
    ta._call("apply", {"ops": [["put", "a.bin", bytes(170_000 - have)]]})
    [e] = lim.near("host.bytes")
    assert e["iid"] == iid and e["used"] == 170_000 and e["limit"] == 200_000 and e["refused"] == 0
    ta._call("apply", {"ops": [["delete", "a.bin"]]})
    assert lim.near("host.bytes") == []
    with pytest.raises(ServiceError, match="full"):
        ta._call("apply", {"ops": [["put", "big.bin", bytes(300_000)]]})
    [e] = lim.near("host.bytes")
    assert e["refused"] == 1 and e["refused_at"]
    # invites: in when most are used, and refusals counted
    lim.set_override(None, iid, "invites.month", 2)
    lim.take(iid, "invites.month")
    assert lim.near("invites.month") == []
    lim.take(iid, "invites.month")
    with pytest.raises(LimitError):
        lim.take(iid, "invites.month")
    [e] = lim.near("invites.month")
    assert e["used"] == 2 and e["refused"] == 1
    world.clock.t += 32 * DAY  # (a new month: this month's list starts empty)
    assert lim.near("invites.month") == []


def test_the_near_limits_page(web):
    s, alice, _ = web
    host, mod = s.roles["/host"], s.roles["/host"].mod
    lim = mod.limits
    mod.grant(None, iid_of(s, "alice"), "moderator")
    _, page = alice.get("/app/admin/limits")
    assert "No account is near any of its limits." in page
    bob = iid_of(s, "bob")
    used = host.kv.getc("host", "site/bob")["bytes"]
    lim.set_override(None, bob, "host.bytes", used)  # (full)
    host._watch({}, host.kv.getc("host", "site/bob"), always=True)
    _, page = alice.get("/app/admin/limits")
    assert "Storage: 1 at the limit" in page and "/app/admin/limits/near" in page
    _, page = alice.get("/app/admin/limits/near")
    assert "/app/admin/limits/account/bob" in page and "100%" in page
    # its limit raised since: not near any more, though the list hasn't been written since
    lim.set_override(None, bob, "host.bytes", None)
    _, page = alice.get("/app/admin/limits/near")
    assert "/account/bob" not in page
