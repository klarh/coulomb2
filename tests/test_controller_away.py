"""The controller off the server (design C.L.6): sealed under a key the device has only while
someone gives it one (a passkey's secret), and the device no admin otherwise."""

import os

import pytest

from coulomb.repo import Locked, Repo
from coulomb.vault import Vault


def test_a_controller_kept_away(tmp_path):
    v, ck = Vault(os.urandom(32)), Vault(os.urandom(32))
    held = {"v": ck}
    path = tmp_path / "server"
    repo, _ = Repo.new(path, ["https://a.example/"], vault=v, label="server")
    repo.keep_controller_with(lambda: held["v"])
    assert repo.device_key in repo.authority.revoked  # (its admin power: its admin cert is worth nothing now)
    assert repo.is_publisher() and repo.keys.get("admin_cert") is None
    assert (path / "controller.sealed").exists()

    held["v"] = None  # (between actions: nobody's given it)
    assert repo.controller_away and repo.is_admin and not repo.admin_now
    with pytest.raises(Locked):
        repo.set_aggregate("index")
    repo.box_upkeep()  # (background upkeep: no admin work, no error)
    held["v"] = ck  # (an action with the passkey)
    repo.set_aggregate("index")
    assert repo.authority.aggregate == "index"

    # opened again: still sealed away (the everyday vault doesn't open it)
    again = Repo.open(path, vault=v, controller_vault=lambda: None)
    assert again.controller_away and again.authority.aggregate == "index"
    with pytest.raises(Locked):
        again.set_aggregate(None)
    with pytest.raises(Exception):  # noqa: B017 -- (the everyday key isn't its key)
        Repo.open(path, vault=v)
    got = Repo.open(path, vault=v, controller_vault=lambda: ck)
    got.set_aggregate(None)
    assert got.authority.aggregate is None


def test_the_controller_in_a_passkey_on_the_web(tmp_path):
    from coulomb_app.passkeys import Passkeys, b64u

    from .test_hosted import Browser, Server

    s = Server(tmp_path)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", password="correct horse")
        acct = s.web.accounts["alice"]
        _, page = a.get("/app/settings/sign-in")
        assert "Keep it in a passkey" not in page  # (no passkey with a secret yet)
        Passkeys(s.web.base / "alice").add("cred-1", {"alg": -7, "key": "k"}, "my phone", os.urandom(32),
                                           os.urandom(32), "salt")
        _, page = a.get("/app/settings/sign-in")
        assert "data-passkey=controller" in page and "cred-1" in page
        secret = b64u(os.urandom(32))
        before = acct.run(lambda: acct.p.repo.device_key)
        _, page = a.post("/app/controller/passkey", controller_secret=secret, controller_cred="cred-1",
                         back="/app/settings/sign-in")
        assert "Kept by your passkey “my phone”" in page
        repo = acct.run(lambda: acct.p.repo)
        assert acct.run(lambda: repo.controller_away and repo.device_key == before and before in repo.authority.revoked)

        assert "revoked" not in a.get("/app/settings/devices")[1]  # (it still publishes: no revoked device)
        # an admin action: asks for the passkey, then goes through with it
        _, page = a.post("/app/aggregate", level="index", back="/app/settings/sharing")
        assert "Confirm with your passkey" in page and "action='/app/aggregate'" in page and "value='index'" in page
        assert acct.run(lambda: repo.authority.aggregate) is None
        _, page = a.post("/app/aggregate", level="index", back="/app/settings/sharing",
                         controller_secret=b64u(os.urandom(32)), controller_cred="cred-1")
        assert "didn" in page and acct.run(lambda: repo.authority.aggregate) is None  # (another secret: no)
        a.post("/app/aggregate", level="index", back="/app/settings/sharing", controller_secret=secret,
               controller_cred="cred-1")
        assert acct.run(lambda: repo.authority.aggregate) == "index" and acct.run(lambda: repo.controller_away)
        _, page = a.post("/app/passkey/remove", id="cred-1", back="/app/settings/sign-in")
        assert "keeps your controller" in page and Passkeys(s.web.base / "alice").find("cred-1")
        Passkeys(s.web.base / "alice").add("cred-2", {"alg": -7, "key": "k"}, "old key", None, None, "")
        a.post("/app/passkey/remove", id="cred-2", back="/app/settings/sign-in")  # (any other: removed)
        assert Passkeys(s.web.base / "alice").find("cred-2") is None

        # everyday work goes on without it
        a.post("/app/post", text="still posting", back="/app/")
        s.web.sync_all(wait=True)
        from coulomb.serve import respond

        assert b"still posting" in respond(s.roles, "GET", "/s/alice/")[2]
    finally:
        s.web.stop()
