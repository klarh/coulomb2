"""Coulomb microblog app (Toga UI): Android, iOS, desktop and web from one
codebase via Briefcase. All logic lives in `controller.Client`; this module
lays out screens and calls the client by method name, never on the UI
thread: natively on one worker thread (SQLite connections belong to the
thread that opened them), in a browser in a Web Worker (`webclient`).

Screens: setup (create or join an identity), unlock (a browser), the
recovery key, waiting for a grant, and the app itself: a header (who you
are, whether your posts are published) over five views -- Home (write,
timeline), People (follow, share yourself), Devices (grant, admin cert),
Publish (destinations) and You (identities on this device). The look is in
`theme`.

Local first: posting only commits on this device. A background flusher
publishes to the identity's destinations, retrying with backoff while
they're unreachable, and at once when the browser says it's back online."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import toga
from toga.style import Pack

from microblog import render

from . import choices, theme
from .choices import DEVICE_TRUST, DEVICE_TRUST_DEFAULT
from .theme import (
    M,
    Text,
    avatar,
    button,
    card,
    col,
    field,
    h2,
    hint,
    muted,
    pill,
    row,
    spacer,
    title,
)

AGGREGATE_CHOICES = (("", "Off"), ("index", "Index my posts"), ("serve", "Index and serve copies"))  # (profile.py)

WEB = sys.platform == "emscripten"
FAILED = object()  # run()'s result when the call raised (the message is in the status line)
REACTIONS = render.REACTIONS
BACKOFF = (5, 300)  # seconds: first retry, longest wait
POLL = (20, 120, 600)
LIVE = (4, 30)  # seconds between light chat checks (`receive`): a chat (or the list) open, otherwise
LOCK, GLOBE = "🔒", "🌐"  # end-to-end encrypted; anyone can read it
CHAT_PAGE = 50  # messages a chat shows at first, and each time "Earlier messages" adds
SHOWN_MAX = 2000  # messages a chat holds when scrolled back that far
RUN_MS = 5 * 60_000  # a sender's messages closer together than this show their name once  # seconds between background syncs: a conversation open, otherwise, longest after failures

VIEWS = (("home", "Home"), ("site", "Site"), ("people", "People"), ("messages", "Chat"), ("devices", "Devices"),
         ("publish", "Publish"), ("you", "You"))
ACCOUNT = ("devices", "publish", "you")  # (with circles, these are the account's own, behind ⚙)
# how much a new device is trusted: (admin: adds and removes devices, box: reads messages and circles)
SPACE = (("circle-feed", "Feed"), ("circle-chat", "Chat"), ("circle-members", "Members"))

# destination forms: (field, label, input: text | secret | switch | folder, hint) per kind, in the order shown
FORMS = {
    "GitHub": ("github", [("repo", "Repository", "text", "owner/name, e.g. you/site"),
                          ("branch", "Branch", "text", "the branch GitHub Pages serves, e.g. gh-pages"),
                          ("token", "Token", "secret", "fine-grained, this repository only, contents: read and write"),
                          ("api", "API URL", "text", "GitHub Enterprise only")]),
    "S3": ("s3", [("endpoint", "Endpoint URL", "text", None), ("bucket", "Bucket", "text", None),
                  ("region", "Region", "text", "e.g. us-east-1, or auto for R2"), ("prefix", "Prefix", "text", "optional"),
                  ("access_key", "Access key", "text", None), ("secret_key", "Secret key", "secret", None)]),
    "Folder on this device": ("folder", []),  # see folder_field: a path natively, a picker in a browser
}


CREATE, JOIN, RECOVER = ("Create a new identity", "Join my identity from another device",
                         "Recover with my recovery key")
FOLDER = "Folder on this device"
LATER = "Later"
INVITE = "An invite to a Coulomb host"


def ago(ms: int) -> str:
    s = max(0, int(time.time() - ms / 1000))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return "now" if s < 10 else f"{s}s"


def when(ms: int) -> str:
    a = ago(ms)
    return "just now" if a == "now" else a + " ago"


def pill_for(st: dict) -> tuple[str, str]:
    """(short text, kind) for the header's publish pill."""
    rows = st.get("destinations") or []
    if st.get("summary", "").startswith("Waiting for a grant"):
        return "Waiting", "warn"
    if not rows:
        return "Only on this device", "warn"
    if st["published"]:
        return "Published", "ok"
    stuck = [r for r in rows if r["required"] and r["pending"] and r["error_kind"]]
    if stuck:
        k = stuck[0]["error_kind"]
        return {"offline": ("Offline · will retry", "warn"), "conflict": ("Retrying", "warn"),
                "waiting": ("Waiting for home", "warn"), "auth": ("Token refused", "err"),
                "occupied": ("Folder in use", "err"), "permission": ("Allow folder access", "warn"),
                "revoked": ("Device revoked", "err"),
                "missing": ("Not found", "err")}.get(k, ("Publish failed", "err"))
    return "Publishing…", "warn"


def _at(ms: int) -> str:
    """When, in the list of chats: the time today, else the day."""
    t = time.localtime(ms / 1000)
    return time.strftime("%H:%M" if t[:3] == time.localtime()[:3] else "%Y-%m-%d", t)


def _date(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ms / 1000))


def _day(ms: int) -> str:
    t = time.localtime(ms / 1000)
    if t[:3] == time.localtime()[:3]:
        return "Today"
    if t[:3] == time.localtime(time.time() - 86400)[:3]:
        return "Yesterday"
    return time.strftime("%Y-%m-%d", t)


def short_id(identity: str) -> str:
    return identity[:14] + "…" if len(identity) > 16 else identity


def device_label() -> str:
    """What a joining device calls itself on the granting device."""
    if WEB:
        return "browser"
    if sys.platform in ("android", "ios") or getattr(toga.platform, "current_platform", "") in ("android", "iOS"):
        return "phone"
    import socket

    return (socket.gethostname().split(".")[0] or "computer")[:40]


def readonly(value: str, multiline: bool = False):
    w = theme.text_area(3, value=value, readonly=True) if multiline else toga.TextInput(value=value, readonly=True)
    if WEB and not multiline:
        w._impl.native.setAttribute("readonly", "")
    return w


class CoulombApp(toga.App):
    def startup(self):
        theme.install()
        self.status = Text("", "c-status", style=Pack(margin_top=M))
        self.main_window = toga.MainWindow(title=self.formal_name)
        # one root box whose children are swapped per screen (toga-web appends
        # rather than replaces when window content is reassigned)
        self.root = col(margin=0 if WEB else 12)  # the web gutter is in the stylesheet
        theme.add_class(self.root, "c-root")
        self.scroller = toga.ScrollContainer(content=self.root, horizontal=False)
        self.main_window.content = self.scroller
        self.root.add(muted("Loading…"))
        self.pid: str | None = None
        self.spaces: list[dict] = []  # (circles shown as spaces: [{"id", "name", "unread"}])
        self.space: str | None = None  # (the circle whose space is open; None: public)
        self.ov: dict = {}
        self.screen = ""
        self.last_status: dict | None = None
        self.sync_pill = pill()
        self.sync_detail = muted("")
        self.route: list = ["home"]  # the site view shown (see App.view)
        self.history: list = []  # routes to go back to
        self.blobs: dict[str, bytes] = {}  # images already fetched from the client
        self.pending_quote: dict | None = None
        self.compose_ctx: dict = {"reply_to": None, "quote": None, "images": []}
        self.kick = asyncio.Event()  # wakes the flusher
        self.backoff = BACKOFF[0]
        self._flusher_task = None
        self._syncer_task = None
        self._waker_task = None
        self.check_emoji = False  # device checks as emoji instead of words (this session)
        self.push_on = False  # a push service is waking this device (polling slows down)
        self.msg_view = None  # which chat screen is open: "list", "chat", "info", "new"
        self._live_task = None
        self.unread = 0  # chats with something new for me (the count on Chat)
        self.editing: set[str] = set()  # posts with their Edit box open (a background refresh waits)
        self.page_stale = False  # something new arrived while you were writing: shown after
        self.nav_chat = None  # (its button)
        self.menu_open = None  # a message's actions, while they're open (live updates wait)
        self.live_stale = False  # something arrived while they were
        self.chat_sig = self.list_sig = None  # what the open chat / the list shows (redrawn only on change)
        if WEB:
            self.client = None
            self._listen_online()
        else:
            from .controller import Client

            self.thread = ThreadPoolExecutor(1, thread_name_prefix="coulomb")
            self.ctl = Client(os.environ.get("COULOMB_APP_DIR") or str(self.paths.data))
        asyncio.ensure_future(self.show_current())
        if not WEB:  # (messages lock once the app has been away a while, C.K.4)
            self.main_window.on_hide = lambda w, **kw: asyncio.ensure_future(self.call("app_hidden"))
            self.main_window.on_show = lambda w, **kw: asyncio.ensure_future(self._shown())
        self.main_window.show()

    # --- plumbing -----------------------------------------------------------------------

    async def call(self, method: str, *args):
        """Run a client method off the UI thread and return its result."""
        if WEB:
            if self.client is None:
                from .webclient import WorkerClient

                self.client = await WorkerClient.start()
            return await self.client.call(method, *args)
        return await asyncio.get_running_loop().run_in_executor(self.thread, getattr(self.ctl, method), *args)

    def set_status(self, text: str, kind: str = "info"):
        self.status.text = text
        theme.set_class(self.status, kind if text else "")
        self.status.style.color = theme.ACCENTS.get(kind, theme.MUTED)

    async def run(self, label: str, method: str, *args):
        """call(), with progress and errors in the status line. Returns the
        result, or FAILED. Background loads ("Loading") show only errors, so
        they never hide a message the user should read."""
        quiet = label == "Loading"
        if not quiet:
            self.set_status(label + "…")
        try:
            result = await self.call(method, *args)
        except Exception as e:  # noqa: BLE001 -- shown to the user, not raised into the toolkit
            self.set_status(f"{label} failed: {e}", "err")
            return FAILED
        if not quiet:
            self.set_status("")
        return result

    async def act(self, label: str, method: str, *args):
        """run() for a change: once it's made, published soon. Returns the
        result, or FAILED."""
        result = await self.run(label, method, *args)
        if result is not FAILED:
            self.publish_soon(reset=True)
        return result

    @staticmethod
    def confirm(box, label: str, really, cancel, *say):
        """A danger button's second step, in `box`: what to know (`say`),
        then `label` (doing it) and Cancel."""
        box.clear()
        box.add(*say, button(label, really, "danger"), button("Cancel", cancel, "quiet"))

    def show(self, content, screen: str = ""):
        self.screen = screen
        self.root.clear()
        self.root.add(content, self.status)

    async def show_current(self):
        ov = await self.run("Starting", "overview")
        if ov is FAILED:
            return
        self.ov = ov
        if ov["state"] == "locked":
            return self.show_locked()
        if ov["state"] == "new":
            return self.show_setup()
        self.pid = self.pid if any(i["id"] == self.pid for i in ov["identities"]) else ov["active"]
        await self._ensure_flusher()
        self.go_identity()

    def identity(self) -> dict:
        return next(i for i in self.ov["identities"] if i["id"] == self.pid)

    def go_identity(self):
        if self.identity()["state"] == "waiting":
            self.show_waiting(None)
        else:
            self.go("home")

    async def reload_overview(self):
        self.ov = await self.call("overview")

    # --- background publishing ----------------------------------------------------------

    def _listen_online(self):
        """The browser tells us when the network is back: flush then."""
        try:
            import js  # type: ignore[import-not-found]
            from pyodide.ffi import create_proxy  # type: ignore[import-not-found]
        except ImportError:
            return
        self._online_proxy = create_proxy(lambda _e: self.publish_soon(reset=True))
        js.window.addEventListener("online", self._online_proxy)

    def publish_soon(self, reset: bool = False):
        if reset:
            self.backoff = BACKOFF[0]
        self.kick.set()

    async def _ensure_flusher(self):
        if self._flusher_task is None:
            self._flusher_task = asyncio.ensure_future(self._flusher())
        if self._syncer_task is None:
            self._syncer_task = asyncio.ensure_future(self._syncer())
        if self._live_task is None:
            self._live_task = asyncio.ensure_future(self._live())
        if self._waker_task is None and not WEB:  # (the browser polls: no blocking waits in its worker)
            self._waker_task = asyncio.ensure_future(self._waker())
        self.publish_soon(reset=True)

    # Fetching what's new needs no live service: the app polls the sites it
    # reads (static hosting alone, design C.L), more often while a
    # conversation is open. A wake-up service, where one is set up, only
    # makes this sooner.

    def poll_delay(self, fails: int) -> int:
        if fails:
            return min(POLL[2], POLL[1] * 2 ** (fails - 1))
        if self.push_on:
            return POLL[1]
        return POLL[0] if self.screen == "messages" and self.msg_view == "chat" else POLL[1]

    async def _live(self):
        """Chat, live: a light check (`receive`: messages and room logs, no
        followed sites) every few seconds while a chat or the list is open,
        less often elsewhere (for the count on Chat)."""
        fails, n = 0, 0
        while True:
            open_ = self.screen == "messages" and self.msg_view in ("chat", "list")
            await asyncio.sleep(min(POLL[2], LIVE[1] * 2 ** fails) if fails else LIVE[0] if open_ else LIVE[1])
            if self.pid is not None:
                n += 1
                ok = await self.live_once(everyone=not open_ or n % (LIVE[1] // LIVE[0]) == 0)
                fails = 0 if ok else fails + 1

    async def live_once(self, everyone: bool = True) -> bool:
        """One check (`everyone`: the sites of everyone followed, else of the
        people I'm talking with); redraws the open chat (or the list) if
        something arrived. Returns whether the check worked."""
        pid, screen, view = self.pid, self.screen, self.msg_view
        try:
            got = await self.call("receive", pid, everyone)
        except Exception:  # noqa: BLE001 -- offline: the loop backs off
            return False
        self._set_unread(got["unread"])
        if got["changed"]:
            self.publish_soon()  # (receiving can write: this device's keys, group upkeep)
            if (pid, screen, view) == (self.pid, self.screen, self.msg_view) and screen == "messages":
                await self.refresh_chat()
        return True

    async def refresh_chat(self):
        """The open chat or list, again (later, if a message's actions are open)."""
        if self.menu_open is not None:
            self.live_stale = True
            return
        self.live_stale = False
        if self.msg_view == "chat":
            await self._chat_loaded()
        elif self.msg_view == "list":
            await self._chats_loaded()

    def _near_end(self) -> bool:
        try:
            return self.scroller.max_vertical_position - self.scroller.vertical_position < 160
        except Exception:  # noqa: BLE001 -- (a backend without positions)
            return True

    async def _to_end(self):
        await asyncio.sleep(0.05)  # (after the layout)
        try:
            self.scroller.vertical_position = self.scroller.max_vertical_position
        except Exception:  # noqa: BLE001, S110 -- (a backend without positions)
            pass

    async def _waker(self):
        """With a push service set, wait for wake-ups (a long poll, on its own
        thread so the app's calls don't queue behind it) and sync at each."""
        from concurrent.futures import ThreadPoolExecutor

        pool, fails = ThreadPoolExecutor(1, thread_name_prefix="coulomb-wake"), 0
        while True:
            info = None if self.pid is None else await self.run("Loading", "push_info", self.pid)
            if not info or info is FAILED:
                self.push_on = False
                await asyncio.sleep(POLL[1])
                continue
            woke = await asyncio.get_running_loop().run_in_executor(pool, self.wait_once, info)
            if woke is None:
                self.push_on = False
                fails += 1
                await asyncio.sleep(min(POLL[2], 5 * 2 ** fails))
                continue
            self.push_on, fails = True, 0
            if woke:
                await self.background_sync()

    def wait_once(self, info: dict) -> bool | None:
        """One long poll of this device's mailbox: True (woken), False (timed
        out), None (the push service is out of reach)."""
        from coulomb.services import HttpNet, call

        net = getattr(self.ctl, "service_net", None) or HttpNet(timeout=40)
        try:
            return bool(call(net, info, "wait", {"id": info["mailbox"], "timeout": 25_000}))
        except Exception:  # noqa: BLE001 -- out of reach: fall back to polling for a while
            return None

    async def _syncer(self):
        fails = 0
        while True:
            await asyncio.sleep(self.poll_delay(fails))
            if self.pid is None:
                continue
            fails = 0 if await self.background_sync() else fails + 1

    async def background_sync(self) -> bool:
        """Fetch what's new (quietly: no status line), then refresh what's on
        screen. Returns whether the sync worked."""
        pid, screen = self.pid, self.screen
        try:
            n = await self.call("sync", pid)
        except Exception:  # noqa: BLE001 -- offline, or a site out of reach: try again later
            return False
        self.publish_soon()  # (a sync may write: this device's message keys, group upkeep)
        with contextlib.suppress(Exception):  # (best effort: the next sync tries again)
            await self._refresh_spaces()  # (joined or left a circle; something new in one)
        if pid != self.pid or screen != self.screen:
            return True  # the user moved on meanwhile
        if screen == "messages":
            if self.msg_view == "chat":
                await self._chat_loaded()
            elif self.msg_view == "list":
                await self._chats_loaded()
        elif (n or self.page_stale) and screen in ("home", "site", "page"):
            if self._typing():
                self.page_stale = True
            else:
                await self.refresh_page()
        return True

    def _typing(self) -> bool:
        """Something's being written on the page (a post, a reply, an edit)."""
        compose = getattr(self, "compose", None)
        return bool(self.editing) or bool(compose is not None and compose.value.strip())

    async def _flusher(self):
        delay = None
        while True:
            try:
                await asyncio.wait_for(self.kick.wait(), delay)
            except TimeoutError:
                pass
            self.kick.clear()
            if await self.flush_now():
                delay, self.backoff = self.backoff, min(BACKOFF[1], self.backoff * 2)
            else:
                delay, self.backoff = None, BACKOFF[0]

    async def flush_now(self) -> bool:
        """Publish every identity's pending changes; show the current one's
        outcome. Returns whether something is worth retrying."""
        try:
            out = await self.call("flush")
        except Exception as e:  # noqa: BLE001 -- the flusher must keep running
            theme.set_pill(self.sync_pill, "Publish failed", "err")
            self.sync_detail.text = str(e)
            return True
        if self.pid in out:
            self.show_sync(out[self.pid])
            if self.screen == "publish":
                asyncio.ensure_future(self.refresh_destinations())
        return any(st["retry"] for st in out.values())

    def show_sync(self, st: dict):
        self.last_status = st
        theme.set_pill(self.sync_pill, *pill_for(st))
        self.sync_detail.text = "" if st["published"] else st["summary"]

    # --- the shell ----------------------------------------------------------------------

    def header(self):
        me = self.identity()
        self.sync_pill = pill()
        if self.last_status:
            theme.set_pill(self.sync_pill, *pill_for(self.last_status))
        self.rail_box = row(margin_bottom=8)
        theme.add_class(self.rail_box, "c-rail")
        self._fill_rail()
        space = self._space()
        if space is not None:  # (in a circle: its name, not the account's)
            who = col(Text(f"🔒 {space['name']}", style=Pack(font_weight="bold", font_size=15)), flex=1)
            return col(self.rail_box, row(who, self.sync_pill, margin_bottom=12, align_items="center"))
        who = col(Text(me["name"] or "Unnamed", style=Pack(font_weight="bold", font_size=15)),
                  muted(short_id(me["identity"])), flex=1)
        return col(self.rail_box, row(avatar(me["name"]), who, self.sync_pill, margin_bottom=12, align_items="center"))

    # --- spaces: public, and each circle (C.C) ------------------------------------------------

    def _space(self) -> dict | None:
        return next((x for x in self.spaces if x["id"] == self.space), None) if self.space else None

    def _fill_rail(self):
        """🌐 and a square per circle; ＋ (circles) and ⚙ (the account's own) at the end. Only with circles."""
        box = getattr(self, "rail_box", None)
        if box is None:
            return
        box.clear()
        if not self.spaces:
            return
        def square(label, on, act, cls):
            b = button(label, act, "primary" if on else "quiet", margin_right=4)
            theme.add_class(b, "c-space", *cls)
            return b
        box.add(square("🌐", self.space is None and self.screen not in ACCOUNT, lambda w: self.to_space(None), ["pub"]))
        for x in self.spaces:
            label = theme.initials(x["name"]) + (f" {x['unread']}" if x["unread"] else "")
            box.add(square(label, x["id"] == self.space, lambda w, x=x: self.to_space(x["id"]),
                           [f"c{int(x['id'][:2], 16) % 8}"]))
        box.add(spacer())
        box.add(square("＋", False, lambda w: self.to_circles(), ["add"]))
        box.add(square("⚙", self.screen in ACCOUNT, lambda w: self.go("you"), ["gear"]))

    async def _refresh_spaces(self):
        got = await self.call("spaces", self.pid) if self.pid else []
        got = got or []
        if got != self.spaces:
            self.spaces = got
            if self.space and not self._space():
                self.space = None
            self._fill_rail()

    def to_space(self, cid: str | None):
        if cid is None:
            return self.go("home")
        self.space = cid
        self.history = []
        self.open_route(["circle", cid], push=False)

    def to_circles(self):
        self.space = None
        self.open_route(["circles"])

    def nav(self, current: str):
        if self.space is not None:  # (a circle's own: its feed, chat and members)
            cid = self.space
            acts = {"circle-feed": lambda w: self.to_space(cid),
                    "circle-chat": lambda w: self.open_group("circle-" + cid),
                    "circle-members": lambda w: self.open_route(["circle-members", cid], push=False)}
            if current == "messages":
                current = "circle-chat"
            unread = (self._space() or {}).get("unread")
            buttons = [button(f"{label} {unread}" if v == "circle-chat" and unread else label, acts[v],
                              "primary" if v == current else "quiet", flex=1, margin_right=2) for v, label in SPACE]
            self.nav_chat = None
            bar = row(*buttons, margin_bottom=12)
            theme.add_class(bar, "c-nav")
            return bar
        views = VIEWS
        if self.spaces:  # (the account's own views, behind ⚙; the public space's otherwise)
            views = [v for v in VIEWS if (v[0] in ACCOUNT) == (current in ACCOUNT)]
        buttons = {v: button(self._label(v, label), lambda w, v=v: self.go(v), "primary" if v == current else "quiet",
                             flex=1, margin_right=2) for v, label in views}
        self.nav_chat = buttons.get("messages")
        bar = row(*buttons.values(), margin_bottom=12)
        theme.add_class(bar, "c-nav")
        return bar

    def _label(self, view: str, label: str) -> str:
        return f"{label} {self.unread}" if view == "messages" and self.unread else label

    def _set_unread(self, n: int):
        self.unread = n
        if self.nav_chat is not None:
            self.nav_chat.text = self._label("messages", "Chat")

    def go(self, view: str):
        self.set_status("")
        self.space = None  # (the public space, or the account's own views)
        self.screen = view
        if view in ("home", "site"):
            self.history = []
        content = getattr(self, f"view_{view}")()
        self.show(col(self.header(), self.nav(view), content), view)

    # --- unlocking and setup ------------------------------------------------------------

    def show_locked(self):
        self.unlock_in = toga.PasswordInput(on_confirm=self.on_unlock)
        self.show(col(
            title("Welcome back"),
            muted("Your identities on this browser are locked.", margin_bottom=14),
            card(field("Passphrase", self.unlock_in, "The one you chose when you set up this browser."),
                 button("Unlock", self.on_unlock, "primary")),
        ), "locked")

    async def on_unlock(self, widget):
        if await self.run("Unlocking", "unlock", self.unlock_in.value) is not FAILED:
            await self.show_current()

    def show_setup(self):
        first = not self.ov.get("identities")
        self.mode = theme.selection([CREATE, JOIN, RECOVER], self._mode_changed)
        self.name_in = toga.TextInput(placeholder="Alice")
        self.ident_in = toga.TextInput(placeholder="c1i…")
        self.loc_in = toga.TextInput(placeholder="https://you.github.io/site/")
        self.dest_mode = theme.selection(["GitHub Pages", INVITE, FOLDER, LATER], self._dest_mode_changed)
        self.invite_in = toga.TextInput(placeholder="https://…/app/join/…", on_change=self._invite_changed)
        self.site_in = toga.TextInput(placeholder="alice")
        self.invite_box = col(
            field("Invite link", self.invite_in),
            field("Site name", self.site_in, "Empty: the one the invite suggests."))
        self.repo_in = toga.TextInput(placeholder="you/site")
        self.branch_in = toga.TextInput(value="gh-pages")
        self.token_in = toga.PasswordInput(placeholder="github_pat_…")
        self.api_in = toga.TextInput(placeholder="empty for github.com")
        self.pass_in = toga.PasswordInput(placeholder="at least 8 characters")
        self.name_box = field("Your name", self.name_in, "Shown on your site and to people who follow you.")
        self.code_in = theme.text_area(3, placeholder="coulomb-device:…")
        self.ident_box = col(
            field("Code from your other device", self.code_in,
                  "On a device that already posts: Devices → Add a device → Make a code. With a code, "
                  "you can skip everything below."),
            row(button("Scan the code", self.on_scan_code, "quiet"),
                None if WEB else button("Read a picture…", self.on_scan_picture, "quiet", margin_left=M),
                margin_bottom=M),
            field("Or, without a code: your identity", self.ident_in,
                  "On a device that already posts: You → copy the identity (c1i…). Then fill in your site "
                  "and where it's published."))
        self.rec_in = toga.PasswordInput(placeholder="64 hexadecimal characters")
        self.recover_box = col(
            field("Your identity", self.ident_in, "It's on your site: the coulomb-identity in any page's source, "
                                                  "or ask someone who follows you."),
            field("Recovery key", self.rec_in, "The key you wrote down when you created the identity. This "
                                               "device becomes the controller; your old devices are cut off "
                                               "after what they published."))
        self.who_box = col(self.name_box)
        self.github_box = col(
            field("Repository", self.repo_in, "owner/name of the repository your site is published from"),
            field("Branch", self.branch_in, "the branch GitHub Pages serves"),
            field("Token", self.token_in, "A fine-grained token for this repository only, with "
                                          "contents: read and write. Kept encrypted on this device."),
            field("API URL", self.api_in, "GitHub Enterprise only"),
        )
        self.dest_box = col(self.github_box)
        parts = [
            title("Welcome to Coulomb" if first else "Add an identity"),
            muted("Your posts live on your own website. This app writes them, renders the pages "
                  "and publishes them, from any of your devices.", margin_bottom=14),
            card(h2("You"), field("I want to", self.mode), self.who_box),
            card(h2("Your site"), field("Site address", self.loc_in,
                                        "Where people read your posts, e.g. https://you.github.io/site/. "
                                        "You can add more, or move, later under Publish.")),
            card(h2("Publishing"), field("Publish to", self.dest_mode), self.dest_box),
        ]
        if self.ov.get("needs_passphrase") and WEB:  # a browser has no keystore: one passphrase seals them all
            parts.append(card(h2("This browser"), field(
                "Passphrase", self.pass_in, "Asked on every visit. It encrypts your keys and tokens in this "
                                            "browser; it can't be recovered, but your recovery key can.")))
        parts.append(row(button("Continue", self.on_setup, "primary", flex=1),
                         None if first else button("Cancel", lambda w: self.go_identity(), margin_left=M)))
        self.show(col(*parts), "setup")

    def _camera(self):
        """Toga's camera, if this device has one we may use."""
        try:
            cam = self.camera
            return cam if cam.devices else None
        except Exception:  # noqa: BLE001 -- a backend without cameras
            return None

    def _code_read(self, text: str | None, where: str):
        if text:
            self.code_in.value = text.strip()
            self.set_status("Code read. Choose Continue.", "ok")
        else:
            self.set_status(f"No code found in {where}. Try again closer, or paste the text.", "err")

    async def on_scan_code(self, widget):
        from . import scan

        try:
            if WEB:
                text = await scan.browser_camera()
                if text is None:
                    return  # cancelled
                return self._code_read(text, "the picture")
            cam = self._camera()
            if cam is None:
                return await self.on_scan_picture(widget)
            if not cam.has_permission:
                await cam.request_permission()
            photo = await cam.take_photo()
            if photo is None:
                return
            self.set_status("Reading the code…")
            text = await asyncio.get_running_loop().run_in_executor(None, scan.from_toga_image, photo)
            self._code_read(text, "the photo")
        except Exception as e:  # noqa: BLE001 -- no camera, no permission
            self.set_status(f"Couldn't scan: {e}. Paste the text instead.", "err")

    async def on_scan_picture(self, widget):
        """A screenshot or photo of the code, from a file."""
        from pathlib import Path

        from . import scan

        try:
            path = await self.main_window.dialog(toga.OpenFileDialog(
                "A picture of the code", file_types=["png", "jpg", "jpeg", "heic", "webp"]))
        except Exception as e:  # noqa: BLE001 -- a backend without file dialogs
            return self.set_status(f"Can't choose files here ({e}).", "err")
        if not path:
            return
        self.set_status("Reading the code…")
        try:
            data = Path(path).read_bytes()
            text = await asyncio.get_running_loop().run_in_executor(None, scan.from_picture, data)
        except (OSError, ValueError) as e:
            return self.set_status(str(e), "err")
        self._code_read(text, Path(path).name)

    def _mode_changed(self, widget):
        self.who_box.clear()
        mode = widget.value or CREATE
        self.who_box.add({CREATE: self.name_box, JOIN: self.ident_box, RECOVER: self.recover_box}[mode])

    def _dest_mode_changed(self, widget):
        self.dest_box.clear()
        mode = widget.value or "GitHub"
        if mode.startswith("GitHub"):
            self.dest_box.add(self.github_box)
        elif mode == INVITE:
            self.dest_box.add(self.invite_box)
        elif mode == FOLDER:
            self.dest_box.add(self.folder_field())
        else:
            self.dest_box.add(hint("You can add GitHub, S3 or a folder later under Publish."))

    def _destinations(self) -> list[dict]:
        mode = self.dest_mode.value or "GitHub"
        if mode == FOLDER:
            return [self.folder_cfg()]
        if not mode.startswith("GitHub"):
            return []
        d = {"kind": "github", "repo": self.repo_in.value, "branch": self.branch_in.value,
             "token": self.token_in.value, "api": self.api_in.value}
        return [{k: v.strip() if isinstance(v, str) else v for k, v in d.items()}]

    def _invite_changed(self, widget):
        """The name the invite suggests, shown in the (empty) site name."""
        from coulomb.host import parse_invite

        try:
            name = parse_invite(widget.value.strip())["name"]
        except Exception:  # noqa: BLE001 -- not a whole link yet
            name = None
        self.site_in.placeholder = name or "alice"

    async def on_setup(self, widget):
        loc = self.loc_in.value.strip()
        if (self.dest_mode.value or "") == INVITE:
            if (self.mode.value or CREATE) != CREATE:
                return self.set_status("An invite sets up a new identity. To add this device to yours, paste "
                                       "the code from your other device instead: Devices → Add a device.", "err")
            passphrase = self.pass_in.value if self.ov.get("needs_passphrase") and WEB else None
            made = await self.run("Creating", "create_from_invite", self.name_in.value, self.invite_in.value,
                                  self.site_in.value, None, passphrase)
            if made is not FAILED:
                self.pid, self.last_status = made["id"], None
                await self.reload_overview()
                self.show_recovery(made["recovery"])
                await self._ensure_flusher()
            return
        try:
            dests = self._destinations()
        except ValueError as e:
            return self.set_status(str(e), "err")
        if not loc and dests and dests[0]["kind"] == "dir" and dests[0]["path"]:
            from pathlib import Path

            loc = Path(dests[0]["path"]).expanduser().absolute().as_uri() + "/"  # a local-only site
        passphrase = self.pass_in.value if self.ov.get("needs_passphrase") and WEB else None
        mode = self.mode.value or CREATE
        if mode == RECOVER:
            if not dests:
                return self.set_status("Recovering needs the destination your site is published to.",
                                       "err")
            rec = await self.run("Recovering", "recover", self.ident_in.value, loc, self.rec_in.value, dests,
                                 passphrase)
            if rec is not FAILED:
                self.pid, self.last_status = rec["id"], None
                await self.reload_overview()
                await self._ensure_flusher()
                self.show_recovery(rec["recovery"], replaced=True)
            return
        if mode == CREATE:
            made = await self.run("Creating", "create", self.name_in.value, loc, dests, None, passphrase)
            if made is not FAILED:
                self.pid, self.last_status = made["id"], None
                await self.reload_overview()
                self.show_recovery(made["recovery"])
                await self._ensure_flusher()
        else:
            code = self.code_in.value.strip()
            if code:
                joined = await self.run("Joining", "join_with_code", code, device_label(), passphrase)
            else:
                joined = await self.run("Joining", "join", self.ident_in.value, loc, dests, device_label(),
                                        passphrase)
            if joined is not FAILED:
                self.pid, self.last_status = joined["id"], None
                await self.reload_overview()
                self.show_waiting(joined["request"], joined.get("words"), joined.get("sent", False),
                                  joined.get("emoji"))

    def show_recovery(self, keys: list[str], replaced: bool = False):
        intro = ("If every device is lost, this key recovers your identity. Write it down and keep it "
                 "offline. It is not stored on this device and can't be shown again.")
        if replaced:
            intro = ("This device is now the controller: grant your other devices again. The recovery key you "
                     "used is spent and works no more. This is your new one: write it down, keep it offline "
                     "and throw the old one away. It can't be shown again.")
        self.show(col(
            title("Your new recovery key" if replaced else "Your recovery key"),
            card(
                Text(intro, style=Pack(margin_bottom=10)),
                readonly(" ".join(keys), multiline=True),
                button("I've written it down", lambda w: self.go("home"), "primary", margin_top=12),
            ),
        ), "recovery")

    def check_display(self, words: str, emoji: list | None):
        """A device request's check: the words, or the same check as emoji
        (a button switches; the choice holds for both screens)."""
        box = col(margin_top=6, margin_bottom=6)

        def render():
            box.clear()
            if self.check_emoji and emoji:
                for part in (emoji[:4], emoji[4:]):
                    box.add(row(*[col(Text(e, style=Pack(font_size=28, text_align="center")),
                                      muted(name, text_align="center"), align_items="center", width=72)
                                  for e, name in part], margin_bottom=4))
            else:
                box.add(Text(words, style=Pack(font_weight="bold", font_size=18)))
            if emoji:
                box.add(button("Show words instead" if self.check_emoji else "Show emoji instead", toggle, "quiet"))

        def toggle(widget):
            self.check_emoji = not self.check_emoji
            render()

        render()
        return box

    def show_waiting(self, request: str | None, words: str | None = None, sent: bool = False,
                     emoji: list | None = None):
        parts = [title("Almost there"),
                 muted("This device has joined your identity and is waiting for one of your other devices "
                       "to grant it.", margin_bottom=14)]
        if words and sent:
            parts.append(card(
                h2("On your other device"),
                muted("Devices → Add a device shows this device's request. Grant it if it shows this check:"),
                self.check_display(words, emoji),
                muted("This screen moves on by itself once it's granted."),
            ))
        elif request:
            parts.append(card(
                h2("1. Copy this request"), readonly(request, multiline=True),
                h2("2. On a device that already posts"),
                muted("Open Devices → Add a device, paste the request and choose Grant. It shows this check:"
                      if words else "Open Devices → Add a device, paste the request and choose Grant."),
                *([self.check_display(words, emoji)] if words else []),
            ))
        parts.append(button("Check again", self.on_check, "primary"))
        if len(self.ov.get("identities", ())) > 1:
            parts.append(col(self.identities_card(), margin_top=16))
        self.show(col(*parts), "waiting")
        self._wait_task = asyncio.ensure_future(self._auto_check(self.pid))

    async def _auto_check(self, pid):
        """While the waiting screen shows, check every few seconds."""
        while self.screen == "waiting" and self.pid == pid:
            await asyncio.sleep(5)
            if self.screen != "waiting" or self.pid != pid:
                return
            try:
                ok = await self.call("check_grant", pid)
            except Exception:  # noqa: BLE001, S112 -- offline: try again
                continue
            if ok is True and self.screen == "waiting":
                await self.reload_overview()
                await self._ensure_flusher()
                self.set_status("This device was granted.", "ok")
                self.go("home")
                return

    async def on_check(self, widget):
        ok = await self.run("Checking", "check_grant", self.pid)
        if ok is True:
            await self.reload_overview()
            await self._ensure_flusher()
            self.go("home")
        elif ok is False:
            self.set_status("Not granted yet. Grant it on your other device, then check again.")

    # --- the site's views: Home, your site, a post, tags --------------------------------
    #
    # The same views the static site is rendered from (`App.view`): your site
    # is index.html and its pages, a post is post/<id>.html with its thread,
    # tags are tags.html and tag/<t>.html; Home is the private timeline.

    def view_home(self):
        self.page_box = col()
        self.sync_detail = muted("" if not self.last_status or self.last_status["published"]
                                 else self.last_status["summary"], margin_bottom=4)
        self.route = ["home"]
        self.drafts_box = col()
        self.notes_button = button("Notifications", lambda w: self.open_route(["notifications"]), "quiet")
        asyncio.ensure_future(self._home_loaded())
        asyncio.ensure_future(self._drafts_loaded())
        return col(self.composer(), self.drafts_box, self.sync_detail,
                   row(h2("Timeline"), spacer(), self.notes_button,
                       button("Circles", lambda w: self.open_route(["circles"]), "quiet"),
                       button("Bookmarks", lambda w: self.open_route(["bookmarks"]), "quiet"),
                       button("Refresh", self.on_sync, "quiet"), align_items="center", margin_top=4, margin_bottom=4),
                   self.page_box)

    def view_site(self):
        self.page_box = col()
        self.route = ["feed"]
        asyncio.ensure_future(self.refresh_page())
        return self.page_box

    def open_route(self, route: list, push: bool = True):
        """A page of the site (a post, tags, a tag, an older feed page)."""
        if push:
            self.history.append(self.route)
        self.route = list(route)
        self.page_box = col()
        tab = "home" if route[0] == "post" and self.history and self.history[-1][0] == "home" else "site"
        if route[0] in ("circle", "circle-members"):
            self.space = route[1]
        if self.space is not None:
            tab = "circle-members" if route[0] == "circle-members" else "circle-feed"
        back = row(button("← Back", lambda w: self.go_back(), "quiet"), margin_bottom=6)
        self.show(col(self.header(), self.nav(tab), back, self.page_box), "page")
        asyncio.ensure_future(self.refresh_page())

    def go_back(self):
        prev = self.history.pop() if self.history else ["home"]
        if prev == ["home"]:
            self.go("home")
        elif prev == ["feed"]:
            self.go("site")
        else:
            self.open_route(prev, push=False)

    async def _home_loaded(self):
        await self._refresh_spaces()
        st = await self.run("Loading", "status", self.pid)
        if st is not FAILED:
            self.show_sync(st)
        n = await self.run("Loading", "unseen", self.pid)
        if n is not FAILED and n:
            self.notes_button.text = f"Notifications {n}"
        await self.refresh_page()

    async def refresh_timeline(self):  # (older name)
        await self.refresh_page()

    async def refresh_page(self):
        route = self.route
        if route[0] == "circles":
            return await self._circles_page()
        if route[0] == "circle-members":
            return await self._members_page(route[1])
        same = bool(getattr(self, "page", None)) and self.page.get("route") == route
        v = await self.run("Loading", "view", self.pid, route)
        if v is FAILED or route is not self.route:
            return
        compose = getattr(self, "compose", None)
        carry = compose.value if same and route[0] == "post" and compose is not None else ""
        self.page, self.page_stale = v, False
        self.editing.clear()
        box = self.page_box
        box.clear()
        kind = route[0]
        if kind == "feed":
            box.add(self.site_header(v["profile"]))
        if kind == "circle":
            box.add(self.composer(circle=route[1]))
        elif v["heading"]:
            box.add(title(v["heading"]))
        if kind == "post":
            for c in v["ancestors"]:
                box.add(self.card_widget(c))
            box.add(self.card_widget(v["focus"], focus=True))
            if v["focus"].get("state") == "ok":
                box.add(self.composer(reply_to=v["focus"]))
                self.compose.value = carry  # (what you were writing stays through a redraw)
            if v["tree"]:
                box.add(h2(f"Replies ({render.tree_size(v['tree'])})"))
            self.add_tree(box, v["tree"], 0)
            if v.get("more"):
                box.add(h2("From others"))
                for c in v["more"]:
                    box.add(self.card_widget(c))
        elif kind == "notifications":
            for x in v["notes"]:
                what = render.NOTE[x["kind"]] + (f" {x['key']}" if x["key"] else "")
                box.add(muted(f"{x['name']} {what} · {ago(x['created'])}", margin_top=6))
                if x["card"] is not None:
                    box.add(self.card_widget(x["card"], nested=x["kind"] not in ("reply", "quote", "mention")))
            if not v["notes"]:
                box.add(muted("Nothing yet.", margin_top=M))
        elif kind == "tags":
            for t, n in v["tags"]:
                box.add(row(button(f"#{t}", lambda w, t=t: self.open_route(["tag", t]), "quiet"),
                            muted(f"{n} post{'' if n == 1 else 's'}"), align_items="center"))
            if not v["tags"]:
                box.add(muted("No tags yet: write #something in a post."))
        else:
            for c in v["cards"]:
                box.add(self.card_widget(c))
            if not v["cards"]:
                box.add(muted("No posts yet. Write your first one above, or follow someone under People."
                              if kind == "home" else "No posts yet.", margin_top=M))
        if v["newer"] or v["older"]:
            box.add(row(button("← Newer", lambda w: self.open_route(v["newer"]), "quiet") if v["newer"] else None,
                        spacer(),
                        button("Older →", lambda w: self.open_route(v["older"]), "quiet") if v["older"] else None,
                        margin_top=M))

    # --- circles (C.C) ---------------------------------------------------------------------

    async def _circles_page(self):
        got = await self.run("Loading", "circles", self.pid)
        if got is FAILED or self.route[0] != "circles":
            return
        box = self.page_box
        box.clear()
        box.add(title("Circles"))
        invites = await self.run("Loading", "circle_invites", self.pid)
        for v in [] if invites is FAILED else invites:
            async def join(w, cid=v["id"]):
                if await self.act("Joining", "circle_join", self.pid, cid) is not FAILED:
                    await self._refresh_spaces()
                    self.open_route(["circle", cid])

            box.add(row(muted(f"{v['name']} · from {v['by']}", flex=1), button("Join", join, "quiet"),
                        align_items="center"))
        for c in got:
            box.add(row(button(f"🔒 {c['name']}", lambda w, c=c: self.open_route(["circle", c["id"]]), "quiet"),
                        muted(str(c["members"])), align_items="center"))
        name = toga.TextInput(placeholder="New circle", style=Pack(flex=1))

        async def create(w):
            if name.value.strip():
                cid = await self.act("Creating", "circle_create", self.pid, name.value.strip())
                if cid is not FAILED:
                    await self._refresh_spaces()
                    self.to_space(cid)
        box.add(row(name, button("Create", lambda w: asyncio.ensure_future(create(w)), "primary"),
                    margin_top=M, align_items="center"))

    async def _members_page(self, cid: str):
        info = await self.run("Loading", "circle", self.pid, cid)
        if info is FAILED or self.route[0] != "circle-members":
            return
        self.page_box.clear()
        self.page_box.add(self._members(info))

    def _members(self, info: dict):
        cid = info["id"]
        members = col()
        members.add(h2(f"{len(info['members'])} members"))

        async def act(label, method, *args, then=None):
            if await self.act(label, method, self.pid, cid, *args) is not FAILED:
                if then:
                    return then()
                await self.refresh_page()
        for m in info["members"]:
            tools = []
            if info["me_admin"] and not m["me"]:
                tools = [button("Remove admin" if m["admin"] else "Make admin",
                                lambda w, m=m: asyncio.ensure_future(act("Saving", "circle_admin", m["identity"],
                                                                         not m["admin"])), "quiet"),
                         button("Remove", lambda w, m=m: asyncio.ensure_future(
                             act("Removing", "circle_remove", m["identity"])), "quiet")]
            members.add(row(Text(m["name"] or m["identity"][:12], flex=1), muted("admin") if m["admin"] else None,
                            *tools, align_items="center"))
        if info["me_admin"]:
            who = toga.TextInput(placeholder="Identity (c1i…)", style=Pack(flex=1))
            history = toga.Switch("Sees earlier posts", value=True)
            asyncio.ensure_future(self._circle_picks(who, members, {m["identity"] for m in info["members"]}))
            members.add(row(who, history, button("Add", lambda w: asyncio.ensure_future(
                act("Adding", "circle_add", [who.value.strip()], False, history.value)), "primary"),
                margin_top=6, align_items="center"))
            every = {"Only when members change": 0, "Daily": 86400000, "Weekly": 7 * 86400000,
                     "Monthly": 30 * 86400000}
            pick = theme.selection(list(every))
            pick.value = next((k for k, v in every.items() if v == info["rotate"]), "Weekly")
            members.add(row(muted("New key"), pick, button("Save", lambda w: asyncio.ensure_future(
                act("Saving", "circle_rotation", every[str(pick.value)])), "quiet"), align_items="center"))
        async def left():
            await self._refresh_spaces()
            self.go("home")
        members.add(button("Leave this circle", lambda w: asyncio.ensure_future(
            act("Leaving", "circle_leave", then=lambda: asyncio.ensure_future(left()))), "quiet", margin_top=M))
        return members

    async def _circle_picks(self, who, box, inside: set):
        """People I follow, to add with a tap."""
        got = await self.run("Loading", "following", self.pid)
        picks = [f for f in ([] if got is FAILED else got) if f["identity"] not in inside]
        if picks:
            box.add(row(*[button(f["name"] or f["identity"][:12],
                                 lambda w, f=f: setattr(who, "value", f["identity"]), "quiet") for f in picks[:12]]))

    def add_tree(self, box, nodes: list, level: int):
        """Replies nested under the ones they answer (as on the site), indented by level."""
        for n in nodes:
            w = self.card_widget(n["card"])
            box.add(col(w, margin_left=min(level, 6) * 14) if level else w)
            self.add_tree(box, n["replies"], level + 1)
            if n.get("more"):
                box.add(button("Continue this thread →", lambda w, c=n["card"]: self.open_route(["post", c["id"]]),
                               "quiet", margin_left=min(level + 1, 6) * 14))

    def site_header(self, prof: dict):
        pic = col()
        if prof["avatar"]:
            asyncio.ensure_future(self.load_picture(pic, prof["avatar"], "", avatar_size=56))
        else:
            pic.add(avatar(prof["name"], big=True))
        who = col(Text(prof["name"], "c-h2", style=Pack(font_weight="bold", font_size=16)),
                  muted(prof["bio"]) if prof["bio"] else None, flex=1)
        return card(row(pic, who, align_items="center"),
                    row(button("Tags", lambda w: self.open_route(["tags"]), "quiet"),
                        button("Edit profile", lambda w: self.go("you"), "quiet"), margin_top=6),
                    hint("This is your site as people see it: the same pages, rendered and published by this "
                         "app."))

    # --- a post card ----------------------------------------------------------------------

    def card_widget(self, c: dict, nested: bool = False, focus: bool = False):
        if c.get("state") != "ok":
            what = "deleted" if c.get("state") == "deleted" else "not available here"
            return card(Text(f"Post {what}", "c-gone"), margin_bottom=8)
        if c["kind"] == "repost":
            inner = self.card_widget(c["target"], nested) if c.get("target") else None
            return col(Text(f"↻ {c['name']} reposted", "c-repost-note", style=Pack(color=theme.MUTED,
                                                                                   margin_bottom=2)), inner)
        mod = c.get("moderation")
        why = ", ".join(dict.fromkeys(lb["value"] for lb in c.get("labels") or [] if lb["action"] == mod))
        if mod == "hide":
            return card(Text(f"Hidden: {why}", "c-gone"), margin_bottom=8)
        pic = col()
        if c.get("avatar"):
            asyncio.ensure_future(self.load_picture(pic, c["avatar"], "", avatar_size=40))
        else:
            pic.add(avatar(c["name"]))
        meta = row(Text(c["name"], style=Pack(font_weight="bold")),
                   muted(f"· {ago(c['created'])}" + (" · edited" if c.get("edited") else ""), margin_left=5),
                   button(f"🔒 {c['circle']['name']}", lambda w: self.open_route(["circle", c["circle"]["id"]]),
                          "quiet") if c.get("circle") else None,
                   margin_bottom=2)
        body = col(meta, flex=1)
        outer = body
        if mod == "warn":  # (the post behind a tap)
            body = col()
            outer.add(self._reveal(f"Warning: {why}", body))
        if c.get("reply_to"):
            body.add(row(muted("replying to"), button(c.get("reply_name") or "a post",
                                                      lambda w: self.open_route(["post", c["reply_to"]]), "quiet"),
                         align_items="center"))
        if c.get("text"):
            body.add(Text(c["text"], "c-post-text", style=Pack(font_size=15 if focus else 14)))
        media = body
        if mod == "blur" and c.get("embeds"):
            media = col()
            body.add(self._reveal(f"Media: {why}", media))
        for e in c.get("embeds") or []:
            holder = col()
            media.add(holder)
            if e["held"]:
                asyncio.ensure_future(self.load_picture(holder, e["id"], e["alt"]))
            else:
                holder.add(muted("[image not on this device]"))
            if e["alt"]:
                media.add(muted(e["alt"]))
        if c.get("quote") and not nested:
            q = self.card_widget(c["quote"], nested=True)
            theme.add_class(q, "c-quote")
            body.add(q)
        if c["mine"] and c.get("tags"):
            body.add(row(*[button(f"#{t}", lambda w, t=t: self.open_route(["tag", t]), "quiet")
                           for t in c["tags"]]))
        if not nested:
            outer.add(self.card_actions(c))
        box = row(pic, outer)
        return box if nested else card(box, margin_bottom=8)

    def _reveal(self, label: str, inner):
        """`inner` behind a button (a label's warn or blur)."""
        holder = col()

        def show(w):
            holder.clear()
            holder.add(inner)
        holder.add(button(f"{label} · Show", show, "quiet"))
        return holder

    def card_actions(self, c: dict):
        n = c.get("counts") or {}
        acts = row(margin_top=4)
        theme.add_class(acts, "c-actions")
        sealed = bool(c.get("circle"))  # (a circle's post stays in the circle: no reposts or bookmarks)
        acts.add(*filter(None, (
            button(f"Reply {n.get('reply') or ''}".strip(), lambda w: self.open_route(["post", c["id"]]), "quiet"),
            None if sealed else button(("Reposted " if c.get("reposted") else "Repost ") + str(n.get("repost") or ""),
                                       self._toggle("repost", c["id"], not c.get("reposted")), "quiet"),
            button("React", lambda w: self.editing.add(c["id"]) or self._pick_reaction(
                acts, lambda k: self._post_react(c["id"], k, True), self.refresh_page), "quiet"),
            button("Quote", lambda w: self.quote_post(c), "quiet"),
            None if sealed else button("Bookmarked" if c.get("bookmarked") else "Bookmark",
                                       self._toggle("bookmark", c["id"], not c.get("bookmarked"), publish=False),
                                       "quiet"),
        )))
        if c["mine"]:
            acts.add(spacer(), button("Edit", lambda w: self._edit_post(acts, c), "quiet"),
                     button("Delete", lambda w: self._delete_confirm(acts, c), "quiet"))
        else:
            if c.get("reportable") or c.get("labelable"):
                acts.add(spacer())
            if c.get("reportable"):
                acts.add(button("Report", lambda w: self._report(acts, c), "quiet"))
            if c.get("labelable"):
                acts.add(button("Label", lambda w: asyncio.ensure_future(self._label_post(acts, c)), "quiet"))
        mine = set(c.get("my_reactions") or [])
        reacts = [button(f"{k} {v}" + (" ✓" if k in mine else ""),
                         lambda w, k=k: asyncio.ensure_future(self._post_react(c["id"], k, k not in mine)), "quiet")
                  for k, v in (n.get("react") or {}).items()]
        return col(row(*reacts), acts) if reacts else acts

    async def _label_post(self, box, c: dict):
        """Swap the card's actions for my labels on it: withdraw one, add one."""
        self.editing.add(c["id"])
        mine = await self.run("Loading", "my_labels", self.pid, c["id"])
        value = toga.TextInput(placeholder="Label, e.g. spam or !warn", style=Pack(flex=1))

        async def apply(v, on):
            if v and await self.run("Labeling", "label", self.pid, c["id"], v, on) is not FAILED:
                self.set_status("Labeled." if on else "Withdrawn.", "ok")
                self.publish_soon()
                await self.refresh_page()
        box.clear()
        for v in [] if mine is FAILED else mine:
            box.add(button(f"{v} ✕", lambda w, v=v: asyncio.ensure_future(apply(v, False)), "quiet"))
        box.add(value, button("Label", lambda w: asyncio.ensure_future(apply(value.value.strip(), True)), "primary"),
                button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()), "quiet"))

    def _report(self, box, c: dict):
        """Swap the card's actions for a report form (sent to my labelers)."""
        self.editing.add(c["id"])
        reasons = ["spam", "abuse", "sexual", "violence", "illegal", "other"]  # (coulomb.aggregate.REASONS)
        pick = theme.selection(reasons)
        note = toga.TextInput(placeholder="Note", style=Pack(flex=1))

        async def send(w):
            if await self.run("Reporting", "report", self.pid, c["id"], pick.value, note.value.strip() or None) \
                    is not FAILED:
                self.set_status("Reported.", "ok")
                await self.refresh_page()
        box.clear()
        box.add(pick, note, button("Report", send, "primary"),
                button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()), "quiet"))

    def _pick_reaction(self, box, chosen, cancel):
        """Swap `box`'s content for a row of reactions (async `chosen(key)`;
        async `cancel()` puts things back)."""
        box.clear()
        for k in REACTIONS:
            box.add(button(k, lambda w, k=k: asyncio.ensure_future(chosen(k)), "quiet"))
        box.add(button("All emoji…", lambda w: self._emoji_picker(box, chosen, cancel), "quiet"),
                button("Cancel", lambda w: asyncio.ensure_future(cancel()), "quiet"))

    def _emoji_picker(self, box, chosen, cancel):
        """Every emoji (for computers without a picker of their own), by
        group, in a skin tone. One bar: what's typed narrows the emoji as you
        type; Enter (or React) reacts with the text itself."""
        from microblog import emoji

        box.clear()
        grid = col()
        search = toga.TextInput(placeholder="Search emoji", style=Pack(flex=1))
        group_names = [f"{g['icon']} {g['label']}" for g in emoji.GROUPS]
        tone_names = [emoji.with_tone("✋", i) for i in range(len(emoji.TONES))]
        groups = theme.selection(group_names)
        tones = theme.selection(tone_names)

        def pick(k):
            asyncio.ensure_future(chosen(k))

        def react_text(*_):
            if (search.value or "").strip():
                pick(search.value)

        def show(*_):
            q = (search.value or "").strip()
            g = emoji.GROUPS[group_names.index(groups.value)] if groups.value in group_names else emoji.GROUPS[0]
            tone = tone_names.index(tones.value) if tones.value in tone_names else 0
            keys = [emoji.with_tone(e, tone, t) for e, _n, t in (emoji.search(q) if q else g["items"])]
            grid.clear()
            for i in range(0, len(keys), 8):
                grid.add(row(*[button(k, lambda w, k=k: pick(k), "quiet") for k in keys[i:i + 8]]))
            if not keys:
                grid.add(muted("No emoji by that name."))

        search.on_change = groups.on_change = tones.on_change = show
        search.on_confirm = react_text
        box.add(col(row(search, button("React", react_text, "quiet"),
                        button("Cancel", lambda w: asyncio.ensure_future(cancel()), "quiet"), align_items="center"),
                    row(groups, tones, align_items="center"), grid, flex=1))
        show()

    async def _post_react(self, eid, key, on):
        if await self.act("Saving", "react", self.pid, eid, key, on) is not FAILED:
            await self.refresh_page()

    def _edit_post(self, acts, c):
        acts.clear()
        self.editing.add(c["id"])
        area = theme.text_area(3)
        area.value = c.get("text") or ""

        async def save(w):
            if await self.act("Saving", "edit_post", self.pid, c["id"], area.value) is not FAILED:
                await self.refresh_page()

        acts.add(col(area, row(spacer(), button("Cancel", lambda w: asyncio.ensure_future(self.refresh_page()),
                                                "quiet"),
                               button("Save", save, "primary"), margin_top=4), flex=1))

    def _toggle(self, method, eid, on, publish=True):
        async def act(widget):  # (a bookmark is sealed: it syncs to your devices, unreadable to others)
            if await self.act("Saving", method, self.pid, eid, on) is not FAILED:
                await self.refresh_page()
        return act

    def _delete_confirm(self, acts, c):
        async def really(widget):
            if await self.act("Deleting", "delete", self.pid, c["id"]) is not FAILED:
                if self.route[0] == "post" and self.route[1] == c["id"]:
                    return self.go_back()
                await self.refresh_page()

        self.confirm(acts, "Delete", really,
                     lambda w: (acts.clear(), [acts.add(x) for x in self.card_actions(c).children]),
                     Text("Delete this post everywhere it's published?", style=Pack(margin_right=M)))

    async def load_picture(self, holder, oid: str, alt: str, avatar_size: int | None = None):
        data = self.blobs.get(oid)
        if data is None:
            try:
                b64 = await self.call("blob", self.pid, oid)
            except Exception:  # noqa: BLE001 -- an image that can't be read just isn't shown
                b64 = None
            if b64 is None:
                return
            import base64

            data = self.blobs[oid] = base64.b64decode(b64)
        w = theme.picture(data, alt, avatar_size=avatar_size, on_zoom=None if avatar_size else self.zoom)
        if w is not None:
            holder.add(w)

    def zoom(self, data: bytes, alt: str):
        """An image filling the window; a tap (or Close) goes back."""
        try:
            image = toga.Image(src=data)
        except Exception:  # noqa: BLE001
            return
        ww, wh = self.main_window.size
        w, h = image.size
        scale = min((ww - 24) / w, (wh - 90) / h) if w and h else 1.0
        size = (max(1, int(w * scale)), max(1, int(h * scale)))
        back = lambda *a: setattr(self.main_window, "content", self.scroller)
        pic = theme.tappable(image, size, back) or toga.ImageView(image, style=Pack(width=size[0], height=size[1]))
        view = col(row(button("Close", back, "quiet")), pic, margin=12)
        if alt:
            view.add(muted(alt))
        self.main_window.content = view

    # --- writing ----------------------------------------------------------------------------

    def composer(self, reply_to: dict | None = None, circle: str | None = None):
        """Write a post (or a reply to `reply_to`), with images and a quote.
        `circle`: posts go to that circle; else a new post's audience is chosen."""
        ctx = {"reply_to": reply_to, "quote": self.pending_quote if reply_to is None else None, "images": [],
               "circle": circle}
        self.compose_ctx = ctx
        self.compose = theme.text_area(3, placeholder="Write a reply" if reply_to else "What's happening?")
        self.attach_box = col()
        self.post_btn = button("Reply" if reply_to else "Post", self.on_post, "primary")
        quote_box = None
        if ctx["quote"]:
            q = self.card_widget(ctx["quote"], nested=True)
            theme.add_class(q, "c-quote")
            quote_box = col(row(muted("Quoting"), spacer(), button("Remove", self._unquote, "quiet"),
                                align_items="center"), q)
            self.quote_box = quote_box
        ctx["draft"] = None
        self.attach_to = (ctx["images"], self.attach_box)
        return card(self.compose, quote_box, self.attach_box,
                    row(button("Add images", lambda w: self._attach(w, ctx["images"], self.attach_box), "quiet"), spacer(),
                        None if circle else button("Save draft", self.on_save_draft, "quiet"), self.post_btn,
                        margin_top=M, align_items="center"))

    async def on_save_draft(self, widget):
        ctx = self.compose_ctx
        if not self.compose.value.strip():
            return
        d = await self.act("Saving", "save_draft", self.pid, self.compose.value,
                           ctx["reply_to"]["id"] if ctx["reply_to"] else None,
                           ctx["quote"]["id"] if ctx["quote"] else None, ctx.get("draft"))
        if d is not FAILED:
            ctx["draft"] = d
            self.set_status("Draft saved.", "ok")
            await self._drafts_loaded()

    async def _drafts_loaded(self):
        box = getattr(self, "drafts_box", None)
        if box is None:
            return
        ds = await self.run("Loading", "drafts", self.pid)
        box.clear()
        for d in [] if ds is FAILED else ds:
            box.add(row(Text(d["text"][:80].replace("\n", " "), flex=1),
                        button("Edit", lambda w, d=d: self._edit_draft(d), "quiet"),
                        button("Delete", lambda w, d=d: asyncio.ensure_future(self._delete_draft(d)), "quiet"),
                        align_items="center", margin_bottom=4))

    def _edit_draft(self, d: dict):
        self.compose.value = d["text"]
        self.compose_ctx["draft"] = d["id"]

    async def _delete_draft(self, d: dict):
        if await self.act("Deleting", "delete_draft", self.pid, d["id"]) is not FAILED:
            await self._drafts_loaded()

    def _unquote(self, widget):
        self.pending_quote = self.compose_ctx["quote"] = None
        self.quote_box.clear()

    def quote_post(self, c: dict):
        self.pending_quote = c
        self.go("home")

    def _attach(self, widget, images: list, box):
        """Add images to a post's or a message's (`images`, shown in `box`)."""
        self.attach_to = (images, box)
        self.on_add_images(widget)

    def on_add_images(self, widget):  # not async: a browser's file input needs the click's gesture
        if WEB:
            theme.pick_images(self._add_images)
        else:
            asyncio.ensure_future(self._pick_native_images())

    async def _pick_native_images(self):
        try:
            paths = await self.main_window.dialog(toga.OpenFileDialog(
                "Add images", file_types=["png", "jpg", "jpeg", "gif", "webp"], multiple_select=True))
        except Exception as e:  # noqa: BLE001 -- a backend without file dialogs
            return self.set_status(f"Can't choose files here ({e}).", "err")
        files = []
        for p in paths or []:
            from pathlib import Path

            files.append((Path(p).name, Path(p).read_bytes()))
        self._add_images(files)

    def _add_images(self, files):
        from microblog.media import IMAGE_MAX, IMAGES_PER_POST, sniff

        imgs = self.attach_to[0]
        for name, data in files:
            if len(imgs) >= IMAGES_PER_POST:
                self.set_status(f"At most {IMAGES_PER_POST} images at a time.", "err")
                break
            if sniff(data) is None or len(data) > IMAGE_MAX:
                self.set_status(f"{name}: only PNG, JPEG, GIF and WebP images up to "
                                f"{IMAGE_MAX // (1024 * 1024)} MB.", "err")
                continue
            imgs.append({"name": name, "data": data, "alt": toga.TextInput(placeholder="Alt text")})
        self._show_attachments()

    def _show_attachments(self):
        imgs, box = self.attach_to
        box.clear()
        for img in imgs:
            def remove(w, img=img, imgs=imgs, box=box):
                imgs.remove(img)
                self.attach_to = (imgs, box)
                self._show_attachments()
            pic = theme.picture(img["data"], "", max_width=160)
            box.add(col(pic, row(img["alt"], button("Remove", remove, "quiet", margin_left=M),
                                 align_items="center", margin_top=4), margin_top=M))

    async def on_post(self, widget):
        import base64

        ctx = self.compose_ctx
        text = self.compose.value
        if not text.strip() and not ctx["images"] and not ctx["quote"]:
            return
        images = [{"data": base64.b64encode(i["data"]).decode(), "alt": i["alt"].value.strip()}
                  for i in ctx["images"]]
        reply = ctx["reply_to"]["id"] if ctx["reply_to"] else None
        quote = ctx["quote"]["id"] if ctx["quote"] else None
        widget.enabled = False
        circle = ctx.get("circle")
        if await self.act("Posting", "post", self.pid, text, reply, quote, images, circle) is not FAILED:
            if ctx.get("draft"):
                await self.run("Saving", "delete_draft", self.pid, ctx["draft"])
                ctx["draft"] = None
                await self._drafts_loaded()
            self.compose.value = ""
            ctx["images"].clear()
            self.attach_box.clear()
            if quote:
                self.pending_quote = None
                self.quote_box.clear()
            theme.set_pill(self.sync_pill, "Publishing…", "warn")
            await self.refresh_page()
        widget.enabled = True

    async def on_sync(self, widget):
        if await self.run("Refreshing", "sync", self.pid) is not FAILED:
            self.publish_soon()  # a sync may write (this device's message keys, a session reset)
            await self.refresh_page()

    # --- People -------------------------------------------------------------------------

    def view_people(self):
        self.follow_id = toga.TextInput(placeholder="c1i…")
        self.follow_url = toga.TextInput(placeholder="https://them.example/")
        self.following_box = col()
        self.share_box = col()
        asyncio.ensure_future(self._people_loaded())
        return col(
            card(h2("Follow someone"),
                 muted("Ask them for their identity and site address, found under You in their app.",
                       margin_bottom=10),
                 field("Identity", self.follow_id), field("Site address", self.follow_url),
                 button("Follow", self.on_follow, "primary")),
            card(h2("Following"), self.following_box),
            card(h2("Share yourself"), self.share_box),
        )

    def _follow_actions(self, f: dict):
        async def mute(widget):
            if await self.act("Saving", "mute", self.pid, f["identity"], not f["muted"]) is not FAILED:
                await self._people_loaded()

        async def unfollow(widget):
            if await self.act("Saving", "unfollow", self.pid, f["identity"]) is not FAILED:
                await self._people_loaded()

        return row(button("Unmute" if f["muted"] else "Mute", mute, "quiet"), button("Unfollow", unfollow, "quiet"))

    async def on_public_follows(self, widget):
        if await self.act("Saving", "set_public_follows", self.pid, widget.value) is not FAILED:
            await self._people_loaded()

    async def on_aggregate(self, widget):
        level = {t: v for v, t in AGGREGATE_CHOICES}.get(widget.value)
        await self.act("Saving", "set_aggregate", self.pid, level)

    async def _labelers_card(self):
        lbs = await self.run("Loading", "labelers", self.pid)
        if lbs is FAILED:
            return
        prefs = await self.run("Loading", "preferences", self.pid)
        if prefs is not FAILED:
            sw = theme.switch("Label posts myself", value=prefs.get("labeling", False))

            async def labeling(w):
                await self.run("Saving", "set_labeling", self.pid, w.value)
            sw.on_change = labeling
            self.following_box.add(sw)
        for lb in lbs:
            async def remove(w, ident=lb["identity"]):
                if await self.run("Saving", "set_labeler", self.pid, ident, None, None, False) is not FAILED:
                    await self._people_loaded()
            self.following_box.add(row(Text(f"Labeler: {lb['name'] or short_id(lb['identity'])}", style=Pack(flex=1)),
                                       button("Remove", lambda w, r=remove: asyncio.ensure_future(r(w)), "quiet"),
                                       align_items="center"))
        ident = toga.TextInput(placeholder="Labeler identity", style=Pack(flex=1))
        loc = toga.TextInput(placeholder="Its site address", style=Pack(flex=1))

        async def add(w):
            if await self.run("Saving", "set_labeler", self.pid, ident.value, loc.value) is not FAILED:
                await self._people_loaded()
        self.following_box.add(row(ident, loc, button("Add", add, "quiet"), margin_bottom=M, align_items="center"))

    def _open_web(self, s: dict):
        """Open-web syndication: each piece off until turned on."""
        bridgy = theme.switch("Bridge to the fediverse and Bluesky", value=bool(s.get("bridgy")))
        mentions = theme.switch("Send webmentions to linked pages", value=bool(s.get("mentions")))
        hub = toga.TextInput(value=s.get("websub") or "", placeholder="WebSub hub", style=Pack(flex=1))
        wm = toga.TextInput(value=s.get("webmention") or "", placeholder="Webmention receiver", style=Pack(flex=1))

        async def save(_w=None):
            if await self.run("Saving", "set_syndication", self.pid, hub.value.strip(), wm.value.strip(),
                              bridgy.value, mentions.value) is not FAILED:
                self.publish_soon(reset=True)
                self.set_status("Saved.", "ok")
        bridgy.on_change = mentions.on_change = save
        self.following_box.add(h2("Open web"), bridgy, mentions, row(hub, margin_bottom=M), row(wm, button(
            "Save", save, "quiet"), margin_bottom=M, align_items="center"))

    async def on_aggregator(self, widget):
        url = self.agg_url.value.strip()
        if await self.run("Saving", "set_aggregator", self.pid, url) is not FAILED:
            self.set_status("Saved.", "ok")

    async def _people_loaded(self):
        fs = await self.run("Loading", "following", self.pid)
        st = await self.run("Loading", "preferences", self.pid)
        self.following_box.clear()
        if st is not FAILED:
            sw = theme.switch("Publish who I follow", value=st["public_follows"])
            sw.on_change = self.on_public_follows
            self.following_box.add(sw, muted("Off: who you follow is sealed in your personal box. Your devices "
                                             "know, nobody else does, and nobody gets a \u201cfollowed you\u201d "
                                             "notice. Turning it off can't recall copies others already have.",
                                             margin_bottom=M))
            pick = theme.selection([t for _, t in AGGREGATE_CHOICES])
            pick.value = dict(AGGREGATE_CHOICES)[st.get("aggregate") or ""]
            pick.on_change = self.on_aggregate
            self.following_box.add(row(Text("Aggregators", style=Pack(flex=1)), pick, margin_bottom=M,
                                       align_items="center"))
            await self._labelers_card()
            agg = await self.run("Loading", "aggregator", self.pid)
            self.agg_url = toga.TextInput(value=((agg or {}).get("url") or "") if agg is not FAILED else "",
                                          placeholder="Aggregator address", style=Pack(flex=1))
            self.following_box.add(row(self.agg_url, button("Save", self.on_aggregator, "quiet"), margin_bottom=M,
                                       align_items="center"))
            self._open_web(st.get("syndication") or {})
        for f in [] if fs is FAILED else fs:
            self.following_box.add(row(avatar(f["name"] or "?"), col(
                Text(f["name"] or "Unknown", style=Pack(font_weight="bold")),
                muted(f"{short_id(f['identity'])} · {f['location']}" + (" · muted" if f["muted"] else "")), flex=1),
                self._follow_actions(f), margin_bottom=M, align_items="center"))
        if fs is FAILED or not fs:
            self.following_box.add(muted("Nobody yet."))
        await self._share_card(self.share_box)

    async def _share_card(self, box):
        who = await self.run("Loading", "whoami", self.pid)
        if who is FAILED:
            return
        box.clear()
        locs = who["locations"]
        box.add(muted("Give people your identity and a site address to follow you.", margin_bottom=8),
                field("Identity", readonly(who["identity"])),
                field("Site address" if len(locs) == 1 else "Site addresses",
                      col(*[readonly(u) for u in locs])))

    async def on_follow(self, widget):
        if await self.run("Following", "follow", self.pid, self.follow_id.value, self.follow_url.value) is not FAILED:
            self.follow_id.value = self.follow_url.value = ""
            await self.run("Fetching their posts", "sync", self.pid)
            self.publish_soon()
            await self._people_loaded()

    # --- Chat: one list of conversations, groups and rooms; one screen for each -------------

    def view_messages(self):
        self.msg_view = "list"
        self.list_sig = None
        self.chats_box = col()
        self.chats_setting = col()
        current = getattr(self, "chat_filter", None)
        tabs = row(*[button(label, lambda w, k=k: self._filter_chats(k), "primary" if k == current else "quiet",
                            margin_right=2) for k, label in ((None, "All"), ("person", "People"),
                                                             ("group", "Groups"), ("room", "Rooms"))],
                   spacer(), button("+ New", lambda w: asyncio.ensure_future(self.open_new_chat()), "quiet"),
                   margin_bottom=8, align_items="center")
        self.chat_search = toga.TextInput(placeholder="Search messages", on_confirm=self.on_search_messages,
                                          style=Pack(flex=1))
        search = row(self.chat_search, button("Search", self.on_search_messages, "quiet", margin_left=4),
                     margin_bottom=8, align_items="center")
        asyncio.ensure_future(self._chats_loaded())
        return col(card(tabs, search, self.chats_box, self.chats_setting))

    async def on_search_messages(self, widget):
        """Messages found by this device's own index; empty: the list again."""
        q = self.chat_search.value.strip()
        self.list_sig = None
        if not q:
            return await self._chats_loaded()
        got = await self.run("Searching", "search_messages", self.pid, q, 50)
        if got is FAILED:
            return
        self.list_sig = "search"  # (the list stays until the search is cleared)
        box = self.chats_box
        box.clear()
        for r in got["results"]:
            name = r["name"] or (short_id(r["id"]) if r["kind"] == "person" else
                                 {"group": "Unnamed group", "circle": "A circle", "room": "A room"}[r["kind"]])
            go = (lambda w, r=r: self.open_route(["circle", r["id"]])) if r["kind"] == "circle" else \
                (lambda w, r=r: self.open_chat(r["kind"], r["id"], r["name"]))
            box.add(row(Text(GLOBE if r["kind"] == "room" else LOCK, margin_right=8),
                        col(Text(name, style=Pack(font_weight="bold")),
                            muted(("You: " if r["mine"] else "") + r["text"][:120]), flex=1),
                        muted(_at(r["at"]), margin_right=8),
                        button("Open", go, "quiet"), margin_bottom=M, align_items="center"))
        if got["remote"] == "unreachable":
            box.add(muted("Your other device didn't answer.", margin_bottom=8))
        if not got["results"]:
            box.add(muted("Nothing found.", margin_bottom=8))

    async def _shown(self):
        await self.call("app_shown")
        if self.screen == "messages":
            self.list_sig = None
            await self._chats_loaded()

    async def on_restart_messages(self, widget):
        got = await self.run("Setting up", "restart_messages", self.pid)
        if got is FAILED and await self._confirm_device_credential():  # (Android: the screen lock first)
            got = await self.run("Setting up", "restart_messages", self.pid)
        if got is FAILED:
            return
        self.publish_soon(reset=True)
        if got["elsewhere"]:
            self.set_status("Your other devices send the keys at their next sync.", "ok")
            self.list_sig = None
            return await self._chats_loaded()
        self.list_sig = "missing-keys"
        box = self.chats_box
        box.clear()
        box.add(muted("No other device holds your messages' keys.", margin_bottom=8),
                button("Restore with a box backup key", lambda w: self.go("devices"), "primary"),
                button("Start without them", self._new_box_prompt, "quiet", margin_top=M))

    def _new_box_prompt(self, widget):
        async def really(w):
            if await self.act("Saving", "start_new_box", self.pid) is not FAILED:
                self.list_sig = None
                await self._chats_loaded()
        self.chats_box.remove(widget)
        self.chats_box.add(muted("Old messages and private follows stay unreadable.", margin_top=M),
                           button("Start without them", really, "danger"))

    async def on_unlock_private(self, widget):
        """The private tier (C.K.4): on Android, the device credential first
        if the screen wasn't unlocked lately; iOS asks by itself."""
        try:
            await self.call("unlock_private")
        except Exception:  # noqa: BLE001 -- the platform wants the user first
            if not await self._confirm_device_credential():
                return self.set_status("Still locked", "err")
            if await self.run("Unlocking", "unlock_private") is FAILED:
                return
        self.list_sig = None
        self.go("messages")

    async def _confirm_device_credential(self) -> bool:
        """(Android.) The system's screen-lock prompt; False elsewhere or if declined."""
        if not hasattr(sys, "getandroidapilevel"):
            return False
        try:
            from java import jclass  # type: ignore[import-not-found]

            activity = self._impl.native
            km = activity.getSystemService(jclass("android.content.Context").KEYGUARD_SERVICE)
            intent = km.createConfirmDeviceCredentialIntent(None, None)
            if intent is None:
                return False
            result = await self._impl.intent_result(intent)
            return result.get("resultCode") == -1  # RESULT_OK
        except Exception:  # noqa: BLE001 -- no prompt to show
            return False

    def _filter_chats(self, kind):
        self.chat_filter = kind
        self.go("messages")

    async def _chats_loaded(self):
        kind = getattr(self, "chat_filter", None)
        if not WEB and await self.call("messages_missing", self.pid):  # (restored without them: C.K.4)
            if self.list_sig not in ("missing", "missing-keys"):
                self.list_sig = "missing"
                self.chats_box.clear()
                self.chats_box.add(muted("This device's messages weren't restored with it.", margin_bottom=8),
                                   button("Set them up again", self.on_restart_messages, "primary"))
            return
        if self.list_sig == "missing-keys":
            return
        if not WEB and await self.call("private_state") == "locked":
            if self.list_sig is None:  # (first look: Android opens silently after a screen unlock, iOS asks)
                with contextlib.suppress(Exception):
                    await self.call("unlock_private")
            if await self.call("private_state") == "locked":
                if self.list_sig != "locked":
                    self.list_sig = "locked"
                    self.chats_box.clear()
                    self.chats_box.add(muted("Messages are locked.", margin_bottom=8),
                                       button("Unlock", self.on_unlock_private, "primary"))
                return
            self.list_sig = None
        if self.list_sig == "search":
            return
        chats = await self.run("Loading", "chats", self.pid, kind)
        sig = repr((kind, chats))
        if sig == self.list_sig and self.chats_box.children:
            return
        self.list_sig = sig
        if chats is not FAILED and kind is None:
            self._set_unread(sum(1 for c in chats if (c["to_me"] if c["kind"] == "room" else c["new"])))
        box = self.chats_box
        box.clear()
        away = await self.run("Loading", "chat_away", self.pid)
        if away and away is not FAILED:
            async def seen():
                await self.run("Saving", "dismiss_away", self.pid)
                self.list_sig = None
                await self._chats_loaded()

            box.add(row(muted(f"This device was away from {_date(away['from'])} to {_date(away['to'])}; some "
                              "messages from then may be missing.", flex=1),
                        button("OK", lambda w: asyncio.ensure_future(seen()), "quiet"),
                        align_items="center", margin_bottom=8))
        for c in [] if chats is FAILED else chats:
            name = c["name"] or {"person": short_id(c["id"]), "group": "Unnamed group",
                                 "room": "A room (reading…)"}[c["kind"]]
            if c["kind"] == "room":
                badge = (f" · {c['to_me']} for you" if c["to_me"] else "") + (" ●" if c["new"] else "")
            else:
                badge = f" · {c['new']} new" if c["new"] else ""
            if c.get("request"):
                badge += " · request"
            box.add(row(Text(LOCK if c["private"] else GLOBE, margin_right=8),
                        col(Text(name + badge, style=Pack(font_weight="bold")), muted(c["last"][:80]), flex=1),
                        muted(_at(c["at"]) if c["at"] else "", margin_right=8),
                        button("Open", lambda w, c=c: self.open_chat(c["kind"], c["id"], c["name"]), "quiet"),
                        margin_bottom=M, align_items="center"))
        if chats is not FAILED and not chats:
            box.add(muted("Nothing here yet.", margin_bottom=8))
        self.chats_setting.clear()
        if kind is None:
            prefs = await self.run("Loading", "preferences", self.pid)
            if prefs is not FAILED:
                choices = ["All rooms", "Only rooms with replies to me"]
                pick = theme.selection(choices)
                pick.value = choices[prefs.get("rooms_in_list") == "to_me"]

                async def changed(w):
                    mode = "to_me" if str(w.value) == choices[1] else "all"
                    if mode != prefs.get("rooms_in_list") and await self.run(
                            "Saving", "set_rooms_in_list", self.pid, mode) is not FAILED:
                        prefs["rooms_in_list"] = mode
                        self.publish_soon(reset=True)
                        await self._chats_loaded()

                pick.on_change = lambda w: asyncio.ensure_future(changed(w))
                self.chats_setting.add(row(muted("In this list:", margin_right=M), pick, margin_top=10,
                                           align_items="center"))
            pol = await self.run("Loading", "search_policy", self.pid)
            hosts = await self.run("Loading", "search_hosts", self.pid)
            if FAILED not in (pol, hosts):
                self.chats_setting.add(self._index_setting(pol, hosts))

    def _index_setting(self, pol: dict, hosts: list[dict]):
        """What this device indexes for search: its own choice (`chat.search`)."""
        switches = {k: theme.switch(label, value=pol[k]) for k, label in choices.SEARCH_KINDS}

        def pick(options, current):  # (label -> value, and its selection)
            by_label = {label: v for v, label in options}
            got = theme.selection(list(by_label))
            got.value = next((label for v, label in options if v == current), options[0][1])
            return by_label, got

        days, pick_days = pick(choices.SEARCH_DAYS, pol["days"])
        sizes, pick_size = pick(choices.SEARCH_SPACE, pol["max_mb"])
        remotes, pick_remote = pick(choices.search_remotes(hosts), pol["remote"])
        answer = theme.switch(choices.SEARCH_ANSWER, value=pol["answer"])

        async def save(w):
            got = await self.run("Saving", "set_search_policy", self.pid,
                                 *[sw.value for sw in switches.values()],
                                 days[str(pick_days.value)], sizes[str(pick_size.value)],
                                 remotes[str(pick_remote.value)], answer.value)
            if got is not FAILED:
                self.set_status(f"Saved · {choices.size(got['bytes'])}", "ok")

        return col(muted(f"Search on this device · {choices.size(pol['bytes'])}", margin_top=10),
                   *[row(sw) for sw in switches.values()],
                   row(muted("Index", margin_right=M), pick_days, align_items="center"),
                   row(muted("Space", margin_right=M), pick_size, align_items="center"),
                   *([row(muted("Also search on", margin_right=M), pick_remote, align_items="center")]
                     if hosts else []),
                   row(answer),
                   button("Save", save, "quiet", margin_top=4))

    # --- starting a chat ---

    def _back(self, label="← Chat", to=None):
        return row(button(label, to or (lambda w: self.go("messages")), "quiet"), margin_bottom=6)

    async def open_new_chat(self):
        self.msg_view = "new"
        fs = await self.run("Loading", "following", self.pid)
        gs = await self.run("Loading", "groups", self.pid)
        rs = await self.run("Loading", "rooms", self.pid)
        if FAILED in (fs, gs, rs):
            return
        people = col()
        for f in fs:
            people.add(row(avatar(f["name"] or "?"), Text(f["name"] or short_id(f["identity"]), flex=1),
                           button("Message", lambda w, f=f: self.open_chat("person", f["identity"], f["name"]),
                                  "quiet"), margin_bottom=M, align_items="center"))
        if not fs:
            people.add(muted("Follow someone first, under People."))
        start = row()
        if gs["can_create"]:
            start.add(button(f"{LOCK} New group", lambda w: asyncio.ensure_future(self.open_new_group(gs["kind"])),
                             margin_right=M))
        if rs["can_create"]:
            start.add(button(f"{GLOBE} New room", lambda w: self.open_new_room()))
        self.rooms_listed = col()
        self.join_in = toga.TextInput(placeholder="https://…#c1o…", style=Pack(flex=1))
        self.show(col(self.header(), self.nav("messages"), self._back(),
                      card(h2("Message someone"), people),
                      card(h2("Start"), start),
                      card(h2("Rooms"), self.rooms_listed,
                           row(self.join_in, button("Join", self.on_join_room, margin_left=M), margin_top=M,
                               align_items="center"))),
                  "messages")
        if rs["can_create"]:
            await self._listed_loaded()

    async def _listed_loaded(self):
        rooms = await self.run("Loading the rooms", "listed_rooms", self.pid)
        box = self.rooms_listed
        box.clear()
        for x in [] if rooms is FAILED else rooms:
            act = (button("Open", lambda w, x=x: self.open_chat("room", x["id"], x["name"]), "quiet") if x["joined"]
                   else button("Join", lambda w, x=x: asyncio.ensure_future(self._join(x["code"])), "primary"))
            box.add(row(Text(GLOBE, margin_right=8), col(Text(x["name"], style=Pack(font_weight="bold")),
                                                         muted(x["about"][:80]), flex=1), act,
                        margin_bottom=M, align_items="center"))
        if rooms is not FAILED and not rooms:
            box.add(muted("No rooms listed here yet."))

    async def on_join_room(self, widget):
        await self._join(self.join_in.value)

    async def _join(self, code: str):
        out = await self.act("Joining", "join_room", self.pid, code)
        if out is not FAILED:
            await self.run("Reading the room", "sync", self.pid)
            self.open_chat("room", out["id"], "")

    def open_new_room(self):
        self.msg_view = "new"
        self.new_room_name = toga.TextInput()
        self.new_room_about = toga.TextInput()
        self.new_room_listed = theme.switch("List it on this server", value=True)
        self.show(col(self.header(), self.nav("messages"), self._back(),
                      card(h2(f"New room {GLOBE}"), field("Name", self.new_room_name),
                           field("About", self.new_room_about), self.new_room_listed,
                           button("Make the room", self.on_create_room, "primary", margin_top=M))),
                  "messages")

    async def on_create_room(self, widget):
        out = await self.act("Making the room", "create_room", self.pid, self.new_room_name.value,
                             self.new_room_about.value, bool(self.new_room_listed.value))
        if out is not FAILED:
            self.open_chat("room", out["id"], self.new_room_name.value)

    async def open_new_group(self, kind: str = "static"):
        self.msg_view = "new"
        fs = await self.run("Loading", "following", self.pid)
        if fs is FAILED:
            return
        self.new_group_name = toga.TextInput(placeholder="e.g. Book club")
        self.new_group_who = [(f["identity"], theme.switch(f["name"] or short_id(f["identity"]))) for f in fs]
        people = col(*(sw for _, sw in self.new_group_who)) if fs else muted("Follow someone first, under People.")
        self.show(col(self.header(), self.nav("messages"), self._back(),
                      card(h2(f"New group {LOCK}"),
                           hint("It works through your sites alone. Changes made at the same moment by two people "
                                "can conflict, and the later one wins; a sequencer under Devices → Live services "
                                "removes that, and makes larger groups cheaper.") if kind == "static" else None,
                           field("Name", self.new_group_name),
                           h2("Who's in it"), people,
                           button("Create group", self.on_create_group, "primary", margin_top=M))),
                  "messages")

    async def on_create_group(self, widget):
        who = [i for i, sw in self.new_group_who if sw.value]
        out = await self.act("Creating the group", "create_group", self.pid, self.new_group_name.value, who)
        if out is not FAILED:
            self.open_chat("group", out["id"], self.new_group_name.value)

    # --- one screen for a conversation, a group or a room ---

    def open_conversation(self, identity: str, name: str):
        self.open_chat("person", identity, name)

    def open_group(self, gid: str):
        self.open_chat("group", gid, "")

    def open_room(self, rid: str):
        self.open_chat("room", rid, "")

    def open_chat(self, kind: str, cid: str, name: str = ""):
        self.msg_view = "chat"
        self.chat_sig, self.menu_open = None, None
        # ("from": the oldest page shown, its place: None, the newest page only; "older": the page before it)
        self.chat = {"kind": kind, "id": cid, "name": name, "mod": False, "mods": set(), "from": None,
                     "older": None}
        self.chat_title = col(flex=1)
        self.chat_title.add(h2(name or ""))
        self.msg_list = col()
        self.msg_in = theme.text_area(2, placeholder={"person": "Message",
                                                      "group": "Message the group",
                                                      "room": "Say something"}[kind])
        banner, attach = col(), col()
        self._compose_state(cid, self.msg_in, banner, self._chat_loaded)
        self.msg_ctx["attach"] = attach
        space = cid[len("circle-"):] if kind == "group" and cid.startswith("circle-") and \
            any(x["id"] == cid[len("circle-"):] for x in self.spaces) else None
        if space is not None:
            self.space = space
        back = (lambda w: self.to_space(space)) if space else (lambda w: self.go("messages"))
        head = row(button("←", back, "quiet"), self.chat_title,
                   button("ⓘ", lambda w: asyncio.ensure_future(self.open_info()), "quiet"),
                   margin_bottom=6, align_items="center")
        self.show(col(self.header(), self.nav("messages"),
                      card(head, self.msg_list, banner, self.msg_in, attach,
                           row(button("Add images", lambda w: self._attach(w, self.msg_ctx["images"], attach), "quiet"),
                               spacer(), button("Refresh", self.on_chat_refresh, "quiet"),
                               button("Send", self.on_send_message, "primary"), margin_top=M))),
                  "messages")
        asyncio.ensure_future(self._chat_loaded())

    async def _earlier(self):
        """The page before the oldest shown, above it (and kept as new messages come)."""
        kind, cid, before = self.chat["kind"], self.chat["id"], self.chat.get("older")
        if not before:
            return
        method = {"person": "conversation_page", "group": "group", "room": "room"}[kind]
        got = await self.run("Loading", method, self.pid, cid, CHAT_PAGE, before)
        if got is FAILED or got.get("from") is None:
            return
        self.chat["from"] = got["from"]
        await self._chat_loaded()

    def _title(self, name: str, private: bool, sub: str):
        self.chat["name"] = name
        self.chat_title.clear()
        self.chat_title.add(h2(f"{name} {LOCK if private else GLOBE}"), muted(sub))

    async def _chat_loaded(self):
        kind, cid = self.chat["kind"], self.chat["id"]
        page = (SHOWN_MAX, None, self.chat["from"]) if self.chat["from"] else (CHAT_PAGE,)
        if kind == "person":
            got = await self.run("Loading", "conversation_page", self.pid, cid, *page)
            if got is FAILED:
                return
            ms, self.chat["older"] = got["messages"], got.get("older")
            self._title(self.chat["name"] or short_id(cid), True, "end-to-end encrypted")
            for m in ms:
                via = m.get("via", "")
                m["how"] = " · by inbox" if via == "inbox" else (
                    " · published: their inbox was unreachable" if "unreachable" in via else
                    " · waiting for their inbox" if via.startswith("waiting") else "")
                m["from"] = "me" if m.get("mine") else cid
            self._thread(ms, names=False)
            await self._health(cid)
            if ms:
                await self.run("Saving", "mark_read", self.pid, cid)
        elif kind == "group":
            g = await self.run("Loading", "group", self.pid, cid, *page)
            if g is FAILED:
                return self.go("messages")
            self.chat["older"] = g.get("older")
            self._title(g["name"] or "Unnamed group", True, f"{len(g['members'])} in the group · " + ", ".join(
                "You" if m["me"] else (m["name"] or short_id(m["identity"])) for m in g["members"]))
            self._thread(g["messages"], names=True)
            if not g.get("space"):
                await self._health(cid)
            await self.run("Saving", "mark_read", self.pid, cid)
        else:
            r = await self.run("Loading", "room", self.pid, cid, *page)
            if r is FAILED:
                return self.go("messages")
            self.chat["older"] = r.get("older")
            if not r["ready"]:
                self._title(self.chat["name"] or "A room", False, "reading…")
                self.msg_list.clear()
                return
            self.chat.update(mod=r["mod"], mine=r["mine"], owner=r["owner"],
                             mods={x["identity"] for x in r["mods"]} | {r["owner"]})
            self._title(r["name"], False, r["about"] or "anyone can read it")
            for m in r["messages"]:
                m.update(ref=m["id"], deleted=False)
            self._thread(r["messages"], names=True)
            await self.run("Saving", "mark_room_read", self.pid, cid)

    async def _health(self, cid: str):
        """Under the title, when this device can't read everything here: what, and a button
        that asks again now."""
        h = await self.run("Loading", "chat_health", self.pid, cid)
        if h is FAILED or h["state"] == "ok":
            return
        n = h["unopened"]
        text = {"stuck": "This device can't read new messages here yet", "catching-up": "Catching up",
                "waiting": f"{n} message{'s' if n != 1 else ''} not opened yet"}[h["state"]]

        async def fix():
            if await self.run("Asking", "fix_chat", self.pid, cid) is not FAILED:
                self.set_status("Asked again.")
                self.publish_soon()

        parts = [muted(text, flex=1)]
        if h["state"] != "catching-up":
            parts.append(button("Ask again", lambda w: asyncio.ensure_future(fix()), "quiet"))
        self.chat_title.add(row(*parts, align_items="center"))

    async def _dismiss(self, mid: str):
        if await self.run("Saving", "dismiss_unopened", self.pid, mid) is not FAILED:
            self.chat_sig = None
            await self._chat_loaded()

    def _thread(self, msgs: list[dict], names: bool):
        """Day separators; in groups and rooms, a sender's name once per run of
        their messages. Redrawn only when something changed; follows the
        newest message if you were there (or it's the first look)."""
        sig = repr((msgs, self.chat.get("mod"), self.chat.get("older")))
        if sig == self.chat_sig:
            return
        end = self.chat_sig is None or self._near_end()
        self.chat_sig, self.menu_open = sig, None
        box = self.msg_list
        box.clear()
        if self.chat.get("older"):
            box.add(row(spacer(), button("Earlier messages", lambda w: asyncio.ensure_future(self._earlier()),
                                         "quiet"), spacer(), margin_bottom=4))
        day, prev = None, None
        for m in msgs:
            d = time.strftime("%Y-%m-%d", time.localtime((m.get("at") or 0) / 1000))
            if d != day:
                day, prev = d, None
                box.add(row(spacer(), muted(_day(m.get("at") or 0)), spacer(), margin_top=6, margin_bottom=4))
            if "notice" in m:
                note = muted(f"{m['notice']} · {when(m['at'])}", margin_bottom=6)
                if m.get("unopened"):
                    note = row(muted(f"{m['notice']} · {when(m['at'])}", flex=1), button("Dismiss", lambda w, i=m["id"]: asyncio.ensure_future(self._dismiss(i)),
                                            "quiet"), align_items="center")
                box.add(note)
                prev = None
                continue
            who = "You" if m["mine"] else (m.get("name") or short_id(m.get("from") or "") or "")
            run = prev is not None and prev.get("from") == m.get("from") and \
                (m.get("at") or 0) - (prev.get("at") or 0) < RUN_MS
            if names and not m["mine"] and not run:
                box.add(muted(who, margin_top=4))
            box.add(self.message_widget(m, who))
            prev = m
        if not any("notice" not in m for m in msgs):
            box.add(muted("No messages yet.", margin_bottom=8))
        if end:
            asyncio.ensure_future(self._to_end())

    async def on_chat_refresh(self, widget):
        if await self.run("Fetching", "sync", self.pid) is not FAILED:
            self.publish_soon()
        await self._chat_loaded()

    # (reply, react, edit, delete -- and, in rooms, moderators' hide and ban; design C.V, C.O)

    def _compose_state(self, conv: str, entry, banner, reload):
        self.msg_ctx = {"conv": conv, "entry": entry, "banner": banner, "reload": reload, "reply": None,
                        "edit": None, "images": []}

    def _set_compose(self, reply=None, edit=None):
        ctx = self.msg_ctx
        ctx["reply"], ctx["edit"] = reply, edit
        ctx["banner"].clear()
        if reply or edit:
            what = (f"Replying to {reply.get('who')}: {reply['text'][:60]}" if reply else "Editing your message")
            ctx["banner"].add(row(muted(what, flex=1), button("✕", lambda w: self._set_compose(), "quiet"),
                                  align_items="center"))
        if edit:
            ctx["entry"].value = edit["text"]
        elif not reply:
            ctx["entry"].value = ""

    async def _op(self, doing: str, op: str, *args):
        """A message operation for the open chat: "send", "react", "edit", "delete"."""
        kind, cid = self.chat["kind"], self.chat["id"]
        if kind == "room":
            method, args = {"send": ("say", (cid, *args)), "react": ("room_react", (cid, *args)),
                            "edit": ("room_edit", args), "delete": ("room_delete", args)}[op]
        else:
            method = {"send": "send_message" if kind == "person" else "send_group", "react": "react_message",
                      "edit": "edit_message", "delete": "delete_message"}[op]
            args = (cid, *args)
        out = await self.act(doing, method, self.pid, *args)
        if out is not FAILED:
            await self.msg_ctx["reload"]()
        return out

    async def on_send_message(self, widget):
        """Send (or save an edit). What's sent shows at once, as "sending…"."""
        ctx = self.msg_ctx
        text = ctx["entry"].value
        if ctx["edit"]:
            if await self._op("Saving", "edit", ctx["edit"]["ref"], text) is not FAILED:
                self._set_compose()
            return
        import base64

        reply = ctx["reply"]["ref"] if ctx["reply"] else None
        imgs = list(ctx["images"])
        if not text.strip() and not imgs:
            return
        images = [{"data": base64.b64encode(i["data"]).decode(), "alt": i["alt"].value.strip()} for i in imgs]
        pending = col(Text(text.strip() or "🖼"), muted("sending…"), margin_bottom=8)
        theme.add_class(pending, "c-msg-mine")
        self.msg_list.add(pending)
        self._set_compose()
        ctx["images"].clear()
        ctx["attach"].clear()
        asyncio.ensure_future(self._to_end())
        if await self._op("Sending", "send", text, reply, images) is FAILED:
            ctx["entry"].value = text
            ctx["images"].extend(imgs)
            self.attach_to = (ctx["images"], ctx["attach"])
            self._show_attachments()
            if pending in self.msg_list.children:
                self.msg_list.remove(pending)

    async def _message_image(self, holder, conv: str, ref: str, i: int, alt: str):
        import base64

        key = f"msg:{conv}:{ref}:{i}"
        data = self.blobs.get(key)
        if data is None:
            got = await self.run("Loading", "message_image", self.pid, conv, ref, i)
            if got is FAILED or not got:
                return
            data = self.blobs[key] = base64.b64decode(got["data"])
        w = theme.picture(data, alt, max_width=280, on_zoom=self.zoom)
        if w is not None:
            holder.add(w)

    async def _msg_react(self, ref, key, on):
        await self._op("Saving", "react", ref, key, on)

    def message_widget(self, m: dict, who: str):
        body = col(flex=1)
        if m.get("reply"):
            r = m["reply"]
            body.add(muted(f"↪ {r['name'] or 'someone'}: {r['text'][:80]}"))
        if m["deleted"]:
            body.add(muted("Message deleted"))
        else:
            if m["text"]:
                body.add(Text(m["text"]))
            ref = m.get("ref") or m.get("id")
            for i, img in enumerate(m.get("images") or []):
                holder = col(margin_top=4)
                body.add(holder)
                asyncio.ensure_future(self._message_image(holder, self.chat["id"], ref, i, img.get("alt") or ""))
            if m.get("link"):
                body.add(self.card_widget(m["link"], nested=True))
        mine = {k for k, r in m["reactions"].items() if r["mine"]}
        if m["reactions"]:
            body.add(row(*[button(f"{k} {r['n']}" + (" ✓" if r["mine"] else ""), lambda w, k=k: asyncio.ensure_future(
                self._msg_react(m["ref"], k, k not in mine)), "quiet") for k, r in m["reactions"].items()]))
        acts = row()
        meta = row(muted(time.strftime("%H:%M", time.localtime((m.get("at") or 0) / 1000))
                         + (" · edited" if m.get("edited") and not m["deleted"] else "")
                         + (" · hidden by a moderator" if m.get("hidden") else "") + m.get("how", ""), flex=1),
                   align_items="center")
        if not m["deleted"] and m.get("ref"):
            meta.add(button("…", lambda w: self._msg_menu(acts, m, who), "quiet"))
        body.add(meta, acts)
        line = col(body, margin_bottom=8)
        theme.add_class(line, "c-msg-mine" if m["mine"] else "c-msg")
        return line

    def _close_menu(self, acts):
        acts.clear()
        self.menu_open = None
        if self.live_stale:
            asyncio.ensure_future(self.refresh_chat())

    def _msg_menu(self, acts, m: dict, who: str):
        """A message's actions, under it (pressing "…" again closes them)."""
        if acts.children:
            return self._close_menu(acts)
        if self.menu_open is not None and self.menu_open is not acts:
            self.menu_open.clear()
        self.menu_open = acts

        async def cancel():
            self._close_menu(acts)
        acts.add(button("Reply", lambda w: (self._close_menu(acts),
                                            self._set_compose(reply={**m, "who": who or "them"})), "quiet"),
                 button("React", lambda w: self._pick_reaction(acts, lambda k: self._msg_react(m["ref"], k, True),
                                                               cancel), "quiet"))
        if m["mine"]:
            acts.add(button("Edit", lambda w: (self._close_menu(acts), self._set_compose(edit=m)), "quiet"),
                     button("Delete", lambda w: self._msg_delete_prompt(acts, m), "quiet"))
        c = self.chat
        if c["kind"] == "room" and c.get("mod"):
            acts.add(button("Unhide" if m.get("hidden") else "Hide", lambda w: asyncio.ensure_future(self._room_mod(
                "Saving", "room_hide", m["ref"], not m.get("hidden"))), "quiet"))
            if not m["mine"] and m["from"] != c.get("owner") and (c.get("mine") or m["from"] not in c["mods"]):
                acts.add(button(f"Ban {who}", lambda w: asyncio.ensure_future(self._room_mod(
                    "Banning", "room_ban", m["from"], True)), "quiet"))

    async def _room_mod(self, doing: str, op: str, what: str, on: bool):
        if await self.act(doing, op, self.pid, self.chat["id"], what, on) is not FAILED:
            if self.msg_view == "chat":
                await self._chat_loaded()
            else:
                await self.open_info()

    def _msg_delete_prompt(self, acts, m):
        async def really(w):
            await self._op("Deleting", "delete", m["ref"])

        self.confirm(acts, "Delete", really, lambda w: self._close_menu(acts),
                     muted("Delete for everyone? Their apps remove it, but a copy can't be taken back.", flex=1))

    # --- about a chat: who's in it, its address, moderation, leaving ---

    async def open_info(self):
        self.msg_view = "info"
        kind, cid = self.chat["kind"], self.chat["id"]
        self.info_box = col()
        self.show(col(self.header(), self.nav("messages"),
                      self._back("← Back", lambda w: self.open_chat(kind, cid, self.chat["name"])),
                      card(self.info_box)), "messages")
        box = self.info_box
        if kind == "person":
            dv = await self.run("Loading", "delivery", self.pid, cid)
            box.add(h2(f"{self.chat['name'] or short_id(cid)} {LOCK}"), Text(cid, "c-mono", margin_bottom=8))
            if dv is not FAILED and dv["inbox"]:
                sw = theme.switch("Only by their inbox, never published", value=dv["mode"] == "required")
                sw.on_change = self.on_delivery
                box.add(sw, muted("They have an inbox: messages go there and aren't published. If it's "
                                  "unreachable, they wait and are tried again, then published after 10 minutes "
                                  "unless this is on."))
        elif kind == "group":
            g = await self.run("Loading", "group", self.pid, cid)
            if g is not FAILED:
                await self._group_info(g)
        else:
            r = await self.run("Loading", "room", self.pid, cid)
            if r is not FAILED:
                self._room_info(r)

    async def on_delivery(self, widget):
        await self.run("Saving", "set_delivery", self.pid, self.chat["id"], "required" if widget.value else "live")

    async def _group_info(self, g: dict):
        box = self.info_box
        box.add(h2(f"{g['name'] or 'Unnamed group'} {LOCK}"), muted(f"{len(g['members'])} in the group",
                                                                   margin_bottom=6))
        self.grp_members = col()
        for m in g["members"]:
            line = row(avatar(m["name"] or "?"), Text("You" if m["me"] else (m["name"] or short_id(m["identity"])),
                                                      flex=1), margin_bottom=M, align_items="center")
            if not m["me"]:
                line.add(button("Remove", lambda w, i=m["identity"]: asyncio.ensure_future(
                    self._group_change("Removing", "group_remove", i)), "quiet"))
            self.grp_members.add(line)
        box.add(self.grp_members)
        fs = await self.run("Loading", "following", self.pid)
        inside = {m["identity"] for m in g["members"]}
        others = [f for f in ([] if fs is FAILED else fs) if f["identity"] not in inside]
        if others:
            names = [f["name"] or short_id(f["identity"]) for f in others]
            pick = theme.selection(names)
            box.add(row(pick, button("Add", lambda w: asyncio.ensure_future(self._group_change(
                "Adding", "group_add", others[names.index(str(pick.value))]["identity"])), margin_left=M),
                margin_top=M, align_items="center"))
        if g.get("code"):
            box.add(muted(f"Group code: {g['code']}. Everyone in the group sees the same code; if someone's "
                          "differs, the group's sequencer may be showing you different versions of it.",
                          margin_top=10, margin_bottom=M))
        leave = row(button("Leave group…", lambda w: self._leave_prompt(leave, "group"), "danger"), margin_top=M)
        box.add(leave)

    def _room_info(self, r: dict):
        box = self.info_box
        box.add(h2(f"{r['name'] or 'A room'} {GLOBE}"))
        if r["about"]:
            box.add(Text(r["about"], margin_bottom=6))
        box.add(muted("Its address"), Text(r["code"], "c-mono", margin_bottom=8))
        if r["mod"]:
            box.add(h2("Moderators"))
            for x in r["mods"]:
                line = row(Text(x["name"] or short_id(x["identity"]), flex=1), align_items="center",
                           margin_bottom=M)
                if r["mine"]:
                    line.add(button("Remove", lambda w, i=x["identity"]: asyncio.ensure_future(self._room_mod(
                        "Saving", "room_mod", i, False)), "quiet"))
                box.add(line)
            if not r["mods"]:
                box.add(muted("Just the owner."))
            if r["mine"] and r["people"]:
                names = [x["name"] or short_id(x["identity"]) for x in r["people"]]
                pick = theme.selection(names)
                box.add(row(pick, button("Make moderator", lambda w: asyncio.ensure_future(self._room_mod(
                    "Saving", "room_mod", r["people"][names.index(str(pick.value))]["identity"], True)),
                    margin_left=M), margin_top=M, align_items="center"))
            box.add(h2("Banned"))
            for x in r["banned"]:
                box.add(row(Text(x["name"] or short_id(x["identity"]), flex=1),
                            button("Unban", lambda w, i=x["identity"]: asyncio.ensure_future(self._room_mod(
                                "Saving", "room_ban", i, False)), "quiet"), align_items="center", margin_bottom=M))
            if not r["banned"]:
                box.add(muted("No one."))
        leave = row(button("Leave room…", lambda w: self._leave_prompt(leave, "room"), "danger"), margin_top=10)
        box.add(leave)

    def _leave_prompt(self, line, kind: str):
        async def really(w):
            if await self.run("Leaving", "leave_group" if kind == "group" else "leave_room", self.pid,
                              self.chat["id"]) is not FAILED:
                self.set_status(f"You left the {kind}.", "ok")
                self.go("messages")
        self.confirm(line, "Leave it", really, lambda w: asyncio.ensure_future(self.open_info()))
        if kind == "group":
            self.set_status("Leaving takes all your devices out of the group; someone still in it has to add you "
                            "to come back.")

    async def _group_change(self, doing: str, op: str, identity: str):
        if await self.act(doing, op, self.pid, self.chat["id"], identity) is not FAILED:
            await self.open_info()

    # --- Devices ------------------------------------------------------------------------

    def view_devices(self):
        self.grant_in = theme.text_area(3, placeholder="request from the new device")
        self.grant_trust = toga.Selection(items=list(DEVICE_TRUST), value=DEVICE_TRUST_DEFAULT)
        self.grant_history = theme.switch("Give it this device's message history")
        self.grant_out = col()
        self.cert_in = toga.TextInput(placeholder="admin certificate")
        self.recovery_in = toga.PasswordInput(placeholder="64 hexadecimal characters")
        self.device_box = col()
        self.storage_box = col()
        self.services_box = col()
        self.backup_box = col()
        self.backup_in = toga.PasswordInput(placeholder="64 hexadecimal characters")
        asyncio.ensure_future(self._devices_loaded())
        asyncio.ensure_future(self._storage_loaded())
        asyncio.ensure_future(self._services_loaded())
        asyncio.ensure_future(self._backup_loaded())
        self.pair_box = col()
        return col(
            card(h2("Add a device"),
                 muted("Make a code here and paste it into the new device's setup, under “Join my identity from "
                       "another device”. Its request comes back here to grant.", margin_bottom=10),
                 field("How much do you trust it?", self.grant_trust), row(self.grant_history, margin_bottom=M),
                 button("Make a code", self.on_make_code, "primary"), self.pair_box,
                 h2("Or paste a request"),
                 muted("From a new device set up without a code.", margin_bottom=8),
                 self.grant_in, button("Grant", self.on_grant, margin_top=M), self.grant_out),
            card(h2("Admin certificate"),
                 muted("If another device granted this one as an admin, paste the certificate it showed.",
                       margin_bottom=10),
                 self.cert_in, button("Install", self.on_install, margin_top=M)),
            card(h2("Your devices"), self.device_box),
            card(h2("Kept on this device"), self.storage_box),
            card(h2("Live services"), self.services_box),
            card(h2("Box backup key"),
                 muted("Your follows, mutes, drafts and backed-up messages are sealed so only your devices can "
                       "read them. If every device is lost, the recovery key gets your identity back but not "
                       "those, unless you keep a box backup key too. It can't control your identity; keep it "
                       "apart from the recovery key.", margin_bottom=10),
                 self.backup_box,
                 field("Box backup key", self.backup_in, "To read your box again on a device that took over."),
                 button("Restore my box", self.on_restore_box, margin_top=M)),
            card(h2("Lost the device you started on?"),
                 muted("The device you created this identity on holds its controller key. If it's lost or "
                       "stolen, your recovery key makes this device the controller instead: every other "
                       "device is cut off after what it already published, and has to be granted again.",
                       margin_bottom=10),
                 field("Recovery key", self.recovery_in),
                 button("Make this device the controller", self.on_replace_controller, "danger")),
        )

    async def _services_loaded(self):
        sv = await self.run("Loading", "services", self.pid)
        box = self.services_box
        box.clear()
        if sv is FAILED:
            return
        box.add(muted("Optional servers that add what static hosting can't: an inbox delivers messages "
                      "without publishing them and lets people you don't follow write to you; a prekey "
                      "service gives first messages full forward secrecy. Without them, messages are "
                      "published, sealed.", margin_bottom=8))
        for s in sv["services"]:
            box.add(row(col(Text(s["kind"].title(), style=Pack(font_weight="bold")), muted(s["url"]), flex=1),
                        button("Remove", lambda w, s=s: asyncio.ensure_future(self._set_services(
                            [x for x in sv["services"] if x is not s])), "quiet") if sv["admin"] else None,
                        align_items="center", margin_bottom=M))
        if sv["admin"]:
            self.svc_kind = theme.selection(["inbox", "prekeys", "sequencer"])
            self.svc_url = toga.TextInput(placeholder="https://inbox.you.example/")
            self.svc_key = toga.TextInput(placeholder="the key it printed when it started")
            box.add(field("Kind", self.svc_kind), field("Address", self.svc_url), field("Service key", self.svc_key),
                    button("Add service", lambda w: asyncio.ensure_future(self._set_services(
                        [*sv["services"], {"kind": str(self.svc_kind.value), "url": self.svc_url.value,
                                           "key": self.svc_key.value}])), margin_top=M))
        pu = sv.get("push")
        box.add(h2("Wake-ups"), muted("A push service wakes this device when something new is for you, "
                                      "instead of it checking every few minutes. Anyone's will do: it learns "
                                      "only when this device is woken. "
                                      + (f"Using {pu['url']}." if pu else "None set: this device polls."),
                                      margin_bottom=8))
        self.push_url = toga.TextInput(placeholder="https://push.example/push/")
        self.push_key = toga.TextInput(placeholder="its key")
        box.add(field("Address", self.push_url), field("Key", self.push_key),
                row(button("Use it", lambda w_: asyncio.ensure_future(self._set_push(self.push_url.value,
                                                                                     self.push_key.value)), "quiet"),
                    button("None", lambda w_: asyncio.ensure_future(self._set_push(None, None)), "quiet"),
                    margin_top=M))
        w = sv["witnesses"]
        box.add(h2("Witnesses"), muted("Yours, for following someone new: they check the identity you fetched "
                                       "is the one everyone sees. " + (f"{len(w['list'])} set, {w['k']} must agree."
                                                                      if w["list"] else "None set."),
                                       margin_bottom=8))
        self.wit_url = toga.TextInput(placeholder="https://witness.example/")
        self.wit_key = toga.TextInput(placeholder="its key")
        box.add(field("Address", self.wit_url), field("Key", self.wit_key),
                row(button("Add witness", lambda w_: asyncio.ensure_future(self._set_witnesses(
                    [*w["list"], {"url": self.wit_url.value, "key": self.wit_key.value}], w["k"])), "quiet"),
                    button("Clear", lambda w_: asyncio.ensure_future(self._set_witnesses([], 1)), "quiet"),
                    margin_top=M))

    async def _backup_loaded(self):
        bk = await self.run("Loading", "box_backup", self.pid)
        self.backup_box.clear()
        if bk is FAILED:
            return
        self.backup_box.add(muted("Set up." if bk["set"] else "Not set up.", margin_bottom=M),
                            button("Make a new box backup key" if bk["set"] else "Make a box backup key",
                                   self.on_set_box_backup, margin_bottom=M))

    async def on_set_box_backup(self, widget):
        out = await self.run("Making a box backup key", "set_box_backup", self.pid)
        if out is FAILED:
            return
        self.publish_soon()
        self.show(col(
            title("Your box backup key"),
            card(Text("With this key, a device that took over after every device was lost can read your box "
                      "again. Write it down and keep it offline, apart from your recovery key. It isn't stored "
                      "on this device and can't be shown again; any earlier box backup key works no more.",
                      style=Pack(margin_bottom=10)),
                 readonly(out["key"], multiline=True),
                 button("I've written it down", lambda w: self.go("devices"), "primary", margin_top=12)),
        ), "recovery")

    async def on_restore_box(self, widget):
        out = await self.run("Restoring the box", "restore_box", self.pid, self.backup_in.value)
        if out is not FAILED:
            self.backup_in.value = ""
            self.publish_soon()
            self.set_status(f"Box restored: {out['keys']} key(s), {out['messages']} message(s) of history.")
            await self._backup_loaded()

    async def _set_services(self, services):
        if await self.act("Saving", "set_services", self.pid, services) is not FAILED:
            await self._services_loaded()

    async def _set_push(self, url, key):
        if await self.run("Saving", "set_push", self.pid, url, key) is not FAILED:
            await self._services_loaded()

    async def _set_witnesses(self, ws, k):
        if await self.run("Saving", "set_witnesses", self.pid, ws, min(max(1, k), max(1, len(ws)))) is not FAILED:
            await self._services_loaded()

    async def _devices_loaded(self):
        who = await self.run("Loading", "whoami", self.pid)
        devs = await self.run("Loading", "devices", self.pid)
        if FAILED in (who, devs):
            return
        self.device_box.clear()
        for d in devs:
            if d["this"]:
                roles = ["writes"] + (["publishes"] if who["publisher"] else []) + (["admin"] if who["admin"] else [])
                state = "this device · " + ", ".join(roles)
            elif not d["active"]:
                state = "revoked"
            else:
                state = "publishes" if d["publisher"] else "writes"
            if d["active"] and not d["box"]:
                state += " · posts only"
            line = row(col(Text(d["label"] or "device", style=Pack(font_weight="bold")),
                           muted(f"added {when(d['at'])} · {state}" if d["at"] else state), flex=1),
                       align_items="center", margin_bottom=M)
            if who["admin"] and d["active"] and not d["this"]:
                line.add(button("Posts only" if d["box"] else "Trust with messages", self._trust(d), "quiet"))
                line.add(button("Revoke…", self._revoke_prompt(line, d), "quiet"))
            self.device_box.add(line)
        if not who["admin"]:
            self.device_box.add(hint("Only an admin device can revoke devices."))

    async def _storage_loaded(self):
        """What this device keeps, by kind (`coulomb.keep`): its own choice."""
        got = await self.run("Loading", "storage", self.pid)
        if got is FAILED:
            return
        self.storage_box.clear()
        for kind, label in choices.KEEP_KINDS:
            lim, used = got["policy"][kind], got["bytes"][kind]
            days = {lab: v for v, lab in choices.KEEP_DAYS}
            pick_days = theme.selection(list(days))
            pick_days.value = next((lab for v, lab in choices.KEEP_DAYS if v == lim["days"]), choices.KEEP_DAYS[0][1])
            line = row(muted(label + (f" · {choices.size(used)}" if used is not None else ""), flex=1),
                       pick_days, align_items="center", margin_bottom=M)
            space = None
            if kind != "public_text":  # (read as a window of days)
                space = {lab: v for v, lab in choices.KEEP_SPACE}
                pick_space = theme.selection(list(space))
                pick_space.value = next((lab for v, lab in choices.KEEP_SPACE if v == lim["mb"]),
                                        choices.KEEP_SPACE[0][1])
                line.add(pick_space)
            else:
                pick_space = None

            async def save(w, kind=kind, pick_days=pick_days, pick_space=pick_space, days=days, space=space):
                mb = space[str(pick_space.value)] if pick_space is not None else None
                if await self.run("Saving", "set_storage", self.pid, kind, days[str(pick_days.value)], mb) \
                        is not FAILED:
                    await self._storage_loaded()

            pick_days.on_change = lambda w, save=save: asyncio.ensure_future(save(w))
            if pick_space is not None:
                pick_space.on_change = lambda w, save=save: asyncio.ensure_future(save(w))
            self.storage_box.add(line)

    def _trust(self, d):
        async def change(widget):
            if await self.act("Saving", "set_device_box", self.pid, d["wid"], not d["box"]) is not FAILED:
                await self._devices_loaded()
        return change

    def _revoke_prompt(self, line, d):
        def ask(widget):
            async def really(w):
                if await self.act("Revoking", "revoke_device", self.pid, d["wid"]) is not FAILED:
                    self.set_status(f"Revoked “{d['label']}”. It's published with your next sync.", "ok")
                    await self._devices_loaded()
            line.remove(widget)
            line.add(button("Revoke it", really, "danger"),
                     button("Cancel", lambda w: asyncio.ensure_future(self._devices_loaded()), "quiet"))
            self.set_status(f"Revoking “{d['label']}” stops it from posting or publishing; what it already "
                            "published stays.")
        return ask

    async def on_replace_controller(self, widget):
        out = await self.act("Recovering", "replace_controller", self.pid, self.recovery_in.value)
        if out is not FAILED:
            self.recovery_in.value = ""
            self.show_recovery(out["recovery"], replaced=True)

    async def on_make_code(self, widget):
        admin, box = DEVICE_TRUST[self.grant_trust.value]
        made = await self.run("Making a code", "add_device_code", self.pid, admin, self.grant_history.value, box)
        if made is FAILED:
            return
        self.pair_box.clear()
        self.pair_requests = col()
        from . import qr

        matrix = qr.encode(made["code"].upper())
        side = (len(matrix) + 8) * 4  # (4 pixels a module, a 4-module quiet zone)
        picture = toga.ImageView(toga.Image(src=qr.png(matrix, scale=4)),
                                 style=Pack(width=side, height=side, margin_top=8))
        self.pair_box.add(
            muted("Paste this into the new device. It works once, for an hour. It holds what the device needs "
                  "to publish your site, such as a token: keep it to yourself.", margin_top=10),
            picture,
            muted("On the new device's setup, choose Scan the code and point it here. Or copy the text:"),
            readonly(made["code"], multiline=True),
            muted("Waiting for the new device's request…" if made["inbox"] else
                  "Your identity has no inbox, so the new device shows its request: paste it below.",
                  margin_top=8),
            self.pair_requests)
        if made["inbox"]:
            asyncio.ensure_future(self._watch_pairing(self.pid, made["id"]))

    async def _watch_pairing(self, pid, pair_id):
        """While Devices shows, look for the new device's request every few seconds."""
        shown: set[str] = set()
        while self.screen == "devices" and self.pid == pid:
            try:
                reqs = await self.call("device_requests", pid)
            except Exception:  # noqa: BLE001 -- offline: try again
                reqs = []
            for r in reqs:
                if r["id"] != pair_id or r["request"] in shown:
                    continue
                shown.add(r["request"])
                self.pair_requests.add(card(
                    Text(f"“{r['label']}” wants to join", style=Pack(font_weight="bold")),
                    muted("Grant it only if the new device shows this check:"),
                    self.check_display(r["words"], r.get("emoji")),
                    button("Grant", lambda w, r=r: asyncio.ensure_future(self._approve(r)), "primary")))
            await asyncio.sleep(4)

    async def _approve(self, r):
        out = await self.run("Granting", "approve_device", self.pid, r["id"], r["request"])
        if out is FAILED:
            return
        self.pair_box.clear()
        self.pair_box.add(Text(f"Granted “{out['label']}”. The new device continues by itself once this is "
                               "published.", style=Pack(margin_top=10)))
        if out["cert"]:
            self.pair_box.add(muted("Admin certificate for the new device (Devices → Admin certificate):",
                                    margin_top=8), readonly(out["cert"], multiline=True))
        self.publish_soon(reset=True)
        await self._devices_loaded()

    async def on_grant(self, widget):
        info = await self.run("Reading", "inspect_request", self.pid, self.grant_in.value)
        if info is FAILED:
            return
        self.grant_out.clear()
        self.grant_out.add(
            Text(f"“{info['label']}”: grant it only if the new device shows this check:", style=Pack(margin_top=10)),
            self.check_display(info["words"], info.get("emoji")),
            button("Grant", self.on_grant_confirmed, "primary"))

    async def on_grant_confirmed(self, widget):
        admin, box = DEVICE_TRUST[self.grant_trust.value]
        cert = await self.act("Granting", "grant", self.pid, self.grant_in.value, admin, self.grant_history.value,
                              box)
        if cert is not FAILED:
            self.grant_in.value = ""
            self.grant_out.clear()
            self.grant_out.add(Text("Granted. It's published with your next sync; then choose Check again on "
                                    "the new device.", style=Pack(margin_top=10)))
            if cert:
                self.grant_out.add(muted("Admin certificate for the new device (Devices → Admin certificate):",
                                         margin_top=8), readonly(cert, multiline=True))

    async def on_install(self, widget):
        if await self.run("Installing", "install_admin", self.pid, self.cert_in.value) is not FAILED:
            self.cert_in.value = ""
            self.set_status("This device can now add devices.", "ok")
            await self._devices_loaded()

    # --- Publish ------------------------------------------------------------------------

    def view_publish(self):
        self.loc_list = col()
        self.new_loc = toga.TextInput(placeholder="https://you.example/")
        self.dest_list = col()
        self.dest_summary = muted("")
        kinds = list(FORMS)
        self.add_kind = theme.selection(kinds, self._kind_changed)
        self.add_fields = col()
        self.add_required = theme.switch("Required", value=True)
        self.add_serves = toga.TextInput(placeholder="https://you.example/ (optional)")
        self.add_list = theme.switch("List it as one of your site addresses", value=True,
                                    style=Pack(margin_top=2, margin_bottom=10))
        self._kind_changed(self.add_kind)
        asyncio.ensure_future(self.refresh_destinations())
        return col(
            card(h2("Site addresses"),
                 muted("Where people can read you. Every address serves the same signed site; readers try "
                       "the primary first. Moving? Add the new address, make it primary, then retire the old "
                       "one: it keeps getting updates, so old links still find you, until you remove its "
                       "destination.", margin_bottom=10),
                 self.loc_list,
                 field("Add an address served elsewhere", self.new_loc,
                       "For an address another device or service publishes to. "
                       "To publish to it from here, add a destination below."),
                 button("Add address", self.on_add_location)),
            card(h2("Where your posts go"),
                 muted("Posts are saved on this device first, then published. The home serves your site "
                       "address; mirrors get a copy once the home has it.", margin_bottom=10),
                 self.dest_list, self.dest_summary,
                 button("Publish now", lambda w: self.publish_soon(reset=True), margin_top=M)),
            card(h2("Add a destination"), field("Kind", self.add_kind), self.add_fields,
                 field("Site address it serves", self.add_serves, "Leave empty for a plain copy, such as a backup."),
                 self.add_list,
                 self.add_required,
                 hint("Required: a post counts as published only once it's here too. Optional mirrors are "
                      "best effort."),
                 button("Add", self.on_add_destination, "primary", margin_top=10)),
        )

    def _kind(self) -> str:
        # a new wa-select has no value until the component upgrades: the first item is shown
        return self.add_kind.value or next(iter(FORMS))

    def _kind_changed(self, widget):
        self.add_fields.clear()
        self.add_inputs = {}
        if FORMS[self._kind()][0] == "folder":
            self.add_fields.add(self.folder_field())
            return
        for name, label, kind, help_text in FORMS[self._kind()][1]:
            if kind == "switch":
                w = theme.switch(label, value=False)
                self.add_inputs[name] = w
                self.add_fields.add(col(w, hint(help_text) if help_text else None, margin_bottom=10))
                continue
            w = toga.PasswordInput() if kind == "secret" else toga.TextInput(
                value="gh-pages" if name == "branch" else "")
            self.add_inputs[name] = w
            self.add_fields.add(field(label, w, help_text))

    # --- a folder on this device (setup and Publish) ------------------------------------

    def folder_field(self):
        """Choose a folder: a path (with a picker) natively; in a browser the
        folder picker (File System Access API: Chrome, Edge)."""
        self.picked = None
        self.folder_path = toga.TextInput(placeholder="/home/you/site", style=Pack(flex=1))
        self.folder_label = muted("No folder chosen yet.", margin_top=4)
        self.folder_adopt = theme.switch("Use it even if it already has files", value=False)
        if WEB:
            chooser = col(row(button("Choose folder…", self.on_choose_folder)), self.folder_label)
        else:
            chooser = row(self.folder_path, button("Choose…", self.on_choose_folder, margin_left=M),
                          align_items="center")
        return col(
            field("Folder", chooser, "An empty or new folder is claimed for this identity's site. A "
                                     "folder holding another identity's site is refused."),
            col(self.folder_adopt, hint("Files already there are kept; each is copied to .coulomb-backup "
                                        "before the site first replaces it."), margin_bottom=10),
        )

    def folder_cfg(self) -> dict:
        if WEB:
            if not self.picked:
                raise ValueError("choose a folder first")
            return {"kind": "webdir", "id": self.picked["id"], "folder_name": self.picked["name"],
                    "adopt": self.folder_adopt.value}
        return {"kind": "dir", "path": self.folder_path.value.strip(), "adopt": self.folder_adopt.value}

    async def on_choose_folder(self, widget):
        if WEB:
            return await self._pick_web_folder()
        try:
            path = await self.main_window.dialog(toga.SelectFolderDialog("Folder for your site"))
        except Exception as e:  # noqa: BLE001 -- a backend without folder dialogs: type the path instead
            self.set_status(f"No folder picker here ({e}); type the path.", "err")
            return
        if path:
            self.folder_path.value = str(path)

    async def _pick_web_folder(self):
        from .webfolder import browser_fs, inspect

        fs = browser_fs()
        if not fs.supported():
            self.set_status("This browser can't write to folders on your computer; Chrome and Edge can. "
                            "Your posts are still kept in this browser.", "err")
            return
        dest_id = "d" + os.urandom(5).hex()
        try:
            name = await fs.pick(dest_id)
        except Exception:  # noqa: BLE001 -- the user closed the picker
            return
        info = await inspect(fs, dest_id)
        mine = self.identity()["identity"] if self.pid and self.ov.get("identities") else None
        if info["state"] == "claimed" and info["owner"] != mine:
            await fs.forget(dest_id)
            self.folder_label.text = f"“{name}” holds the site of another identity: choose another folder."
            self.picked = None
            return
        self.picked = {"id": dest_id, "name": str(name)}
        if info["state"] == "occupied":
            more = ", …" if info["more"] else ""
            self.folder_label.text = (f"“{name}” already has files ({', '.join(info['sample'])}{more}). Turn on "
                                      "“Use it even if it already has files” to use it anyway.")
        else:
            self.folder_label.text = f"“{name}”" + (" · your site is already here" if info["state"] == "claimed"
                                                    else " · empty")

    async def refresh_destinations(self):
        st = await self.run("Loading", "status", self.pid)
        locs = await self.run("Loading", "locations", self.pid)
        who = await self.run("Loading", "whoami", self.pid)
        if FAILED in (st, locs, who) or self.screen != "publish":
            return
        self.show_locations(locs, who["admin"])
        self.dest_list.clear()
        for d in st["destinations"]:
            role = "Home" if d["home"] else ("Required mirror" if d["required"] else "Optional mirror")
            if not d["pending"]:
                state, kind = "Up to date", "ok"
            elif d["error"]:
                state = "Offline" if d["error_kind"] == "offline" else "Failed"
                kind = "warn" if d["error_kind"] in ("offline", "waiting", "conflict") else "err"
            else:
                state, kind = "Pending", "warn"
            buttons = []
            if not d["home"]:
                buttons += [button("Make home", self._dest_action(d["id"], {"home": True}), "quiet"),
                            button("Make optional" if d["required"] else "Make required",
                                   self._dest_action(d["id"], {"required": not d["required"]}), "quiet")]
            if d["error_kind"] == "permission":
                buttons.insert(0, button("Allow access", self._allow_folder(d["id"]), "primary"))
            buttons.append(button("Remove", self._dest_remove(d["id"]), "quiet"))
            since = ago(d["last_ok"]) if d.get("last_ok") else None
            when = "" if since is None else ("published just now" if since == "now" else f"published {since} ago")
            serves = next((x["url"] for x in locs if any(y["id"] == d["id"] for y in x["destinations"])), None)
            role += f" · serves {serves}" if serves else " · a copy"
            detail = d["error"] if d["pending"] and d["error"] else when
            self.dest_list.add(col(
                row(col(Text(d["label"], style=Pack(font_weight="bold")), muted(role), flex=1),
                    pill(state, kind), align_items="center"),
                muted(detail) if detail else None,
                row(*buttons, margin_top=4),
                margin_bottom=12,
            ))
        if not st["destinations"]:
            self.dest_list.add(muted("No destination yet: posts stay on this device.", margin_bottom=M))
        self.dest_summary.text = "" if st["published"] else st["summary"]
        self.show_sync(st)

    def show_locations(self, locs: list[dict], admin: bool):
        self.loc_list.clear()
        for x in locs:
            if x["primary"]:
                role = ""  # the pill says it
            elif x["canonical"]:
                role = "Also serves your site"
            else:
                role = "Retired: still updated, so old links find you"
            by = ("served by " + ", ".join(d["label"] for d in x["destinations"]) if x["destinations"]
                  else "not published from this device")
            buttons = []
            if admin and x["canonical"] and not x["primary"]:
                buttons.append(button("Make primary", self._loc_action("set_primary_location", x["url"]), "quiet"))
            if admin and x["canonical"] and len([y for y in locs if y["canonical"]]) > 1:
                buttons.append(button("Retire", self._loc_action("remove_location", x["url"]), "quiet"))
            self.loc_list.add(col(
                row(col(Text(x["url"], style=Pack(font_weight="bold")), muted(f"{role} · {by}" if role else by), flex=1),
                    pill("Primary", "ok") if x["primary"] else None, align_items="center"),
                row(*buttons, margin_top=4) if buttons else None,
                margin_bottom=12))
        if not admin:
            self.loc_list.add(hint("Only an admin device can change your site addresses."))

    def _loc_action(self, method, url):
        async def act(widget):
            if await self.act("Saving", method, self.pid, url) is not FAILED:
                await self.refresh_destinations()
        return act

    async def on_add_location(self, widget):
        if await self.act("Adding", "add_location", self.pid, self.new_loc.value.strip()) is not FAILED:
            self.new_loc.value = ""
            await self.refresh_destinations()

    def _dest_action(self, dest_id, changes):
        async def act(widget):
            if await self.act("Saving", "update_destination", self.pid, dest_id, changes) is not FAILED:
                await self.refresh_destinations()
        return act

    def _allow_folder(self, dest_id):
        async def act(widget):  # a click: the browser may ask the user to allow access again
            from .webfolder import browser_fs

            state = str(await browser_fs().permission(dest_id, True))
            if state == "granted":
                self.publish_soon(reset=True)
            else:
                self.set_status("The browser didn't allow access to the folder." if state != "missing" else
                                "This browser no longer has the folder: remove it and choose it again.", "err")
        return act

    def _dest_remove(self, dest_id):
        async def act(widget):
            if await self.run("Removing", "remove_destination", self.pid, dest_id) is not FAILED:
                await self.refresh_destinations()
        return act

    async def on_add_destination(self, widget):
        serves = self.add_serves.value.strip()
        kind = FORMS[self._kind()][0]
        try:
            fields = self.folder_cfg() if kind == "folder" else {
                "kind": kind, **{k: w.value if isinstance(w, toga.Switch) else w.value.strip()
                                 for k, w in self.add_inputs.items()}}
        except ValueError as e:
            return self.set_status(str(e), "err")
        cfg = {"required": self.add_required.value, "location": serves, "list": bool(serves) and self.add_list.value,
               **fields}
        if await self.act("Adding", "add_destination", self.pid, cfg) is not FAILED:
            self._kind_changed(self.add_kind)
            self.add_serves.value = ""
            await self.refresh_destinations()

    # --- You ----------------------------------------------------------------------------

    def view_you(self):
        me = self.identity()
        self.share_you = col()
        self.remove_box = col()
        self._remove_prompt()
        sec = self.ov.get("security") or {}
        store = {"android-keystore": "the Android Keystore", "ios-keychain": "the iOS Keychain",
                 "keyring": "the system keyring", "passphrase": "your passphrase",
                 "file": "a file on this device, as no keystore was found"}.get(sec.get("store"), sec.get("store", ""))
        asyncio.ensure_future(self._share_card(self.share_you))
        self.prof_name = toga.TextInput(value=me["name"])
        self.prof_bio = theme.text_area(2, placeholder="A line about you")
        self.prof_pic = col()
        self.new_avatar: bytes | None = None
        self.drop_avatar = False
        asyncio.ensure_future(self._profile_loaded())
        profile = card(h2("Profile"),
                       row(self.prof_pic, col(button("Choose picture", self.on_pick_avatar, "quiet"),
                                              button("Remove picture", self.on_drop_avatar, "quiet")),
                           align_items="center", margin_bottom=M),
                       field("Name", self.prof_name), field("Bio", self.prof_bio),
                       button("Save profile", self.on_save_profile, "primary"),
                       hint("Shown on every page of your site. Pictures are stripped of location and camera "
                            "details before they're saved."))
        return col(profile,
            card(row(avatar(me["name"], big=True),
                     col(Text(me["name"] or "Unnamed", "c-h2", style=Pack(font_weight="bold", font_size=16)),
                         muted(f"Keys and tokens protected by {store}."), flex=1),
                     align_items="center", margin_bottom=10),
                 self.share_you),
            *([self._passphrase_card()] if sec.get("store") == "passphrase" else []),
            *([self._message_lock_card(sec)] if sec.get("private") not in (None, "shared") else []),
            self.identities_card(),
            card(h2("Remove from this device"), self.remove_box),
        )

    @staticmethod
    def _lock_label(m: int) -> str:
        if m == 1440:
            return "1 day"
        return f"{m // 60} hour{'s' if m >= 120 else ''}" if m >= 60 else f"{m} minute{'s' if m > 1 else ''}"

    def _message_lock_card(self, sec: dict):
        labels = {self._lock_label(m): m for m in sec["lock_choices"]}
        pick = toga.Selection(items=list(labels), value=self._lock_label(int(sec["lock_minutes"])))

        async def changed(widget):
            await self.run("Saving", "set_private_lock", labels[widget.value])

        pick.on_change = changed
        return card(h2("Messages"), field("Lock after the app is away for", pick))

    def _passphrase_card(self):
        self.old_pass = toga.PasswordInput()
        self.new_pass = toga.PasswordInput(placeholder="at least 8 characters", on_confirm=self.on_change_passphrase)
        return card(h2("Passphrase"), field("Current passphrase", self.old_pass),
                    field("New passphrase", self.new_pass),
                    button("Change passphrase", self.on_change_passphrase, "primary"))

    async def on_change_passphrase(self, widget):
        if len(self.new_pass.value) < 8:
            return self.set_status("Use a passphrase of at least 8 characters.", "err")
        if await self.run("Changing", "change_passphrase", self.old_pass.value, self.new_pass.value) is not FAILED:
            self.old_pass.value = self.new_pass.value = ""
            self.set_status("Passphrase changed.", "ok")

    async def _profile_loaded(self):
        prof = await self.run("Loading", "about", self.pid)
        if prof is FAILED:
            return
        self.prof_bio.value = prof["bio"]
        self._show_avatar(prof["avatar"])

    def _show_avatar(self, oid):
        self.prof_pic.clear()
        if self.new_avatar is not None:
            pic = theme.picture(self.new_avatar, "", avatar_size=56)
            self.prof_pic.add(pic or avatar(self.prof_name.value, big=True))
        elif oid and not self.drop_avatar:
            asyncio.ensure_future(self.load_picture(self.prof_pic, oid, "", avatar_size=56))
        else:
            self.prof_pic.add(avatar(self.prof_name.value, big=True))

    def on_pick_avatar(self, widget):  # not async: a browser's file input needs the click's gesture
        def picked(files):
            if files:
                self.new_avatar, self.drop_avatar = files[0][1], False
                self._show_avatar(None)
        if WEB:
            theme.pick_images(picked)
        else:
            async def native():
                try:
                    p = await self.main_window.dialog(toga.OpenFileDialog(
                        "Profile picture", file_types=["png", "jpg", "jpeg", "gif", "webp"]))
                except Exception as e:  # noqa: BLE001
                    return self.set_status(f"Can't choose files here ({e}).", "err")
                if p:
                    from pathlib import Path

                    picked([(Path(p).name, Path(p).read_bytes())])
            asyncio.ensure_future(native())

    def on_drop_avatar(self, widget):
        self.new_avatar, self.drop_avatar = None, True
        self._show_avatar(None)

    async def on_save_profile(self, widget):
        import base64

        av = base64.b64encode(self.new_avatar).decode() if self.new_avatar is not None else None
        prof = await self.act("Saving", "set_profile", self.pid, self.prof_name.value, self.prof_bio.value, av,
                              self.drop_avatar)
        if prof is not FAILED:
            self.new_avatar, self.drop_avatar = None, False
            await self.reload_overview()
            self.go("you")
            self.set_status("Saved. Your site updates with the next sync.", "ok")

    def identities_card(self):
        others = [i for i in self.ov.get("identities", []) if i["id"] != self.pid]
        rows = [row(avatar(i["name"]),
                    col(Text(i["name"] or "Unnamed", style=Pack(font_weight="bold")),
                        muted(short_id(i["identity"]) + (" · waiting for a grant" if i["state"] == "waiting"
                                                         else "")), flex=1),
                    button("Switch", self._switch(i["id"])), align_items="center", margin_bottom=M)
                for i in others]
        return card(h2("Identities on this device"),
                    *(rows or [muted("Just this one. You can keep several, e.g. a personal and a work "
                                     "identity, each with its own site.", margin_bottom=M)]),
                    button("Add an identity", lambda w: self.show_setup(), margin_top=4))

    def _switch(self, pid):
        async def act(widget):
            self.pid, self.last_status = pid, None
            await self.call("use", pid)
            self.go_identity()
            self.publish_soon()
        return act

    def _remove_prompt(self):
        self.remove_box.clear()
        self.remove_box.add(
            muted("Deletes this identity's keys and posts from this device only. Your site and your other "
                  "devices keep everything.", margin_bottom=10),
            button("Remove…", lambda w: self._remove_confirm(), "danger"))

    def _remove_confirm(self):
        self.confirm(self.remove_box, "Remove from this device", self.on_remove, lambda w: self._remove_prompt(),
                     Text("Really remove it? To get it back here you'll need another device or your recovery key. "
                          "Changes not yet published are lost.", style=Pack(margin_bottom=10)))

    async def on_remove(self, widget):
        if await self.run("Removing", "remove_identity", self.pid) is not FAILED:
            self.pid, self.last_status = None, None
            await self.show_current()


def main():
    return CoulombApp("Coulomb", "org.coulomb.app")
