"""Coulomb microblog app (Toga UI): Android, iOS, desktop and web from one
codebase via Briefcase. All logic lives in `controller.Client`; this module
lays out screens and calls the client by method name, never on the UI
thread: natively on one worker thread (SQLite connections belong to the
thread that opened them), in a browser in a Web Worker (`webclient`).

Local first: posting only commits on this device. A background flusher
publishes to the identity's destinations, retrying with backoff while
they're unreachable, and at once when the browser says it's back online."""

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
BACKOFF = (5, 300)  # seconds: first retry, longest wait


def col(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="column", **style))


def row(*children, **style):
    return toga.Box(children=list(children), style=Pack(direction="row", **style))


def field(label, widget):
    return col(toga.Label(label, style=Pack(margin_bottom=2)), widget, margin_bottom=M)


def gap(**style):
    return Pack(margin_top=M, margin_bottom=M, **style)


def heading(text):
    return toga.Label(text, style=Pack(font_size=18, margin_bottom=M))


def bold(text):
    return toga.Label(text, style=Pack(font_weight="bold"))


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


# destination forms: (field, label, secret?) per kind, in the order shown
FORMS = {
    "GitHub": ("github", [("repo", "Repository (owner/name)", False), ("branch", "Branch", False),
                          ("token", "Token (contents: read and write)", True),
                          ("api", "API URL (Enterprise; optional)", False)]),
    "S3": ("s3", [("endpoint", "Endpoint URL", False), ("bucket", "Bucket", False), ("region", "Region", False),
                  ("prefix", "Prefix (optional)", False), ("access_key", "Access key", False),
                  ("secret_key", "Secret key", True)]),
    "Folder": ("dir", [("path", "Folder", False)]),
}


class CoulombApp(toga.App):
    def startup(self):
        self.status = toga.Label("", style=Pack(margin=M))
        self.main_window = toga.MainWindow(title=self.formal_name)
        # one root box whose children are swapped per screen (toga-web appends
        # rather than replaces when window content is reassigned)
        self.root = col(margin=M)
        self.main_window.content = toga.ScrollContainer(content=self.root, horizontal=False)
        self.root.add(toga.Label("Loading…"))
        self.pid: str | None = None
        self.screen = ""
        self.ov: dict = {}
        self.sync_label = toga.Label("")
        self.kick = asyncio.Event()  # wakes the flusher
        self.backoff = BACKOFF[0]
        self._flusher_task = None
        if WEB:
            self.client = None
            self._listen_online()
        else:
            from .controller import Client

            self.thread = ThreadPoolExecutor(1, thread_name_prefix="coulomb")
            self.ctl = Client(os.environ.get("COULOMB_APP_DIR") or str(self.paths.data))
        asyncio.ensure_future(self.show_current())
        self.main_window.show()

    # --- plumbing -----------------------------------------------------------------------

    async def call(self, method: str, *args):
        """Run a client method off the UI thread and return its result."""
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
        if self._flusher_task is None:
            self._flusher_task = asyncio.ensure_future(self._flusher())
        self.kick.set()  # anything left from last time goes out now
        if self.identity()["state"] == "waiting":
            self.show_waiting(None)
        else:
            self.show_main()

    def identity(self) -> dict:
        return next(i for i in self.ov["identities"] if i["id"] == self.pid)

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

    async def _flusher(self):
        delay = None
        while True:
            try:
                await asyncio.wait_for(self.kick.wait(), delay)
            except TimeoutError:
                pass
            self.kick.clear()
            retry = await self.flush_now()
            if retry:
                delay, self.backoff = self.backoff, min(BACKOFF[1], self.backoff * 2)
            else:
                delay, self.backoff = None, BACKOFF[0]

    async def flush_now(self) -> bool:
        """Publish every identity's pending changes; show the current one's
        outcome. Returns whether something is worth retrying."""
        try:
            out = await self.call("flush")
        except Exception as e:  # noqa: BLE001 -- the flusher must keep running
            self.sync_label.text = f"Publishing failed: {e}"
            return True
        if self.pid in out:
            self.show_sync(out[self.pid])
            if self.screen == "destinations":
                asyncio.ensure_future(self.refresh_destinations())
        return any(st["retry"] for st in out.values())

    def show_sync(self, st: dict):
        self.sync_label.text = st["summary"]

    # --- unlocking and setup ------------------------------------------------------------

    def show_locked(self):
        self.unlock_in = toga.PasswordInput()
        self.show(col(
            heading("Unlock Coulomb"),
            field("Passphrase", self.unlock_in),
            toga.Button("Unlock", on_press=self.on_unlock),
        ))

    async def on_unlock(self, widget):
        if await self.run("Unlocking", "unlock", self.unlock_in.value) is not FAILED:
            await self.show_current()

    def show_setup(self):
        self.mode = toga.Selection(items=["Create a new identity", "Join my identity from another device"],
                                   on_change=self._mode_changed)
        self.name_in = toga.TextInput(placeholder="Alice")
        self.ident_in = toga.TextInput(placeholder="c1i…")
        self.loc_in = toga.TextInput(placeholder="https://you.github.io/site/")
        self.dest_mode = toga.Selection(items=["GitHub", "Later (posts stay on this device until then)"],
                                        on_change=self._dest_mode_changed)
        self.repo_in = toga.TextInput(placeholder="you/site")
        self.branch_in = toga.TextInput(value="gh-pages")
        self.token_in = toga.PasswordInput(placeholder="fine-grained token: contents read/write")
        self.api_in = toga.TextInput(placeholder="empty for github.com")
        self.pass_in = toga.PasswordInput(placeholder="at least 8 characters")
        self.name_box = field("Your name", self.name_in)
        self.ident_box = field("Identity (shown by your other device)", self.ident_in)
        self.who_box = col(self.name_box)
        self.github_box = col(
            field("GitHub repository it is published from", self.repo_in),
            field("Branch", self.branch_in),
            field("GitHub token (kept encrypted on this device)", self.token_in),
            field("GitHub API URL (Enterprise; optional)", self.api_in),
        )
        self.dest_box = col(self.github_box)
        parts = [
            heading("Welcome to Coulomb" if self.ov.get("state") == "new" else "Add an identity"),
            field("I want to", self.mode),
            self.who_box,
            field("Your site address", self.loc_in),
            field("Publish to", self.dest_mode),
            self.dest_box,
        ]
        if self.ov.get("needs_passphrase") and WEB:  # a browser has no keystore: one passphrase seals them all
            parts.append(field("Passphrase (asked on every visit; protects your keys in this browser)",
                               self.pass_in))
        parts.append(toga.Button("Continue", on_press=self.on_setup))
        if self.ov.get("identities"):
            parts.append(toga.Button("Cancel", on_press=lambda w: self.show_main(), style=gap()))
        self.show(col(*parts))

    def _mode_changed(self, widget):
        self.who_box.clear()
        self.who_box.add(self.name_box if widget.value.startswith("Create") else self.ident_box)

    def _dest_mode_changed(self, widget):
        self.dest_box.clear()
        if widget.value == "GitHub":
            self.dest_box.add(self.github_box)

    def _destinations(self) -> list[dict]:
        if self.dest_mode.value != "GitHub":
            return []
        d = {"kind": "github", "repo": self.repo_in.value, "branch": self.branch_in.value,
             "token": self.token_in.value, "api": self.api_in.value}
        return [{k: v.strip() if isinstance(v, str) else v for k, v in d.items()}]

    async def on_setup(self, widget):
        loc = self.loc_in.value.strip()
        passphrase = self.pass_in.value if self.ov.get("needs_passphrase") and WEB else None
        if self.mode.value.startswith("Create"):
            made = await self.run("Creating", "create", self.name_in.value, loc, self._destinations(), None,
                                  passphrase)
            if made is not FAILED:
                self.pid = made["id"]
                self.ov = await self.call("overview")
                self.show_recovery(made["recovery"])
                await self._ensure_flusher()
        else:
            joined = await self.run("Joining", "join", self.ident_in.value, loc, self._destinations(), "phone",
                                    passphrase)
            if joined is not FAILED:
                self.pid = joined["id"]
                self.ov = await self.call("overview")
                self.show_waiting(joined["request"])

    async def _ensure_flusher(self):
        if self._flusher_task is None:
            self._flusher_task = asyncio.ensure_future(self._flusher())
        self.publish_soon(reset=True)

    def show_recovery(self, keys: list[str]):
        self.show(col(
            heading("Your recovery key"),
            toga.Label("If every device is lost, this key recovers your identity.\n"
                       "Write it down and keep it offline. It is not stored on this device."),
            text_area(80, value=" ".join(keys), readonly=True),
            toga.Button("I saved it", on_press=lambda w: self.show_main()),
        ))

    def show_waiting(self, request: str | None):
        parts = [heading("Waiting for a grant")]
        if request:
            parts += [toga.Label("On a device that already posts, choose “Add a device” and paste:"),
                      text_area(120, value=request, readonly=True)]
        parts.append(toga.Button("Check again", on_press=self.on_check))
        if len(self.ov.get("identities", ())) > 1:
            parts.append(self.switcher())
        self.show(col(*parts))

    async def on_check(self, widget):
        ok = await self.run("Checking", "check_grant", self.pid)
        if ok is True:
            self.ov = await self.call("overview")
            await self._ensure_flusher()
            self.show_main()
        elif ok is False:
            self.status.text = "Not granted yet."

    # --- identities ---------------------------------------------------------------------

    def switcher(self):
        ids = self.ov.get("identities", [])
        labels = [f"{i['name'] or 'unnamed'} · {i['identity'][:12]}…" for i in ids]
        self._switch_ids = dict(zip(labels, (i["id"] for i in ids)))
        sel = toga.Selection(items=labels, style=Pack(flex=1))
        current = next((lbl for lbl, pid in self._switch_ids.items() if pid == self.pid), None)
        if current:
            sel.value = current
        sel.on_change = self.on_switch
        return row(sel, toga.Button("Add identity", on_press=lambda w: self.show_setup(),
                                    style=Pack(margin_left=M)), margin_bottom=M)

    async def on_switch(self, widget):
        pid = self._switch_ids.get(widget.value)
        if pid and pid != self.pid:
            self.pid = pid
            await self.call("use", pid)
            if self.identity()["state"] == "waiting":
                self.show_waiting(None)
            else:
                self.show_main()

    # --- main ---------------------------------------------------------------------------

    def show_main(self):
        self.compose = text_area(90, placeholder="What's happening?")
        self.timeline_box = col()
        self.warning = toga.Label("")
        self.sync_label = toga.Label("", style=Pack(margin_bottom=M))
        self.follow_id = toga.TextInput(placeholder="c1i…")
        self.follow_url = toga.TextInput(placeholder="https://them.example/")
        self.grant_in = text_area(60, placeholder="request from the new device")
        self.grant_admin = toga.Switch("Let it add devices too (admin)")
        self.grant_out = text_area(60, readonly=True)
        self.cert_in = toga.TextInput(placeholder="admin cert from the first device")
        self.show(col(
            self.switcher(),
            self.warning,
            row(self.sync_label, toga.Button("Publishing…", on_press=lambda w: self.show_destinations(),
                                             style=Pack(margin_left=M))),
            self.compose,
            row(toga.Button("Post", on_press=self.on_post, style=Pack(flex=1)),
                toga.Button("Refresh", on_press=self.on_sync, style=Pack(flex=1, margin_left=M)),
                margin_top=M, margin_bottom=M),
            self.timeline_box,
            toga.Divider(style=gap()),
            bold("Follow"),
            self.follow_id, self.follow_url,
            toga.Button("Follow", on_press=self.on_follow, style=gap()),
            bold("Add a device"),
            self.grant_in, self.grant_admin,
            toga.Button("Grant", on_press=self.on_grant, style=gap()), self.grant_out,
            bold("Admin cert for this device"),
            self.cert_in, toga.Button("Install", on_press=self.on_install, style=gap()),
        ), "main")
        asyncio.ensure_future(self._main_loaded())

    async def _main_loaded(self):
        sec = self.ov.get("security") or {}
        if sec and not sec.get("secure"):
            self.warning.text = "No keystore on this device: keys and tokens are kept in a file here."
        st = await self.run("Loading", "status", self.pid)
        if st is not FAILED:
            self.show_sync(st)
        await self.refresh_timeline()

    async def refresh_timeline(self):
        posts = await self.run("Loading", "timeline", self.pid, 50)
        self.timeline_box.clear()
        for p in () if posts is FAILED else posts:
            self.timeline_box.add(col(
                bold(f"{p.author} · {ago(p.when)}"),
                toga.Label(p.text),
                margin_bottom=M,
            ))

    async def on_post(self, widget):
        text = self.compose.value
        if not text.strip():
            return
        widget.enabled = False
        if await self.run("Posting", "post", self.pid, text) is not FAILED:
            self.compose.value = ""
            self.sync_label.text = "Saved on this device; publishing…"
            self.publish_soon(reset=True)
            await self.refresh_timeline()
        widget.enabled = True

    async def on_sync(self, widget):
        if await self.run("Refreshing", "sync", self.pid) is not FAILED:
            await self.refresh_timeline()

    async def on_follow(self, widget):
        if await self.run("Following", "follow", self.pid, self.follow_id.value, self.follow_url.value) is not FAILED:
            await self.on_sync(widget)

    async def on_grant(self, widget):
        cert = await self.run("Granting", "grant", self.pid, self.grant_in.value, self.grant_admin.value)
        if cert is not FAILED:
            self.grant_out.value = ("Granted. Admin cert for the new device:\n" + cert) if cert else "Granted."
            self.publish_soon(reset=True)

    async def on_install(self, widget):
        if await self.run("Installing", "install_admin", self.pid, self.cert_in.value) is not FAILED:
            self.status.text = "This device can now add devices."

    # --- destinations -------------------------------------------------------------------

    def show_destinations(self):
        self.dest_list = col()
        kinds = [k for k in FORMS if not (WEB and FORMS[k][0] == "dir")]
        self.add_kind = toga.Selection(items=kinds, on_change=self._kind_changed)
        self.add_fields = col()
        self.add_required = toga.Switch("Required (a change counts as published only once it's here)", value=True)
        self.show(col(
            heading("Publishing"),
            toga.Label("Posts are saved on this device first, then published to every destination.\n"
                       "The home serves your site address; mirrors get a copy once the home has it."),
            self.dest_list,
            toga.Button("Publish now", on_press=lambda w: self.publish_soon(reset=True), style=gap()),
            toga.Divider(style=gap()),
            bold("Add a destination"),
            field("Kind", self.add_kind),
            self.add_fields,
            self.add_required,
            toga.Button("Add", on_press=self.on_add_destination, style=gap()),
            toga.Button("Back", on_press=lambda w: self.show_main()),
        ), "destinations")
        self._kind_changed(self.add_kind)
        asyncio.ensure_future(self.refresh_destinations())

    def _kind_changed(self, widget):
        self.add_fields.clear()
        self.add_inputs = {}
        for name, label, secret in FORMS[widget.value][1]:
            w = toga.PasswordInput() if secret else toga.TextInput()
            self.add_inputs[name] = w
            self.add_fields.add(field(label, w))

    async def refresh_destinations(self):
        st = await self.run("Loading", "status", self.pid)
        if st is FAILED:
            return
        self.dest_list.clear()
        for d in st["destinations"]:
            role = "home" if d["home"] else ("required mirror" if d["required"] else "optional mirror")
            if not d["pending"]:
                state = "up to date"
            elif d["error"]:
                state = f"not yet: {d['error']}"
            else:
                state = "pending" if d["backlog"] is None else f"{d['backlog']} changes pending"
            buttons = []
            if not d["home"]:
                buttons += [toga.Button("Make home", on_press=self._dest_action(d["id"], {"home": True})),
                            toga.Button("Make optional" if d["required"] else "Make required",
                                        on_press=self._dest_action(d["id"], {"required": not d["required"]}),
                                        style=Pack(margin_left=M))]
            buttons.append(toga.Button("Remove", on_press=self._dest_remove(d["id"]), style=Pack(margin_left=M)))
            self.dest_list.add(col(bold(f"{d['label']} ({role})"), toga.Label(state), row(*buttons),
                                   margin_bottom=M))
        if not st["destinations"]:
            self.dest_list.add(toga.Label("No destination yet: posts stay on this device."))
        self.show_sync(st)

    def _dest_action(self, dest_id, changes):
        async def act(widget):
            if await self.run("Saving", "update_destination", self.pid, dest_id, changes) is not FAILED:
                self.publish_soon(reset=True)
                await self.refresh_destinations()
        return act

    def _dest_remove(self, dest_id):
        async def act(widget):
            if await self.run("Removing", "remove_destination", self.pid, dest_id) is not FAILED:
                await self.refresh_destinations()
        return act

    async def on_add_destination(self, widget):
        cfg = {"kind": FORMS[self.add_kind.value][0], "required": self.add_required.value,
               **{k: w.value.strip() for k, w in self.add_inputs.items()}}
        if await self.run("Adding", "add_destination", self.pid, cfg) is not FAILED:
            self._kind_changed(self.add_kind)
            self.publish_soon(reset=True)
            await self.refresh_destinations()


def main():
    return CoulombApp("Coulomb", "org.coulomb.app")
