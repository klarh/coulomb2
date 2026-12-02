"""A "centralized" web front end for `coulomb-serve`, for trying Coulomb out
with no app: sign up, sign in, post (with images), reply, repost, quote,
like, follow, message and add an app as another device, all from a
browser, at <server>/app/.

    coulomb-serve --dev ./scratch                # includes it
    coulomb-serve --web --web-dir ./users …      # on any server with the host role

Each account is an ordinary identity whose one device lives here, in
<web-dir>/<site name>/ (a `Client`, as the app would keep it). The
password is the passphrase that seals its keys. Sites are on this server's
content host and use its inbox, prekeys, sequencer and push service, as an
app that took an invite would; following and messaging reach anyone,
anywhere, as usual. Signed-in accounts sync in the background (new posts,
messages, retrying what couldn't be sent).

Signing in is remembered for --web-remember-days (default 30; 0: until
the server restarts). The server keeps each session's copy of the
account's master key sealed with a key derived from the browser's cookie:
the files alone don't unlock anything, the cookie (or the password) is
needed too.

This is a convenience for testing: whoever runs the server can act as
any account that's signed in. Real use is the app, where the keys never
leave your devices; a web account can move there (Devices → Make a code,
then scan it in the app).

Signing up takes an invite link (`coulomb-serve invite`, opened at
/app/join/...), or none with
--open-signup.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coulomb.serve import hosted_invite, respond, respond_sites
from coulomb.services import HttpNet
from coulomb.transport import FetchError, HttpFetcher
from coulomb.vault import Vault, VaultError, write_atomic
from microblog import render
from microblog.schema import REACTION_MAX
from microblog.text import esc, identicon

from .controller import Client
from .directory import Directory
from .secrets import PassphraseMaster, SecretsError

COOKIE = "coulomb_session"
RECENT = 12
SYNC_EVERY_S = 20
MAX_FORM = 64 * 1024
MAX_UPLOAD = 4 * 8 * 1024 * 1024 + 256 * 1024  # four images and the form
NAME = re.compile(r"^[a-z0-9-]{1,32}$")
TOO_MANY = 5  # failed sign-ins for one name, then a pause
PAUSE_S = 60


def reachable(public: str):
    """Which addresses the server may reach for its web accounts (`allow` for
    the HTTP client): what anyone signed up can make it fetch. https; plain
    http only on a private network; private networks (a LAN, Tailscale)
    only from a server on one; this machine and link-local addresses (cloud
    metadata) only from a server on this machine. Never file:."""
    here = _where(urllib.parse.urlsplit(public).hostname or "")

    def allow(url: str) -> bool:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("https", "http") or not u.hostname:
            return False
        there = _where(u.hostname)
        if u.scheme == "http" and there == "public":
            return False
        return there == "public" or there == "private" and here != "public" or here == "local"

    return allow


@functools.lru_cache(maxsize=512)
def _where_cached(host: str, minute: int) -> str:
    import ipaddress
    import socket

    if host == "localhost" or host.endswith(".localhost"):
        return "local"
    if host.endswith(".ts.net"):
        return "private"
    try:
        ips = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None)]
        except (OSError, UnicodeError, ValueError):
            return "public"  # (it won't connect either)
    ranks = {"local": 2, "private": 1, "public": 0}
    worst = "public"
    for ip in ips:
        ip = getattr(ip, "ipv4_mapped", None) or ip
        kind = "local" if ip.is_loopback or ip.is_link_local or ip.is_unspecified else \
            "private" if ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10") else "public"
        worst = max(worst, kind, key=ranks.__getitem__)
    return worst


def _where(host: str) -> str:
    """"local" (this machine, link-local), "private" (a LAN, Tailscale) or
    "public"; for a name, the most inward address it resolves to."""
    return _where_cached(host.lower(), int(time.time() // 60))


class LoopNet:
    """Service calls: this server's own roles in-process, others over HTTP."""

    def __init__(self, roles, public: str):
        self.roles, self.public, self.http = roles, public, HttpNet(allow=reachable(public))

    def __call__(self, url: str, body: bytes) -> bytes:
        if url.startswith(self.public):
            status, _, out = respond(self.roles, "POST", "/" + url[len(self.public):], body)
            if status != 200:
                raise FetchError(f"{url}: HTTP {status}")
            return out
        return self.http(url, body)


class LoopFetcher:
    """Reading sites: this server's own in-process, others over HTTP."""

    def __init__(self, roles, public: str):
        self.roles, self.public, self.http = roles, public, HttpFetcher(allow=reachable(public))
        self.log: list[str] = []  # (kept empty: a long-running server)

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        host = self.roles.get("/host")
        if host is not None and host.separate and url.startswith(host.sites_url):
            status, _, out = respond_sites(self.roles, "GET", "/" + url[len(host.sites_url):].split("?")[0])
            return out if status == 200 else None
        if url.startswith(self.public):
            status, _, out = respond(self.roles, "GET", "/" + url[len(self.public):].split("?")[0])
            return out if status == 200 else None
        out = self.http.get(url, mutable)
        self.http.log.clear()
        return out


class Account:
    """A signed-in account: its Client, used only on its own thread (its
    stores are SQLite connections, which belong to the thread that opened
    them); that also puts its requests in order."""

    def __init__(self, name: str):
        self.name = name
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"web-{name}")
        self.client: Client | None = None
        self.pid: str | None = None
        self.syncing = False
        self.synced = 0.0
        self.sync_error: str | None = None
        self.unread = 0
        self.identity = ""
        self.about: dict = {}  # name, avatar (for the page header)
        self.site = ""
        self.received = 0.0
        self.recent: list[str] = []  # reactions used lately (in memory)  # (messages only: quicker than a whole sync)

    def run(self, fn, *args):
        return self.pool.submit(fn, *args).result(timeout=300)

    @property
    def p(self):
        return self.client.profile(self.pid)

    def close(self):
        def shut():
            if self.client and self.pid:
                self.client.profile(self.pid).close()
        try:
            self.run(shut)
        except Exception:  # noqa: BLE001, S110 -- closing anyway
            pass
        finally:
            self.pool.shutdown(wait=False)


class Session:
    def __init__(self, name: str, token: str, csrf: str | None = None):
        self.name, self.token = name, token
        self.csrf = csrf or secrets.token_urlsafe(16)
        self.flash: tuple[str, str] | None = None
        self.pairing: dict | None = None  # an add-device code being shown


class Web:
    max_request = MAX_UPLOAD

    def __init__(self, roles: dict, public_url: str, base: str | Path, remember_days: int = 30,
                 background: bool = True, sync_every: float = SYNC_EVERY_S):
        self.roles, self.public, self.base = roles, public_url, Path(base)
        self.host = roles.get("/host")
        self._local = (public_url,) + ((self.host.sites_url,) if self.host is not None else ())
        self._reachable = reachable(public_url)
        if self.host is None:
            raise ValueError("the web front end needs the content host role")
        self.net, self.fetcher = LoopNet(roles, public_url), LoopFetcher(roles, public_url)
        self.secure = public_url.startswith("https:")
        # (over https, __Host-: no other host -- a sibling domain -- can set or shadow it)
        self.cookie_name = "__Host-" + COOKIE if self.secure else COOKIE
        self.remember_s = remember_days * 86400
        self.sessions: dict[str, Session] = {}
        self.accounts: dict[str, Account] = {}
        self.failures: dict[str, list[float]] = {}
        self.lock = threading.Lock()
        self.base.mkdir(parents=True, exist_ok=True)
        self.directory = Directory(self.base / "_directory", self.host, self.fetcher)
        self._prune_sessions()
        self._stop = threading.Event()
        self.sync_every = sync_every
        if background:
            threading.Thread(target=self._background, name="web-sync", daemon=True).start()

    def stop(self):
        self._stop.set()
        for acct in list(self.accounts.values()):
            acct.close()
        self.directory.close()

    # --- background sync --------------------------------------------------------------------

    def _background(self):  # pragma: no cover -- a thread (tests call sync_all)
        while not self._stop.wait(self.sync_every):
            self.sync_all()

    def sync_all(self, wait: bool = False):
        """Fetch and publish for every signed-in account (on its thread)."""
        futs = []
        for acct in list(self.accounts.values()):
            if acct.syncing or acct.client is None:
                continue
            acct.syncing = True
            try:
                futs.append(acct.pool.submit(self._sync, acct))
            except RuntimeError:  # closed meanwhile
                acct.syncing = False
        if wait:
            for f in futs:
                f.result()
            self.directory.sync()
        else:
            self.directory.sync_soon()

    def _sync(self, acct: Account) -> int:
        try:
            n = acct.p.sync()
            acct.p.flush()
            acct.unread = sum(1 for c in acct.p.conversations() if c["unread"])
            acct.sync_error = None
            self._about(acct)
            return n
        except Exception as e:  # noqa: BLE001 -- shown on the page, tried again
            acct.sync_error = str(e) or type(e).__name__
            print(f"web: syncing {acct.name}: {acct.sync_error}", file=sys.stderr, flush=True)
            return 0
        finally:
            acct.synced, acct.syncing = time.time(), False

    def _receive(self, acct: Account, at_most_every: float = 0):
        """New messages only (no followed sites): on the messages pages, and
        when another account here sends one."""
        if time.time() - acct.received < at_most_every:
            return
        acct.received = time.time()
        try:
            acct.p.app.receive_messages()
            acct.unread = sum(1 for c in acct.p.conversations() if c["unread"])
        except Exception as e:  # noqa: BLE001 -- the next sync tries again
            print(f"web: messages for {acct.name}: {e}", file=sys.stderr, flush=True)

    def _nudge(self, identity: str):
        """An account here that was just sent a message: fetch it now."""
        for other in list(self.accounts.values()):
            if other.identity == identity and other.client is not None:
                try:
                    other.pool.submit(self._receive, other)
                except RuntimeError:
                    pass

    # --- HTTP -------------------------------------------------------------------------------

    def handle(self, method: str, path: str, body: bytes, headers: dict) -> tuple[int, dict, bytes]:
        path, _, qs = path.partition("?")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
        if path in ("/", "/app"):
            return 303, {"Location": "/app/"}, b""
        if path in STATIC and method in ("GET", "HEAD"):
            ctype, data = STATIC[path]()
            return 200, {"Content-Type": ctype, "Cache-Control": "public, max-age=3600",
                         "X-Content-Type-Options": "nosniff"}, data
        if path.startswith("/app/join/") and method in ("GET", "HEAD"):
            return self._join(path[len("/app/join/"):].strip("/"))
        sess = self._session(headers)
        form: dict = {}
        files: list = []
        if method == "POST" and not _same_origin(headers, self.public):
            return 403, {"Content-Type": "text/plain"}, b"forbidden"
        if method == "POST":
            ctype = headers.get("content-type", "")
            if ctype.startswith("multipart/form-data"):
                if sess is None:
                    return 303, {"Location": "/app/"}, b""
                form, files = _multipart(ctype, body)
            elif len(body) > MAX_FORM:
                return 413, {"Content-Type": "text/plain"}, b"too large"
            else:
                form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                                                   keep_blank_values=True).items()}
            if path not in ("/app/login", "/app/signup"):
                if sess is None:
                    return 303, {"Location": "/app/"}, b""
                if not secrets.compare_digest(form.get("csrf", ""), sess.csrf):
                    return 403, {"Content-Type": "text/plain"}, b"stale form: go back and reload the page"
        elif method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET, POST"}, b""
        route = path[len("/app/"):].strip("/")
        try:
            if method == "POST":
                return self._post(route, form, files, sess)
            if sess is None:
                return self._page(None, "Coulomb", self._welcome())
            acct = self.accounts.get(sess.name)
            if acct is None:
                return self._signed_out(sess)
            return self._get(route, acct, sess, query)
        except Exception as e:  # noqa: BLE001 -- shown, not a server error
            if method == "POST" and sess is not None:
                sess.flash = ("err", str(e) or type(e).__name__)
                return 303, {"Location": _back(form)}, b""
            print(f"web: {method} {path}: {e!r}", file=sys.stderr, flush=True)
            return 500, {"Content-Type": "text/plain; charset=utf-8"}, b"Something went wrong."

    def _get(self, route: str, acct: Account, sess: Session, query: dict | None = None):
        parts = route.split("/", 1)
        arg = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        if route == "":
            return self._page(sess, "Home", acct.run(self._home, acct, sess))
        if parts[0] == "post" and arg:
            return self._page(sess, "Post", acct.run(self._thread, acct, sess, arg))
        if parts[0] == "emoji" and arg:
            return self._page(sess, "React", acct.run(self._emoji, acct, sess, arg, query or {}))
        if parts[0] == "quote" and arg:
            return self._page(sess, "Quote", acct.run(self._quote, acct, sess, arg))
        if parts[0] == "media" and arg:
            return acct.run(self._media, acct, arg)
        if route == "people":
            return self._page(sess, "People", acct.run(self._people, acct, sess))
        if route == "everyone":
            return self._page(sess, "Everyone", acct.run(self._everyone, acct, sess))
        if parts[0] == "people" and arg:
            return self._page(sess, "People", acct.run(self._person, acct, sess, arg))
        if route == "messages":
            return self._page(sess, "Messages", acct.run(self._messages, acct, sess))
        if parts[0] == "messages" and arg:
            return self._page(sess, "Messages", acct.run(self._conversation, acct, sess, arg))
        if route == "devices":
            body, waiting = acct.run(self._devices, acct, sess)
            return self._page(sess, "Devices", body, refresh=5 if waiting else None)
        return 404, {"Content-Type": "text/plain"}, b"not found"

    def _post(self, route: str, form: dict, files: list, sess: Session | None):
        if route == "login":
            return self._login(form)
        if route == "signup":
            return self._signup(form)
        acct = self.accounts.get(sess.name)
        if acct is None:
            return self._signed_out(sess)
        if route == "logout":
            return self._logout(sess, acct)
        p = lambda: acct.p
        msg = {"post": "Posted.", "follow": "Following.", "unfollow": "Unfollowed.", "delete": "Deleted.",
               "devices/cancel": "Code cancelled."}
        actions = {
            "post": lambda: self._do_post(acct, form, files),
            "refresh": lambda: self._refresh(acct),
            "react": lambda: self._react(acct, form),
            "repost": lambda: p().repost(form["id"], True),
            "unrepost": lambda: p().repost(form["id"], False),
            "delete": lambda: p().delete(form["id"]),
            "follow": lambda: p().follow(form["identity"], self._followable(form["location"])),
            "unfollow": lambda: p().unfollow(form["identity"]),
            "send": lambda: p().send_message(form["identity"], _text(form, "text")),
            "devices/code": lambda: self._make_code(acct, sess, form),
            "devices/cancel": lambda: self._cancel_code(acct, sess),
            "devices/approve": lambda: self._approve(acct, sess, form),
            "password": lambda: self._change_password(acct, sess, form),
        }
        if route not in actions:
            return 404, {"Content-Type": "text/plain"}, b"not found"

        def act():
            out = actions[route]()
            if route not in ("refresh", "devices/code", "devices/cancel", "password"):
                acct.p.flush()  # (publishing trouble is shown as the status; the background retries)
            return out

        got = acct.run(act)
        if acct.identity:
            self.directory.sync_soon(_iid(acct.identity))  # (so Everyone shows it soon)
        if route == "send":
            self._nudge(form["identity"].strip())
        text = got if isinstance(got, str) else msg.get(route)
        if text:
            sess.flash = ("ok", text)
        return 303, {"Location": _back(form)}, b""

    # --- sessions ---------------------------------------------------------------------------

    def _session(self, headers: dict) -> Session | None:
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cookie_name and v:
                return self.sessions.get(v) or self._restore(v)
        return None

    def _cookie(self, token: str, max_age: int | None = None) -> str:
        c = f"{self.cookie_name}={token}; Path={'/' if self.secure else '/app'}; HttpOnly; SameSite=Lax"
        if max_age is not None:
            c += f"; Max-Age={max_age}"
        return c + ("; Secure" if self.secure else "")

    def _session_file(self, token: str) -> Path:
        return self.base / "_sessions" / (hashlib.sha256(token.encode()).hexdigest()[:40] + ".json")

    @staticmethod
    def _token_vault(token: str) -> Vault:
        return Vault(hashlib.sha256(b"coulomb-web-session/v1\0" + token.encode()).digest())

    def _start(self, name: str, key: bytes) -> tuple[int, dict, bytes]:
        token = secrets.token_urlsafe(32)
        sess = self.sessions[token] = Session(name, token)
        if self.remember_s:
            f = self._session_file(token)
            f.parent.mkdir(parents=True, exist_ok=True)
            sealed = self._token_vault(token).seal(key, name.encode())
            write_atomic(f, json.dumps({"name": name, "csrf": sess.csrf, "expires": time.time() + self.remember_s,
                                        "key": base64.b64encode(sealed).decode()}).encode(), mode=0o600)
        self.sync_all()  # (the first fetch starts now, in the background)
        return 303, {"Location": "/app/",
                     "Set-Cookie": self._cookie(token, self.remember_s or None)}, b""

    def _restore(self, token: str) -> Session | None:
        """A remembered session (after a restart)."""
        if not self.remember_s:
            return None
        f = self._session_file(token)
        try:
            rec = json.loads(f.read_text())
            if rec["expires"] < time.time():
                f.unlink(missing_ok=True)
                return None
            key = self._token_vault(token).unseal(base64.b64decode(rec["key"]), rec["name"].encode())
        except (OSError, ValueError, KeyError, VaultError):
            return None
        name = rec["name"]
        try:
            self._load(name, lambda c: c.unlock_key(key))
        except ValueError:  # the account was recreated since: forget the session
            f.unlink(missing_ok=True)
            return None
        sess = self.sessions[token] = Session(name, token, rec.get("csrf"))
        return sess

    def _prune_sessions(self):
        d = self.base / "_sessions"
        if not d.is_dir():
            return
        for f in d.glob("*.json"):
            try:
                if json.loads(f.read_text())["expires"] < time.time():
                    f.unlink()
            except (OSError, ValueError, KeyError):
                f.unlink(missing_ok=True)

    def _signed_out(self, sess: Session):
        self.sessions.pop(sess.token, None)
        return 303, {"Location": "/app/", "Set-Cookie": self._cookie("", 0)}, b""

    def _logout(self, sess: Session, acct: Account):
        self.sessions.pop(sess.token, None)
        self._session_file(sess.token).unlink(missing_ok=True)
        if not any(s.name == sess.name for s in self.sessions.values()):
            with self.lock:
                self.accounts.pop(sess.name, None)
            acct.close()
        return 303, {"Location": "/app/", "Set-Cookie": self._cookie("", 0)}, b""

    # --- accounts ---------------------------------------------------------------------------

    @staticmethod
    def _about(acct: Account):
        me = acct.p.whoami()
        acct.identity, acct.site = me["identity"], me["location"]
        acct.about = acct.p.about()

    def _client(self, name: str) -> Client:
        c = Client(self.base / name, self.fetcher, master=None)
        c.service_net = self.net
        return c

    def _load(self, name: str, unlock) -> Account:
        """The account, loaded if it isn't; `unlock(client)` checks the
        credentials either way (raises ValueError)."""
        with self.lock:
            acct = self.accounts.get(name)
            fresh = acct is None
            if fresh:
                acct = Account(name)

        def go():
            client = acct.client or self._client(name)
            unlock(client)
            acct.client, acct.pid = client, client.ids()[0]
            self._about(acct)

        try:
            acct.run(go)
        except BaseException:
            if fresh:
                acct.pool.shutdown(wait=False)
            raise
        with self.lock:
            return self.accounts.setdefault(name, acct)

    def _login(self, form: dict):
        name, password = form.get("name", "").strip().lower(), form.get("password", "")
        wrong = "No such account, or a wrong password."
        if not NAME.match(name) or not (self.base / name).is_dir():
            return self._page(None, "Coulomb", self._welcome(error=wrong))
        now = time.monotonic()
        recent = [t for t in self.failures.get(name, []) if now - t < PAUSE_S]
        if len(recent) >= TOO_MANY:
            return self._page(None, "Coulomb", self._welcome(error="Too many tries: wait a minute."))
        try:
            key = PassphraseMaster(self.base / name, password).load()
            if key is None:
                raise ValueError("no key")
            self._load(name, lambda c: c.unlock_key(key))
        except (ValueError, SecretsError):
            self.failures[name] = [*recent, now]
            return self._page(None, "Coulomb", self._welcome(error=wrong))
        self.failures.pop(name, None)
        return self._start(name, key)

    def _join(self, code: str):
        """An invite link, opened in a browser: sign up with it."""
        inv = self.host.pending(_unb32(code))
        if inv is None:
            return self._page(None, "Coulomb", "<p class=err>This invite has been used or has expired.</p>"
                              + self._welcome(signup_form=False))
        return self._page(None, "Coulomb", self._welcome(signup={"code": code, "name": inv.get("name") or ""},
                                                         fixed=bool(inv.get("name"))))

    def _signup(self, form: dict):
        name, password = form.get("name", "").strip().lower(), form.get("password", "")
        display, code = form.get("display", "").strip(), form.get("code", "").strip()
        raw = _unb32(code) if code else None
        pending = self.host.pending(raw) if raw else None
        if pending and pending.get("name"):
            name = pending["name"]

        def again(msg):
            fixed = bool(pending and pending.get("name"))
            return self._page(None, "Coulomb", self._welcome(error=msg, signup=form, fixed=fixed))

        if code and pending is None:
            return again("This invite has been used or has expired.")
        if not NAME.match(name):
            return again("A site name is 1-32 of a-z, 0-9 and -.")
        if len(password) < 8:
            return again("Choose a password of at least 8 characters.")
        if raw is None:
            if not self.host.open_signup:
                return again("This server needs an invite to sign up: ask whoever runs it.")
            try:
                raw = self.host.invite(name)
            except ValueError as e:
                return again(str(e))
        invite = hosted_invite(self.roles, self.public, raw, name)
        with self.lock:
            if (self.base / name).exists() or name in self.accounts:
                return again(f"{name} is taken.")
            acct = self.accounts[name] = Account(name)

        def create():
            acct.client = self._client(name)
            acct.pid = acct.client.create_hosted(display or name, invite, name, passphrase=password)["id"]
            self._about(acct)
            acct.p.flush()
            return acct.client.master_key()

        try:
            key = acct.run(create)
        except Exception as e:  # noqa: BLE001 -- e.g. the name is taken on the host
            with self.lock:
                self.accounts.pop(name, None)
            acct.pool.shutdown(wait=False)
            shutil.rmtree(self.base / name, ignore_errors=True)
            return again(f"Couldn't sign up: {e}")
        return self._start(name, key)

    # --- actions (on the account's thread) ----------------------------------------------------

    def _refresh(self, acct: Account) -> str:
        acct.syncing = True
        n = self._sync(acct)
        if acct.sync_error:
            raise ValueError(f"couldn't refresh: {acct.sync_error}")
        return f"Up to date ({n} new)."

    def _do_post(self, acct: Account, form: dict, files: list):
        from microblog.media import IMAGE_MAX, IMAGES_PER_POST, sniff

        text = _text(form, "text")
        images = [f for f in files if f[0] == "images"]
        if not text.strip() and not images:
            raise ValueError("write something first")
        if len(images) > IMAGES_PER_POST:
            raise ValueError(f"at most {IMAGES_PER_POST} images per post")
        for _, fname, data in images:
            if sniff(data) is None or len(data) > IMAGE_MAX:
                raise ValueError(f"{fname}: only PNG, JPEG, GIF and WebP images up to "
                                 f"{IMAGE_MAX // (1024 * 1024)} MB")
        alt = form.get("alt", "").strip()
        acct.p.post(text, form.get("reply_to") or None, form.get("quote") or None,
                    [{"data": base64.b64encode(d).decode(), "alt": alt} for _, _, d in images])

    def _react(self, acct: Account, form: dict):
        key, on = _reaction(form), form.get("on") == "1"
        acct.p.react(form["id"], key, on)
        if on:  # (first in the picker next time)
            acct.recent = [key, *(k for k in acct.recent if k != key)][:RECENT]

    def _emoji(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        """The whole emoji set to react with: by group, or searched by name,
        in a skin tone. Its bar reacts with the text typed, as the ☺+ one."""
        from microblog import emoji

        back = _back(query)
        g = emoji.group(query.get("g", ""))
        q = query.get("q", "").strip()[:60]
        tone = int(query["tone"]) if query.get("tone", "").isdigit() and int(query["tone"]) < 6 else 0

        def url(**kw):
            args = {"back": back, "g": g["slug"], "q": q, "tone": str(tone), **kw}
            return f"/app/emoji/{urllib.parse.quote(eid)}?" + urllib.parse.urlencode({k: v for k, v in args.items() if v})

        v = acct.p.view(["post", eid])
        hidden = (f"{self._csrf(sess)}<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=on value=1>"
                  f"<input type=hidden name=back value='{_e(back)}'>")

        def grid(items):
            return "".join(f"<button class=quiet name=key value='{_e(k)}' title='{_e(name)}'>{_e(k)}</button>"
                           for k, name in items)

        items = emoji.search(q) if q else g["items"]
        shown = [(emoji.with_tone(e, tone, t), name) for e, name, t in items]
        tabs = "".join(f"<a href='{_e(url(g=x['slug'], q=''))}' title='{_e(x['label'])}'"
                       f"{' class=on' if x is g and not q else ''}>{x['icon']}</a>" for x in emoji.GROUPS)
        tones = "".join(f"<a href='{_e(url(tone=str(i)))}' title='{_e(emoji.TONE_NAMES[i])}'"
                        f"{' class=on' if i == tone else ''}>{emoji.with_tone('✋', i)}</a>" for i in range(6))
        recent = ""
        if acct.recent and not q:
            recent = (f"<h3>Recently used</h3><form method=post action=/app/react class=emoji-grid>{hidden}"
                      f"{grid((k, emoji.NAMES.get(k, k)) for k in acct.recent)}</form>")
        title = f"Results for “{_e(q)}”" if q else _e(g["label"])
        return ((f"<div class=quote>{self._card(v['focus'], sess, back, nested=True, acct=acct)}</div>"
                 if v["focus"] else "")
                # one bar: emoji matching what's typed show as you type (emoji.js), Enter reacts with the text
                + f"<form method=post action=/app/react class='custom bar-form' data-grid=pickgrid data-tone={tone}>"
                f"{hidden}<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"autofocus placeholder='Search emoji' aria-label='Search emoji'><button>React</button><div class='candidates big' data-limit=240></div></form>"
                f"<noscript><form method=get action='/app/emoji/{_e(urllib.parse.quote(eid))}' class=search>"
                f"<input type=hidden name=back value='{_e(back)}'><input type=hidden name=tone value={tone}>"
                f"<input name=q value='{_e(q)}' placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>Search</button></form></noscript>"
                f"<div id=pickgrid><nav class=tabs>{tabs}<span class=tones>{tones}</span></nav>{recent}<h3>{title}</h3>"
                + (f"<form method=post action=/app/react class=emoji-grid>{hidden}{grid(shown)}</form>" if shown
                   else "<p class=muted>No emoji by that name.</p>")
                + "</div>")

    def _make_code(self, acct: Account, sess: Session, form: dict):
        got = acct.p.add_device_code(admin=bool(form.get("admin")), history=bool(form.get("history")))
        sess.pairing = {"id": got["id"], "code": got["code"]}

    def _cancel_code(self, acct: Account, sess: Session):
        if sess.pairing:
            acct.p.cancel_device_code(sess.pairing["id"])
        sess.pairing = None

    def _approve(self, acct: Account, sess: Session, form: dict) -> str:
        got = acct.p.approve_device(form["pair_id"], form["request"])
        sess.pairing = None
        if got.get("cert"):
            raise ValueError("couldn't send the approval to the new device (the inbox is unreachable)")
        return f"Added {got['label']}. It finishes setting up by itself."

    # --- pages (each runs on the account's thread) ------------------------------------------

    def _home(self, acct: Account, sess: Session) -> str:
        p = acct.p
        me = p.whoami()
        cards = "".join(self._card(c, sess, "/app/", acct=acct) for c in p.view(["home"])["cards"])
        status = ""
        if acct.sync_error:
            status = f"<p class=err>Last refresh: {_e(acct.sync_error)}</p>"
        st = p.status()
        if st.get("pending") and any(r.get("error") for r in st.get("destinations", [])):
            status += f"<p class=err>{_e(st['summary'])} (tried again in the background)</p>"
        return (f"<p class=muted>Your site: <a href='{_e(me['location'])}'>{_e(me['location'])}</a></p>{status}"
                + self._compose(sess, "/app/")
                + f"<div class=bar>{self._button(sess, 'refresh', 'Refresh', '/app/')}"
                f"<span class=muted>{_ago(acct.synced)}</span></div>"
                + (cards or "<p class=muted>Nothing yet: post something, or follow people (People).</p>"))

    def _compose(self, sess: Session, back: str, reply_to: str = "", quote: str = "",
                 placeholder: str = "What's happening?") -> str:
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>"
                         for k, v in (("reply_to", reply_to), ("quote", quote), ("back", back)) if v)
        return (f"<form method=post action=/app/post enctype=multipart/form-data class=compose id=compose>"
                f"{self._csrf(sess)}{hidden}"
                f"<textarea name=text rows=3 maxlength=5000 placeholder=\"{_e(placeholder)}\"></textarea>"
                f"<details><summary>Images</summary><input type=file name=images multiple "
                f"accept='image/png,image/jpeg,image/gif,image/webp'>"
                f"<input name=alt maxlength=1000 placeholder='Describe them (alt text)'></details>"
                f"<button>{'Reply' if reply_to else 'Post'}</button></form>")

    def _card(self, c: dict, sess: Session, back: str, nested: bool = False, acct: Account | None = None) -> str:
        return render.card_html(c, Links(self, sess, back, acct), nested)

    def _viewer(self, acct: Account) -> tuple[bytes, set]:
        return _iid(acct.identity), acct.p.app.muted()

    def _thread(self, acct: Account, sess: Session, eid: str) -> str:
        v = acct.p.view(["post", eid])
        if (v["focus"] or {}).get("state") != "ok":  # (someone not followed: the directory may hold it)
            other = self.directory.thread(eid, *self._viewer(acct))
            if (other["focus"] or {}).get("state") == "ok":
                v = other
        here = "/app/post/" + urllib.parse.quote(eid)
        links = Links(self, sess, here, acct, thread=True)
        anc = "".join(render.card_html(c, links) for c in v["ancestors"])
        focus = render.card_html(v["focus"], Links(self, sess, here, acct)) if v["focus"] else ""
        n = render.tree_size(v["tree"])
        tree = render.tree_html(v["tree"], links)
        return ((f"<div class=ancestors>{anc}</div>" if anc else "") + f"<div class=focus>{focus}</div>"
                + (self._compose(sess, here, reply_to=eid, placeholder="Write a reply")
                   if (v["focus"] or {}).get("state") == "ok" else "")
                + (f"<section class=replies-section><h2 class=replies-head>{render.plural(n, 'reply', 'replies')}"
                   f"</h2><div class=tree>{tree}</div></section>" if tree else ""))

    def _quote(self, acct: Account, sess: Session, eid: str) -> str:
        v = acct.p.view(["post", eid])
        if (v["focus"] or {}).get("state") != "ok":
            v = self.directory.thread(eid, *self._viewer(acct))
        return (self._compose(sess, "/app/", quote=eid, placeholder="Add a comment")
                + f"<div class=quote>{self._card(v['focus'], sess, '/app/', nested=True, acct=acct)}</div>")

    def _media(self, acct: Account, oid: str):
        from microblog.media import sniff

        data = acct.p.blob(oid, fetch=True)  # (someone else's: fetched from their site the first time)
        raw = base64.b64decode(data) if data is not None else self.directory.blob(oid)
        if raw is None:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return 200, {"Content-Type": sniff(raw) or "application/octet-stream",
                     "Cache-Control": "private, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, raw

    def _everyone(self, acct: Account, sess: Session) -> str:
        cards = "".join(self._card(c, sess, "/app/everyone", acct=acct)
                        for c in self.directory.everyone(*self._viewer(acct)))
        return cards or "<p class=muted>Nothing here yet.</p>"

    def _person(self, acct: Account, sess: Session, ident: str) -> str:
        from coulomb.ids import parse_identity

        try:
            iid = parse_identity(ident)
        except ValueError:
            return "<p class=err>That isn't an identity.</p>"
        me = _iid(acct.identity)
        if self.directory.holds(iid):
            prof, cards = self.directory.person(iid, me)
        else:  # (someone elsewhere: what following them brought)
            app = acct.p.app
            prof, cards = app.profile_of(iid), [app.card(e) for e in app.posts_by(iid)]
        following = {f["identity"]: f for f in acct.p.following()}
        here = "/app/people/" + urllib.parse.quote(ident)
        site = next((self.host.site_url(s["name"]) for s in self.host.sites() if s["iid"] == iid), None)
        if iid == me:
            acts = ""
        elif ident in following:
            acts = self._button(sess, "unfollow", "Unfollow", here, identity=ident)
        elif site:
            acts = self._button(sess, "follow", "Follow", here, "primary", identity=ident, location=site)
        else:
            acts = ""
        if iid != me:
            acts += f" <a href='/app/messages/{urllib.parse.quote(ident)}'>Message</a>"
        where = site or (following.get(ident) or {}).get("location")
        if where:
            acts += f" <a href='{_e(where)}'>Site</a>"
        head = (f"<section class=profile><div class=who>{_avatar(prof, ident, 56)}<div><h2>{_e(prof['name'])}</h2>"
                + (f"<p class=bio>{_e(prof['bio'])}</p>" if prof["bio"] else "") + "</div></div>"
                + f"<div class=profile-acts>{acts}</div></section>")
        body = "".join(self._card(c, sess, here, acct=acct) for c in cards)
        return head + (body or "<p class=muted>No posts here.</p>")

    def _people(self, acct: Account, sess: Session) -> str:
        from coulomb.ids import identity_text

        p = acct.p
        mine = p.whoami()["identity"]
        following = {f["identity"]: f for f in p.following()}
        rows = []
        for s in sorted(self.host.sites(), key=lambda s: s["name"]):
            if not s["published"]:
                continue
            ident, url = identity_text(s["iid"]), self.host.site_url(s["name"])
            if ident == mine:
                action = "<span class=muted>you</span>"
            elif ident in following:
                action = self._button(sess, "unfollow", "Unfollow", "/app/people", identity=ident)
            else:
                action = self._button(sess, "follow", "Follow", "/app/people", identity=ident, location=url)
            msg = "" if ident == mine else f" <a href='/app/messages/{urllib.parse.quote(ident)}'>Message</a>"
            rows.append(f"<tr><td><a href='/app/people/{urllib.parse.quote(ident)}'>{_e(s['name'])}</a></td>"
                        f"<td>{action}{msg}</td></tr>")
        elsewhere = "".join(
            f"<tr><td>{_e(f['name'] or f['identity'][:16] + '…')}<br><span class=muted>{_e(f['location'])}</span>"
            f"</td><td>{self._button(sess, 'unfollow', 'Unfollow', '/app/people', identity=f['identity'])} "
            f"<a href='/app/messages/{urllib.parse.quote(f['identity'])}'>Message</a></td></tr>"
            for f in following.values() if not f["location"].startswith(self._local))
        return (f"<h2>On this server</h2><table>{''.join(rows)}</table>"
                + (f"<h2>Followed elsewhere</h2><table>{elsewhere}</table>" if elsewhere else "")
                + f"<h2>Follow someone elsewhere</h2><form method=post action=/app/follow>{self._csrf(sess)}"
                f"<input type=hidden name=back value=/app/people>"
                f"<label>Their identity <input name=identity required></label>"
                f"<label>Their site address <input name=location required placeholder=https://…></label>"
                f"<button>Follow</button></form>"
                f"<h2>You</h2><p class=muted>For people following you from an app or another server: your "
                f"identity is <code>{_e(mine)}</code> and your site is <code>{_e(p.whoami()['location'])}</code>.</p>")

    def _local_names(self) -> dict[str, str]:
        """{identity: site name} of the accounts on this server's host."""
        from coulomb.ids import identity_text

        return {identity_text(s["iid"]): s["name"] for s in self.host.sites()}

    def _messages(self, acct: Account, sess: Session) -> str:
        self._receive(acct, 3)
        convs = acct.p.conversations()
        acct.unread = sum(1 for c in convs if c["unread"])
        local = self._local_names()
        rows = "".join(
            f"<tr><td><a href='/app/messages/{urllib.parse.quote(c['identity'])}'>"
            f"{_e(_who(c['name'], c['identity'], local))}</a>{' <b class=dot>●</b>' if c['unread'] else ''}"
            f"{' <span class=muted>(request)</span>' if c.get('request') else ''}</td>"
            f"<td class=muted>{_e(_short(c['last']))}</td><td class=muted>{_when(c['at'])}</td></tr>"
            for c in convs)
        return (f"<table>{rows}</table>" if rows else
                "<p class=muted>No conversations yet. Start one from People.</p>")

    def _conversation(self, acct: Account, sess: Session, who: str) -> str:
        self._receive(acct, 3)
        p = acct.p
        msgs = p.conversation(who)
        convs = p.conversations()
        local = self._local_names()
        name = _who(next((c["name"] for c in convs if c["identity"] == who), ""), who, local)
        follow = ""
        if who in local and who != acct.identity and who not in {f["identity"] for f in p.following()}:
            follow = self._button(sess, "follow", f"Follow {esc(local[who])}", "/app/messages/" + urllib.parse.quote(who),
                                  identity=who, location=self.host.site_url(local[who]))
        if msgs:
            p.mark_read(who)
            acct.unread = sum(1 for c in convs if c["unread"] and c["identity"] != who)
        out = []
        for m in msgs:
            if "notice" in m:
                out.append(f"<div class='msg notice'>{_e(m['notice'])}</div>")
            else:
                text = "<i>deleted</i>" if m.get("deleted") else _body(m.get("text") or "")
                out.append(f"<div class='msg{' mine' if m.get('mine') else ''}'>{text}"
                           f"<div class=meta>{_when(m['at'])}{' · edited' if m.get('edited') else ''}</div></div>")
        here = "/app/messages/" + urllib.parse.quote(who)
        return (f"<h2>{_e(name)}</h2>{follow}<div class=thread>{''.join(out) or '<p class=muted>No messages yet.</p>'}"
                f"</div><form method=post action=/app/send class=compose>{self._csrf(sess)}"
                f"<input type=hidden name=identity value='{_e(who)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<textarea name=text rows=2 required placeholder='Message (end-to-end encrypted)'></textarea>"
                f"<button>Send</button></form>")

    def _devices(self, acct: Account, sess: Session) -> tuple[str, bool]:
        from . import qr

        p = acct.p
        rows = "".join(
            f"<tr><td>{_e(d['label'] or 'device')}{' <span class=muted>(this one: the web)</span>' if d['this'] else ''}"
            f"</td><td class=muted>{'publishes' if d['publisher'] else ''}{'' if d['active'] else ' · removed'}</td>"
            f"<td class=muted>{_when(d['at'])}</td></tr>" for d in p.devices())
        out = f"<h2>Your devices</h2><table>{rows}</table><h2>Add a device</h2>"
        if sess.pairing is None:
            return out + (
                "<p>Use Coulomb on your phone or computer too: make a code here, then in the app's setup "
                "choose <i>Join my identity from another device</i> and scan it (or paste its text).</p>"
                f"<form method=post action=/app/devices/code>{self._csrf(sess)}"
                "<input type=hidden name=back value=/app/devices>"
                "<label class=check><input type=checkbox name=admin value=1> It may manage devices too (admin)"
                "</label><label class=check><input type=checkbox name=history value=1> It may read message history "
                "from before</label><button>Make a code</button></form>") + self._password_form(sess), False
        code = sess.pairing["code"]
        reqs = [r for r in p.device_requests() if r["id"] == sess.pairing["id"]]
        png = base64.b64encode(qr.png(qr.encode(code.upper()), scale=4)).decode()
        out += ("<p>On the new device: setup → <i>Join my identity from another device</i> → <i>Scan the code</i>. "
                "The code works once, for an hour; it holds what's needed to publish your site, so show it only "
                "to your own devices.</p>"
                f"<img class=qr src='data:image/png;base64,{png}' alt='add-device code'>"
                f"<details><summary>The code as text</summary><textarea readonly rows=4>{_e(code)}</textarea>"
                "</details>")
        if not reqs:
            out += "<p class=muted>Waiting for the new device… (this page checks by itself)</p>"
        for r in reqs:
            approve = self._button(sess, "devices/approve", "They match: add it", "/app/devices", "primary",
                                   pair_id=r["id"], request=r["request"])
            out += (f"<div class=request><p><b>{_e(r['label'])}</b> asks to join. Check that the new device shows "
                    f"the same:</p><p class=check-words>{_e(r['words'])}</p><p class=emoji>{_e(r['emoji'])}</p>"
                    f"{approve}</div>")
        out += self._button(sess, "devices/cancel", "Cancel the code", "/app/devices")
        return out + self._password_form(sess), not reqs

    def _password_form(self, sess: Session) -> str:
        return ("<h2>Password</h2><form method=post action=/app/password>"
                f"{self._csrf(sess)}<input type=hidden name=back value=/app/devices>"
                f"<input type=text name=name value='{_e(sess.name)}' autocomplete=username hidden>"
                "<label>Current password <input name=old type=password autocomplete=current-password required>"
                "</label><label>New password <input name=new type=password minlength=8 "
                "autocomplete=new-password required></label><button>Change password</button></form>")

    def _change_password(self, acct: Account, sess: Session, form: dict) -> str:
        """A new password; every other sign-in of the account ends (someone
        who knew the old one is out)."""
        acct.client.change_passphrase(form.get("old", ""), form.get("new", ""))
        with self.lock:
            for t, s in list(self.sessions.items()):
                if s.name == sess.name and t != sess.token:
                    del self.sessions[t]
        mine = self._session_file(sess.token)
        for f in (self.base / "_sessions").glob("*.json"):
            try:
                if f != mine and json.loads(f.read_text())["name"] == sess.name:
                    f.unlink()
            except (OSError, ValueError, KeyError):
                pass
        return "Password changed."

    # --- HTML -------------------------------------------------------------------------------

    def _followable(self, location: str) -> str:
        loc = location.strip()
        if not loc.startswith(self._local) and not self._reachable(loc if loc.endswith("/") else loc + "/"):
            raise ValueError("That address can't be followed from here.")
        return loc

    def _csrf(self, sess: Session) -> str:
        return f"<input type=hidden name=csrf value='{sess.csrf}'>"

    def _button(self, sess: Session, action: str, label: str, back: str, cls: str = "quiet", tip: str = "",
                **fields) -> str:
        """A one-button form. `label` is HTML (escape what's not yours)."""
        title = f" title='{_e(tip)}'" if tip else ""
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in fields.items())
        return (f"<form method=post action=/app/{action} class=inline>{self._csrf(sess)}{hidden}"
                f"<input type=hidden name=back value='{_e(back)}'><button class='{cls}'{title}>{label}</button></form>")

    def _welcome(self, error: str = "", signup: dict | None = None, fixed: bool = False,
                 signup_form: bool | None = None) -> str:
        """Sign in, and sign up: open, or with an invite link's code."""
        f = signup or {}
        code = f.get("code", "")
        if signup_form is None:
            signup_form = bool(code) or self.host.open_signup
        name_in = (f"<label>Site name <input name=name value='{_e(f.get('name', ''))}' readonly></label>" if fixed
                   else f"<label>Site name <input name=name value='{_e(f.get('name', ''))}' "
                   "pattern='[a-z0-9\\-]{1,32}' autocapitalize=none placeholder='a-z, 0-9 and -' required></label>")
        signup_html = (
            "<form method=post action=/app/signup><h2>Sign up</h2>"
            + (f"<input type=hidden name=code value='{_e(code)}'>" if code else "") + name_in
            + f"<label>Display name <input name=display value='{_e(f.get('display', ''))}'></label>"
            "<label>Password <input name=password type=password minlength=8 autocomplete=new-password "
            "required></label>"
            "<p class=muted>The password also locks your keys: it can't be reset.</p><button>Sign up</button></form>"
        ) if signup_form else ""
        return ((f"<p class=err>{_e(error)}</p>" if error else "")
                + "<p>A Coulomb server for trying things out: your own site, posts and messages, from the "
                "browser. (Whoever runs this server can act as you while you're signed in: the app keeps your "
                "keys on your own devices instead, and you can move to it later.)</p>"
                "<div class=two><form method=post action=/app/login><h2>Sign in</h2>"
                "<label>Site name <input name=name autocomplete=username autocapitalize=none required></label>"
                "<label>Password <input name=password type=password autocomplete=current-password required>"
                "</label><button>Sign in</button></form>"
                + signup_html + "</div>")

    def _page(self, sess: Session | None, title: str, body: str, refresh: int | None = None):
        flash = ""
        if sess is not None and sess.flash:
            kind, msg = sess.flash
            sess.flash = None
            flash = f"<p class='flash {kind}'>{_e(msg)}</p>"
        acct = self.accounts.get(sess.name) if sess is not None else None
        if acct is not None:
            unread = f" <b class=dot>{acct.unread}</b>" if acct.unread else ""
            name = acct.about.get("name") or sess.name
            site = f" · <a href='{_e(acct.site)}'>your site</a>" if acct.site else ""
            header = (f"<header class=site><div class=who>{_avatar(acct.about, acct.identity, 56)}<div><h1>"
                      f"<a href=/app/>{_e(name)}</a></h1><p class=bio>{_e(sess.name)}{site}</p></div></div>"
                      f"<nav class=site><a href=/app/>Home</a><a href=/app/everyone>Everyone</a>"
                      f"<a href=/app/people>People</a>"
                      f"<a href=/app/messages>Messages{unread}</a><a href=/app/devices>Devices</a>"
                      f"<span class=end>{self._button(sess, 'logout', 'Sign out', '/app/')}</span></nav></header>")
        else:
            header = "<header class=site><div class=who><div><h1><a href=/app/>Coulomb</a></h1></div></div></header>"
        meta = f"<meta http-equiv=refresh content={refresh}>" if refresh else ""
        page = (f"<!doctype html><html lang=en><head><meta charset=utf-8>{meta}"
                f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{_e(title)} · Coulomb"
                f"</title><link rel=stylesheet href=/app/style.css><script src=/app/emoji.js defer></script></head><body>{header}<main>{flash}{body}</main>"
                f"</body></html>")
        return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                     "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
                     "Referrer-Policy": "same-origin",
                     "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; "
                     "connect-src 'self'; img-src 'self' data:; "
                     "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"}, page.encode()


class Links(render.Links):
    """Cards on the web front end: links within /app/, images through
    /app/media/, and buttons (reply, react, repost, quote, delete). `thread`:
    on a thread page, where each card can be replied to in place."""

    def __init__(self, web: Web, sess: Session, back: str, acct: Account | None = None, thread: bool = False):
        self.web, self.sess, self.back, self.acct, self.thread = web, sess, back, acct, thread

    def _here(self, c: dict) -> str:
        return f"{self.back}#p-{c['id']}"

    def post(self, cid):
        return "/app/post/" + urllib.parse.quote(cid)

    def person(self, c):
        return "/app/people/" + urllib.parse.quote(c["owner"])

    def tag_href(self, c):
        from microblog.views import tag_slug

        site = self.acct.site if self.acct else ""
        return (lambda t: f"{site}tag/{tag_slug(t)}.html") if c.get("mine") and site else None

    def image(self, c, emb):
        return "/app/media/" + urllib.parse.quote(emb["id"])

    def avatar(self, c):
        return _avatar(c, c["owner"], 40)

    def reaction(self, c, key, n, mine):
        return self.web._button(self.sess, "react", f"{esc(key)} {n}", self._here(c), "chip mine" if mine else "chip",
                                tip="Take back your " + key if mine else "React with " + key,
                                id=c["id"], key=key, on="" if mine else "1")

    def add_reaction(self, c):
        csrf = self.web._csrf(self.sess)
        hidden = (f"{csrf}<input type=hidden name=id value='{_e(c['id'])}'><input type=hidden name=on value=1>"
                  f"<input type=hidden name=back value='{_e(self._here(c))}'>")
        recent = self.acct.recent if self.acct else []
        quick = [*recent, *(k for k in render.REACTIONS if k not in recent)][:len(render.REACTIONS)]
        picks = "".join(f"<button class=quiet name=key value='{_e(k)}' title='React with {_e(k)}'>{_e(k)}</button>"
                        for k in quick)
        more = f"/app/emoji/{urllib.parse.quote(c['id'])}?" + urllib.parse.urlencode({"back": self._here(c)})
        return (f"<details class=add-react><summary title='Add a reaction'>☺ +</summary><div class=palette>"
                f"<form method=post action=/app/react>{hidden}{picks}</form>"
                f"<form method=post action=/app/react class=custom>{hidden}"
                f"<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>React</button><div class=candidates data-limit=24></div></form>"
                f"<a class=more-emoji href='{_e(more)}'>All emoji…</a></div></details>")

    def actions(self, c, tree):
        n = c.get("counts") or {}
        cid, sess, here = c["id"], self.sess, self._here(c)
        if self.thread:
            acts = [(f"<details class=reply-box><summary>Reply</summary>"
                     f"<form method=post action=/app/post class=compose>{self.web._csrf(sess)}"
                     f"<input type=hidden name=reply_to value='{_e(cid)}'>"
                     f"<input type=hidden name=back value='{_e(here)}'>"
                     f"<textarea name=text rows=2 required placeholder='Reply to {_e(c['name'])}'></textarea>"
                     f"<button>Reply</button></form></details>")]
        else:
            k = render.replies(c)
            label = render.plural(k, "reply", "replies") if k else "Reply"
            acts = [f"<a href='{self.post(cid)}'>{label}</a>"]
        acts.append(self.web._button(sess, "unrepost" if c.get("reposted") else "repost",
                                     ("Reposted" if c.get("reposted") else "Repost") + _n(n.get("repost")), here,
                                     id=cid))
        acts.append(f"<a href='/app/quote/{urllib.parse.quote(cid)}'>Quote</a>")
        if c.get("mine"):
            acts.append(self.web._button(sess, "delete", "Delete", self.back, id=cid))
        if c.get("url"):
            acts.append(f"<a href='{_e(c['url'])}'>on the site</a>")
        return f"<div class=acts>{''.join(acts)}</div>"


def _avatar(c: dict, identity: str, size: int) -> str:
    """Someone's picture if this server holds it, else their identicon."""
    from coulomb.ids import parse_identity

    if c.get("avatar"):
        return (f"<img class=avatar src='/app/media/{urllib.parse.quote(c['avatar'])}' width={size} height={size} "
                f"alt=''>")
    try:
        return identicon(parse_identity(identity), size)
    except ValueError:
        return ""


def _reaction(form: dict) -> str:
    key = (form.get("key") or form.get("custom") or "").strip()
    if not key:
        raise ValueError("choose a reaction")
    return key


def _multipart(ctype: str, body: bytes) -> tuple[dict, list]:
    """(fields, [(field, filename, bytes)]) of a multipart/form-data body."""
    from email import policy
    from email.parser import BytesParser

    msg = BytesParser(policy=policy.HTTP).parsebytes(
        b"MIME-Version: 1.0\r\nContent-Type: " + ctype.encode("latin-1") + b"\r\n\r\n" + body)
    form, files = {}, []
    if not msg.is_multipart():
        return form, files
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        data = part.get_payload(decode=True) or b""
        fname = part.get_filename()
        if fname is not None:
            if data:
                files.append((name, fname, data))
        else:
            form[name] = data.decode("utf-8", "replace")
    return form, files


def _who(name: str, identity: str, local: dict) -> str:
    """A name to show: theirs if we know it, else their site's name here,
    else the start of their identity."""
    if name and name != identity[:12] + "…":  # (the app's stand-in for an unknown name)
        return name
    return local.get(identity) or identity[:16] + "…"


_SAFE_BACK = re.compile(r"^/app/[A-Za-z0-9._~!$&'()*+,;=:@%/?#-]*$")


def _iid(identity: str) -> bytes:
    from coulomb.ids import parse_identity

    return parse_identity(identity)


def _unb32(code: str) -> bytes | None:
    from coulomb.ids import unb32

    try:
        return unb32(code)
    except ValueError:
        return None


def _back(form: dict) -> str:
    """Where a form returns to: only our own pages (no other site, no line
    breaks into the headers, no "..")."""
    b = form.get("back") or "/app/"
    path = b.split("?")[0].split("#")[0]
    ok = _SAFE_BACK.match(b) and "//" not in path and not any(
        seg in ("..", ".") for seg in urllib.parse.unquote(path).split("/"))
    return b if ok else "/app/"


def _same_origin(headers: dict, public: str) -> bool:
    """A form posted from our own pages: browsers name the page's origin
    (no header: not a browser -- curl, tests -- and so no one's cookies).
    Ours is the public address, or the Host asked for (a proxy may change it)."""
    origin = headers.get("origin")
    if origin is None:
        return headers.get("sec-fetch-site") in (None, "same-origin", "none")
    o, p = urllib.parse.urlsplit(origin), urllib.parse.urlsplit(public)
    return origin != "null" and ((o.scheme, o.netloc) == (p.scheme, p.netloc) or o.netloc == headers.get("host"))


def _text(form: dict, key: str) -> str:
    return form.get(key, "").replace("\r\n", "\n")


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _body(text: str) -> str:
    return _e(text).replace("\n", "<br>")


def _n(k) -> str:
    return f" {k}" if k else ""


def _short(text: str, n: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _when(ms) -> str:
    return render.when(ms or 0)


def _ago(t: float) -> str:
    if not t:
        return "fetching…"
    s = int(time.time() - t)
    return "updated just now" if s < 10 else f"updated {s}s ago" if s < 120 else f"updated {s // 60} min ago"


def default_dir(dev: str | None) -> str:
    return str(Path(dev) / "web") if dev else os.path.abspath("web-accounts")


@functools.cache
def _emoji_json() -> bytes:
    from microblog import emoji

    return json.dumps([[e, name, 1 if t else 0] for g in emoji.GROUPS for e, name, t in g["items"]],
                      ensure_ascii=False, separators=(",", ":")).encode()


STATIC = {  # (public: needs no session)
    "/app/style.css": lambda: ("text/css; charset=utf-8", STYLE),
    "/app/emoji.js": lambda: ("text/javascript; charset=utf-8", SCRIPT),
    "/app/emoji.json": lambda: ("application/json", _emoji_json()),
}
SCRIPT = (Path(__file__).parent / "emoji.js").read_bytes()
STYLE = (render.CSS + render.APP_CSS + "main h2{font-size:1.05rem;margin:1.2rem 0 .4rem}"
         "main>h2:first-child{margin-top:.8rem}" + render.PICKER_CSS).encode()
