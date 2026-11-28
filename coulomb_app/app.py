"""Coulomb microblog app (Toga UI): Android, iOS, desktop and web from one
codebase via Briefcase. All logic lives in `controller.Controller`; this
module lays out screens and calls the controller by method name, never on
the UI thread: natively on one worker thread (SQLite connections belong to
the thread that opened them), in a browser in a Web Worker (`webclient`),
so a publish round never freezes the page."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import toga
from toga.style import Pack

WEB = sys.platform == "emscripten"
M = 8  # margin
FAILED = object()  # run()'s result when the call raised (the message is in the status line)


def col(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="column", **style))


def row(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="row", **style))


def field(label, widget):
    return col(toga.Label(label, style=Pack(margin_bottom=2)), widget, margin_bottom=M)


def gap(**style):
    return Pack(margin_top=M, margin_bottom=M, **style)


def text_area(height: int = 80, **kw):
    """Multi-line text; toga-web has no MultilineTextInput yet, so a
    single-line input there (pasted requests and certs are one line anyway)."""
    if WEB:
        return toga.TextInput(**kw)
    return toga.MultilineTextInput(style=Pack(height=height), **kw)


def ago(ms: int) -> str:
    s = max(0, int(time.time() - ms / 1000))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


class CoulombApp(toga.App):
    def startup(self):
        self.status = toga.Label("", style=Pack(margin=M))
        self.main_window = toga.MainWindow(title=self.formal_name)
        # one root box whose children are swapped per screen (toga-web appends
        # rather than replaces when window content is reassigned)
        self.root = col(margin=M)
        self.main_window.content = toga.ScrollContainer(content=self.root, horizontal=False)
        self.root.add(toga.Label("Loading…"))
        if WEB:
            self.client = None
        else:
            from .controller import Controller

            self.thread = ThreadPoolExecutor(1, thread_name_prefix="coulomb")
            self.ctl = Controller(os.environ.get("COULOMB_APP_DIR") or str(self.paths.data))
        asyncio.ensure_future(self.show_current())
        self.main_window.show()

    # --- plumbing -----------------------------------------------------------------------

    async def call(self, method: str, *args):
        """Run a controller method off the UI thread and return its result."""
        if WEB:
            if self.client is None:
                from .webclient import WorkerClient

                self.client = await WorkerClient.start()
            result = await self.client.call(method, *args)
            if method == "timeline":
                from .models import (
                    Post,  # not .controller: that imports the repo (sqlite3)
                )

                result = [Post(**p) for p in result]
            return result
        return await asyncio.get_running_loop().run_in_executor(self.thread, getattr(self.ctl, method), *args)

    async def run(self, label: str, method: str, *args):
        """call(), with progress and errors in the status line. Returns the
        result, or FAILED."""
        self.status.text = label + "…"
        try:
            result = await self.call(method, *args)
        except Exception as e:  # noqa: BLE001 -- shown to the user, not raised into the toolkit
            self.status.text = f"{label} failed: {e}"
            return FAILED
        self.status.text = ""
        return result

    def show(self, content):
        self.root.clear()
        self.root.add(content, self.status)

    async def show_current(self):
        state = await self.run("Starting", "state")
        if state == "new":
            self.show_setup()
        elif state == "locked":
            self.show_locked()
        elif state == "waiting":
            self.show_waiting(None)
        elif state == "ready":
            self.show_main()

    # --- setup --------------------------------------------------------------------------

    def show_setup(self):
        self.mode = toga.Selection(items=["Create a new identity", "Join my identity from another device"],
                                   on_change=self._mode_changed)
        self.name_in = toga.TextInput(placeholder="Alice")
        self.ident_in = toga.TextInput(placeholder="c1i…")
        self.loc_in = toga.TextInput(placeholder="https://you.github.io/site/")
        self.repo_in = toga.TextInput(placeholder="you/site")
        self.branch_in = toga.TextInput(value="gh-pages")
        self.token_in = toga.PasswordInput(placeholder="fine-grained token: contents read/write")
        self.api_in = toga.TextInput(placeholder="empty for github.com")
        self.pass_in = toga.PasswordInput(placeholder="at least 8 characters")
        self.name_box = field("Your name", self.name_in)
        self.ident_box = field("Identity (shown by your other device)", self.ident_in)
        self.who_box = col(self.name_box)
        parts = [
            toga.Label("Welcome to Coulomb", style=Pack(font_size=18, margin_bottom=M)),
            field("I want to", self.mode),
            self.who_box,
            field("Your site address", self.loc_in),
            field("GitHub repository it is published from", self.repo_in),
            field("Branch", self.branch_in),
            field("GitHub token (kept encrypted on this device)", self.token_in),
            field("GitHub API URL (Enterprise; optional)", self.api_in),
        ]
        if WEB:  # a browser has no keystore: the keys are sealed under a passphrase
            parts.append(field("Passphrase (asked on every visit; protects your keys in this browser)",
                               self.pass_in))
        parts.append(toga.Button("Continue", on_press=self.on_setup))
        self.show(col(*parts))

    def _mode_changed(self, widget):
        self.who_box.clear()
        self.who_box.add(self.name_box if widget.value.startswith("Create") else self.ident_box)

    def _target(self) -> dict:
        t = {"kind": "github", "repo": self.repo_in.value.strip(), "branch": self.branch_in.value.strip(),
             "token": self.token_in.value.strip()}
        if self.api_in.value.strip():
            t["api"] = self.api_in.value.strip()
        return t

    async def on_setup(self, widget):
        loc = self.loc_in.value.strip()
        passphrase = self.pass_in.value if WEB else None
        if self.mode.value.startswith("Create"):
            rec = await self.run("Creating", "create", self.name_in.value.strip() or "anonymous", loc,
                                 self._target(), None, passphrase)
            if rec is not FAILED and await self.run("Publishing", "publish") is not FAILED:
                self.show_recovery(rec)
        else:
            req = await self.run("Joining", "join", self.ident_in.value, loc, self._target(), "phone", passphrase)
            if req is not FAILED:
                self.show_waiting(req)

    def show_locked(self):
        self.unlock_in = toga.PasswordInput()
        self.show(col(
            toga.Label("Unlock Coulomb", style=Pack(font_size=18, margin_bottom=M)),
            field("Passphrase", self.unlock_in),
            toga.Button("Unlock", on_press=self.on_unlock),
        ))

    async def on_unlock(self, widget):
        if await self.run("Unlocking", "unlock", self.unlock_in.value) is not FAILED:
            await self.show_current()

    def show_recovery(self, keys: list[str]):
        self.show(col(
            toga.Label("Your recovery key", style=Pack(font_size=18, margin_bottom=M)),
            toga.Label("If every device is lost, this key recovers your identity.\n"
                       "Write it down and keep it offline. It is not stored on this device."),
            text_area(80, value=" ".join(keys), readonly=True),
            toga.Button("I saved it", on_press=lambda w: self.show_main()),
        ))

    def show_waiting(self, request: str | None):
        parts = [toga.Label("Waiting for a grant", style=Pack(font_size=18, margin_bottom=M))]
        if request:
            parts += [toga.Label("On a device that already posts, choose “Add a device” and paste:"),
                      text_area(120, value=request, readonly=True)]
        parts.append(toga.Button("Check again", on_press=self.on_check))
        self.show(col(*parts))

    async def on_check(self, widget):
        ok = await self.run("Checking", "check_grant")
        if ok is True:
            self.show_main()
        elif ok is False:
            self.status.text = "Not granted yet."

    # --- main ---------------------------------------------------------------------------

    def show_main(self):
        self.compose = text_area(90, placeholder="What's happening?")
        self.timeline_box = col()
        self.warning = toga.Label("")
        self.follow_id = toga.TextInput(placeholder="c1i…")
        self.follow_url = toga.TextInput(placeholder="https://them.example/")
        self.grant_in = text_area(60, placeholder="request from the new device")
        self.grant_admin = toga.Switch("Let it add devices too (admin)")
        self.grant_out = text_area(60, readonly=True)
        self.cert_in = toga.TextInput(placeholder="admin cert from the first device")
        self.token_new = toga.PasswordInput(placeholder="new GitHub token")
        self.show(col(
            self.warning,
            self.compose,
            row(toga.Button("Post", on_press=self.on_post, style=Pack(flex=1)),
                toga.Button("Refresh", on_press=self.on_sync, style=Pack(flex=1, margin_left=M)),
                margin_top=M, margin_bottom=M),
            self.timeline_box,
            toga.Divider(style=gap()),
            toga.Label("Follow", style=Pack(font_weight="bold")),
            self.follow_id, self.follow_url,
            toga.Button("Follow", on_press=self.on_follow, style=gap()),
            toga.Label("Add a device", style=Pack(font_weight="bold")),
            self.grant_in, self.grant_admin,
            toga.Button("Grant", on_press=self.on_grant, style=gap()), self.grant_out,
            toga.Label("Admin cert for this device", style=Pack(font_weight="bold")),
            self.cert_in, toga.Button("Install", on_press=self.on_install, style=gap()),
            toga.Label("Publish token", style=Pack(font_weight="bold")),
            self.token_new, toga.Button("Replace token", on_press=self.on_token, style=gap()),
        ))
        asyncio.ensure_future(self._main_loaded())

    async def _main_loaded(self):
        sec = await self.run("Loading", "security")
        if sec is not FAILED and not sec["secure"]:
            self.warning.text = ("No keystore on this device: keys and token are kept in a file here.")
        await self.refresh_timeline()

    async def refresh_timeline(self):
        posts = await self.run("Loading", "timeline", 50)
        self.timeline_box.clear()
        for p in () if posts is FAILED else posts:
            self.timeline_box.add(col(
                toga.Label(f"{p.author} · {ago(p.when)}", style=Pack(font_weight="bold")),
                toga.Label(p.text),
                margin_bottom=M,
            ))

    async def on_post(self, widget):
        text = self.compose.value
        if not text.strip():
            return
        widget.enabled = False
        if await self.run("Posting", "post", text) is not FAILED:
            self.compose.value = ""
            await self.refresh_timeline()
        widget.enabled = True

    async def on_sync(self, widget):
        if await self.run("Refreshing", "sync") is not FAILED:
            await self.refresh_timeline()

    async def on_follow(self, widget):
        if await self.run("Following", "follow", self.follow_id.value, self.follow_url.value) is not FAILED:
            await self.on_sync(widget)

    async def on_grant(self, widget):
        cert = await self.run("Granting", "grant", self.grant_in.value, self.grant_admin.value)
        if cert is not FAILED:
            self.grant_out.value = ("Granted. Admin cert for the new device:\n" + cert) if cert else "Granted."

    async def on_install(self, widget):
        if await self.run("Installing", "install_admin", self.cert_in.value) is not FAILED:
            self.status.text = "This device can now add devices."

    async def on_token(self, widget):
        if self.token_new.value.strip() and await self.run("Saving", "set_token", self.token_new.value) is not FAILED:
            self.token_new.value = ""
            self.status.text = "Token replaced."


def main():
    return CoulombApp("Coulomb", "org.coulomb.app")
