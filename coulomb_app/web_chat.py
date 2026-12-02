"""The web front end's chat part (the "Matrix-like" projection): one-to-one
conversations and groups -- MLS when the account lists a sequencer (this
server's, if it runs one), else static-tier, through the members' sites
alone -- and public rooms (chat.rooms: anyone can read them; they need a
sequencer to make one). See hosted.py for the shell."""

from __future__ import annotations

import sys
import time
import urllib.parse
from typing import TYPE_CHECKING

from microblog import render
from microblog.schema import REACTION_MAX
from microblog.text import esc

from .webpage import Part, _body, _e, _short, _text, _when, _who, button, csrf

if TYPE_CHECKING:
    from .hosted import Account, Session


class Chat(Part):
    name = "chat"
    home = "/app/messages"

    def nav(self, acct, sess) -> list[str]:
        unread = f" <b class=dot>{acct.unread}</b>" if acct.unread else ""
        return [f"<a href=/app/messages>Messages{unread}</a>"]

    def page(self, parts, arg, acct, sess, query):
        page = self.web._page
        if parts == ["messages"]:
            return page(sess, "Messages", acct.run(self._messages, acct, sess))
        if parts[0] == "messages" and arg:
            return page(sess, "Messages", acct.run(self._conversation, acct, sess, arg))
        if parts == ["groups", "new"]:
            return page(sess, "New group", acct.run(self._new_group, acct, sess))
        if parts[0] == "groups" and arg:
            return page(sess, "Group", acct.run(self._group, acct, sess, arg))
        if parts == ["rooms", "new"]:
            return page(sess, "New room", acct.run(self._new_room, acct, sess))
        if parts == ["rooms", "join"]:
            return page(sess, "Join a room", self._join_page(sess, query.get("code", "")))
        if parts[0] == "rooms" and arg:
            return page(sess, "Room", acct.run(self._room, acct, sess, arg))
        return None

    def actions(self, acct, sess, form, files):
        p, gid, conv, ref = acct.p, form.get("group", ""), form.get("conv", ""), form.get("ref", "")
        reply = form.get("reply") or None
        return {
            "send": (lambda: p.send_message(form["identity"], _text(form, "text"), reply), None),
            "messages/react": (lambda: self._react(acct, form), None),
            "messages/edit": (lambda: p.edit_message(conv, ref, _text(form, "text")), "Edited."),
            "messages/delete": (lambda: p.delete_message(conv, ref), "Deleted."),
            "groups/new": (lambda: self._create(acct, form), None),
            "groups/send": (lambda: p.send_group(gid, _text(form, "text"), reply), None),
            "groups/add": (lambda: p.group_add(gid, form["identity"]), "Added."),
            "groups/remove": (lambda: p.group_remove(gid, form["identity"]), "Removed."),
            "groups/leave": (lambda: self._leave(acct, gid), None),
            "rooms/new": (lambda: self._go_room(acct.p.create_room(form.get("name", ""), form.get("about", ""))),
                          None),
            "rooms/join": (lambda: self._join(acct, form.get("code", "")), None),
            "rooms/say": (lambda: p.say(form["room"], _text(form, "text"), reply), None),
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
                members = acct.run(lambda: acct.p.group(gid)["members"]) if gid else []
            except ValueError:  # (left it)
                members = []
            for m in members + [{"identity": form.get("identity", "").strip()}]:
                if m["identity"] and m["identity"] != acct.identity:
                    self._nudge(m["identity"])

    def synced(self, acct):
        self._count(acct)

    @staticmethod
    def _count(acct: Account, but: str = ""):
        """Conversations and groups with something unread (`but`: the one being read)."""
        p = acct.p
        acct.unread = (sum(1 for c in p.conversations() if c["unread"] and c["identity"] != but)
                       + sum(1 for g in p.groups()["groups"] if g["unread"] and g["id"] != but))

    @staticmethod
    def _react(acct: Account, form: dict):
        key, on = (form.get("key") or form.get("custom") or "").strip(), form.get("on") == "1"
        if not key:
            raise ValueError("choose a reaction")
        acct.p.react_message(form["conv"], form["ref"], key, on)
        if on:
            acct.recent = [key, *(k for k in acct.recent if k != key)][:12]

    def _msg(self, m: dict, acct: Account, sess: Session, conv: str, here: str, who: str = "") -> str:
        """A message of a conversation (`conv`: their identity) or a group (its id)."""
        one = conv.startswith("c1i")
        how = {"send": "send" if one else "groups/send", "to": {"identity" if one else "group": conv},
               "react": "messages/react", "edit": "messages/edit", "delete": "messages/delete",
               "fields": {"conv": conv, "ref": m.get("ref")}}
        return self._bubble(m, m.get("ref"), acct, sess, here, who, how)

    def _bubble(self, m: dict, ref, acct: Account, sess: Session, here: str, who: str, how: dict) -> str:
        """One message: what it answers, its text, reactions, and (in a "…")
        reply, react, and for mine edit and delete (design C.V). `ref`: what
        a reply names (None: it can't be answered); `how`: the actions and
        their fields."""
        if "notice" in m:
            return f"<div class='msg notice'>{_e(m['notice'])}</div>"
        mine = m.get("mine")
        anchor = f"m-{m['id']}"
        back = f"{here}#{anchor}"
        quote = ""
        if m.get("reply"):
            r = m["reply"]
            quote = (f"<div class=msg-reply>{_e(r.get('name') or '')}{': ' if r.get('name') else ''}"
                     f"{_e(_short(r.get('text') or '', 80))}</div>")
        text = "<i>deleted</i>" if m.get("deleted") else _body(m.get("text") or "")
        meta = f"<div class=meta>{who}{_when(m['at'])}{' · edited' if m.get('edited') else ''}</div>"
        if ref is None or m.get("deleted"):
            return f"<div class='msg{' mine' if mine else ''}' id={anchor}>{quote}{text}{meta}</div>"
        fields = how["fields"]
        chips = "".join(
            button(sess, how["react"], f"{esc(k)} {v['n']}", back, "chip mine" if v["mine"] else "chip",
                   tip=", ".join(v.get("names") or []), key=k, on="" if v["mine"] else "1", **fields)
            for k, v in (m.get("reactions") or {}).items())
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in fields.items())
        hidden += f"<input type=hidden name=back value='{_e(back)}'>"
        recent = acct.recent
        quick = [*recent, *(k for k in render.REACTIONS if k not in recent)][:8]
        picks = "".join(f"<button class=quiet name=key value='{_e(k)}' title='React with {_e(k)}'>{_e(k)}</button>"
                        for k in quick)
        to = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in how["to"].items())
        acts = (f"<form method=post action=/app/{how['send']} class=compose>{csrf(sess)}{to}"
                f"<input type=hidden name=reply value='{_e(ref)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<textarea name=text rows=2 required placeholder=Reply></textarea><button>Reply</button></form>"
                f"<form method=post action=/app/{how['react']} class=picks>{csrf(sess)}{hidden}"
                f"<input type=hidden name=on value=1>{picks}</form>"
                f"<form method=post action=/app/{how['react']} class='custom bar-form'>{csrf(sess)}{hidden}"
                f"<input type=hidden name=on value=1><input name=custom maxlength={REACTION_MAX} required "
                f"data-emoji-search autocomplete=off placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>React</button><div class=candidates data-limit=24></div></form>")
        if mine:
            acts += (f"<form method=post action=/app/{how['edit']} class=compose>{csrf(sess)}{hidden}"
                     f"<textarea name=text rows=2 required>{_e(m.get('text') or '')}</textarea>"
                     f"<button>Save</button></form>"
                     + button(sess, how["delete"], "Delete for everyone", here, **fields))
        return (f"<div class='msg{' mine' if mine else ''}' id={anchor}>{quote}{text}{meta}"
                + (f"<div class=chips>{chips}</div>" if chips else "")
                + f"<details class=msg-acts><summary title='Reply, react{', edit' if mine else ''}'>…</summary>"
                f"{acts}</details></div>")

    # --- public rooms -----------------------------------------------------------------------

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
            if parse_object(rid) not in p.chat.rooms.joined():
                return
            if p.chat.rooms.read_logs(self.web.fetcher) or not p.chat.rooms.room(parse_object(rid)):
                p.sync()  # (someone new: subscribe and read them; or the room itself isn't read yet)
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
        if not acct.p.rooms()["can_create"]:
            return "<p class=muted>Making a room needs a sequencer, and this server doesn't run one.</p>"
        return (f"<form method=post action=/app/rooms/new>{csrf(sess)}"
                "<input type=hidden name=back value=/app/rooms/new>"
                "<label>Name <input name=name maxlength=80 required></label>"
                "<label>About <input name=about maxlength=500></label>"
                "<p class=muted>Anyone can read a room.</p><button>Make the room</button></form>")

    @staticmethod
    def _join_page(sess: Session, code: str) -> str:
        return (f"<form method=post action=/app/rooms/join>{csrf(sess)}"
                "<input type=hidden name=back value=/app/rooms/join>"
                f"<label>The room's address <input name=code value='{_e(code)}' required "
                "placeholder='https://…#c1o…'></label><button>Join</button></form>")

    def _room(self, acct: Account, sess: Session, rid: str) -> str:
        if time.time() - acct.received >= 3:
            acct.received = time.time()
            self._read_room(acct, rid)
        try:
            r = acct.p.room(rid)
        except ValueError as e:
            return f"<p class=err>{_e(e)}</p>"
        here = "/app/rooms/" + urllib.parse.quote(rid)
        if not r["ready"]:
            return "<p class=muted>Reading the room…</p>" + button(sess, "rooms/leave", "Leave", here, room=rid)
        out = []
        for m in r["messages"]:
            how = {"send": "rooms/say", "to": {"room": rid}, "react": "rooms/react", "edit": "rooms/edit",
                   "delete": "rooms/delete", "fields": {"room": rid, "msg": m["id"]}}
            who = "" if m["mine"] else _e(m["name"] or m["from"][:16] + "…") + " · "
            out.append(self._bubble(m, m["id"], acct, sess, here, who, how))
        join = f"{self.web.public}app/rooms/join?" + urllib.parse.urlencode({"code": r["code"]})
        return (f"<h2>{_e(r['name'])}</h2>" + (f"<p class=bio>{_e(r['about'])}</p>" if r["about"] else "")
                + f"<div class=thread>{''.join(out) or '<p class=muted>No messages yet.</p>'}</div>"
                f"<form method=post action=/app/rooms/say class=compose>{csrf(sess)}"
                f"<input type=hidden name=room value='{_e(rid)}'><input type=hidden name=back value='{_e(here)}'>"
                "<textarea name=text rows=2 required placeholder='Say something (anyone can read it)'></textarea>"
                "<button>Send</button></form>"
                f"<details><summary>Share or leave</summary><p class=muted>The room's address:</p>"
                f"<p><code>{_e(r['code'])}</code></p><p class=muted>On this server: <a href='{_e(join)}'>{_e(join)}</a>"
                "</p>" + button(sess, "rooms/leave", "Leave the room", "/app/messages", room=rid) + "</details>")

    def _create(self, acct: Account, form: dict) -> dict:
        who = [v for k, v in form.items() if k.startswith("who-")]
        gid = acct.p.create_group(form.get("name", ""), who)["id"]
        acct.last_group = gid
        return {"go": "/app/groups/" + urllib.parse.quote(gid)}

    def _leave(self, acct: Account, gid: str) -> dict:
        acct.last_group = None
        acct.p.leave_group(gid)
        return {"go": "/app/messages", "flash": "You left the group."}

    def _receive(self, acct: Account, at_most_every: float = 0):
        """New messages only (no followed sites): on the messages pages, and
        when another account here sends one."""
        if time.time() - acct.received < at_most_every:
            return
        acct.received = time.time()
        try:
            acct.p.chat.receive()
            self._count(acct)
        except Exception as e:  # noqa: BLE001 -- the next sync tries again
            print(f"web: messages for {acct.name}: {e}", file=sys.stderr, flush=True)

    def _nudge(self, identity: str):
        """An account here that was just sent a message: fetch it now."""
        for other in list(self.web.accounts.values()):
            if other.identity == identity and other.client is not None:
                try:
                    other.pool.submit(self._receive, other)
                except RuntimeError:
                    pass

    def _messages(self, acct: Account, sess: Session) -> str:
        self._receive(acct, 3)
        convs = acct.p.conversations()
        local = self.web.local_names()
        rows = "".join(
            f"<tr><td><a href='/app/messages/{urllib.parse.quote(c['identity'])}'>"
            f"{_e(_who(c['name'], c['identity'], local))}</a>{' <b class=dot>●</b>' if c['unread'] else ''}"
            f"{' <span class=muted>(request)</span>' if c.get('request') else ''}</td>"
            f"<td class=muted>{_e(_short(c['last']))}</td><td class=muted>{_when(c['at'])}</td></tr>"
            for c in convs)
        groups = "".join(
            f"<tr><td><a href='/app/groups/{urllib.parse.quote(g['id'])}'>{_e(g['name'] or 'Unnamed group')}</a>"
            f"{' <b class=dot>●</b>' if g['unread'] else ''}</td>"
            f"<td class=muted>{_e(_short(g['last']))}</td><td class=muted>{_when(g['at']) if g['at'] else ''}</td></tr>"
            for g in acct.p.groups()["groups"])
        rs = acct.p.rooms()
        rooms = "".join(
            f"<tr><td><a href='/app/rooms/{urllib.parse.quote(r['id'])}'>{_e(r['name'] or 'A room (reading…)')}</a>"
            f"</td><td class=muted>{_e(_short(r['about']))}</td></tr>" for r in rs["rooms"])
        return ((f"<table>{rows}</table>" if rows else
                 "<p class=muted>No conversations yet. Start one from People.</p>")
                + "<h2>Groups</h2>" + (f"<table>{groups}</table>" if groups else "")
                + "<p><a href=/app/groups/new>New group</a></p>"
                + "<h2>Rooms</h2>" + (f"<table>{rooms}</table>" if rooms else "")
                + "<p>" + ("<a href=/app/rooms/new>New room</a> · " if rs["can_create"] else "")
                + "<a href=/app/rooms/join>Join a room</a></p>")

    def _new_group(self, acct: Account, sess: Session) -> str:
        fs = acct.p.following()
        local = self.web.local_names()
        who = "".join(f"<label class=check><input type=checkbox name=who-{i} value='{_e(f['identity'])}'> "
                      f"{_e(_who(f['name'], f['identity'], local))}</label>" for i, f in enumerate(fs))
        if not fs:
            return "<p class=muted>Follow someone first (People).</p>"
        return (f"<form method=post action=/app/groups/new>{csrf(sess)}"
                "<input type=hidden name=back value=/app/groups/new>"
                "<label>Name <input name=name maxlength=80 placeholder='e.g. Book club'></label>"
                f"<h2>Who's in it</h2>{who}<button>Create group</button></form>")

    def _group(self, acct: Account, sess: Session, gid: str) -> str:
        self._receive(acct, 3)
        p = acct.p
        try:
            g = p.group(gid)
        except ValueError as e:
            return f"<p class=err>{_e(e)}</p>"
        local = self.web.local_names()
        if any("notice" not in m for m in g["messages"]):
            p.mark_read(gid)
            self._count(acct, but=gid)
        here = "/app/groups/" + urllib.parse.quote(gid)
        out = [self._msg(m, acct, sess, gid, here, "" if m.get("mine") or "notice" in m else
                         _e(_who(m.get("name") or "", m.get("from") or "", local)) + " · ")
               for m in g["messages"]]
        rows = "".join(
            f"<tr><td>{'You' if m['me'] else _e(_who(m['name'], m['identity'], local))}</td><td>"
            + ("" if m["me"] else button(sess, "groups/remove", "Remove", here, group=gid, identity=m["identity"]))
            + "</td></tr>" for m in g["members"])
        inside = {m["identity"] for m in g["members"]}
        others = [f for f in p.following() if f["identity"] not in inside]
        add = (f"<form method=post action=/app/groups/add class=bar-form>{csrf(sess)}"
               f"<input type=hidden name=group value='{_e(gid)}'><input type=hidden name=back value='{_e(here)}'>"
               "<select name=identity>" + "".join(
                   f"<option value='{_e(f['identity'])}'>{_e(_who(f['name'], f['identity'], local))}</option>"
                   for f in others) + "</select><button>Add</button></form>") if others else ""
        code = f"<p class=muted>Group code: <code>{_e(g['code'])}</code></p>" if g.get("code") else ""
        return (f"<h2>{_e(g['name'] or 'Unnamed group')}</h2>"
                f"<div class=thread>{''.join(out) or '<p class=muted>No messages yet.</p>'}</div>"
                f"<form method=post action=/app/groups/send class=compose>{csrf(sess)}"
                f"<input type=hidden name=group value='{_e(gid)}'><input type=hidden name=back value='{_e(here)}'>"
                "<textarea name=text rows=2 required placeholder='Message the group'></textarea>"
                "<button>Send</button></form>"
                f"<details><summary>{len(g['members'])} in the group</summary><table>{rows}</table>{add}{code}"
                + button(sess, "groups/leave", "Leave the group", "/app/messages", group=gid)
                + "</details>")

    def _conversation(self, acct: Account, sess: Session, who: str) -> str:
        self._receive(acct, 3)
        p = acct.p
        msgs = p.conversation(who)
        convs = p.conversations()
        local = self.web.local_names()
        name = _who(next((c["name"] for c in convs if c["identity"] == who), ""), who, local)
        follow = ""
        if who in local and who != acct.identity and who not in {f["identity"] for f in p.following()}:
            follow = button(sess, "follow", f"Follow {esc(local[who])}", "/app/messages/" + urllib.parse.quote(who),
                                  identity=who, location=self.web.host.site_url(local[who]))
        if msgs:
            p.mark_read(who)
            self._count(acct, but=who)
        here = "/app/messages/" + urllib.parse.quote(who)
        out = [self._msg(m, acct, sess, who, here) for m in msgs]
        return (f"<h2>{_e(name)}</h2>{follow}<div class=thread>{''.join(out) or '<p class=muted>No messages yet.</p>'}"
                f"</div><form method=post action=/app/send class=compose>{csrf(sess)}"
                f"<input type=hidden name=identity value='{_e(who)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<textarea name=text rows=2 required placeholder='Message (end-to-end encrypted)'></textarea>"
                f"<button>Send</button></form>")


CSS = (".msg-reply{border-left:2px solid var(--accent);padding-left:.4rem;margin-bottom:.2rem;font-size:.85rem;"
       "color:var(--muted)}.msg .chips{display:flex;flex-wrap:wrap;gap:.25rem;margin-top:.25rem}"
       ".msg-acts>summary{list-style:none;cursor:pointer;color:var(--muted);font-size:.85rem;display:inline}"
       ".msg-acts>summary::-webkit-details-marker{display:none}.msg-acts[open]{margin-top:.3rem}"
       ".msg-acts form{margin:.3rem 0}.msg-acts .picks{display:flex;flex-wrap:wrap;gap:.15rem}"
       ".msg-acts .picks button.quiet{font-size:1.2rem;padding:.1rem .25rem}")
