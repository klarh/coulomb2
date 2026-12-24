"""Moderation (coulomb.moderation): what this server carries. Decisions are
enforced by the roles that carry content -- never by touching anyone's
repository -- and every one is in a signed, chained log."""

import html
import re
import urllib.parse

import pytest

from coulomb.ids import b32, parse_object, split_oid
from coulomb.moderation import ModerationError

from .test_hosted import PNG, Browser, Server


@pytest.fixture
def hosted(tmp_path):
    s = Server(tmp_path)
    a = Browser(s)
    a.post("/app/signup", name="alice", password="correct horse")
    a.post("/app/post", text="hello world", back="/app/")
    a.post("/app/post", text="the bad post", files=[("dot.png", PNG)], back="/app/")
    s.web.sync_all(wait=True)
    yield s, a
    s.web.stop()


def site_files(s, name="alice"):
    host = s.roles["/host"]
    return [p for p in host._paths(name)]


def post_page(s, text):
    host = s.roles["/host"]
    for p in site_files(s):
        if p.startswith("post/") and text.encode() in (host._file("alice", p) or b""):
            return p
    raise AssertionError(text)


def status(browser, path):
    """What a reader of the site gets (a signed-in browser gets this server's view of a page instead)."""
    return Browser(browser.server).get("/s/alice/" + path)[0]


def test_withholding_a_post(hosted):
    s, a = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    bad, good = post_page(s, "the bad post"), post_page(s, "hello world")
    oid = parse_object(bad[len("post/"):-len(".html")])
    image = next(p for p in site_files(s) if p.startswith("coulomb/o/") and host._file("alice", p) == PNG)
    assert status(a, bad) == status(a, "index.html") == status(a, image) == 200

    with pytest.raises(ModerationError, match="reason"):
        mod.act(None, "withhold", "object", oid, " ")
    did = mod.act(None, "withhold", "object", oid, "Rule 3: no spam", preserve=True)
    # every file carrying it: its page, the pages listing it, its record, its image, the packs
    assert status(a, bad) == status(a, "index.html") == status(a, "feed.xml") == status(a, image) == 451
    assert status(a, good) == 200
    assert any(p.startswith("coulomb/p/") and host.withheld("alice", p) for p in site_files(s))
    kept = {k["path"] for k in mod.preserved(None, did)}
    assert "alice/" + bad in kept and "alice/" + image in kept
    # alice publishes again: a page made again with it in is withheld too (which pages list it
    # depends on where the feed's page breaks fall: content-defined, so it varies)
    a.post("/app/post", text="a new one", back="/app/")
    s.web.sync_all(wait=True)
    mark = b32(split_oid(oid)[1]).encode()
    listing = [p for p in site_files(s) if not p.startswith("coulomb/") and p != bad
               and mark in (host._file("alice", p) or b"")]
    assert listing and all(status(a, p) == 451 for p in listing)
    assert status(a, post_page(s, "a new one")) == 200
    assert all(status(a, p) == 200 for p in ("index.html", "feed.xml") if p not in listing)
    # she's told, and why
    alice = host.kv.getc("host", "site/alice")["iid"]
    note = mod.notices(alice)[0]
    assert note["reason"] == "Rule 3: no spam" and note["lifted"] is None
    # lifted: served again
    mod.lift(None, did, "appeal upheld")
    assert status(a, bad) == status(a, "index.html") == status(a, image) == 200
    assert mod.notices(alice)[0]["lifted"]["reason"] == "appeal upheld"
    # each step is in the log, signed and chained
    assert [e["what"] for e in mod.log()] == ["withhold", "open-preserved", "lift"]
    assert mod.verify_log() == (True, 3)
    e = mod.log()[0]
    host.kv.putc("mod", "log/000000000001", {**e, "reason": "something else"})
    assert mod.verify_log() == (False, 1)


def test_identical_copies_and_suspension(hosted):
    s, a = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    import hashlib

    b = Browser(s)
    b.post("/app/signup", name="bob", password="battery staple")
    b.post("/app/post", text="same picture", files=[("dot.png", PNG)], back="/app/")
    s.web.sync_all(wait=True)
    copies = [(n, p) for n in ("alice", "bob") for p in host._paths(n) if host._file(n, p) == PNG]
    assert len(copies) == 2
    mod.act(None, "withhold", "hash", hashlib.sha256(PNG).digest(), "known image")
    assert all(host.withheld(n, p) for n, p in copies)
    assert b.get(f"/s/bob/{copies[1][1]}")[0] == 451
    # suspending: nothing of the site is served, nothing written, the account can't sign in
    bob = host.kv.getc("host", "site/bob")["iid"]
    did = mod.act(None, "suspend", "identity", bob, "Rule 1")
    assert b.get("/s/bob/index.html")[0] == 451 and status(a, "index.html") == 200
    b.post("/app/post", text="still here?", back="/app/")
    s.web.sync_all(wait=True)
    assert "still here?" not in (host._file("bob", "index.html") or b"").decode()
    mod.lift(None, did, "done")
    assert b.get("/s/bob/index.html")[0] == 200


def test_staff_and_reports(hosted):
    s, _a = hosted
    mod = s.roles["/host"].mod
    alice = s.roles["/host"].kv.getc("host", "site/alice")["iid"]
    carol, dave = b"\x01" + b"c" * 32, b"\x01" + b"d" * 32
    with pytest.raises(ModerationError, match="admins"):
        mod.grant(carol, dave, "moderator")
    mod.grant(None, carol, "admin")
    mod.grant(carol, dave, "moderator")
    assert mod.role(dave) == "moderator" and not mod.can(dave, "staff") and mod.can(dave, "moderate")
    with pytest.raises(ModerationError, match="admins"):
        mod.preserved(dave, "0" * 16)
    # a report, from someone without an account; a deadline where its kind has one
    late = mod.report("other", {"kind": "url", "url": "https://x.example/"}, "a thing")
    rid = mod.report("intimate-imagery", {"kind": "identity", "id": alice}, "that's me", contact="me@x.example")
    assert [r["id"] for r in mod.reports()] == [rid, late]  # (due first)
    did = mod.act(dave, "suspend", "identity", alice, "per the report", report=rid)
    assert mod.get_report(rid)["status"] == "acted" and mod.get_report(rid)["outcome"]["decision"] == did
    assert mod.open_count() == 1
    mod.dismiss(dave, late, "not ours")
    assert mod.reports() == [] and mod.open_count() == 0
    assert [e["what"] for e in mod.log()] == ["grant", "grant", "suspend", "dismiss"]
    mod.dismiss(dave, late, "twice")  # (already closed: the count stays)
    assert mod.open_count() == 0
    mod.kv.delete("mod", "open")  # (lost, or from before the count: counted again)
    mod.report("other", {"kind": "url", "url": "https://x.example/"}, "again")
    assert mod.open_count() == 1
    assert mod.verify_log()[0]


def test_rooms_and_the_aggregator_follow_decisions(hosted):
    s, _a = hosted
    from coulomb.services import ServiceError

    mod, seq = s.roles["/host"].mod, s.roles["/sequencer"]
    room = parse_object(re.sub(r"^post/|\.html$", "", post_page(s, "hello world")))
    mod.act(None, "withhold", "room", room, "Rule 2")
    with pytest.raises(ServiceError, match="not available"):
        seq.room_read({"args": {"room": room}})
    with pytest.raises(ServiceError, match="not available"):
        seq.room_post({"args": {"room": room, "item": room, "loc": "https://x.example/"}})


def test_moderating_from_the_web(hosted):
    """Someone reports a post; staff decide from the queue; the author is told
    and appeals; nobody here sees it meanwhile; a suspended account can't
    sign in. Anyone can report, signed in or not."""
    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    from .test_hosted import first_id, follow_by_name

    bob, carol = Browser(s), Browser(s)
    bob.post("/app/signup", name="bob", password="battery staple")
    carol.post("/app/signup", name="carol", password="horse battery")
    bob.post("/app/post", text="something awful", back="/app/")
    follow_by_name(carol, "bob")
    s.web.sync_all(wait=True)
    s.web.sync_all(wait=True)
    _, home = carol.get("/app/")
    assert "something awful" in home
    post = first_id(home)
    mod.grant(None, host.kv.getc("host", "site/alice")["iid"], "admin")
    assert "/app/admin" in alice.get("/app/")[1] and "/app/admin" not in carol.get("/app/")[1]
    assert carol.get("/app/admin")[0] == 404

    _, form = carol.get(f"/app/report/{post}")
    assert "To this server" in form
    carol.post("/app/reports/server", subject=post, kind="harassment", text="aimed at me", back="/app/")
    _, queue = alice.get("/app/admin")
    assert "aimed at me" in queue and "harassment" in queue
    rid = mod.reports()[0]["id"]
    alice.post("/app/admin/act", subject=post, action="withhold", reason="Rule 4: harassment", report=rid,
               back="/app/admin")
    assert mod.reports() == [] and mod.decisions()[0]["by"] == host.kv.getc("host", "site/alice")["iid"]
    # nobody here sees it, whoever holds a copy; its author is told why, and can appeal
    assert "something awful" not in carol.get("/app/")[1]
    assert "something awful" not in carol.get(f"/app/post/{post}")[1]
    # bob still sees his own post, marked, and a Notices entry with what's new
    _, page = bob.get("/app/")
    assert "something awful" in page and "Not shown on this server: Rule 4: harassment" in page
    assert "Notices</span> <b class=dot>1</b></a>" in page and "flash err" not in page
    assert "Not shown on this server" in bob.get(f"/app/post/{post}")[1]
    assert "/app/notices" not in carol.get("/app/")[1]  # (nothing about hers)
    _, notes = bob.get("/app/notices")
    assert "Rule 4: harassment" in notes and "<b class=dot>" not in bob.get("/app/")[1]
    did = mod.decisions()[0]["id"]
    bob.post("/app/notices/appeal", id=did, text="it was a joke", back="/app/notices")
    assert mod.reports()[0]["kind"] == "appeal" and mod.reports()[0]["subject"]["decision"] == did
    alice.post("/app/admin/lift", id=did, reason="on appeal", back="/app/admin/decisions")
    assert "something awful" in carol.get("/app/")[1]
    _, log = alice.get("/app/admin/log")
    assert "Intact" in log and "on appeal" in log

    # anyone, no account needed
    nobody = Browser(s)
    st, page = nobody.get("/app/reports/new?about=https://example.com/x")
    assert st == 200 and "What's wrong" in page
    _, page = nobody.post("/app/reports/new", about="https://example.com/x", kind="copyright", text="mine",
                          contact="owner@example.com")
    assert "Reported." in page and mod.reports()[-1]["contact"] == "owner@example.com"

    # suspended: the open session ends, and signing in says why
    bob_iid = host.kv.getc("host", "site/bob")["iid"]
    mod.act(None, "suspend", "identity", bob_iid, "Rule 1")
    _, page = bob.get("/app/")
    assert "suspended" in page and "Rule 1" in page
    _, page = bob.post("/app/login", name="bob", password="battery staple")
    assert "suspended" in page and "bob" not in s.web.accounts


def test_a_room_and_its_messages_in_the_app(hosted):
    """Like posts: nobody else is shown what's withheld; its author is, with the reason."""
    s, alice = hosted
    mod = s.roles["/host"].mod
    _, page = alice.post("/app/rooms/new", name="Lobby", about="say hi", listed="1", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.post("/app/rooms/say", room=rid, text="welcome", back="/app/rooms/" + rid)
    alice.post("/app/rooms/say", room=rid, text="not this one", back="/app/rooms/" + rid)
    code = html.unescape(re.search(r"<p><span class=copyable><code>([^<]+)</code>", alice.get("/app/info/room/" + rid)[1]).group(1))
    bob = Browser(s)
    bob.post("/app/signup", name="bob", password="battery staple")
    bob.post("/app/rooms/join", code=code, back="/app/rooms/join")
    acct = s.web.accounts["alice"]
    msgs = acct.run(lambda: acct.p.room(rid))["messages"]
    bad = next(m["id"] for m in msgs if m["text"] == "not this one")
    bob.post("/app/rooms/say", room=rid, text="ha, agreed", reply=bad, back="/app/rooms/" + rid)
    s.web.sync_all(wait=True)
    assert "not this one" in bob.get("/app/rooms/" + rid)[1]

    mod.act(None, "withhold", "object", parse_object(bad), "Rule 5")
    _, page = bob.get("/app/rooms/" + rid)
    assert "welcome" in page and "ha, agreed" in page and "not this one" not in page  # (nor quoted)
    assert "a message not here" in page
    _, page = alice.get("/app/rooms/" + rid)
    assert "not this one" in page and "Not shown on this server: Rule 5" in page
    assert "not this one" not in bob.get("/app/messages")[1]

    mod.act(None, "withhold", "room", parse_object(rid), "Rule 6")
    _, page = bob.get("/app/rooms/" + rid)
    assert "welcome" not in page and "Not available on this server." in page
    assert "Lobby" not in bob.get("/app/messages")[1]
    _, page = alice.get("/app/rooms/" + rid)  # (its owner: still there, and why, with nowhere to post)
    assert "welcome" in page and "This room isn&#x27;t shown on this server: Rule 6" in page
    assert "chat-compose" not in page and "Lobby" in alice.get("/app/messages")[1]


def test_reports_by_source(hosted):
    """Reports without an account are kept with a keyed hash of where they
    came from (never the address): one source is limited on its own, and
    staff can delete its reports at once and stop taking more from it."""
    s, alice = hosted
    from coulomb.codec import encode
    from coulomb.moderation import SOURCE_REPORTS_PER_HOUR
    from coulomb.serve import PEER, peer_headers

    mod = s.roles["/host"].mod
    mod.grant(None, s.roles["/host"].kv.getc("host", "site/alice")["iid"], "moderator")

    def report(address, text="bad", **extra):
        b = Browser(s)
        return html.unescape(b.go("POST", "/app/reports/new", {"about": "https://x.example/", "kind": "spam",
                                                                "text": text, **extra}, headers={PEER: address})[1])

    for i in range(3):
        assert "Reported." in report("203.0.113.5", f"flood {i}")
    report("2001:db8::1", "v6 one")
    report("2001:db8::2", "v6 two")  # (the same /64: the same source)
    report("198.51.100.7", "a real one")
    by = {r["text"]: r["source"] for r in mod.reports()}
    assert len(set(by.values())) == 3 and by["v6 one"] == by["v6 two"] and by["flood 0"] == by["flood 2"]
    assert b"203.0.113.5" not in encode(mod.reports())
    # one source alone is limited
    for i in range(SOURCE_REPORTS_PER_HOUR - 3):
        report("203.0.113.5", f"more {i}")
    assert "too many" in report("203.0.113.5", "one too many") and "Reported." in report("198.51.100.8")

    # staff see where they came from, delete them all, and block it
    _, queue = alice.get("/app/admin")
    flood = by["flood 0"]
    assert f"from <code>{flood[:8]}</code> ({SOURCE_REPORTS_PER_HOUR} open)" in queue
    alice.post("/app/admin/purge-source", source=flood, block="1", back="/app/admin")
    left = {r["text"] for r in mod.reports()}
    assert not any(t.startswith(("flood", "more")) for t in left) and "a real one" in left
    assert "aren't taken" in report("203.0.113.5") and "Blocked sources" in alice.get("/app/admin")[1]
    assert [e["what"] for e in mod.log()][-2:] == ["purge-source", "block-source"]
    assert mod.log()[-2]["n"] == SOURCE_REPORTS_PER_HOUR
    alice.post("/app/admin/unblock-source", source=flood, back="/app/admin")
    assert mod.blocked_sources() == [] and mod.verify_log()[0]

    # the address is the connection's (or a trusted proxy's word), never the client's
    h = peer_headers({"X-Coulomb-Peer": "1.2.3.4", "X-Forwarded-For": "5.6.7.8, 9.9.9.9"}, "10.0.0.1")
    assert h[PEER] == "10.0.0.1"
    assert peer_headers({"X-Forwarded-For": "5.6.7.8, 9.9.9.9"}, "10.0.0.1", trust_proxy=True)[PEER] == "9.9.9.9"


def test_deciding_on_a_reported_post_or_its_author(hosted):
    """A post reported from the web: withhold it, or suspend the account that posted it."""
    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    mod.grant(None, host.kv.getc("host", "site/alice")["iid"], "admin")
    bob = Browser(s)
    bob.post("/app/signup", name="bob", password="correct horse")
    bob.post("/app/post", text="spam spam", back="/app/")
    s.web.sync_all(wait=True)
    pid = re.search(r"/app/post/([^'\"?]+)", bob.get("/app/")[1]).group(1)
    page = alice.get("/app/report/" + pid)[1]
    subject = html.unescape(re.search(r"reports/server>.*?name=subject value='([^']+)'", page).group(1))
    alice.post("/app/reports/server", subject=subject, kind="spam", text="all of it", back="/app/")

    queue = alice.get("/app/admin")[1]
    form = re.search(r"<form method=post action=/app/admin/act>.*?</form>", queue, re.DOTALL).group(0)
    assert "<option value=withhold>" in form and "<option value=suspend-author>Suspend its author</option>" in form
    fields = {k: html.unescape(v) for k, v in re.findall(r"name=(\w+) value='([^']*)'", form)}
    alice.post("/app/admin/act", **{**fields, "action": "suspend-author", "reason": "a spam account"})
    bobs = host.kv.getc("host", "site/bob")["iid"]
    assert mod.suspended(bobs) and mod.reports() == []
    assert "suspended" in html.unescape(Browser(s).post("/app/login", name="bob", password="correct horse")[1])


def test_the_log_about_one_post(hosted):
    """The log's and the decisions' links go to what's been done about that post."""
    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    mod.grant(None, host.kv.getc("host", "site/alice")["iid"], "admin")
    bad, good = (parse_object(post_page(s, t)[5:-5]) for t in ("the bad post", "hello world"))
    did = mod.act(None, "withhold", "object", bad, "rule 1", preserve=True)
    mod.act(None, "withhold", "object", good, "rule 2")
    mod.preserved(None, did)
    mod.lift(None, did, "on appeal")
    about = f"/app/admin/log?about={bad.hex()}"
    assert about in alice.get("/app/admin/log")[1]
    assert f"/app/admin/log?about={good.hex()}" in alice.get("/app/admin/decisions")[1]  # (the lifted one isn't there)
    page = alice.get(about)[1]
    assert re.findall(r"<td>(withhold|open-preserved|lift)</td>", page) == ["lift", "open-preserved", "withhold"]
    assert "rule 2" not in page and "/app/post/" in page  # (and a link to the post itself)
    assert [e["what"] for e in mod.log_about(good)] == ["withhold"]


def test_the_servers_numbers_for_owners_and_admins(hosted):
    """Moderation → Server: the last hour's charts and the timings, for owners and admins only."""
    s, a = hosted
    mod = s.roles["/host"].mod
    alice = s.roles["/host"].kv.getc("host", "site/alice")["iid"]
    mod.grant(None, alice, "moderator")
    assert a.get("/app/admin/server")[0] == 404 and "admin/server" not in a.get("/app/admin")[1]
    mod.grant(None, alice, "admin")
    status, page = a.get("/app/admin/server")
    assert status == 200 and "href=/app/admin/server class=on" in page
    # (a line, or a mark for a lone minute: run alone, every request is in this one)
    assert "<div class=chart><h3>Requests</h3>" in page and re.search(r"<(polyline|rect) class=line", page)
    assert "<td>request area=app/post method=POST</td>" in page and "<svg class=dist" in page
    assert "style=" not in page.split("<main", 1)[1]  # (no inline styles: the CSP has none)


def _invite_page_link(page):
    m = re.search(r"<pre class=key>([^<]+)</pre>", page)
    return html.unescape(m.group(1)) if m else None


def test_admins_make_invites_from_the_web(hosted):
    """Moderation → Invites: an owner or admin makes an invite link (shown
    once), for a name or any; it's in the log as theirs, never its code."""
    from coulomb.host import parse_invite
    from coulomb.ids import identity_text

    from .test_hosted import BASE

    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    me = host.kv.getc("host", "site/alice")["iid"]
    mod.grant(None, me, "admin")
    status, page = alice.get("/app/admin/invites")
    assert status == 200 and "href=/app/admin/invites class=on" in page and "No unused invites." in page
    assert "href=/app/admin/invites" in alice.get("/app/admin")[1]

    _, page = alice.post("/app/admin/invite", name="Dana", days="7", note="my sister", back="/app/admin/invites")
    link = _invite_page_link(page)
    assert "Invite made." in page and link.startswith(BASE + "app/join/") and "?name=dana#" in link
    assert "style=" not in page.split("<main", 1)[1]  # (no inline styles: the CSP has none)
    inv = parse_invite(link)
    [made] = host.invites()
    assert made["name"] == "dana" and made["by"] == me and made["note"] == "my sister"
    assert made["until"] - made["at"] == 7 * 86400 * 1000
    entry = mod.log(newest=True, limit=1)[0]
    assert entry["what"] == "invite" and entry["by"] == me and entry["subject"] == {"kind": "invite", "name": "dana"}
    assert entry["ref"] == made["ref"] and entry["reason"] == "my sister"
    assert inv["code"].hex() not in repr(entry) and mod.verify_log()[0]
    _, log = alice.get("/app/admin/log")
    assert "an invite for <b>dana</b>" in log

    # shown once; the list says who made it, never the link
    _, page = alice.get("/app/admin/invites")
    assert _invite_page_link(page) is None and "my sister" in page and identity_text(me)[:16] in page
    assert link.split("/app/join/")[1].split("?")[0] not in page

    # any name, and the shortest
    _, page = alice.post("/app/admin/invite", days="1", back="/app/admin/invites")
    assert "?name=" not in _invite_page_link(page)
    assert {i["until"] - i["at"] for i in host.invites()} == {86400 * 1000, 7 * 86400 * 1000}
    # what isn't offered, or is taken, isn't made
    for bad in ({"days": "365"}, {"days": "x"}, {"name": "alice"}, {"name": "no spaces"},
                {"note": "x" * 201}):
        _, page = alice.post("/app/admin/invite", **{"days": "7", **bad}, back="/app/admin/invites")
        assert "flash err" in page and _invite_page_link(page) is None
    assert len(host.invites()) == 2

    # the link signs Dana up, once
    dana = Browser(s)
    _, page = dana.get(link.split(BASE.rstrip("/"))[1].split("#")[0])
    assert "name=code" in page
    dana.post("/app/signup", name="dana", password="dana's password", code=link.split("/app/join/")[1].split("?")[0])
    assert host.kv.getc("host", "site/dana") is not None and len(host.invites()) == 1

    # used: which invite made which site, and when
    used = host.used_invites()[0]  # (the newest: alice came in by one too)
    dana_iid = host.kv.getc("host", "site/dana")["iid"]
    assert used["ref"] == made["ref"] and used["site"] == "dana" and used["iid"] == dana_iid
    assert used["by"] == me and used["note"] == "my sister" and used["used"] >= made["at"]
    _, page = alice.get("/app/admin/invites")
    assert "<h2>Used invites</h2>" in page and f"href='/app/people/{identity_text(dana_iid)}'>dana</a>" in page
    assert page.count("my sister") == 1  # (no longer among the unused)


def test_only_admins_make_invites(hosted):
    """The invite endpoint checks the role on the server for every request:
    a moderator, an account that isn't staff, a request with no session,
    one from another site and one without the form's token are all refused,
    and nothing is made."""
    from .test_hosted import respond

    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    me = host.kv.getc("host", "site/alice")["iid"]
    form = {"name": "eve", "days": "7", "back": "/app/"}  # (where an error is shown, whoever asks)

    # a moderator: no page, no tab, and the action refused
    mod.grant(None, me, "moderator")
    assert alice.get("/app/admin/invites")[0] == 404
    assert "admin/invites" not in alice.get("/app/admin")[1]
    _, page = alice.post("/app/admin/invite", **form)
    assert "only admins make invites" in page and host.invites() == []
    with pytest.raises(ModerationError, match="only admins"):
        mod.invite(me, host, "eve", 86400 * 1000)

    # an account that isn't staff
    carol = Browser(s)
    carol.post("/app/signup", name="carol", password="horse battery")
    assert carol.get("/app/admin/invites")[0] == 404
    _, page = carol.post("/app/admin/invite", **form)
    assert "only admins make invites" in page and host.invites() == []

    # no session at all
    status, h, _ = respond(s.roles, "POST", "/app/admin/invite",
                           urllib.parse.urlencode(form).encode(),
                           {"content-type": "application/x-www-form-urlencoded"}, s.web)
    assert status == 303 and h["Location"] == "/app/" and host.invites() == []
    assert Browser(s).get("/app/admin/invites")[1].count("Make an invite") == 0

    # an admin, but the form came from elsewhere, or without its token
    mod.grant(None, me, "admin")
    alice.get("/app/admin/invites")
    for headers in ({"origin": "https://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"}):
        status, _ = alice.go("POST", "/app/admin/invite", form, headers=headers)
        assert status == 403
    for token in ("", "not-the-token"):
        status, _ = alice.go("POST", "/app/admin/invite", {**form, "csrf": token})
        assert status == 403
    assert host.invites() == []

    # and once it's all in order, it works; a demoted admin can't any more
    _, page = alice.post("/app/admin/invite", **form)
    assert "Invite made." in page and len(host.invites()) == 1
    assert _invite_page_link(alice.get("/app/admin/invites")[1]) is not None
    mod.grant(None, me, None)
    _, page = alice.post("/app/admin/invite", **{**form, "name": "frank"})
    assert "only admins make invites" in page and alice.get("/app/admin/invites")[0] == 404
    assert len(host.invites()) == 1


def test_operator_invites_are_logged(hosted):
    """`coulomb-serve invite` makes the invite as the operator, in the log too."""
    from coulomb.serve import invite_for

    from .test_hosted import BASE

    s, _ = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    invite_for(s.roles, BASE, "gina")
    [inv] = host.invites()
    entry = mod.log(newest=True, limit=1)[0]
    assert inv["name"] == "gina" and "by" not in inv
    assert entry["what"] == "invite" and entry["by"] is None and entry["ref"] == inv["ref"]


def test_admins_revoke_unused_invites(hosted):
    """Moderation → Invites → Revoke: an owner or admin takes back an unused
    invite (anyone's); its link stops working, and it's in the log. Nobody
    else can, and a forged or stale form can't either."""
    from coulomb.serve import invite_for

    from .test_hosted import BASE, respond

    s, alice = hosted
    host, mod = s.roles["/host"], s.roles["/host"].mod
    me = host.kv.getc("host", "site/alice")["iid"]
    mod.grant(None, me, "admin")
    _, page = alice.post("/app/admin/invite", name="hana", days="7", back="/app/admin/invites")
    link = _invite_page_link(page)
    code = link.split("/app/join/")[1].split("?")[0]
    invite_for(s.roles, BASE, "ivan")  # (the operator's, from the command line)
    hana, ivan = sorted(host.invites(), key=lambda i: i["name"])
    _, page = alice.get("/app/admin/invites")
    assert page.count("action=/app/admin/uninvite") == 2 and f"value='{hana['ref']}'" in page
    assert "data-confirm=" in page

    # refused: a moderator, an account that isn't staff, no session, another site, no or a wrong token
    form = {"ref": hana["ref"], "back": "/app/"}
    mod.grant(None, me, "moderator")
    _, page = alice.post("/app/admin/uninvite", **form)
    assert "only admins revoke invites" in page
    with pytest.raises(ModerationError, match="only admins"):
        mod.revoke_invite(me, host, hana["ref"])
    carol = Browser(s)
    carol.post("/app/signup", name="carol", password="horse battery")
    _, page = carol.post("/app/admin/uninvite", **form)
    assert "only admins revoke invites" in page
    status, h, _ = respond(s.roles, "POST", "/app/admin/uninvite", urllib.parse.urlencode(form).encode(),
                           {"content-type": "application/x-www-form-urlencoded"}, s.web)
    assert status == 303 and h["Location"] == "/app/"
    mod.grant(None, me, "admin")
    alice.get("/app/admin/invites")
    for headers in ({"origin": "https://evil.example"}, {"origin": "null"}, {"sec-fetch-site": "cross-site"}):
        assert alice.go("POST", "/app/admin/uninvite", form, headers=headers)[0] == 403
    for token in ("", "not-the-token"):
        assert alice.go("POST", "/app/admin/uninvite", {**form, "csrf": token})[0] == 403
    assert len(host.invites()) == 2

    # what isn't an unused invite's reference changes nothing
    for bad in ("", "zz", "0" * 16, hana["ref"][:8], hana["ref"] + "00"):
        _, page = alice.post("/app/admin/uninvite", ref=bad, back="/app/admin/invites")
        assert "flash err" in page
    assert len(host.invites()) == 2

    # an admin revokes one (the operator's too): gone, logged, and the link no longer signs up
    _, page = alice.post("/app/admin/uninvite", ref=hana["ref"], back="/app/admin/invites")
    assert "Invite revoked." in page and [i["name"] for i in host.invites()] == ["ivan"]
    entry = mod.log(newest=True, limit=1)[0]
    assert entry["what"] == "uninvite" and entry["by"] == me and entry["ref"] == hana["ref"]
    assert entry["subject"] == {"kind": "invite", "name": "hana"} and mod.verify_log()[0]
    assert "an invite for <b>hana</b>" in alice.get("/app/admin/log")[1]
    dana = Browser(s)
    assert "has been used or has expired" in dana.get(f"/app/join/{code}")[1]
    _, page = dana.post("/app/signup", name="hana", password="hana's password", code=code)
    assert "has been used or has expired" in page and host.kv.getc("host", "site/hana") is None
    _, page = alice.post("/app/admin/uninvite", ref=hana["ref"], back="/app/admin/invites")
    assert "no such unused invite" in page  # (twice: nothing more)
    alice.post("/app/admin/uninvite", ref=ivan["ref"], back="/app/admin/invites")
    assert host.invites() == [] and "No unused invites." in alice.get("/app/admin/invites")[1]


def test_staff_see_open_reports_on_an_open_page(hosted):
    import json

    s, a = hosted
    s.web.events_wait = 0
    mod = s.roles["/host"].mod
    mod.grant(None, s.roles["/host"].kv.getc("host", "site/alice")["iid"], "admin")
    assert "/app/admin" in json.loads(a.get("/app/events")[1])["dots"]
    mod.report("spam", {"kind": "url", "url": "https://x.example/"}, "junk")
    assert json.loads(a.get("/app/events")[1])["dots"]["/app/admin"] == 1
    assert "Moderation</span> <b class=dot>1</b>" in a.get("/app/")[1]
    bob = Browser(s)
    bob.post("/app/signup", name="bob", password="battery staple")
    assert "/app/admin" not in json.loads(bob.get("/app/events")[1])["dots"]  # (not staff)
