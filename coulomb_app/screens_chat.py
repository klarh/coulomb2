"""The app's Chat screens (a part's: chat): one list of conversations, groups
and rooms; a screen for each; starting a chat; about a chat. Mixed into
`app.CoulombApp`."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time

import toga
from toga.style import Pack

from . import choices, theme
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
    row,
    spacer,
)
from .ui import (
    CHAT_PAGE,
    FAILED,
    GLOBE,
    LOCK,
    RUN_MS,
    SHOWN_MAX,
    WEB,
    _at,
    _date,
    _day,
    short_id,
    when,
)


class ChatScreens:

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
