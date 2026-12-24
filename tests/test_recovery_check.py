"""Settings → Devices → Check your recovery key: whether a key works, with nothing about the
identity changed (nothing signed, written or published), the key never shown back, a few
checks a minute, and a used or wrong key told apart from neither each other nor which it is."""
import html
import re
import secrets

from coulomb.serve import invite_for
from coulomb_app.api import api_methods
from coulomb_app.profile import Profile

from .test_hosted import Browser, Server
from .test_static_web import BASE, PASS, browser, get, post, server


def _flash(page):
    m = re.search(r"class='?flash (ok|err)'?[^>]*>([^<]*)<", page)
    return (m.group(1), html.unescape(m.group(2))) if m else None


def test_checking_the_recovery_key(tmp_path):
    s = Server(tmp_path)
    try:
        a = Browser(s)
        _, page = a.post("/app/signup", name="alice", password="correct horse")
        key = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)
        _, page = a.get("/app/settings/devices")
        assert "action=/app/devices/check-key" in page and "spellcheck=false" in page

        acct = s.web.accounts["alice"]

        def state():
            repo = acct.p.repo
            return repr(repo.store.envelope(repo.iid)), repo.store.change_seq()

        was = acct.run(state)
        _, page = a.post("/app/devices/check-key", key=key.upper(), back="/app/settings/devices")
        assert _flash(page) == ("ok", "That's a working recovery key. Keep it safe and offline.")
        assert key not in page and key.upper() not in page
        assert acct.run(state) == was  # (nothing changed)

        for wrong in (secrets.token_hex(32), "not a key"):
            _, page = a.post("/app/devices/check-key", key=wrong, back="/app/settings/devices")
            assert _flash(page) == ("err", "That isn't one of your current recovery keys.") and wrong not in page

        # used: the same answer as a wrong one
        _, page = a.post("/app/devices/controller", key=key, back="/app/settings/devices")
        new = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)
        _, page = a.post("/app/devices/check-key", key=key, back="/app/settings/devices")
        assert _flash(page) == ("err", "That isn't one of your current recovery keys.")

        _, page = a.post("/app/devices/check-key", key=new, back="/app/settings/devices")  # (its new one)
        assert _flash(page)[0] == "ok"
        _, page = a.post("/app/devices/check-key", key=new, back="/app/settings/devices")  # (the sixth)
        assert _flash(page) == ("err", "Too many checks: wait a minute.")
    finally:
        s.web.stop()


def test_only_for_whoever_may_use_secrets():
    assert "check_recovery_key" in api_methods(Profile, read_only=True, needs={"secret"})
    assert "check_recovery_key" not in api_methods(Profile, needs={"read", "read-private", "post"})


def test_in_the_static_app_it_runs_in_the_browser(tmp_path):
    roles, net, web = server()
    w = browser(tmp_path / "b", web, net)
    page = post(w, "setup/create", name="Alice", invite=invite_for(roles, BASE, "alice"),
                passphrase=PASS, again=PASS)
    key = re.search(r"<pre class=key>([^<]+)</pre>", page).group(1)
    assert "action=/app/devices/check-key" in get(w, "/app/settings/devices")
    page = post(w, "devices/check-key", key=key, back="/app/settings/devices")
    assert _flash(page) == ("ok", "That's a working recovery key. Keep it safe and offline.") and key not in page
