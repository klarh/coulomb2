"""Moderation (coulomb.moderation): what this server carries. Decisions are
enforced by the roles that carry content -- never by touching anyone's
repository -- and every one is in a signed, chained log."""

import re

import pytest

from coulomb.ids import parse_object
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
    # alice publishes again: a page made again with it in is withheld too
    a.post("/app/post", text="a new one", back="/app/")
    s.web.sync_all(wait=True)
    assert status(a, "index.html") == 451 and status(a, post_page(s, "a new one")) == 200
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
    mod.dismiss(dave, late, "not ours")
    assert mod.reports() == []
    assert [e["what"] for e in mod.log()] == ["grant", "grant", "suspend", "dismiss"]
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
    _, page = bob.get("/app/")
    assert "isn't shown on this server" in page
    _, notes = bob.get("/app/notices")
    assert "Rule 4: harassment" in notes and "isn't shown" not in bob.get("/app/")[1]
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
    s, alice = hosted
    mod = s.roles["/host"].mod
    _, page = alice.post("/app/rooms/new", name="Lobby", about="say hi", listed="1", back="/app/rooms/new")
    rid = re.search(r"name=room value='([^']+)'", page).group(1)
    alice.post("/app/rooms/say", room=rid, text="welcome", back="/app/rooms/" + rid)
    alice.post("/app/rooms/say", room=rid, text="not this one", back="/app/rooms/" + rid)
    s.web.sync_all(wait=True)
    _, page = alice.get("/app/rooms/" + rid)
    assert "not this one" in page
    acct = s.web.accounts["alice"]
    msgs = acct.run(lambda: acct.p.room(rid))["messages"]
    bad = parse_object(next(m["id"] for m in msgs if m["text"] == "not this one"))
    mod.act(None, "withhold", "object", bad, "Rule 5")
    _, page = alice.get("/app/rooms/" + rid)
    assert "welcome" in page and "not this one" not in page
    mod.act(None, "withhold", "room", parse_object(rid), "Rule 6")
    _, page = alice.get("/app/rooms/" + rid)
    assert "welcome" not in page
