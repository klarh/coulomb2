"""A forgotten password, on the web front end (/app/forgot), with nothing to configure but
what the operator chooses:

- **A device still signed in approves it.** The request shows on every page of the account,
  with Approve and Deny. Approved, the browser that asked (holding the request's one-time
  token) chooses a new password: the account's key is handed over sealed, for a few minutes, and
  gone once used. Any account.
- **A passkey** (coulomb_app.passkeys) signs in, and the password can be chosen again there.
- **An email link**, for an account the server stands in for, with a confirmed address, and
  only if the operator gave a mail relay (coulomb_app.mail): a reset (coulomb_app.standin) that
  waits `email_wait` (with a notice on the account's pages, cancellable), its link mailed.
- **A message to the admins**, kept with the account's own recovery note and address (if it
  gave them): Moderation → Resets lists the requests.

An account's recovery contact (an address, and a note to the admins: "find me on …") is
optional, from sign-up or Settings → Sign-in, sealed to the server's key (it's read when the
person can't sign in).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import TYPE_CHECKING

from coulomb.codec import decode, encode
from coulomb.vault import VaultError, write_atomic

if TYPE_CHECKING:
    from .hosted import Account, Session, Web

CONTACT, REQUEST = "recovery-contact.cv", "forgot.json"
AAD = b"coulomb-web/recovery-contact"
REQUEST_S = 15 * 60  # (a request for approval lasts this long)
EMAIL_WAIT_S = 24 * 3600  # (an email reset takes effect this long after it's asked for)
EMAIL_EVERY_S = 15 * 60  # (one email an account this often)
CONFIRM_S = 2 * 86400
NS = "forgot"
EMAIL = re.compile(r"[^@\s<>\"']{1,64}@[^@\s<>\"']{1,190}\.[^@\s<>\"']{2,}")
NOTE_MAX = 500


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Forgot:
    def __init__(self, web: Web, mailer=None, email_wait_s: float = EMAIL_WAIT_S):
        self.web, self.mailer, self.email_wait = web, mailer, email_wait_s

    # --- the recovery contact -------------------------------------------------------------

    def contact(self, name: str) -> dict:
        """{"email", "confirmed", "note"} (empty: none given)."""
        try:
            got = decode(self.web.stand._vault().unseal((self.web.base / name / CONTACT).read_bytes(),
                                                         AAD + name.encode()))
        except (OSError, VaultError, ValueError):
            return {}
        return got if isinstance(got, dict) else {}

    def _write_contact(self, name: str, got: dict):
        path = self.web.base / name / CONTACT
        if not got.get("email") and not got.get("note"):
            path.unlink(missing_ok=True)
            return
        write_atomic(path, self.web.stand._vault().seal(encode(got), AAD + name.encode()), mode=0o600)

    def set_contact(self, name: str, email: str, note: str) -> str:
        """Save the address and note; a new address is confirmed by a link (if mail is sent here)."""
        email, note = email.strip(), note.strip()[:NOTE_MAX]
        if email and (len(email) > 254 or not EMAIL.fullmatch(email)):
            raise ValueError("That doesn't look like an email address.")
        cur = self.contact(name)
        same = email == cur.get("email")
        self._write_contact(name, {"email": email, "confirmed": bool(same and cur.get("confirmed")), "note": note})
        if email and not same and self.mailer is not None:
            token = secrets.token_urlsafe(18)
            self.web.host.kv.put(NS, "confirm/" + _h(token), json.dumps({"name": name, "email": email}).encode(),
                                 int(CONFIRM_S * 1000))
            self.mailer.send(email, "Confirm your recovery address",
                             f"To use this address to get back into {name} on {self.web.public}, open:\n\n"
                             f"{self.web.public}app/confirm-email/{token}\n\nIf you didn't ask for this, ignore it.")
            return "Saved. Open the link we sent to confirm the address."
        return "Saved."

    def confirm(self, token: str) -> str:
        raw = self.web.host.kv.get(NS, "confirm/" + _h(token))
        if raw is None:
            return "<p class=err>This link has been used or has expired.</p>"
        self.web.host.kv.delete(NS, "confirm/" + _h(token))
        got = json.loads(raw)
        cur = self.contact(got["name"])
        if cur.get("email") != got["email"]:
            return "<p class=err>That address has been changed since.</p>"
        self._write_contact(got["name"], {**cur, "confirmed": True})
        return "<p class='flash ok'>Confirmed.</p><p><a href=/app/>Go on</a></p>"

    def contact_form(self, sess: Session, back: str) -> str:
        from .webpage import _e, csrf

        cur = self.contact(sess.name)
        state = "" if not cur.get("email") else " (confirmed)" if cur.get("confirmed") else \
            " (not confirmed)" if self.mailer is not None else ""
        return ("<h2>If you're locked out</h2>"
                f"<form method=post action=/app/recovery-contact>{csrf(sess)}"
                f"<input type=hidden name=back value='{_e(back)}'>"
                f"<label>Email{state} <input type=email name=email value='{_e(cur.get('email', ''))}' "
                "autocomplete=email maxlength=254></label>"
                f"<label>Note to the admins <textarea name=note maxlength={NOTE_MAX} "
                "placeholder='How else to reach you, or how they can tell it’s you'>"
                f"{_e(cur.get('note', ''))}</textarea></label><button>Save</button></form>")

    # --- asking ---------------------------------------------------------------------------

    def page(self, error: str = "", done: str = "") -> str:
        from .webpage import _e

        return ("<div class=welcome><form class=card method=post action=/app/forgot><h2>Forgot your password?</h2>"
                + (f"<p class=err>{_e(error)}</p>" if error else "")
                + "<label>Site name <input name=name autocomplete=username autocapitalize=none required></label>"
                "<label>Message to the admins <textarea name=message maxlength=1000 "
                "placeholder='Optional'></textarea></label><button>Ask</button></form>"
                "<div class=card><button type=button data-passkey=login>Sign in with a passkey</button></div>"
                "</div>")

    def ask(self, form: dict, peer: str | None):
        """The form: a request for approval (shown to the account's devices), an email link where
        that's set up, and the message for the admins. The answer is the same whichever apply."""
        web = self.web
        name = web.moves.now_called(form.get("name", "").strip().lower())
        message = form.get("message", "").strip()[:1000]
        if not web._visitor_rate(peer or "-", "lookups").take():
            return web._page(None, "Forgot", self.page("Too many tries: wait a minute."))
        if not re.fullmatch(r"[a-z0-9-]{1,32}", name) or not (web.base / name).is_dir():
            return web._page(None, "Forgot", self.page("No such account."))
        token, code = secrets.token_urlsafe(18), f"{secrets.randbelow(10**6):06d}"
        write_atomic(web.base / name / REQUEST, json.dumps(
            {"hash": _h(token), "code": code, "at": time.time(), "state": "waiting", "tries": 0}).encode(),
            mode=0o600)
        contact = self.contact(name)
        if self.mailer is not None and contact.get("confirmed") and contact.get("email") and web.stand.on(name) \
                and web.host.kv.add(NS, "mailed/" + name, b"", int(EMAIL_EVERY_S * 1000)) \
                and web.stand.pending(name) is None:
            link = web.stand.start(name, None, "asked for by email", wait=self.email_wait)
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() + self.email_wait))
            self.mailer.send(contact["email"], f"Resetting your password on {web.public}",
                             f"Someone asked to reset the password of {name}. From {when}, this link sets a new "
                             f"one, and a new recovery key:\n\n{link}\n\nIf it wasn't you, sign in and cancel it: "
                             "every page of your account says how.")
        if message:
            web.host.kv.put(NS, f"asked/{int(time.time() * 1000):015d}-{name}",
                            json.dumps({"name": name, "at": time.time(), "message": message}).encode(),
                            30 * 86400 * 1000)
        return 303, {"Location": f"/app/forgot/{name}.{token}"}, b""

    def waiting(self, link: str):
        """The page of the browser that asked: waiting for approval, then a new password."""
        from .hosted import WEB_KDF
        from .webpage import _e

        found = self._request(link)
        if found is None:
            return self.web._page(None, "Forgot", "<p class=err>This request has expired, or been used.</p>"
                                  + self.page())
        name, req = found
        if req["state"] == "denied":
            return self.web._page(None, "Forgot", "<p class=err>It wasn't approved.</p>")
        if req["state"] != "approved":
            return self.web._page(None, "Forgot", (
                f"<div class=card><h2>Waiting</h2><p>On a device where you're still signed in to {_e(name)}, "
                f"approve it with this code:</p><pre class=key>{req['code']}</pre><p class=muted>If there's an "
                "email address for it, a link is on its way. The admins have your message, if you left one.</p>"
                "</div>"), refresh=5)
        return self.web._page(None, "Forgot", (
            f"<form class=card method=post action=/app/forgot/set data-kdf=signup "
            f"data-kdf-params='{_e(json.dumps(WEB_KDF))}'><h2>A new password for {_e(name)}</h2>"
            f"<input type=hidden name=link value='{_e(link)}'>"
            f"<input type=text name=name value='{_e(name)}' autocomplete=username hidden>"
            "<label>New password <input name=password type=password minlength=8 autocomplete=new-password "
            "required></label><button>Set it</button></form>"))

    def _request(self, link: str) -> tuple[str, dict] | None:
        name, _, token = link.partition(".")
        if not re.fullmatch(r"[a-z0-9-]{1,32}", name) or not token:
            return None
        try:
            req = json.loads((self.web.base / name / REQUEST).read_text())
        except (OSError, ValueError):
            return None
        if not hmac.compare_digest(req.get("hash", ""), _h(token)) or time.time() - req["at"] > REQUEST_S:
            return None
        return name, req

    def pending(self, name: str) -> dict | None:
        """The account's request waiting for approval (shown on its pages)."""
        try:
            req = json.loads((self.web.base / name / REQUEST).read_text())
        except (OSError, ValueError):
            return None
        return req if req.get("state") == "waiting" and time.time() - req["at"] <= REQUEST_S else None

    def answer(self, acct: Account, approve: bool, code: str = "") -> str:
        """Approve (with the code the asking browser shows: never blindly) or deny."""
        path = self.web.base / acct.name / REQUEST
        req = self.pending(acct.name)
        if req is None:
            return "Nothing to approve."
        if approve and not hmac.compare_digest(code.strip().encode(), req["code"].encode()):
            req["tries"] = req.get("tries", 0) + 1
            if req["tries"] >= 5:  # (guessing: the request's over)
                req["state"] = "denied"
            write_atomic(path, json.dumps(req).encode(), mode=0o600)
            raise ValueError("That isn't the code the asking device shows.")
        if approve:
            sealed = self.web.stand._vault().seal(acct.client.master_key(), AAD + b"/request/" + req["hash"].encode())
            req.update(state="approved", sealed=base64.b64encode(sealed).decode())
        else:
            req.update(state="denied")
        write_atomic(path, json.dumps(req).encode(), mode=0o600)
        return "Approved: choose the new password on the device that asked." if approve else "Denied."

    def set(self, form: dict):
        web, link = self.web, form.get("link", "")
        found = self._request(link)
        if found is None or found[1].get("state") != "approved":
            return self.waiting(link)
        name, req = found
        try:
            kdf, server = web._new_wrapping(form, "key", form.get("password", ""))
            key = web.stand._vault().unseal(base64.b64decode(req["sealed"]), AAD + b"/request/" + req["hash"].encode())
        except (ValueError, VaultError) as e:
            return web._page(None, "Forgot", f"<p class=err>{e}</p>")
        from .secrets import WebMaster

        (web.base / name / REQUEST).unlink(missing_ok=True)  # (once)
        WebMaster.write(web.base / name, key, kdf, server)
        web._end_sessions(name)
        web._load(name, lambda c: c.unlock_key(key))
        return web._start(name, key, flash=("ok", "Password changed."))

    # --- for the admins -----------------------------------------------------------------------

    def asked(self) -> list[tuple[str, dict]]:
        out = []
        for k, raw in self.web.host.kv.scan(NS, "asked/"):
            try:
                out.append((k, json.loads(raw)))
            except ValueError:
                continue
        return sorted(out, key=lambda x: -x[1].get("at", 0))

    def dismiss(self, key: str):
        if key.startswith("asked/"):
            self.web.host.kv.delete(NS, key)
