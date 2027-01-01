"""A "centralized" web front end for `coulomb-serve`, for trying Coulomb out
with no app: sign up, sign in, post (with images), reply, repost, quote,
like, follow, message and add an app as another device, all from a
browser, at <server>/app/.

    coulomb-serve --dev ./scratch                # includes it
    coulomb-serve --web --web-dir ./users …      # on any server with the host role

Each account is an ordinary identity whose one device lives here, in
<web-dir>/<site name>/ (a `Client`, as the app would keep it). Its keys
are sealed under a master key wrapped by one the browser derives from the
password (kdf.js, `secrets.web_keys`): the password itself isn't sent. Sites are on this server's
content host and use its inbox, prekeys, sequencer and push service, as an
app that took an invite would; following and messaging reach anyone,
anywhere, as usual. Signed-in accounts sync in the background (new posts,
messages, retrying what couldn't be sent). People's sites are shown as our own
pages, from their data (`site_view`: where a browser opening their HTML
goes instead).

Signing in is remembered for --web-remember-days (default 30; 0: until
the server restarts). The server keeps each session's copy of the
account's master key sealed with a key derived from the browser's cookie:
the files alone don't unlock anything, the cookie (or the password's
derived key) is needed too.

This is a convenience for testing: whoever runs the server can act as
any account that's signed in. Real use is the app, where the keys never
leave your devices; a web account can move there (Devices → Make a code,
then scan it in the app).

Signing up takes an invite link (`coulomb-serve invite`, or Moderation →
Invites for the server's owners and admins; opened at /app/join/...), or
none with --open-signup.

This module is the shell: accounts, signing in and up, sessions, devices,
passwords, follows (the people both parts use) and the page around. What
an account does with its identity comes from its parts, the projections
the server runs (--web-apps): web_social.py (posts, sites, Everyone),
web_chat.py (messages) and web_gallery.py (picture posts: the gallery).
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import functools
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from pathlib import Path

from coulomb import handles as handles_mod
from coulomb import square_refs
from coulomb.codec import CodecError, decode, encode
from coulomb.durable import locked
from coulomb.limits import UNLIMITED
from coulomb.loopback import LoopFetcher, LoopNet, reachable
from coulomb.mentions import AT_MAX
from coulomb.mentions import written as written_handles
from coulomb.moderation import ModerationError
from coulomb.placement import OWNER_HEADER, NotOwner
from coulomb.repo import Locked
from coulomb.serve import PEER, hosted_invite, server_info
from coulomb.services import Push, ServiceError
from coulomb.transport import MirrorFetcher, polling
from coulomb.vault import Vault, VaultError, write_atomic
from microblog import render
from microblog.schema import TEXT_MAX as PREVIEW_MAX
from microblog.text import render_text

from . import choices, pwa, web_look, web_metrics
from .browser_device import BrowserDevice, LeaseError, Reads
from .controller import Client
from .passkeys import Passkeys, b64u, unb64u
from .secrets import (
    WEB_KDF,
    KeyMaster,
    PassphraseMaster,
    SecretsError,
    WebMaster,
    new_web_kdf,
    web_kdf_params,
    web_keys,
)
from .web_chat import CSS as CHAT_CSS
from .web_chat import Chat
from .web_gallery import CSS as GALLERY_CSS
from .web_gallery import Gallery
from .web_social import Social
from .webpage import (
    ICON,
    SETTINGS,
    TZ_COOKIE,
    Part,
    _avatar,
    _back,
    _cookie,
    _e,
    _multipart,
    _same_origin,
    _text,
    _unb32,
    _when,
    acted,
    button,
    copyable,
    csrf,
    day_of,
    nav_link,
    person_card,
    reader_zone,
    settings_page,
    short_text,
    site_media,
    square_href,
    zone,
)


def _asset(name: str) -> bytes:
    """A file beside this module (also from inside a zip or a compiled build)."""
    return files(__package__).joinpath(name).read_bytes()


PAGE_PACKAGES = (__package__, "microblog", "chat", "gallery")  # (what draws the pages and runs in them)


@functools.cache
def page_build() -> str:
    """A hash of the code that draws pages (this package, microblog's and chat's): a
    new version, deployed, has a new one, and open pages of the old reload themselves
    (app.js: /app/events says it)."""
    h = hashlib.sha256()

    def walk(t, at):
        for c in sorted(t.iterdir(), key=lambda c: c.name):
            if c.is_dir():
                if c.name != "__pycache__":
                    walk(c, f"{at}{c.name}/")
            elif c.name.endswith((".py", ".js", ".css", ".html")):
                h.update(f"{at}{c.name}\0".encode())
                h.update(hashlib.sha256(c.read_bytes()).digest())

    for pkg in PAGE_PACKAGES:
        walk(files(pkg), pkg + "/")
    return h.hexdigest()[:12]


COOKIE = "coulomb_session"
PYODIDE_CDN = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/"  # (--web-pyodide: where pages load Pyodide)
PYODIDE_PINS = {  # (its files' hashes: a page loading it from the CDN checks them, pyodide_pinned.js)
    "pyodide.js": "sha256-tMsjpTq6GcIhZZuftAovGCgdaFaR3AZkf7Cv0Ggbr5g=",
    "pyodide.asm.js": "sha256-a0yQ3ltxcoc/BPIYhNDp0idOMF/jIRZVj+Pk++NhjVE=",
    "pyodide.asm.wasm": "sha256-pQ3RhD+AWgt8RbYQN+4Neybf6F7+DhjvlaNK0k5AH18=",
    "python_stdlib.zip": "sha256-FmEVNHJuXYrCvY+SZBCy3LjW9JqiSRNGNTO0V6IRXBY=",
    "pyodide-lock.json": "sha256-nEW5FgAadQ9BAvwodJTz6rIVkJx1NcYmog24D9YzPiw=",
}


def pyodide_worker(config: dict, worker: str) -> bytes:
    """A worker that loads Pyodide (config["pyodide"]): CONFIG, the loader,
    the worker. From the CDN, its files are checked against the pins."""
    if config["pyodide"] == PYODIDE_CDN:
        config = {**config, "pins": PYODIDE_PINS}
    return (b"const CONFIG = " + json.dumps(config).encode() + b";\n" + _asset("pyodide_pinned.js")
            + b"\n" + _asset(worker))
# how much an account trusts this server (C.L.7): its own choice, at sign-up and on Devices
BROWSER_SYNC_S = 20  # (how often an open page's browser device syncs)
BUNDLED = ("coulomb", "microblog", "chat", "gallery", "coulomb_app")  # (the Python a browser device runs)
PARTS = {"social": Social, "chat": Chat, "gallery": Gallery}  # (in the order they show)
DONE_NS, DONE_TTL_MS = "web_done", 14 * 86400 * 1000  # (actions sent with an id from a browser's outbox)
PUBLISH_DELAY_S = 0.3  # an action's changes go out this long after it (its page first; others with it)
SYNC_EVERY_S = 20  # an account with a page open fetches this often (what's not woken: other servers' sites)
IDLE_SYNC_S = 600  # with no page open: this often; a wake-up (push, a followed site here) syncs at once
ACTIVE_S = 60  # a page counts as open this long after its last request (its long poll asks every ≤25 s)
TICK_S = 1.0  # how often the background looks for an account that's due
SESSION_S = 12 * 3600  # a sign-in that isn't remembered (remember_days = 0) lasts this long
SESSIONS_MAX = 20  # sign-ins kept per account: a new one past these ends the oldest
SWEEP_S = 60  # how often ended sign-ins, and accounts no sign-in holds, are let go
RESIDENT_S = 15 * 60  # an account with no page open this long is closed (its sign-ins kept: see Web.sweep)
PRUNE_S = 3600  # kept sign-ins past their time removed (and the rest counted) this often
LATE_S = 10  # a sync this far past due counts as late (Web.late: the server's numbers)
CLOSED_SYNC_S = 30 * 60  # a closed account is opened to sync this often (and at once when woken)
LOADED_MAX = 400  # accounts open at once; past this the least recently seen are closed sooner
WAKING_AT_ONCE = 4  # closed accounts opened at once to sync
DEVICES_EVERY_S = 5  # how often an open Devices page with a code out asks whether its device has come
EVENTS_WAIT_S = 25  # how long GET /app/events waits for a change before answering "nothing new"
MAX_FORM = 64 * 1024
MAX_UPLOAD = 4 * 8 * 1024 * 1024 + 256 * 1024  # four images and the form
NAME = re.compile(r"^[a-z0-9-]{1,32}$")
TOO_MANY = 5  # failed sign-ins for one name, then a pause
PAUSE_S = 60
ALL_TOO_MANY = 10  # failed sign-ins for any names within ALL_PAUSE_S, then a pause for everyone
ALL_PAUSE_S = 10  # (each try costs a passphrase derivation: guessing across names is capped too)
ADDR_TOO_MANY = 10  # failed sign-ins from one address (an IPv6 /64), then a pause for it alone
ADDR_PAUSE_S = 60  # (so one address can't use up ALL_TOO_MANY and lock everyone else out)
SIGNIN_NS = "signin"  # (in the store: tries held against a name, and all of them; see Web._try)


PRIVATE_OPS = {"lease": "_op_lease", "chunks": "_op_chunks", "feed": "_op_feed", "device": "_op_device",
               "change": "_op_change"}  # /app/private/<op> -> Web's method


MOVED = {"profile": "/app/settings/profile", "devices": "/app/settings/devices"}  # (old settings pages)


WEB_POSTS = ("post", "article", "elsewhere", "gallery/post", "gallery/comment")  # (counted: "web.posts")
NOT_UPLOADS = ("archive/import",)  # (its files aren't counted against "web.media": a whole account moving in)
CARD_ROUTES = ("post", "elsewhere")  # (the actions that post about a page elsewhere: its card read first)


def _card_first(acct, form: dict) -> dict | None:
    """The card of the page a link post (or a reply or quote of a page elsewhere) is about,
    fetched now, on the request's thread, into the cache posting then reads it from
    (microblog.linkcard), so the account's thread isn't held up by a slow site."""
    from coulomb.ids import parse_identity
    from microblog import linkcard

    if form.get("link_on") == "1":
        url = (form.get("link") or "").strip()
    elif form.get("what") in ("reply", "quote", "like", "repost"):  # (a like's too: where it leads)
        url = (form.get("url") or "").strip()
    else:
        return None
    if not url:
        return None
    try:
        return linkcard.CARDS.card(url, parse_identity(acct.identity) if acct.identity else None)
    except Exception:  # noqa: BLE001 -- best effort: posting reads it itself, as ever
        return None


def _address(acct, url: str) -> str:
    """Where a shared link leads, read on the request's thread into the cards' cache (as
    `_card_first`), so the link page and the post name the page itself."""
    from coulomb.ids import parse_identity
    from microblog import linkcard

    return linkcard.CARDS.address(url, parse_identity(acct.identity) if acct.identity else None)


def _webmention_takers(acct, text: str, link: str) -> dict:
    """For a draft as it's written (app.js), at once: {"hosts": the sites of the pages it links to
    known to take webmentions, "sure": whether the rest are known not to, "pending": whether some
    are being looked up (app.js asks again shortly)}; `syndication.Endpoints.takes`."""
    from coulomb.ids import parse_identity
    from microblog import syndication

    pages = list(dict.fromkeys(([link] if link else []) + syndication.links_in(text)))
    if not pages:
        return {"hosts": [], "sure": True, "pending": False}
    who = parse_identity(acct.identity) if acct.identity else None
    got = syndication.ENDPOINTS.takes(pages, True, who)
    return {"hosts": list(dict.fromkeys(urllib.parse.urlsplit(t).hostname or t for t in got["takes"])),
            "sure": got["sure"], "pending": got["pending"]}


def _webmention_pages(acct, text: str, link: str) -> str:
    """For a preview: which of the pages a draft links to take webmentions (looked up on the
    request's thread, kept a day and limited per account: microblog.syndication.ENDPOINTS)."""
    from coulomb.ids import parse_identity
    from microblog import syndication

    pages = list(dict.fromkeys(([link] if link else []) + syndication.links_in(text)))
    if not pages:
        return ""
    who = parse_identity(acct.identity) if acct.identity else None
    takes = syndication.ENDPOINTS.which(pages, True, who)
    hosts = list(dict.fromkeys(urllib.parse.urlsplit(t).hostname or t for t in takes))
    return (f"<p class=muted>Webmentions to {_e(', '.join(hosts))}</p>" if hosts
            else "<p class=muted>No linked page takes webmentions</p>")


def _folds(html_: str) -> str:
    """Each <h2>'s section of `html_` closed, its heading the summary that opens it."""
    return "".join(f"<details class=fold><summary>{m.group(1)}</summary>{m.group(2)}</details>"
                   for m in re.finditer(r"<h2>(.*?)</h2>(.*?)(?=<h2>|$)", html_, re.DOTALL))
_SHARED_URL = re.compile(r"https?://[^\s<>\"']+")


def shared(query: dict, address=None) -> str | None:
    """Where something shared to the app goes (its share target: title, text, url): the page of
    the link it carries, with the rest of its text in the post box. Apps differ in where they
    put the link (many in `text`): `url` if it's one, else the first in `text`. Text that's only
    the page's title is left out (its card shows it). `as=reply` (a reader's "send to" address,
    say) starts it as a reply. `address(url)`: where the link leads (`linkcard.Cards.address`:
    a reader's link often goes through a redirect). None: no link."""
    text = (query.get("text") or "").strip()
    url = (query.get("url") or "").strip()
    if not _SHARED_URL.fullmatch(url):
        m = _SHARED_URL.search(text)
        if m is None:
            return None
        url = m.group(0).rstrip(".,;:!?)]}")  # (the sentence's, not the link's)
        text = (text[:m.start()] + " " + text[m.end():]).strip()
    title = " ".join((query.get("title") or "").split())
    if title and " ".join(text.split()).strip(" -–—|:") == title:
        text = ""
    if address is not None:  # (best effort: the link as shared when it can't be read)
        url = address(url) or url
    out = {"u": url, **({"t": text[:5000]} if text and text != url else {}),
           **({"as": "reply"} if query.get("as") == "reply" else {})}
    return "/app/link?" + urllib.parse.urlencode(out)


def _local(path: str) -> str | None:
    """A path to go back to after signing in, if it's one of this app's pages."""
    return path if path.startswith("/app/") and not path.startswith("/app//") and "\\" not in path \
        and all(c >= " " for c in path) else None

def _give_back_memory():
    """Memory freed by closed accounts handed back to the system (glibc keeps it otherwise:
    60 accounts closed went from 240 MB to 93 MB). Elsewhere: nothing."""
    global _TRIM
    if _TRIM is None:
        try:
            import ctypes
            import ctypes.util

            _TRIM = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6").malloc_trim
        except (OSError, AttributeError):
            _TRIM = False
    if _TRIM:
        _TRIM(0)


_TRIM = None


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
        self.seen = 0.0  # last request from one of its pages
        self.woken = False  # something new (its push mailbox, a site it follows here): sync at once
        self.sync_error: str | None = None
        self.identity = ""
        self.about: dict = {}  # name, avatar (for the page header)
        self.site = ""
        # (the parts': chat's unread count and last receive, social's recent reactions; in memory)
        self.unread = 0
        self.key_checks = None  # (its recovery key checks' rate: Web._check_key)
        self.unseen = 0  # (the social part's: notifications since they were last looked at)
        self.dots: dict[str, int] = {}  # (other parts' new things: {their nav link: how many}; Part.alert)
        self.received = 0.0
        self.recent: list[str] = []
        self.last_group: str | None = None
        # what's changed, for open pages (GET /app/events): a count per kind, and a condition to wait on
        self.changes = threading.Condition()
        self.versions = {"chat": 0, "posts": 0}
        self.chat_mark = None  # (the chat part's: what the list showed last)
        self.page_rev = 0  # (its browser device's feed, as of the last sync: something new, open pages look)
        self.trust = "full"  # (how much it trusts this server: Web._server_trust)
        self.page_device = False  # (its pages run the browser device)
        # (a publish coming, in the background: what its actions saved goes out after the page is
        # served; several actions close together go out in one round)
        self._plock = threading.Lock()
        self._ptimer: threading.Timer | None = None

    def publish_soon(self, delay: float):
        """Publish what's saved, `delay` seconds from now, on the account's thread (once, for
        every change until then). Saved already: an interruption leaves it to the next one."""
        with self._plock:
            if self._ptimer is not None:
                return
            self._ptimer = t = threading.Timer(delay, self._publish_now)
            t.daemon = True
            t.start()

    def publishing(self) -> bool:
        return self._ptimer is not None

    def _publish_now(self):
        with self._plock:
            self._ptimer = None
        try:
            self.pool.submit(self._publish)
        except RuntimeError:  # (closed meanwhile: it published what was pending as it closed)
            pass

    def _publish(self):
        from coulomb import metrics

        if self.client is None or self.pid is None:
            return
        with metrics.timed("publish.background"):
            try:
                self.p.flush()  # (trouble is in its status, shown; the background tries again)
            except Exception as e:  # noqa: BLE001
                import sys

                print(f"web: publishing {self.name}: {e}", file=sys.stderr, flush=True)

    def finish_publishing(self):
        """A publish coming: now (before the account closes, or the server stops)."""
        with self._plock:
            t, self._ptimer = self._ptimer, None
        if t is not None:
            t.cancel()
            try:
                self.run(self._publish)
            except Exception:  # noqa: BLE001, S110 -- closing anyway; saved, it goes at its next sign-in
                pass

    def changed(self, what: str):
        """Something new of a kind ("chat", "posts"): wake the pages waiting."""
        with self.changes:
            self.versions[what] = self.versions.get(what, 0) + 1
            self.changes.notify_all()

    def wait_for_change(self, seen: dict, timeout: float) -> dict:
        """The versions, once they differ from `seen` (or after `timeout`)."""
        with self.changes:
            self.changes.wait_for(lambda: self.versions != seen or self.client is None, timeout=timeout)
            return dict(self.versions)

    def run(self, fn, *args):
        # (in the request's context: the reader's zone, for the times on the page)
        return self.pool.submit(contextvars.copy_context().run, fn, *args).result(timeout=300)

    @property
    def p(self):
        return self.client.profile(self.pid)

    def close(self):
        self.finish_publishing()
        with self.changes:
            self.changes.notify_all()

        def shut():
            if self.client and self.pid:
                self.client.profile(self.pid).close()

        try:
            self.run(shut)
        except Exception:  # noqa: BLE001, S110 -- closing anyway
            pass
        finally:
            self.pool.shutdown(wait=False)


VISITOR_LOOKUPS = (6, 3)  # (handle lookups from one address not signed in: a minute, at once)
KEY_CHECKS = (5, 5)  # (recovery key checks one account may make: a minute, at once)
VISITOR_SEARCHES = (12, 4)  # (searches from one address not signed in: a minute, at once)
UNCHECKED = (14.0, 10, 24.0)  # (C.P.7: days, posts, hours apart: --web-unchecked-*)
CONTROLLER_FILE = "controller-passkey.json"  # (an account's: which passkey keeps its controller: C.L.6)
CONTROLLER_AAD = b"coulomb-web/controller/"
PASSKEY_RESET_S = 600  # (after signing in with a passkey: a new password without the old, this long)
STANDIN_WAIT_DAYS = 3.0  # (a stand-in reset takes effect this long after an admin starts it)


class Lookups:
    """An account's lookups of others' handles (`coulomb.handles.Checker`), within its limits
    (`coulomb.limits`): "lookups.text" for one text (`most`, which `coulomb.mentions.resolve`
    reads), and "lookups.minute" (`Rate`, a text's worth at once). Without moderation (no
    limits): the defaults."""

    def __init__(self, web: Web, acct: Account):
        self.web, self.acct, self.rate = web, acct, handles_mod.Rate(kind="lookups")

    def _limit(self, name: str):
        from coulomb.ids import parse_identity
        from coulomb.limits import ATTRS

        mod = self.web.host.mod if self.web.host is not None else None
        if mod is not None and self.acct.identity:
            try:
                return mod.limits.value(parse_identity(self.acct.identity), name)
            except (ValueError, KeyError):
                pass
        return next(a.default for a in ATTRS if a.name == name)

    @property
    def most(self) -> int | None:
        """Lookups for one text (None: no limit but the mentions a text holds)."""
        v = self._limit("lookups.text")
        return None if v == UNLIMITED else v

    def __call__(self, h: str, budget=None) -> bytes | None:
        per = self._limit("lookups.minute")
        rate = None
        if per != UNLIMITED:
            most = self.most
            rate = self.rate
            rate.per_s, rate.burst = per / 60, min(per, AT_MAX if most is None else most)
        return self.web.handles.lookup(h, budget, rate)


class Session:
    def __init__(self, name: str, token: str, key: bytes, csrf: str | None = None, expires: float | None = None):
        self.name, self.token = name, token
        self.key = key  # (the account's: it's opened again with it, when closed while signed in)
        self.expires = expires if expires is not None else time.time() + SESSION_S
        self.csrf = csrf or secrets.token_urlsafe(16)
        self.flash: tuple[str, str] | None = None
        self.reissue = False  # (its cookie is given anew with the next response: see Web._session)
        self.pairing: dict | None = None  # an add-device code being shown
        self.admin_cert: dict | None = None  # (a new device's admin certificate, to paste there: no inbox)
        self.recovery: list[str] | None = None  # (shown once after signing up; never stored here)
        self.box_key: str | None = None  # (a new box backup key: shown once)
        self.invite: str | None = None  # (a new invite's link, made by an admin: shown once)
        self.reset_link: str | None = None  # (a stand-in reset's link, made by an admin: shown once)
        self.passkey_at = 0.0  # (signed in with a passkey: a new password without the old, for a while)
        self.started = time.time()  # (when signed in: a passkey is added only soon after; restored: unknown)
        self.greet = False  # (just signed up: the page after says the operator's first_run text)
        self.replay: tuple[str, dict] | None = None  # (an admin action that needs the controller's passkey)


class Web:
    max_request = MAX_UPLOAD
    settings_tabs = SETTINGS  # (Settings' own tabs, before the parts')

    def __init__(self, roles: dict, public_url: str, base: str | Path, remember_days: int = 30,
                 background: bool = True, sync_every: float = SYNC_EVERY_S, apps=tuple(PARTS),
                 browser_device: bool = False, pyodide: str = PYODIDE_CDN, archive_opener: list[str] | None = None,
                 placement=None, bus=None, publish_delay: float | None = None, build: str | None = None,
                 public_pages: bool = False, noindex: bool = False, texts: dict | None = None,
                 pages: str | None = None, security_contact: str | None = None,
                 visitor_lookups: tuple[int, int] = VISITOR_LOOKUPS,
                 visitor_searches: tuple[int, int] = VISITOR_SEARCHES,
                 unchecked: tuple[float, int, float] = UNCHECKED, unchecked_staff_fades: bool = False,
                 standin: str = "offer", mailer=None, email_wait_hours: float = 24.0,
                 standin_wait_days: float = STANDIN_WAIT_DAYS, static_app: bool = False):
        """browser_device: pages run each account's browser device (C.L.7: a
        SharedWorker with Pyodide from `pyodide`, a URL ending in /).
        archive_opener: a command of the version that opens accounts moved
        here from one whose data this version can't read (archive.open_account).
        placement, bus: one of several workers (coulomb.placement): it holds
        the accounts it loads, and hears wake-ups from the others.
        publish_delay: an action's changes are published this many seconds
        after it, in the background (None: before its page is served; a
        server runs with PUBLISH_DELAY_S).
        build: what pages say they're drawn by (`page_build`, by default).
        public_pages: anyone may read what's public here without signing in (web_public).
        noindex: its pages and images ask search engines not to index them (X-Robots-Tag).
        static_app: /static-app/ has the app with no server, to set up on GitHub Pages (a guide and
        a zip) and to update copies from (its files, to anyone: `_static_app`)."""
        self.build = build or page_build()
        self.archive_opener = archive_opener
        self.publish_delay = publish_delay
        self._done_ids: dict = {}
        self.place, self.bus = placement, bus
        self._session_seen: contextvars.ContextVar = contextvars.ContextVar("session_seen", default=None)
        self.worker = placement.worker if placement is not None else None
        self.roles, self.public, self.base = roles, public_url, Path(base)
        self.browser_device, self.pyodide = browser_device, pyodide.rstrip("/") + "/"
        self.static_app, self._static_files, self._static_zip = static_app, None, None
        self._bundle: bytes | None = None
        self.host = roles.get("/host")
        self._local = (public_url,) + ((self.host.sites_url,) if self.host is not None else ())
        self.html_headers = dict(HTML_HEADERS)
        self.noindex = noindex
        from .server_text import ServerText

        self.text = ServerText(public_url, texts, pages)  # (the operator's words, and pages)
        self._visitors_rates: dict[tuple, handles_mod.Rate] = {}  # ((what, address) -> its rate)
        self.visitor_lookups = visitor_lookups  # (a minute, at once: --web-visitor-lookups)
        self.visitor_searches = visitor_searches  # (a minute, at once: --web-visitor-searches)
        # C.P.7: (days, posts, hours apart) before someone recovered by their own device isn't
        # marked for those who don't follow them (--web-unchecked-*)
        self.unchecked = unchecked
        self.unchecked_staff_fades = unchecked_staff_fades  # (--web-unchecked-staff-fades)
        self._holds: dict[bytes, tuple[float, dict | None]] = {}  # (staff: what was found, a few seconds)
        self._made_here: dict[bytes, tuple[float, dict]] = {}  # (self-recoveries made here, till read)
        if getattr(self.host, "mod", None) is not None:
            self.host.mod.hold = self._staff_hold
        from microblog import app as mb_app

        mb_app.UNCHECKED_GAP_S = unchecked[2] * 3600
        self.standin_offer, self.standin_wait = standin, standin_wait_days * 86400  # (--web-standin*)
        from .forgot import Forgot
        from .passkeys import PasskeyPages
        from .standin import StandIn

        self.stand = StandIn(self)  # ("The server can stand in for me": design C.P.8)
        self.forgot = Forgot(self, mailer, email_wait_hours * 3600)  # (a forgotten password)
        self.passkey_pages = PasskeyPages(self)
        self.security_contact = security_contact
        if noindex:
            self.html_headers["X-Robots-Tag"] = NOINDEX
        if self.host is not None and self.host.separate:  # (images straight from the sites' own address)
            u = urllib.parse.urlsplit(self.host.sites_url)
            self.html_headers["Content-Security-Policy"] = HTML_HEADERS["Content-Security-Policy"].replace(
                "img-src 'self' data: blob:", f"img-src 'self' data: blob: {u.scheme}://{u.netloc}")
        self._reachable = reachable(public_url)
        if self.host is None:
            raise ValueError("the web front end needs the content host role")
        self.net, self.fetcher = LoopNet(roles, public_url), LoopFetcher(roles, public_url)
        from coulomb.handles import Checker, limited_fetch
        from coulomb.loopback import _where

        def own(url: str):  # (this server's own handles and sites: in-process)
            return (self.fetcher.get(url),) if url.startswith(public_url) or self.fetcher.here(url) else None

        nearby = _where(urllib.parse.urlsplit(public_url).hostname or "") != "public"  # (a LAN's, this machine's)
        self.handles = Checker(limited_fetch(own, self._reachable if nearby else None))  # (coulomb.handles)
        self.aggregator = None  # this server's own aggregation roles, if it has them (accounts read through them)
        if any(path in roles for path in ("/heads", "/query", "/cache")):
            from .profile import aggregator_info

            self.aggregator = aggregator_info(server_info(roles, public_url))
        self.secure = public_url.startswith("https:")
        # (over https, __Host-: no other host -- a sibling domain -- can set or shadow it)
        self.cookie_name = "__Host-" + COOKIE if self.secure else COOKIE
        self.remember_s = remember_days * 86400
        self.sessions: dict[str, Session] = {}
        self.accounts: dict[str, Account] = {}
        self.devices: dict[str, BrowserDevice] = {}  # (accounts' browser devices, C.L.7)
        self.lock = threading.Lock()
        self.base.mkdir(parents=True, exist_ok=True)
        unknown = set(apps) - set(PARTS)
        if unknown or not apps:
            raise ValueError(f"web apps are some of {', '.join(PARTS)} (not {', '.join(sorted(unknown)) or 'none'})")
        self.apps = tuple(apps)
        self.parts: list[Part] = [cls(self) for name, cls in PARTS.items() if name in apps]
        from .web_public import Public

        self.visitors = Public(self) if public_pages else None  # (pages for those not signed in)
        from .web_admin import Admin

        self.admin = Admin(self)  # (this server's moderation: coulomb.moderation)
        from .web_move import Moves

        self.moves = Moves(self)  # (renaming, moving to and from other servers and versions)
        from .web_notify import Notifier

        self.notifier = Notifier(self)  # (Web Push to the browsers of accounts held here)
        from .archive import Movers

        self.movers = Movers(self.base / "_moved.cbor",  # (who moved here from an older version: archive)
                             lambda iid: next((self.host.site_url(x["name"]) for x in self.host.sites()
                                               if x.get("iid") == iid), None))
        self._prune_sessions()
        self._stop = threading.Event()
        self.sync_every = sync_every
        self.idle_every = IDLE_SYNC_S
        self.events_wait = EVENTS_WAIT_S
        # wake-ups: this server's push service and content host tell us, in-process
        self._kick = threading.Event()
        self._index = threading.Lock()
        self._by_mailbox: dict[bytes, str] = {}  # (push mailbox -> account name)
        self._by_site: dict[str, set[str]] = {}  # (site here -> names of the accounts following it)
        self._indexed: dict[str, tuple[bytes | None, frozenset[str]]] = {}  # (name -> its mailbox, sites)
        self._follows: dict[str, dict[bytes, list[str]]] = {}  # (name -> who it follows elsewhere, where)
        # signed-in accounts closed for now (Web.sweep): name -> {"synced", "woken"}; opened to sync
        self._closed: dict[str, dict] = {}
        self._waking: set[str] = set()
        self._waker = ThreadPoolExecutor(max_workers=WAKING_AT_ONCE, thread_name_prefix="web-wake")
        self._parts_at = 0.0
        self._swept = 0.0
        from .relays import Relays

        push = self.roles.get("/push")  # (other servers' head relays: read once for everyone here)
        self.relays = Relays(self.net, self.fetcher,
                             {"svc": push, "url": self.public + "push/"} if isinstance(push, Push) else None,
                             here=self.public)
        self._relay_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="web-relays")
        self._relay_reading: set[str] = set()
        if isinstance(self.roles.get("/push"), Push):
            self.roles["/push"].on_mailbox.append(self._mailbox_woken)
        if self.host is not None:
            self.host.on_change.append(self._site_changed)
        agg = getattr(self.roles.get("/heads"), "agg", None)  # (the head relay: sites elsewhere that ping it)
        if agg is not None:
            if agg.followers_min > 0:
                agg.trusted.followed = lambda: self.followed(agg.followers_min)
            agg.on_head.append(self._head_changed)
        if bus is not None:  # (and the other workers, whose accounts they may be)
            if isinstance(self.roles.get("/push"), Push):
                self.roles["/push"].on_mailbox.append(lambda mid: bus.publish("mailbox", mid.hex()))
            self.host.on_change.append(lambda name: bus.publish("site", name))
            if agg is not None:
                agg.on_head.append(lambda iid: bus.publish("head", iid.hex()))
        if placement is not None:
            placement.start(on_fenced=self._fenced)
        self.background = background  # (False: tests; long work done while they wait)
        self._waiting = 0  # (pages waiting on GET /app/events now)
        self._late_at: tuple[float, tuple[int, float]] = (0.0, (0, 0.0))
        self._gauges()
        if background:
            threading.Thread(target=self._background, name="web-sync", daemon=True).start()

    def stop(self):
        self._stop.set()
        self._waker.shutdown(wait=False, cancel_futures=True)
        self._relay_pool.shutdown(wait=False, cancel_futures=True)
        for acct in list(self.accounts.values()):
            acct.finish_publishing()
            acct.client = None  # (releases pages waiting for a change)
            acct.close()
        for part in self.parts:
            part.stop()
        if self.visitors is not None:
            self.visitors.stop()
        for d in self.devices.values():
            d.close()
        if self.place is not None:
            self.place.stop()
        spool = getattr(self.host.bucket, "spool", None)
        if spool is not None:
            spool.stop()  # (what's queued stays queued: uploaded when the server starts again)

    def _fenced(self):
        """This worker's heartbeat has lapsed: another may take its accounts, so it lets them go."""
        for acct in list(self.accounts.values()):
            self._unload(acct)
        with self._index:
            for name in list(self._closed):
                self._forget(name)
        with self.lock:
            self.sessions.clear()  # (in memory only: the sign-ins themselves go on, wherever they're served)

    def has(self, part: str) -> bool:
        return any(p.name == part for p in self.parts)

    def person(self, handle: str, acct: Account | None = None) -> bytes | None:
        """Who a handle (`coulomb.handles.key`'s form) names: a site here by any name it has
        had (`alice`, or `alice@` this server), else whoever a server's handle or a domain
        checks out as (`Checker.lookup`: one lookup at most; within `acct`'s limits, the
        viewer's, or else its address's: `_visitor_rate`)."""
        from coulomb.handles import Budget, kind

        name, at, host = handle.partition("@")
        if kind(handle) == "local" or (at and host == self.host.handle_host()):
            site = self.host.kv.getc(self.host.NS, "site/" + self.host.resolve(name))
            return site["iid"] if site is not None else None
        lookups = getattr(acct, "lookups", None)
        if lookups is not None:
            return lookups(handle, Budget(1))
        return self.handles.lookup(handle, Budget(1), self._visitor_rate(current_peer.get()))

    def _faded(self, u: dict) -> bool:
        days, posts, _ = self.unchecked
        return time.time() * 1000 - u["seen"] >= days * 86_400_000 and u["posts"] >= posts

    def _staff_hold(self, iid: bytes) -> bytes | None:
        """(coulomb.moderation's `hold`.) The self-recovery a staff member is held for: as this
        server's directory saw it (or as they made it here, at once), not yet trusted by an owner,
        and -- only with `unchecked_staff_fades` -- not yet faded."""
        now = time.monotonic()
        hit = self._holds.get(iid)
        if hit is not None and now - hit[0] < 10:
            u = hit[1]
        else:
            d = self._directory()
            u = d.run(lambda app: app.unchecked(iid)) if d is not None else None
            made = self._made_here.get(iid)
            if not u and made is not None and now - made[0] < 600:  # (made here; the directory not caught up)
                u = made[1]
            self._holds[iid] = (now, u)
        if not u:
            return None
        digest = bytes.fromhex(u["digest"])
        if self.host.mod.trusted_recovery(digest) or (self.unchecked_staff_fades and self._faded(u)):
            return None
        return digest

    def unchecked_banner(self, acct, sess, iid: bytes, back: str, follows: bool, u: dict | None) -> tuple[str, str]:
        """(why, the profile's note with the choice) for someone recovered without their recovery
        key (C.P.7), as `unchecked_note` decides for this reader; ("", "") if not."""
        warn = self.unchecked_note(acct, iid, u, follows) if u else ""
        if not warn:
            return "", ""
        return warn, (f"<div class=unchecked-note><p>{_e(warn)}</p><p class=muted>Their device signed it; their "
                      "recovery key didn't. People do this after losing that key, and so might someone who took "
                      "their device.</p>" + button(sess, "trust-recovery", "Trust it", back, digest=u["digest"])
                      + "</div>")

    def unchecked_note(self, acct, owner: bytes, u: dict, follows: bool) -> str:
        """Why `owner` is marked for this reader (C.P.7: their latest recovery was made by
        their own device, `u` the evidence: App.unchecked), or "": not marked -- the reader
        trusted it; or doesn't follow them, and it's been `unchecked` days and posts since."""
        if not u:
            return ""
        if acct is not None and u["digest"] in acct.p.trusted_recoveries():
            return ""
        if not follows and self._faded(u):
            return ""
        return f"Recovered on {day_of(u['seen'])} without their recovery key."

    def _visitor_rate(self, address: str, what: str = "lookups") -> handles_mod.Rate:
        """Handle lookups (or `what` "searches") someone not signed in may start from one
        address (an IPv6 one by its /64: `visitor_lookups`, `visitor_searches`: a few at once,
        then a few a minute), the last CACHE_MAX addresses remembered."""
        per_minute, burst = self.visitor_searches if what == "searches" else self.visitor_lookups
        key = (what, _addr_key(address) or address)
        with self.lock:
            rate = self._visitors_rates.pop(key, None) or handles_mod.Rate(
                per_minute / 60, burst, kind=("search" if what == "searches" else "lookups") + ".visitor")
            self._visitors_rates[key] = rate
            while len(self._visitors_rates) > handles_mod.CACHE_MAX:
                self._visitors_rates.pop(next(iter(self._visitors_rates)))
        return rate

    def site_view(self, path: str) -> str | None:
        """Our own page for a site's published page ("<name>/<path>"), for a
        browser that opened it: their posts, tags, a tag, a post. None:
        not a page (the file itself is served)."""
        from microblog.views import tag_slug

        social = next((p for p in self.parts if p.name == "social"), None)
        name, _, rest = path.partition("/")
        store = self.host.resolve(name)
        site = next((s for s in self.host.sites() if s["store"] == store), None)
        if social is None or site is None or not (rest == "" or rest.endswith(".html")):
            return None
        base = "/@" + site["name"]
        if rest.startswith("post/"):
            return "/app/post/" + urllib.parse.quote(rest[len("post/"):-len(".html")])
        if rest == "tags.html":
            return base + "/tags"
        if rest.startswith("tag/"):
            slug = rest[len("tag/"):].split("/")[0].removesuffix(".html")
            tags = social.directory.run(lambda app: app.tags_of(site["iid"])) if social.directory else {}
            t = next((t for t in tags if tag_slug(t) == slug), None)
            return base + "/tags" + ("/" + urllib.parse.quote(t, safe="") if t is not None else "")
        return base

    # --- background sync --------------------------------------------------------------------

    def _gauges(self):
        """What the server's numbers read now and then (coulomb.metrics: Moderation → Server)."""
        from coulomb import metrics

        metrics.gauge("accounts.open", lambda: len(self.accounts))
        metrics.gauge("accounts.closed", lambda: len(self._closed))  # (signed in, closed for now)
        metrics.gauge("sessions", self._sessions)
        metrics.gauge("pages.waiting", lambda: self._waiting)
        metrics.gauge("sync.late", lambda: self._late()[0])
        metrics.gauge("sync.late_s", lambda: self._late()[1])
        metrics.gauge("disk.free_gb", lambda: shutil.disk_usage(self.base).free / 2**30)

    def _sessions(self) -> int:
        """Sign-ins: kept (in files: counted when they're pruned, every PRUNE_S, and as they
        come and go here in between), or this process's."""
        return self._kept if self.remember_s else len(self.sessions)

    def _kept_by(self, n: int):
        with self.lock:
            self._kept = max(0, self._kept + n)

    def _late(self) -> tuple[int, float]:
        """`late()`, worked out once for both its numbers (read one after the other)."""
        at, v = self._late_at
        if time.monotonic() - at > 1:
            v = self.late()
            self._late_at = (time.monotonic(), v)
        return v

    def late(self, now: float | None = None) -> tuple[int, float]:
        """Accounts past due for a sync (by more than LATE_S, not syncing now), and how late
        the latest is (seconds)."""
        now = time.time() if now is None else now
        lates = []
        for acct in list(self.accounts.values()):
            if acct.syncing or acct.client is None or not acct.synced:
                continue
            every = self.sync_every if now - acct.seen < ACTIVE_S else self.idle_every
            lates.append(now - acct.synced - every)
        with self._index:
            closed = [c["synced"] for n, c in self._closed.items() if n not in self._waking]
        lates += [now - t - CLOSED_SYNC_S for t in closed]
        lates = [x for x in lates if x > LATE_S]
        return len(lates), max(lates, default=0.0)

    def _background(self):  # pragma: no cover -- a thread (tests call sync_due and sync_all)
        while not self._stop.is_set():
            self._kick.wait(TICK_S)
            self._kick.clear()
            if not self._stop.is_set():
                self.sync_due()

    def sync_due(self, now: float | None = None, wait: bool = False) -> list[str]:
        """Sync the accounts that are due: woken, or (with a page open) every
        `sync_every`, else every `idle_every`. Returns their names."""
        now = time.time() if now is None else now
        due = []
        for acct in list(self.accounts.values()):
            if acct.syncing or acct.client is None:
                continue
            every = self.sync_every if now - acct.seen < ACTIVE_S else self.idle_every
            if acct.woken or now - acct.synced >= every:
                due.append(acct)
        futs = [f for f in (self._start_sync(a) for a in due) if f is not None]
        with self._index:
            wake = [n for n, c in self._closed.items()
                    if n not in self._waking and (c["woken"] or now - c["synced"] >= CLOSED_SYNC_S)]
            self._waking.update(wake)
        futs += [self._waker.submit(self._sync_closed, n) for n in wake]
        active = any(now - a.seen < ACTIVE_S for a in list(self.accounts.values()))
        for url in self.relays.due(active, now):
            if url not in self._relay_reading:
                self._relay_reading.add(url)
                futs.append(self._relay_pool.submit(self._read_relay, url))
        if wait:
            for f in futs:
                f.result()
        if self.bus is not None:
            for topic, key in self.bus.poll():
                try:
                    if topic == "mailbox":
                        self._mailbox_woken(bytes.fromhex(key))
                    elif topic == "site":
                        self._site_changed(key)
                    elif topic == "head":
                        self._head_changed(bytes.fromhex(key))
                except ValueError:
                    pass
        if now - self._swept >= SWEEP_S:
            self._swept = now
            self.sweep(now)
        if now - self._parts_at >= self.sync_every:
            self._parts_at = now
            for part in self.parts:
                part.background(wait)
            self.moves.background(wait)
            if self.visitors is not None:
                self.visitors.background(wait)
        return [a.name for a in due]

    def _start_sync(self, acct: Account):
        acct.syncing, acct.woken = True, False
        try:
            return acct.pool.submit(self._sync, acct)
        except RuntimeError:  # closed meanwhile
            acct.syncing = False
            return None

    def _wake(self, acct: Account):
        acct.woken = True
        self._kick.set()

    def _read_relay(self, url: str):
        """(A relay thread.) What changed there: the accounts following it here sync now."""
        try:
            for iid in self.relays.read(url):
                self._head_changed(iid)
        finally:
            self._relay_reading.discard(url)

    def _mailbox_woken(self, mid: bytes):
        """This server's push service woke a mailbox: if it's an account's, sync it now (if it's
        a relay's we gave a wake token, read that relay)."""
        if self.relays.woken(mid):
            push = self.roles["/push"]
            push.kv.delete(push.NS, "m/" + mid.hex())
            self._kick.set()
            return
        with self._index:
            name = self._by_mailbox.get(mid)
            closed = self._closed.get(name) if name is not None else None
            if closed is not None:
                closed["woken"] = True
        if name is None:
            return
        push = self.roles["/push"]
        push.kv.delete(push.NS, "m/" + mid.hex())  # (taken: nobody else waits on it)
        acct = self.accounts.get(name)
        if acct is not None:
            with contextlib.suppress(Exception):  # (locked meanwhile: its next sync asks anyway)
                acct.p.repo.dm.woken()
            dev = self.devices.get(name)
            if dev is not None and dev.mailbox == mid:
                acct.changed("chat")  # (the browser device's: open pages' devices sync and read their inbox)
            self._wake(acct)
        elif closed is not None:
            self._kick.set()

    def _site_changed(self, name: str):
        """A site on this host changed: the accounts following it sync now (and
        the account itself, when another of its devices published)."""
        with self._index:
            names = list(self._by_site.get(name, ()))
            for n in names:
                if n in self._closed:
                    self._closed[n]["woken"] = True
        for n in names:
            acct = self.accounts.get(n)
            if acct is None:
                self._kick.set()
            elif not (self.host.resolve(n) == name and acct.syncing):  # (not its own publish, from this sync)
                self._wake(acct)

    def followed(self, least: int) -> list[tuple[bytes, list[str]]]:
        """Identities elsewhere that at least `least` accounts here follow, with where they are
        (what the head relay may carry, if they name it)."""
        with self._index:
            counts: dict[bytes, int] = {}
            where: dict[bytes, list[str]] = {}
            for follows in self._follows.values():
                for iid, locs in follows.items():
                    counts[iid] = counts.get(iid, 0) + 1
                    where.setdefault(iid, locs)
        return [(iid, where[iid]) for iid, n in counts.items() if n >= least]

    def _head_changed(self, iid: bytes):
        """The head relay saw `iid` publish (pinged, or checked): the accounts here following
        it sync now. (Its sites here wake them already, through `_site_changed`.)"""
        with self._index:
            names = [n for n, f in self._follows.items() if iid in f]
            for n in names:
                if n in self._closed:
                    self._closed[n]["woken"] = True
        for n in names:
            acct = self.accounts.get(n)
            if acct is None:
                self._kick.set()
            else:
                self._wake(acct)

    def _sync_closed(self, name: str):
        """(A waker thread.) A closed account woken or due: opened with a sign-in's key,
        synced (notifications go out), and closed again unless a page came meanwhile."""
        try:
            with self.lock:
                sess = next((s for s in self.sessions.values() if s.name == name), None)
            if sess is None:
                with self._index:
                    self._forget(name)
                return
            try:
                acct = self._load(name, lambda c: c.unlock_key(sess.key))
            except NotOwner:  # (another worker has it open: it syncs it)
                with self._index:
                    if name in self._closed:
                        self._closed[name] = {"synced": time.time(), "woken": False}
                return
            except ValueError:
                with self._index:
                    self._forget(name)
                return
            fut = self._start_sync(acct) if not acct.syncing else None
            if fut is not None:
                fut.result()
            if time.time() - acct.seen >= ACTIVE_S:
                self._unload(acct, keep=True)
        except Exception as e:  # noqa: BLE001 -- tried again when due
            print(f"web: waking {name}: {e!r}", file=sys.stderr, flush=True)
        finally:
            with self._index:
                self._waking.discard(name)

    def _forget(self, name: str):
        """(Under _index.) Its wake-ups no longer matter here: not open, not signed in."""
        self._closed.pop(name, None)
        self._follows.pop(name, None)
        self.relays.forget(name)
        mailbox, local = self._indexed.pop(name, (None, frozenset()))
        if mailbox is not None and self._by_mailbox.get(mailbox) == name:
            del self._by_mailbox[mailbox]
        for n in local:
            self._by_site.get(n, set()).discard(name)

    def _reindex(self, acct: Account):
        """(On the account's thread, after a sync.) Its push mailbox and the sites here it follows."""
        from coulomb.sync import subscriptions

        info = acct.p.push_info()
        mailbox = info["mailbox"] if info and info["url"].startswith(self.public) else None
        dm = acct.p.repo.dm
        push = dm.st.get("push") or {}  # (woken here for each new inbox item and note: routine syncs ask on wake-ups)
        dm.woken_inbox = mailbox is not None and push.get("channel") is None and bool(push.get("watched", {}).get("inbox"))
        if mailbox is None and acct.name in self.devices:  # (switched over: the browser device's)
            mailbox = self.devices[acct.name].mailbox
        prefix = self.host.sites_url if self.host is not None else None
        local = {self.host.resolve(n) for n in
                 {acct.name} | {loc[len(prefix):].split("/")[0]
                                for sub in subscriptions(acct.p.repo.store).values() for loc in sub["locations"]
                                if prefix and loc.startswith(prefix)}}
        name = acct.name
        subs = subscriptions(acct.p.repo.store)
        here = {self.host.sites_url, self.public + "s/"} if self.host is not None else set()
        elsewhere = {iid: list(sub["locations"]) for iid, sub in subs.items()
                     if not any(loc.startswith(tuple(here)) for loc in sub["locations"])}
        self.relays.set_follows(name, elsewhere, acct.p.repo.store.authority)
        with self._index:
            self._follows[name] = elsewhere
            had, had_local = self._indexed.get(name, (None, frozenset()))
            if had != mailbox:
                if had is not None and self._by_mailbox.get(had) == name:
                    del self._by_mailbox[had]
                if mailbox is not None:
                    self._by_mailbox[mailbox] = name
            for n in had_local - local:
                self._by_site.get(n, set()).discard(name)
            for n in local - had_local:
                self._by_site.setdefault(n, set()).add(name)
            self._indexed[name] = (mailbox, frozenset(local))

    def sync_all(self, wait: bool = False):
        """Fetch and publish for every signed-in account (on its thread), due or not."""
        futs = []
        for acct in list(self.accounts.values()):
            if acct.client is None:
                continue
            if acct.syncing:  # (one under way: waited for, as its thread runs them in turn)
                if wait:
                    try:
                        futs.append(acct.pool.submit(lambda: None))
                    except RuntimeError:  # (closed meanwhile)
                        pass
                continue
            f = self._start_sync(acct)
            if f is not None:
                futs.append(f)
        if wait:
            for f in futs:
                f.result()
        for part in self.parts:
            part.background(wait)
        self.moves.background(wait)
        if self.visitors is not None:
            self.visitors.background(wait)
        if wait:  # (and what's on its way to the sites' bucket, there)
            spool = getattr(self.host.bucket, "spool", None)
            if spool is not None:
                spool.drain()

    def _sync(self, acct: Account) -> int:
        from coulomb import metrics

        t = time.perf_counter()
        try:
            with polling():  # (a timer's, or a wake-up's: other hosts asked politely)
                n = acct.p.sync()
            acct.p.flush()
            if n:
                acct.changed("posts")
            self._page_news(acct)
            for part in self.parts:
                part.synced(acct)
            self.notifier.synced(acct)
            self._reindex(acct)
            acct.sync_error = None
            self._about(acct)
            return n
        except Exception as e:  # noqa: BLE001 -- shown on the page, tried again
            acct.sync_error = str(e) or type(e).__name__
            print(f"web: syncing {acct.name}: {acct.sync_error}", file=sys.stderr, flush=True)
            return 0
        finally:
            acct.synced, acct.syncing = time.time(), False
            metrics.observe("sync", (time.perf_counter() - t) * 1000)

    # --- HTTP -------------------------------------------------------------------------------

    def handle(self, method: str, path: str, body: bytes, headers: dict) -> tuple[int, dict, bytes]:
        try:
            status, out_headers, out = self._handle(method, path, body, headers)
        except NotOwner as e:  # (one of several workers: coulomb.placement, coulomb.router)
            if e.owner:
                return 421, {"Content-Type": "text/plain", OWNER_HEADER: e.owner}, b"held elsewhere"
            return 503, {"Content-Type": "text/plain", "Retry-After": "1"}, b"a moment, please"
        sess = self._session_seen.get()
        if sess is not None and sess.reissue and "Set-Cookie" not in out_headers and sess.token in self.sessions:
            sess.reissue = False
            left = int(sess.expires - time.time()) if self.remember_s else None
            out_headers = {**out_headers, "Set-Cookie": self._cookie(f"{sess.name}.{sess.token}", left)}
        return status, out_headers, out

    def _handle(self, method: str, path: str, body: bytes, headers: dict) -> tuple[int, dict, bytes]:
        self._session_seen.set(None)
        path, _, qs = path.partition("?")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(qs).items()}
        query.pop("_part", None)
        query.pop("_from", None)
        if headers.get("x-part"):  # (pieces of the page, for its script: see web_chat)
            query["_part"] = headers["x-part"]
            if headers.get("x-from"):  # (a chat's script: what it shows, from its oldest; see web_chat)
                query["_from"] = headers["x-from"]
        current_part.set(query.get("_part") or "")
        if path in ("/", "/app"):
            return 303, {"Location": "/app/"}, b""
        if path.startswith("/@"):  # (someone's page by name: /@alice, /@alice@host, /@alice.example)
            path = "/app/people/" + path[1:]
        if self.static_app and path.startswith("/static-app/") and method in ("GET", "HEAD"):
            return self._static_app(path[len("/static-app/"):], query)
        if path in STATIC and method in ("GET", "HEAD"):
            ctype, data = STATIC[path]()
            return 200, {"Content-Type": ctype, "Cache-Control": "public, max-age=3600",
                         "X-Content-Type-Options": "nosniff"}, data
        if path == "/app/forgot" and method in ("GET", "HEAD"):
            return self._page(None, "Forgot", self.forgot.page())
        if path.startswith("/app/forgot/") and method in ("GET", "HEAD"):  # (the asking browser's page)
            return self.forgot.waiting(path[len("/app/forgot/"):].strip("/"))
        if path.startswith("/app/confirm-email/") and method in ("GET", "HEAD"):
            return self._page(None, "Email", self.forgot.confirm(path[len("/app/confirm-email/"):].strip("/")))
        if path.startswith("/app/reset/") and method in ("GET", "HEAD"):  # (a stand-in reset's link)
            return self._page(None, "Reset", self.stand.page(path[len("/app/reset/"):].strip("/")))
        if path.startswith("/app/join/") and method in ("GET", "HEAD"):
            return self._join(path[len("/app/join/"):].strip("/"))
        if path.startswith("/app/inbox/") and method in ("GET", "HEAD"):
            return self._inbox_file(path[len("/app/inbox/"):])
        if (path == "/app/sw.js" or self.browser_device and path in ("/app/page.js", "/app/page-worker.js",
                                                                      "/app/page-py.zip")) and method in ("GET", "HEAD"):
            return self._page_asset(path)
        if self.place is not None and not self.place.ok():
            raise NotOwner(None)  # (this worker is fenced off: see coulomb.placement)
        sess = self._session(headers)
        self._session_seen.set(sess)
        if path.startswith("/app/passkey/") and method == "POST" and path != "/app/passkey/remove":  # (passkey.js: JSON)
            return self.passkey_pages.handle(path[len("/app/passkey/"):], body, sess, headers.get(PEER))
        if path.startswith("/app/private/") and method == "POST":
            if not self.browser_device:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            return self._private(path[len("/app/private/"):], body, headers, sess)
        reader_zone.set(zone(_cookie(headers, TZ_COOKIE)))
        site_media.set(self._site_media if self.host.separate else None)
        current_path.set(path)
        current_peer.set(headers.get(PEER) or "")
        form: dict = {}
        files: list = []
        if method == "POST" and not _same_origin(headers, self.public):
            return 403, {"Content-Type": "text/plain"}, b"forbidden"
        if method == "POST":
            ctype = headers.get("content-type", "")
            if ctype.startswith("multipart/form-data"):
                if sess is None and path != "/app/move-in":
                    return 303, {"Location": "/app/"}, b""
                form, files = _multipart(ctype, body)
            elif len(body) > MAX_FORM:
                return 413, {"Content-Type": "text/plain"}, b"too large"
            else:
                form = {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", "replace"),
                                                                   keep_blank_values=True).items()}
            if path not in ("/app/login", "/app/signup", "/app/reset", "/app/forgot", "/app/forgot/set", "/app/kdf", "/app/reports/new", "/app/move-in",
                            "/app/move-in/open", "/app/moved"):
                if sess is None:
                    return 303, {"Location": "/app/"}, b""
                if not secrets.compare_digest(form.get("csrf", ""), sess.csrf):
                    return 403, {"Content-Type": "text/plain"}, b"stale form: go back and reload the page"
        elif method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET, POST"}, b""
        route = path[len("/app/"):].strip("/")
        try:
            if sess is not None and (gone := self.admin.suspension(sess.name)) is not None:
                return self._suspended(sess, gone)
            if route == "reports/new":
                return self._report(method, form, sess, query, headers.get(PEER))
            if method == "POST":
                return self._post(route, form, files, sess)
            if route.startswith("about/") and method in ("GET", "HEAD"):  # (the server's own pages)
                got = self.text.page(route[6:])
                if got is not None:
                    return self._page(sess, got[0], f"<article class='server-page text'>{got[1]}</article>")
            if sess is None and self.visitors is not None and method in ("GET", "HEAD"):
                out = self.visitors.page(route, query)  # (what anyone may read here)
                if out is not None:
                    return out
            if sess is None:  # (something shared: back to it once signed in)
                return self._page(None, "Coulomb", self._welcome(next_=shared(query) if route == "share" else None))
            acct = self.accounts.get(sess.name)
            if acct is None:
                return self._signed_out(sess)
            acct.seen = time.time()  # (a page is open: it syncs often)
            return self._get(route, acct, sess, query)
        except NotOwner:
            raise
        except Exception as e:  # noqa: BLE001 -- shown, not a server error
            if method == "POST" and sess is not None:
                sess.flash = ("err", str(e) or type(e).__name__)
                return 303, {"Location": _back(form)}, b""
            print(f"web: {method} {path}: {e!r}", file=sys.stderr, flush=True)
            return 500, {"Content-Type": "text/plain; charset=utf-8"}, b"Something went wrong."

    def _get(self, route: str, acct: Account, sess: Session, query: dict | None = None):
        parts = route.split("/", 1)
        arg = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        if route == "events":
            return self._events(acct, query or {})
        if route == "share":  # (the PWA's share target; before the page is drawn, wherever that is)
            to = shared(query or {}, lambda u: _address(acct, u)) if any(p.name == "social" for p in self.parts) \
                else None
            if to is None:
                sess.flash = ("err", "Nothing to post about: no link in what was shared.")
            return 303, {"Location": to or "/app/"}, b""
        if self._in_browser(acct, route):
            # (switched over: only the page's device can draw this; page.js puts it in, or asks to sign in)
            return self._page(sess, "Coulomb", f"<p class=muted data-device>Opening…</p>"
                                               f"<div data-device-key hidden>{button(sess, 'logout', 'Sign in again', '/app/')}"
                                               f" to open this here.</div>", wide=True)
        if route == "notify/what":  # (for the service worker, when a push came)
            return 200, {"Content-Type": "application/json", "Cache-Control": "no-store"}, \
                json.dumps(self.notifier.what(acct)).encode()
        if route == "people":
            return self._page(sess, "People", acct.run(self._people, acct, sess, query or {}))
        if route in MOVED:  # (old addresses of settings)
            return 303, {"Location": MOVED[route]}, b""
        if parts[0] == "settings":
            return self._settings(acct, sess, arg)
        if route == "controller/confirm":
            return self._page(sess, "Confirm with your passkey", self._controller_confirm(sess))
        if route == "recovery":
            keys, sess.recovery = sess.recovery, None  # (once: this server keeps no copy)
            if not keys:
                return 303, {"Location": "/app/"}, b""
            greet, sess.greet = self.text.html("first_run") if sess.greet else "", False
            return self._page(sess, "Your recovery key", greet + (
                "<h2>Your recovery key</h2><p>It takes your identity back from this server, or anywhere else, "
                "if you lose access. Write it down and keep it offline. It isn't kept here and can't be shown again."
                f"</p><pre class=key>{_e(' '.join(keys))}</pre><p><a href=/app/>I've written it down</a></p>"))
        if route == "box-key":
            key, sess.box_key = sess.box_key, None  # (once: no copy is kept)
            if not key:
                return 303, {"Location": "/app/settings/sign-in"}, b""
            return self._page(sess, "Your box backup key", (
                "<h2>Your box backup key</h2><p>Keep it offline, apart from your recovery key. It can't be shown "
                f"again.</p><pre class=key>{_e(key)}</pre><p><a href=/app/settings/sign-in>I've written it down</a></p>"))
        out = self.admin.page(route, acct, sess, query or {})
        if out is not None:
            return out
        for part in self.parts:
            out = part.page(parts, arg, acct, sess, query or {})
            if out is not None:
                return out
        if route == "":  # (no part takes the front page: the first one's)
            return 303, {"Location": self.parts[0].home}, b""
        return 404, {"Content-Type": "text/plain"}, b"not found"

    def _events(self, acct: Account, query: dict):
        """A long poll for an open page: {"chat": n, "posts": n, "unread": n, "build": the pages' build},
        answered once a version differs from the ones it has (?chat=&posts=),
        or after a while. Waits on this request's thread, not the account's."""
        from coulomb import metrics

        metrics.waiting()
        for part in self.parts:
            part.watching(acct, query)
        try:
            seen = {k: int(query[k]) for k in ("chat", "posts")}
        except (KeyError, ValueError):
            seen = None
        devices = query.get("c") == "devices"  # (a code waiting for its device: asked again every few seconds)
        wait = min(self.events_wait, DEVICES_EVERY_S) if devices else self.events_wait
        with self.lock:
            self._waiting += 1
        try:
            got = dict(acct.versions) if seen is None else acct.wait_for_change(seen, wait)
        finally:
            with self.lock:
                self._waiting -= 1
        acct.seen = time.time()
        dots = acct.dots
        if self.admin.staff(acct):  # (open reports: Moderation's dot, kept up to date on an open page)
            dots = {**dots, "/app/admin": self.host.mod.open_count()}
        out = {**got, "unread": acct.unread, "unseen": acct.unseen, "dots": dots, "build": self.build}
        if devices:
            out["devices"] = len(acct.run(acct.p.device_requests))
        return 200, {"Content-Type": "application/json", "Cache-Control": "no-store",
                     "X-Content-Type-Options": "nosniff"}, json.dumps(out).encode()

    def _post(self, route: str, form: dict, files: list, sess: Session | None):
        if route == "login":
            return self._login(form)
        if route == "signup":
            return self._signup(form)
        if route == "reset":
            return self.stand.finish(form)
        if route == "forgot":
            return self.forgot.ask(form, current_peer.get())
        if route == "forgot/set":
            return self.forgot.set(form)
        if route == "move-in":
            return self.moves.move_in(form, files)
        if route == "move-in/open":
            return self.moves.move_in_open(form)
        if route == "moved":
            return self.moves.moved_get(form)
        if route == "kdf":
            return 200, {"Content-Type": "application/json", "Cache-Control": "no-store"}, \
                json.dumps(self._kdf_for(form.get("name", "").strip().lower())).encode()
        acct = self.accounts.get(sess.name)
        if acct is None:
            return self._signed_out(sess)
        acct.seen = time.time()
        if route == "logout":
            return self._logout(sess, acct)
        if route == "preview":
            return self._preview(acct, form)
        if route == "mentions":
            return self._mention_options(acct, form)
        if route == "webmention-pages":
            from microblog.syndication import canonical_url

            link = canonical_url((form.get("link") or "").strip()) or "" if form.get("link") else ""
            got = _webmention_takers(acct, form.get("text") or "", link)
            return 200, {"Content-Type": "application/json", "Cache-Control": "no-store"}, json.dumps(got).encode()
        if route == "archive/export":
            return self._export_archive(acct, sess, form)
        if route == "archive/export/part":
            return self._export_part(sess, form)
        if route == "move/rename":
            return self.moves.rename(acct, sess, form)
        if route == "move/away":
            return self.moves.move_away(acct, sess, form)
        if route == "move/parts":
            sess.flash = ("ok", self.moves.add_parts(sess.name, [f for f in files if f[0] == "part"]))
            return 303, {"Location": "/app/settings/archive"}, b""
        if route == "move/stop":
            self.moves.stop_copying(sess.name)
            return 303, {"Location": "/app/settings/archive"}, b""
        staff = self.admin.actions(acct, form, sess)
        if route in staff:  # (moderation: the server's own records, not the account's)
            do, msg = staff[route]
            do()
            sess.flash = ("ok", msg)
            return 303, {"Location": _back(form)}, b""
        p = lambda: acct.p
        own = {  # (the shell's; none of them publishes anything but follows and the profile)
            "refresh": (lambda: self._refresh(acct), None),
            "notify/on": (lambda: self.notifier.on(acct, form.get("endpoint", "")), "Notifications on."),
            "notify/off": (lambda: self.notifier.off(acct, form.get("endpoint") or None), "Notifications off."),
            "notify/test": (lambda: self.notifier.test(acct, form.get("endpoint", "")), None),
            "follow": (lambda: p().follow(*self._who(form)), "Following."),
            "unfollow": (lambda: p().unfollow(form["identity"]), "Unfollowed."),
            "petname": (lambda: p().set_petname(form["identity"], form.get("name") or None), "Saved."),
            "devices/code": (lambda: self._make_code(acct, sess, form), None),
            "devices/trust": (lambda: self.set_server_trust(acct, form.get("level", "")), "Saved."),
            "devices/cancel": (lambda: self._cancel_code(acct, sess), "Code cancelled."),
            "devices/approve": (lambda: self._approve(acct, sess, form), None),
            "devices/pasted": (lambda: self._pasted(acct, sess, form), None),
            "devices/cert-done": (lambda: (p().admin_out(drop=True), setattr(sess, "admin_cert", None)), None),
            "devices/admin": (lambda: p().install_admin(form.get("cert", "")), "This device may manage devices now."),
            "devices/box": (lambda: p().set_device_box(form["wid"], form.get("on") == "1"), "Saved."),
            "devices/revoke": (lambda: p().revoke_device(form["wid"]), "Revoked."),
            "devices/backup": (lambda: self._box_backup(acct, sess), None),
            "devices/restore": (lambda: self._restore_box(acct, form), None),
            "devices/controller": (lambda: self._take_over(acct, sess, form), None),
            "devices/check-key": (lambda: self._check_key(acct, form), None),
            "devices/self-recover": (lambda: self._self_recover(acct, sess, form), None),
            "devices/standin-on": (lambda: self._standin_on(acct, sess, form), None),
            "devices/standin-off": (lambda: self._standin_off(acct, sess, form), None),
            "devices/standin-cancel": (lambda: self.stand.cancel(acct.name), "Reset cancelled."),
            "forgot/approve": (lambda: self.forgot.answer(acct, True, form.get("code", "")), None),
            "trust-recovery": (lambda: p().trust_recovery(form.get("digest", ""), form.get("on") != "0"), None),
            "forgot/deny": (lambda: self.forgot.answer(acct, False), None),
            "recovery-contact": (lambda: self.forgot.set_contact(acct.name, form.get("email", ""),
                                                                 form.get("note", "")), None),
            "passkey/remove": (lambda: self._remove_passkey(acct, form.get("id", "")), "Removed."),
            "controller/passkey": (lambda: self._controller_to_passkey(acct, form), None),
            "password/new": (lambda: self._new_password(acct, sess, form), None),
            "devices/signing": (lambda: self._set_signing(acct, sess, form), None),
            "password": (lambda: self._change_password(acct, sess, form), None),
            "archive/import": (lambda: self._import_archive(acct, form, files), None),
            "profile": (lambda: self._set_profile(acct, form, files), "Saved."),
            "aggregate": (lambda: p().set_aggregate(form.get("level") or None), "Saved."),
            "relay": (lambda: p().set_relay(form.get("url") or None), "Saved."),
            "handles": (lambda: self._set_handles(acct, form), None),
            "labeler": (lambda: p().set_labeler(*self._who(form)), "Added."),
            "unlabeler": (lambda: p().set_labeler(form["identity"], on=False), "Removed."),
            "labeling": (lambda: p().set_labeling(form.get("on") == "1"), "Saved."),
            "syndication": (lambda: self._set_syndication(acct, form), "Saved."),
        }
        whose = {route: None for route in own}
        actions = dict(own)
        for part in self.parts:
            mine = part.actions(acct, sess, form, files)
            actions.update(mine)
            whose.update({route: part for route in mine})
        if route not in actions:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        do, msg = actions[route]
        cid = form.get("client_id", "")
        cid = cid if 8 <= len(cid) <= 64 and cid.replace("-", "").isalnum() else ""

        given = self._controller_key(acct.name, form)  # (an admin action, with the controller's passkey)

        def act():
            # (sent again from the browser's outbox, its answer lost: done once)
            if cid and self._done_before(acct.name, cid):
                return None
            with acct.p.controller_given(given) if given else contextlib.nullcontext():
                out = do()
            if cid:
                self._done(acct.name, cid)
            if route not in ("refresh", "devices/code", "devices/cancel", "devices/pasted", "devices/cert-done",
                             "devices/check-key", "password",
                             "password/new", "passkey/remove", "recovery-contact", "forgot/approve", "forgot/deny",
                             "devices/standin-cancel"):
                if self.publish_delay is None:
                    acct.p.flush()  # (publishing trouble is shown as the status; the background retries)
                else:
                    acct.publish_soon(self.publish_delay)  # (saved: it goes out after the page is served)
            return out

        again = bool(cid and self._done_before(acct.name, cid))
        taken = [] if again else self._take_web(acct, route, files)  # (posts an hour, uploads a day)
        if route in CARD_ROUTES and not acct.page_device and not again:
            _card_first(acct, form)  # (the page a link post is about, read here: the account's thread never waits on it)
        try:
            got = acct.run(act)
        except Locked as e:
            self._give_back(acct, taken)
            if given or "controller" not in str(e) or not acct.p.controller_kept_away:
                raise
            sess.replay = (route, {k: v for k, v in form.items() if isinstance(v, str) and k not in (
                "csrf", "controller_secret", "controller_cred", "client_id")})
            return 303, {"Location": "/app/controller/confirm"}, b""
        except Exception:
            self._give_back(acct, taken)  # (it didn't happen: not counted)
            raise
        if whose[route] is not None:
            whose[route].acted(route, form, acct)
        return 303, {"Location": acted(got, msg, form, sess)}, b""

    def _limits_of(self, acct: Account):
        mod = self.host.mod if self.host is not None else None
        return (mod.limits, acct.p.app.me) if mod is not None and acct.pid else (None, None)

    def _take_web(self, acct: Account, route: str, files: list) -> list[tuple[str, int]]:
        """Count what a web action writes against the account's limits (design C.Q.9): a post
        against "web.posts" (an hour), what it uploads against "web.media" (a day); refused past
        them (LimitError, shown). [(attribute, how much)], to give back if the action fails."""
        lim, me = self._limits_of(acct)
        if lim is None:
            return []
        taken: list[tuple[str, int]] = []
        try:
            if route in WEB_POSTS:
                lim.take(me, "web.posts")
                taken.append(("web.posts", 1))
            n = 0 if route in NOT_UPLOADS else sum(len(f[2]) for f in files)
            if n:
                lim.take(me, "web.media", n)
                taken.append(("web.media", n))
        except Exception:
            self._give_back(acct, taken)
            raise
        return taken

    def _give_back(self, acct: Account, taken: list[tuple[str, int]]):
        lim, me = self._limits_of(acct)
        for name, n in taken:
            lim.give_back(me, name, n)

    def security_txt(self) -> str:
        """/.well-known/security.txt (RFC 9116): whom to tell about a security problem here."""
        from datetime import UTC, datetime, timedelta

        expires = (datetime.now(UTC) + timedelta(days=365)).strftime("%Y-%m-%dT00:00:00Z")
        policy = self.text.links().get("contact")
        return (f"Contact: {self.security_contact}\nExpires: {expires}\n"
                + (f"Policy: {policy}\n" if policy else "") + f"Canonical: {self.public}.well-known/security.txt\n")

    def _mention_options(self, acct: Account, form: dict):
        """Who an @handle being typed may mean (app.js: a compose box's suggestions), as JSON."""
        q, among = (form.get("q") or "").strip()[:65], (form.get("in") or "")[:200]
        try:
            got = acct.run(lambda: acct.p.square_options(q[1:]) if q.startswith("+")
                           else acct.p.mention_options(q.lstrip("@"), among))
        except Exception:  # noqa: BLE001 -- (keys only in the browser, say: no suggestions)
            got = []
        return 200, {"Content-Type": "application/json", "Cache-Control": "no-store"}, json.dumps(got).encode()

    def _preview(self, acct: Account, form: dict):
        """A draft as it will be shown (microblog.text, as posts and messages are drawn): for
        a compose form's Preview. A post's (as=post): its #tags and @mentions linked as they'll be.
        Only as much as a post or message can hold is drawn (TEXT_MAX: a post's, and chat.app
        keeps a message's first 4000 too; a longer draft says so),
        and the account's worker is asked only when there are @handles to look up. A picture
        post's or a comment's (as=gallery): linked as the gallery's pages link them. An article's
        (as=article): as a post's, with the formatting the site draws (each picture placed is a
        figure[data-embed=N]: app.js shows the one chosen, which isn't sent until the article is)."""
        from gallery.schema import CAPTION_MAX
        from microblog.schema import ARTICLE_MAX
        from microblog.text import FEATURES

        gallery, article = form.get("as") == "gallery", form.get("as") == "article"
        text, post = _text(form, "text"), form.get("as") in ("post", "gallery", "article")
        most = CAPTION_MAX if gallery else ARTICLE_MAX if article else PREVIEW_MAX
        note = ""
        if len(text) > most:
            note = (f"<p class='flash err'>Too long to post: a {'caption' if gallery else 'article' if article else 'post'}"
                    " holds at most "
                    f"{most:,} characters, and this draft has {len(text):,}.</p>" if post else
                    f"<p class=muted>Only the first {most:,} characters are sent "
                    f"(this draft has {len(text):,}).</p>")
            text = text[:most]
        if not post:
            out = render_text(text)
        else:
            me, at, off, named = acct.identity or None, {}, [], {}
            if me is None or written_handles(text) or square_refs.written(text) or article:
                try:  # (else nothing to look up: no turn on its worker)
                    me, at, off, named = acct.run(lambda: (
                        acct.p.about()["identity"], acct.p.mentions(text, typing=True),
                        acct.p.post_look()["features_off"] if article else [], acct.p.square_refs(text)))
                except Exception:  # noqa: BLE001 -- (keys only in the browser, say: drawn without the links)
                    at, named = {}, {}
            people = "/app/gallery/people/" if gallery else "/app/people/"
            tags = "/app/gallery/tag/" if gallery else "/app/people/" + urllib.parse.quote(me or "") + "/tags/"
            out = render_text(text, (lambda t: tags + urllib.parse.quote(t, safe="")) if me or gallery else None,
                              at_href=square_refs.href(lambda h: people + urllib.parse.quote(at[h]) if h in at else None,
                                                       named, square_href),
                              features=[f for f in FEATURES if f not in off] if article else (),
                              image=(lambda n, alt: f"<figure class=inline data-embed={n}><span class=noimg>"
                                     f"[{_e(alt or f'image {n + 1}')}]</span></figure>") if article else None)
        link = (form.get("link") or "").strip() if form.get("as") == "post" else ""
        if link:  # (a link post: its card, as it'll be kept on the post)
            from microblog import render
            from microblog.syndication import canonical_url

            url = canonical_url(link)
            if url is None:
                out += "<p class='flash err'>The link isn't a page's http(s) address.</p>"
            else:
                card = _card_first(acct, {"link_on": "1", "link": url})
                web = {"rel": "reply" if form.get("link_as") == "reply" else "quote", "url": url,
                       **({"card": card} if card else {})}
                out += render.link_card_html(web, render.Links())
        if form.get("wm") == "1" and form.get("as") in ("post", "article"):
            out += _webmention_pages(acct, text, link)
        return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}, (note + out).encode()

    def _done_before(self, name: str, cid: str) -> bool:
        kv = getattr(self.host, "kv", None)
        return (kv.get(DONE_NS, f"{name}/{cid}") if kv is not None else self._done_ids.get((name, cid))) is not None

    def _done(self, name: str, cid: str):
        kv = getattr(self.host, "kv", None)
        if kv is not None:
            kv.put(DONE_NS, f"{name}/{cid}", b"1", DONE_TTL_MS)
        else:
            self._done_ids[(name, cid)] = True

    # --- moderation ---------------------------------------------------------------------------

    def _moderated(self, acct: Account):
        """What this server doesn't carry isn't shown to the account, whoever holds a copy
        (its own posts and messages excepted, marked with the reason: profile_common._unhidden,
        web_social.Links.note, web_chat)."""
        host = self.host  # (and @name, or @name@this-host, means a site on this host, too)
        at = host.handle_host()

        def directory():
            sites = [s for s in host.sites() if s["published"] and s.get("iid")]
            return {**{s["name"]: s["iid"] for s in sites}, **({f"{s['name']}@{at}": s["iid"] for s in sites} if at else {})}

        def names():
            d = self._directory()
            return d.names if d is not None else {}

        def rev():  # (what's offered as @handles is built again when this changes: a minute at most)
            d = self._directory()
            return (d.names_rev, int(time.time() // 600)) if d is not None else int(time.time() // 60)

        acct.p.app.directory = directory
        acct.p.app.directory_names = names
        acct.p.app.local_name, acct.p.app.here = host.site_name, self.here_host()
        acct.p.app.directory_rev = rev
        acct.lookups = Lookups(self, acct)  # (others' handles: looked up within the account's limits)
        acct.p.app.lookup_handle = acct.lookups
        mod = self.host.mod
        if mod is None:
            return
        me = acct.p.app.me

        def keep_cap() -> int | None:  # (what it keeps of others' here: at most its "web.keep" limit)
            from coulomb import keep
            from coulomb.limits import UNLIMITED

            v = mod.limits.value(me, "web.keep")
            return None if v == UNLIMITED else max(1, v // keep.MB)

        acct.p.repo.store.keep_cap = keep_cap

        def withheld(oid: bytes) -> str | None:
            did = mod.withheld_object(oid) or mod.withheld_room(oid)
            if did is None:
                return None
            return (mod.decision(did) or {}).get("reason", "")

        acct.p.withheld = withheld
        acct.p.hidden = lambda oid: withheld(oid) is not None

    def _suspension_note(self, d: dict) -> str:
        return (f"<p class='flash err'>This account is suspended on this server.</p><p>{_e(d['reason'])}</p>"
                f"<p class=muted>Decision <code>{d['id']}</code> · "
                f"<a href='/app/reports/new?about={d['id']}'>Appeal</a></p>")

    def _suspended(self, sess: Session, d: dict):
        """A suspended account's session ends; it's told why."""
        self._end(sess)
        acct = self.accounts.get(sess.name)
        if acct is not None:
            self._unload(acct)
        return 200, {"Content-Type": "text/html; charset=utf-8", "Set-Cookie": self._cookie("", 0)}, \
            self._page(None, "Coulomb", self._suspension_note(d) + self.text.html("appeal"))[2]

    def _report(self, method: str, form: dict, sess: Session | None, query: dict, address: str | None = None):
        """Anyone's report (signed in or not; `address`: where it came from, see serve.PEER)."""
        if self.host.mod is None:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        a = self.admin
        if method != "POST":
            return self._page(sess, "Report", self.text.html("report") + a.report_form(sess, query.get("about", "")))
        if sess is not None and not secrets.compare_digest(form.get("csrf", ""), sess.csrf):
            return 403, {"Content-Type": "text/plain"}, b"stale form: go back and reload the page"
        acct = self.accounts.get(sess.name) if sess is not None else None
        try:
            self.host.mod.report(form.get("kind", ""), a.subject_of(form.get("about", "")), form.get("text", ""),
                                 reporter=a.me(acct) if acct else None, contact=form.get("contact") or None,
                                 address=address)
        except ModerationError as e:
            return self._page(sess, "Report", a.report_form(sess, form.get("about", ""), str(e)))
        return self._page(sess, "Report", a.report_form(sess, done=True))

    # --- sessions ---------------------------------------------------------------------------

    def _session(self, headers: dict) -> Session | None:
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cookie_name and v:
                # "<name>.<token>": the name says where its account is held (coulomb.router); only
                # the token counts here. A cookie from before (the token alone) is given anew.
                hint, _, token = v.rpartition(".")
                sess = self.sessions.get(token)
                if sess is not None and self.remember_s and not self._session_file(token).exists():
                    self._end(sess)  # (signed out at another worker)
                    return None
                sess = sess or self._restore(token)
                if sess is not None and sess.expires < time.time():
                    self._end(sess)
                    return None
                if sess is not None and sess.name not in self.accounts:  # (closed meanwhile: Web.sweep)
                    try:
                        self._load(sess.name, lambda c, key=sess.key: c.unlock_key(key))
                    except ValueError:
                        self._end(sess)
                        return None
                if sess is not None and hint != sess.name:
                    sess.reissue = True
                return sess
        return None

    def _end(self, sess: Session):
        """A sign-in over (signed out, expired, ended for another)."""
        with self.lock:
            self.sessions.pop(sess.token, None)
        try:
            self._session_file(sess.token).unlink()
            self._kept_by(-1)
        except FileNotFoundError:
            pass

    def _unload(self, acct: Account, keep: bool = False):
        """An account closed: its stores, thread and memory let go. `keep`: still signed in
        (idle a while), so its wake-ups are kept and it's opened again to sync (Web.sync_due);
        otherwise it stops syncing until it's signed in to again."""
        with self.lock:
            if self.accounts.get(acct.name) is not acct:
                return  # (closed already)
            del self.accounts[acct.name]
        with self._index:
            if keep:
                self._closed[acct.name] = {"synced": acct.synced, "woken": False}
            else:
                self._forget(acct.name)
        acct.close()
        with self.lock:
            dev = self.devices.pop(acct.name, None) if acct.name not in self.accounts else None
        if dev is not None:
            dev.close()  # (its database: opened again with the account)
        if self.place is not None and acct.name not in self.accounts:
            self.place.release(acct.name)

    def sweep(self, now: float | None = None):
        """Ended sign-ins, and the accounts none holds (idle a while), let go."""
        now = time.time() if now is None else now
        with self.lock:
            gone = [s for s in self.sessions.values() if s.expires < now]
        for sess in gone:
            self._end(sess)
        if self.remember_s:  # (signed out at another worker)
            with self.lock:
                ended = [s for s in self.sessions.values() if not self._session_file(s.token).exists()]
            for sess in ended:
                self._end(sess)
        with self.lock:
            held = {s.name for s in self.sessions.values()}
            quiet = sorted((a for a in self.accounts.values() if not a.syncing and now - a.seen >= ACTIVE_S),
                           key=lambda a: a.seen)
            over = len(self.accounts) - LOADED_MAX
        closed = 0
        for acct in quiet:
            if acct.name not in held:
                self._unload(acct)
                closed += 1
            elif now - acct.seen >= RESIDENT_S or over > 0:  # (signed in, no page open: closed for now)
                self._unload(acct, keep=True)
                over -= 1
                closed += 1
        if closed:
            _give_back_memory()
        with self._index:
            for name in [n for n in self._closed if n not in held]:
                self._forget(name)
        if time.monotonic() - self._pruned >= PRUNE_S:  # (one past its time is refused anyway: _restore)
            self._prune_sessions()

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

    def _start(self, name: str, key: bytes, recovery: list[str] | None = None,
               flash: tuple[str, str] | None = None, to: str | None = None,
               greet: bool = False, passkey: bool = False) -> tuple[int, dict, bytes]:
        token = secrets.token_urlsafe(32)
        sess = Session(name, token, key, expires=time.time() + (self.remember_s or SESSION_S))
        with self.lock:
            mine = sorted((s for s in self.sessions.values() if s.name == name), key=lambda s: s.expires)
            self.sessions[token] = sess
        for old in mine[:max(0, len(mine) + 1 - SESSIONS_MAX)]:
            self._end(old)
        sess.recovery, sess.flash, sess.greet = recovery, flash, greet
        sess.passkey_at = time.time() if passkey else 0.0
        if self.remember_s:
            f = self._session_file(token)
            f.parent.mkdir(parents=True, exist_ok=True)
            sealed = self._token_vault(token).seal(key, name.encode())
            write_atomic(f, json.dumps({"name": name, "csrf": sess.csrf, "expires": sess.expires,
                                        "key": base64.b64encode(sealed).decode()}).encode(), mode=0o600)
            self._kept_by(1)
        acct = self.accounts.get(name)  # (its first fetch starts now, in the background; only its own)
        if acct is not None and not acct.syncing and acct.client is not None:
            self._start_sync(acct)
        return 303, {"Location": "/app/recovery" if recovery else to or "/app/",
                     "Set-Cookie": self._cookie(f"{name}.{token}", self.remember_s or None)}, b""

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
        sess = self.sessions[token] = Session(name, token, key, rec.get("csrf"), rec["expires"])
        sess.started = 0.0  # (signed in before a restart: not just now)
        return sess

    def _prune_sessions(self):
        """Expired kept sign-ins removed; the rest counted (Web._sessions)."""
        self._pruned, kept = time.monotonic(), 0
        d = self.base / "_sessions"
        for f in d.glob("*.json") if d.is_dir() else ():
            try:
                if json.loads(f.read_text())["expires"] < time.time():
                    f.unlink()
                else:
                    kept += 1
            except (OSError, ValueError, KeyError):
                f.unlink(missing_ok=True)
        with self.lock:
            self._kept = kept

    def _signed_out(self, sess: Session):
        self._end(sess)
        return 303, {"Location": "/app/", "Set-Cookie": self._cookie("", 0)}, b""

    def _logout(self, sess: Session, acct: Account):
        self._end(sess)
        if not any(s.name == sess.name for s in self.sessions.values()):
            self._unload(acct)
        return 303, {"Location": "/app/", "Set-Cookie": self._cookie("", 0)}, b""

    # --- accounts ---------------------------------------------------------------------------

    def _about(self, acct: Account):
        me = acct.p.whoami()
        acct.identity, acct.site = me["identity"], me["location"]
        acct.about = acct.p.about()
        if self.host.taken(acct.name):  # (its site's files: indexed or not, as its profile says)
            self.host.set_indexed(acct.name, acct.about.get("index", True))
        # (whether its pages run the browser device: it holds the messages, or is handing them back)
        acct.trust = self._server_trust(acct)
        acct.page_device = self.browser_device and (acct.trust == "posts" or self._handing_back(acct))

    def _handing_back(self, acct: Account) -> bool:
        if not (self.base / acct.name / "browser").exists():
            return False
        dev = self._device(acct.name)
        g = acct.p.repo.authority.writers.get(dev.wid) if dev.wid else None
        return g is not None and g.get("end") is None

    # --- the browser device (C.L.7) ------------------------------------------------------------

    def inbox_url(self, name: str) -> str:
        return f"{self.public}app/inbox/{name}/"

    def _inbox_file(self, rest: str):
        name, _, p = rest.partition("/")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name) or not p:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        data = BrowserDevice.read_file(self.base / self.moves.now_called(name) / "browser", p)
        if data is None:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        return 200, {"Content-Type": "application/octet-stream", "Cache-Control": "no-cache"}, data

    def _page_asset(self, path: str):
        """The service worker; the browser device's code: the page's script, the SharedWorker
        (CONFIG first: where Pyodide and our Python are), and our Python."""
        cache = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
        if path == "/app/sw.js":  # (and what it keeps for when there's no network: pwa)
            first = json.dumps(["/app/offline", _v("/app/style.css")]).encode()
            return 200, {"Content-Type": "text/javascript; charset=utf-8", **cache}, \
                b"const PRECACHE = " + first + b";\n" + _asset("sw.js")
        if path == "/app/page.js":
            return 200, {"Content-Type": "text/javascript; charset=utf-8", **cache}, _asset(path[len("/app/"):])
        if path == "/app/page-worker.js":
            config = {"pyodide": self.pyodide, "bundle": self._bundle_url(),
                      "every": BROWSER_SYNC_S}
            return 200, {"Content-Type": "text/javascript; charset=utf-8", **cache}, \
                pyodide_worker(config, "page_worker.js")
        return 200, {"Content-Type": "application/zip", "Cache-Control": "public, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, self._python_bundle()

    def _bundle_url(self) -> str:
        return "/app/page-py.zip?v=" + hashlib.sha256(self._python_bundle()).hexdigest()[:12]

    def _static_app(self, name: str, query: dict):
        """The app with no server (C.L.8) for anyone: a guide to setting it up on GitHub Pages,
        its zip, and its files, version.json among
        them, which copies are updated from (with CORS: from their own github.io). The files, not
        the app: it isn't run here."""
        from . import deploy, static_build

        if self._static_files is None:
            apps = self.apps if {"social", "chat"} <= set(self.apps) else None
            self._static_files = static_build.files(None, self.pyodide, apps, self.public + "static-app/")
        got = self._static_files
        cors = {"Access-Control-Allow-Origin": "*", "X-Content-Type-Options": "nosniff"}
        if name == "":
            return 200, {**HTML_HEADERS, "Cache-Control": "no-cache"}, deploy.guide(self.public + "static-app/").encode()
        if name == "coulomb-app.zip":
            if self._static_zip is None:
                self._static_zip = static_build.zipped(got)
            data = self._static_zip
            return 200, {"Content-Type": "application/zip", "Cache-Control": "no-cache",
                         "Content-Disposition": "attachment; filename=coulomb-app.zip", **cors}, data
        if name not in got or name in static_build.pages():
            return 404, {"Content-Type": "text/plain", **cors}, b"not here"
        # (only the bundle's name says its content: every other file is asked for anew, or a copy
        # updated after a redeploy gets the new version.json with a cached app.js, and refuses)
        fresh = ("public, max-age=31536000, immutable" if name.startswith("coulomb-") and name.endswith(".zip")
                 else "no-cache")
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        return 200, {"Content-Type": ctype, "Cache-Control": fresh, **cors}, got[name]

    def _python_bundle(self) -> bytes:
        """Our packages' Python files, zipped once per process."""
        if self._bundle is None:
            import importlib.util
            import io
            import zipfile

            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                for pkg in BUNDLED:
                    spec = importlib.util.find_spec(pkg)
                    root = Path(next(iter(spec.submodule_search_locations)))
                    for f in sorted(root.rglob("*")):
                        rel = f.relative_to(root.parent).as_posix()
                        if f.is_file() and "__pycache__" not in rel and f.suffix not in (".pyc", ".so", ".pyd"):
                            # (a fixed date: the same code, the same bundle -- and the same version, C.L.8)
                            z.writestr(zipfile.ZipInfo(rel, (2020, 1, 1, 0, 0, 0)), f.read_bytes(),
                                       zipfile.ZIP_DEFLATED)
            self._bundle = out.getvalue()
        return self._bundle

    def _private(self, op: str, body: bytes, headers: dict, sess: Session | None):
        """The browser device's requests (CBOR in, CBOR out): lease, chunks,
        change, device, feed. The session's CSRF token comes in a header."""
        cbor = {"Content-Type": "application/cbor", "Cache-Control": "no-store"}
        if not _same_origin(headers, self.public) or sess is None:
            return 403, {"Content-Type": "text/plain"}, b"forbidden"
        if not secrets.compare_digest(headers.get("x-csrf", ""), sess.csrf):
            return 403, {"Content-Type": "text/plain"}, b"stale page: reload it"
        acct = self.accounts.get(sess.name)
        if acct is None:
            return 401, {"Content-Type": "text/plain"}, b"signed out"
        try:
            req = decode(body) if body else {}
            if not isinstance(req, dict):
                raise TypeError("not a request")
            out = acct.run(lambda: self._private_op(acct, op, req))
        except LeaseError as e:
            return 409, cbor, encode({"error": str(e)})
        except (ValueError, KeyError, TypeError, CodecError) as e:
            return 400, cbor, encode({"error": str(e) or type(e).__name__})
        if out is None:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        return 200, cbor, encode(out)

    def _in_browser(self, acct: Account, route: str) -> bool:
        """Is this a page only the account's browser device can draw (C.L.7)?"""
        from .page_shell import Shell

        return bool(getattr(acct, "page_device", False)) and getattr(acct, "trust", "") == "posts" \
            and Shell.takes("/app/" + route)

    def _page_news(self, acct: Account):
        """(After a sync.) New in its browser device's feed: open pages ask
        for the chat again (and their page's device syncs first: page.js)."""
        dev = self.devices.get(acct.name)
        if dev is None or dev.wid is None:
            return
        from .browser_device import CONSUMER, LAG_MAX

        st = acct.p.repo.store
        rev = st.change_seq()
        if acct.page_rev and rev != acct.page_rev and dev.feed(acct.p.repo, acct.page_rev, ack=False)["items"]:
            acct.changed("chat")
        acct.page_rev = rev
        held = st.consumer_rev(CONSUMER)
        if held is not None and rev - held > LAG_MAX:  # (gone a long while: it starts from scratch)
            st.drop_consumer(CONSUMER)

    def _push_service(self) -> dict | None:
        """This server's push service, as a device sets it (`dm.set_push`)."""
        from coulomb.host import Host
        from coulomb.platform_push import b64url

        for path, svc in self.roles.items():
            if isinstance(svc, Push) and isinstance(self.roles.get("/host"), Host):
                web = svc.platforms.get("webpush")  # (the key browsers subscribe with, for notifications)
                return {"url": self.public + path.strip("/") + "/", "key": self.roles["/host"].key.public,
                        **({"vapid": b64url(web.public)} if web is not None else {})}
        return None

    def _device(self, name: str) -> BrowserDevice:
        with self.lock:
            if name not in self.devices:
                self.devices[name] = BrowserDevice(self.base / name / "browser")
            return self.devices[name]

    def _private_op(self, acct: Account, op: str, req: dict):
        """/app/private/<op> (the browser device's endpoints; None: no such op)."""
        do = getattr(self, PRIVATE_OPS[op]) if op in PRIVATE_OPS else None
        return None if do is None else do(acct, self._device(acct.name), acct.p, req)

    def _op_lease(self, acct: Account, dev: BrowserDevice, p, req: dict):
        """The browser device's lease: what it needs to start (C.L.7)."""
        push = self._push_service()
        web = {"public": self.public, "local": self.local_names(),
               "parts": [x.name for x in self.parts] + (["webpush"] if push and push.get("vapid") else []),
               "sites_url": self.host.sites_url, "name": acct.name}
        return {**dev.lease(), "inbox": self.inbox_url(acct.name), "identity": p.repo.iid, "web": web,
                "push": push, "server": p.repo.keys["wid"], "handback": self._server_trust(acct) == "full"}

    def _op_chunks(self, acct: Account, dev: BrowserDevice, p, req: dict):
        """Blocks of its sealed state."""
        token = req.get("token")
        return {"chunks": dev.chunks(token, list(req.get("names") or []))}

    def _op_feed(self, acct: Account, dev: BrowserDevice, p, req: dict):
        """What reached the account since `since`, for the device to read."""
        token = req.get("token")
        dev.check(token)
        return dev.feed(p.repo, int(req.get("since") or 0))

    def _op_device(self, acct: Account, dev: BrowserDevice, p, req: dict):
        """Its device, granted (posts-only trust: the switch-over of messaging to it)."""
        token = req.get("token")
        dev.check(token)
        request = dict(req["request"])
        old = p.repo.authority.writers.get(dev.wid) if dev.wid else None
        if old is not None and old["key"] == request.get("key"):
            return {"wid": dev.wid}
        if self._server_trust(acct) != "posts":
            raise ValueError("this account trusts the server with its messages")
        if old is not None and old.get("end") is None:
            p.repo.revoke_device(dev.wid)  # (its state never reached us: that device is gone)
        request["inbox"] = [self.inbox_url(acct.name)]
        dev.set_wid(p.repo.grant_device(request, views=(), box=True))
        if p.repo.box_trusted():
            # the switch-over: messages are the browser device's from now on; this device drops
            # the box and its messaging state, and the browser proposes a new box key (C.K.3)
            p.repo.set_device_box(p.repo.keys["wid"], False)
        p.flush()
        return {"wid": dev.wid}

    def _op_change(self, acct: Account, dev: BrowserDevice, p, req: dict):
        """Its state changed: new blocks, and commits the server's device pulls."""
        token = req.get("token")
        files = dict(req.get("files") or {})

        def verify(files):  # the server's device pulls the commits: refused if they don't hold
            wid = dev.wid
            if wid is None:
                raise ValueError("no browser device yet")
            fetcher = dev.overlay(p.repo.fetcher or self.fetcher, self.inbox_url(acct.name), files)
            got = p.repo.pull(fetcher, writers=[wid]).get(wid) or {}
            if got.get("fork"):
                raise ValueError("those commits fork the device's chain")

        version = dev.change(token, int(req["version"]), dict(req.get("put") or {}),
                             list(req.get("drop") or []), files, verify)
        if "reads" in req and dev.set_reads(dict(req["reads"])):
            acct.woken = True  # (new people or tags to read: sync soon)
        if isinstance(req.get("mailbox"), bytes) and req["mailbox"] != dev.mailbox:
            dev.set_mailbox(req["mailbox"])  # (where its wake-ups land: they sync this account)
            self._reindex(acct)
        published = bool(p.flush().get("published")) if files else False
        if req.get("handed") and self._server_trust(acct) == "full" and self._hand_back(acct, dev):
            return {"version": version, "done": True}
        # (published: its commits are on the site now -- what it said in rooms can be announced)
        return {"version": version, "handback": self._server_trust(acct) == "full", "published": published}

    def _hand_back(self, acct: Account, dev: BrowserDevice) -> bool:
        """(Trusting the server again.) Once this device holds the box key the
        browser device delivered (its history came with it), the browser
        device is revoked and its state on the server cleared: the box goes
        stale and this device replaces the key at its next sync (C.K.3)."""
        p = acct.p
        box = p.repo.authority.box
        if box is None or box["n"] not in p.repo.box_keyring():
            return False
        p.repo.dm.import_transfer()
        p.repo.revoke_device(dev.wid)
        dev.reset()
        p.flush()
        acct.page_device = False
        return True

    def _trust_choice(self, current: str) -> str:
        return "".join(f"<label><input type=radio name=level value={k}{' checked' if k == current else ''}> {v}</label>"
                       for k, v in choices.SERVER_TRUST)

    def _trust_form(self, acct: Account, sess: Session) -> str:
        if not self.browser_device:
            return ""
        return (f"<h2>This server</h2><form method=post action=/app/devices/trust>{csrf(sess)}"
                f"<input type=hidden name=back value=/app/settings/devices><fieldset><legend>How much do you trust it?</legend>"
                f"{self._trust_choice(self._server_trust(acct))}</fieldset><button>Save</button></form>")

    def _server_trust(self, acct: Account) -> str:
        """How much the account trusts this server (C.L.7, chosen at sign-up and
        on Devices): "full" (its device reads messages and circles) or "posts"
        (they're the browser device's)."""
        return acct.p.settings.get("server_trust") or ("posts" if acct.p.repo.box_refused() else "full")

    def set_server_trust(self, acct: Account, level: str):
        """(On the account's thread.) "posts": the next page's browser device
        takes messages over (the switch-over, at its grant). "full": this
        device is trusted with the box again, and the browser device hands it
        over (`_hand_back`) at its next round."""
        if level not in ("full", "posts"):
            raise ValueError("full or posts")
        p = acct.p
        if level == "posts" and not self.browser_device:
            raise ValueError("this server doesn't run devices in the browser")
        p._save(server_trust=level)
        if level == "full" and p.repo.box_refused():
            p.repo.set_device_box(p.repo.keys["wid"], True)
            svc = self._push_service()
            if svc:
                p.repo.dm.set_push({"url": svc["url"], "key": svc["key"]})
            p.flush()
        self._about(acct)

    def _client(self, name: str) -> Client:
        reader = lambda path: BrowserDevice.read_file(self.base / name / "browser", path)
        c = Client(self.base / name, MirrorFetcher(self.fetcher, [self.inbox_url(name)], reader), master=None)
        c.parts.append(lambda app: Reads(self._device(name)))  # (what its browser device reads)
        if self.has("gallery"):  # (the account's app has the gallery: its records, its pages at gallery/)
            import gallery

            c.parts.append(gallery.Gallery)
        c.service_net = self.net
        c.aggregator = self.aggregator
        host = self.host
        if host is not None:
            c.home_files = lambda iid: self.moves.home_reader(name, iid)  # (the account's own site)
            # (account steps: the release in the deploy's other slot must still read it, and a release that
            # served the server since the account's last steps may have written the old shape: coulomb.upgrade)
            from coulomb.upgrade import KVMarker

            marker = KVMarker(host.kv)
            c.upgrade_readable_by = lambda: marker.load()["readable_by"]
            c.upgrade_history = lambda: marker.load()["history"]
        return c

    def _load(self, name: str, unlock) -> Account:
        """The account, loaded if it isn't; `unlock(client)` checks the
        credentials either way (raises ValueError)."""
        with self.lock:
            acct = self.accounts.get(name)
            fresh = acct is None
            if fresh:
                acct = Account(name)
        if fresh and self.place is not None:
            self.place.claim(name)  # (NotOwner: another worker holds it; nothing's opened here)

        def go():
            client = acct.client or self._client(name)
            unlock(client)
            acct.client, acct.pid = client, client.ids()[0]
            self._moderated(acct)
            self._about(acct)
            acct.p.movers = self.movers
            if fresh and self.claim_handle(acct.p, name):  # (an account from before handles)
                acct.p.flush()
            if fresh:
                try:
                    acct.p.relink_archive()  # (people who moved here since)
                except Exception as e:  # noqa: BLE001 -- signing in doesn't wait on it
                    print(f"web: relinking {name}'s archive: {e!r}", file=sys.stderr, flush=True)
                if self.publish_delay is not None:  # (saved, not published: the server stopped first)
                    acct.publish_soon(self.publish_delay)

        t = time.perf_counter()
        try:
            acct.run(go)
        except BaseException:
            if fresh:
                acct.pool.shutdown(wait=False)
                if self.place is not None and name not in self.accounts:
                    self.place.release(name)
            raise
        if fresh:
            from coulomb import metrics

            metrics.observe("account.open", (time.perf_counter() - t) * 1000)
        with self.lock:
            acct = self.accounts.setdefault(name, acct)
        with self._index:
            self._closed.pop(name, None)
        return acct

    def claim_handle(self, p, name: str, first: bool = False, drop: str | None = None) -> bool:
        """The account's handle on this server (name@this host, `coulomb.handles`) among its
        identity's: first (`first`: signing up, renamed, moved in: it prefers it now), else added
        last if it's missing (it may prefer another). `drop`: an old name's, gone. Whether it
        changed (the next flush publishes it); nothing if this device can't sign for the identity."""
        from coulomb.handles import HANDLES_MAX

        at = self.host.handle_host()
        if at is None or p.state() != "ready" or not p.repo.is_admin:
            return False
        mine, cur = f"{name}@{at}", list(p.repo.authority.handles)
        if not first and mine in cur:
            return False
        rest = [h for h in cur if h != mine and h != (f"{drop}@{at}" if drop else None)]
        want = ([mine, *rest] if first else [*rest, mine])[:HANDLES_MAX]
        if want == cur:
            return False
        p.repo.set_handles(want)
        return True

    def _login(self, form: dict):
        name = self.moves.now_called(form.get("name", "").strip().lower())
        wrong = "No such account, or a wrong password."
        to = _local(form.get("next", ""))  # (where to go once in: what was shared, say)
        if not NAME.match(name) or not (self.base / name).is_dir():
            return self._page(None, "Coulomb", self._welcome(error=wrong, next_=to))
        pause, passed = self._try(name)
        if pause is not None:
            return self._page(None, "Coulomb", self._welcome(error=pause, next_=to))

        try:
            key = self._unwrap(name, form)
            passed()
            gone = self.admin.suspension(name)
            if gone is not None:  # (the passphrase was right: they're told why, and nothing is loaded)
                return self._page(None, "Coulomb", self._suspension_note(gone))
            if self.moves.away(name):
                return self.moves.moved_page(name, form)
            if not self.moves.current(name):  # (a folder an older version left: web_move)
                return self.moves.upgrade(name, form)
            self._load(name, lambda c: c.unlock_key(key))
        except (ValueError, SecretsError):
            return self._page(None, "Coulomb", self._welcome(error=wrong, next_=to))
        return self._start(name, key, to=to)

    def _try(self, name: str):
        """A sign-in try: (why it waits, or None; what to call if it succeeds). It counts as
        failed until it succeeds, in slots in the store, which every worker shares: tries at
        once, or at several workers, can't slip past TOO_MANY (one name) or ALL_TOO_MANY (all)."""
        from coulomb import metrics

        kv = self.host.kv

        def take(prefix: str, n: int, ttl_s: float) -> str | None:
            for i in range(n):
                if kv.add(SIGNIN_NS, f"{prefix}{i}", b"", int(ttl_s * 1000)):
                    return f"{prefix}{i}"
            return None

        addr = _addr_key(current_peer.get())
        here = take(f"addr/{addr}/", ADDR_TOO_MANY, ADDR_PAUSE_S) if addr else ""
        if here is None:
            metrics.limited("signin")
            return "Too many tries: wait a minute.", None
        mine = take("all/", ALL_TOO_MANY, ALL_PAUSE_S)
        if mine is None:
            if here:
                kv.delete(SIGNIN_NS, here)
            metrics.limited("signin")
            return "Too many tries: wait a moment.", None
        theirs = take(f"name/{name}/", TOO_MANY, PAUSE_S)
        if theirs is None:
            kv.delete(SIGNIN_NS, mine)
            if here:
                kv.delete(SIGNIN_NS, here)
            metrics.limited("signin")
            return "Too many tries: wait a minute.", None

        def passed():  # (right: this try isn't held against anyone, nor the name's before it)
            kv.delete(SIGNIN_NS, mine)
            if here:
                kv.delete(SIGNIN_NS, here)
            for i in range(TOO_MANY):
                kv.delete(SIGNIN_NS, f"name/{name}/{i}")

        return None, passed

    def forget_tries(self):
        """(Tests, and an operator's reset.) Every sign-in try held against anyone."""
        kv = self.host.kv
        for k, _ in kv.scan(SIGNIN_NS):
            kv.delete(SIGNIN_NS, k)

    def _kdf_for(self, name: str) -> dict:
        """How a browser derives a name's server key (kdf.js): its params; for
        an account from before, {"kdf": "password"} (send it, once: it's
        converted); for no such account, params as if there were one."""
        name = self.moves.now_called(name)
        if NAME.match(name) and (self.base / name).is_dir():
            kdf = WebMaster.kdf(self.base / name)
            return kdf if kdf is not None else {"kdf": "password"}
        f = self.base / "_kdf_secret"
        if not f.exists():
            with locked(f):  # (one secret, whichever worker gets there first)
                if not f.exists():
                    write_atomic(f, secrets.token_bytes(32))
        salt = hmac.new(f.read_bytes(), name.encode(), hashlib.sha256).digest()[:16]
        return {**new_web_kdf(), "salt": salt.hex()}

    def _unwrap(self, name: str, form: dict) -> bytes:
        """An account's master key from a sign-in: the server key kdf.js sent,
        or (no JS; an account from before) the password, which is then
        forgotten. Wrong: raises SecretsError or ValueError."""
        base, password = self.base / name, form.get("password", "")
        kdf = WebMaster.kdf(base)
        if kdf is not None:
            server = bytes.fromhex(form["key"]) if form.get("key") else web_keys(password, kdf)[0]
            return WebMaster.load(base, server)
        key = PassphraseMaster(base, password).load()
        if key is None:
            raise ValueError("no key")
        new = new_web_kdf()  # (the password was right: wrap the key the new way)
        WebMaster.write(base, key, new, web_keys(password, new)[0])
        return key

    @staticmethod
    def _new_wrapping(form: dict, key_field: str, password: str) -> tuple[dict, bytes]:
        """(kdf params, server key) for a new password: kdf.js's, or derived here (no JS)."""
        if form.get(key_field):
            try:
                kdf, server = web_kdf_params(json.loads(form.get("kdf", ""))), bytes.fromhex(form[key_field])
            except (ValueError, SecretsError):
                raise ValueError("Something went wrong: reload the page and try again.") from None
            if len(server) != 32:
                raise ValueError("Something went wrong: reload the page and try again.")
            return kdf, server
        if len(password) < 8:
            raise ValueError("Choose a password of at least 8 characters.")
        kdf = new_web_kdf()
        return kdf, web_keys(password, kdf)[0]

    def _join(self, code: str):
        """An invite link, opened in a browser: sign up with it."""
        inv = self.host.pending(_unb32(code))
        if inv is None:
            return self._page(None, "Coulomb", "<p class=err>This invite has been used or has expired.</p>"
                              + self._welcome(signup_form=False))
        return self._page(None, "Coulomb", self._welcome(signup={"code": code, "name": inv.get("name") or ""}))

    def _signup(self, form: dict):
        name, password = form.get("name", "").strip().lower(), form.get("password", "")
        display, code = form.get("display", "").strip(), form.get("code", "").strip()
        raw = _unb32(code) if code else None
        pending = self.host.pending(raw) if raw else None
        if not name and pending and pending.get("name"):  # (the invite's suggestion)
            name = pending["name"]

        def again(msg):
            return self._page(None, "Coulomb", self._welcome(error=msg, signup=form))

        if code and pending is None:
            return again("This invite has been used or has expired.")
        if not NAME.match(name):
            return again("A site name is 1-32 of a-z, 0-9 and -.")
        from .forgot import EMAIL

        if form.get("email", "").strip() and not EMAIL.fullmatch(form["email"].strip()):
            return again("That doesn't look like an email address.")
        try:
            kdf, server = self._new_wrapping(form, "key", password)
        except ValueError as e:
            return again(str(e))
        if raw is None:
            mod = self.host.mod
            try:  # (open sign-up: bounded per hour, per address a day, and by the server's budget)
                self.host.take_signup(mod.source_of(current_peer.get()) if mod is not None else None)
            except ServiceError as e:
                return again(str(e))
            try:
                raw = self.host.invite(name)
            except ValueError as e:
                return again(str(e))
        try:
            posts = self.browser_device and form.get("level") == "posts"
            key, recovery = self._create_account(name, display or name, kdf, server, raw, "posts" if posts else "full",
                                                 standin=self.standin_offer != "off" and not posts
                                                 and form.get("standin") == "1")
        except ValueError as e:
            return again(str(e))
        if form.get("email", "").strip() or form.get("note", "").strip():
            try:
                self.forgot.set_contact(name, form.get("email", ""), form.get("note", ""))
            except ValueError:
                pass  # (the account's made: they can set it again in Settings)
        return self._start(name, key, recovery, greet=True)

    def _create_account(self, name: str, display: str, kdf: dict, server: bytes, raw: bytes, level: str = "full",
                        then=None, standin: bool = False) -> tuple[bytes, list[str]]:
        """A new account (its folder, identity and site, with invite `raw`;
        then `then(acct)` on its thread): (its key, its recovery words).
        `standin`: the server can stand in for it (coulomb_app.standin).
        Anything going wrong undoes it (ValueError)."""
        invite = hosted_invite(self.roles, self.public, raw, name)
        if self.place is not None:
            try:
                self.place.claim(name)  # (held here from the start: no other worker opens it)
            except NotOwner:
                raise ValueError(f"{name} is taken.") from None
        with self.lock:
            if (self.base / name).exists() or name in self.accounts:
                if name not in self.accounts and self.place is not None:
                    self.place.release(name)
                raise ValueError(f"{name} is taken.")
            acct = self.accounts[name] = Account(name)

        def create():
            acct.client = self._client(name)
            acct.client.master = KeyMaster(os.urandom(32))
            made = acct.client.create_hosted(display, invite, name, shares=2 if standin else 1)
            WebMaster.write(self.base / name, acct.client.master_key(), kdf, server)
            if standin:
                self.stand.write(name, master=acct.client.master_key(), recovery=bytes.fromhex(made["recovery"][1]))
                made["recovery"] = made["recovery"][:1]
            self.moves.stamp(name)
            acct.pid = made["id"]
            self.claim_handle(acct.p, name, first=True)
            acct.p._save(server_trust=level)
            self._moderated(acct)
            self._about(acct)
            acct.p.movers = self.movers
            if then is not None:
                then(acct)
            acct.p.flush()
            return acct.client.master_key(), made["recovery"]

        try:
            return acct.run(create)
        except Exception as e:  # (e.g. the name is taken on the host)
            with self.lock:
                self.accounts.pop(name, None)
            if self.place is not None:
                self.place.release(name)
            acct.pool.shutdown(wait=False)
            shutil.rmtree(self.base / name, ignore_errors=True)
            raise ValueError(f"Couldn't sign up: {e}") from e

    # --- actions (on the account's thread) ----------------------------------------------------

    def _refresh(self, acct: Account) -> str:
        acct.syncing = True
        n = self._sync(acct)
        if acct.sync_error:
            raise ValueError(f"couldn't refresh: {acct.sync_error}")
        return f"Up to date ({n} new)."

    def _make_code(self, acct: Account, sess: Session, form: dict):
        may = form.get("may") or ""
        got = acct.p.add_device_code(admin=bool(form.get("admin")), history=bool(form.get("history")),
                                     may=may.split(",") if may else None)
        sess.pairing = {"id": got["id"], "code": got["code"]}

    def _cancel_code(self, acct: Account, sess: Session):
        if sess.pairing:
            acct.p.cancel_device_code(sess.pairing["id"])
        sess.pairing = None

    def _approve(self, acct: Account, sess: Session, form: dict) -> str:
        got = acct.p.approve_device(form["pair_id"], form["request"])
        sess.pairing = None
        if got.get("cert"):  # (no inbox to send it through: added, and it's pasted there to manage devices)
            sess.admin_cert = {"label": got["label"], "cert": got["cert"]}
        if got.get("unpublished"):
            return f"Added {got['label']}, but your site doesn't have it yet ({got['unpublished']}). Publish, then it can finish."
        return f"Added {got['label']}. It finishes setting up by itself."

    @staticmethod
    def _pasted(acct: Account, sess: Session, form: dict):
        """What the new device shows, pasted here (an identity with no inbox: it can't come back itself)."""
        req = "".join(form.get("request", "").split())
        if sess.pairing is None:
            raise ValueError("Make a code first.")
        try:
            acct.p.inspect_request(req)
        except Exception as e:  # (anything unreadable)
            raise ValueError("That isn't what the new device shows.") from e
        sess.pairing = {**sess.pairing, "pasted": req}

    # --- pages (each runs on the account's thread) ------------------------------------------

    def person_href(self, name: str, ident: str) -> str:
        """Someone here's page: /@name (the social part's), else their pictures."""
        if self.has("social"):
            return "/@" + urllib.parse.quote(name)
        from .web_gallery import person_href

        return person_href(ident)

    def _directory(self):
        """The server's directory (every site here, read: `directory.Directory`), if it has one:
        the social part's, or the public pages'."""
        for part in self.parts:
            if getattr(part, "directory", None) is not None:
                return part.directory
        visitors = getattr(self, "visitors", None)
        return visitors.dir if visitors is not None else None

    def _people(self, acct: Account, sess: Session, query: dict | None = None) -> str:
        """The people here, as cards (picture, names, bio), PEOPLE_PAGE at a time, by name;
        ?q= finds them by name or bio."""
        from coulomb.ids import identity_text

        query = query or {}
        q, after = query.get("q", "")[:100], query.get("after", "")[:200]
        found = self._found(acct, sess, q)
        if found is not None:
            return f"<h2>People</h2>{people_box(q)}{found}"
        p = acct.p
        mine = p.whoami()["identity"]
        following = {f["identity"]: f for f in p.following()}
        d = self._directory()
        if d is not None:
            got, more = d.people(q, after, PEOPLE_PAGE)
        else:  # (no directory: names only)
            words = q.casefold().split()
            sites = sorted((s for s in self.host.sites() if s["published"] and s.get("iid")
                            and s["name"] > after and all(w in s["name"].casefold() for w in words)),
                           key=lambda s: s["name"])
            got = [{"iid": s["iid"], "name": s["name"], "called": "", "bio": "", "avatar": None} for s in sites]
            more = got[PEOPLE_PAGE - 1]["name"] if len(got) > PEOPLE_PAGE else None
            got = got[:PEOPLE_PAGE]
        here = "/app/people" + ("?" + urllib.parse.urlencode({k: v for k, v in (("q", q), ("after", after)) if v})
                                if q or after else "")
        message = (lambda ident: f"<a href='/app/messages/{urllib.parse.quote(ident)}'>Message</a>") \
            if self.has("chat") else (lambda ident: "")
        shown, pets = p.app.host.shown, p.app.host.petnames  # (what I call them, tags: coulomb.petnames)
        cards = []
        for x in got:
            ident = identity_text(x["iid"])
            if ident == mine:
                acts = "<span class=muted>you</span>"
            elif ident in following:
                acts = button(sess, "unfollow", "Unfollow", here, identity=ident) + message(ident)
            else:
                acts = button(sess, "follow", "Follow", here, "primary", identity=ident,
                              location=self.host.site_url(x["name"])) + message(ident)
            called = shown(x["iid"], x["called"]) if x["called"] else pets.get(x["iid"]) or ""
            cards.append(person_card(ident, self.person_href(x["name"], ident), called, x["name"],
                                     x["bio"], x["avatar"], acts))
        box, listed = people_box(q), people_list(cards, q, after, more)
        elsewhere = "".join(
            person_card(f["identity"], "/app/people/" + urllib.parse.quote(f["identity"]), f["name"], "", f["bio"],
                        f["avatar"], button(sess, "unfollow", "Unfollow", "/app/people", identity=f["identity"])
                        + message(f["identity"]), where=f["location"])
            for f in following.values() if not f["location"].startswith(self._local))
        if after or q:  # (later pages, and what was searched: just the people)
            return f"<h2>On this server</h2>{box}{listed}"
        return (f"<h2>On this server</h2>{box}{listed}"
                + (f"<h2>Followed elsewhere</h2><ul class=people>{elsewhere}</ul>" if elsewhere else "")
                + f"<h2>Follow someone elsewhere</h2><form method=post action=/app/follow>{csrf(sess)}"
                f"<input type=hidden name=back value=/app/people>"
                + "<label>Handle or address <input name=who required autocapitalize=none "
                "placeholder='name@server, or https://…'></label>"
                + "<button>Follow</button></form>")

    def _open_web(self, acct: Account, sess: Session) -> str:
        """Open-web syndication (microblog.syndication), each piece off until turned on, and
        where replies from other sites are read from (design C.AP)."""
        s = acct.p.app.settings()["syndication"]
        box = lambda name, label: (f"<label class=check><input type=checkbox name={name} value=1"
                                   f"{' checked' if s.get(name) else ''}> {label}</label>")
        got = s.get("receive") or ""
        radio = lambda value, label: (f"<label class=check><input type=radio name=receive value='{value}'"
                                      f"{' checked' if got == value else ''}> {label}</label>")
        domain = urllib.parse.urlsplit(acct.site).hostname or ""
        if got == "webmention.io":
            domain = urllib.parse.parse_qs(urllib.parse.urlsplit(s.get("feed", "")).query).get("domain", [domain])[0]
        own = radio("own", "This server receives them") if "/webmention" in self.roles and self.host else ""
        display = s.get("display") or "choose"
        shows = lambda value, label: (f"<label class=check><input type=radio name=display value={value}"
                                      f"{' checked' if display == value else ''}> {label}</label>")
        return (f"<h2>Open web</h2><form method=post action=/app/syndication>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/sharing>"
                + box("mentions", "New posts tell the pages they link to or reply to (webmentions)")
                + f"<label>WebSub hub <input name=websub value='{_e(s.get('websub') or '')}' placeholder=https://…></label>"
                "<fieldset><legend>Replies, likes, reposts and mentions from other sites (webmentions)</legend>"
                f"<label class=check><input type=checkbox name=read value=1{' checked' if got else ''}> "
                "Read them, and show them in the app</label>"
                + own
                + radio("webmention.io", "webmention.io receives them (made for a site at its own domain; sign in there first)")
                + f"<label>Your domain at webmention.io <input name=domain value='{_e(domain)}'></label>"
                "<label>webmention.io API token <input name=token type=password autocomplete=off "
                f"placeholder='{'(saved: leave blank to keep it)' if s.get('token') else ''}'></label>"
                "<p class=muted>Replies on your site:</p>"
                + shows("choose", "Only those I choose") + shows("all", "Every reply, except those I hide")
                + f"<label>Or don't read them, and only name a receiver <input name=webmention value='"
                f"{_e(s.get('webmention') or '') if not got else ''}' placeholder=https://…></label>"
                "</fieldset><button>Save</button></form>")

    def _set_syndication(self, acct: Account, form: dict):
        from coulomb.ids import parse_identity
        from microblog import syndication

        p, was = acct.p, acct.p.app.settings()["syndication"]
        how = (form.get("receive") or "") if form.get("read") == "1" else ""
        got = {"webmention": form.get("webmention", "")}
        if how == "own":
            if self.host is None or "/webmention" not in self.roles:
                raise ValueError("this server doesn't receive webmentions")
            name = self.host.site_name(parse_identity(acct.identity)) or acct.name
            got = syndication.own_receiver(self.public, name)
        elif how == "webmention.io":
            token = (form.get("token") or "").strip()
            if not token and was.get("receive") == "webmention.io":
                token = was.get("token", "")
            got = syndication.webmention_io(form.get("domain") or urllib.parse.urlsplit(acct.site).hostname or "",
                                            token)
        p.set_syndication(form.get("websub", ""), got["webmention"],
                          form.get("mentions") == "1", got.get("receive"), got.get("feed"), got.get("token"),
                          form.get("display") or None)
        wm = self.roles.get("/webmention")
        if wm is not None and self.host is not None:  # (the server's receiver takes this site's only if chosen)
            name = self.host.site_name(parse_identity(acct.identity)) or acct.name
            wm.enable(name, how == "own")

    def _labelers(self, acct: Account, sess: Session) -> str:
        p = acct.p
        rows = "".join(
            f"<tr><td>{_e(lb['name'] or short_text(lb['identity']))}<br><span class=muted>{_e(lb['location'])}"
            f"</span></td><td>{button(sess, 'unlabeler', 'Remove', '/app/settings/labels', identity=lb['identity'])}</td></tr>"
            for lb in p.labelers())
        reports = "".join(
            f"<tr><td>{_e(r['name'] or short_text(r['from']))}<br><span class=muted>{_e(r['reason'])}"
            f"{': ' + _e(r['note']) if r['note'] else ''}</span></td><td>"
            + (f"<a href='/app/post/{urllib.parse.quote(r['subject'])}'>The post</a>" if r["subject"].startswith("c1o")
               else f"<a href='/app/people/{urllib.parse.quote(r['subject'])}'>The account</a>")
            + f" <a href='/app/label/{urllib.parse.quote(r['subject'])}?back=/app/settings/labels'>Label</a>"
            + "</td></tr>" for r in p.reports())
        labeling = p.app.settings()["labeling"]
        return ("<h2>Labelers</h2>" + (f"<table>{rows}</table>" if rows else "")
                + f"<form method=post action=/app/labeler>{csrf(sess)}<input type=hidden name=back value=/app/settings/labels>"
                + "<label>Handle or address <input name=who required autocapitalize=none "
                "placeholder='name@server, or https://…'></label>"
                + "<button>Add</button></form>"
                + f"<form method=post action=/app/labeling>{csrf(sess)}<input type=hidden name=back value=/app/settings/labels>"
                + f"<input type=hidden name=on value={'0' if labeling else '1'}>"
                + f"<button>{'Stop labeling' if labeling else 'Label posts myself'}</button></form>"
                + (f"<h2>Reports to you</h2><table>{reports}</table>" if reports else ""))

    def who(self, iid: bytes | None, name: str = "") -> str:
        """What to call someone in a list (`coulomb.mentions.short_name`): their name if
        given, else @their site here, else a short tag."""
        from coulomb.mentions import short_name

        return short_name(iid, name, self.host.site_name) if iid else name

    def here_host(self) -> str | None:
        """This server's host name (someone's site here is @name, not @name@host)."""
        return urllib.parse.urlsplit(self.public).hostname

    def local_names(self) -> dict[str, str]:
        """{identity: site name} of the accounts on this server's host."""
        from coulomb.ids import identity_text

        return {identity_text(s["iid"]): s["name"] for s in self.host.sites()}

    def _settings(self, acct: Account, sess: Session, tab: str):
        """Settings, by what they're about: this identity's public face, its
        devices, labels, signing in here (and what the parts add)."""
        fns = {"profile": self._profile_tab, "sharing": self._sharing_tab, "devices": self._devices,
               "labels": self._labelers, "sign-in": self._security_tab, "archive": self._archive_tab,
               "app": self._app_tab, "limits": self._limits_tab}
        tabs = [(slug, label, fns[slug]) for slug, label in self.settings_tabs]
        for part in self.parts:
            tabs += part.settings(acct, sess)
        fn = next((f for slug, _, f in tabs if slug == tab), None)
        if fn is None:
            return 303, {"Location": "/app/settings/profile"}, b""
        got = acct.run(fn, acct, sess)
        body, waiting = got if isinstance(got, tuple) else (got, False)
        return self._page(sess, "Settings", settings_page([(s, label) for s, label, _ in tabs], tab, body),
                          refresh=5 if waiting else None)

    def _limits_tab(self, acct: Account, sess: Session) -> str:
        """What this account may keep and do here (coulomb.limits)."""
        if self.admin.limits is not None:
            return self.admin.limits.tab(acct, sess)
        use = self.host.usage(acct.name)
        if use is None:
            return "<p class=muted>Nothing to show.</p>"
        from coulomb.limits import size

        limit = "no limit" if use["limit"] is None else size(use["limit"])
        return f"<h2>Your limits here</h2><table><tr><td>Storage</td><td>{size(use['bytes'])} used of {limit}</td></tr></table>"

    def _profile_tab(self, acct: Account, sess: Session) -> str:
        me = acct.p.whoami()
        return (self._profile_form(acct, sess)
                + f"<p class=muted>Your site: {copyable(me['location'])}</p>"
                f"<details class=your-id><summary>Your ID</summary><p>{copyable(me['identity'])}</p></details>"
                + self._handles_form(acct, sess))

    def _sharing_tab(self, acct: Account, sess: Session) -> str:
        """Where my posts go besides my site: aggregators, a head relay, the open web."""
        return self._consent_form(acct, sess) + self._relay_form(acct, sess) + self._open_web(acct, sess)

    def _security_tab(self, acct: Account, sess: Session) -> str:
        """Signing in here, then what's for when something's lost (each opened when needed), then
        which signatures the keys make."""
        rare = _folds(self._keys_forms(sess) + self._recovery_forms(acct, sess))
        warn = "".join(f"<p class=err>{_e(w)}</p>" for w in acct.p.recovery_warnings())
        return (self._password_form(sess) + self._controller_form(acct, sess)
                + "<h2>Recovery</h2><p class=muted>For a lost key or device.</p>" + warn + rare
                + self._signing_form(acct.p, sess))

    # --- the controller in a passkey (C.L.6) ----------------------------------------------------
    #
    # The controller (adding and revoking devices, services, addresses, handles, replacing keys)
    # is sealed under a random key kept here wrapped by a passkey's PRF secret, which the page
    # asks for (a salt of its own: not the one signing in uses) only for an admin action and
    # sends with it. The server opens the controller for that action and forgets the key, and is
    # no admin otherwise (`Repo.keep_controller_with`): a copy of its disk can't add a device.

    def _controller_rec(self, name: str) -> dict | None:
        try:
            got = json.loads((self.base / name / CONTROLLER_FILE).read_text())
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) else None

    @staticmethod
    def _ctl_wrap(secret: bytes) -> Vault:
        return Vault(hmac.new(secret, b"coulomb-web/controller-wrap", hashlib.sha256).digest())

    def _controller_key(self, name: str, form: dict) -> bytes | None:
        """The controller's key, from the passkey secret an action came with (None: none came)."""
        secret, cred = form.get("controller_secret", ""), form.get("controller_cred", "")
        rec = self._controller_rec(name)
        if not secret or rec is None:
            return None
        if cred != rec.get("cred"):
            raise ValueError("Use the passkey that keeps your controller.")
        try:
            return self._ctl_wrap(unb64u(secret)).unseal(unb64u(rec["wrapped"]), CONTROLLER_AAD + cred.encode())
        except (VaultError, ValueError, KeyError):
            raise ValueError("That passkey didn't open it.") from None

    def _controller_to_passkey(self, acct: Account, form: dict) -> dict:
        secret, cred = form.get("controller_secret", ""), form.get("controller_cred", "")
        if not secret or not cred or Passkeys(self.base / acct.name).find(cred) is None:
            raise ValueError("Choose one of this account's passkeys.")
        if acct.p.controller_kept_away:
            raise ValueError("A passkey keeps it already.")
        ck = os.urandom(32)
        f = self.base / acct.name / CONTROLLER_FILE
        write_atomic(f, json.dumps({"cred": cred, "wrapped": b64u(self._ctl_wrap(unb64u(secret)).seal(
            ck, CONTROLLER_AAD + cred.encode()))}).encode(), mode=0o600)  # (first: never sealed under a key we lost)
        try:
            with acct.p.controller_given(ck):
                acct.p.keep_controller_away()
        except BaseException:
            f.unlink()
            raise
        return {"go": "/app/settings/sign-in", "flash": "Your passkey keeps the controller now."}

    def _remove_passkey(self, acct: Account, cred: str):
        if (self._controller_rec(acct.name) or {}).get("cred") == cred and acct.p.controller_kept_away:
            raise ValueError("This passkey keeps your controller: it can't be removed.")
        Passkeys(self.base / acct.name).remove(cred)

    def _controller_form(self, acct: Account, sess: Session) -> str:
        if not acct.p.whoami()["controller"]:
            return ""
        if acct.p.controller_kept_away:
            rec = self._controller_rec(acct.name) or {}
            label = next((k.get("label") for k in Passkeys(self.base / acct.name).all() if k["id"] == rec.get("cred")),
                         "a passkey")
            return f"<h2>Controller</h2><p>Kept by your passkey “{_e(label or 'passkey')}”.</p>"
        keys = [k["id"] for k in Passkeys(self.base / acct.name).all() if k.get("wrapped")]
        if not keys:
            return ""
        return ("<h2>Controller</h2><p class=muted>Adding devices and changing where you live then needs your "
                "passkey, and this server can't do them alone.</p>"
                f"<form method=post action=/app/controller/passkey data-passkey-ids='{_e(json.dumps(keys))}'>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/sign-in>"
                "<button type=button data-passkey=controller>Keep it in a passkey</button></form>")

    def _controller_confirm(self, sess: Session) -> str:
        if sess.replay is None:
            return "<p class=muted>Nothing to confirm.</p>"
        route, fields = sess.replay
        rec = self._controller_rec(sess.name) or {}
        hidden = "".join(f"<input type=hidden name='{_e(k)}' value='{_e(v)}'>" for k, v in fields.items())
        return ("<h2>Confirm with your passkey</h2><p>This needs your identity's controller, which your passkey "
                f"keeps.</p><form method=post action='/app/{_e(route)}' "
                f"data-passkey-ids='{_e(json.dumps([rec['cred']] if rec.get('cred') else []))}'>{csrf(sess)}{hidden}"
                "<button type=button data-passkey=controller>Confirm</button></form>")

    def _handles_form(self, acct: Account, sess: Session) -> str:
        """Settings → Profile: the names the account answers to (coulomb.handles), each with
        whether it checks out; a domain of one's own added, and the file it needs."""
        from coulomb.handles import answer, kind, shown, url_of
        from coulomb.ids import identity_text

        repo = acct.p.repo
        if acct.p.state() != "ready" or not repo.is_admin:
            return ""
        at = self.host.handle_host()
        auth, mine = repo.authority, f"{acct.name}@{at}" if at else None
        rows, files = [], []
        for i, h in enumerate(auth.handles):
            ok = self.handles.lookup(h) == repo.iid

            def button(do, label, h=h):
                return (f"<form method=post action=/app/handles class=inline>{csrf(sess)}"
                        f"<input type=hidden name=back value=/app/settings/profile><input type=hidden name=do value={do}>"
                        f"<input type=hidden name=handle value='{_e(h)}'><button>{label}</button></form>")

            acts = ("" if i == 0 else button("prefer", "Prefer")) + ("" if h == mine else button("remove", "Remove")) \
                + ("" if ok else button("check", "Check"))
            rows.append(f"<tr><td>@{_e(shown(h)[0])}</td><td>{'✓' if ok else '—'}</td><td>{acts}</td></tr>")
            if not ok and kind(h) == "domain":
                files.append(f"<p class=muted>{_e(url_of(h))}</p>"
                             + copyable(answer(identity_text(repo.iid), list(auth.locations)).decode()))
        return ("<h2>Names</h2>" + (f"<table>{''.join(rows)}</table>" if rows else "") + "".join(files)
                + f"<form method=post action=/app/handles>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/profile><input type=hidden name=do value=add>"
                "<label>Your domain <input name=handle placeholder=you.example autocapitalize=none></label>"
                "<button>Add</button></form>")

    def _set_handles(self, acct: Account, form: dict):
        from coulomb.handles import key, kind

        repo, do = acct.p.repo, form.get("do", "")
        h = key(form.get("handle", "").strip().lstrip("@")) or ""
        cur = list(repo.authority.handles)
        if do == "add":
            if kind(h) != "domain":
                raise ValueError("A domain, like you.example.")
            self.handles.forget(h)
            repo.set_handles([*cur, h] if h not in cur else cur)
        elif do == "prefer" and h in cur:
            repo.set_handles([h, *[x for x in cur if x != h]])
        elif do == "remove" and h in cur and h != f"{acct.name}@{self.host.handle_host() or ''}":
            repo.set_handles([x for x in cur if x != h])
        elif do == "check":
            self.handles.forget(h)

    def _devices(self, acct: Account, sess: Session) -> tuple[str, bool]:
        from . import qr

        p = acct.p
        out = "<h2>Your devices</h2>" + self._device_rows(p, sess) + self._trust_form(acct, sess)
        inbox = p.repo.authority.service("inbox") is not None
        if p.whoami()["admin"]:  # (what was being shown, kept: after a restart too)
            sess.admin_cert = sess.admin_cert or p.admin_out()
            sess.pairing = sess.pairing or p.open_code()
        if sess.admin_cert:
            out += (f"<h2>Let {_e(sess.admin_cert['label'])} manage devices</h2><p>Paste this on it, in Settings → "
                    f"Devices:</p>{copyable(sess.admin_cert['cert'], 'textarea')}"
                    + button(sess, "devices/cert-done", "Done", "/app/settings/devices"))
        me = p.whoami()
        if not me["admin"] and not inbox:
            out += (f"<h2>Manage devices from here</h2><form method=post action=/app/devices/admin>{csrf(sess)}"
                    "<input type=hidden name=back value=/app/settings/devices>"
                    "<label>What your other device shows <textarea name=cert rows=3 required autocomplete=off>"
                    "</textarea></label><button>Use it</button></form>")
        out += "<h2>Add a device</h2>"
        if sess.pairing is None:
            return out + (
                "<p>On the other device choose <i>Add this browser to my identity</i>, then paste the code or "
                "take a picture of it.</p>"
                f"<form method=post action=/app/devices/code>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/devices>"
                "<label>It may <select name=may><option value=''>do everything<option value=posts>only post"
                "<option value=messages>only message<option value=posts,messages>only post and message"
                "</select></label>"
                "<label class=check><input type=checkbox name=admin value=1> It may manage devices too (admin)"
                "</label><label class=check><input type=checkbox name=history value=1> It may read message history "
                "from before</label><button>Make a code</button></form>"), False
        code = sess.pairing["code"]
        reqs = [r for r in p.device_requests() if r["id"] == sess.pairing["id"]]
        pasted = sess.pairing.get("pasted")
        if pasted and not any(r["request"] == pasted for r in reqs):
            reqs.append({"id": sess.pairing["id"], "request": pasted, **p.inspect_request(pasted)})
        try:
            png = base64.b64encode(qr.png(qr.encode(code.upper()), scale=4)).decode()
        except qr.QRError:  # (too long for one: the text only)
            png = None
        out += ("<p>The code works once, for an hour; it holds what's needed to publish your site, so show it "
                "only to your own devices.</p>"
                + (f"<img class=qr src='data:image/png;base64,{png}' alt='add-device code'>"
                   f"<details><summary>The code as text</summary>{copyable(code, 'textarea')}</details>"
                   if png else copyable(code, "textarea")))
        if not reqs:
            out += "<p class=muted data-wait=device>Waiting for the new device…</p>"
            paste = (f"<form method=post action=/app/devices/pasted>{csrf(sess)}"
                     "<input type=hidden name=back value=/app/settings/devices>"
                     "<label>What the new device shows <textarea name=request rows=3 required autocomplete=off>"
                     "</textarea></label><button>Next</button></form>")
            out += paste if not p.requests_come_back() else f"<details><summary>Or paste what it shows</summary>{paste}</details>"
        for r in reqs:
            approve = button(sess, "devices/approve", "They match: add it", "/app/settings/devices", "primary",
                                   pair_id=r["id"], request=r["request"])
            out += (f"<div class=request><p><b>{_e(r['label'])}</b> asks to join. Check that the new device shows "
                    f"the same:</p><p class=check-words>{_e(r['words'])}</p><p class=emoji>{_e(r['emoji'])}</p>"
                    f"{approve}</div>")
        out += button(sess, "devices/cancel", "Cancel the code", "/app/settings/devices")
        return out, not reqs

    @staticmethod
    def _device_rows(p, sess: Session) -> str:
        """The identity's devices; an admin device may trust each with messages, or revoke it."""
        me = p.whoami()
        rows = []
        for d in p.devices():
            label = _e(d["label"] or "device")
            if d["this"]:
                what = ["this one", "publishes" if me["publisher"] else "", "admin" if me["admin"] else ""]
            elif not d["active"] or d["revoked"] and not d["publisher"]:  # (an admin key revoked, still publishing: not)
                what = ["revoked"]
            else:
                what = ["publishes" if d["publisher"] else ""]
            if d["scoped"]:
                what.append("limited")
            elif d["active"] and not d["box"]:
                what.append("posts only")
            acts = ""
            if me["admin"] and d["active"] and not d["this"] and not d["revoked"]:
                if not d["scoped"]:
                    acts = button(sess, "devices/box", "Posts only" if d["box"] else "Trust with messages",
                                  "/app/settings/devices", wid=d["wid"], on="" if d["box"] else "1") + " "
                acts += button(sess, "devices/revoke", "Revoke", "/app/settings/devices", wid=d["wid"],
                               confirm=f"Revoke {d['label'] or 'this device'}?")
            rows.append(f"<tr><td><b>{label}</b><br><span class=muted>{' · '.join(w for w in what if w)}</span></td>"
                        f"<td class=muted>{_when(d['at']) if d['at'] else ''}</td><td>{acts}</td></tr>")
        return f"<table class=devices>{''.join(rows)}</table>"

    def _recovery_forms(self, acct: Account, sess: Session) -> str:
        """Lost the recovery key: a new one by this device (C.P.7); and the server standing in
        (coulomb_app.standin): on with the recovery key, off with the password."""
        back = "<input type=hidden name=back value=/app/settings/sign-in>"
        cur = WebMaster.kdf(self.base / sess.name) or {"kdf": "password"}

        def with_password(action: str, label: str, confirm: str, cls: str = "") -> str:
            return (f"<form method=post action=/app/{action} data-kdf=open data-kdf-current='{_e(json.dumps(cur))}' "
                    f"data-confirm='{_e(confirm)}'>{csrf(sess)}{back}"
                    f"<input type=text name=name value='{_e(sess.name)}' autocomplete=username hidden>"
                    "<label>Password <input name=old type=password autocomplete=current-password required></label>"
                    f"<button{cls}>{label}</button></form>")

        out = ""
        if acct.trust == "full" and acct.p.whoami()["controller"]:  # (on the account's thread)
            out += ("<h2>Lost your recovery key?</h2><p class=muted>This server makes you a new one. Others see "
                    "that it wasn't made with your old key, until they trust it. Your old key, if it turns up, "
                    "undoes this.</p>"
                    + with_password("devices/self-recover", "Make a new recovery key",
                                    "Make a new recovery key without the old one?", " class=danger"))
        if self.stand.on(acct.name):
            out += ("<h2>Password reset</h2><p class=muted>This server can reset your password and recovery key "
                    "if you ask an admin. It can also open your account without you.</p>"
                    + with_password("devices/standin-off", "Turn off", "Stop letting this server reset your "
                                    "password? You'll get a new recovery key."))
        elif self.standin_offer != "off" and acct.trust == "full":
            out += ("<h2>Password reset</h2><p class=muted>Let this server reset your password and recovery key "
                    "if you ask an admin. It could then also open your account without you.</p>"
                    f"<form method=post action=/app/devices/standin-on>{csrf(sess)}{back}"
                    "<label>Recovery key <input name=key required autocomplete=off spellcheck=false "
                    "autocapitalize=none></label><button>Turn on</button></form>")
        return out

    @staticmethod
    def _keys_forms(sess: Session) -> str:
        """The box backup key (made, or used), and taking the identity over with the recovery key."""
        back = "<input type=hidden name=back value=/app/settings/sign-in>"
        return ("<h2>Box backup key</h2><p class=muted>Your follows, mutes, drafts and backed-up messages are sealed "
                "to your devices. If every device is lost, the recovery key brings your identity back but not "
                "those, unless you keep this key too.</p>"
                + button(sess, "devices/backup", "Make a box backup key", "/app/settings/sign-in",
                         confirm="Make a new box backup key? Any old one stops working.")
                + f"<form method=post action=/app/devices/restore>{csrf(sess)}{back}"
                "<label>Box backup key <input name=key required autocomplete=off></label>"
                "<button>Restore my box</button></form>"
                "<h2>Check your recovery key</h2><p class=muted>Only when you choose to: this server never "
                "asks for it otherwise. Nothing changes, and it isn't kept.</p>"
                f"<form method=post action=/app/devices/check-key>{csrf(sess)}{back}"
                "<label>Recovery key <input name=key required autocomplete=off spellcheck=false "
                "autocapitalize=none></label><button>Check</button></form>"
                "<h2>Lost the device you started on?</h2><p class=muted>It holds your identity's controller key. "
                "Your recovery key makes this device the controller instead: every other device is cut off "
                "after what it already published, and has to be added again.</p>"
                f"<form method=post action=/app/devices/controller data-confirm='Make this device the controller? "
                f"Every other device is cut off.'>{csrf(sess)}{back}"
                "<label>Recovery key <input name=key required autocomplete=off></label>"
                "<button class=danger>Make this device the controller</button></form>")

    @staticmethod
    def _box_backup(acct: Account, sess: Session) -> dict:
        sess.box_key = acct.p.set_box_backup()["key"]
        return {"go": "/app/box-key"}

    @staticmethod
    def _restore_box(acct: Account, form: dict) -> str:
        got = acct.p.restore_box(form.get("key", ""))
        return f"Restored ({got['messages']} messages)." if got.get("messages") else "Restored."

    SIGNING_CHOICES = (  # (coulomb.suites.SIGN_PRESETS, as the page says them)
        ("standard", "Post-quantum for your identity and checkpoints (recommended)"),
        ("all", "Post-quantum for everything (about 3.3 KB more per post and message)"),
        ("classic", "Ed25519 only, as before"),
    )

    def _signing_form(self, p, sess: Session) -> str:
        """Which signatures the identity's keys make; an admin device changes it with the recovery key."""
        me = p.whoami()
        names = dict(self.SIGNING_CHOICES)
        now = names.get(me.get("signing") or "", "Custom")
        out = (f"<h2>Signatures</h2><p>Now: {_e(now)}.</p><p class=muted>Post-quantum signatures pair Ed25519 with "
               "ML-DSA, so a forgery needs both broken. Changing this gives this device new keys, with your "
               "recovery key (you get a new one); other devices keep their keys until they're added again.</p>")
        if not me.get("admin"):
            return out
        opts = "".join(f"<option value='{v}'{' selected' if v == me.get('signing') else ''}>{_e(t)}</option>"
                       for v, t in self.SIGNING_CHOICES)
        return (out + "<details class=fold><summary>Change them</summary>"
                f"<form method=post action=/app/devices/signing data-confirm='Change your signatures? "
                f"Your other devices will need adding again.'>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/sign-in>"
                f"<label>Signatures <select name=preset>{opts}</select></label>"
                "<label>Recovery key <input name=key required autocomplete=off></label>"
                "<button>Change signatures</button></form></details>")

    def _set_signing(self, acct: Account, sess: Session, form: dict) -> dict:
        got = acct.p.set_signing(form.get("preset", ""), form.get("key", ""))
        sess.recovery = self.stand.kept(acct.name, got["recovery"])
        return {"go": "/app/recovery", "flash": "Your signatures changed: this device has new keys."}

    @staticmethod
    def _check_key(acct: Account, form: dict) -> str:
        """Settings → Devices: whether a recovery key works, a few a minute (KEY_CHECKS)."""
        if acct.key_checks is None:
            acct.key_checks = handles_mod.Rate(KEY_CHECKS[0] / 60, KEY_CHECKS[1], kind="recovery.check")
        if not acct.key_checks.take():
            raise ValueError("Too many checks: wait a minute.")
        if not acct.p.check_recovery_key(form.get("key", "")):
            raise ValueError("That isn't one of your current recovery keys.")
        return "That's a working recovery key. Keep it safe and offline."

    def _password_ok(self, acct: Account, sess: Session, form: dict) -> None:
        """The account's password again (`old`, or kdf.js's `old_key`), for what a session alone
        mustn't do: raises ValueError."""
        base = self.base / sess.name
        kdf = WebMaster.kdf(base)
        try:
            if kdf is None:
                got = PassphraseMaster(base, form.get("old", "")).load()
            else:
                got = WebMaster.load(base, bytes.fromhex(form["old_key"]) if form.get("old_key")
                                     else web_keys(form.get("old", ""), kdf)[0])
        except (SecretsError, ValueError):
            got = None
        if not hmac.compare_digest(got or b"", acct.client.master_key()):
            raise ValueError("The password isn't right.")

    def _self_recover(self, acct: Account, sess: Session, form: dict) -> dict:
        self._password_ok(acct, sess, form)
        keys = acct.p.self_recover(2 if self.stand.on(acct.name) else 1)["recovery"]
        auth = acct.p.repo.authority  # (held at once, as staff, before the directory reads it)
        u = {"digest": auth.unchecked[-1]["digest"].hex(), "seen": int(time.time() * 1000), "posts": 0}
        self._made_here[auth.id] = self._holds[auth.id] = (time.monotonic(), u)
        sess.recovery = self.stand.kept(acct.name, keys)
        return {"go": "/app/recovery", "flash": "You have a new recovery key."}

    def _standin_on(self, acct: Account, sess: Session, form: dict) -> dict:
        if self.standin_offer == "off" or acct.trust != "full":
            raise ValueError("This server can't stand in for you.")
        sess.recovery = self.stand.turn_on(acct, form.get("key", ""))
        return {"go": "/app/recovery", "flash": "This server can now reset your password."}

    def _standin_off(self, acct: Account, sess: Session, form: dict) -> dict:
        self._password_ok(acct, sess, form)
        sess.recovery = self.stand.turn_off(acct)
        return {"go": "/app/recovery", "flash": "The server no longer stands in for you."}

    def _take_over(self, acct: Account, sess: Session, form: dict) -> dict:
        sess.recovery = self.stand.kept(acct.name, acct.p.replace_controller(form.get("key", ""))["recovery"])
        return {"go": "/app/recovery", "flash": "This device is the controller now."}

    def _relay_form(self, acct: Account, sess: Session) -> str:
        """A site not hosted here (the app with no server's): the server whose head relay it
        names, so readers hear at once when it publishes."""
        if "/host" in self.roles:  # (a site here: this server's relay carries it already)
            return ""
        cur = acct.p.relay() or ""
        shown = cur.split("://", 1)[-1].split("/")[0] if cur else ""
        return (f"<h2>Relay</h2><form method=post action=/app/relay>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/sharing>"
                f"<label>Server <input name=url value='{_e(shown)}' placeholder='social.example' "
                "autocapitalize=none></label><button>Save</button></form>")

    def _consent_form(self, acct: Account, sess: Session) -> str:
        from .profile import AGGREGATE_CHOICES

        cur = acct.p.preferences()["aggregate"] or ""
        opts = "".join(f"<option value='{v}'{' selected' if v == cur else ''}>{t}</option>"
                       for v, t in AGGREGATE_CHOICES)
        return (f"<h2>Aggregators</h2><form method=post action=/app/aggregate>{csrf(sess)}"
                f"<input type=hidden name=back value=/app/settings/sharing>"
                f"<label>What they may do with your posts <select name=level>{opts}</select></label>"
                "<button>Save</button></form>")

    def _profile_form(self, acct: Account, sess: Session) -> str:
        from coulomb.media import MIMES
        from coulomb.profiles import BIO_MAX, NAME_MAX

        me = acct.p.about()
        remove = ("<label class=check><input type=checkbox name=remove value=1> Remove the picture</label>"
                  if me["avatar"] else "")
        return (f"<form method=post action=/app/profile enctype=multipart/form-data "
                f"class=profile-form>{csrf(sess)}<input type=hidden name=back value=/app/settings/profile>"
                f"<div class=who>{_avatar(me, me['identity'], 96)}<label>Picture "
                f"<input type=file name=picture accept='{','.join(MIMES)}' data-picture></label></div>{remove}"
                f"<label>Name <input name=name value='{_e(me['name'])}' maxlength={NAME_MAX} required></label>"
                f"<label>Bio <textarea name=bio maxlength={BIO_MAX} rows=3>{_e(me['bio'])}</textarea></label>"
                f"<input type=hidden name=index_shown value=1><label class=check><input type=checkbox name=index "
                f"value=1{' checked' if me.get('index', True) else ''}> Public index</label>"
                "<p class=muted>Search engines and signed-out visitors' lists can include you.</p>"
                "<button class=primary>Save</button></form>")

    def _set_profile(self, acct: Account, form: dict, files: list):
        pic = next((d for n, _, d in files if n == "picture" and d), None)
        acct.p.set_profile(form.get("name", ""), form.get("bio", ""),
                           base64.b64encode(pic).decode() if pic else None,
                           remove_avatar=form.get("remove") == "1" and pic is None,
                           index=form.get("index") == "1" if form.get("index_shown") else None)
        self._about(acct)  # (the header's name and picture; whether its site is indexed)

    def _circle_navs(self, q: str, unread: int = 0) -> list[str]:
        """A circle's menu: its feed, its chat, its pictures, its members."""
        navs = [nav_link(f"/app/circle/{q}", "Feed", "feed")] if self._part("social") else []
        navs += [nav_link(f"/app/groups/circle-{q}", "Chat", "chat", unread)] if self._part("chat") else []
        navs += [nav_link(f"/app/gallery/circle/{q}", "Gallery", "image")] if self._part("gallery") else []
        return navs + [nav_link(f"{self._circle_home()}{q}/members", "Members", "people", key="members")]

    def _square_navs(self, q: str, unread: int = 0) -> list[str]:
        """A square's menu (design C.SQ): its feed, its chat (the room's), its pictures, its people
        (the same keys as a circle's: one arrangement for both)."""
        navs = [nav_link(f"/app/square/{q}", "Feed", "feed")] if self._part("social") else []
        navs += [nav_link(f"/app/rooms/{q}", "Chat", "chat", unread)] if self._part("chat") else []
        navs += [nav_link(f"/app/gallery/square/{q}", "Gallery", "image")] if self._part("gallery") else []
        return navs + [nav_link(f"/app/square/{q}/people", "People", "people", key="members")]

    def _app_tab(self, acct: Account, sess: Session) -> str:
        """This browser: installing the app (app.js says how, here), notifications (web_notify), and
        how its menus are arranged (app.js: the account's menu, from the page's; a circle's, from
        the template)."""
        spaces = self._spaces(acct)[0]  # (circles and squares share one arrangement: a circle's links)
        circle = (f"<h3>In a circle or square</h3><div class=menu-edit data-menu-edit=circle><template>"
                  f"<nav>{''.join(self._circle_navs(spaces[0]['id']))}</nav></template></div>") if spaces else ""
        share = ("<div data-share-to hidden><h2>Post about a page</h2>"
                 "<p><a data-bookmarklet draggable=true>Post about it</a> "
                 "<span class=muted>Drag it to your bookmarks.</span></p>"
                 "<p class=muted>A feed reader's “send to”: <code data-share-url></code> and the page's address</p>"
                 "</div>") if self._part("social") else ""
        return (display_form() + "<h2>Install</h2><div data-install><p class=muted data-install-state>…</p>"
                "<p><button type=button data-install-go hidden>Install</button></p></div>" + share
                + self.notifier.section(acct, sess) + "<h2>Menu</h2><div class=menu-edit data-menu-edit=main></div>"
                + circle)

    def _archive_tab(self, acct: Account, sess: Session) -> str:
        """Moving: a new name, another server, an archive (coulomb_app.web_move, archive)."""
        from . import archive

        waiting = sum(len(r.get("pending") or []) for _, r in acct.p.repo.box.items(archive.MOVED))
        rename = self.text.html("account") + ("<h2>Rename <small class=muted>on this server</small></h2>"
                  "<p class=muted>Same account at a new address. The old name keeps working.</p>"
                  f"<form method=post action=/app/move/rename>{csrf(sess)}"
                  "<input type=hidden name=back value=/app/settings/archive>"
                  f"<label>New name <input name=name value='{_e(sess.name)}' pattern='[a-z0-9\\-]{{1,32}}' "
                  "autocapitalize=none required></label><button>Rename</button></form>") \
            if not self.host.separate else ""
        moving = self.moves.moving(sess.name)
        if moving is not None:
            missing = sum(len(m) for m in moving["missing"].values())
            copying = (
                "<h2>Moving here</h2>"
                f"<p>Its site's files: {min(moving['done'], moving['total']) - missing} of {moving['total']} "
                "copied from where it was.</p>"
                + (f"<p class=muted>{missing} couldn't be: they're tried again every hour, or come from "
                   "the parts of its site's files.</p>"
                   f"<form method=post action=/app/move/parts enctype=multipart/form-data>{csrf(sess)}"
                   "<label>Parts <input type=file name=part multiple required></label><button>Add</button></form>"
                   f"<form method=post action=/app/move/stop>{csrf(sess)}"
                   "<button class=quiet>Stop: leave them out</button></form>" if missing else ""))
        else:
            copying = ""
        away = ("<h2>Move <small class=muted>to another server</small></h2>"
                "<p class=muted>Downloads the account and stops it here. On the new server, choose "
                "Moving here? and give it what you downloaded.</p>"
                f"<form method=post action=/app/move/away>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/archive>"
                "<label class=check><input type=radio name=depth value=shallow checked> Shallow: the new "
                "server copies its site's files from here</label>"
                "<label class=check><input type=radio name=depth value=deep> Deep: its site's files too, "
                "in parts, for when this server is gone</label>"
                "<label class=check><input type=checkbox required> Stop using it here</label>"
                "<button>Download and move</button></form>") if acct.trust == "full" and not acct.page_device else ""
        return (copying + rename + (away if moving is None else "")
                + "<h2>Export <small class=muted>a copy</small></h2>"
                "<p class=muted>Posts, follows, circles and messages, for another account to import. "
                "This one stays as it is.</p>"
                f"<form method=post action=/app/archive/export>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/archive>"
                "<label>Passphrase for the file <input name=passphrase type=password minlength=8 "
                "autocomplete=new-password required></label><button>Download archive</button></form>"
                "<h2>Import <small class=muted>an export</small></h2>"
                f"<form method=post action=/app/archive/import enctype=multipart/form-data>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/archive>"
                "<input type=file name=archive multiple>"
                "<label>Its passphrase <input name=passphrase type=password autocomplete=off required></label>"
                "<button>Import</button></form>"
                + (f"<p class=muted>Waiting for people to move here: {waiting}</p>" if waiting else ""))

    def _export_archive(self, acct: Account, sess: Session, form: dict):
        """An export: one file, or (over archive.PART_MAX) parts, kept a while to download."""
        from . import archive

        data = base64.b64decode(acct.run(lambda: acct.p.export_archive(form.get("passphrase", ""))))
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if archive.account_parts(data) == 1:
            return self._file(f"coulomb-{sess.name}-{day}.archive", data)
        d = self.base / sess.name / archive.EXPORTS
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(mode=0o700)
        write_atomic(d / "export", data, mode=0o600)  # (sealed with its passphrase, as downloaded)
        write_atomic(d / "rec.json", json.dumps({"id": os.urandom(16).hex(), "day": day,
                                                 "until": time.time() + 3600}).encode())
        return self._page(sess, "Export", self._export_parts(sess, archive.account_parts(data)))

    @staticmethod
    def _file(filename: str, data):
        return 200, {"Content-Type": "application/octet-stream", "X-Content-Type-Options": "nosniff",
                     "Cache-Control": "no-store", "Content-Disposition": f"attachment; filename={filename}"}, data

    @staticmethod
    def _export_parts(sess: Session, n: int) -> str:
        return (f"<h2>Export</h2><p>In {n} parts: download each.</p>"
                f"<form method=post action=/app/archive/export/part>{csrf(sess)}<p>"
                + "".join(f"<button name=k value={k}>{k}</button>" for k in range(1, n + 1))
                + "</p></form><p><a href=/app/settings/archive>Done</a></p>")

    def _export_part(self, sess: Session, form: dict):
        from . import archive

        d = self.base / sess.name / archive.EXPORTS
        try:
            rec = json.loads((d / "rec.json").read_text())
        except (OSError, ValueError):
            rec = None
        if rec is None or rec["until"] < time.time():
            shutil.rmtree(d, ignore_errors=True)
            raise ValueError("That export has gone: make it again.")
        data = (d / "export").read_bytes()
        n, k = archive.account_parts(data), int(form.get("k") or 0)
        return self._file(f"coulomb-{sess.name}-{rec['day']}-{k}of{n}.part",
                          archive.account_part(data, bytes.fromhex(rec["id"]), k, "export"))

    def _import_archive(self, acct: Account, form: dict, files: list):
        """An export: its file, or its parts (each kept until they've all come; then it)."""
        from . import archive

        uploads = [d for name, _f, d in files if name == "archive" and d]
        base = self.base / acct.name / archive.IMPORTS
        now = time.time()
        if base.is_dir():
            for old in base.iterdir():  # (ones never finished)
                if now - old.stat().st_mtime > 86400:
                    shutil.rmtree(old, ignore_errors=True)
        whole, said = None, ""
        for data in uploads:
            try:
                part = archive.read_part(data)
            except archive.ArchiveError:
                whole = data
                continue
            if part["kind"] != "export":
                raise ValueError("That's a part of an account: bring it with Moving here, when signing up.")
            d = base / part["archive"].hex()
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_atomic(d / f"part-{part['part']}", part["entries"][0][4], mode=0o600)
            n = part["of"]
            got = sum((d / f"part-{k}").exists() for k in range(1, n + 1))
            if got == n:
                with open(d / "whole", "wb") as out:
                    out.writelines((d / f"part-{k}").read_bytes() for k in range(1, n + 1))
            said = f"{got} of {n} parts here: add the others."
        if whole is None:  # (an export whose parts have all come: tried, until it's imported)
            ready = sorted(base.glob("*/whole")) if base.is_dir() else []
            if not ready:
                if said:
                    return said
                raise ValueError("Choose an archive file.")
            whole, done = ready[0].read_bytes(), ready[0].parent
        else:
            done = None
        content = archive.unseal(whole, form.get("passphrase", ""))
        if "account" in content:
            raise ValueError("That file is a whole account: bring it with Moving here, when signing up.")
        got = self._imported(acct, acct.p.import_content(content))
        if done is not None:
            shutil.rmtree(done, ignore_errors=True)
        return got

    def _imported(self, acct: Account, got: dict) -> str:
        for other in list(self.accounts.values()):  # (those here who were waiting for this one)
            if other is not acct and other.client is not None:
                other.pool.submit(lambda o=other: o.p.relink_archive())
        return self._imported_note(got)

    @staticmethod
    def _imported_note(got: dict) -> str:
        made = ", ".join(f"{got[k]} {k}" for k in ("posts", "follows", "circles", "messages") if got.get(k))
        left = len(got.get("skipped") or []) + len(got.get("missing") or [])
        return "Imported" + (f": {made}." if made else ".") + (f" {left} couldn't be." if left else "")

    def _password_form(self, sess: Session) -> str:
        cur = WebMaster.kdf(self.base / sess.name) or {"kdf": "password"}
        new = ""
        if time.time() - sess.passkey_at < PASSKEY_RESET_S:  # (just in with a passkey: no old password asked)
            new = ("<h2>A new password</h2><form method=post action=/app/password/new data-kdf=signup "
                   f"data-kdf-params='{_e(json.dumps(WEB_KDF))}'>{csrf(sess)}"
                   "<input type=hidden name=back value=/app/settings/sign-in>"
                   f"<input type=text name=name value='{_e(sess.name)}' autocomplete=username hidden>"
                   "<label>New password <input name=password type=password minlength=8 "
                   "autocomplete=new-password required></label><button>Set it</button></form>")
        return new + (
                "<h2>Password</h2><form method=post action=/app/password data-kdf=change "
                f"data-kdf-current='{_e(json.dumps(cur))}' data-kdf-params='{_e(json.dumps(WEB_KDF))}'>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/sign-in>"
                f"<input type=text name=name value='{_e(sess.name)}' autocomplete=username hidden>"
                "<label>Current password <input name=old type=password autocomplete=current-password required>"
                "</label><label>New password <input name=new type=password minlength=8 "
                "autocomplete=new-password required></label><button>Change password</button></form>"
                f"<p class=sign-out>{button(sess, 'logout', 'Sign out', '/app/')}</p>"
                + self._passkeys_form(sess) + self.forgot.contact_form(sess, "/app/settings/sign-in"))

    def _passkeys_form(self, sess: Session) -> str:
        rows = "".join(
            f"<tr><td>{_e(k.get('label') or 'passkey')}</td><td class=muted>{_when(k.get('at'))}</td>"
            f"<td class=muted>{'used ' + _when(k['used']) if k.get('used') else ''}"
            f"{'' if k.get('wrapped') else ' · signs in only while the server stands in'}</td><td>"
            + button(sess, "passkey/remove", "Remove", "/app/settings/sign-in", id=k["id"],
                     confirm="Remove this passkey?") + "</td></tr>"
            for k in Passkeys(self.base / sess.name).all())
        return ("<h2>Passkeys</h2>" + (f"<table>{rows}</table>" if rows else "")
                + f"<form>{csrf(sess)}<label>Name <input name=label maxlength=60 placeholder='This phone'></label>"
                "<button type=button data-passkey=add>Add a passkey</button></form>")

    def _new_password(self, acct: Account, sess: Session, form: dict) -> str:
        """Just signed in with a passkey: a new password without the old one."""
        if time.time() - sess.passkey_at >= PASSKEY_RESET_S:
            raise ValueError("Sign in with your passkey again first.")
        WebMaster.write(self.base / sess.name, acct.client.master_key(),
                        *self._new_wrapping(form, "key", form.get("password", "")))
        sess.passkey_at = 0.0
        self._end_sessions(sess.name, sess.token)
        return "Password changed."

    def _change_password(self, acct: Account, sess: Session, form: dict) -> str:
        """A new password; every other sign-in of the account ends (someone
        who knew the old one is out)."""
        base, current = self.base / sess.name, acct.client.master_key()
        kdf = WebMaster.kdf(base)
        try:
            if kdf is None:
                got = PassphraseMaster(base, form.get("old", "")).load()
            else:
                got = WebMaster.load(base, bytes.fromhex(form["old_key"]) if form.get("old_key")
                                     else web_keys(form.get("old", ""), kdf)[0])
        except (SecretsError, ValueError):
            got = None
        if not hmac.compare_digest(got or b"", current):
            raise ValueError("The current password isn't right.")
        WebMaster.write(base, current, *self._new_wrapping(form, "new_key", form.get("new", "")))
        self._end_sessions(sess.name, sess.token)
        return "Password changed."

    def _end_sessions(self, name: str, keep: str | None = None):
        """Every sign-in of `name` over, but `keep`'s."""
        with self.lock:
            for t, s in list(self.sessions.items()):
                if s.name == name and t != keep:
                    del self.sessions[t]
        mine = self._session_file(keep) if keep else None
        for f in (self.base / "_sessions").glob("*.json"):
            try:
                if f != mine and json.loads(f.read_text())["name"] == name:
                    f.unlink()
                    self._kept_by(-1)
            except (OSError, ValueError, KeyError):
                pass

    # --- HTML -------------------------------------------------------------------------------

    def _found(self, acct: Account, sess: Session, q: str) -> str | None:
        """A search that's a handle or a link (not a name): whom it names, as a card to follow or
        message them from; None: not one, searched as words."""
        from coulomb.handles import key, kind
        from coulomb.ids import identity_text

        t = q.strip()
        h = key(t.lstrip("@"))
        if not t or " " in t or not any(c in t for c in "@/.") or (h and kind(h) == "local"):
            return None
        auth = self.handles.find(t)
        if auth is None:
            return f"<p class=muted>No one found at {_e(t)}.</p>"
        ident, site = identity_text(auth.id), auth.locations[0]
        handle = auth.handles[0] if auth.handles else ""
        href = "/app/people/" + (urllib.parse.quote("@" + handle, safe="@:") if handle else urllib.parse.quote(ident))
        here = "/app/people?" + urllib.parse.urlencode({"q": t})
        if ident == acct.p.whoami()["identity"]:
            acts = "<span class=muted>you</span>"
        elif acct.p.followed(auth.id) is not None:
            acts = button(sess, "unfollow", "Unfollow", here, identity=ident)
        else:
            acts = button(sess, "follow", "Follow", here, "primary", identity=ident, location=site)
        if ident != acct.p.whoami()["identity"] and self.has("chat"):
            acts += f"<a href='/app/messages/{urllib.parse.quote(ident)}'>Message</a>"
        return f"<ul class=people>{person_card(ident, href, '', handle, '', None, acts, where=site)}</ul>"

    def _who(self, form: dict) -> tuple[str, str]:
        """Whom a form names, as (identity, site address): as given (a Follow button knows both),
        else from `who` as someone would write it -- a handle (name@server, a domain; a bare name:
        someone here), a page of theirs (server/@name) or their site's address."""
        if form.get("identity") and form.get("location"):
            return form["identity"], self._followable(form["location"])
        from coulomb.handles import key, kind
        from coulomb.ids import identity_text

        who = (form.get("who") or "").strip()
        if not who:
            raise ValueError("Give a handle or a site address.")
        h, here = key(who.lstrip("@")), self.host.handle_host()
        if h and kind(h) == "local" and here:
            who = f"{h}@{here}"
        auth = self.handles.find(who)
        if auth is None:
            raise ValueError(f"No one found at {who}.")
        return identity_text(auth.id), self._followable(auth.locations[0])

    def _followable(self, location: str) -> str:
        loc = location.strip()
        if not loc.startswith(self._local) and not self._reachable(loc if loc.endswith("/") else loc + "/"):
            raise ValueError("That address can't be followed from here.")
        return loc

    def _welcome(self, error: str = "", signup: dict | None = None, signup_form: bool | None = None,
                 next_: str | None = None, moving: bool = False) -> str:
        """Sign in, and sign up: open, or with an invite link's code; and moving here (`moving`:
        that form's the one that went wrong)."""
        f = signup or {}
        code = f.get("code", "")
        if signup_form is None:
            signup_form = bool(code) or self.host.open_signup
        text = self.text
        coded = f"<input type=hidden name=code value='{_e(code)}'>" if code else ""
        name_in = (f"<label>Username <input name=name value='{_e(f.get('name', ''))}' "
                   "pattern='[a-z0-9\\-]{1,32}' autocapitalize=none placeholder='e.g. jane-doe' "
                   "required></label>")
        signup_html = (
            f"<form class=card method=post action=/app/signup data-kdf=signup data-kdf-params='{_e(json.dumps(WEB_KDF))}'>"
            "<h2>Sign up</h2>" + text.html("signup") + coded + name_in
            + f"<label>Display name <input name=display value='{_e(f.get('display', ''))}'></label>"
            "<label>Password <input name=password type=password minlength=8 autocomplete=new-password "
            "required></label>"
            + (("<label class=check><input type=checkbox name=standin value=1"
                f"{' checked' if f.get('standin', '1' if self.standin_offer == 'default' else '') == '1' else ''}>"
                " Let this server reset my password</label><p class=muted>If you forget your password, the "
                "server can reset it for you. This also means it can open your account without you.</p>")
               if self.standin_offer != "off" else "")
            + "<p class=muted>Otherwise, you'll need a passkey or another signed-in device to get back "
            "in.</p>"
            + "<details><summary>Recovery contact (optional)</summary>"
            f"<label>Email <input type=email name=email value='{_e(f.get('email', ''))}' autocomplete=email "
            "maxlength=254></label><label>Note to the admins <textarea name=note maxlength=500 "
            "placeholder='Another way to reach you, or how they’d know it’s really you'>"
            f"{_e(f.get('note', ''))}</textarea></label></details>"
            + (f"<fieldset><legend>How much do you trust this server?</legend>"
               f"{self._trust_choice('posts' if f.get('level') == 'posts' else 'full')}</fieldset>"
               if self.browser_device else "")
            + "<button>Sign up</button></form>"
        ) if signup_form else (f"<div class=card>{text.html('closed')}</div>" if text.html("closed") else "")
        move_html = (
            f"<details class=moving{' open' if moving else ''}><summary>Moving here from another server?</summary>"
            + text.html("moving") + "<form method=post action=/app/move-in enctype=multipart/form-data>"
            "<p class=muted>The account file you exported from your old server.</p>" + coded + name_in
            + "<label>Account file <input type=file name=account multiple required></label>"
            "<button>Continue</button></form></details>"
        ) if signup_form else ""
        host = urllib.parse.urlsplit(self.public).hostname or "Coulomb"
        welcome = text.html("welcome") or ("<p class=muted>Post, chat, and share photos. What you post also "
                                            "shows up on your own website.</p>")
        return (f"<div class=welcome><h1>{_e(host)}</h1>" + welcome
                + (text.html("invite") if code else "")
                + (f"<p class=err>{_e(error)}</p>" if error else "")
                + "<div class=two><form class=card method=post action=/app/login data-kdf=login><h2>Sign in</h2>"
                + (f"<input type=hidden name=next value='{_e(next_)}'>" if next_ and _local(next_) else "")
                + "<label>Username <input name=name autocomplete=username autocapitalize=none required></label>"
                "<label>Password <input name=password type=password autocomplete=current-password required>"
                "</label>" + ("<label class=check><input type=checkbox name=remember value=1> "
                              "Stay unlocked on this browser</label>" if self.browser_device else "")
                + "<button>Sign in</button><p><button type=button data-passkey=login>Use a passkey</button> "
                "<a href=/app/forgot>Forgot your password?</a></p></form>"
                + signup_html + "</div>" + move_html + "</div>")

    def _page(self, sess: Session | None, title: str, body: str, refresh: int | None = None, wide: bool = False):
        flash = ""
        if sess is not None and sess.flash:
            kind, msg = sess.flash
            sess.flash = None
            flash = f"<p class='flash {kind}'>{_e(msg)}</p>"
        acct = self.accounts.get(sess.name) if sess is not None else None
        reset = self.stand.pending(sess.name) if acct is not None else None
        asked = self.forgot.pending(sess.name) if acct is not None else None
        if asked is not None:  # (a forgotten password: a device still signed in approves it)
            flash += ("<div class='flash err'>Someone asked to reset your password, "
                      f"{_when(int(asked['at'] * 1000))}. If it was you, type the code that device shows."
                      f"<form method=post action=/app/forgot/approve>{csrf(sess)}"
                      "<input type=hidden name=back value=/app/><input name=code inputmode=numeric "
                      "autocomplete=one-time-code maxlength=6 required aria-label=Code> <button>Approve</button>"
                      "</form>" + button(sess, "forgot/deny", "It wasn't me", "/app/") + "</div>")
        if reset is not None:  # (a stand-in reset: until it's done, every page says so)
            flash += (f"<div class='flash err'>The server will reset your password and recovery key on "
                      f"{day_of(int(reset['due'] * 1000))}. "
                      + button(sess, "devices/standin-cancel", "Cancel it", "/app/settings/sign-in") + "</div>")
        body_class, visitor = "", False
        if acct is not None:
            name = acct.about.get("name") or sess.name
            mine = f"/app/people/{urllib.parse.quote(acct.identity)}" if acct.identity else "/app/"
            me = (f"<a class=me href='{mine}' title='{_e(sess.name)}'>"
                  f"{_avatar(acct.about, acct.identity, 32)}<b>{_e(name)}</b></a>")
            spaces, here, invited = self._spaces(acct)
            space = next((x for x in spaces if x["id"] == here), None)
            if space is not None and space.get("kind") == "square":  # (a square: its feed, its chat, its people)
                navs, menu = self._square_navs(space["id"], space["unread"]), "circle"
                where = f"▢ {_e(space['name'])}"
            elif space is not None:  # (a circle: its feed, its chat, its members; nothing of the account's)
                navs, menu = self._circle_navs(space["id"], space["unread"]), "circle"
                where = f"🔒 {_e(space['name'])}"
            else:
                menu = "main"
                navs = [x for part in self.parts for x in part.nav(acct, sess)]
                navs += [nav_link("/app/people", "People", "people")]
                notices = self.admin.notices(acct)
                if notices:  # (decisions about their content: coulomb.moderation)
                    n = self.admin.unseen(acct)
                    navs += [nav_link("/app/notices", "Notices", "flag", n)]
                if self.admin.staff(acct):
                    n = self.host.mod.open_count()
                    navs += [nav_link("/app/admin", "Moderation", "shield", n)]
                if self._part("social") or self._part("gallery"):  # (no circles yet: where to start one; or one to join)
                    n = invited
                    if n or not spaces:
                        navs += [nav_link(self._circles_page(), "Circles", "circles", n)]
                if not spaces:  # (and the account's settings)
                    navs += [nav_link("/app/settings", "Settings", "gear")]
                where = f"{ICON['pub']} Public"
            top = f"<span class=space-title>{where}</span>" if spaces else me
            rail = ""
            if spaces:  # (spaces: public and each circle; the account's own things at the bottom)
                body_class = " spaces"
                icons = "".join(
                    f"<a class='space c{_hue(x['id'])}{' sq' if x.get('kind') == 'square' else ''}"
                    f"{' on' if x is space else ''}' href="
                    f"{'/app/square/' if x.get('kind') == 'square' else self._circle_home()}{x['id']} "
                    f"title='{_e(x['name'])}'>{_e(_initials(x['name']))}"
                    + (f"<b class=dot>{x['unread']}</b>" if x["unread"] else "") + "</a>" for x in spaces)
                rail = (f"<nav class=rail aria-label=Spaces><a class='space pub{' on' if space is None else ''}' "
                        f"href=/app/ title=Public aria-label=Public>{ICON['pub']}</a>{icons}"
                        f"<span class=rail-title aria-hidden=true>{where}</span><span class=rail-end>"
                        f"<a class='space add' href={self._circles_page()} title='Circles and squares' "
                        f"aria-label='Circles and squares'>{ICON['add']}</a>"
                        f"<a class='space gear' href=/app/settings title=Settings aria-label=Settings>{ICON['gear']}</a>"
                        f"{me}</span></nav>")
            # (when the account last synced, for its tab held down: app.js)
            synced = f" data-synced={int(acct.synced * 1000)}" + (
                f" data-sync-error='{_e(acct.sync_error)}'" if acct.sync_error else "")
            header = (f"{rail}<header class='site app'{synced}>{top}<nav class='site arranging' data-menu={menu}>{_here(navs)}</nav>"
                      f"<span class=end>{button(sess, 'logout', 'Sign out', '/app/')}</span></header>")
        elif getattr(self, "visitors", None) is not None:  # (not signed in, where anyone may read what is public)
            visitor = True
            header = (f"<header class='site app'><a class=me href=/app/><b>Coulomb</b></a>"
                      f"<nav class=site data-menu=public>{_here(self.visitors.nav())}</nav>"
                      "<span class=end><a class=button href=/app/>Sign in</a></span></header>")
        else:
            header = "<header class='site app'><a class=me href=/app/><b>Coulomb</b></a></header>"
        if sess is not None and current_part.get().startswith("#"):  # (one element of the page: a post)
            el = _element(body, current_part.get()[1:])
            if el is not None:
                return self._fragment(sess, el)
        said = getattr(self, "text", None)  # (the operator's: none in the static app)
        banner, footer = (said.html("banner", "server-text banner"), said.footer()) if said is not None else ("", "")
        # (without the script: the page reloads itself; with it, /app/events says when)
        meta = f"<noscript><meta http-equiv=refresh content={refresh}></noscript>" if refresh else ""
        if self.browser_device:  # (its script on every page: it keeps the browser key at sign-in)
            meta += "<script src=/app/page.js defer></script>"
            if acct is not None and acct.page_device:  # (the session's token: the browser device runs)
                meta += f"<meta name=csrf content='{_e(sess.csrf)}'>"
        if getattr(self, "build", None):  # (an open page of an older build reloads: app.js; not the static app's)
            meta += f"<meta name=coulomb-build content={self.build}>"
        page = (f"<!doctype html><html lang=en><head><meta charset=utf-8>{meta}"
                f"<meta name=viewport content='width=device-width,initial-scale=1,interactive-widget=resizes-content'><title>{_e(title)}{'' if title == 'Coulomb' else ' · Coulomb'}"
                f"</title>{pwa.head(self._installs_as())}<script src={_v('/app/display.js')}></script><link rel=stylesheet href={_v('/app/style.css')}><script src={_v('/app/emoji.js')} defer></script><script src={_v('/app/kdf.js')} defer></script><script src={_v('/app/passkey.js')} defer></script><script src={_v('/app/app.js')} defer></script></head><body{f" class='app{body_class}' data-me='{_e(acct.name)}'" if acct is not None else " class='app visitor'" if visitor else ''}>{header}<main{' class=wide' if wide else ''}>{banner}{flash}{body}{footer}</main>"
                f"</body></html>")
        return 200, dict(self.html_headers), page.encode()

    def _part(self, name: str):
        return next((p for p in self.parts if p.name == name), None)

    def _circle_home(self) -> str:
        """Where a circle's pages are: the social part's (its feed), else the gallery's."""
        return "/app/circle/" if self._part("social") or not self._part("gallery") else "/app/gallery/circle/"

    def _circles_page(self) -> str:
        return "/app/circles" if self._part("social") or not self._part("gallery") else "/app/gallery/circles"

    def _installs_as(self) -> str:
        """Which projection this page's app is (pwa.APPS: installed from here, that one): the part
        whose page it is, else the first (social, where there is one)."""
        seg = current_path.get().removeprefix("/app/").split("/", 1)[0]
        part = next((p for p in self.parts if seg in p.routes), None) or self._part("social") or \
            (self.parts[0] if self.parts else None)
        return part.name if part is not None and part.name in pwa.APPS else "social"

    def _spaces(self, acct: Account) -> tuple[list[dict], str | None, int]:
        """(the account's circles shown as spaces, the one this page is in, how
        many circles there are to join)."""
        if self._part("social") is None and self._part("gallery") is None:
            return [], None, 0
        path = current_path.get()

        def look():
            spaces = acct.p.spaces()
            here = None
            m = re.match(r"/app/(?:circle/|gallery/circle/|groups/(?:new-room/)?circle-)([0-9a-f]{32})", path)
            if m:
                here = m.group(1)
                if here not in {s["id"] for s in spaces}:  # (a space's private room: in the space)
                    c = next((c for c in acct.p.circles(None) if c["id"] == here), None)
                    up = c.get("parent") if c else None
                    here = (up.hex() if isinstance(up, bytes) else up) or here
            else:
                m = re.match(r"/app/(?:square|rooms|gallery/square)/(c1o[a-z2-7]+\.[a-z2-7]+)", path)  # (a square: its
                if m and m.group(1) in {s["id"] for s in spaces}:  # feed, chat, pictures, people)
                    here = m.group(1)
                else:  # (a post's page, or a picture post's: in its circle, or its square)
                    m = re.match(r"/app/(?:post|edit|quote|gallery/p|gallery/edit)/([^/?#]+)", path)
                    eid = urllib.parse.unquote(m.group(1)) if m else None
                    here = (acct.p.circle_of(eid) if not path.startswith("/app/gallery/") else None) if m else None
                    if m and here is None:
                        sq = acct.p.square_of(eid)
                        here = sq if sq in {s["id"] for s in spaces} else None
            return spaces, here, len(acct.p.circle_invites())
        if threading.current_thread().name.startswith(f"web-{acct.name}_"):
            return look()  # (already on the account's thread)
        return acct.run(look)

    def _site_media(self, oid: str) -> str | None:
        """A public image of a site here, at the sites' address (the browser fetches it from
        the bucket or the CDN, not through this server): None if it isn't there (not
        published yet; someone else's server's) or is withheld here."""
        from coulomb import layout
        from coulomb.ids import owner_of, parse_object

        try:
            oid_b = parse_object(oid)
        except ValueError:
            return None
        host, path = self.host, layout.obj(oid_b)
        name = host.kv.get(host.NS, "iid/" + owner_of(oid_b).hex())
        if name is None:
            return None
        name = host.resolve(name.decode())
        if not host.has_file(name, path) or host.withheld(name, path):
            return None
        return host.site_url(name) + path

    def _fragment(self, sess: Session | None, body: str, extra: dict | None = None):
        """Pieces of a page (X-Fragment: 1), with the flash if there's one."""
        flash = ""
        if sess is not None and sess.flash:
            kind, msg = sess.flash
            sess.flash = None
            flash = f"<p class='flash {kind}'>{_e(msg)}</p>"
        return 200, {**self.html_headers, "X-Fragment": "1", "Vary": "X-Part", **(extra or {})}, (flash + body).encode()


current_path: contextvars.ContextVar[str] = contextvars.ContextVar("current_path", default="")
current_peer: contextvars.ContextVar[str] = contextvars.ContextVar("current_peer", default="")  # (PEER)


def _addr_key(peer: str) -> str:
    """Where sign-in tries are counted for an address: an IPv4 address itself, an IPv6 one
    by its /64 (one home or server gets a whole /64); "" for none, or one that isn't an address."""
    import ipaddress

    try:
        ip = ipaddress.ip_address(peer.strip("[]"))
    except ValueError:
        return ""
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
    return str(ip)
current_part: contextvars.ContextVar[str] = contextvars.ContextVar("current_part", default="")  # (X-Part)


def _hue(cid: str) -> int:
    return int(cid[:2], 16) % 8


def _here(navs: list[str]) -> str:
    """The menu's links, the one for this page marked (the longest that leads to it; Home only itself)."""
    path, best = current_path.get(), ""
    for x in navs:
        m = re.match(r"<a href=([^ >]+)", x)
        h = m.group(1) if m else ""
        if h and (path == h or (h != "/app/" and path.startswith(h.rstrip("/") + "/"))) and len(h) > len(best):
            best = h
    return "".join(x.replace(f"<a href={best} ", f"<a href={best} aria-current=page ", 1)
                   if best and x.startswith(f"<a href={best} ") else x for x in navs)


def _initials(name: str) -> str:
    """A circle's square: the first letters of its first two words (an emoji as it is)."""
    words = name.split()
    if not words:
        return "?"
    if not words[0][0].isalnum():
        return words[0][0]
    return "".join(w[0] for w in words[:2] if w[0].isalnum()).upper()


@functools.cache
def _emoji_json() -> bytes:
    from microblog import emoji

    return json.dumps([[e, name, 1 if t else 0] for g in emoji.GROUPS for e, name, t in g["items"]],
                      ensure_ascii=False, separators=(",", ":")).encode()


NOINDEX = "noindex, nofollow"  # (--web-noindex: search engines leave these pages out)
HTML_HEADERS = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; "
                "connect-src 'self'; img-src 'self' data: blob:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; "
                "manifest-src 'self'; worker-src 'self'"}

NAV_CSS = (  # (the account and where to go: a bar on top; on a wide screen, a sidebar)
    "header.app{max-width:none;margin:0;padding:.45rem .75rem;display:flex;align-items:center;gap:.9rem}"
    "header.app .me{display:flex;align-items:center;gap:.55rem;color:var(--fg);flex:none}"
    "header.app .me:hover{text-decoration:none}header.app .me .avatar~b{display:none}"
    "header.app nav.site{margin:0;flex:1;min-width:0;flex-wrap:nowrap;overflow-x:auto;gap:.2rem;font-size:.92rem;"
    "justify-content:space-around;scrollbar-width:none}"
    # (this browser's arrangement of it, app.js: hidden until arranged, then faded in; shown anyway
    # after a moment, should the script not run)
    "header.app nav.site{transition:opacity .15s ease-out}header.app nav.site a[hidden]{display:none}"
    "header.app nav.site.arranging{opacity:0;animation:menu-show 0s .8s forwards}@keyframes menu-show{to{opacity:1}}"
    "@media (prefers-reduced-motion:reduce){header.app nav.site{transition:none}}"
    ".menu-edit ol{list-style:none;padding:0;margin:.4rem 0;max-width:24rem}"
    ".menu-edit li{display:flex;align-items:center;gap:.3rem;padding:.15rem 0;border-bottom:1px solid var(--line)}"
    ".menu-edit li label{flex:1;margin:0;display:flex;align-items:center;gap:.5rem}"
    ".menu-edit li label input{width:auto;margin:0}.menu-edit li button{padding:.1rem .5rem;margin:0}"
    # (narrow: each link a square with its icon; its name for screen readers and as its tooltip)
    "header.app nav.site a{position:relative;flex:none;display:flex;align-items:center;justify-content:center;"
    "width:2.6rem;height:2.6rem;border-radius:.7rem;color:var(--muted);white-space:nowrap}"
    "header.app nav.site a:hover{color:var(--fg);background:var(--card);text-decoration:none}"
    "header.app nav.site a[aria-current]{color:var(--accent);background:var(--card)}"
    "header.app nav.site a .icon{width:1.45rem;height:1.45rem;flex:none}"
    "header.app nav.site a>span{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}"
    "header.app nav.site a .dot{position:absolute;top:.1rem;right:.05rem;min-width:1.05rem;padding:0 .25rem;"
    "border-radius:.55rem;background:var(--err);color:#fff;font-size:.66rem;line-height:1.05rem;text-align:center}"
    "header.app .end{display:none}header.app .end form{margin:0}"
    ".sign-out{margin-top:2rem}"
    "body.visitor>header.app .end{display:block;flex:none}"  # (Sign in: always there)
    "@media(min-width:56rem){body.app{display:grid;grid-template-columns:12.5rem minmax(0,1fr);align-items:start}"
    "body.app>header.app{position:sticky;top:0;height:100vh;height:100dvh;flex-direction:column;align-items:stretch;"
    "gap:.2rem;padding:1.2rem .7rem;border-bottom:0;border-right:1px solid var(--line);overflow-y:auto}"
    "body.app>header.app .me{padding:0 .5rem .9rem}body.app>header.app .me .avatar~b{display:inline}"
    "body.app>header.app nav.site{flex:none;flex-direction:column;align-items:stretch;gap:.1rem;overflow:visible;"
    "font-size:1rem;justify-content:flex-start}body.app>header.app nav.site a{width:auto;height:auto;"
    "justify-content:flex-start;gap:.6rem;padding:.4rem .5rem;border-radius:.4rem;color:var(--fg)}"
    "body.app>header.app nav.site a .icon{width:1.2rem;height:1.2rem;color:var(--muted)}"
    "body.app>header.app nav.site a[aria-current],body.app>header.app nav.site a[aria-current] .icon{color:var(--accent)}"
    "body.app>header.app nav.site a>span{position:static;width:auto;height:auto;overflow:visible;clip-path:none}"
    "body.app>header.app nav.site a .dot{position:static;margin-left:auto}"
    "body.app>header.app nav.site a:hover{background:var(--card);text-decoration:none}"
    ".sign-out{display:none}body.app>header.app .end{display:block;margin-top:auto;padding:0 .5rem}body.app>main{width:100%;padding-top:.6rem}}"
)

RAIL_CSS = (  # (spaces: public and each circle, as squares; the account's own at the bottom)
    "nav.rail{display:flex;gap:.45rem;align-items:center;padding:.4rem .6rem;overflow-x:auto;scrollbar-width:none;"
    "border-bottom:1px solid var(--line);background:var(--card)}"
    "nav.rail .rail-end{display:flex;gap:.45rem;align-items:center;margin-left:auto}"
    "nav.rail .space{flex:none;width:2.2rem;height:2.2rem;border-radius:.7rem;display:flex;align-items:center;"
    "justify-content:center;font-weight:700;font-size:.85rem;color:#fff;text-decoration:none;position:relative;"
    "transition:border-radius .15s}nav.rail .space:hover{border-radius:.5rem;text-decoration:none}"
    "nav.rail .space.on{box-shadow:0 0 0 2px var(--bg),0 0 0 4px var(--accent);border-radius:.5rem}"
    "nav.rail .space.pub,nav.rail .space.add,nav.rail .space.gear{background:var(--bg);color:var(--fg);"
    "font-size:1.1rem;border:1px solid var(--line)}"
    "nav.rail .space .icon{width:1.2rem;height:1.2rem}"
    ".space-title .icon,.rail-title .icon{width:1em;height:1em;vertical-align:-.12em}"
    "nav.rail .space .dot{position:absolute;top:-.35rem;right:-.35rem;font-size:.7rem}"
    "nav.rail .me .avatar~b{display:none}nav.rail .me{display:flex}"
    ".space.c0{background:#2563eb}.space.c1{background:#16a34a}.space.c2{background:#d97706}"
    ".space.c3{background:#dc2626}.space.c4{background:#7c3aed}.space.c5{background:#0891b2}"
    ".space.c6{background:#db2777}.space.c7{background:#4b5563}"
    # (a square, design C.SQ: square corners and an open middle, beside the circles' round ones)
    "nav.rail .space.sq,nav.rail .space.sq:hover,nav.rail .space.sq.on{border-radius:.15rem}"
    "nav.rail .space.sq{box-shadow:inset 0 0 0 .3rem rgba(255,255,255,.28)}"
    "nav.rail .space.sq.on{box-shadow:inset 0 0 0 .3rem rgba(255,255,255,.28),0 0 0 2px var(--bg),0 0 0 4px var(--accent)}"
    "header.app .space-title{font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:none;"
    "max-width:40%}"
    # (narrow: the space's name in the rail, beside its square, so the menu below has the whole width)
    "nav.rail .rail-title{flex:1 1 0;min-width:0;font-weight:700;white-space:nowrap;overflow:hidden;"
    "text-overflow:ellipsis;padding:0 .2rem}body.spaces>header.app .space-title{display:none}"
    "body.spaces .sign-out{display:block}body.spaces>header.app .end{display:none!important}"
    "body.chat-app.squeezed>nav.rail{display:none}body.chat-app>nav.rail{flex:0 0 auto}"
    "@media(min-width:56rem){body.app.spaces{grid-template-columns:3.8rem 12.5rem minmax(0,1fr)}"
    "body.app.spaces>nav.rail{position:sticky;top:0;height:100vh;height:100dvh;box-sizing:border-box;"
    "flex-direction:column;padding:1rem 0;gap:.6rem;border-bottom:0;border-right:1px solid var(--line);"
    "overflow-y:auto;overflow-x:hidden}"
    "body.app.spaces>nav.rail .rail-end{flex-direction:column;margin:auto 0 0}"
    "body.app.spaces>nav.rail .space{width:2.6rem;height:2.6rem;font-size:.95rem}"
    "body.app.spaces>nav.rail .rail-title{display:none}"
    "body.app.spaces>header.app .space-title{display:block;padding:0 .5rem .9rem;max-width:none;font-size:1.05rem}}"
)

LIVE_CSS = (  # (app.js's: a toast for what happened, "New posts", a message on its way)
    # (the tab you're on: tapped again it refreshes, saying so; held down it says when it last did)
    "header.app nav.site a,nav.rail a.space{-webkit-touch-callout:none;-webkit-user-select:none;user-select:none}"
    ".pulling{position:fixed;top:.8rem;left:50%;transform:translateX(-50%);z-index:20;display:flex;"
    "align-items:center;gap:.55rem;padding:.5rem 1rem;border-radius:1.3rem;background:var(--fg);color:var(--bg);"
    "font-size:.95rem;box-shadow:0 4px 18px rgb(0 0 0/.25)}"
    ".pulling>span{width:.95rem;height:.95rem;border:2px solid currentColor;border-right-color:transparent;"
    "border-radius:50%;animation:pulling .7s linear infinite}@keyframes pulling{to{transform:rotate(360deg)}}"
    "@media (prefers-reduced-motion:reduce){.pulling>span{animation-duration:2s}}"
    "nav.tabs.settings{display:flex;flex-direction:column;align-items:stretch;gap:.15rem;margin-bottom:1rem;border:0}"
    "nav.tabs.settings .tab-group{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:flex-start;gap:0 .1rem;"
    "border-bottom:1px solid var(--line)}"
    "nav.tabs.settings .tab-group>span{font-size:.75rem;text-transform:uppercase;letter-spacing:.05em;"
    "color:var(--muted);width:3.6rem;flex:none}"
    "nav.tabs.settings a{font-size:.95rem;padding:.4rem .45rem}"
    ".settings-body{display:flex;flex-direction:column;gap:1rem}"
    "section.card-set{border:1px solid var(--line);border-radius:.6rem;padding:.9rem 1rem;background:var(--card)}"
    "section.card-set>h2:first-child{margin-top:0}section.card-set>:last-child{margin-bottom:0}"
    "section.card-set form button:not([type=button]):last-child{margin-top:.4rem}"
    "details.fold{border-top:1px solid var(--line);padding:.55rem 0}details.fold:last-child{padding-bottom:0}"
    "details.fold>summary{cursor:pointer;font-weight:600}details.fold[open]>summary{margin-bottom:.5rem}"
    "a.gear{display:inline-flex;color:var(--muted)}a.gear:hover{color:var(--fg)}a.gear .icon{width:1.25rem;height:1.25rem}"
    ".toast{position:fixed;left:50%;bottom:1.2rem;transform:translate(-50%,1rem);opacity:0;pointer-events:none;"
    "background:var(--fg);color:var(--bg);padding:.5rem .9rem;border-radius:.5rem;font-size:.9rem;z-index:10;"
    "max-width:90vw;transition:opacity .2s,transform .2s}.toast.on{opacity:1;transform:translate(-50%,0)}"
    ".toast.err{background:var(--err);color:#fff}"
    ".steps{position:fixed;left:50%;bottom:1.2rem;transform:translateX(-50%);background:var(--fg);color:var(--bg);"
    "padding:.5rem .9rem;border-radius:.5rem;font-size:.9rem;z-index:10;max-width:90vw;min-width:14rem}"
    ".steps progress{display:block;width:100%;margin-top:.35rem}"
    ".copyable{display:inline-flex;align-items:center;gap:.25rem;max-width:100%;vertical-align:bottom}"
    ".copyable>code,.copyable>a{overflow-wrap:anywhere}div.copyable{display:flex;align-items:flex-start}"
    "div.copyable>pre,div.copyable>textarea{flex:1;min-width:0;margin:0}"
    "button.copy{background:none;border:0;padding:.2rem;color:var(--muted);line-height:0;flex:none;cursor:pointer}"
    "button.copy:hover,button.copy.done{color:var(--fg)}button.copy .icon{width:1rem;height:1rem}"
    ".outbox{position:fixed;right:1rem;bottom:1rem;padding:.3rem .7rem;border-radius:1rem;font-size:.85rem;"
    "background:var(--card,#eee);border:1px solid var(--line,#ccc);opacity:.9}.waiting{opacity:.5}"
    "dialog.confirm{border:1px solid var(--line);border-radius:.6rem;background:var(--bg);color:var(--fg);"
    "padding:1rem 1.2rem;max-width:min(24rem,90vw)}dialog.confirm::backdrop{background:rgb(0 0 0/.4)}"
    "dialog.confirm p{margin:0 0 1rem}dialog.confirm .acts{display:flex;justify-content:flex-end;gap:.8rem}"
    "button.danger{background:var(--err);border-color:var(--err);color:#fff}"
    "button.quiet.danger{background:none;border-color:transparent;color:var(--err)}"
    "form.search{display:flex;gap:.5rem;margin:1rem 0}form.search input{flex:1}"
    "section.note{margin:0 0 1rem}section.note>p{margin:.2rem 0 .4rem}"
    ".new-posts{position:fixed;top:.8rem;left:50%;transform:translateX(-50%);z-index:10;border-radius:1rem;"
    "box-shadow:0 2px 10px rgba(0,0,0,.25)}"
    "form.busy button{opacity:.6;pointer-events:none}.msg.pending{opacity:.6}"
    ".msg.flash-in{animation:flash-in 1.6s}@keyframes flash-in{from{box-shadow:0 0 0 3px var(--accent)}"
    "to{box-shadow:0 0 0 0 transparent}}"
    "body.chat-app{height:100vh;height:100dvh;display:flex;flex-direction:column;overflow:hidden}"
    "body.chat-app.fit{position:fixed;left:0;right:0;top:var(--app-top);height:var(--app-h)}"
    "body.chat-app.squeezed>header.site{display:none}"
    "body.chat-app>main{flex:1;min-height:0;display:flex;flex-direction:column;width:100%;box-sizing:border-box}"
    "body.chat-app>header.site{width:100%;box-sizing:border-box;flex:0 0 auto}"
    "body.chat-app .chat-split{flex:1;min-height:0;grid-template-rows:minmax(0,1fr);padding-bottom:.6rem}"
    "body.chat-app .chat-aside{overflow-y:auto;min-height:0}"
    "body.chat-app .chat-main{display:flex;flex-direction:column;min-height:0}"
    "body.chat-app .chat-main .thread{flex:1;min-height:0;overflow-y:auto;padding:0 .3rem .5rem 0}"
    ".chat-compose textarea{resize:none;max-height:220px}"
    "form.chat-compose{display:flex;gap:.5rem;align-items:flex-end}form.chat-compose textarea{flex:1;margin:0}"
    "form.chat-compose button{margin:0}"
    "textarea[hidden]{display:none}.compose-bar [data-preview]{margin-left:auto}.draft-preview{min-height:3rem;padding:.3rem .6rem;margin:0 0 .5rem;border:1px dashed var(--line);"
    "border-radius:.5rem;flex:1;overflow-wrap:anywhere}.draft-preview:empty::before{content:'…';color:var(--muted)}"
    "form.chat-compose .draft-preview{margin:0;cursor:text}"
    # (a phone: the box gets Preview's room; held, Send previews -- app.js, which says so at first)
    "@media(max-width:40rem){form.chat-compose [data-preview]{display:none}"
    "html body.chat-app>main.wide{padding-left:.6rem;padding-right:.6rem}form.chat-compose{gap:.35rem}"
    "form.chat-compose label.add-pics{min-width:2.25rem;padding:0}form.chat-compose button{padding-left:.8rem;"
    "padding-right:.8rem}}"
    "button[data-hold]{-webkit-touch-callout:none;user-select:none;-webkit-user-select:none}"
    "form.chat-compose{position:relative}.hold-hint{position:absolute;right:0;bottom:calc(100% + .35rem);"
    "font-size:.8rem;padding:.25rem .55rem;border-radius:.4rem;background:var(--card);border:1px solid var(--line);"
    "color:var(--muted);pointer-events:none;white-space:nowrap}"
    "body.chat-app>main.wide{max-width:none;padding-left:1.5rem;padding-right:1.5rem}"  # (a chat: the whole column)
    "body.chat-app .msg{max-width:min(80%,44rem)}"
    "@media(min-width:56rem){body.app.chat-app{display:grid;grid-template-rows:minmax(0,1fr)}"
    "body.app.chat-app>main{height:100%}}"
    ".update-bar{position:fixed;bottom:.75rem;left:50%;transform:translateX(-50%);display:flex;gap:.6rem;"
    "align-items:center;background:var(--card);border:1px solid var(--line);border-radius:.5rem;"
    "padding:.35rem .5rem .35rem .8rem;z-index:10;font-size:.9rem}"  # (the static app: app.js siteUpdate)
    # this device's display (display.js: classes on <html>, chosen in Settings → App)
    "html.dw-narrow main{max-width:34rem}html.dw-wide main{max-width:58rem}html.dw-full main{max-width:none}"
    "html.ds-small{font-size:15px}html.ds-large{font-size:18px}html.ds-larger{font-size:20px}"
    "html.ds-small body,html.ds-large body,html.ds-larger body{font-size:1rem}"
    "html.dt-dark{color-scheme:dark;--fg:#e6e9ec;--muted:#98a2ad;--line:#2b3238;--bg:#14181c;--accent:#6aa5ff;--card:#1b2026;--chip:#222a31;--chip-mine:#1f3557;--err:#ff8a80;--ok:#7bd88f}"
    "html.dt-light{color-scheme:light;--fg:#1d2329;--muted:#66717c;--line:#e3e7eb;--bg:#fff;--accent:#2a6fdb;--card:#f7f9fa;--chip:#eef2f6;--chip-mine:#dce8fb;--err:#b42318;--ok:#256c37}"
)

def display_form() -> str:
    """This device's display (display.js keeps it; app.js fills and saves the form)."""
    def sel(name, label, opts):
        return (f"<label>{label} <select name={name}>"
                + "".join(f"<option value={v}>{t}</option>" for v, t in opts) + "</select></label>")
    return ("<h2>Display</h2><form data-display class=look-settings><div class=look-fields>"
            + sel("width", "Column", (("normal", "Usual"), ("narrow", "Narrow"), ("wide", "Wide"),
                                      ("full", "Full width")))
            + sel("text", "Text", (("normal", "Usual"), ("small", "Smaller"), ("large", "Larger"),
                                   ("larger", "Largest")))
            + sel("theme", "Theme", (("system", "As the system"), ("light", "Light"), ("dark", "Dark")))
            + "</div></form>")


STATIC = {  # (public: needs no session)
    "/app/style.css": lambda: ("text/css; charset=utf-8", STYLE),
    "/app/emoji.js": lambda: ("text/javascript; charset=utf-8", SCRIPT),
    "/app/emoji.json": lambda: ("application/json", _emoji_json()),
    "/app/app.js": lambda: ("text/javascript; charset=utf-8", _asset("app.js")),
    "/app/kdf.js": lambda: ("text/javascript; charset=utf-8", _asset("kdf.js")),
    "/app/display.js": lambda: ("text/javascript; charset=utf-8", _asset("display.js")),
    "/app/passkey.js": lambda: ("text/javascript; charset=utf-8", _asset("passkey.js")),
    **{p: (lambda a=a: ("application/manifest+json", pwa.manifest(a))) for p, a in pwa.MANIFESTS.items()},
    "/app/offline": lambda: ("text/html; charset=utf-8", pwa.offline(_v("/app/style.css"))),
    **{p: (lambda a=a, n=n: ("image/png", pwa.icon(n, a))) for p, (a, n) in pwa.ICONS.items()},
}
SCRIPT = _asset("emoji.js")


def _element(html: str, eid: str) -> str | None:
    """The element with id `eid` in a page's markup (as this server writes it), whole."""
    q = re.escape(eid)
    m = re.search(rf"""<([a-z][a-z0-9]*)\b[^>]*\sid=(?:"{q}"|'{q}'|{q}[\s>])""", html)
    if m is None:
        return None
    tag, depth = m.group(1), 0
    for t in re.finditer(rf"<(/?){tag}\b[^>]*>", html[m.start():]):
        depth += -1 if t.group(1) else 1
        if depth == 0:
            return html[m.start():m.start() + t.end()]
    return None


def _v(path: str) -> str:
    """A static file's URL with its content's hash: a changed file is fetched anew, not taken from a cache."""
    return f"{path}?v={hashlib.sha256(STATIC[path]()[1]).hexdigest()[:10]}"
MOD_CSS = (  # (web_admin's: a report, a decision, a notice; their forms in a row that wraps)
    ".mod-item{padding:.8rem 0;border-bottom:1px solid var(--line)}.mod-item p{margin:.2rem 0}"
    "pre.key{white-space:pre-wrap;word-break:break-word;padding:.8rem;border:1px solid var(--line);"
    "border-radius:.5rem;font-size:1.05rem}"
    ".mod-item form{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin:.4rem 0 0}"
    ".mod-item form input:not([type=checkbox]),.mod-item form textarea{flex:1 1 14rem;min-width:0}"
    ".mod-item form label.check{display:flex;gap:.3rem;align-items:center}"
    ".meta.withheld{color:var(--err)}"
)

SERVER_TEXT_CSS = (  # (the operator's words: server_text)
    ".server-text{margin:.6rem 0}.welcome .server-text{margin:0 0 1.2rem}.server-text.banner{background:var(--card);"
    "border-radius:.5rem;padding:.1rem .8rem}.server-page{max-width:44rem}"
    "footer.server{margin:2.5rem auto 1rem;padding:0 1rem;font-size:.85rem;"
    "color:var(--muted);text-align:center}footer.server nav{display:flex;flex-wrap:wrap;justify-content:center;"
    "gap:.3rem .6rem}footer.server a{color:var(--muted)}"
)

PEOPLE_PAGE = 30  # (people on a page of People)


def people_box(q: str) -> str:
    """People's search box."""
    return (f"<form method=get action=/app/people class=search role=search><input type=search name=q "
            f"value='{_e(q)}' maxlength=100 placeholder='Search people' aria-label='Search people'>"
            f"<button>Search</button></form>")


def people_list(cards: list[str], q: str, after: str, more: str | None) -> str:
    """A page of People's cards, and the links to the first and the next."""
    start = "/app/people" + (f"?q={urllib.parse.quote(q)}" if q else "")
    nxt = f"{start}{'&' if q else '?'}after={urllib.parse.quote(more)}" if more else ""
    pager = ("<nav class=pager>" + (f"<span><a href='{_e(start)}'>← first</a></span>" if after else "<span></span>")
             + (f"<span><a href='{_e(nxt)}'>more →</a></span>" if nxt else "<span></span>") + "</nav>"
             if after or nxt else "")
    return (f"<ul class=people>{''.join(cards)}</ul>{pager}" if cards
            else f"<p class=muted>{'No one by that name.' if q else 'No one here yet.'}</p>")

PEOPLE_CSS = (  # (People: a card each)
    "ul.people{list-style:none;margin:0;padding:0;display:grid;gap:.6rem;"
    "grid-template-columns:repeat(auto-fill,minmax(17rem,1fr))}"
    ".person-card{display:flex;gap:.8rem;align-items:flex-start;background:var(--card);border-radius:.8rem;"
    "padding:.8rem}.person-card .pic{flex:none}.person-card .pic .avatar,.person-card .pic svg{border-radius:50%}"
    ".person-card .about{min-width:0;flex:1}.person-card p{margin:0 0 .3rem;overflow-wrap:anywhere}"
    ".person-card .names a{text-decoration:none}.person-card .bio{font-size:.9rem;white-space:pre-line}"
    ".person-card .acts{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin-top:.4rem}"
)

MENTION_CSS = (  # (app.js's: who an @handle being typed may mean)
    ".mention-list{position:absolute;z-index:50;margin:0;padding:.25rem;list-style:none;max-height:15rem;"
    "overflow-y:auto;background:var(--bg);border:1px solid var(--line);border-radius:.6rem;"
    "box-shadow:0 .4rem 1.2rem rgba(0,0,0,.25)}"
    ".mention-list li{padding:.5rem .6rem;border-radius:.4rem;cursor:pointer;white-space:nowrap;overflow:hidden;"
    "text-overflow:ellipsis}.mention-list li span{color:var(--muted)}"
    ".mention-list li[aria-selected=true]{background:var(--card)}"
)

WELCOME_CSS = (  # (sign in, sign up)
    ".welcome{max-width:44rem;margin:2.5rem auto 1rem}.welcome h1{font-size:1.8rem;margin:0 0 1.4rem;"
    "overflow-wrap:anywhere}.welcome .card{background:var(--card);border-radius:.8rem;padding:.4rem 1.2rem 1.2rem}"
    ".welcome .card h2{margin-top:.8rem}.welcome .card button{width:100%;margin-top:.6rem}"
    ".welcome .moving{margin-top:1.5rem}.welcome .moving summary{cursor:pointer;color:var(--muted)}"
    ".welcome .two{align-items:start}.welcome .moving form{max-width:21rem}"
)

VIEWS_CSS = (  # (webpage.view_head: a part's views and its tools; someone's sections, alike)
    ".view-head{display:flex;align-items:center;flex-wrap:wrap;gap:.4rem;margin:.4rem 0 .8rem;"
    "padding-bottom:.45rem;border-bottom:1px solid var(--line)}"
    "nav.views{display:flex;flex-wrap:wrap;gap:.25rem;font-size:.95rem}"
    "nav.views a{padding:.3rem .75rem;border-radius:1rem;color:var(--muted);text-decoration:none;white-space:nowrap}"
    "nav.views a:hover{background:var(--chip);color:var(--fg)}"
    "nav.views a.on{background:var(--chip-mine);color:var(--fg);font-weight:600}"
    "nav.person-tabs{margin:.3rem 0 .7rem}"
    # (its tools: a row of their own, under the tabs, so every view's sit alike, search first and widest)
    ".view-tools{width:100%;display:flex;align-items:center;justify-content:flex-end;gap:.5rem}"
    ".view-tools details.order{margin:0}"
    "form.view-search{margin:0;flex:1}form.view-search input{margin:0;width:100%;padding:.3rem .8rem;"
    "border-radius:1rem;font-size:.9rem}"
    ".view-tools a.button{padding:.3rem .8rem;border-radius:.4rem;background:var(--accent);color:#fff;"
    "font-size:.9rem;text-decoration:none;white-space:nowrap}.view-tools a.button:hover{opacity:.9}"
    "nav.step{display:flex;justify-content:space-between;margin:.2rem 0 .4rem}"
)

STYLE = (render.CSS + render.APP_CSS + "main h2{font-size:1.05rem;margin:1.2rem 0 .4rem}"
         "main>h2:first-child{margin-top:.8rem}" + VIEWS_CSS + render.PICKER_CSS + CHAT_CSS + GALLERY_CSS + NAV_CSS + RAIL_CSS + LIVE_CSS + MOD_CSS + WELCOME_CSS + MENTION_CSS + PEOPLE_CSS + SERVER_TEXT_CSS
         + web_look.CSS + web_metrics.CSS).encode()
