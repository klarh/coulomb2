"""Moving web accounts (coulomb_app.archive): a new name here, to another
server and from one, and to this version from an older one.

- A new name: the site keeps its files and every name it had still serves
  it (coulomb.host aliases); the identity's primary address becomes the
  new one. Same identity, same followers, old links work.
- To another server: the account's folder, as it is (archive.keyless), is
  downloaded and the account stops here (MOVED_AWAY): its devices go with
  the folder. Its old site stays, and keeps getting what it publishes from
  the new server, which is now its primary address (so followers find it).
- From another server: a folder this version keeps the same way is adopted
  (same identity, same password, a site here as its new home); one an older
  version made is opened with the old password and imported as a new
  account.
- From an older version on this server (a restored backup): at sign-in, the
  folder is opened the same way, put aside, and a new account takes its name.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from coulomb.codec import CodecError, decode, encode
from coulomb.durable import locked
from coulomb.ids import b32
from coulomb.serve import hosted_invite
from coulomb.vault import write_atomic

from . import archive
from .secrets import SecretsError, WebMaster, web_keys
from .webpage import _e, _unb32

if TYPE_CHECKING:
    from .hosted import Account, Session, Web

PENDING_S = 86400  # an uploaded account waits this long for its password


class Moves:
    def __init__(self, web: Web):
        self.web = web
        self.base = web.base

    # --- what's on disk ----------------------------------------------------------------------

    def stamp(self, name: str):
        write_atomic(self.base / name / archive.FORMAT_FILE, archive.ACCOUNT_FORMAT.encode())

    def current(self, name: str) -> bool:
        return archive.account_format(self.base / name) == archive.ACCOUNT_FORMAT

    def away(self, name: str) -> bool:
        return (self.base / name / archive.MOVED_AWAY).exists()

    def _renames(self) -> dict:
        f = self.base / "_renamed.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def now_called(self, name: str) -> str:
        """An account's folder name, from any name it has had."""
        renames, seen = self._renames(), set()
        while name in renames and name not in seen:
            seen.add(name)
            name = renames[name]
        return name

    def _end_sessions(self, name: str):
        web = self.web
        with web.lock:
            for t, s in list(web.sessions.items()):
                if s.name == name:
                    del web.sessions[t]
        for f in (self.base / "_sessions").glob("*.json"):
            try:
                if json.loads(f.read_text())["name"] == name:
                    f.unlink()
            except (OSError, ValueError, KeyError):
                pass

    def _unload(self, name: str):
        web = self.web
        self._end_sessions(name)
        with web.lock:
            acct = web.accounts.get(name)
            dev = web.devices.pop(name, None)
        if acct is not None:
            web._unload(acct)  # (and let go of it, for any worker to hold next)
        elif web.place is not None:
            web.place.release(name)
        if dev is not None:
            dev.close()

    # --- a new name here ---------------------------------------------------------------------

    def rename(self, acct: Account, sess: Session, form: dict):
        from .hosted import NAME

        web, host, old = self.web, self.web.host, sess.name
        new = form.get("name", "").strip().lower()
        if not NAME.match(new):
            raise ValueError("A name is 1-32 of a-z, 0-9 and -.")
        if new == old:
            raise ValueError("That's its name already.")
        with web.lock:
            if (self.base / new).exists() or new in web.accounts or \
                    (host.taken(new) and host.resolve(new) != host.resolve(old)):
                raise ValueError(f"{new} is taken.")
        url = host.rename(old, new)

        def relocate():
            p = acct.p
            if url in p.repo.authority.locations:
                p.set_primary_location(url)
            else:
                p.add_location(url, primary=True)
            p.flush()
            return acct.client.master_key()

        key = acct.run(relocate)
        self._unload(old)
        (self.base / old).rename(self.base / new)
        with locked(self.base / "_renamed.json"):  # (another worker may rename another at once)
            renames = {k: v for k, v in self._renames().items() if k != new}
            renames[old] = new
            write_atomic(self.base / "_renamed.json", json.dumps(renames).encode())
        web._load(new, lambda c: c.unlock_key(key))
        return web._start(new, key, flash=("ok", f"You're {new} now."))

    # --- to another server -------------------------------------------------------------------

    def move_away(self, acct: Account, sess: Session, form: dict):
        if acct.page_device or acct.trust != "full":
            raise ValueError("This account's keys are in your browser: it can't move from here.")
        name = sess.name
        acct.run(lambda: acct.p.flush())
        self._unload(name)
        data = archive.keyless(self.base / name, name, self._home(name))
        write_atomic(self.base / name / archive.MOVED_AWAY, json.dumps({"at": int(time.time() * 1000)}).encode())
        return self._download(name, data, {"Set-Cookie": self.web._cookie("", 0)})

    def _home(self, name: str):
        host = self.web.host
        return None if host is None else (lambda iid, path: host.own_file(name, iid, path))

    @staticmethod
    def _download(name: str, data: bytes, extra: dict | None = None):
        return 200, {"Content-Type": "application/octet-stream", "X-Content-Type-Options": "nosniff",
                     "Cache-Control": "no-store", **(extra or {}),
                     "Content-Disposition": f"attachment; filename={name}.account"}, data

    def moved_page(self, name: str, form: dict):
        """Signing in to an account that moved away: it's said; its file again, if asked."""
        if form.get("again"):
            return self._download(name, archive.keyless(self.base / name, name, self._home(name)))
        return self.web._page(None, "Coulomb", (
            "<p>This account moved to another server.</p>"
            "<form method=post action=/app/login data-kdf=login>"
            f"<input type=hidden name=name value='{_e(name)}'><input type=hidden name=again value=1>"
            "<label>Password <input name=password type=password autocomplete=current-password required></label>"
            "<button>Download its file again</button></form>"))

    # --- from another server -----------------------------------------------------------------

    def _pending(self, token: str) -> Path:
        return self.base / "_moving" / (hashlib.sha256(token.encode()).hexdigest()[:40] + ".cbor")

    def move_in(self, form: dict, files: list):
        """Step 1: the file, the name, the invite; then its old password."""
        from .hosted import NAME

        web = self.web
        name, code = form.get("name", "").strip().lower(), form.get("code", "").strip()
        data = next((d for n, _f, d in files if n == "account"), None)

        def again(msg):
            return web._page(None, "Coulomb", web._welcome(error=msg, signup=form))

        if not data:
            return again("Choose the account's file.")
        if not NAME.match(name):
            return again("A site name is 1-32 of a-z, 0-9 and -.")
        if (self.base / name).exists() or web.host.taken(name):
            return again(f"{name} is taken.")
        if code and web.host.pending(_unb32(code)) is None:
            return again("This invite has been used or has expired.")
        if not code and not web.host.open_signup:
            return again("This server needs an invite to sign up: ask whoever runs it.")
        try:
            content = archive.unseal(data, "")
            if "account" not in content:
                raise archive.ArchiveError("this file isn't a whole account: sign up, then import it in Settings")
            kdf = archive.account_kdf(content)
        except archive.ArchiveError as e:
            return again(str(e)[:1].upper() + str(e)[1:] + ".")
        token = secrets.token_urlsafe(24)
        p = self._pending(token)
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        now = time.time()
        for f in p.parent.glob("*.cbor"):  # (ones never finished)
            if now - f.stat().st_mtime > PENDING_S:
                f.unlink(missing_ok=True)
        write_atomic(p, encode({"name": name, "code": code, "data": data}), mode=0o600)
        return web._page(None, "Coulomb", self._password_form(token, name, kdf))

    @staticmethod
    def _password_form(token: str, name: str, kdf: dict, error: str = "") -> str:
        return ((f"<p class=err>{_e(error)}</p>" if error else "")
                + f"<form method=post action=/app/move-in/open data-kdf=open data-kdf-current='{_e(json.dumps(kdf))}'>"
                f"<h2>Moving here as {_e(name)}</h2><input type=hidden name=token value='{_e(token)}'>"
                "<label>The account's password <input name=old type=password autocomplete=current-password "
                "required></label><button>Move here</button></form>")

    def move_in_open(self, form: dict):
        """Step 2: the old password; the account is adopted, or opened and imported."""
        web = self.web
        token = form.get("token", "")
        p = self._pending(token)
        try:
            rec = decode(p.read_bytes())
        except (OSError, CodecError):
            return web._page(None, "Coulomb", web._welcome(error="That took too long: start again."))
        content = archive.unseal(rec["data"], "")
        kdf = archive.account_kdf(content)
        name = rec["name"]
        server = bytes.fromhex(form["old_key"]) if form.get("old_key") else web_keys(form.get("old", ""), kdf)[0]
        try:
            raw = _unb32(rec["code"]) if rec["code"] else web.host.invite(name)
            if rec["code"] and web.host.pending(raw) is None:
                raise ValueError("This invite has been used or has expired.")
            with tempfile.TemporaryDirectory(dir=p.parent) as tmp:
                folder = Path(tmp) / "account"
                fmt = archive.unpack(content, folder)
                try:
                    master = WebMaster.load(folder, server)
                except SecretsError:
                    return web._page(None, "Coulomb", self._password_form(token, name, kdf, "That isn't its password."))
                if fmt == archive.ACCOUNT_FORMAT:
                    key, recovery, note = self._adopt(name, folder, master, raw), None, "Moved here."
                else:
                    got = archive.open_dir(folder, fmt, server, web.archive_opener, content.get("by"))
                    key, recovery, note = self._replace(name, got, kdf, server, raw)
        except (ValueError, archive.ArchiveError) as e:
            return web._page(None, "Coulomb", self._password_form(token, name, kdf, str(e)))
        p.unlink(missing_ok=True)
        return web._start(name, key, recovery, flash=("ok", note))

    def _adopt(self, name: str, folder: Path, master: bytes, raw: bytes) -> bytes:
        """The same account, here: its folder, a site here as its home and primary address."""
        web = self.web
        with web.lock:
            if (self.base / name).exists() or name in web.accounts:
                raise ValueError(f"{name} is taken.")
            folder.rename(self.base / name)
        self.stamp(name)
        try:
            acct = web._load(name, lambda c: c.unlock_key(master))
            acct.run(lambda: self._settle(acct, name, raw))
        except BaseException:
            self._unload(name)
            shutil.rmtree(self.base / name, ignore_errors=True)
            raise
        return master

    def _settle(self, acct: Account, name: str, raw: bytes):
        """(On its thread.) This server's site the home and primary address,
        its services the identity's; the old site keeps getting updates."""
        web, p = self.web, acct.p
        inv = hosted_invite(web.roles, web.public, raw, name)
        old = list(p.destinations())
        p.add_destination({"kind": "host", "url": inv["url"], "key": b32(inv["key"]), "name": name,
                           "invite": b32(inv["code"]), "home": True, "required": True, "sites": inv["sites"]})
        for d in old:  # (the old server may go away: publishing there is best effort)
            p.update_destination(d["id"], {"required": False})
        p.target(p._home()).claim()
        url = web.host.site_url(name)
        if url in p.repo.authority.locations:
            p.set_primary_location(url)
        else:
            p.add_location(url, primary=True)
        roles = inv["roles"]
        svcs = [{"kind": k, "url": roles[k], "key": inv["key"]} for k in ("inbox", "prekeys", "sequencer")
                if k in roles]
        if svcs:
            p.repo.set_services(svcs)
        if "push" in roles:
            p.repo.dm.set_push({"url": roles["push"], "key": inv["key"]})
        p.flush()

    def _replace(self, name: str, content: dict, kdf: dict, server: bytes, raw: bytes):
        """A new account called `name` (the same password), holding what `content` had."""
        web, got = self.web, {}
        display = (content.get("profile") or {}).get("name") or name
        key, recovery = web._create_account(name, display, kdf, server, raw,
                                            then=lambda acct: got.update(acct.p.import_content(content)))
        for other in list(web.accounts.values()):  # (those here who were waiting for this one)
            if other.name != name and other.client is not None:
                other.pool.submit(lambda o=other: o.p.relink_archive())
        return key, recovery, web._imported_note(got)

    # --- from an older version, here ---------------------------------------------------------

    def upgrade(self, name: str, form: dict):
        """Signing in to a folder an older version left (its password checked):
        it's opened, put aside, and a new account takes its name."""
        web, base = self.web, self.base / name
        kdf = WebMaster.kdf(base)
        server = bytes.fromhex(form["key"]) if form.get("key") else web_keys(form.get("password", ""), kdf)[0]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                shutil.copytree(base, Path(tmp) / "account")
                archive.fill_from_home(Path(tmp) / "account", self._home(name))  # (it reads the folder alone)
                content = archive.open_dir(Path(tmp) / "account", archive.account_format(base), server,
                                           web.archive_opener)
        except archive.ArchiveError as e:
            return web._page(None, "Coulomb", web._welcome(error=f"Couldn't open this account: {e}"))
        aside = self.base / "_old" / f"{name}-{int(time.time())}"
        aside.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with web.lock:
            base.rename(aside)
        web.host.drop(name)  # (the new site takes its address)
        try:
            key, recovery, note = self._replace(name, content, kdf, server, web.host.invite(name))
        except BaseException:
            shutil.rmtree(base, ignore_errors=True)
            aside.rename(base)
            raise
        return web._start(name, key, recovery, flash=("ok", note))
