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
from concurrent.futures import ThreadPoolExecutor

import toga
from toga.style import Pack

from . import choices, theme
from .choices import DEVICE_TRUST, DEVICE_TRUST_DEFAULT
from .screens_chat import ChatScreens
from .screens_microblog import MicroblogScreens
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
from .ui import (
    ACCOUNT,
    AGGREGATE_CHOICES,
    BACKOFF,
    CREATE,
    FAILED,
    FOLDER,
    FORMS,
    INVITE,
    JOIN,
    LATER,
    LIVE,
    POLL,
    RECOVER,
    SPACE,
    VIEWS,
    WEB,
    ago,
    device_label,
    pill_for,
    readonly,
    short_id,
    when,
)

__all__ = ["FAILED", "FOLDER", "LATER", "POLL", "CoulombApp", "main"]

class CoulombApp(ChatScreens, MicroblogScreens, toga.App):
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
        for k in got["kinds"]:
            kind, label = k["name"], k["label"]
            lim, used = got["policy"][kind], got["bytes"][kind]
            days = {lab: v for v, lab in choices.KEEP_DAYS}
            pick_days = theme.selection(list(days))
            pick_days.value = next((lab for v, lab in choices.KEEP_DAYS if v == lim["days"]), choices.KEEP_DAYS[0][1])
            line = row(muted(label + (f" · {choices.size(used)}" if used is not None else ""), flex=1),
                       pick_days, align_items="center", margin_bottom=M)
            space = None
            if k["sizes"]:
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
