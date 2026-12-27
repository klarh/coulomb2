"""The web front end with no server (design C.L.8): the same pages as
`hosted` (its shell, `web_social`, `web_chat`, `web_gallery`), drawn in the browser by
this browser's own device, which holds every key and publishes the site
itself. A static host (GitHub Pages) serves the files; nothing else runs
anywhere.

    web = StaticWeb(Client(base))           # in a worker (static_worker), over IndexedDB
                                             # (apps=("social", "chat"): no gallery; the build's --apps)
    status, headers, body = web.handle("GET", "/app/", b"", {})
    web.tick()                               # every few seconds: sync, publish what's pending

The page's script (static.js) answers its own requests under the app's
folder with `handle`, as if a server had: the paths are /app/... here
whatever folder the files are in. One account: the identity this browser
was set up with (create, join from another device, recover), locked by a
passphrase until it's given.
"""

from __future__ import annotations

import re
import sys
import time
import urllib.parse
from concurrent.futures import Future

from .controller import Client, Locked
from .hosted import (
    HTML_HEADERS,
    STATIC,
    Account,
    Session,
    Web,
    current_part,
    current_path,
)
from .page_shell import _Host
from .web_chat import Chat
from .web_gallery import Gallery
from .web_social import Social
from .webpage import (
    SETTINGS,
    Part,
    _back,
    _e,
    _multipart,
    _when,
    button,
    copyable,
    csrf,
    person_card,
    reader_zone,
    zone,
)

SYNC_EVERY_S = 20  # a page open: fetch what's new this often
IDLE_SYNC_S = 120  # (the tab hidden: the browser slows the worker anyway)
RETRY_S = (5, 300)  # publishing that failed: tried again after this, doubling
WAIT_EVERY_S = 30  # joining: the grant looked for this often (API calls; "Check now" looks at once)
UPDATE_S = 600  # how often a running copy looks at its site's version.json for a new bundle
BATCH_S = (10, 60)  # changes published once quiet this long, or once the first has waited this long
                    # (each publish to GitHub is a commit and a Pages build: a few posts, one of each)


class _InlinePool:
    """An account's "thread": a browser worker has one, so things run in place."""

    @staticmethod
    def submit(fn, *a, **kw) -> Future:
        f: Future = Future()
        try:
            f.set_result(fn(*a, **kw))
        except BaseException as e:  # noqa: BLE001 -- handed to whoever waits
            f.set_exception(e)
        return f

    def shutdown(self, wait: bool = False):
        pass


class _Account(Account):
    def __init__(self, client: Client, pid: str):
        super().__init__("me")
        self.pool.shutdown(wait=False)
        self.pool = _InlinePool()
        self.client, self.pid = client, pid

    @staticmethod
    def run(fn, *args):
        return fn(*args)

    def publish_soon(self, delay: float):
        """Saved; the worker's next tick publishes it (with whatever else is saved by then, in one
        commit), so a page comes back without waiting on GitHub."""

    def publishing(self) -> bool:
        return False


class _NoAdmin:
    """No server, no moderators: nothing withheld, no notices."""

    def page(self, *a):
        return None

    def actions(self, *a) -> dict:
        return {}

    def notices(self, *a) -> list:
        return []

    def staff(self, *a) -> bool:
        return False

    def unseen(self, *a) -> int:
        return 0

    def suspension(self, *a):
        return None


class Publish(Part):
    """Where the site goes (the destinations) and how publishing stands."""

    name = "publish"

    def settings(self, acct, sess):
        return [("publish", "Publishing", self._page)]

    def page(self, parts, arg, acct, sess, query):
        if parts[0] != "publish":
            return None
        return 303, {"Location": "/app/settings/publish"}, b""

    def actions(self, acct, sess, form, files) -> dict:
        p = acct.p
        return {
            "publish/now": (lambda: p.flush()["summary"], None),
            "publish/add": (lambda: p.add_destination(_github(form)) and None, "Added."),
            "publish/remove": (lambda: p.remove_destination(form["id"]), "Removed."),
            "publish/home": (lambda: p.update_destination(form["id"], {"home": True}), "Saved."),
            "app/check": (lambda: self._check(), None),
            "app/update": (lambda: self._update(acct, form),
                           "Updated. Reload the app in a minute or two, once GitHub has put it up."),
        }

    # --- this app: its version, and updating it from where it came from ---------------------

    def _mine(self) -> dict:
        """This copy's version.json (nothing: not a copy that says what it is)."""
        from .deploy import manifest_of
        from .static_build import MANIFEST

        return manifest_of(self.web.fetch_url(self.web.here + MANIFEST)) if self.web.here else {}

    def _check(self):
        from .deploy import DeployError, manifest_of
        from .static_build import MANIFEST

        source = self._mine().get("source")
        if not source:
            raise DeployError("this copy doesn't say where it's updated from")
        self.latest = manifest_of(self.web.fetch_url(source + MANIFEST))
        if not self.latest.get("version"):
            raise DeployError(f"no copy of the app at {source}")

    def _token(self, acct, repo: str) -> str:
        """The token of a GitHub destination of the same account as the app's repository."""
        owner = repo.split("/", 1)[0].lower()
        secrets = acct.p.secrets()
        for d in acct.p.destinations():
            if d["kind"] == "github" and d["repo"].split("/", 1)[0].lower() == owner:
                token = (secrets.get(d["id"]) or {}).get("token")
                if token:
                    return token
        return ""

    def _repo(self, mine: dict) -> str | None:
        """The repository this copy is in: as its last update wrote, else its github.io address's."""
        from .deploy import repo_of, site_of

        return mine.get("repo") or repo_of(site_of(self.web.here))

    def _update(self, acct, form: dict):
        from .deploy import DeployError, GitHub, fetch_app

        mine = self._mine()
        repo = self._repo(mine) or form.get("repo", "").strip()
        if not mine.get("source"):
            raise DeployError("this copy doesn't say where it's updated from")
        if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repo):
            raise DeployError("the repository this copy is in (you/app)")
        self.web._doing("Reading the new version")
        shared, source = fetch_app(mine["source"], self.web.fetch_url,
                                   lambda i, n: self.web.step(self.web._label, i, n))
        self.web._doing(f"Writing it to {repo}")
        token = form.get("token", "").strip() or self._token(acct, repo)
        GitHub(token, self.web.client.github_request).update(repo, shared, source, mine.get("branch"),
                                                              built=(self.latest or {}).get("built"))
        self.latest = None

    def _app(self, sess) -> str:
        mine = self._mine()
        if not mine.get("version"):
            return ""
        here, latest = "/app/settings/publish", getattr(self, "latest", None)
        out = (f"<h2>This app</h2><p>Version {_e(mine['version'][:8])}"
               + (f", from {_e(mine['source'])}" if mine.get("source") else "") + "</p>"
               "<p><button type=button data-reload-app>Reload the app</button></p>")
        if not mine.get("source"):
            return out
        repo = self._repo(mine)
        from .static_build import newer

        if latest and (latest.get("version") == mine["version"] or newer(mine, latest)):
            return out + "<p class=muted>Up to date.</p>" + button(sess, "app/check", "Check again", here)
        if latest:
            ask = ("" if repo else "<label>Its repository <input name=repo placeholder=you/app required></label>") \
                + ("" if repo and self._token(self.web.accounts["me"], repo) else
                   "<label>Token <input name=token type=password autocomplete=off required></label>")
            return (out + f"<p>Version {_e(latest['version'][:8])} is there.</p>"
                    f"<form method=post action=/app/app/update>{csrf(sess)}<input type=hidden name=back value={here}>"
                    f"{ask}<button class=primary>Update{' ' + _e(repo) if repo else ''}</button></form>")
        return out + button(sess, "app/check", "Check for updates", here)

    def _page(self, acct, sess) -> str:
        st = acct.p.status()
        rows = "".join(
            f"<tr><td>{_e(r['label'])}{' <span class=muted>· home</span>' if r['home'] else ''}<br>"
            f"<span class=muted>{_e(r['error']) if r['error'] else 'published ' + _when(r['last_ok']) if r['last_ok'] else ''}"
            f"</span></td><td>"
            + ("" if r["home"] else button(sess, "publish/home", "Make home", "/app/settings/publish", id=r["id"])
               + button(sess, "publish/remove", "Remove", "/app/settings/publish", id=r["id"],
                        confirm="Stop publishing here?"))
            + "</td></tr>" for r in st["destinations"])
        return (f"<h2>Publishing</h2><p>{_e(st['summary'])}</p>"
                + (f"<table>{rows}</table>" if rows else "")
                + button(sess, "publish/now", "Publish now", "/app/settings/publish", "primary")
                + _github_form(sess, "/app/publish/add", "Add a GitHub repository", "Add", list_it=True)
                + self._app(sess))


def _github(form: dict) -> dict:
    """A GitHub destination from a form (repo, branch, token, site address)."""
    return {"kind": "github", "repo": form.get("repo", ""), "branch": form.get("branch") or "main",
            "token": form.get("token", ""), "location": form.get("location", ""),
            "list": form.get("list") == "1"}


def _github_form(sess, action: str, title: str, label: str, list_it: bool = False, inner: bool = False,
                 values: dict | None = None) -> str:
    req = "" if inner else " required"  # (setup: an invite may be given instead)
    v = {k: f" value='{_e(x)}'" for k, x in (values or {}).items() if x}
    fields = (f"<label>Repository <input name=repo placeholder=you/you.github.io{v.get('repo', '')}{req}></label>"
              "<label>Branch <input name=branch placeholder=main></label>"
              f"<label>Token <input name=token type=password autocomplete=off{req}></label>"
              "<label>Site address <input name=location placeholder=https://you.github.io/"
              f"{v.get('location', '')}></label>"
              + ("<label class=check><input type=checkbox name=list value=1> Also one of my site's addresses"
                 "</label>" if list_it else ""))
    if inner:
        return f"<fieldset><legend>{title}</legend>{fields}</fieldset>"
    return (f"<h2>{title}</h2><form method=post action={action}>{csrf(sess)}"
            f"<input type=hidden name=back value=/app/settings/publish>{fields}<button>{label}</button></form>")


APPS = ("social", "chat", "gallery")  # (the parts a static app can have; social and chat always)


class _NoStandIn:
    @staticmethod
    def on(name) -> bool:
        return False

    @staticmethod
    def kept(name, keys):
        return keys

    @staticmethod
    def pending(name):
        return None


class _NoNotifier:
    """(No Web Push here: nothing runs to send one while the app is closed.)"""

    def synced(self, acct):
        pass

    def what(self, acct) -> dict:
        return {}

    def section(self, acct, sess) -> str:
        return ""


class _NoForgot:
    @staticmethod
    def pending(name):
        return None


def _handle_fetch(url: str, most: int) -> bytes | None:
    """(A handle's file, fetched by the browser: https only, small.)"""
    from coulomb.transport import http_request

    if not url.startswith("https://"):
        return None
    try:
        status, data = http_request("GET", url, {}, timeout=10)
    except Exception:  # noqa: BLE001 -- not answering: not checked out
        return None
    return data if status == 200 and len(data) <= most else None


def _short(bundle: str) -> str:
    return bundle.removeprefix("coulomb-").removesuffix(".zip")[:8]


def _iso(t: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(t, datetime.UTC).isoformat()


class StaticWeb(Web):
    settings_tabs = tuple(t for t in SETTINGS if t[0] not in ("archive", "limits"))  # (a server's: moving, its limits)
    def __init__(self, client: Client, apps=APPS, here: str | None = None, bundle: str | None = None):
        # (none of the server's: no accounts directory, sessions, content host, moderation)
        self.bundle = bundle  # (the running Python's file: coulomb-<hash>.zip)
        self._site_bundle: tuple[float, str | None] = (0.0, None)
        self.client, self.base, self.public = client, client.base, "/"
        from .server_text import ServerText

        self.text = ServerText("/")  # (no operator's words here: the server's pages say them)
        self.roles, self.devices, self.sessions, self.failures = {}, {}, {}, {}
        self.browser_device, self.aggregator, self._local, self.secure = False, None, (), True
        self.host = _Host("")
        self.html_headers = dict(HTML_HEADERS)
        self.publish_delay = 0.0  # (an action's changes: saved, and published by the next tick)
        self._done_ids: dict = {}
        self.fetcher, self.net = client.fetcher, client.service_net
        self.admin = _NoAdmin()
        self.stand, self.standin_offer = _NoStandIn(), "off"  # (no server to stand in)
        self.forgot = _NoForgot()  # (nor to ask)
        self.notifier = _NoNotifier()
        from coulomb.handles import Checker

        self.handles = Checker(_handle_fetch)  # (a domain of one's own: its file checked from here)
        from .hosted import UNCHECKED

        self.unchecked = UNCHECKED
        self.unchecked_staff_fades, self._holds, self._made_here = False, {}, {}
        import threading

        self.lock = threading.Lock()
        social = Social.__new__(Social)  # (no directory of everyone here: what's followed is what's read)
        Part.__init__(social, self)
        social.engine, social.directory = None, None
        self.parts = [social, Chat(self)]
        if "gallery" in apps:  # (its own picture posts and pages at gallery/, in the account's app)
            import gallery

            self.parts.append(Gallery(self))
            if gallery.Gallery not in client.parts:
                client.parts.append(gallery.Gallery)
        self.parts.append(Publish(self))
        self.sync_every, self.idle_every = SYNC_EVERY_S, IDLE_SYNC_S
        from coulomb.services import HttpNet

        from .relays import Relays

        # (the head relays carrying whom it follows: read while a page is open; no wake-ups here)
        self.relays = Relays(self.net or HttpNet(timeout=10), self.fetcher, None, every=(SYNC_EVERY_S, IDLE_SYNC_S))
        self.accounts: dict[str, Account] = {}
        self.sess = Session("me", "static", b"")
        self.joining: dict | None = None  # (join_with_code's answer, shown until the grant comes)
        self.joined = False  # (just granted: the waiting page is told once)
        self.retry_at, self.backoff = 0.0, RETRY_S[0]
        self.batch_quiet, self.batch_most = BATCH_S
        self._changes: tuple | None = None  # (journal top, last change seen at, first pending at)
        self.here = here  # (this app's folder's address: its own files, to update it)
        self._source_url: str | None = None
        self.moved: str | None = None  # (a copy that moved into its site's app/ at Start: its address)
        self.step = lambda text, done=None, total=None: None  # (what a long request is doing: static_worker)
        self._label = ""
        from coulomb import transport

        transport.PROGRESS = lambda done, total: self.step(self._label, done, total)

    def _recovery_forms(self, acct, sess) -> str:
        """Lost the recovery key: this browser holds the controller, so it makes a new one (C.P.7),
        with the passphrase."""
        if not acct.p.whoami()["controller"]:
            return ""
        return ("<h2>Lost your recovery key?</h2><p class=muted>This browser makes you a new one. Others see "
                "that it wasn't made with your old key, until they trust it. Your old key, if it turns up, "
                "undoes this.</p><form method=post action=/app/devices/self-recover "
                f"data-confirm='Make a new recovery key without the old one?'>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/sign-in>"
                "<label>Passphrase <input name=old type=password autocomplete=current-password required></label>"
                "<button class=danger>Make a new recovery key</button></form>")

    def _password_ok(self, acct, sess, form) -> None:
        """The passphrase again (not a server's password: there's none)."""
        import hmac

        from .secrets import PassphraseMaster, SecretsError

        try:
            got = PassphraseMaster(self.client.base, form.get("old", "")).load()
        except SecretsError:
            got = None
        if not hmac.compare_digest(got or b"", self.client.master_key()):
            raise ValueError("The passphrase isn't right.")

    # --- the account ------------------------------------------------------------------------

    def state(self) -> str:
        """"new" (no identity here), "locked" (the passphrase first), "waiting" (joined, the grant
        not here yet) or "ready"."""
        st = self.client.overview()
        if st["state"] != "ready":
            return st["state"]
        acct = self._account(st["active"])
        return "ready" if acct.p.state() == "ready" else "waiting"

    def _account(self, pid: str) -> Account:
        acct = self.accounts.get("me")
        if acct is None or acct.pid != pid:
            acct = self.accounts["me"] = _Account(self.client, pid)
            if acct.p.state() == "ready":
                self._about(acct)
        return acct

    def _about(self, acct: Account):
        me = acct.p.whoami()
        acct.identity, acct.site = me["identity"], me["location"]
        acct.about = acct.p.about()

    def _reindex(self, acct: Account):
        """(After a sync.) Whom it follows, for the relays carrying them."""
        from coulomb.sync import subscriptions

        store = acct.p.repo.store
        self.relays.set_follows("me", {iid: list(sub["locations"]) for iid, sub in subscriptions(store).items()},
                                store.authority)

    def tick(self, now: float | None = None) -> dict:
        """Background work, every few seconds: fetch what's new when it's due,
        publish what's pending (retrying with backoff). {"wrote": something
        changed on disk, "synced": how many new}."""
        now = time.time() if now is None else now
        if self.bundle and self.here:  # (a new copy on the site: open pages are told, app.js)
            self._site_now(UPDATE_S)
        st = self.state()
        if st == "waiting":  # (the grant arrives with a sync: then the device is set up)
            acct = self.accounts["me"]
            if now - (getattr(acct, "checked", None) or 0.0) < WAIT_EVERY_S:
                return {"wrote": False, "synced": 0}
            was = getattr(acct, "sync_error", None)
            try:
                acct.p.check_grant()
                acct.sync_error = None
            except Exception as e:  # noqa: BLE001 -- shown on the page, tried again
                acct.sync_error = str(e) or type(e).__name__
            acct.checked = now
            if acct.sync_error != was:
                self.joined = True  # (the waiting page shows what went wrong, or that it's gone: it reloads)
            if acct.p.state() == "ready":
                self.joining = None
                self.joined = True  # (the waiting page's next ask says so: it reloads)
                self._about(acct)
            return {"wrote": True, "synced": 0}
        if st != "ready":
            return {"wrote": False, "synced": 0}
        acct = self.accounts["me"]
        active = now - acct.seen < 60
        for url in self.relays.due(active, now):
            if self.relays.read(url, now):
                acct.woken = True  # (someone followed published: fetched now, not at the next poll)
        every = self.sync_every if active else self.idle_every
        if acct.woken or now - acct.synced >= every:
            acct.woken = False
            return {"wrote": True, "synced": self._sync(acct)}
        if now >= self.retry_at and acct.p.status()["pending"] and self._batched(acct, now):
            got = acct.p.flush()
            self._changes = None
            if got["pending"] and got["retry"]:
                self.retry_at, self.backoff = now + self.backoff, min(RETRY_S[1], self.backoff * 2)
            else:
                self.retry_at, self.backoff = 0.0, RETRY_S[0]
            return {"wrote": True, "synced": 0}
        return {"wrote": False, "synced": 0}

    def _batched(self, acct, now: float) -> bool:
        """Whether what's pending is due out (BATCH_S): no change for `batch_quiet` seconds, or the
        first unpublished one `batch_most` seconds old."""
        top = acct.p.repo.store.q1("SELECT MAX(seq) FROM journal")[0] or 0
        was = self._changes
        if was is None:
            self._changes = was = (top, now, now)
        elif was[0] != top:
            self._changes = was = (top, now, was[2])
        return now - was[1] >= self.batch_quiet or now - was[2] >= self.batch_most

    # --- requests ---------------------------------------------------------------------------

    def handle(self, method: str, path: str, body: bytes, headers: dict) -> tuple[int, dict, bytes]:
        headers = {k.lower(): v for k, v in headers.items()}
        path, _, qs = path.partition("?")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items() if not k.startswith("_")}
        if headers.get("x-part"):
            query["_part"] = headers["x-part"]
            if headers.get("x-from"):
                query["_from"] = headers["x-from"]
        current_part.set(query.get("_part") or "")
        current_path.set(path)
        reader_zone.set(zone(headers.get("x-tz")))
        if path in STATIC and method in ("GET", "HEAD"):
            ctype, data = STATIC[path]()
            return 200, {"Content-Type": ctype}, data
        if not path.startswith("/app"):
            return 404, {"Content-Type": "text/plain"}, b"not found"
        route = path[len("/app/"):].strip("/")
        form: dict = {}
        files: list = []
        sess = self.sess
        if method == "POST":
            ctype = headers.get("content-type", "")
            if ctype.startswith("multipart/form-data"):
                form, files = _multipart(ctype, body)
            else:
                form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                                                   keep_blank_values=True).items()}
            if form.get("csrf") != sess.csrf:
                return 403, {"Content-Type": "text/plain"}, b"stale form: reload the page"
        elif method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET, POST"}, b""
        try:
            st = self.state()
            if route.startswith("setup/") and method == "POST":
                return self._setup(route, form, st, files)
            if st == "waiting" and route == "events":  # (the waiting page asks: nothing yet, in JSON it reads)
                return 200, {"Content-Type": "application/json"}, b'{"devices": 0}'
            if st != "ready":
                if method == "POST" or (route and st != "locked"):  # (locked: unlocked here, to go on here)
                    return 303, {"Location": "/app/"}, b""
                flash, sess.flash = sess.flash, None  # (what went wrong, before there's an account to show it)
                said = f"<p class='flash {flash[0]}'>{_e(flash[1])}</p>" if flash else ""
                return self._page(None, {"locked": "Unlock", "waiting": "Joining"}.get(st, "Start"),
                                  said + self._welcome_static(st, path + (f"?{qs}" if qs else ""), query))
            acct = self.accounts["me"]
            if not (route == "events" and query.get("hidden")):  # (a hidden tab's: synced as if closed)
                acct.seen = time.time()
            if method == "POST":
                return self._post(route, form, files, sess)
            from .deploy import at_root

            over = at_root(self.here) or self._uploaded_over()
            if route != "recovery" and over:  # (uploaded over its site: back to app/)
                try:
                    moved = self._repair(acct, over)
                except Exception as e:  # noqa: BLE001 -- said; tried again at the next page
                    return self._page(sess, "This app", f"<p class='flash err'>Moving it to app/: {_e(str(e))}</p>")
                if moved and (over == self.here or getattr(self, "replaced", False)):  # (from app/, as it was: on)
                    return self._page(sess, "This app", f"<p>It's at <a href='{_e(moved)}'>{_e(moved)}</a>.</p>")
            if route == "recovery":
                keys, sess.recovery = sess.recovery, None
                if not keys:
                    return 303, {"Location": "/app/"}, b""
                return self._page(sess, "Your recovery key", (
                    "<h2>Your recovery key</h2><p>It takes your identity back if you lose this browser and "
                    "every other device. Write it down and keep it offline: it can't be shown again.</p>"
                    f"<pre class=key>{_e(' '.join(keys))}</pre>"
                    f"<p><a href='{_e(self.moved or '/app/')}'>I've written it down</a></p>"))
            return self._get(route, acct, sess, query)
        except Locked:
            return 303, {"Location": "/app/"}, b""
        except Exception as e:  # noqa: BLE001 -- shown, as a server would
            if method == "POST":
                sess.flash = ("err", str(e) or type(e).__name__)
                return 303, {"Location": _back(form)}, b""
            return 500, {"Content-Type": "text/plain; charset=utf-8"}, (str(e) or type(e).__name__).encode()

    def _events(self, acct: Account, query: dict):
        """At once (no thread here to wait on): the page's script asks again
        until something differs (static.js)."""
        import json

        for part in self.parts:
            part.watching(acct, query)
        out = {**acct.versions, "unread": acct.unread, "unseen": acct.unseen, "dots": acct.dots}
        if self.update():
            out["update"] = self.update()
        if query.get("c") == "devices":
            out["devices"] = len(acct.p.device_requests()) or int(self.joined)
            self.joined = False
        return 200, {"Content-Type": "application/json"}, json.dumps(out).encode()

    def _page(self, sess, title, body, refresh=None, wide=False):
        status, headers, page = super()._page(sess, title, body, refresh, wide)
        # (signing out is locking: the keys leave memory until the passphrase is given again)
        return status, headers, page.replace(b"action=/app/logout", b"action=/app/lock").replace(
            b">Sign out<", b">Lock<")

    def _post(self, route, form, files, sess):
        if route == "lock":
            self._lock()
            return 303, {"Location": "/app/"}, b""
        if route == "passphrase":
            self.client.change_passphrase(form.get("old", ""), form.get("new", ""))
            sess.flash = ("ok", "Passphrase changed.")
            return 303, {"Location": _back(form)}, b""
        return super()._post(route, form, files, sess)

    def _lock(self):
        for acct in self.accounts.values():
            if acct.client is not None and acct.pid:
                acct.p.close()
        self.accounts.clear()
        self.client._profiles.clear()
        self.client.master, self.client._vault = None, None

    def _followable(self, location: str) -> str:
        from .profile_common import normalize_location

        return normalize_location(location)

    def local_names(self) -> dict[str, str]:
        return {}

    def _trust_form(self, acct, sess) -> str:
        return ""

    def _password_form(self, sess) -> str:
        return ("<h2>Passphrase</h2><form method=post action=/app/passphrase>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/sign-in>"
                "<label>Current passphrase <input name=old type=password autocomplete=current-password required>"
                "</label><label>New passphrase <input name=new type=password minlength=8 "
                "autocomplete=new-password required></label><button>Change</button></form>"
                f"<p class=sign-out>{button(sess, 'lock', 'Lock', '/app/')}</p>")

    def _people(self, acct: Account, sess: Session, query: dict | None = None) -> str:
        """Who this account follows, as cards (?q=: by name, bio or address)."""
        p = acct.p
        q = (query or {}).get("q", "")[:100]
        words = q.casefold().split()
        following = [f for f in p.following()
                     if all(w in f"{f['name']} {f.get('bio', '')} {f['location']}".casefold() for w in words)]
        box = (f"<form method=get action=/app/people class=search role=search><input type=search name=q "
               f"value='{_e(q)}' maxlength=100 placeholder='Search people' aria-label='Search people'>"
               f"<button>Search</button></form>")
        found = self._found(acct, sess, q)
        if found is not None:
            return f"<h2>People</h2>{box}{found}"
        rows = "".join(
            person_card(f["identity"], "/app/people/" + urllib.parse.quote(f["identity"]), f["name"], "",
                        f.get("bio", ""), f.get("avatar"),
                        button(sess, "unfollow", "Unfollow", "/app/people", identity=f["identity"])
                        + f"<a href='/app/messages/{urllib.parse.quote(f['identity'])}'>Message</a>",
                        where=f["location"])
            for f in following)
        if q:
            return f"<h2>Following</h2>{box}" + (f"<ul class=people>{rows}</ul>" if rows
                                                 else "<p class=muted>No one by that name.</p>")
        return ((f"<h2>Following</h2>{box}<ul class=people>{rows}</ul>" if rows else "")
                + f"<h2>Follow someone</h2><form method=post action=/app/follow>{csrf(sess)}"
                "<input type=hidden name=back value=/app/people>"
                + "<label>Handle or address <input name=who required autocapitalize=none "
                "placeholder='name@server, or https://…'></label>"
                + "<button>Follow</button></form>")

    # --- setting up -------------------------------------------------------------------------

    def _setup(self, route: str, form: dict, st: str, files: list = ()):
        c, sess = self.client, self.sess
        what = route[len("setup/"):]
        if what == "unlock":
            c.unlock(form.get("passphrase", ""))
            return 303, {"Location": _back(form)}, b""  # (the page that was opened)
        if what == "check":  # (the other device approved it: look now, and say what's found)
            if st == "waiting":
                acct = self.accounts["me"]
                got = acct.p.join_check()
                if got == "granted":
                    self.joining = None
                    self._about(acct)
                elif got == "approved":
                    raise ValueError("Approved, but your site doesn't list this browser yet: open the other "
                                     "device and let it publish")
                else:
                    raise ValueError("Not approved yet")
            return 303, {"Location": "/app/"}, b""
        if what == "forget":  # (a join that won't finish: this browser's half of it gone, to start over)
            if st == "waiting":
                try:
                    self.accounts["me"].p.forget_join()
                except Exception:  # noqa: BLE001, S110 -- left sealed: nobody can read it
                    pass
                acct = self.accounts.pop("me", None)
                c.remove_identity(acct.pid if acct else c.overview()["active"])
                self.joining = None
            return 303, {"Location": "/app/"}, b""
        if st != "new":
            return 303, {"Location": "/app/"}, b""
        passphrase = form.get("passphrase", "")
        if len(passphrase) < 8:
            raise ValueError("The passphrase needs at least 8 characters.")
        if form.get("again") is not None and form.get("again") != passphrase:
            raise ValueError("The passphrases don't match.")
        if what == "create":
            name = form.get("name", "")
            if form.get("invite", "").strip():
                got = c.create_from_invite(name, form["invite"].strip(), form.get("site", ""),
                                           passphrase=passphrase)
            else:
                d = _github(form)
                if not d["location"]:
                    raise ValueError("Give the site address the repository is served at.")
                d.pop("list")
                self._move_in(d)
                self._doing("Making your keys")
                got = c.create(name, d["location"], [{**d, "home": True}], passphrase=passphrase)
            sess.recovery = got["recovery"]
            self._doing("Publishing your site")
            c.flush()  # (the site exists at once; trouble is in the status, and retried)
            if not form.get("invite", "").strip():
                self._doing("Checking GitHub Pages")
                self._pages_on(d)
            return 303, {"Location": "/app/recovery"}, b""
        if what == "join":
            code = form.get("code", "").strip()
            pic = next((d for n, _, d in files if n == "picture" and d), None)
            if not code and pic is not None:
                from .scan import from_picture

                code = from_picture(pic) or ""
                if not code:
                    raise ValueError("No code found in that picture.")
            if not code:
                raise ValueError("Paste the code, or take a picture of it.")
            self.joining = c.join_with_code(code, form.get("label") or "browser", passphrase=passphrase)
            return 303, {"Location": "/app/"}, b""
        if what == "recover":
            d = _github(form)
            d.pop("list")
            self._move_in(d)
            self._doing("Recovering")
            got = c.recover(form.get("identity", ""), form.get("location") or d["location"],
                            form.get("recovery", ""), [{**d, "home": True}], passphrase=passphrase)
            sess.recovery = got["recovery"]
            self._doing("Publishing your site")
            c.flush()
            return 303, {"Location": "/app/recovery"}, b""
        return 404, {"Content-Type": "text/plain"}, b"not found"

    def fetch_url(self, url: str) -> bytes | None:
        """(A copy's files: by the browser, or the tests' fetcher.)"""
        if self.client.github_request is not None:  # (tests)
            return self.fetcher.get(url)
        from .deploy import _get
        from .static_build import MANIFEST

        if url.endswith("/" + MANIFEST):  # (asked for anew: GitHub Pages lets a browser keep it 10 minutes,
            url += f"?t={time.time_ns()}"  # and a kept one says the site is a version behind what it is)
        return _get(url)

    def _uploaded_over(self) -> str | None:
        """A copy in its site's app/ whose site has a copy's files uploaded over it (to the root,
        then app/ opened as ever): the site's address. Looked at once a run."""
        import json

        from .deploy import repo_of, site_of
        from .static_build import MANIFEST

        site = site_of(self.here)
        if site is None or not repo_of(site) or getattr(self, "_looked_over", False):
            return None
        self._looked_over = True
        try:
            m = json.loads(self.fetch_url(site + MANIFEST) or b"")
        except Exception:  # noqa: BLE001 -- none there, or not a copy's: the site's as it should be
            return None
        return site if isinstance(m, dict) and isinstance(m.get("files"), list) else None

    def _repair(self, acct, root: str | None = None) -> str | None:
        """A copy at the root of its site's own repository, set up already (its files uploaded over
        the site's): the newer of it and the one in app/ (`static_build.newer`; the same age: the
        one opened) in app/, the site's own files put back where they were uploaded over, in one
        commit. Where it is then (None: not its site's repository). `self.replaced`: app/'s
        files are another copy's now (the page opened is to be loaded again)."""
        if self.moved:
            return self.moved
        from .deploy import GitHub, at_root, fetch_app, manifest_of, repo_of
        from .static_build import FOLDER, MANIFEST, newer

        root = root or at_root(self.here)
        repo = repo_of(root)
        d = next((d for d in acct.p.destinations() if d["kind"] == "github" and d["repo"] == repo), None)
        token = (acct.p.secrets().get(d["id"]) or {}).get("token") if d else None
        if not token:
            return None
        self._doing("Reading the app")
        there = {u: manifest_of(self.fetch_url(u + MANIFEST)) for u in dict.fromkeys((self.here, root, root + FOLDER + "/"))}
        other = next((u for u in there if u != self.here and there[u].get("version")), None)
        use = other if other is not None and newer(there[other], there[self.here]) else self.here
        shared, source = fetch_app(use, self.fetch_url, lambda i, n: self.step(self._label, i, n))
        site = acct.p.repo.store.files
        names = [*shared, *(there[root].get("files") or []), MANIFEST, "index.html"]
        keep = {n: data for n in names if isinstance(n, str) and (data := site.get(n)) is not None}
        self._doing("Moving it to app/")
        self.moved = GitHub(token, self.client.github_request).update(
            repo, shared, source, d.get("branch") or None, from_root=True, keep=keep, built=there[use].get("built"))
        self.replaced = there[use].get("version") != there[self.here].get("version") and self.here != root
        return self.moved

    def _doing(self, text: str):
        """A long request's step, for the page (with counts, as GitHub commits and fetches go)."""
        self._label = text
        self.step(text)

    def _move_in(self, d: dict):
        """A copy uploaded to the root of its site's repository: into app/, before the site is
        published there (`deploy.GitHub.update`, from_root), and before the identity is made (a
        move that fails leaves Start to try again). Its pages then link to app/."""
        from .deploy import GitHub, at_root, fetch_app, manifest_of, repo_of
        from .static_build import MANIFEST

        here = at_root(self.here)
        if here is None or self.moved or repo_of(here) != d.get("repo") or d.get("location", "").rstrip("/") != here.rstrip("/"):
            return
        self._doing("Reading the app")
        shared, source = fetch_app(here, self.fetch_url, lambda i, n: self.step(self._label, i, n))
        self._doing("Moving it to app/")
        self.moved = GitHub(d["token"], self.client.github_request).update(
            d["repo"], shared, source, d.get("branch") or None, from_root=True,
            built=manifest_of(self.fetch_url(here + MANIFEST)).get("built"))

    def _source(self) -> str:
        """Where this copy is updated from (its version.json), which has the guide to one's own."""
        if self._source_url is None:
            from .deploy import manifest_of
            from .static_build import MANIFEST

            src = manifest_of(self.fetch_url(self.here + MANIFEST)).get("source") if self.here else None
            self._source_url = src if isinstance(src, str) and src.startswith(("https://", "http://")) else ""
        return self._source_url

    def _pages_on(self, d: dict):
        """A site's repository on GitHub: Pages on (from its branch), once it has something."""
        from coulomb.transport import FetchError, HttpError

        from .deploy import DeployError, GitHub

        try:
            GitHub(d["token"], self.client.github_request).ensure_pages(d["repo"], d.get("branch") or "main")
        except DeployError as e:  # (said: GitHub's settings do it)
            self.sess.flash = ("err", str(e)[:1].upper() + str(e)[1:] + ".")
        except (HttpError, FetchError, OSError) as e:  # (the site's status says what's wrong with the repository)
            print(f"static: Pages for {d['repo']}: {e}", file=sys.stderr)

    def _site_now(self, older_than: float) -> str | None:
        """The bundle the site's version.json lists (looked at again when what's known is older
        than `older_than` seconds): None offline, or for a copy that doesn't say."""
        at, site = self._site_bundle
        if self.here and time.time() - at > older_than:
            from .deploy import manifest_of
            from .static_build import MANIFEST

            try:
                files = manifest_of(self.fetch_url(self.here + MANIFEST)).get("files") or []
                site = next((f for f in files if f.startswith("coulomb-") and f.endswith(".zip")), None)
            except Exception:  # noqa: BLE001 -- offline: the running one only
                site = None
            self._site_bundle = (time.time(), site)
        return site

    def update(self) -> str | None:
        """A newer copy on the site than the one running (its bundle, shortened), for open pages to
        reload onto when no one's busy (app.js)."""
        site = self._site_bundle[1]
        return _short(site) if self.bundle and site and site != self.bundle else None

    def _version_line(self) -> str:
        """The running version, at the foot of the opening screens; and the site's, when it has
        another (this browser hasn't the new one yet). The site's is looked at once a minute."""
        if not self.bundle:
            return ""
        site = self._site_now(60)
        other = f" · on the site: {_e(_short(site))}" if site and site != self.bundle else ""
        return (f"<p class='muted version'>Version {_e(_short(self.bundle))}{other}</p>"
                "<p><button type=button data-reload-app>Reload the app</button></p>")

    def _welcome_static(self, st: str, back: str = "/app/", query: dict | None = None) -> str:
        return self._welcome_page(st, back, query) + self._version_line()

    def _welcome_page(self, st: str, back: str = "/app/", query: dict | None = None) -> str:
        sess = self.sess
        flash = ""
        if sess.flash:
            kind, msg = sess.flash
            sess.flash = None
            flash = f"<p class='flash {kind}'>{_e(msg)}</p>"
        if st == "locked":
            back = _back({"back": back})
            return (flash + f"<form method=post action=/app/setup/unlock>{csrf(sess)}<input type=hidden name=back "
                    f"value='{_e(back)}'><label>Passphrase <input name=passphrase type=password autocomplete=current-password "
                    "required autofocus></label><button>Unlock</button></form>")
        if st == "waiting":
            j = self.joining or self.accounts["me"].p.joining() or {}  # (after a restart: kept)
            words = f"<p class=check-words>{_e(j['words'])}</p>" if j.get("words") else ""
            req = ("" if j.get("sent", True) else
                   f"<p>Paste this on your other device:</p>{copyable(j.get('request', ''), 'textarea')}")
            acct = self.accounts.get("me")
            err, at = getattr(acct, "sync_error", None), getattr(acct, "checked", None)
            when = (f"<p class=muted>Checked <time data-f=hm datetime='{_iso(at)}'></time></p>" if at else "")
            when += f"<p class=err>{_e(err)}</p>" if err else ""
            return (flash + "<h2>Waiting for your other device</h2><p>Approve this browser there; check it shows "
                    f"the same:</p>{words}{req}<p class=muted data-wait=device>Waiting…</p>"
                    + when + f"<form method=post action=/app/setup/check>{csrf(sess)}"
                    "<button class=primary>Check now</button></form>"
                    f"<form method=post action=/app/setup/forget data-confirm='Start over? This browser forgets "
                    f"this attempt.'>{csrf(sess)}<button>Start over</button></form>")
        pw = ("<label>Passphrase <input name=passphrase type=password minlength=8 autocomplete=new-password "
              "required></label><label>Again <input name=again type=password minlength=8 "
              "autocomplete=new-password required></label>")
        hidden = f"{csrf(sess)}<input type=hidden name=back value=/app/>"
        from .deploy import at_root, repo_of, site_of

        site = site_of(self.here) or at_root(self.here)  # (a copy in a site's repository: where it goes)
        values = query or ({"repo": repo_of(site), "location": site} if repo_of(site) else {})
        whose = ""
        if repo_of(site):  # (someone else may have found it: whose it is, and how to have one's own)
            guide = self._source()
            whose = (f"<p class=muted><a href='{_e(site)}'>{_e(site)}</a>'s app."
                     + (f" Not yours? <a href='{_e(guide)}'>Make your own</a>." if guide else "") + "</p>")
        return (flash + whose + "<p>Your own site and messages, from this browser: it holds your keys and publishes your "
                "site itself. The passphrase locks them here.</p>"
                f"<form method=post action=/app/setup/create><h2>Start</h2>{hidden}"
                "<label>Your name <input name=name required></label>"
                + _github_form(sess, "", "Where your site goes", "", inner=True, values=values)
                + "<details><summary>Or a Coulomb host's invite</summary><label>Invite link <input name=invite>"
                "</label><label>Site name <input name=site autocapitalize=none></label></details>"
                + pw + "<button class=primary>Start</button></form>"
                f"<form method=post action=/app/setup/join enctype=multipart/form-data>"
                f"<h2>Add this browser to my identity</h2>{hidden}"
                "<label>The code from your other device (Settings → Devices → Make a code) <textarea name=code rows=3>"
                "</textarea></label><label>Or a picture of it <input type=file name=picture accept=image/* "
                "capture=environment data-qr></label><label>Name this browser <input name=label value=browser></label>"
                + pw + "<button>Join</button></form>"
                f"<form method=post action=/app/setup/recover><h2>Recover my identity</h2>{hidden}"
                "<label>Identity <input name=identity required></label>"
                "<label>Recovery key <input name=recovery required autocomplete=off></label>"
                + _github_form(sess, "", "Where your site goes", "", inner=True, values=values)
                + pw + "<button>Recover</button></form>")

