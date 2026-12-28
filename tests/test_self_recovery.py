"""Recovering without the recovery key (design C.P.7) and the server standing in (C.P.8), on
the web front end.

- Self-recovery: Settings → Devices makes a new recovery key with the password alone. Others see
  the person marked (a red outline, and why) until they trust it; those who don't follow them,
  until both some days and some posts have passed, the posts counted at most one a gap apart,
  as this server first saw them.
- Standing in: chosen at sign-up; an admin starts a reset, it waits, the account can cancel it,
  then its link sets a new password and makes a proper recovery (nothing marked).
"""
import html
import re

from microblog import app as mb_app

from .test_hosted import Browser, Server


def _key(page):
    return re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)


def _marked(page, name):
    """Whether the card(s) of `name` on the page are marked unchecked."""
    cards = re.findall(r'<article class="card[^"]*"[^>]*>.*?</article>', page, re.DOTALL)
    theirs = [c for c in cards if f">{name}</a>" in c]
    assert theirs, name
    return all("card unchecked" in c or " unchecked " in c.split(">", 1)[0] for c in theirs)


def test_self_recovery_is_marked_until_trusted_or_it_fades(tmp_path):
    s = Server(tmp_path, apps=("social", "chat"), web_extra={"unchecked": (2.0, 3, 1.0)})
    try:
        a, b, c = Browser(s), Browser(s), Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        b.post("/app/signup", name="bob", display="Bob", password="correct horse")
        c.post("/app/signup", name="carol", display="Carol", password="correct horse")
        a.post("/app/post", text="before it all", back="/app/")
        s.web.sync_all(wait=True)
        alice = s.web.accounts["alice"]
        b.post("/app/follow", identity=alice.identity, location=s.web.host.site_url("alice"), back="/app/")
        d = s.web._directory()
        d.sync()
        assert not _marked(c.get("/app/everyone")[1], "Alice")

        page = a.get("/app/settings/sign-in")[1]
        assert "action=/app/devices/self-recover" in page
        _, page = a.post("/app/devices/self-recover", old="wrong", back="/app/settings/sign-in")
        assert "The password isn't right." in html.unescape(page)
        _, page = a.post("/app/devices/self-recover", old="correct horse", back="/app/settings/sign-in")
        new = _key(page)
        assert alice.run(lambda: alice.p.check_recovery_key(new))
        a.post("/app/post", text="after it", back="/app/")
        s.web.sync_all(wait=True)
        d.sync()

        # carol (doesn't follow): marked on Everyone and on alice's page, with why and the choice
        page = c.get("/app/everyone")[1]
        assert _marked(page, "Alice") and "without their recovery key" in page
        page = c.get("/app/people/" + alice.identity)[1]
        assert "class='profile unchecked'" in page and "Their device signed it" in page and "Trust it" in page
        assert "unchecked-note" not in a.get("/app/people/" + alice.identity)[1]  # (not to herself)

        # fading (not for followers): two days and three posts, an hour apart, as this server saw them
        u = d.run(lambda app: app.unchecked(alice.p.repo.iid))
        assert u["posts"] == 0  # (made before this server saw the recovery: not counted)
        store = d.run(lambda app: app.store)
        for n in range(4):  # (four posts in a burst: count once)
            a.post("/app/post", text=f"burst {n}", back="/app/")
        s.web.sync_all(wait=True)
        d.sync()
        d.run(lambda app: app._unchecked_seen.clear())
        assert d.run(lambda app: app.unchecked(alice.p.repo.iid))["posts"] == 1  # (a burst: once)
        got = store.unchecked(alice.p.repo.iid)
        store.set_state("unchecked/" + alice.p.repo.iid.hex(), {**got, "counted": got["counted"] - 3_600_001})
        d.run(lambda app: app._unchecked_seen.clear())
        assert d.run(lambda app: app.unchecked(alice.p.repo.iid))["posts"] == 1  # (nothing new since)
        a.post("/app/post", text="an hour on", back="/app/")
        s.web.sync_all(wait=True)
        d.sync()
        d.run(lambda app: app._unchecked_seen.clear())  # (kept a few seconds)
        assert d.run(lambda app: app.unchecked(alice.p.repo.iid))["posts"] == 2  # (an hour on: one more)
        got = store.unchecked(alice.p.repo.iid)
        store.set_state("unchecked/" + alice.p.repo.iid.hex(),
                        {**got, "posts": 3, "seen": got["seen"] - 3 * 86_400_000})
        d.run(lambda app: app._unchecked_seen.clear())
        assert not _marked(c.get("/app/everyone")[1], "Alice")  # (faded, for carol)
        assert _marked(b.get("/app/everyone")[1], "Alice")  # (bob follows: until he trusts it)

        page = b.get("/app/people/" + alice.identity)[1]
        digest = re.search(r"name=digest value='?([0-9a-f]+)", page).group(1)
        b.post("/app/trust-recovery", digest=digest, back="/app/people/" + alice.identity)
        assert not _marked(b.get("/app/everyone")[1], "Alice")
        assert "unchecked-note" not in b.get("/app/people/" + alice.identity)[1]
    finally:
        s.web.stop()


def test_posts_counted_once_a_gap_apart(tmp_path):
    """(The store's counting alone.)"""
    from coulomb.store import Store

    st = Store(str(tmp_path / "s"))
    iid = b"\x01" * 34
    st.set_state("unchecked/" + iid.hex(), {"digest": b"d" * 32, "seen": 0, "posts": 0, "counted": 0, "last": None})
    hour = 3_600_000
    assert st.count_unchecked_post(iid, b"p1", hour, 10 * hour)["posts"] == 1
    assert st.count_unchecked_post(iid, b"p2", hour, 10 * hour + 5)["posts"] == 1  # (too soon)
    assert st.count_unchecked_post(iid, b"p2", hour, 11 * hour)["posts"] == 2
    assert st.count_unchecked_post(iid, b"p2", hour, 20 * hour)["posts"] == 2  # (the same post again)
    assert mb_app.UNCHECKED_GAP_S > 0


def test_the_server_standing_in(tmp_path):
    s = Server(tmp_path, apps=("social", "chat"))
    try:
        a = Browser(s)
        page = a.get("/app/")[1]
        assert "name=standin" in page and "Let this server reset my password" in page
        _, page = a.post("/app/signup", name="alice", display="Alice", password="correct horse", standin="1")
        mine = _key(page)
        alice = s.web.accounts["alice"]
        assert s.web.stand.on("alice")
        assert alice.run(lambda: alice.p.check_recovery_key(mine))
        kept = s.web.stand.read("alice")
        assert kept["master"] == alice.client.master_key()
        assert alice.run(lambda: alice.p.check_recovery_key(kept["recovery"].hex()))  # (the server's works too)
        b = Browser(s)
        b.post("/app/signup", name="bob", display="Bob", password="correct horse")
        assert not s.web.stand.on("bob")

        # an owner starts a reset; the account sees it and can cancel it
        s.web.host.mod.owners.add(alice.p.repo.iid)
        _, page = a.post("/app/admin/reset", name="bob", reason="lost it", back="/app/admin/resets")
        assert "isn" in page and "standing in" in page  # (not for bob)
        _, page = a.post("/app/admin/reset", name="alice", reason="asked in person", back="/app/admin/resets")
        link = re.search(r"(http[^<'\"]*/app/reset/[^<'\"]+)", page).group(1)
        assert "The server will reset your password" in a.get("/app/")[1]
        a.post("/app/devices/standin-cancel", back="/app/settings/sign-in")
        assert "The server will reset your password" not in a.get("/app/")[1]
        v = Browser(s)
        assert "used, cancelled" in v.get("/app/reset/" + link.rsplit("/", 1)[1])[1]

        # again; before it's due, the link says when; then it sets a new password and a new key
        _, page = a.post("/app/admin/reset", name="alice", reason="asked in person", back="/app/admin/resets")
        link = "/app/reset/" + re.search(r"/app/reset/([^<'\"]+)", page).group(1)
        assert "takes effect on" in v.get(link)[1]
        s.web.standin_wait = 0
        rec = s.web.stand.pending("alice")
        import json

        (s.web.base / "alice" / "standin.reset").write_text(json.dumps({**rec, "due": 0}))
        gen = alice.run(lambda: alice.p.repo.authority.gen)
        _, page = v.post("/app/reset", link=link.rsplit("/", 1)[1], name="alice", password="a new password")
        fresh = _key(page)
        assert fresh != mine
        alice = s.web.accounts["alice"]
        auth = alice.run(lambda: alice.p.repo.authority)
        assert auth.gen == gen + 1 and auth.unchecked == ()  # (a proper recovery: nothing marked)
        assert alice.run(lambda: alice.p.check_recovery_key(fresh))
        assert not alice.run(lambda: alice.p.check_recovery_key(mine))
        assert "used, cancelled" in v.get(link)[1]  # (once)
        # the old password is gone; the new one works
        w = Browser(s)
        assert "wrong password" in w.post("/app/login", name="alice", password="correct horse")[1]
        assert w.post("/app/login", name="alice", password="a new password")[0] in (200, 303)

        # stopping it: with the password; a new key of their own, nothing kept
        _, page = v.post("/app/devices/standin-off", old="a new password", back="/app/settings/sign-in")
        own = _key(page)
        assert not s.web.stand.on("alice") and alice.run(lambda: alice.p.check_recovery_key(own))
        # and on again, with the recovery key
        _, page = v.post("/app/devices/standin-on", key=own, back="/app/settings/sign-in")
        assert s.web.stand.on("alice") and alice.run(lambda: alice.p.check_recovery_key(_key(page)))
    finally:
        s.web.stop()


def test_staff_recovered_that_way_are_held_until_an_owner_trusts_it(tmp_path):
    """A self-recovered admin has no powers (no Moderation) until an owner trusts the recovery
    for the server, or, only with unchecked_staff_fades, until it fades."""
    s = Server(tmp_path, apps=("social", "chat"), web_extra={"unchecked": (2.0, 1, 1.0)})
    try:
        a, o = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        o.post("/app/signup", name="olga", display="Olga", password="correct horse")
        mod = s.web.host.mod
        alice, olga = s.web.accounts["alice"], s.web.accounts["olga"]
        mod.owners.add(olga.p.repo.iid)
        mod.grant(None, alice.p.repo.iid, "admin")
        assert a.get("/app/admin/staff")[0] == 200

        a.post("/app/devices/self-recover", old="correct horse", back="/app/settings/sign-in")
        assert mod.role(alice.p.repo.iid) is None and a.get("/app/admin/staff")[0] == 404  # (at once)
        s.web.sync_all(wait=True)
        s.web._directory().sync()
        s.web._holds.clear()
        assert mod.role(alice.p.repo.iid) is None  # (and as the directory read it)
        page = o.get("/app/admin/staff")[1]
        assert "held: recovered without their recovery key" in page and "admin/trust-recovery" in page

        # fading alone doesn't give them back (by default)...
        d = s.web._directory()
        store = d.run(lambda app: app.store)
        got = store.unchecked(alice.p.repo.iid)
        store.set_state("unchecked/" + alice.p.repo.iid.hex(), {**got, "posts": 5, "seen": got["seen"] - 3 * 86_400_000})
        d.run(lambda app: app._unchecked_seen.clear())
        s.web._holds.clear()
        assert mod.role(alice.p.repo.iid) is None
        s.web.unchecked_staff_fades = True  # (...unless the server says so)
        s.web._holds.clear()
        assert mod.role(alice.p.repo.iid) == "admin"
        s.web.unchecked_staff_fades = False
        s.web._holds.clear()

        # an owner trusts it, for the server: logged, and their powers are back
        o.post("/app/admin/trust-recovery", identity=alice.identity, back="/app/admin/staff")
        s.web._holds.clear()
        assert mod.role(alice.p.repo.iid) == "admin" and a.get("/app/admin/staff")[0] == 200
        assert any(e["what"] == "trust-recovery" for e in mod.log(newest=True, limit=5))
    finally:
        s.web.stop()


def test_trusted_from_a_card_and_marked_in_the_gallery(tmp_path):
    """Someone recovered that way: Trust right on their card (Everyone), and the gallery's page of
    them says it as the social one does."""
    s = Server(tmp_path, apps=("social", "chat", "gallery"))
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        b.post("/app/signup", name="bob", display="Bob", password="correct horse")
        alice = s.web.accounts["alice"]
        b.post("/app/follow", identity=alice.identity, location=s.web.host.site_url("alice"), back="/app/")
        a.post("/app/devices/self-recover", old="correct horse", back="/app/settings/sign-in")
        a.post("/app/post", text="after it", back="/app/")
        s.web.sync_all(wait=True)
        s.web._directory().sync()

        page = b.get("/app/gallery/people/" + alice.identity)[1]
        assert "class='profile unchecked'" in page and "Their device signed it" in page

        page = b.get("/app/everyone")[1]
        card = re.search(r'<article class="card unchecked[^"]*".*?</article>', page, re.DOTALL).group(0)
        digest = re.search(r"action=/app/trust-recovery.*?name=digest value='?([0-9a-f]+)", card, re.DOTALL).group(1)
        b.post("/app/trust-recovery", digest=digest, back="/app/everyone")
        assert "card unchecked" not in b.get("/app/everyone")[1]
        assert "unchecked-note" not in b.get("/app/gallery/people/" + alice.identity)[1]
    finally:
        s.web.stop()


def test_in_the_browser_app_with_the_passphrase(tmp_path):
    from coulomb.serve import invite_for

    from .test_static_web import BASE, PASS, browser, get, post, server

    roles, net, web = server()
    w = browser(tmp_path / "b", web, net)
    page = post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"), passphrase=PASS, again=PASS)
    old = _key(page)
    page = get(w, "/app/settings/sign-in")
    assert "action=/app/devices/self-recover" in page and "Passphrase" in page
    page = post(w, "devices/self-recover", old="not it", back="/app/settings/sign-in")
    assert "The passphrase isn't right." in html.unescape(page)
    page = post(w, "devices/self-recover", old=PASS, back="/app/settings/sign-in")
    new = _key(page)
    assert new != old
    assert "That's a working recovery key" in html.unescape(post(w, "devices/check-key", key=new,
                                                                 back="/app/settings/sign-in"))
