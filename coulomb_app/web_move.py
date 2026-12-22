"""Moving web accounts (coulomb_app.archive): a new name here, to another
server and from one, and to this version from an older one.

- A new name: the site keeps its files and every name it had still serves
  it (coulomb.host aliases); the identity's primary address becomes the
  new one. Same identity, same followers, old links work.
- To another server: the account's folder, as it is (archive.keyless), is
  downloaded and the account stops here (MOVED_AWAY): its devices go with
  the folder. Its old site stays, and keeps getting what it publishes from
  the new server, which is now its primary address (so followers find it).
  What the site has that the folder doesn't keep (`Store.leave_at_home`:
  images, packs, pages) isn't in the file: the new server reads it from the
  site. For a new server that can't, the site's files come in parts too,
  as does a file over archive.PART_MAX.
- From another server: a folder this version keeps the same way is adopted
  (same identity, same password, a site here as its new home); one an older
  version made is opened with the old password and imported as a new
  account. An adopted account's site files are copied here from its old
  site in the background (MOVING_IN), checked against their names, and read
  from there until they are; what can't be is tried again hourly, or comes
  from the parts, uploaded in Settings -> Archive.
- From an older version on this server (a restored backup): at sign-in, the
  folder is opened the same way, put aside, and a new account takes its name.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from coulomb.durable import locked
from coulomb.ids import b32
from coulomb.serve import hosted_invite
from coulomb.vault import write_atomic

from . import archive
from .secrets import SecretsError, WebMaster, web_keys
from .webpage import _e, _unb32

if TYPE_CHECKING:
    from .hosted import Account, Session, Web

PENDING_S = 86400  # an uploaded account waits this long for its password (or its other parts)
TOKEN_S = 3600  # a moved account's downloads stay open this long after its password
RETRY_S = 3600  # site files that couldn't be copied are tried again this often
STEP_S = 10.0  # one step of copying an account's site files takes about this long at most
DOWN_S = 60.0  # an old site that didn't answer isn't asked again for this long


class Moves:
    def __init__(self, web: Web):
        self.web = web
        self.base = web.base
        self._down: dict[str, float] = {}  # (old sites that didn't answer: until when they're left alone)
        self._copier = None
        self._started: dict = {}  # (account name: the thread making its site's parts)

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
            self.web.claim_handle(p, new, first=True, drop=old)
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
        if self.moving(name) is not None:
            raise ValueError("Its site's files are still being copied here: it can move once they are.")
        acct.run(lambda: acct.p.flush())
        self._unload(name)
        aid = os.urandom(16)
        data = self._account_file(name, aid)
        write_atomic(self.base / name / archive.MOVED_AWAY,
                     json.dumps({"at": int(time.time() * 1000), "id": aid.hex()}).encode())
        deep = form.get("depth") == "deep"  # (its site's files too, in parts: for when this server's gone)
        if deep:
            self._make_home_parts(name)
        if archive.account_parts(data) == 1 and not (deep and self._homes(name)):
            return self._download(f"{name}.account", data, {"Set-Cookie": self.web._cookie("", 0)})
        code, headers, body = self._moved(name, self._token(name))
        return code, {**headers, "Set-Cookie": self.web._cookie("", 0)}, body

    def _home(self, name: str):
        host = self.web.host
        return None if host is None else (lambda iid, path: host.own_file(name, iid, path))

    def _homes(self, name: str) -> dict[bytes, str]:
        """{iid: its site's address} of the account's repositories with a site here."""
        host, out = self.web.host, {}
        if host is None:
            return out
        for iid in archive.repositories(self.base / name).values():
            site = host.site_name(iid)
            if site is not None and host.resolve(site) == host.resolve(name):
                out[iid] = host.site_url(site)
        return out

    def _account_file(self, name: str, aid: bytes | None = None):
        """The moved account's file: made once (its site's files left there), then the same."""
        f = self.base / name / archive.OUT / "account"
        if not f.exists():
            if aid is None:  # (one that moved before its file was kept: named now)
                aid = self._aid(name)
            data = archive.keyless(self.base / name, name, self._home(name), self._homes(name), aid)
            f.parent.mkdir(exist_ok=True, mode=0o700)
            write_atomic(f, bytes(data))
        return self._read(f)

    def _away(self, name: str) -> dict:
        try:
            return json.loads((self.base / name / archive.MOVED_AWAY).read_text() or "{}")
        except (OSError, ValueError):
            return {}

    def _aid(self, name: str) -> bytes:
        """(The id its file has.)"""
        rec = self._away(name)
        if "id" not in rec:
            rec["id"] = os.urandom(16).hex()
            write_atomic(self.base / name / archive.MOVED_AWAY, json.dumps(rec).encode())
        return bytes.fromhex(rec["id"])

    @staticmethod
    def _download(filename: str, data: bytes, extra: dict | None = None):
        return 200, {"Content-Type": "application/octet-stream", "X-Content-Type-Options": "nosniff",
                     "Cache-Control": "no-store", **(extra or {}),
                     "Content-Disposition": f"attachment; filename={filename}"}, data

    def _token(self, name: str) -> str:
        """Downloads of a moved account's file and parts, for a while, without its password again."""
        t = secrets.token_urlsafe(24)
        f = self.base / name / archive.OUT / "token.json"
        f.parent.mkdir(exist_ok=True, mode=0o700)
        write_atomic(f, json.dumps({"h": hashlib.sha256(t.encode()).hexdigest(),
                                    "until": time.time() + TOKEN_S}).encode(), mode=0o600)
        return t

    def _token_ok(self, name: str, t: str) -> bool:
        try:
            rec = json.loads((self.base / name / archive.OUT / "token.json").read_text())
        except (OSError, ValueError):
            return False
        return rec["until"] > time.time() and secrets.compare_digest(rec["h"], hashlib.sha256(t.encode()).hexdigest())

    def moved_page(self, name: str, form: dict):
        """Signing in to an account that moved away: it's said, with its file and parts."""
        if form.get("again"):
            return self._download(f"{name}.account", self._account_file(name))
        return self._moved(name, self._token(name))

    def _moved(self, name: str, t: str, error: str = ""):
        data = self._account_file(name)
        n = archive.account_parts(data)
        made = self._made(name)

        def buttons(what: str, count: int) -> str:
            return "".join(f"<button name=get value={what}-{k}>{k}</button>" for k in range(1, count + 1))

        form = (f"<form method=post action=/app/moved><input type=hidden name=name value='{_e(name)}'>"
                f"<input type=hidden name=t value='{_e(t)}'>")
        home = self.base / name / archive.OUT / "home"
        if made is not None:
            site = f"<p>{buttons('home', made)}</p>"
        elif self._making(name):
            so_far = len(list(home.with_name("home.new").glob("*"))) if home.with_name("home.new").is_dir() else 0
            site = (f"<p>Making them: {so_far} so far.</p>"
                    "<button name=get value=status>Check again</button>")
        else:
            err = home.with_name("home.err")
            site = ((f"<p class=err>{_e(err.read_text())}</p>" if err.exists() else "")
                    + "<button name=get value=make>Make them</button>")
        return self.web._page(None, "Coulomb", (
            (f"<p class=err>{_e(error)}</p>" if error else "")
            + "<p>This account moved to another server.</p>"
            + form + ("<button name=get value=account>Download its file</button>" if n == 1
                      else f"<p>Its file, in {n} parts: {buttons('account', n)}</p>") + "</form>"
            + ("<h2>Its site's files</h2><p class=muted>For a new server that can't read them from this "
               "one.</p>" + form + site + "</form>" if self._homes(name) else "")))

    def _make_home_parts(self, name: str):
        """Its site's files in parts, if it has any there (once): in the background (on a
        server that has one), while it's said how far that's got."""
        import threading

        if not self._homes(name) or self._made(name) is not None or self._making(name):
            return
        if not getattr(self.web, "background", True):
            self._make_now(name)
            return
        t = threading.Thread(target=self._make_now, args=(name,), name="web-move-parts", daemon=True)
        t.start()
        self._started[name] = t

    def _make_now(self, name: str):
        home = self.base / name / archive.OUT / "home"
        err = home.with_name("home.err")
        with locked(home):
            if self._made(name) is not None:
                return
            err.unlink(missing_ok=True)
            try:
                archive.home_parts(self.base / name, self._home(name), self._aid(name), home)
            except Exception as e:  # noqa: BLE001 -- said on its page; Make them tries again
                write_atomic(err, f"Couldn't make them: {e}".encode())

    def _making(self, name: str) -> bool:
        """Whether its site's parts are being made (by this process, or another one)."""
        import fcntl

        t = self._started.get(name)
        if t is not None and t.is_alive():
            return True
        lock = self.base / name / archive.OUT / "home.lock"
        if not lock.exists():
            return False
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        finally:
            os.close(fd)  # (and the lock, if this took it)
        return False

    def _made(self, name: str) -> int | None:
        """How many parts its site's files were made in (None: not made)."""
        home = self.base / name / archive.OUT / "home"
        return len(list(home.iterdir())) if home.is_dir() else None

    def moved_get(self, form: dict):
        """A moved account's file, or a part of it or of its site's files (or those made)."""
        name = self.now_called(form.get("name", ""))
        if not (name and (self.base / name).is_dir() and self.away(name) and self._token_ok(name, form.get("t", ""))):
            return self.web._page(None, "Coulomb", self.web._welcome(error="That took too long: sign in again."))
        t, what = form["t"], form.get("get", "")
        kind, _, k = what.partition("-")
        try:
            if what == "account":
                return self._download(f"{name}.account", self._account_file(name))
            if kind == "account" and k.isdigit():
                data = self._account_file(name)
                return self._download(f"{name}-{k}of{archive.account_parts(data)}.part",
                                      archive.account_part(data, self._aid(name), int(k)))
            home = self.base / name / archive.OUT / "home"
            if what == "make":
                self._make_home_parts(name)
                return self._moved(name, t)
            n = self._made(name)
            if kind == "home" and k.isdigit() and n and 1 <= int(k) <= n:
                return self._download(f"{name}-files-{int(k)}of{n}.part", (home / str(int(k))).read_bytes())
        except archive.ArchiveError as e:
            return self._moved(name, t, str(e))
        return self._moved(name, t)

    # --- from another server -----------------------------------------------------------------

    def _pending(self, token: str) -> Path:
        """(An account on its way here: its folder of what came, "rec.json" and "account".)"""
        return self.base / "_moving" / hashlib.sha256(token.encode()).hexdigest()[:40]

    def move_in(self, form: dict, files: list):
        """Step 1: the file (or its parts, a few at a time), the name, the invite; then its
        old password."""
        from .hosted import NAME

        web = self.web
        token = form.get("token", "")
        uploads = [d for n, _f, d in files if n == "account" and d]
        if token:
            p = self._pending(token)
            try:
                rec = json.loads((p / "rec.json").read_text())
            except (OSError, ValueError):
                return web._page(None, "Coulomb", web._welcome(error="That took too long: start again."))
            name, code = rec["name"], rec["code"]
        else:
            name, code = form.get("name", "").strip().lower(), form.get("code", "").strip()
            rec, p = {"name": name, "code": code}, None

        def again(msg):
            if token:
                return web._page(None, "Coulomb", self._parts_form(token, rec, msg))
            return web._page(None, "Coulomb", web._welcome(error=msg, signup=form, moving=True))

        if not uploads:
            return again("Choose the account's file.")
        if not token:
            if not NAME.match(name):
                return again("A site name is 1-32 of a-z, 0-9 and -.")
            if (self.base / name).exists() or web.host.taken(name):
                return again(f"{name} is taken.")
            if code and web.host.pending(_unb32(code)) is None:
                return again("This invite has been used or has expired.")
            if not code and not web.host.open_signup:
                return again("This server needs an invite to sign up: ask whoever runs it.")
            token = secrets.token_urlsafe(24)
            p = self._pending(token)
            p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            now = time.time()
            for f in p.parent.iterdir():  # (ones never finished)
                if now - f.stat().st_mtime > PENDING_S:
                    shutil.rmtree(f, ignore_errors=True) if f.is_dir() else f.unlink(missing_ok=True)
            p.mkdir(mode=0o700)
        try:
            for data in uploads:
                self._arrived(p, rec, data)
            write_atomic(p / "rec.json", json.dumps(rec).encode(), mode=0o600)
            if not (p / "account").exists():
                return web._page(None, "Coulomb", self._parts_form(token, rec))
            content = archive.unseal(self._read(p / "account"), "")
            if "account" not in content:
                raise archive.ArchiveError("this file isn't a whole account: sign up, then import it in Settings")
            kdf = archive.account_kdf(content)
            aid = (content["account"].get("id") or b"").hex()
            if rec.get("id", aid) != aid:
                raise archive.ArchiveError("those parts are another account's")
        except archive.ArchiveError as e:
            msg = str(e)[:1].upper() + str(e)[1:] + "."
            if not form.get("token"):  # (nothing kept of a first try that wasn't one)
                shutil.rmtree(p, ignore_errors=True)
                return web._page(None, "Coulomb", web._welcome(error=msg, signup=form, moving=True))
            (p / "account").unlink(missing_ok=True)
            return again(msg)
        return web._page(None, "Coulomb", self._password_form(token, name, kdf)
                         + self._parts_form(token, rec, whole=True))

    @staticmethod
    def _read(f: Path):
        """A file, mapped (an account's file can be big)."""
        import mmap

        with open(f, "rb") as fh:
            return mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)

    @staticmethod
    def _arrived(p: Path, rec: dict, data: bytes):
        """An upload for the account on its way: its whole file, or a part of it (once all
        have come: the file)."""
        try:
            part = archive.read_part(data)
        except archive.ArchiveError:
            write_atomic(p / "account", data, mode=0o600)  # (a whole one: it's checked next)
            return
        aid = part["archive"].hex()
        if rec.setdefault("id", aid) != aid:
            raise archive.ArchiveError("that's a part of another account's file")
        if part["kind"] == "home":  # (its site's files: put in place once it has moved here)
            rec["site"] = part["of"]
            write_atomic(p / f"site-{part['part']}", data, mode=0o600)
            return
        rec["of"] = part["of"]
        write_atomic(p / f"part-{part['part']}", part["entries"][0][4], mode=0o600)
        if all((p / f"part-{k}").exists() for k in range(1, rec["of"] + 1)):
            with open(p / "account.new", "wb") as out:
                out.writelines((p / f"part-{k}").read_bytes() for k in range(1, rec["of"] + 1))
            os.replace(p / "account.new", p / "account")
            for k in range(1, rec["of"] + 1):
                (p / f"part-{k}").unlink()

    def _parts_form(self, token: str, rec: dict, error: str = "", whole: bool = False) -> str:
        """What's come of a move's parts, and a form for more (`whole`: its file's all here)."""
        p = self._pending(token)

        def count(prefix, n):
            return sum((p / f"{prefix}-{k}").exists() for k in range(1, n + 1))

        status = ""
        if rec.get("of") and not whole:
            status += f"<p>Its file: {count('part', rec['of'])} of {rec['of']} parts.</p>"
        if rec.get("site"):
            status += f"<p>Its site's files: {count('site', rec['site'])} of {rec['site']} parts.</p>"
        if whole and not rec.get("site"):
            return f"<p class=err>{_e(error)}</p>" if error else ""
        return ((f"<p class=err>{_e(error)}</p>" if error else "")
                + "<form method=post action=/app/move-in enctype=multipart/form-data>"
                + ("" if whole else f"<h2>Moving here as {_e(rec['name'])}</h2>")
                + f"<input type=hidden name=token value='{_e(token)}'>" + status
                + "<label>Parts <input type=file name=account multiple required></label>"
                "<button>Add</button></form>")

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
            rec = json.loads((p / "rec.json").read_text())
            content = archive.unseal(self._read(p / "account"), "")
        except (OSError, ValueError):
            return web._page(None, "Coulomb", web._welcome(error="That took too long: start again."))
        kdf = archive.account_kdf(content)
        name = rec["name"]
        homes = content["account"].get("homes") or {}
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
                    key, recovery, note = self._adopt(name, folder, master, raw, homes,
                                                      content["account"].get("id") or b""), None, "Moved here."
                else:
                    if homes:  # (an older version reads the folder alone: its site's files go in it)
                        archive.fill_from_home(folder, self._old_site(folder, homes))
                    got = archive.open_dir(folder, fmt, server, web.archive_opener, content.get("by"))
                    key, recovery, note = self._replace(name, got, kdf, server, raw)
        except (ValueError, archive.ArchiveError) as e:
            return web._page(None, "Coulomb", self._password_form(token, name, kdf, str(e)))
        for f in sorted(p.glob("site-*")):  # (a deep move's site files)
            if self.moving(name) is not None:
                with contextlib.suppress(ValueError):
                    self.add_parts(name, [("part", "", f.read_bytes())])
        shutil.rmtree(p, ignore_errors=True)
        return web._start(name, key, recovery, flash=("ok", note))

    def _adopt(self, name: str, folder: Path, master: bytes, raw: bytes, homes: dict | None = None,
               aid: bytes = b"") -> bytes:
        """The same account, here: its folder, a site here as its home and primary address
        (and its site's files copied from where it was: `homes`, {repository: address})."""
        web = self.web
        with web.lock:
            if (self.base / name).exists() or name in web.accounts:
                raise ValueError(f"{name} is taken.")
            folder.rename(self.base / name)
        self.stamp(name)
        try:
            if homes:
                self._start_copying(name, homes, aid)
            acct = web._load(name, lambda c: c.unlock_key(master))
            acct.run(lambda: self._settle(acct, name, raw))
        except BaseException:
            self._unload(name)
            shutil.rmtree(self.base / name, ignore_errors=True)
            raise
        return master

    # --- moving in: its site's files, from where it was ---------------------------------------

    def _start_copying(self, name: str, homes: dict, aid: bytes):
        folder = self.base / name
        repos = archive.repositories(folder)
        src = {repo: {"url": url, "iid": repos[repo].hex()} for repo, url in homes.items() if repo in repos}
        total = sum(len(archive.at_home(folder / repo / "index.sqlite")) for repo in src)
        write_atomic(folder / archive.MOVING_IN, json.dumps({
            "id": aid.hex(), "from": src, "cursor": dict.fromkeys(src, ""), "total": total, "done": 0,
            "missing": {}, "retry": 0}).encode())

    def moving(self, name: str) -> dict | None:
        """Its site's files being copied here from where it was: {"total", "done", "missing", ...}."""
        try:
            return json.loads((self.base / name / archive.MOVING_IN).read_text())
        except (OSError, ValueError):
            return None

    def _save(self, name: str, st: dict):
        write_atomic(self.base / name / archive.MOVING_IN, json.dumps(st).encode())

    def _finish(self, name: str):
        folder = self.base / name
        shutil.rmtree(folder / archive.PARTS_IN, ignore_errors=True)
        (folder / archive.MOVING_IN).unlink(missing_ok=True)

    def home_reader(self, name: str, iid: bytes):
        """Reads the account's site files here (`Client.home_files`): until they're all copied,
        from where it was, those that aren't yet (copied as they're read)."""
        host = self.web.host

        def read(path: str) -> bytes | None:
            data = host.own_file(name, iid, path)
            if data is None and (self.base / name / archive.MOVING_IN).exists():
                st = self.moving(name) or {}
                url = next((f["url"] for f in st.get("from", {}).values() if f["iid"] == iid.hex()), None)
                data = self._fetch(url, path, iid) if url else None
                if data is not None:
                    self._put(name, iid, path, data)
            return data

        return read

    def _old_site(self, folder: Path, homes: dict):
        """home(iid, path) for `archive.fill_from_home`: from where it was."""
        repos = archive.repositories(folder)
        urls = {repos[r]: u for r, u in homes.items() if r in repos}
        return lambda iid, path: self._fetch(urls.get(iid), path, iid) if urls.get(iid) else None

    def _fetch(self, url: str, path: str, iid: bytes) -> bytes | None:
        """A site file from the old site, if it's there and is what its path says."""
        import urllib.parse

        if self._down.get(url, 0) > time.time():
            return None
        try:
            data = self.web.fetcher.get(url + urllib.parse.quote(path))
        except Exception:  # noqa: BLE001 -- not answering: left alone a while, tried again later
            self._down[url] = time.time() + DOWN_S
            return None
        return data if data is not None and archive.checks_out(path, data, iid) else None

    def _put(self, name: str, iid: bytes, path: str, data: bytes) -> bool:
        from coulomb.services import ServiceError

        try:
            return self.web.host.own_put(name, iid, path, data)
        except ServiceError:  # (full, say: it stays missing)
            return False

    def copy_step(self, name: str, budget_s: float = STEP_S) -> dict | None:
        """Copy some of an account's site files from where it was (about `budget_s`; None:
        all); returns where that's got to (None: done)."""
        host, folder = self.web.host, self.base / name
        until = None if budget_s is None else time.time() + budget_s
        with locked(folder / archive.MOVING_IN):
            st = self.moving(name)
            if st is None:
                return None
            store = host.resolve(name)
            for repo, src in st["from"].items():
                iid = bytes.fromhex(src["iid"])
                while st["cursor"].get(repo) is not None and (until is None or time.time() < until):
                    paths = archive.at_home(folder / repo / "index.sqlite", st["cursor"][repo], 50)
                    if not paths:
                        st["cursor"][repo] = None
                        break
                    for path in paths:
                        if not host.has_file(store, path):
                            data = self._fetch(src["url"], path, iid)
                            if data is None or not self._put(name, iid, path, data):
                                st["missing"].setdefault(repo, []).append(path)
                        st["done"] += 1
                        st["cursor"][repo] = path
                    self._save(name, st)
            if all(c is None for c in st["cursor"].values()) and time.time() >= st["retry"]:
                for repo, paths in list(st["missing"].items()):
                    src, left = st["from"][repo], []
                    iid = bytes.fromhex(src["iid"])
                    for path in paths:
                        if host.has_file(store, path):
                            continue
                        data = self._fetch(src["url"], path, iid)
                        if data is None or not self._put(name, iid, path, data):
                            left.append(path)
                    st["missing"][repo] = left
                st["missing"] = {r: m for r, m in st["missing"].items() if m}
                st["retry"] = time.time() + RETRY_S
            if all(c is None for c in st["cursor"].values()) and not st["missing"]:
                self._finish(name)
                return None
            self._save(name, st)
            return st

    def background(self, wait: bool = False):
        """Copy the site files of accounts moving here (a thread; `wait`: all of them, now)."""
        import threading

        names = [f.parent.name for f in self.base.glob("*/" + archive.MOVING_IN)]
        if not names:
            return
        if wait:
            for n in names:
                self.copy_step(n, None)
            return
        if self._copier is not None and self._copier.is_alive():
            return

        def run():
            for n in names:
                with contextlib.suppress(Exception):  # (an account's trouble: tried again next time)
                    self.copy_step(n)

        self._copier = threading.Thread(target=run, name="web-move-copy", daemon=True)
        self._copier.start()

    def add_parts(self, name: str, files: list) -> str:
        """Parts of its site's files (uploaded): what's in them that's still missing, put
        here. Returns what happened."""
        st = self.moving(name)
        if st is None:
            raise ValueError("Its site's files are all here.")
        folder, host = self.base / name, self.web.host
        added = 0
        for _n, _f, data in files:
            part = archive.read_part(data)
            if part["kind"] != "home" or part["archive"].hex() != st["id"]:
                raise ValueError("That isn't a part of this account's site files.")
            for repo, path, at, size, chunk in part["entries"]:
                src = st["from"].get(repo)
                if src is None or host.has_file(host.resolve(name), path):
                    continue
                iid = bytes.fromhex(src["iid"])
                whole = chunk if (at, len(chunk)) == (0, size) else self._piece(folder, repo, path, at, size, chunk)
                if whole is not None and archive.checks_out(path, whole, iid) and self._put(name, iid, path, whole):
                    added += 1
        with locked(folder / archive.MOVING_IN):
            st = self.moving(name)
            if st is not None:
                store = host.resolve(name)
                st["missing"] = {r: m for r, m in ((r, [p for p in m if not host.has_file(store, p)])
                                                   for r, m in st["missing"].items()) if m}
                if all(c is None for c in st["cursor"].values()) and not st["missing"]:
                    self._finish(name)
                else:
                    self._save(name, st)
        return f"{added} files added."

    @staticmethod
    def _piece(folder: Path, repo: str, path: str, at: int, size: int, chunk: bytes) -> bytes | None:
        """A piece of a file too big for one part, kept until the file is whole (then it)."""
        d = folder / archive.PARTS_IN
        d.mkdir(exist_ok=True, mode=0o700)
        key = hashlib.sha256(f"{repo}\0{path}".encode()).hexdigest()[:40]
        f, meta = d / key, d / (key + ".json")
        got = json.loads(meta.read_text()) if meta.exists() else {"size": size, "got": {}}
        if got["size"] != size:
            got = {"size": size, "got": {}}
        with open(f, "r+b" if f.exists() else "wb") as out:
            out.seek(at)
            out.write(chunk)
        got["got"][str(at)] = len(chunk)
        write_atomic(meta, json.dumps(got).encode())
        if sum(got["got"].values()) < size:
            return None
        data = f.read_bytes()[:size]
        f.unlink()
        meta.unlink()
        return data

    def stop_copying(self, name: str):
        """Leave what's still missing missing."""
        with locked(self.base / name / archive.MOVING_IN):
            self._finish(name)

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
        st = p.repo.store
        if st.at_home():  # (its site's files where it was: copied there, not read to publish them again)
            from coulomb.repo import publish_journal

            ok, away = p.repo.publishable_check(), st.files.away
            publish_journal(st, p.target(p._home()), lambda q: ok(q) and not away(q))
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
        web.claim_handle(p, name, first=True)  # (its handle here: the one it prefers now)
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
