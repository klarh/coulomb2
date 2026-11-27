"""Coulomb microblog app (Toga UI): Android, iOS, desktop and web from one
codebase via Briefcase. All logic lives in `controller.Controller`; this
module only lays out screens and runs controller calls."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import toga
from toga.style import Pack

WEB = sys.platform == "emscripten"  # the controller (and sqlite3) are imported only once ready

M = 8  # margin


def col(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="column", **style))


def row(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="row", **style))


def field(label, widget):
    return col(toga.Label(label, style=Pack(margin_bottom=2)), widget, margin_bottom=M)


def text_area(height: int = 80, **kw):
    """Multi-line text; toga-web has no MultilineTextInput yet, so a
    single-line input there (pasted requests and certs are one line anyway)."""
    if WEB:
        kw.pop("style", None)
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
        # one worker thread owns the repo: SQLite connections are bound to
        # the thread that opened them, and calls must not interleave anyway
        self.worker = None if WEB else ThreadPoolExecutor(1, thread_name_prefix="coulomb")
        self.status = toga.Label("", style=Pack(margin=M))
        self.main_window = toga.MainWindow(title=self.formal_name)
        # one root box whose children are swapped per screen (toga-web appends
        # rather than replaces when window content is reassigned)
        self.root = col(margin=M)
        self.main_window.content = toga.ScrollContainer(content=self.root, horizontal=False)
        if WEB:  # the device directory lives in IndexedDB: load it first
            self.root.add(toga.Label("Loading…"))
            asyncio.ensure_future(self._web_start())
        else:
            from .controller import Controller

            self.ctl = Controller(os.environ.get("COULOMB_APP_DIR") or str(self.paths.data))
            self.show_current()
        self.main_window.show()

    async def _web_start(self):
        from coulomb.webio import load

        base = await load()  # mounts IndexedDB, and loads sqlite3 if Pyodide ships it separately
        from .controller import Controller

        self.ctl = Controller(base)
        self.show_current()

    # --- plumbing -----------------------------------------------------------------------

    async def call(self, fn, *args):
        """Run fn on the repo's worker thread (in a browser: right here)."""
        if self.worker is None:
            return fn(*args)
        return await asyncio.get_running_loop().run_in_executor(self.worker, fn, *args)

    async def run(self, label: str, fn, *args):
        """Run a controller call on the worker; errors land in the status
        line. Returns the result, or None."""
        self.status.text = label + "…"
        try:
            result = await self.call(fn, *args)
        except Exception as e:  # noqa: BLE001 -- shown to the user, not raised into the toolkit
            self.status.text = f"{label} failed: {e}"
            return None
        if WEB:
            from coulomb.webio import persist

            await persist()
        self.status.text = ""
        return result

    def show(self, content):
        self.root.clear()
        self.root.add(content, self.status)

    def show_current(self):
        state = self.ctl.state()
        if state == "new":
            self.show_setup()
        elif state == "waiting":
            self.show_waiting(None)
        else:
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
        self.name_box = field("Your name", self.name_in)
        self.ident_box = field("Identity (shown by your other device)", self.ident_in)
        self.who_box = col(self.name_box)
        self.show(col(
            toga.Label("Welcome to Coulomb", style=Pack(font_size=18, margin_bottom=M)),
            field("I want to", self.mode),
            self.who_box,
            field("Your site address", self.loc_in),
            field("GitHub repository it is published from", self.repo_in),
            field("Branch", self.branch_in),
            field("GitHub token", self.token_in),
            field("GitHub API URL (Enterprise; optional)", self.api_in),
            toga.Button("Continue", on_press=self.on_setup),
        ))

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
        if self.mode.value.startswith("Create"):
            rec = await self.run("Creating", self.ctl.create, self.name_in.value.strip() or "anonymous", loc,
                                 self._target())
            if rec is not None:
                await self.run("Publishing", self.ctl.publish)
                self.show_recovery(rec)
        else:
            req = await self.run("Joining", self.ctl.join, self.ident_in.value, loc, self._target())
            if req is not None:
                self.show_waiting(req)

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
        ok = await self.run("Checking", self.ctl.check_grant)
        if ok:
            self.show_main()
        elif ok is False:
            self.status.text = "Not granted yet."

    # --- main ---------------------------------------------------------------------------

    def show_main(self):
        self.compose = text_area(90, placeholder="What's happening?")
        self.timeline_box = col()
        self.follow_id = toga.TextInput(placeholder="c1i…")
        self.follow_url = toga.TextInput(placeholder="https://them.example/")
        self.grant_in = text_area(60, placeholder="request from the new device")
        self.grant_admin = toga.Switch("Let it add devices too (admin)")
        self.grant_out = text_area(60, readonly=True)
        self.cert_in = toga.TextInput(placeholder="admin cert from the first device")
        self.show(col(
            self.compose,
            row(toga.Button("Post", on_press=self.on_post, style=Pack(flex=1)),
                toga.Button("Refresh", on_press=self.on_sync, style=Pack(flex=1, margin_left=M)), margin_top=M, margin_bottom=M),
            self.timeline_box,
            toga.Divider(style=Pack(margin_top=M, margin_bottom=M)),
            toga.Label("Follow", style=Pack(font_weight="bold")),
            self.follow_id, self.follow_url,
            toga.Button("Follow", on_press=self.on_follow, style=Pack(margin_top=M, margin_bottom=M)),
            toga.Label("Add a device", style=Pack(font_weight="bold")),
            self.grant_in, self.grant_admin,
            toga.Button("Grant", on_press=self.on_grant, style=Pack(margin_top=M, margin_bottom=M)), self.grant_out,
            toga.Label("Admin cert for this device", style=Pack(font_weight="bold")),
            self.cert_in, toga.Button("Install", on_press=self.on_install, style=Pack(margin_top=M, margin_bottom=M)),
        ))
        asyncio.ensure_future(self.refresh_timeline())

    async def refresh_timeline(self):
        posts = await self.run("Loading", self.ctl.timeline, 50)
        self.timeline_box.clear()
        for p in posts or ():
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
        if await self.run("Posting", self.ctl.post, text) is not None:
            self.compose.value = ""
            await self.refresh_timeline()
        widget.enabled = True

    async def on_sync(self, widget):
        if await self.run("Refreshing", self.ctl.sync) is not None:
            await self.refresh_timeline()

    async def on_follow(self, widget):
        if await self.run("Following", self.ctl.follow, self.follow_id.value, self.follow_url.value) is not None:
            await self.on_sync(widget)

    async def on_grant(self, widget):
        cert = await self.run("Granting", self.ctl.grant, self.grant_in.value, self.grant_admin.value)
        if self.status.text == "":
            self.grant_out.value = ("Granted. Admin cert for the new device:\n" + cert) if cert else "Granted."

    async def on_install(self, widget):
        await self.run("Installing", self.ctl.install_admin, self.cert_in.value)
        if self.status.text == "":
            self.status.text = "This device can now add devices."


def main():
    return CoulombApp("Coulomb", "org.coulomb.app")
