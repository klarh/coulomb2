"""A forgotten password (coulomb_app.forgot, coulomb_app.passkeys): a passkey signs in (its
PRF secret opens the account's key copy) and the password is chosen again; a device still
signed in approves a request; an email link for an account the server stands in for; a
message to the admins, with the account's recovery address and note."""
import hashlib
import json
import os
import re
import urllib.parse

import pytest

from coulomb.serve import respond
from coulomb_app.passkeys import b64u

from .test_hosted import Browser, Server

ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
from cryptography.hazmat.primitives import hashes, serialization


class Authenticator:
    """A passkey, as a browser would hand its answers to passkey.js."""

    def __init__(self, origin: str, rp_id: str, prf: bool = True):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.id, self.origin, self.rp = os.urandom(16), origin, hashlib.sha256(rp_id.encode()).digest()
        self.secret = os.urandom(32) if prf else None
        self.user = b""

    def _client(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin}).encode()

    def create(self, o: dict) -> dict:
        self.user = _unb(o["user_id"])
        spki = self.key.public_key().public_bytes(serialization.Encoding.DER,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo)
        return {"challenge": o["challenge"], "id": b64u(self.id), "alg": -7, "spki": b64u(spki),
                "client": b64u(self._client("webauthn.create", o["challenge"])),
                "auth": b64u(self.rp + b"\x45" + bytes(4)), "prf": b64u(self.secret) if self.secret else "",
                "label": "test key"}

    def get(self, o: dict) -> dict:
        client, auth = self._client("webauthn.get", o["challenge"]), self.rp + b"\x05" + bytes(4)
        sig = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return {"challenge": o["challenge"], "id": b64u(self.id), "user": b64u(self.user), "client": b64u(client),
                "auth": b64u(auth), "sig": b64u(sig), "prf": b64u(self.secret) if self.secret else ""}


def _unb(s):
    import base64

    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def jpost(b: Browser, path: str, obj: dict):
    headers = {"cookie": b.cookie, "content-type": "application/json"}
    status, h, out = respond(b.server.roles, "POST", path, json.dumps(obj).encode(), headers, b.server.web)
    if "Set-Cookie" in h:
        b.cookie = h["Set-Cookie"].split(";")[0]
    return status, json.loads(out)


def _csrf(b: Browser, page: str) -> str:
    return re.search(r"name=csrf value='?([^'> ]+)", page).group(1)


def test_a_passkey_signs_in_and_the_password_is_chosen_again(tmp_path):
    s = Server(tmp_path, web_extra={"visitor_lookups": (600, 100)})  # (every request here: one address)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        page = a.get("/app/settings/sign-in")[1]
        assert "data-passkey=add" in page and "/app/passkey.js" in page
        csrf = _csrf(a, page)
        u = urllib.parse.urlsplit(s.web.public)
        key = Authenticator(f"{u.scheme}://{u.netloc}", u.hostname)

        assert jpost(Browser(s), "/app/passkey/options", {"purpose": "add"})[0] == 403  # (signed in only)
        _, o = jpost(a, "/app/passkey/options", {"csrf": csrf, "purpose": "add"})
        status, got = jpost(a, "/app/passkey/add", {"csrf": csrf, **key.create(o)})
        assert status == 200 and got["go"] == "/app/settings/sign-in"
        page = a.get("/app/settings/sign-in")[1]
        assert "test key" in page and "Passkey added." in page
        # (a challenge works once)
        assert jpost(a, "/app/passkey/add", {"csrf": csrf, **key.create(o)})[0] == 400

        # someone else's origin, or a wrong signature: refused
        v = Browser(s)
        _, o = jpost(v, "/app/passkey/options", {"purpose": "login"})
        bad = {**key.get(o), "sig": key.get({"challenge": "x"})["sig"]}
        assert "isn't one" in jpost(v, "/app/passkey/login", bad)[1]["error"]
        _, o = jpost(v, "/app/passkey/options", {"purpose": "login"})
        other = Authenticator("https://evil.example", u.hostname)
        other.key, other.id, other.user, other.secret = key.key, key.id, key.user, key.secret
        assert "isn't for this page" in jpost(v, "/app/passkey/login", other.get(o))[1]["error"]

        # in, by the passkey alone (its secret opens the key); then a new password without the old
        _, o = jpost(v, "/app/passkey/options", {"purpose": "login"})
        status, got = jpost(v, "/app/passkey/login", key.get(o))
        assert status == 200 and got["go"] == "/app/settings/sign-in"
        page = v.get("/app/settings/sign-in")[1]
        assert "Signed in with a passkey" in page and "action=/app/passkey/new" not in page
        assert "action=/app/password/new" in page
        v.post("/app/password/new", password="a fresh password", back="/app/settings/sign-in")
        w = Browser(s)
        assert "wrong password" in w.post("/app/login", name="alice", password="correct horse")[1]
        assert w.post("/app/login", name="alice", password="a fresh password")[0] == 200
        assert "used" in v.get("/app/settings/sign-in")[1]

        # a passkey without PRF can't open an account the server doesn't stand in for
        nop = Authenticator(f"{u.scheme}://{u.netloc}", u.hostname, prf=False)
        csrf = _csrf(v, v.get("/app/settings/sign-in")[1])
        # (only just after signing in: a stolen session can't add one)
        s.web.sessions[v.cookie.split("=", 1)[1].split(".", 1)[1]].started -= 3600
        assert "just after" in jpost(v, "/app/passkey/options", {"csrf": csrf, "purpose": "add"})[1]["error"]
        s.web.sessions[v.cookie.split("=", 1)[1].split(".", 1)[1]].started += 3600
        _, o = jpost(v, "/app/passkey/options", {"csrf": csrf, "purpose": "add"})
        jpost(v, "/app/passkey/add", {"csrf": csrf, **nop.create(o)})
        _, o = jpost(Browser(s), "/app/passkey/options", {"purpose": "login"})
        assert "can't open your account" in jpost(Browser(s), "/app/passkey/login", nop.get(o))[1]["error"]
    finally:
        s.web.stop()


def test_a_device_still_signed_in_approves(tmp_path):
    s = Server(tmp_path)
    try:
        a = Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="correct horse")
        v = Browser(s)
        assert "Forgot your password?" in v.get("/app/")[1]
        _, page = v.post("/app/forgot", name="alice")
        assert "Waiting" in page
        req = json.loads((s.web.base / "alice" / "forgot.json").read_text())
        assert req["state"] == "waiting"
        page = a.get("/app/")[1]
        assert "Someone asked to reset your password" in page
        a.post("/app/forgot/deny", back="/app/")
        assert "Someone asked" not in a.get("/app/")[1]

        # again, approved: the asking browser chooses the password (once)
        status, h, _ = respond(s.roles, "POST", "/app/forgot", b"name=alice",
                               {"content-type": "application/x-www-form-urlencoded"}, s.web)
        assert status == 303
        link = h["Location"]
        assert "Waiting" in v.get(link)[1]
        code = re.search(r"<pre class=key>(\d{6})</pre>", v.get(link)[1]).group(1)
        _, page = a.post("/app/forgot/approve", code="000000" if code != "000000" else "111111", back="/app/")
        assert "isn&#x27;t the code" in page and "Waiting" in v.get(link)[1]  # (never blindly)
        a.post("/app/forgot/approve", code=code, back="/app/")
        page = v.get(link)[1]
        assert "A new password for alice" in page
        _, page = v.post("/app/forgot/set", link=link.rsplit("/", 1)[1], name="alice", password="another password")
        assert "Password changed." in page
        assert "expired, or been used" in Browser(s).get(link)[1]
        w = Browser(s)
        assert w.post("/app/login", name="alice", password="another password")[0] == 200
        assert "Someone asked" not in w.get("/app/")[1]
    finally:
        s.web.stop()


def test_email_links_and_messages_to_the_admins(tmp_path):
    from coulomb_app.mail import Mailer

    s = Server(tmp_path)
    try:
        mail = s.web.forgot.mailer = Mailer("relay.invalid", "coulomb@example.org")
        mail.sent = []
        a = Browser(s)
        _, page = a.post("/app/signup", name="alice", display="Alice", password="correct horse", standin="1",
                         email="alice@example.org", note="ask for me on the forum")
        assert s.web.forgot.contact("alice") == {"email": "alice@example.org", "confirmed": False,
                                                 "note": "ask for me on the forum"}
        confirm = re.search(r"/app/confirm-email/(\S+)", mail.sent[-1].get_content()).group(1)
        assert mail.sent[-1]["To"] == "alice@example.org"
        v = Browser(s)
        v.post("/app/forgot", name="alice")  # (not confirmed yet: no link)
        assert len(mail.sent) == 1
        assert "Confirmed." in v.get("/app/confirm-email/" + confirm)[1]
        assert s.web.forgot.contact("alice")["confirmed"]
        assert "used or has expired" in v.get("/app/confirm-email/" + confirm)[1]

        s.web.host.kv.delete("forgot", "mailed/alice")
        v.post("/app/forgot", name="alice", message="I lost my phone")
        assert len(mail.sent) == 2 and "/app/reset/alice." in mail.sent[-1].get_content()
        assert "The server will reset your password" in a.get("/app/")[1]  # (and it can be cancelled)
        v.post("/app/forgot", name="alice")  # (one email a while)
        assert len(mail.sent) == 2

        # the admins see the request, with the address and the note
        s.web.host.mod.owners.add(s.web.accounts["alice"].p.repo.iid)
        page = a.get("/app/admin/resets")[1]
        assert "Asked for help" in page and "I lost my phone" in page and "alice@example.org" in page
        assert "ask for me on the forum" in page
        key = re.search(r"name=key value='?([^'> ]+)", page).group(1)
        a.post("/app/admin/asked-dismiss", key=key, back="/app/admin/resets")
        assert "I lost my phone" not in a.get("/app/admin/resets")[1]

        # Settings → Sign-in: changed, confirmed again
        a.post("/app/recovery-contact", email="", note="", back="/app/settings/sign-in")
        assert s.web.forgot.contact("alice") == {}
        _, page = a.post("/app/recovery-contact", email="not an address", note="", back="/app/settings/sign-in")
        assert "look like an email" in page
    finally:
        s.web.stop()
