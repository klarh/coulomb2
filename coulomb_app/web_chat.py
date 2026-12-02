"""The web front end's chat part (the "Matrix-like" projection): one-to-one
conversations. See hosted.py for the shell."""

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
        return None

    def actions(self, acct, sess, form, files):
        return {"send": (lambda: acct.p.send_message(form["identity"], _text(form, "text")), None)}

    def acted(self, route, form, acct):
        if route == "send":
            self._nudge(form["identity"].strip())

    def synced(self, acct):
        acct.unread = sum(1 for c in acct.p.conversations() if c["unread"])

    def _receive(self, acct: Account, at_most_every: float = 0):
        """New messages only (no followed sites): on the messages pages, and
        when another account here sends one."""
        if time.time() - acct.received < at_most_every:
            return
        acct.received = time.time()
        try:
            acct.p.chat.receive()
            acct.unread = sum(1 for c in acct.p.conversations() if c["unread"])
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
        acct.unread = sum(1 for c in convs if c["unread"])
        local = self.web.local_names()
        rows = "".join(
            f"<tr><td><a href='/app/messages/{urllib.parse.quote(c['identity'])}'>"
            f"{_e(_who(c['name'], c['identity'], local))}</a>{' <b class=dot>●</b>' if c['unread'] else ''}"
            f"{' <span class=muted>(request)</span>' if c.get('request') else ''}</td>"
            f"<td class=muted>{_e(_short(c['last']))}</td><td class=muted>{_when(c['at'])}</td></tr>"
            for c in convs)
        return (f"<table>{rows}</table>" if rows else
                "<p class=muted>No conversations yet. Start one from People.</p>")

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
            acct.unread = sum(1 for c in convs if c["unread"] and c["identity"] != who)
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
