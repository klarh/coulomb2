"""The web front end's chat part (the "Matrix-like" projection): one list of
every chat -- one-to-one conversations and groups (end-to-end encrypted:
MLS when the account lists a sequencer, else static-tier, through the
members' sites alone) and public rooms (chat.rooms: anyone can read them;
making one needs a sequencer) -- and one conversation screen for all three.

    /app/messages              the list (?f=people|groups|rooms), and the setting for rooms in it
    /app/messages/<identity>   a conversation      /app/groups/<id>   a group      /app/rooms/<id>   a room
    /app/info/<kind>/<id>      who's in it, its address, moderation, leaving
    /app/menu/<kind>/<id>?m=   a message's actions (opened in place by the script)
    /app/new-chat              message someone, new group, new room, find rooms
    /app/groups/new-room/<id>  a room in a circle group (every member sees it, or a private one)

On a wide screen a conversation shows the list beside it. A chat shows its
newest messages (?n= for more). Replying and editing happen in the box at the
bottom (?reply= / ?edit=), the rest in each message's "…". See hosted.py for
the shell."""

from __future__ import annotations

import base64
import sys
import time
import urllib.parse
from typing import TYPE_CHECKING

from coulomb import square_refs
from coulomb.dm import REACTION_MAX
from microblog import render
from microblog.text import esc, render_text

from . import choices
from .webpage import (
    SETTINGS,
    Fragment,
    Part,
    _avatar,
    _e,
    _iid,
    _pet,
    _short,
    _text,
    _who,
    at_label,
    button,
    copyable,
    csrf,
    day_label,
    day_of,
    gear,
    nav_link,
    new_tool,
    petname_rows,
    pics_alts,
    pics_button,
    pics_list,
    preview_button,
    search_tool,
    settings_page,
    short_text,
    square_href,
    stamp,
    view_head,
    withheld_note,
)

if TYPE_CHECKING:
    from .hosted import Account, Session

KINDS = {"people": "person", "groups": "group", "rooms": "room"}
LOCK, GLOBE = "🔒", "🌐"
RUN_MS = 5 * 60_000  # a sender's messages closer together than this show their name once
WINDOW = 50  # messages a page of a chat holds (older ones: ?before=, a page at a time)
SHOWN_MAX = 2000  # messages one refresh of what's shown (?from=) brings at most
WATCH_EVERY_S = 8  # an open page fetches new messages at most this often



def _person_href(at: dict, h: str) -> str | None:
    """Where a message's @handle leads (`at`: {handle: identity}, as the sender meant it; @c1i…
    names an identity outright): that person's page, or None (shown as written)."""
    iid = at.get(h) or (h if h.startswith("c1i") else None)
    return "/app/people/" + urllib.parse.quote(iid) if iid else None

class Chat(Part):
    name = "chat"
    home = "/app/messages"
    routes = ("messages", "rooms", "groups")

    def nav(self, acct, sess) -> list[str]:
        return [nav_link("/app/messages", "Chat", "chat", acct.unread)]

    def settings(self, acct, sess):
        return [("chat", "Chat", self._settings)]

    def page(self, parts, arg, acct, sess, query):
        if parts == ["settings", "chat"]:  # (drawn by the browser device, when messages are its: C.L.7)
            body = acct.run(self._settings, acct, sess)
            return self.web._page(sess, "Settings", settings_page([*SETTINGS, ("chat", "Chat")], "chat", body))

        def page(title, body):
            if isinstance(body, Fragment):
                return self.web._fragment(sess, body, {"X-Unread": str(acct.unread)})
            return self.web._page(sess, title, body, wide=True)

        if parts == ["messages"] and query.get("q", "").strip():
            return page("Chat", acct.run(self._search, acct, query["q"], query.get("before")))
        if parts == ["messages"]:
            return page("Chat", acct.run(self._list, acct, sess, query.get("f", ""), _wanted(query, "list")))
        if parts[0] == "messages" and arg:
            return page("Chat", acct.run(self._conversation, acct, sess, arg, query))
        if parts == ["new-chat"]:
            return page("New message", acct.run(self._new_chat, acct, sess, query.get("to", "")))
        if parts == ["groups", "new"]:
            return page("New group", acct.run(self._new_group, acct, sess))
        if parts[0] == "groups" and arg.startswith("new-room/"):
            return page("New room", acct.run(self._new_circle_room, acct, sess, arg[len("new-room/"):]))
        if parts[0] == "groups" and arg:
            return page("Group", acct.run(self._group, acct, sess, arg, query))
        if parts == ["rooms", "new"]:
            return page("New room", acct.run(self._new_room, acct, sess))
        if parts == ["rooms", "browse"]:
            return page("Rooms", acct.run(self._browse, acct, sess))
        if parts == ["rooms", "join"]:
            return page("Join a room", self._join_page(sess, query.get("code", "")))
        if parts[0] == "rooms" and arg:
            return page("Room", acct.run(self._room, acct, sess, arg, query))
        if parts[0] == "menu" and "/" in arg:
            kind, cid = arg.split("/", 1)
            if kind in ("person", "group", "room"):
                return page("Message", acct.run(self._menu_page, acct, sess, kind, cid, query))
        if parts[0] == "chat-media" and arg.count("/") >= 2:
            conv, ref, i = arg.rsplit("/", 2)
            return acct.run(self._image, acct, conv, ref, i)
        if parts[0] == "info" and "/" in arg:
            kind, cid = arg.split("/", 1)
            if kind in ("person", "group", "room"):
                return page("About", f"<div class=chat-info>{acct.run(self._info, acct, sess, kind, cid)}</div>")
        return None

    def actions(self, acct, sess, form, files):
        p, gid, conv, ref = acct.p, form.get("group", ""), form.get("conv", ""), form.get("ref", "")
        reply = form.get("reply") or None
        datas = [d for f, _, d in files if f == "images" and d]
        imgs = [{"data": base64.b64encode(d).decode(), "alt": a} for d, a in zip(datas, pics_alts(form, len(datas)), strict=True)]
        return {
            "send": (lambda: _quietly(p.send_message(form["identity"], _text(form, "text"), reply, imgs)), None),
            "messages/react": (lambda: self._react(acct, form), None),
            "messages/edit": (lambda: p.edit_message(conv, ref, _text(form, "text")), "Edited."),
            "messages/delete": (lambda: p.delete_message(conv, ref), "Deleted."),
            "messages/fix": (lambda: p.fix_chat(conv) and None, "Asked again."),
            "messages/dismiss": (lambda: p.dismiss_unopened(form["id"]) and None, None),
            "chat/away-seen": (lambda: p.dismiss_away(), None),
            "chat/rooms-in-list": (lambda: p.set_rooms_in_list(form.get("mode", "all")) and None, "Saved."),
            "chat/previews": (lambda: p.set_previews(form.get("mode", "none")) and None, "Saved."),
            "chat/look": (lambda: p.set_chat_look(form.get("math") == "1", form.get("fit") or "original") and None,
                          "Saved."),
            "chat/search-index": (lambda: p.set_search_policy(**_policy_form(form)) and None, "Saved."),
            "chat/storage": (lambda: self._set_storage(p, form), "Saved."),
            "groups/new": (lambda: self._create(acct, form), None),
            "groups/send": (lambda: _quietly(p.send_group(gid, _text(form, "text"), reply, imgs)), None),
            "groups/add": (lambda: p.group_add(gid, form["identity"]), "Added."),
            "groups/remove": (lambda: p.group_remove(gid, form["identity"]), "Removed."),
            "groups/leave": (lambda: self._leave(acct, gid), None),
            "groups/new-room": (lambda: self._create_circle_room(acct, form), None),
            "rooms/new": (lambda: self._go_room(acct.p.create_room(form.get("name", ""), form.get("about", ""),
                                                                   bool(form.get("listed")))), None),
            "rooms/hide": (lambda: p.room_hide(form["room"], form["msg"], form.get("on") == "1"), None),
            "rooms/ban": (lambda: p.room_ban(form["room"], form["identity"], form.get("on") == "1"),
                          "Banned." if form.get("on") == "1" else "Unbanned."),
            "rooms/mod": (lambda: p.room_mod(form["room"], form["identity"], form.get("on") == "1"), None),
            "rooms/add": (lambda: self._room_add(acct, form), "Added."),
            "rooms/join": (lambda: self._join(acct, form.get("code", "")), None),
            "rooms/say": (lambda: _quietly(p.say(form["room"], _text(form, "text"), reply, imgs)), None),
            "rooms/react": (lambda: self._room_react(acct, form), None),
            "rooms/edit": (lambda: p.room_edit(form["msg"], _text(form, "text")), "Edited."),
            "rooms/delete": (lambda: p.room_delete(form["msg"]), "Deleted."),
            "rooms/leave": (lambda: p.leave_room(form["room"]) or {"go": "/app/messages", "flash": "You left the room."},
                            None),
        }

    def acted(self, route, form, acct):
        if route.startswith("rooms/") and form.get("room"):
            self._room_nudge(form["room"].strip(), acct)
            return
        conv = form.get("conv", "").strip()
        if route == "send" or route.startswith("messages/") and conv.startswith("c1i"):
            self._nudge(form.get("identity", conv).strip())
        elif route.startswith(("groups/", "messages/")):
            gid = form.get("group") or (conv if route.startswith("messages/") else acct.last_group)
            try:
                members = acct.run(lambda: acct.p.group(gid, limit=1)["members"]) if gid else []
            except ValueError:  # (left it)
                members = []
            for m in members + [{"identity": form.get("identity", "").strip()}]:
                if m["identity"] and m["identity"] != acct.identity:
                    self._nudge(m["identity"])

    def synced(self, acct):
        self._count(acct)

    def watching(self, acct, query):
        """New messages for an open page (and, with a room open, the room's)."""
        now = time.time()
        if now - acct.received < WATCH_EVERY_S or acct.client is None:
            return
        acct.received = now
        what = query.get("c", "")
        try:
            if now - acct.synced >= self.web.sync_every:  # (else the background sync, due again soon, reads the same)
                acct.pool.submit(self._check, acct)
            if what.startswith("room/"):
                acct.pool.submit(self._read_room, acct, what[len("room/"):])
        except RuntimeError:  # (closed)
            pass

    @staticmethod
    def _count(acct: Account, but: str = "") -> list[dict]:
        """The chats with something new for the menu's count (a room counts
        when something new is for me); returns them all (`but`: the one being
        read, counted as read)."""
        chats = acct.p.chats()
        acct.unread = sum(1 for c in chats if c["id"] != but and (c["to_me"] if c["kind"] == "room" else c["new"]))
        mark = tuple((c["id"], c["at"], c["last"]) for c in chats)
        if mark != acct.chat_mark:
            if acct.chat_mark is not None:
                acct.changed("chat")
            acct.chat_mark = mark
        return chats

    # --- the list ---------------------------------------------------------------------------

    def _rows(self, chats: list[dict], local: dict, current: str = "") -> str:
        rows = []
        for c in chats:
            href = {"person": "/app/messages/", "group": "/app/groups/", "room": "/app/rooms/"}[c["kind"]] \
                + urllib.parse.quote(c["id"])
            name = _e(_who(c["name"], c["id"], local) if c["kind"] == "person" else
                      c["name"] or ("Unnamed group" if c["kind"] == "group" else "A room (reading…)"))
            if c["kind"] == "group":
                name += f" <span class=muted>({c['members']})</span>"
            if c["kind"] == "room":
                badge = (f" <b class=count>{c['to_me']}</b>" if c["to_me"] else "") + (" <b class=dot>●</b>"
                                                                                       if c["new"] else "")
            else:
                badge = f" <b class=count>{c['new']}</b>" if c["new"] else ""
            request = " <span class=muted>(request)</span>" if c.get("request") else ""
            kind = (f"<span class=pic>{_avatar(c, c['id'], 32)}</span>" if c["kind"] == "person" else
                    f"<span class=kind title='{'end-to-end encrypted' if c['private'] else 'anyone can read it'}'>"
                    f"{LOCK if c['private'] else GLOBE}</span>")
            rows.append(f"<a class='chat-row{' on' if c['id'] == current else ''}' href='{href}'>"
                        f"{kind}<span class=chat-name>{name}{request}{badge}"
                        f"<span class=last>{_e(_short(c['last'], 70))}</span></span>"
                        f"<span class=when>{at_label(c['at']) if c['at'] else ''}</span></a>")
        return "".join(rows)

    def _list(self, acct: Account, sess: Session, f: str, want: set) -> str:
        self._receive(acct, 3)
        kind = KINDS.get(f)
        p = acct.p
        chats = p.chats(kind) if kind else self._count(acct)
        if "rows" in want and chats:
            return Fragment(f"<div class=chat-rows>{self._rows(chats, self.web.local_names())}</div>")
        empty = {"person": "No conversations yet. Message someone from People.", "group": "No groups yet.",
                 "room": "No rooms yet."}.get(kind, "Nothing here yet.")
        away = p.chat_away()
        if away:
            away = (f"<div class=chat-health>This device was away from {stamp(away['from'], 'date')} to "
                    f"{stamp(away['to'], 'date')}; some messages from then may be missing."
                    f"{button(sess, 'chat/away-seen', 'OK', '/app/messages')}</div>")
        return (self._top(f, "") + (away or "") + (f"<div class=chat-rows>{self._rows(chats, self.web.local_names())}</div>" if chats else
                   f"<p class=muted>{empty}</p>") + self._notify())

    def _notify(self) -> str:
        """Notifications, offered where this browser hasn't been asked yet (page.js shows it: C.L.7)."""
        return ("<p><button type=button class=quiet data-notify hidden>Turn on notifications</button></p>"
                if self.web.has("webpush") else "")

    def _settings(self, acct, sess) -> str:
        """Chat's settings: what the list shows, and this device's search and storage."""
        p = acct.p
        mode = p.preferences()["rooms_in_list"]
        return (f"<h2>Chat list</h2><form method=post action=/app/chat/rooms-in-list>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/chat><label>Rooms in the chat list "
                "<select name=mode>"
                f"<option value=all{' selected' if mode == 'all' else ''}>All of them</option>"
                f"<option value=to_me{' selected' if mode == 'to_me' else ''}>Only with replies to me</option>"
                "</select></label><button>Save</button></form>"
                + self._look_form(sess, p.preferences()["chat_look"])
                + self._previews_form(sess, p.preferences()["previews"])
                + self._index_form(sess, p.search_policy(), p.search_hosts())
                + (self._storage_form(sess, p.storage()) if getattr(acct, "device", False) else "")
                + self._notify())

    @staticmethod
    def _previews_form(sess: Session, mode: str) -> str:
        opts = "".join(f"<option value={v}{' selected' if mode == v else ''}>{n}</option>"
                       for v, n in (("none", "That something came"), ("who", "Who it's from"),
                                    ("text", "Who, and what they said")))
        return (f"<h2>Notifications</h2><form method=post action=/app/chat/previews>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/chat><label>Show "
                f"<select name=mode>{opts}</select></label><button>Save</button></form>")

    @staticmethod
    def notice(p) -> dict | None:
        """A notification of new messages ({"title", "body", "url"}), drawn from what `p` reads."""
        got = p.notice()
        if got is None:
            return None
        base = {"person": "/app/messages/", "group": "/app/groups/", "room": "/app/rooms/"}[got["kind"]]
        return {"title": got["title"], "body": got["body"], "url": base + urllib.parse.quote(got["id"])}

    @staticmethod
    def _look_form(sess: Session, lk: dict) -> str:
        """How messages are drawn for me: math in them, and pictures whole or cropped."""
        fits = "".join(f"<option value={v}{' selected' if lk['fit'] == v else ''}>{n}</option>"
                       for v, n in (("original", "Whole"), ("square", "Cropped square")))
        return (f"<h2>Messages</h2><form method=post action=/app/chat/look class=look-settings>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/chat><div class=look-fields>"
                f"<label class=check><input type=checkbox name=math value=1{' checked' if lk['math'] else ''}> "
                "Math in messages</label>"
                f"<label>Pictures <select name=fit>{fits}</select></label></div><button>Save</button></form>")

    @staticmethod
    def _top(f: str | None, q: str) -> str:
        """Chat's views, above its list (as the posts' and the gallery's), and its tools: search,
        New, Settings. `f`: the list shown (None: none, as for a search)."""
        tabs = [(k, label, "/app/messages" + ("?f=" + k if k else ""), 0)
                for k, label in (("", "All"), ("people", "People"), ("groups", "Groups"), ("rooms", "Rooms"))]
        return view_head(tabs, f if f is not None else "-", search_tool("/app/messages", q, "Search messages")
                         + new_tool("/app/new-chat", "New") + gear("chat"))

    def _search(self, acct: Account, q: str, before: str | None) -> str:
        """Messages found by this device's index (`Profile.search_messages`):
        each opens its conversation at that message."""
        got = acct.p.search_messages(q[:200], 30, before)
        local = self.web.local_names()
        rows = []
        for r in got["results"]:
            base = {"person": "/app/messages/", "group": "/app/groups/", "circle": "/app/circle/",
                    "room": "/app/rooms/"}[r["kind"]]
            name = _who(r["name"], r["id"], local) if r["kind"] == "person" else \
                r["name"] or {"group": "Unnamed group", "circle": "A circle", "room": "A room"}[r["kind"]]
            href = base + urllib.parse.quote(r["id"]) + (f"?from={urllib.parse.quote(r['open'])}" if r["open"] else "")
            rows.append(f"<a class=chat-row href='{href}'><span class=kind>{GLOBE if r['kind'] == 'room' else LOCK}"
                        "</span><span class=chat-name>"
                        f"{_e(name)}<span class=last>{'You: ' if r['mine'] else ''}{_e(_short(r['text'], 140))}"
                        f"</span></span><span class=when>{at_label(r['at'])}</span></a>")
        more = (f"<a class=earlier href='/app/messages?q={urllib.parse.quote(q)}&before={got['more']}'>More</a>"
                if got["more"] else "")
        away = "<p class=muted>Your other device didn't answer.</p>" if got["remote"] == "unreachable" else ""
        return (f"{self._top(None, q)}{away}"
                + (f"<div class=chat-rows>{''.join(rows)}</div>{more}" if rows else "<p class=muted>Nothing found.</p>"))

    @staticmethod
    def _index_form(sess: Session, pol: dict, hosts: list[dict]) -> str:
        """What this device indexes for search (its own choice: `chat.search`)."""
        def opt(v, label, cur):
            return f"<option value='{'' if v is None else v}'{' selected' if v == cur else ''}>{label}</option>"

        checks = "".join(f"<label class=check><input type=checkbox name={k}{' checked' if pol[k] else ''}> {label}</label>"
                         for k, label in choices.SEARCH_KINDS)
        days = "".join(opt(d, label, pol["days"]) for d, label in choices.SEARCH_DAYS)
        mb = "".join(opt(m, label, pol["max_mb"]) for m, label in choices.SEARCH_SPACE)
        remote = ""
        if hosts:
            remote = ("<label>Also search on <select name=remote>"
                      + "".join(opt(w, _e(label), pol["remote"]) for w, label in choices.search_remotes(hosts))
                      + "</select></label>")
        answer = (f"<label class=check><input type=checkbox name=answer{' checked' if pol['answer'] else ''}> "
                  f"{choices.SEARCH_ANSWER}</label>")
        return (f"<h2>Search on this device ({choices.size(pol['bytes'])})</h2>"
                f"<form method=post action=/app/chat/search-index>{csrf(sess)}"
                f"<input type=hidden name=back value=/app/settings/chat>{checks}"
                f"<label>Index <select name=days>{days}</select></label>"
                f"<label>Space <select name=max_mb>{mb}</select></label>{remote}{answer}"
                "<button>Save</button>"
                "</form>")

    @staticmethod
    def _storage_form(sess: Session, got: dict) -> str:
        """What the browser device keeps of messages and circles (`coulomb.keep`: its own choice)."""
        def opt(v, label, cur):
            return f"<option value='{'' if v is None else v}'{' selected' if v == cur else ''}>{label}</option>"

        rows = ""
        for k in got["kinds"]:
            if not k["private"]:
                continue  # (followed sites are the server's to read)
            kind, lim = k["name"], got["policy"][k["name"]]
            days = "".join(opt(d, lab, lim["days"]) for d, lab in choices.KEEP_DAYS)
            mb = "".join(opt(m, lab, lim["mb"]) for m, lab in choices.KEEP_SPACE) if k["sizes"] else ""
            rows += (f"<fieldset><legend>{_e(k['label'])} ({choices.size(got['bytes'][kind] or 0)})</legend>"
                     f"<select name={kind}.days>{days}</select>"
                     + (f"<select name={kind}.mb>{mb}</select>" if mb else "") + "</fieldset>")
        return (f"<h2>Kept on this device</h2>"
                f"<form method=post action=/app/chat/storage>{csrf(sess)}"
                f"<input type=hidden name=back value=/app/settings/chat>{rows}<button>Save</button>"
                "</form>")

    @staticmethod
    def _set_storage(p, form: dict):
        def num(v):
            return int(v) if str(v or "").strip() else None

        for k in p.storage()["kinds"]:
            kind = k["name"]
            if f"{kind}.days" in form:
                p.set_storage(kind, num(form[f"{kind}.days"]), num(form.get(f"{kind}.mb")))

    def _new_chat(self, acct: Account, sess: Session, to: str = "") -> str:
        """To: the people I follow, narrowed as it's typed (app.js; without scripts, by the form);
        a group or a room instead; a room joined by its address."""
        p = acct.p
        local = self.web.local_names()
        want = to.strip().lower()
        who = [(_who(f["name"], f["identity"], local), f["identity"]) for f in p.following()]
        people = "".join(f"<li><a href='/app/messages/{urllib.parse.quote(i)}'>{_e(n)}</a></li>"
                         for n, i in sorted(who, key=lambda x: x[0].lower()) if want in n.lower())
        rooms = p.rooms()
        if not who:
            found = "<p class=muted>You aren't following anyone yet. <a href=/app/people>Find people</a></p>"
        else:
            found = (f"<ul class='plain to-list'>{people}</ul>"
                     f"<p class='muted to-none'{'' if want and not people else ' hidden'}>No one by that name.</p>")
        others = [f"{LOCK} <a href=/app/groups/new>New group</a>"]
        if rooms["can_create"]:
            others.append(f"{GLOBE} <a href=/app/rooms/new>New room</a>")
        if rooms.get("listing"):
            others.append("<a href=/app/rooms/browse>Browse rooms</a>")
        return ("<h2>New message</h2>"
                "<form method=get action=/app/new-chat class=to-field><label>To "
                f"<input type=search name=to value='{_e(to)}' autocomplete=off autofocus data-filter=.to-list "
                "placeholder=Name></label></form>"
                + found + f"<p class=to-others>{' · '.join(others)}</p>"
                + "<details class=join-room><summary>Join a room by address</summary>"
                + self._join_page(sess, "") + "</details>")

    # --- one conversation screen --------------------------------------------------------------

    def _split(self, acct: Account, query: dict, kind: str, current: str, head: str, thread, compose,
               extra: str = "", alone: bool = False) -> str:
        """The conversation, with the list beside it on a wide screen (`kind`
        and `current`: what's open, for the page's script). `thread` and
        `compose` are made only if wanted: a fragment (X-Part: "<kind>/<id>|
        chat,aside,compose") has just the pieces asked for, in the same
        wrappers, so the script swaps them in by the same selectors."""
        want = _wanted(query, f"{kind}/{current}")

        def rows():
            if alone:  # (a circle's chat: the list of the account's chats isn't part of its space)
                return ""
            return (f"<div class=chat-rows>{self._rows(self._count(acct, but=current), self.web.local_names(), current)}"
                    "</div>")

        def chat():
            return f"{head}{extra}<div class=thread>{thread()}</div>"

        if "older" in want:  # (a page of older messages, for the script to put above the ones shown)
            return Fragment(f"<div class=thread>{thread()}</div>")
        if want:
            return Fragment(f"<aside class=chat-aside>{rows() if 'aside' in want else ''}</aside>"
                            f"<section class=chat-main>{chat() if 'chat' in want else ''}"
                            f"{compose() if 'compose' in want else ''}</section>")
        aside = "" if alone else (f"<aside class=chat-aside><div class=chat-top><b>Chat</b>"
                                  f"<a class=new-chat href=/app/new-chat>+ New</a></div>{rows()}</aside>")
        return (f"<div class='chat-split{' alone' if alone else ''}'>{aside}"
                f"<section class=chat-main data-chat='{_e(kind)}/{_e(current)}'>{chat()}{compose()}</section></div>")

    @staticmethod
    def _head(title: str, private: bool, sub: str, info: str, back: str = "/app/messages", pic: str = "") -> str:
        return (f"<div class=chat-head><a class=back href={back} title='Back'>←</a>{pic}"
                f"<div><h2>{_e(title)} <span title='{'end-to-end encrypted' if private else 'anyone can read it'}'>"
                f"{LOCK if private else GLOBE}</span></h2><p class=muted>{sub}</p></div>"
                f"<a class=info href='{info}' title='About'>ⓘ</a></div>")

    def _thread(self, d: dict, acct: Account, sess: Session, query: dict) -> str:
        """A page of messages (the newest; ?before=: an older page; ?from=:
        everything since a place, to refresh what the script shows), with
        day separators; in groups and rooms each run of one sender's
        messages is named once. The script loads older pages as the thread
        is scrolled back, and puts them above."""
        msgs = d["msgs"]
        out, day, prev = [], None, None
        if d.get("from"):  # (the place of the oldest shown: the script refreshes from there)
            out.append(f"<i class=page-from hidden data-from='{_e(d['from'])}'></i>")
        if d.get("older"):
            older = urllib.parse.quote(d["older"])
            out.append(f"<a class=earlier href='{d['here']}?before={older}' data-before='{_e(d['older'])}'>"
                       "Earlier messages</a>")
        for m in msgs:
            dd = day_of(m.get("at") or 0)
            if dd != day:
                day, prev = dd, None
                out.append(f"<div class=day>{day_label(m.get('at') or 0)}</div>")
            if "notice" in m:
                gone = button(sess, "messages/dismiss", "Dismiss", d["here"], id=m["id"]) if m.get("unopened") else ""
                out.append(f"<div class='msg notice'>{_e(m['notice'])}{gone}</div>")
                prev = None
                continue
            run = prev is not None and prev.get("from") == m.get("from") and \
                (m.get("at") or 0) - (prev.get("at") or 0) < RUN_MS
            if d["names"] and not m.get("mine") and not run:
                out.append(f"<div class=sender>{_e(m.get('who') or '')}</div>")
            out.append(self._bubble(m, d, sess))
            prev = m
        if query.get("before"):
            out.append(f"<a class=latest href='{d['here']}'>Latest messages</a>")
        return "".join(out) or "<p class=muted>No messages yet.</p>"

    def _bubble(self, m: dict, d: dict, sess: Session, more: bool = True) -> str:
        """One message: what it answers, its text, its reactions, and "…" (a
        link to its actions: `_menu`, which the page's script opens in place)."""
        how = d["how"](m)
        mine, ref = m.get("mine"), how.get("ref")
        anchor = f"m-{m['id']}"
        quote = ""
        if m.get("reply"):
            r = m["reply"]
            quote = (f"<div class=msg-reply>{_e(r.get('name') or '')}{': ' if r.get('name') else ''}"
                     f"{_e(_short(r.get('text') or '', 80))}</div>")
        look = d.get("look") or {}
        said = m.get("handles") or {}  # (whom its @handles mean, and which squares its +names)
        text = "<i>deleted</i>" if m.get("deleted") else \
            render_text(m.get("text") or "", features=("math",) if look.get("math") else (),
                        at_href=square_refs.href(lambda h: _person_href(said, h), m.get("squares") or {}, square_href))
        if not m.get("deleted"):
            base = f"/app/chat-media/{urllib.parse.quote(d['cid'], safe='')}/{urllib.parse.quote(str(ref or ''))}/"
            imgs = "".join(f"<img src='{base}{i}' alt='{_e(img.get('alt') or '')}' loading=lazy>" for i, img in enumerate(m.get("images") or []) if ref is not None)
            fit = " fit-square" if look.get("fit") == "square" else ""
            text += f"<div class='msg-images{fit}'>{imgs}</div>" if imgs else ""
            if m.get("link"):
                c = m["link"]
                inner = f"<b>{_e(c.get('name') or '')}</b> {_e(_short(c.get('text') or '', 140))}"
                text += (f"<a class=msg-link href='/app/post/{urllib.parse.quote(c['id'])}'>{inner}</a>"
                         if self.web.has("social") else f"<div class=msg-link>{inner}</div>")
        if m.get("withheld") is not None:  # (your own, that this server doesn't carry)
            text += withheld_note(m["withheld"])
        meta = (f"<div class=meta>{stamp(m.get('at') or 0, 'hm')}"
                f"{' · edited' if m.get('edited') else ''}{' · hidden by a moderator' if m.get('hidden') else ''}"
                "</div>")
        cls = "msg" + (" mine" if mine else "") + (" hidden" if m.get("hidden") else "") + (" new" if m.get("new") else "")
        if ref is None or m.get("deleted"):
            return f"<div class='{cls}' id={anchor}>{quote}{text}{meta}</div>"
        chips = "".join(
            button(sess, how["react"], f"{esc(k)} {v['n']}", f"{d['here']}#{anchor}",
                   "chip mine" if v["mine"] else "chip", tip=", ".join(v.get("names") or []), key=k,
                   on="" if v["mine"] else "1", **how["fields"])
            for k, v in (m.get("reactions") or {}).items())
        link = (f"<a class=more href='/app/menu/{d['kind']}/{urllib.parse.quote(d['cid'])}?m="
                f"{urllib.parse.quote(str(ref))}' title='Reply, react{', edit' if mine else ''}'>…</a>") if more else ""
        return (f"<div class='{cls}' id={anchor} data-ref='{_e(str(ref))}'>{quote}{text}"
                + (f"<div class=chips>{chips}</div>" if chips else "")
                + f"<div class=msg-foot>{meta}{link}</div></div>")

    def _menu(self, m: dict, d: dict, acct: Account, sess: Session) -> str:
        """A message's actions: reply and edit (in the box), react, delete,
        and moderators' hide and ban."""
        how = d["how"](m)
        here, ref, fields = d["here"], how["ref"], how["fields"]
        back = f"{here}#m-{m['id']}"
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in fields.items())
        hidden += f"<input type=hidden name=back value='{_e(back)}'><input type=hidden name=on value=1>"
        quick = [*acct.recent, *(k for k in render.REACTIONS if k not in acct.recent)][:8]
        picks = "".join(f"<button class=quiet name=key value='{_e(k)}' title='React with {_e(k)}'>{_e(k)}</button>"
                        for k in quick)
        q = urllib.parse.quote(str(ref))
        acts = [f"<a href='{here}?reply={q}#compose'>Reply</a>"]
        if m.get("mine"):
            acts += [f"<a href='{here}?edit={q}#compose'>Edit</a>",
                     button(sess, how["delete"], "Delete for everyone", here, confirm="Delete this message for everyone?", **fields)]
        return (f"<div class=msg-menu><div class=menu>{' '.join(acts)}</div>"
                f"<form method=post action=/app/{how['react']} class=picks>{csrf(sess)}{hidden}{picks}</form>"
                f"<form method=post action=/app/{how['react']} class='custom bar-form'>{csrf(sess)}{hidden}"
                f"<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"placeholder='Search emoji' aria-label='Search emoji'><button>React</button>"
                f"<div class=candidates data-limit=24></div></form>{how.get('more', '')}</div>")

    def _menu_page(self, acct: Account, sess: Session, kind: str, cid: str, query: dict) -> str:
        """GET /app/menu/<kind>/<id>?m=<ref>: one message's actions (a page;
        the script asks for the menu alone: X-Part "<kind>/<id>|menu")."""
        d = self._load(acct, sess, kind, cid, {})
        if isinstance(d, str):
            return f"<p class=err>{_e(d)}</p>"
        m = d["find"](query.get("m", ""))
        if m is None:
            return f"<p class=muted>That message isn't here.</p><p><a href='{d['here']}'>← Back</a></p>"
        if "menu" in _wanted(query, f"{kind}/{cid}"):
            return Fragment(self._menu(m, d, acct, sess))
        return (f"<p><a href='{d['here']}#m-{m['id']}'>← Back</a></p><div class=thread>{self._bubble(m, d, sess, False)}"
                f"</div>{self._menu(m, d, acct, sess)}")

    def _load(self, acct: Account, sess: Session, kind: str, cid: str, query: dict) -> dict | str:
        """(`_load_chat`, and "look": how messages are drawn for me: math, pictures' fit)"""
        d = self._load_chat(acct, sess, kind, cid, query)
        if isinstance(d, dict):
            d["look"] = acct.p.preferences()["chat_look"]
        return d

    def _load_chat(self, acct: Account, sess: Session, kind: str, cid: str, query: dict) -> dict | str:
        """What a chat shows: {"kind", "cid", "msgs" (a page: `_page_of`),
        "older" (the cursor of the page before, or None), "find" (ref → a
        message, shown or not), "how" (a message's actions), "here", "names"
        (senders named), "head", "extra", "compose" (query → the box), "mark"
        (it's read)}; or why not (str)."""
        p = acct.p
        page = _page_of(query, f"{kind}/{cid}")
        local = self.web.local_names()
        q = urllib.parse.quote(cid)
        if kind == "person":
            got = p.conversation_page(cid, **page)
            msgs = got["messages"]
            name = _who(next((c["name"] for c in p.conversations() if c["identity"] == cid), ""), cid, local)
            here = "/app/messages/" + q
            extra = ""
            if cid in local and cid != acct.identity and cid not in {f["identity"] for f in p.following()}:
                extra = button(sess, "follow", f"Follow {esc(local[cid])}", here, identity=cid,
                               location=self.web.host.site_url(local[cid]))
            for m in msgs:
                m["who"] = "You" if m.get("mine") else name
                m["from"] = acct.identity if m.get("mine") else cid
            def find_person(ref):
                m = next((m for m in msgs if str(m.get("ref") or "") == ref and "notice" not in m), None) \
                    or (p.find_message(cid, ref) if ref else None)
                if m is not None and not m.get("deleted"):
                    m.setdefault("who", "You" if m.get("mine") else name)
                    m.setdefault("from", acct.identity if m.get("mine") else cid)
                    return m
                return None

            return {"kind": kind, "cid": cid, "msgs": msgs, "older": got["older"], "from": got["from"],
                    "find": find_person,
                    "here": here, "names": False, "extra": self._health(acct, sess, cid, here) + extra,
                    "head": self._head(name, True, "end-to-end encrypted", "/app/info/person/" + q,
                                       pic=_avatar(p.profile_of(cid), cid, 40)),
                    "how": lambda m: {"ref": m.get("ref"), "react": "messages/react", "delete": "messages/delete",
                                      "fields": {"conv": cid, "ref": m.get("ref")}},
                    "compose": lambda query: self._composer(
                        sess, here, find_person, query, "send", {"identity": cid}, "messages/edit",
                        lambda m: {"conv": cid, "ref": m["ref"]}, "Message"),
                    "mark": lambda: msgs and p.mark_read(cid)}
        if kind == "group":
            try:
                g = p.group(cid, **page)
            except ValueError as e:
                return str(e)
            here = "/app/groups/" + q
            msgs = g["messages"]
            for m in msgs:
                m["who"] = "You" if m.get("mine") else _who(m.get("name") or "", m.get("from") or "", local)
            root = g.get("root")  # (a circle group: the circle whose rooms these are)
            space = root[len("circle-"):] if g.get("space") and root else None  # (a space's chat, in the space)
            def find_group(ref):
                m = next((m for m in msgs if str(m.get("ref") or "") == ref and "notice" not in m), None) \
                    or (p.find_message(cid, ref) if ref else None)
                if m is not None and not m.get("deleted"):
                    m.setdefault("who", "You" if m.get("mine") else _who(
                        m.get("name") or "", m.get("from") or "", local))
                    return m
                return None

            return {"kind": kind, "cid": cid, "msgs": msgs, "older": g["older"], "from": g["from"],
                    "find": find_group,
                    "here": here, "names": True,
                    "extra": (self._room_bar(acct, root, cid) if root else "")
                    + ("" if space else self._health(acct, sess, cid, here)),
                    "space": space,
                    "head": self._head(g["name"] or "Unnamed group", True,
                                       f"{len(g['members'])} in the group · end-to-end encrypted",
                                       f"/app/circle/{space}/members" if space else "/app/info/group/" + q,
                                       f"/app/circle/{space}" if space else "/app/messages"),
                    "how": lambda m: {"ref": m.get("ref"), "react": "messages/react", "delete": "messages/delete",
                                      "fields": {"conv": cid, "ref": m.get("ref")}},
                    "compose": lambda query: self._composer(
                        sess, here, find_group, query, "groups/send", {"group": cid}, "messages/edit",
                        lambda m: {"conv": cid, "ref": m["ref"]}, "Message the group"),
                    "mark": lambda: any("notice" not in m for m in msgs) and p.mark_read(cid)}
        try:
            r = p.room(cid, **page)
        except ValueError as e:
            return str(e)
        here = "/app/rooms/" + q
        if not r["ready"]:
            return {"kind": kind, "cid": cid, "msgs": [], "older": None, "find": lambda ref: None, "here": here,
                    "names": True, "extra": "", "head": "", "waiting": True, "how": lambda m: {},
                    "compose": lambda query: button(sess, "rooms/leave", "Leave", here, room=cid, confirm="Leave this room?"),
                    "mark": lambda: None}
        mods = {x["identity"] for x in r["mods"]} | {r["owner"]}
        for m in r["messages"]:
            m["ref"] = m["id"]
            m["who"] = "You" if m["mine"] else (m["name"] or short_text(m["from"]))

        def how(m):
            more = ""
            if r["mod"]:
                more = button(sess, "rooms/hide", "Unhide" if m["hidden"] else "Hide", here, room=cid, msg=m["id"],
                              on="" if m["hidden"] else "1")
                if not m["mine"] and m["from"] not in mods | {acct.identity} or r["mine"] and m["from"] != r["owner"]:
                    more += " " + button(sess, "rooms/ban", f"Ban {_e(m['name'] or 'them')}", here, room=cid,
                                         identity=m["from"], on="1", confirm=f"Ban {m['name'] or 'them'} from this room?")
            return {"ref": m["id"], "react": "rooms/react", "delete": "rooms/delete",
                    "fields": {"room": cid, "msg": m["id"]}, "more": f"<div class=mod-acts>{more}</div>" if more else ""}

        def find_room(mid):
            m = next((m for m in r["messages"] if m["id"] == mid), None) or (p.room_message(cid, mid) if mid else None)
            if m is not None:
                m["ref"] = m["id"]
                m.setdefault("who", "You" if m["mine"] else (m["name"] or short_text(m["from"])))
            return m

        return {"kind": kind, "cid": cid, "msgs": r["messages"], "older": r["older"], "from": r["from"],
                "find": find_room,
                "here": here, "names": True, "extra": "",
                "head": self._head(r["name"], False, _e(r["about"]) if r["about"] else "anyone can read it",
                                   "/app/info/room/" + q),
                "how": how,
                "compose": (lambda query: withheld_note(r["withheld"], "This room isn't shown on this server"))
                if r.get("withheld") is not None else
                (lambda query: "<div class=compose-wrap><p class=muted>Ask someone in the room to add you.</p></div>")
                if r.get("static") and not r.get("member") else lambda query: self._composer(
                    sess, here, find_room, query, "rooms/say", {"room": cid}, "rooms/edit",
                    lambda m: {"room": cid, "msg": m["id"]}, "Say something"),
                "mark": lambda: p.mark_room_read(cid)}

    @staticmethod
    def _health(acct: Account, sess: Session, cid: str, here: str) -> str:
        """A line under the head when this device can't read everything here, with a button
        that asks again now."""
        h = acct.p.chat_health(cid)
        n = h["unopened"]
        text = {"stuck": "This device can't read new messages here yet",
                "catching-up": "Catching up",
                "waiting": f"{n} message{'s' if n != 1 else ''} not opened yet"}.get(h["state"])
        if text is None:
            return ""
        fix = "" if h["state"] == "catching-up" else button(sess, "messages/fix", "Ask again", here, conv=cid)
        return f"<div class=chat-health>{text}{fix}</div>"

    def _chat_page(self, acct: Account, sess: Session, kind: str, cid: str, query: dict) -> str:
        """A conversation, a group or a room (`_split`: with the list beside it)."""
        d = self._load(acct, sess, kind, cid, query)
        if isinstance(d, str):
            return f"<p class=err>{_e(d)}</p>"
        if not query.get("before"):  # (an older page isn't reading what's new)
            d["mark"]()
        if d.get("waiting"):
            return self._split(acct, query, kind, cid, "", lambda: "<p class=muted>Reading the room…</p>",
                               lambda: d["compose"](query))
        return self._split(acct, query, kind, cid, d["head"], lambda: self._thread(d, acct, sess, query),
                           lambda: d["compose"](query), d["extra"], alone=bool(d.get("space")))

    @staticmethod
    def _composer(sess: Session, here: str, find, query: dict, send: str, to: dict, edit: str,
                  ref_fields, placeholder: str) -> str:
        """The box at the bottom: a new message, or (?reply=) a reply, or (?edit=) an edit of mine
        (`find`: ref → the message, wherever it is in the chat)."""
        reply = find(query["reply"]) if query.get("reply") else None
        editing = find(query["edit"]) if query.get("edit") else None
        if editing is not None and not editing.get("mine"):
            editing = None
        fields = {**to, "back": here}
        banner, text, action = "", "", send
        if editing is not None:
            banner = "Editing your message"
            text, action = editing.get("text") or "", edit
            fields = {**ref_fields(editing), "back": here}
        elif reply is not None:
            banner = f"Replying to {reply.get('who') or 'them'}: {_short(reply.get('text') or '', 60)}"
            fields["reply"] = str(reply["ref"])
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in fields.items())
        return ("<div class=compose-wrap>"
                + (f"<div class=compose-banner>{_e(banner)} <a href='{here}#compose' title=Cancel>✕</a></div>"
                   if banner else "")
                + f"<form method=post action=/app/{action} class='compose chat-compose' id=compose "
                "enctype=multipart/form-data"
                f"{' data-edit' if editing is not None else ' data-outbox'}>{csrf(sess)}"
                f"{hidden}{'' if editing is not None else pics_list()}<textarea name=text rows=2 aria-label='{_e(placeholder)}' placeholder='{_e(placeholder)}'"
                f" data-mention='{_e(next(f'{k}:{v}' for k, v in to.items()))}'"
                f"{' autofocus' if banner else ''}>{_e(text)}</textarea>"
                + ("" if editing is not None else
                   pics_button(label=False))
                + preview_button() + "<button data-hold=preview>"
                + f"{'Save' if editing is not None else 'Send'}</button></form></div>")

    @staticmethod
    def _image(acct: Account, conv: str, ref: str, i: str):
        from coulomb.media import sniff

        try:
            got = acct.p.message_image(conv, ref, int(i))
        except ValueError:
            got = None
        raw = base64.b64decode(got["data"]) if got else None
        if raw is None or sniff(raw) is None:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return 200, {"Content-Type": sniff(raw), "Cache-Control": "private, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, raw

    def _conversation(self, acct: Account, sess: Session, who: str, query: dict) -> str:
        self._receive(acct, 3)
        return self._chat_page(acct, sess, "person", who, query)

    # --- groups -------------------------------------------------------------------------------

    def _new_group(self, acct: Account, sess: Session) -> str:
        fs = acct.p.following()
        local = self.web.local_names()
        who = "".join(f"<label class=check><input type=checkbox name=who-{i} value='{_e(f['identity'])}'> "
                      f"{_e(_who(f['name'], f['identity'], local))}</label>" for i, f in enumerate(fs))
        if not fs:
            return "<p class=muted>Follow someone first (People).</p>"
        keys = ""
        if "mls" in acct.p.groups()["schedules"]:  # (C.G.4: a setting of the group, offered with a log service)
            keys = ("<label>Keys <select name=schedule><option value=epoch selected>Shared keys (no live service)"
                    "</option><option value=mls>MLS (forward secrecy, through your log service)</option>"
                    "</select></label>")
        return (f"<form method=post action=/app/groups/new>{csrf(sess)}"
                "<input type=hidden name=back value=/app/groups/new>"
                "<label>Name <input name=name maxlength=80 placeholder='e.g. Book club'></label>"
                f"{keys}<h2>Who's in it</h2>{who}<button>Create group</button></form>")

    @staticmethod
    def _room_bar(acct: Account, root: str, current: str) -> str:
        """A circle's rooms, as tabs above its chat (C.G.3): its default room,
        the rooms every member sees, the private rooms I'm in; and a new one."""
        try:
            rooms = acct.p.group_rooms(root)["rooms"]
        except ValueError:
            return ""
        tabs = "".join(
            f"<a href='/app/groups/{urllib.parse.quote(r['id'])}'{' class=on' if r['id'] == current else ''}>"
            + ("# " if i else "") + ("🔒 " if r["private"] and i else "") + f"{_e(r['name'] or 'Unnamed')}</a>"
            for i, r in enumerate(rooms))
        return (f"<nav class='chat-tabs chat-rooms' aria-label=Rooms>{tabs}"
                f"<a class=new-room href='/app/groups/new-room/{urllib.parse.quote(root)}'>+ Room</a></nav>")

    def _new_circle_room(self, acct: Account, sess: Session, gid: str) -> str:
        p = acct.p
        try:
            g = p.group(gid, limit=1)
        except ValueError as e:
            return f"<p class=err>{_e(e)}</p>"
        if not g.get("root") or g["root"] != gid:
            return "<p class=err>Rooms are made in a circle's group.</p>"
        local = self.web.local_names()
        others = [m for m in g["members"] if not m["me"]]
        who = "".join(f"<label class=check><input type=checkbox name=who-{i} value='{_e(m['identity'])}'> "
                      f"{_e(_who(m['name'], m['identity'], local))}</label>" for i, m in enumerate(others))
        back = "/app/groups/" + urllib.parse.quote(gid)
        return (f"<p><a href='{back}'>← {_e(g['name'] or 'Back')}</a></p>"
                f"<form method=post action=/app/groups/new-room>{csrf(sess)}"
                f"<input type=hidden name=group value='{_e(gid)}'>"
                f"<input type=hidden name=back value='/app/groups/new-room/{urllib.parse.quote(gid)}'>"
                "<label>Name <input name=name maxlength=100 required placeholder='e.g. Planning'></label>"
                "<label>About <input name=about maxlength=1000 placeholder='optional'></label>"
                f"<label class=check><input type=checkbox name=private value=1> Private: only the people "
                f"I pick below can see it</label>"
                + (f"<h2>Who's in a private room</h2>{who}" if who else "")
                + f"<p class=muted>Otherwise everyone in {_e(g['name'] or 'the circle')} sees the room. "
                "Either way, nobody outside the circle can.</p><button>Create room</button></form>")

    def _create_circle_room(self, acct: Account, form: dict) -> dict:
        private = bool(form.get("private"))
        who = [v for k, v in form.items() if k.startswith("who-")] if private else []
        rid = acct.p.create_group_room(form.get("group", ""), form.get("name", ""), form.get("about", ""),
                                       private, who)["id"]
        acct.last_group = rid
        return {"go": "/app/groups/" + urllib.parse.quote(rid)}

    def _group(self, acct: Account, sess: Session, gid: str, query: dict) -> str:
        self._receive(acct, 3)
        return self._chat_page(acct, sess, "group", gid, query)

    def _create(self, acct: Account, form: dict) -> dict:
        who = [v for k, v in form.items() if k.startswith("who-")]
        schedule = form.get("schedule") if form.get("schedule") in ("epoch", "mls") else "epoch"
        gid = acct.p.create_group(form.get("name", ""), who, schedule)["id"]
        acct.last_group = gid
        return {"go": "/app/groups/" + urllib.parse.quote(gid)}

    def _leave(self, acct: Account, gid: str) -> dict:
        acct.last_group = None
        acct.p.leave_group(gid)
        return {"go": "/app/messages", "flash": "You left the group."}

    # --- rooms --------------------------------------------------------------------------------

    def _room(self, acct: Account, sess: Session, rid: str, query: dict) -> str:
        if time.time() - acct.received >= 3:
            acct.received = time.time()
            self._read_room(acct, rid)
        return self._chat_page(acct, sess, "room", rid, query)

    @staticmethod
    def _go_room(out: dict) -> dict:
        return {"go": "/app/rooms/" + urllib.parse.quote(out["id"])}

    def _join(self, acct: Account, code: str) -> dict:
        out = acct.p.join_room(code)
        try:
            acct.p.sync()  # (the room's owner, then its log: so the room shows at once)
        except Exception as e:  # noqa: BLE001 -- the background sync tries again
            print(f"web: reading a room for {acct.name}: {e}", file=sys.stderr, flush=True)
        return self._go_room(out)

    @staticmethod
    def _room_react(acct: Account, form: dict):
        key, on = (form.get("key") or form.get("custom") or "").strip(), form.get("on") == "1"
        if not key:
            raise ValueError("choose a reaction")
        acct.p.room_react(form["room"], form["msg"], key, on)
        if on:
            acct.recent = [key, *(k for k in acct.recent if k != key)][:12]

    def _read_room(self, acct: Account, rid: str):
        """The room's new pointers, and whoever's new in it (on the account's thread)."""
        from coulomb.ids import parse_object

        p = acct.p
        try:
            room = parse_object(rid)
            if room not in p.chat.rooms.joined():
                return
            seq = p.chat.rooms._log(room)["seq"]
            if p.chat.rooms.read_logs(self.web.fetcher) or not p.chat.rooms.room(room):
                p.sync()  # (someone new: subscribe and read them; or the room itself isn't read yet)
            if p.chat.rooms._log(room)["seq"] != seq:
                acct.changed("chat")  # (every change in a room is a pointer: edits, reactions, hiding)
            self._count(acct)
        except Exception as e:  # noqa: BLE001 -- the next sync tries again
            print(f"web: room for {acct.name}: {e}", file=sys.stderr, flush=True)

    def _room_nudge(self, rid: str, by: Account):
        """Accounts here in the room: read what was just said."""
        for other in list(self.web.accounts.values()):
            if other is not by and other.client is not None:
                try:
                    other.pool.submit(self._read_room, other, rid)
                except RuntimeError:
                    pass

    def _new_room(self, acct: Account, sess: Session) -> str:
        listing = acct.p.rooms().get("listing")
        return (f"<form method=post action=/app/rooms/new>{csrf(sess)}"
                "<input type=hidden name=back value=/app/rooms/new>"
                "<label>Name <input name=name maxlength=80 required></label>"
                "<label>About <input name=about maxlength=500></label>"
                + ("<label class=check><input type=checkbox name=listed value=1 checked> List it on this server</label>"
                   if listing else "")
                + "<p class=muted>Anyone can read a room.</p><button>Make the room</button></form>")

    @staticmethod
    def _join_page(sess: Session, code: str) -> str:
        return (f"<form method=post action=/app/rooms/join>{csrf(sess)}"
                "<input type=hidden name=back value=/app/rooms/join>"
                f"<label>A room's address <input name=code value='{_e(code)}' required "
                "placeholder='https://…#c1o…'></label><button>Join</button></form>")

    def _browse(self, acct: Account, sess: Session) -> str:
        """The rooms this server's sequencer lists."""
        try:
            rooms = acct.p.listed_rooms()
        except Exception as e:  # noqa: BLE001 -- shown
            return f"<p class=err>Couldn't list the rooms: {_e(e)}</p>"
        rows = "".join(
            f"<tr><td>{GLOBE} {_e(x['name'])}<br><span class=muted>{_e(_short(x['about'], 80))}</span></td><td>"
            + (f"<a href='/app/rooms/{urllib.parse.quote(x['id'])}'>Open</a>" if x["joined"] else
               button(sess, "rooms/join", "Join", "/app/rooms/browse", "primary", code=x["code"]))
            + "</td></tr>" for x in rooms)
        return f"<table>{rows}</table>" if rows else "<p class=muted>No rooms listed here yet.</p>"

    # --- about a chat ---------------------------------------------------------------------------

    def _info(self, acct: Account, sess: Session, kind: str, cid: str) -> str:
        p = acct.p
        local = self.web.local_names()
        back = {"person": "/app/messages/", "group": "/app/groups/", "room": "/app/rooms/"}[kind] \
            + urllib.parse.quote(cid)
        here = f"/app/info/{kind}/{urllib.parse.quote(cid)}"
        top = f"<p><a href='{back}'>← Back to the chat</a></p>"
        if kind == "person":
            following = {f["identity"]: f for f in p.following()}
            name = _who(p.app.shown_name(_iid(cid)), cid, local)
            acts = (button(sess, "unfollow", "Unfollow", here, identity=cid) if cid in following else
                    button(sess, "follow", "Follow", here, "primary", identity=cid,
                           location=self.web.host.site_url(local[cid])) if cid in local else "")
            profile = f"<a href='/app/people/{urllib.parse.quote(cid)}'>Their posts</a> " if self.web.has("social") \
                else ""
            return (top + f"<h2>{_e(name)} {LOCK}</h2><p>{profile}{acts}</p>"
                    f"<dl class=whereabouts><dt>ID</dt><dd><code>{_e(cid)}</code></dd>"
                    + petname_rows(sess, cid, *_pet(acct, cid), here) + "</dl>")
        if kind == "group":
            try:
                g = p.group(cid, limit=1)  # (its members: no need for its messages)
            except ValueError as e:
                return top + f"<p class=err>{_e(e)}</p>"
            rows = "".join(
                f"<tr><td>{'You' if m['me'] else _e(_who(m['name'], m['identity'], local))}</td><td>"
                + ("" if m["me"] else button(sess, "groups/remove", "Remove", here, group=cid, identity=m["identity"],
                                                confirm=f"Remove {_who(m['name'], m['identity'], local)} from the group?"))
                + "</td></tr>" for m in g["members"])
            inside = {m["identity"] for m in g["members"]}
            others = [f for f in p.following() if f["identity"] not in inside]
            add = (f"<form method=post action=/app/groups/add class=bar-form>{csrf(sess)}"
                   f"<input type=hidden name=group value='{_e(cid)}'><input type=hidden name=back value='{_e(here)}'>"
                   "<select name=identity>" + "".join(
                       f"<option value='{_e(f['identity'])}'>{_e(_who(f['name'], f['identity'], local))}</option>"
                       for f in others) + "</select><button>Add</button></form>") if others else ""
            code = (f"<p class=muted>Group code: {copyable(g['code'])}</p>"
                    if g.get("code") else "")
            return (top + f"<h2>{_e(g['name'] or 'Unnamed group')} {LOCK}</h2>"
                    f"<h3>{len(g['members'])} in the group</h3><table>{rows}</table>{add}{code}"
                    + button(sess, "groups/leave", "Leave the group", "/app/messages", group=cid, confirm="Leave this group?"))
        try:
            r = p.room(cid, limit=1)  # (what it is: no need for its messages)
        except ValueError as e:
            return top + f"<p class=err>{_e(e)}</p>"
        join = f"{self.web.public}app/rooms/join?" + urllib.parse.urlencode({"code": r["code"]})
        return (top + f"<h2>{_e(r['name'] or 'A room')} {GLOBE}</h2>"
                + (f"<p class=bio>{_e(r['about'])}</p>" if r["about"] else "")
                + f"<h3>Its address</h3><p>{copyable(r['code'])}</p>"
                + (f"<p class=muted>On this server: {copyable(join, href=join)}</p>"
                   if self.web.public.startswith(("https://", "http://")) else "")  # (not the app with no server)
                + (self._room_people(acct, r, sess, here) if r.get("static") else "")
                + (self._moderating(r, sess, here) if r["mod"] else "")
                + button(sess, "rooms/leave", "Leave the room", "/app/messages", room=cid, confirm="Leave this room?"))

    def _room_people(self, acct: Account, r: dict, sess: Session, here: str) -> str:
        """Who's in a room with no sequencer (read from their sites), and, for them, adding
        someone they follow."""
        local = self.web.local_names()
        rows = "".join(f"<tr><td>{_e(_who(x['name'], x['identity'], local))}</td></tr>" for x in r["members"])
        inside = {x["identity"] for x in r["members"]}
        others = [f for f in acct.p.following() if f["identity"] not in inside]
        add = (f"<form method=post action=/app/rooms/add class=bar-form>{csrf(sess)}"
               f"<input type=hidden name=room value='{_e(r['id'])}'><input type=hidden name=back value='{_e(here)}'>"
               "<select name=identity>" + "".join(
                   f"<option value='{_e(f['identity'])}'>{_e(_who(f['name'], f['identity'], local))}</option>"
                   for f in others) + "</select><button>Add</button></form>") if others and r["member"] else ""
        return f"<h3>{len(r['members'])} in the room</h3><table>{rows}</table>{add}"

    @staticmethod
    def _room_add(acct: Account, form: dict):
        who = form.get("identity", "")
        f = next((f for f in acct.p.following() if f["identity"] == who), None)
        if f is None:
            raise ValueError("follow them first")
        acct.p.room_add(form["room"], who, f["location"])

    @staticmethod
    def _moderating(r: dict, sess: Session, here: str) -> str:
        """Moderators and the banned (the owner names moderators)."""
        rid = r["id"]

        def name(x):
            return _e(x["name"] or short_text(x["identity"]))

        mods = "".join(f"<tr><td>{name(x)}</td><td>"
                       + (button(sess, "rooms/mod", "Remove", here, room=rid, identity=x["identity"], on="")
                          if r["mine"] else "") + "</td></tr>" for x in r["mods"])
        add = ""
        if r["mine"] and r["people"]:
            add = (f"<form method=post action=/app/rooms/mod class=bar-form>{csrf(sess)}"
                   f"<input type=hidden name=room value='{_e(rid)}'><input type=hidden name=on value=1>"
                   f"<input type=hidden name=back value='{_e(here)}'><select name=identity>"
                   + "".join(f"<option value='{_e(x['identity'])}'>{name(x)}</option>" for x in r["people"])
                   + "</select><button>Make moderator</button></form>")
        banned = "".join(f"<tr><td>{name(x)}</td><td>"
                         + button(sess, "rooms/ban", "Unban", here, room=rid, identity=x["identity"], on="")
                         + "</td></tr>" for x in r["banned"])
        return ("<h3>Moderators</h3>" + (f"<table>{mods}</table>" if mods else "<p class=muted>Just the owner.</p>")
                + add + "<h3>Banned</h3>" + (f"<table>{banned}</table>" if banned else "<p class=muted>No one.</p>"))

    # --- receiving ------------------------------------------------------------------------------

    def _receive(self, acct: Account, at_most_every: float = 0):
        """New messages only (no followed sites): on the chat pages, and
        when another account here sends one."""
        if time.time() - acct.received < at_most_every:
            return
        acct.received = time.time()
        try:
            if acct.p.chat.receive():
                acct.changed("chat")  # (reactions and edits too, which the list doesn't show)
            self._count(acct)
        except Exception as e:  # noqa: BLE001 -- the next sync tries again
            print(f"web: messages for {acct.name}: {e}", file=sys.stderr, flush=True)

    @staticmethod
    def _check(acct: Account):
        """The light check for an open page: the sites of the people the
        account talks with too (a message that came no other way), not
        everyone it follows (the background sync reads them)."""
        try:
            if acct.p.receive()["changed"]:
                acct.changed("chat")
            Chat._count(acct)
        except Exception as e:  # noqa: BLE001 -- the next check tries again
            print(f"web: checking {acct.name}: {e}", file=sys.stderr, flush=True)

    def _nudge(self, identity: str):
        """An account here that was just sent a message: fetch it now."""
        for other in list(self.web.accounts.values()):
            if other.identity == identity and other.client is not None:
                try:
                    other.pool.submit(self._receive, other)
                except RuntimeError:
                    pass

    @staticmethod
    def _react(acct: Account, form: dict):
        key, on = (form.get("key") or form.get("custom") or "").strip(), form.get("on") == "1"
        if not key:
            raise ValueError("choose a reaction")
        acct.p.react_message(form["conv"], form["ref"], key, on)
        if on:
            acct.recent = [key, *(k for k in acct.recent if k != key)][:12]


def _policy_form(form: dict) -> dict:
    """The search index's choices from `_index_form` (unchecked boxes aren't sent)."""
    def num(v):
        return int(v) if str(v or "").strip() else None

    return {**{k: bool(form.get(k)) for k, _ in choices.SEARCH_KINDS}, "days": num(form.get("days")),
            "max_mb": num(form.get("max_mb")), "remote": form.get("remote") or None, "answer": bool(form.get("answer"))}


def _page_of(query: dict, target: str) -> dict:
    """Which page of a chat a request is for: an older one (?before=), what
    the script shows (?from=, or X-From when its X-Part names this chat:
    since its oldest, to refresh it), or the newest."""
    if query.get("before"):
        return {"limit": WINDOW, "before": query["before"]}
    since = query.get("from") or (query.get("_from") if _wanted(query, target) else None)
    if since:
        return {"limit": SHOWN_MAX, "after": since}
    return {"limit": WINDOW}


def _wanted(query: dict, target: str) -> set[str]:
    """The pieces an X-Part header asks of this page ("<target>|piece,..."):
    none (the whole page) unless it names this page."""
    got, _, pieces = (query.get("_part") or "").partition("|")
    return {p for p in pieces.split(",") if p} if got == target else set()


def _quietly(_out) -> None:
    """(What sending returns isn't for the page: a returned string is shown.)"""


CSS = (".chat-health{margin:.2rem 0 .6rem;font-size:.9rem;color:var(--muted)}.chat-health form{margin-left:.5rem}"
       ".msg.notice form{margin-left:.5rem}"
       ".msg-images{display:flex;flex-wrap:wrap;gap:.25rem;margin-top:.25rem}.msg-images img{max-width:min(16rem,100%);"
       "max-height:16rem;width:auto;height:auto;align-self:flex-start;object-fit:contain;border-radius:.4rem;display:block}.msg-link{display:block;margin-top:.3rem;padding:.3rem .5rem;"
       "border:1px solid var(--line);border-radius:.4rem;color:inherit;text-decoration:none;font-size:.9rem}"
       "img.embed,.msg-images img{cursor:zoom-in}"
       ".msg-images.fit-square img{width:8rem;height:8rem;object-fit:cover}"
       "form.chat-compose{flex-wrap:wrap}form.chat-compose textarea{min-width:0}"
       ".msg-reply{border-left:2px solid var(--accent);padding-left:.4rem;margin-bottom:.2rem;font-size:.85rem;"
       "color:var(--muted)}.msg .chips{display:flex;flex-wrap:wrap;gap:.25rem;margin-top:.25rem}"
       ".msg-menu{margin-top:.4rem;border-top:1px solid var(--line);padding-top:.3rem}"
       ".msg-menu form{margin:.3rem 0}.msg-menu .picks{display:flex;flex-wrap:wrap;gap:.15rem}"
       ".msg-menu .picks button.quiet{font-size:1.2rem;padding:.1rem .25rem}.msg-menu .menu{display:flex;gap:.8rem;"
       "flex-wrap:wrap;align-items:center;font-size:.9rem}"
       ".msg-foot{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 .5rem}.msg-foot .meta{flex:0 0 auto}"
       ".msg-foot .more{color:var(--muted);text-decoration:none;font-size:.85rem;padding:0 .3rem;border-radius:.3rem}"
       ".msg-foot .more:hover{background:var(--chip)}"
       "@media(hover:hover){.msg:not(:hover) .more:not(:focus-visible){opacity:0}}"
       ".thread .earlier{align-self:center;font-size:.85rem;margin:.3rem 0}"
       "main.wide .chat-row:hover{text-decoration:none}"
       ".msg.hidden{opacity:.55}.mod-acts{margin-top:.3rem;border-top:1px solid var(--line);padding-top:.3rem}"
       "main.wide{max-width:64rem}"
       ".to-field label{display:flex;align-items:center;gap:.6rem;margin:0}.to-field input{margin:0}"
       ".to-list li a{display:block;padding:.4rem .2rem}.to-others{margin:1rem 0}"
       ".chat-top{display:flex;align-items:center;gap:1rem;margin:.6rem 0}.chat-top .new-chat{margin-left:auto}"
       ".chat-tabs{display:flex;gap:.9rem}.chat-tabs a{text-decoration:none}.chat-tabs a.on{font-weight:600;"
       "border-bottom:2px solid var(--accent)}"
       ".chat-rooms{flex-wrap:wrap;font-size:.9rem;margin:-.2rem 0 .6rem;padding-bottom:.3rem;"
       "border-bottom:1px solid var(--line)}.chat-rooms .new-room{margin-left:auto;color:var(--muted)}"
       ".chat-rows{display:flex;flex-direction:column;border-top:1px solid var(--line)}"
       ".chat-row{display:flex;gap:.6rem;align-items:baseline;padding:.55rem .3rem;border-bottom:1px solid var(--line);"
       "color:var(--fg);text-decoration:none}.chat-row:hover{background:var(--card)}.chat-row.on{background:var(--chip)}"
       ".chat-row .chat-name{flex:1;min-width:0}.chat-row .pic{align-self:center;display:flex}.chat-row .last{display:block;color:var(--muted);font-size:.85rem;"
       "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.chat-row .when{color:var(--muted);font-size:.8rem;"
       "white-space:nowrap}.count{background:var(--accent);color:var(--bg);border-radius:.7rem;padding:0 .4rem;"
       "font-size:.75rem}"
       ".chat-split{display:grid;grid-template-columns:1fr;gap:1.5rem}.chat-aside{display:none}"
       "@media(min-width:64rem){.chat-split{grid-template-columns:18rem 1fr}.chat-aside{display:block}"
       ".chat-split.alone{grid-template-columns:minmax(0,1fr)}"
       ".chat-aside .chat-row .when{display:none}.chat-head .back{visibility:hidden}}"
       ".chat-head{display:flex;align-items:center;gap:.8rem;border-bottom:1px solid var(--line);margin-bottom:.6rem}"
       ".chat-head h2{margin:.4rem 0 0}.chat-head p{margin:0 0 .4rem}.chat-head .info{margin-left:auto;"
       "font-size:1.3rem;text-decoration:none}.chat-head .back{text-decoration:none;font-size:1.2rem}"
       ".thread .day{align-self:center;color:var(--muted);font-size:.8rem;margin:.6rem 0 .2rem}"
       ".thread .sender{font-size:.8rem;color:var(--muted);margin:.3rem 0 -.2rem .2rem}"
       ".compose-banner{display:flex;justify-content:space-between;gap:.5rem;background:var(--card);"
       "border-left:3px solid var(--accent);padding:.3rem .6rem;margin-top:.8rem;font-size:.85rem}"
       ".compose-banner a{text-decoration:none}.chat-compose{margin-top:.4rem}ul.plain{list-style:none;padding:0}"
       ".chat-info a,.chat-info code{overflow-wrap:anywhere}")
