"""The server can stand in for me (design C.P.8): a sign-up choice, for those who'd rather
the server could get them back in than keep a recovery key safe.

The account's recovery policy is any one of two keys: the person's, and one this server
keeps. The server also keeps a copy of the key the password unlocks. Both are in the
account's folder, `FILE`, sealed to a key derived from the server's own (service.key): so
whoever has this server's disk and its key can open the account. That's the choice.

A reset is started by an owner or admin (Moderation → Resets), in the moderation log. It takes
effect `Web.standin_wait` later; until then every page of the account says so and offers to
cancel it. Then its link sets a new password, and the server's key makes a proper recovery
(new keys: readers check it as any other, C.P), showing the person their new recovery key.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from typing import TYPE_CHECKING

from coulomb.codec import decode, encode
from coulomb.vault import Vault, VaultError, write_atomic

if TYPE_CHECKING:
    from .hosted import Account, Web

FILE, RESET = "standin.cv", "standin.reset"
AAD = b"coulomb-web/standin"


class StandIn:
    def __init__(self, web: Web):
        self.web = web

    def _vault(self) -> Vault:
        return Vault(hmac.new(self.web.host.key.seed, AAD, hashlib.sha256).digest())

    def on(self, name: str) -> bool:
        return (self.web.base / name / FILE).exists()

    def read(self, name: str) -> dict | None:
        try:
            got = decode(self._vault().unseal((self.web.base / name / FILE).read_bytes(), AAD + name.encode()))
        except (OSError, VaultError, ValueError):
            return None
        return got if isinstance(got, dict) else None

    def write(self, name: str, **kw):
        got = {**(self.read(name) or {}), **kw}
        write_atomic(self.web.base / name / FILE, self._vault().seal(encode(got), AAD + name.encode()), mode=0o600)

    def drop(self, name: str):
        for f in (FILE, RESET):
            (self.web.base / name / f).unlink(missing_ok=True)

    def kept(self, name: str, keys: list[str]) -> list[str]:
        """New recovery keys (hex), from a recovery: with the server standing in, it keeps the
        second; the person's to show."""
        if self.on(name) and len(keys) >= 2:
            self.write(name, recovery=bytes.fromhex(keys[1]))
            return keys[:1]
        return keys

    # --- the account's choices --------------------------------------------------------------

    def turn_on(self, acct: Account, recovery_key: str) -> list[str]:
        """With the person's recovery key: a recovery whose next policy is theirs or the server's."""
        keys = acct.p.reshape_recovery(recovery_key, 2)["recovery"]
        self.write(acct.name, master=acct.client.master_key(), recovery=bytes.fromhex(keys[1]))
        return keys[:1]

    def turn_off(self, acct: Account) -> list[str]:
        """With the server's key: a recovery whose next policy is a new key of theirs alone; the
        server keeps nothing."""
        got = self.read(acct.name)
        if not got or not got.get("recovery"):
            raise ValueError("This server isn't standing in for you.")
        keys = acct.p.reshape_recovery(got["recovery"].hex(), 1)["recovery"]
        self.drop(acct.name)
        return keys

    # --- resets -------------------------------------------------------------------------------

    def pending(self, name: str) -> dict | None:
        try:
            got = json.loads((self.web.base / name / RESET).read_text())
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) else None

    def resets(self) -> list[tuple[str, dict]]:
        out = []
        for f in self.web.base.glob("*/" + RESET):
            got = self.pending(f.parent.name)
            if got is not None:
                out.append((f.parent.name, got))
        return sorted(out, key=lambda x: x[1].get("due", 0))

    def start(self, name: str, by: bytes | None, reason: str, wait: float | None = None) -> str:
        """(An owner or admin; or an email link: coulomb_app.forgot.) The reset's link (shown
        once: only its hash is kept), taking effect `wait` seconds on (default the server's)."""
        if not self.on(name):
            raise ValueError(f"The server isn't standing in for {name}.")
        code = secrets.token_urlsafe(18)
        now = time.time()
        write_atomic(self.web.base / name / RESET, json.dumps(
            {"hash": hashlib.sha256(code.encode()).hexdigest(), "at": now, "due": now + (self.web.standin_wait if wait is None else wait),
             "by": by.hex() if by else None}).encode(), mode=0o600)
        self._log(by, "standin-reset", name, reason)
        return f"{self.web.public}app/reset/{name}.{code}"

    def cancel(self, name: str, by: bytes | None = None, reason: str = ""):
        if self.pending(name) is None:
            return
        (self.web.base / name / RESET).unlink(missing_ok=True)
        self._log(by, "standin-cancel", name, reason or ("by the account" if by is None else ""))

    def _log(self, by, what: str, name: str, reason: str):
        mod = self.web.host.mod
        if mod is not None:
            mod._log(by, what, {"kind": "site", "name": name}, reason)

    def _check(self, link: str) -> tuple[str, dict] | None:
        name, _, code = link.partition(".")
        got = self.pending(name) if name and code and (self.web.base / name).is_dir() else None
        if got is None or not hmac.compare_digest(got.get("hash", ""), hashlib.sha256(code.encode()).hexdigest()):
            return None
        return name, got

    def page(self, link: str, error: str = "") -> str:
        from .hosted import WEB_KDF
        from .webpage import _e, day_of

        found = self._check(link)
        if found is None:
            return "<p class=err>This reset link has been used, cancelled, or isn't right.</p>"
        name, got = found
        if time.time() < got["due"]:
            return f"<p>This reset of {_e(name)} takes effect on {day_of(int(got['due'] * 1000))}.</p>"
        return (f"<form class=card method=post action=/app/reset data-kdf=signup "
                f"data-kdf-params='{_e(json.dumps(WEB_KDF))}'><h2>A new password for {_e(name)}</h2>"
                + (f"<p class=err>{_e(error)}</p>" if error else "")
                + f"<input type=hidden name=link value='{_e(link)}'>"
                f"<input type=text name=name value='{_e(name)}' autocomplete=username hidden>"
                "<label>New password <input name=password type=password minlength=8 autocomplete=new-password "
                "required></label><button>Set it</button></form>")

    def finish(self, form: dict):
        """The reset's link, its time come: a new password, and a recovery with the server's key."""
        web, link = self.web, form.get("link", "")
        found = self._check(link)
        if found is None or time.time() < found[1]["due"]:
            return web._page(None, "Reset", self.page(link))
        name = found[0]
        kept = self.read(name)
        if not kept or not kept.get("master") or not kept.get("recovery"):
            return web._page(None, "Reset", "<p class=err>This server can't reset that account.</p>")
        try:
            kdf, server = web._new_wrapping(form, "key", form.get("password", ""))
        except ValueError as e:
            return web._page(None, "Reset", self.page(link, str(e)))
        from .secrets import WebMaster

        key = kept["master"]
        (web.base / name / RESET).unlink(missing_ok=True)
        WebMaster.write(web.base / name, key, kdf, server)
        web._end_sessions(name)
        web._load(name, lambda c: c.unlock_key(key))
        acct = web.accounts[name]
        keys = acct.run(lambda: acct.p.reshape_recovery(kept["recovery"].hex(), 2)["recovery"])
        acct.publish_soon(0) if web.publish_delay is not None else acct.run(acct.p.flush)
        self._log(None, "standin-done", name, "")
        return web._start(name, key, self.kept(name, keys), flash=("ok", "Your password and recovery key are new."))
