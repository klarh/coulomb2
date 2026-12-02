"""The web front end's chat part (the "Matrix-like" projection): one-to-one
conversations and groups -- MLS when the account lists a sequencer (this
server's, if it runs one), else static-tier, through the members' sites
alone. See hosted.py for the shell."""

from __future__ import annotations

import sys
import time
import urllib.parse
from typing import TYPE_CHECKING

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
        return None

    def actions(self, acct, sess, form, files):
        p, gid = acct.p, form.get("group", "")
        return {
            "send": (lambda: p.send_message(form["identity"], _text(form, "text")), None),
            "groups/new": (lambda: self._create(acct, form), None),
            "groups/send": (lambda: p.send_group(gid, _text(form, "text")), None),
            "groups/add": (lambda: p.group_add(gid, form["identity"]), "Added."),
            "groups/remove": (lambda: p.group_remove(gid, form["identity"]), "Removed."),
            "groups/leave": (lambda: self._leave(acct, gid), None),
        }

    def acted(self, route, form, acct):
        if route == "send":
            self._nudge(form["identity"].strip())
        elif route.startswith("groups/"):
            gid = form.get("group") or acct.last_group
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
        return ((f"<table>{rows}</table>" if rows else
                 "<p class=muted>No conversations yet. Start one from People.</p>")
                + "<h2>Groups</h2>" + (f"<table>{groups}</table>" if groups else "")
                + "<p><a href=/app/groups/new>New group</a></p>")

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
        out = []
        for m in g["messages"]:
            if "notice" in m:
                out.append(f"<div class='msg notice'>{_e(m['notice'])}</div>")
                continue
            text = "<i>deleted</i>" if m.get("deleted") else _body(m.get("text") or "")
            who = "" if m.get("mine") else _e(_who(m.get("name") or "", m.get("from") or "", local)) + " · "
            out.append(f"<div class='msg{' mine' if m.get('mine') else ''}'>{text}"
                       f"<div class=meta>{who}{_when(m['at'])}{' · edited' if m.get('edited') else ''}</div></div>")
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
        out = []
        for m in msgs:
            if "notice" in m:
                out.append(f"<div class='msg notice'>{_e(m['notice'])}</div>")
            else:
                text = "<i>deleted</i>" if m.get("deleted") else _body(m.get("text") or "")
                out.append(f"<div class='msg{' mine' if m.get('mine') else ''}'>{text}"
                           f"<div class=meta>{_when(m['at'])}{' · edited' if m.get('edited') else ''}</div></div>")
        here = "/app/messages/" + urllib.parse.quote(who)
        return (f"<h2>{_e(name)}</h2>{follow}<div class=thread>{''.join(out) or '<p class=muted>No messages yet.</p>'}"
                f"</div><form method=post action=/app/send class=compose>{csrf(sess)}"
                f"<input type=hidden name=identity value='{_e(who)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<textarea name=text rows=2 required placeholder='Message (end-to-end encrypted)'></textarea>"
                f"<button>Send</button></form>")
