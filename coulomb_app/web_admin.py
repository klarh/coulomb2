"""The web front end's moderation pages (coulomb.moderation): the staff's
(reports, decisions, staff, the log, preserved copies), an author's (what was
decided about their content, and an appeal), and a report form anyone can
use, signed in or not; and invites to sign up here (made and revoked), for
owners and admins.

Staff act as themselves: their identity is in the log. Nothing here touches
anyone's repository; decisions change what this server carries."""

from __future__ import annotations

import urllib.parse
from typing import TYPE_CHECKING

from coulomb.host import invite_link
from coulomb.ids import (
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
)
from coulomb.limits import LimitError
from coulomb.moderation import ModerationError, parse_subject

from .webpage import _e, button, copyable, csrf, stamp

if TYPE_CHECKING:
    from .hosted import Account, Session, Web

ACTIONS = {"object": ("withhold",), "room": ("withhold",), "identity": ("suspend", "block")}
VERBS = {"withhold": "Withheld", "suspend": "Suspended", "block": "Blocked"}
TABS = (("admin", "Reports"), ("admin/decisions", "Decisions"), ("admin/act", "Act"), ("admin/staff", "Staff"),
        ("admin/log", "Log"))
INVITE_DAYS = (1, 7, 30)  # (how long a new invite lasts: the choices; the middle one first)
DAY_MS = 86400 * 1000


class Admin:
    def __init__(self, web: Web):
        self.web = web
        self.mod = web.host.mod
        self.limits = None
        if self.mod is not None:
            from .web_limits import LimitsPages

            self.limits = LimitsPages(self)

    # --- who ---------------------------------------------------------------------------------

    @staticmethod
    def me(acct: Account) -> bytes | None:
        try:
            return parse_identity(acct.identity) if acct.identity else None
        except ValueError:
            return None

    def staff(self, acct: Account) -> bool:
        return self.mod is not None and self.mod.can(self.me(acct), "moderate")

    def suspension(self, name: str) -> dict | None:
        """The decision suspending this account's site, if one is in force."""
        if self.mod is None:
            return None
        site = self.web.host.kv.getc("host", "site/" + self.web.host.resolve(name))
        did = site and self.mod.suspended(site["iid"])
        return self.mod.decision(did) if did else None

    def notices(self, acct: Account) -> list[dict]:
        """Decisions about this account's content (lifted or not)."""
        me = self.me(acct)
        return self.mod.notices(me) if self.mod is not None and me is not None else []

    def unseen(self, acct: Account) -> int:
        """Decisions in force about this account's content it hasn't looked at."""
        notes = self.notices(acct)
        if not notes:
            return 0
        seen = self.mod.kv.getc("mod", "seen/" + self.me(acct).hex(), 0)
        return sum(1 for n in notes if n["lifted"] is None and n["at"] > seen)

    # --- pages -------------------------------------------------------------------------------

    def page(self, route: str, acct: Account, sess: Session, query: dict):
        if self.mod is None:
            return None
        page = self.web._page
        if route == "notices":
            return page(sess, "Decisions", self._notices(acct, sess))
        if not route.startswith("admin"):
            return None
        if not self.staff(acct):
            return 404, {"Content-Type": "text/plain"}, b"not found"
        me = self.me(acct)
        if route == "admin":
            body = self._reports(sess)
        elif route == "admin/decisions":
            body = self._decisions(sess, me)
        elif route == "admin/act":
            body = self._act_form(sess, query.get("subject", ""))
        elif route == "admin/staff":
            body = self._staff(sess, me)
        elif route == "admin/log":
            body = self._log(query.get("about", ""))
        elif route.startswith("admin/limits") and self.mod.can(me, "limits"):
            body = self.limits.page(route, me, sess, query)
            if body is None:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            route = "admin/limits"
        elif route.startswith("admin/kept/"):
            return self._kept(me, route[len("admin/kept/"):])
        elif route == "admin/invites" and self.mod.can(me, "invite"):  # (owners and admins)
            body = self._invites(sess)
        elif route == "admin/resets" and self.mod.can(me, "staff"):  # (owners and admins)
            body = self._resets(sess)
        elif route == "admin/server" and self.mod.can(me, "staff"):  # (owners and admins)
            from . import web_metrics

            body = web_metrics.page(self.web.host.kv)
        else:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        shown = TABS + ((("admin/limits", "Limits"),) if self.mod.can(me, "limits") else ()) \
            + ((("admin/invites", "Invites"),) if self.mod.can(me, "invite") else ()) \
            + ((("admin/resets", "Resets"),) if self.mod.can(me, "staff") else ()) \
            + ((("admin/server", "Server"),) if self.mod.can(me, "staff") else ())
        tabs = "".join(f"<a href=/app/{r}{' class=on' if r == route else ''}>{label}</a>" for r, label in shown)
        return page(sess, "Moderation", f"<nav class=tabs>{tabs}</nav>{body}", wide=True)

    def _link(self, s: dict, history: bool = False) -> str:
        """A subject (of a report or a decision), as a link where there's a page for it
        (`history`: to what's been done about it instead, in the log)."""
        kind, sid = s.get("kind"), s.get("id")
        try:
            if kind in ("object", "room", "identity", "hash"):
                text = sid.hex() if kind == "hash" else identity_text(sid) if kind == "identity" else object_text(sid)
                label, page = {"object": ("a post", "post"), "room": ("a room", "rooms"),
                               "identity": ("someone", "people"), "hash": ("a file", None)}[kind]
                href = f"/app/admin/log?about={sid.hex()}" if history else \
                    f"/app/{page}/{urllib.parse.quote(text)}" if page else None
                shown = f"<a href='{href}'>{label}</a>" if href else label
                return f"{shown} <code>{_e(text[:24])}…</code>"
            if kind == "decision":
                did = s.get("decision") or sid.decode()
                return f"decision <code>{_e(did)}</code>"
            if kind == "source":
                return f"a source <code>{sid.hex()[:8]}</code>"
            if kind == "report":
                return f"report <code>{_e(sid.decode())}</code>"
            if kind == "invite":
                return f"an invite for <b>{_e(s['name'])}</b>" if s.get("name") else "an invite (any name)"
            if kind == "site":
                return f"the site <b>{_e(s['name'])}</b>"
            if kind == "group":
                gid = sid.decode()
                name = _e(s.get("name") or gid)
                if history:
                    return f"<a href='/app/admin/log?about={sid.hex()}'>the group {name}</a>"
                return f"the group <a href='/app/admin/limits/group/{_e(gid)}'>{name}</a>" \
                    if gid != "everyone" else "Everyone"
        except (AttributeError, KeyError, ValueError):
            pass
        return f"<code>{_e(s.get('url', '?'))}</code>"

    def _decide_form(self, sess: Session, kind: str, sid: bytes, report: str | None = None) -> str:
        acts = ACTIONS.get(kind, ())
        if not acts:
            return ""
        opts = "".join(f"<option value={a}>{a.title()}</option>" for a in acts)
        if kind == "object":  # (or the whole account that posted it)
            whole = self._author_action(owner_of(sid))
            opts += f"<option value={whole}-author>{whole.title()} its author</option>"
        subject = object_text(sid) if kind in ("object", "room") else identity_text(sid)
        keep = "<label class=check><input type=checkbox name=preserve value=1> Keep sealed copies</label>" \
            if kind == "object" else ""
        return (f"<form method=post action=/app/admin/act>{csrf(sess)}"
                f"<input type=hidden name=subject value='{_e(subject)}'>"
                + (f"<input type=hidden name=report value='{_e(report)}'>" if report else "")
                + "<input type=hidden name=back value='/app/admin'>"
                f"<select name=action>{opts}</select>"
                "<input name=reason maxlength=2000 required aria-label='Reason, for the author' placeholder='Reason, for the author'>"
                f"{keep}<button>Decide</button></form>")

    def _author_action(self, iid: bytes) -> str:
        """Suspend an account on this server; block one elsewhere."""
        host = self.web.host
        return "suspend" if host is not None and host._site_of(iid) is not None else "block"

    def _reports(self, sess: Session) -> str:
        rows = []
        reports = self.mod.reports()
        counts: dict[str, int] = {}
        for r in reports:
            if r.get("source"):
                counts[r["source"]] = counts.get(r["source"], 0) + 1
        for r in reports:
            s = r["subject"]
            due = f" · due {stamp(r['due'])}" if r["due"] else ""
            who = _e(self.web.who(r["reporter"]) if r["reporter"] else "no account")
            src = r.get("source")
            if src:
                n = counts[src]
                who += f" · from <code>{src[:8]}</code>" + (f" ({n} open)" if n > 1 else "")
                ask = _e(f"Delete {n} open report{'s' if n > 1 else ''} from this source?")
                who += (f"<form method=post action=/app/admin/purge-source class=inline data-confirm='{ask}'>{csrf(sess)}"
                        f"<input type=hidden name=source value='{src}'><input type=hidden name=back value=/app/admin>"
                        f"<button class=quiet>Delete {'all ' if n > 1 else ''}from it</button>"
                        "<button class=quiet name=block value=1>… and block it</button></form>")
            contact = f" · {_e(r['contact'])}" if r.get("contact") else ""
            decide = self._decide_form(sess, s["kind"], s["id"], r["id"]) if "id" in s else ""
            rows.append(
                f"<section class=mod-item><p><b>{_e(r['kind'])}</b> · {self._link(s)} · {stamp(r['at'])}{due}</p>"
                f"<p>{_e(r['text'])}</p><div class=muted>{who}{contact}</div>{decide}"
                f"<form method=post action=/app/admin/dismiss class=inline>{csrf(sess)}"
                f"<input type=hidden name=id value='{_e(r['id'])}'><input type=hidden name=back value='/app/admin'>"
                "<input name=note maxlength=500 aria-label=Note placeholder=Note><button class=quiet>Dismiss</button></form></section>")
        blocked = "".join(
            f"<tr><td><code>{b['source'][:8]}</code></td><td>{stamp(b['at'])}</td><td>until {stamp(b['until'])}</td>"
            f"<td>{_e(b['reason'])}</td><td>"
            + button(sess, "admin/unblock-source", "Unblock", "/app/admin", source=b["source"]) + "</td></tr>"
            for b in self.mod.blocked_sources())
        return ("".join(rows) or "<p class=muted>No open reports.</p>") + \
            (f"<h2>Blocked sources</h2><table>{blocked}</table>" if blocked else "")

    def _decisions(self, sess: Session, me: bytes | None) -> str:
        rows = []
        for d in self.mod.decisions():
            by = self.web.who(d["by"]) if d["by"] else "operator"
            kept = f" · <a href=/app/admin/kept/{d['id']}>kept copies</a>" \
                if d.get("preserve") and self.mod.can(me, "keep") else ""
            rows.append(
                f"<section class=mod-item><p><b>{VERBS.get(d['action'], d['action'])}</b> · "
                f"{self._link({'kind': d['kind'], 'id': d['subject']}, True)} · {stamp(d['at'])} · {_e(by)}{kept}</p>"
                f"<p>{_e(d['reason'])}</p>"
                f"<form method=post action=/app/admin/lift class=inline>{csrf(sess)}"
                f"<input type=hidden name=id value='{d['id']}'>"
                "<input type=hidden name=back value='/app/admin/decisions'>"
                "<input name=reason maxlength=2000 required aria-label=Reason placeholder=Reason><button class=quiet>Lift</button>"
                "</form></section>")
        return "".join(rows) or "<p class=muted>Nothing decided.</p>"

    def _act_form(self, sess: Session, subject: str) -> str:
        opts = "".join(f"<option value={a}>{a.title()}</option>" for a in ("withhold", "suspend", "block"))
        return (f"<form method=post action=/app/admin/act>{csrf(sess)}<input type=hidden name=back value=/app/admin/act>"
                f"<label>Link or id <input name=subject value='{_e(subject)}' required></label>"
                f"<label>Action <select name=action>{opts}</select></label>"
                "<label>Reason <input name=reason maxlength=2000 required></label>"
                "<label class=check><input type=checkbox name=preserve value=1> Keep sealed copies</label>"
                "<button>Decide</button></form>")

    def _staff(self, sess: Session, me: bytes | None) -> str:
        admin = self.mod.can(me, "staff")
        owner = self.mod.role(me) == "owner"

        def held(s) -> str:  # (C.P.7: recovered without their recovery key: no powers until trusted)
            if self.mod.held(s["iid"]) is None:
                return ""
            return (" <span class=err>· held: recovered without their recovery key</span> "
                    + (button(sess, "admin/trust-recovery", "Trust it", "/app/admin/staff",
                              identity=identity_text(s["iid"]), confirm="Trust their recovery for this server?")
                       if owner else ""))

        rows = "".join(
            f"<tr><td><a href='/app/people/{urllib.parse.quote(identity_text(s['iid']))}'>"
            f"<code>{identity_text(s['iid'])[:24]}…</code></a></td><td>{s['role']}{held(s)}</td><td>"
            + (button(sess, "admin/revoke", "Remove", "/app/admin/staff", identity=identity_text(s["iid"]),
                      confirm="Remove them from the staff?")
               if admin and s["role"] != "owner" else "") + "</td></tr>" for s in self.mod.staff())
        grant = ""
        if admin:
            grant = (f"<form method=post action=/app/admin/grant>{csrf(sess)}"
                     "<input type=hidden name=back value=/app/admin/staff>"
                     "<label>Identity <input name=identity required></label>"
                     "<label>Role <select name=role><option>moderator</option><option>admin</option></select></label>"
                     "<button>Add</button></form>")
        return f"<table>{rows}</table>{grant}"

    def _resets(self, sess: Session) -> str:
        """Resets of accounts the server stands in for (coulomb_app.standin): start one (its link
        shown once), and those waiting, each cancellable."""
        made, sess.reset_link = sess.reset_link, None
        shown = ("<section class=mod-item><h2>Reset link</h2><p>Send it to the person, once you're sure it's "
                 f"them. It works once, from the day it takes effect.</p>{copyable(made, 'pre')}</section>"
                 if made else "")
        form = (f"<form method=post action=/app/admin/reset>{csrf(sess)}"
                "<input type=hidden name=back value=/app/admin/resets>"
                "<label>Site name <input name=name maxlength=32 required autocapitalize=none></label>"
                "<label>Reason <input name=reason maxlength=200 required></label>"
                "<button>Start a reset</button></form>")
        rows = "".join(
            f"<tr><td>{_e(name)}</td><td>{stamp(int(r['due'] * 1000))}</td><td>"
            + button(sess, "admin/reset-cancel", "Cancel", "/app/admin/resets", name=name) + "</td></tr>"
            for name, r in self.web.stand.resets())
        waiting = (f"<h2>Waiting</h2><table><tr><th>Site</th><th>Takes effect</th><th></th></tr>{rows}</table>"
                   if rows else "")
        asked = ""
        for key, r in self.web.forgot.asked():
            name = r.get("name", "")
            c = self.web.forgot.contact(name) if (self.web.base / name).is_dir() else {}
            email = (f"<a href='mailto:{_e(c['email'])}'>{_e(c['email'])}</a>"
                     + ("" if c.get("confirmed") else " <span class=muted>(not confirmed)</span>")) if c.get("email") else ""
            stands = self.web.stand.on(name)
            asked += (f"<section class=mod-item><p><b>{_e(name)}</b> · {stamp(int(r.get('at', 0) * 1000))}"
                      + ("" if stands else " · <span class=muted>the server doesn't stand in for them</span>")
                      + "</p>" + (f"<blockquote>{_e(r.get('message', ''))}</blockquote>" if r.get("message") else "")
                      + (f"<p>{email}</p>" if email else "")
                      + (f"<p class=muted>Their note: {_e(c['note'])}</p>" if c.get("note") else "")
                      + button(sess, "admin/asked-dismiss", "Dismiss", "/app/admin/resets", key=key) + "</section>")
        asked = "<h2>Asked for help</h2>" + asked if asked else ""
        return shown + asked + "<h2>Resets</h2>" + form + waiting

    def _start_reset(self, me: bytes | None, sess: Session | None, form: dict) -> None:
        if sess is None or not self.mod.can(me, "staff"):
            raise ModerationError("only admins reset accounts")
        name = form.get("name", "").strip().lower()
        if not form.get("reason", "").strip():
            raise ModerationError("say why")
        try:
            sess.reset_link = self.web.stand.start(name, me, form["reason"].strip())
        except ValueError as e:
            raise ModerationError(str(e)) from None

    def _cancel_reset(self, me: bytes | None, form: dict) -> None:
        if not self.mod.can(me, "staff"):
            raise ModerationError("only admins reset accounts")
        self.web.stand.cancel(form.get("name", ""), me, "cancelled by staff")

    def _dismiss_asked(self, me: bytes | None, form: dict) -> None:
        if not self.mod.can(me, "staff"):
            raise ModerationError("only admins see requests for help")
        self.web.forgot.dismiss(form.get("key", ""))

    def _invites(self, sess: Session) -> str:
        """A new invite's link (shown once: it isn't kept), a form for another, and the unused ones."""
        made, sess.invite = sess.invite, None
        shown = ""
        if made:
            shown = ("<section class=mod-item><h2>New invite</h2><p>Send this link to the person it's for. "
                     "It works once, and it can't be shown again.</p>"
                     f"{copyable(made, 'pre')}</section>")
        days = "".join(f"<option value={d}{' selected' if d == INVITE_DAYS[1] else ''}>"
                       f"{d} day{'s' if d > 1 else ''}</option>" for d in INVITE_DAYS)
        form = (f"<form method=post action=/app/admin/invite>{csrf(sess)}"
                "<input type=hidden name=back value=/app/admin/invites>"
                "<label>Site name <input name=name maxlength=32 "
                "placeholder='Optional: they choose'></label>"
                f"<label>Lasts <select name=days>{days}</select></label>"
                "<label>Note <input name=note maxlength=200 placeholder='Optional: who it’s for'></label>"
                f"{self._invite_groups()}<button>Make an invite</button></form>")
        names = {g["id"]: g["name"] for g in self.mod.limits.groups()}
        rows = "".join(
            f"<tr><td>{_e(i['name']) if i.get('name') else '<span class=muted>any</span>'}</td>"
            f"<td>{_e(self.web.who(i['by'])) if i.get('by') else 'operator'}</td>"
            f"<td>{stamp(i['at']) if i.get('at') else ''}</td>"
            f"<td>{'until ' + stamp(i['until']) if i.get('until') else ''}</td>"
            f"<td>{_e(i.get('note') or '')}"
            f"{' · ' + _e(', '.join(names.get(g, '?') for g in i['groups'])) if i.get('groups') else ''}</td><td>"
            + button(sess, "admin/uninvite", "Revoke", "/app/admin/invites", ref=i["ref"],
                     confirm="Revoke this invite? Its link stops working.") + "</td></tr>"
            for i in self.web.host.invites())
        pending = (f"<h2>Unused invites</h2><table><tr><th>Name</th><th>Made by</th><th>Made</th><th>Expires</th>"
                   f"<th>Note</th><th></th></tr>{rows}</table>") if rows else "<p class=muted>No unused invites.</p>"
        used = "".join(
            f"<tr><td><a href='/app/people/{_e(identity_text(i['iid']))}'>{_e(i['site'])}</a></td>"
            f"<td>{stamp(i['used'])}</td>"
            f"<td>{_e(self.web.who(i['by'])) if i.get('by') else 'operator'}</td>"
            f"<td>{stamp(i['at']) if i.get('at') else ''}</td><td>{_e(i.get('note') or '')}</td></tr>"
            for i in self.web.host.used_invites())
        if used:
            pending += (f"<h2>Used invites</h2><table><tr><th>Site</th><th>Used</th><th>Made by</th><th>Made</th>"
                        f"<th>Note</th></tr>{used}</table>")
        return shown + form + pending

    def _invite_groups(self) -> str:
        """Limits groups a new invite's account joins (an invite with more room), when there are any."""
        boxes = "".join(f"<label class=check><input type=checkbox name='g.{g['id']}' value=1> {_e(g['name'])}</label>"
                        for g in self.mod.limits.groups())
        return f"<fieldset><legend>Joins</legend>{boxes}</fieldset>" if boxes else ""

    def _make_invite(self, me: bytes | None, sess: Session | None, form: dict) -> None:
        """An admin's new invite (checked here and again by moderation), its link kept on
        the session to be shown once."""
        if sess is None or not self.mod.can(me, "invite"):
            raise ModerationError("only admins make invites")
        name = form.get("name", "").strip().lower() or None
        try:
            days = int(form.get("days", INVITE_DAYS[1]))
        except ValueError:
            days = 0
        if days not in INVITE_DAYS:
            raise ModerationError(f"an invite lasts {', '.join(map(str, INVITE_DAYS))} days")
        host = self.web.host
        groups = [k[2:] for k, v in form.items() if k.startswith("g.") and v == "1"]
        code = self.mod.invite(me, host, name, days * DAY_MS, form.get("note", ""), groups=groups)
        sess.invite = invite_link(self.web.public, host.key.public, code, name)

    def _revoke_invite(self, me: bytes | None, form: dict) -> None:
        """An admin takes back an unused invite (checked here and again by moderation)."""
        if not self.mod.can(me, "invite"):
            raise ModerationError("only admins revoke invites")
        self.mod.revoke_invite(me, self.web.host, form.get("ref", "").strip())

    def _log(self, about: str = "") -> str:
        try:
            subject = bytes.fromhex(about) if about else None
        except ValueError:
            subject = None
        entries = self.mod.log_about(subject) if subject else self.mod.log(newest=True, limit=200)
        rows = "".join(
            f"<tr><td>{e['seq']}</td><td>{stamp(e['at'])}</td><td>{_e(e['what'])}</td>"
            f"<td>{_e(self.web.who(e['by']) if e['by'] else 'operator')}</td>"
            f"<td>{self._link(e['subject'], subject is None)}{self._detail(e)}</td><td>{_e(e['reason'])}</td></tr>"
            for e in entries)
        if subject is not None:
            same = next((e["subject"] for e in entries if e["subject"].get("id") == subject), None)
            what = self._link(same) if same else f"<code>{about[:24]}…</code>"
            return (f"<p>{what} · <a href=/app/admin/log>All</a></p>"
                    + (f"<table>{rows}</table>" if rows else "<p class=muted>Nothing yet.</p>"))
        ok, n = self.mod.verify_log()
        state = "Intact" if ok else "<b class=err>Broken</b>"
        return f"<p>{n} entries · {state}</p><table>{rows}</table>"

    def _detail(self, e: dict) -> str:
        """What a limits entry changed (coulomb.limits), after its subject."""
        from coulomb.limits import show

        lim, what = self.mod.limits, e.get("what")
        end = f" until {stamp(e['until'])}" if e.get("until") else ""
        try:
            if what in ("assign", "unassign"):
                return f" · {'into' if what == 'assign' else 'out of'} {_e(e.get('group', '?'))}{end}"
            if what == "limit":
                a = lim.attr(e["attr"])
                v = show(a, e.get("value")) or "none of its own"
                return f" · {_e(a.label)}: {_e(v)}{end}"
            if what == "group" and isinstance(e.get("attrs"), dict):
                parts = [f"{_e(lim.attr(k).label)} {_e(show(lim.attr(k), v))}" for k, v in e["attrs"].items()
                         if k in lim.attrs]
                return " · " + (", ".join(parts) or "sets nothing")
        except (KeyError, LimitError):
            pass
        return ""

    def _kept(self, me: bytes | None, rest: str):
        did, _, n = rest.partition("/")
        try:
            got = self.mod.preserved(me, did)
        except ModerationError as e:
            return 403, {"Content-Type": "text/plain"}, str(e).encode()
        if n:
            if not n.isdigit() or int(n) >= len(got):
                return 404, {"Content-Type": "text/plain"}, b"not found"
            k = got[int(n)]
            return 200, {"Content-Type": "application/octet-stream", "X-Content-Type-Options": "nosniff",
                         "Content-Disposition": "attachment; filename=kept-" + did + "-" + n}, k["data"]
        rows = "".join(f"<tr><td><code>{_e(k['path'])}</code></td><td>{len(k['data'])} bytes</td>"
                       f"<td><a href=/app/admin/kept/{did}/{i}>Download</a></td></tr>" for i, k in enumerate(got))
        return self.web._page(None, "Kept copies", f"<table>{rows}</table>")

    def _notices(self, acct: Account, sess: Session) -> str:
        me = self.me(acct)
        if me is None:
            return ""
        notes = self.mod.notices(me)
        self.mod.kv.putc("mod", "seen/" + me.hex(), max((n["at"] for n in notes), default=0))
        rows = []
        for n in notes:
            what = self._link({"kind": n["kind"], "id": n["subject"]}) if n["kind"] != "identity" else "your account"
            state = f"Lifted {stamp(n['lifted']['at'])}: {_e(n['lifted']['reason'])}" if n["lifted"] else ""
            appeal = "" if n["lifted"] else (
                f"<form method=post action=/app/notices/appeal>{csrf(sess)}"
                f"<input type=hidden name=id value='{n['id']}'><input type=hidden name=back value=/app/notices>"
                "<textarea name=text rows=2 maxlength=2000 required aria-label='Why this should be reconsidered' placeholder='Why this should be reconsidered'>"
                "</textarea><button class=quiet>Appeal</button></form>")
            rows.append(f"<section class=mod-item><p><b>{VERBS.get(n['action'], n['action'])}</b> · {what} · "
                        f"{stamp(n['at'])}</p><p>{_e(n['reason'])}</p>"
                        + (f"<p class=muted>{state}</p>" if state else "") + f"{appeal}</section>")
        return "".join(rows) + self.web.text.html("appeal") if rows else "<p class=muted>Nothing decided about your content.</p>"

    def report_form(self, sess: Session | None, about: str = "", error: str = "", done: bool = False) -> str:
        """Anyone's: what's wrong, with what, and (optionally) how to answer them."""
        if done:
            return "<p class='flash ok'>Reported.</p>"
        kinds = "".join(f"<option>{k}</option>" for k in self.mod.kinds)
        return ((f"<p class='flash err'>{_e(error)}</p>" if error else "")
                + "<form method=post action=/app/reports/new>" + (csrf(sess) if sess else "")
                + f"<label>About <input name=about value='{_e(about)}' required placeholder='A link'></label>"
                f"<label>Kind <select name=kind>{kinds}</select></label>"
                "<label>What's wrong <textarea name=text rows=4 maxlength=2000 required></textarea></label>"
                "<label>Contact <input name=contact maxlength=200 placeholder=Optional></label>"
                "<button>Report</button></form>")

    def subject_of(self, about: str) -> dict:
        about = (about or "").strip()
        if len(about) == 16 and all(c in "0123456789abcdef" for c in about):
            return {"kind": "decision", "decision": about}
        try:
            kind, sid = parse_subject(about, self.web.host)
        except ModerationError:
            return {"kind": "url", "url": about[:500]}
        return {"kind": kind, "id": sid} if kind != "hash" else {"kind": "url", "url": about[:500]}

    # --- actions ------------------------------------------------------------------------------

    def actions(self, acct: Account, form: dict, sess: Session | None = None) -> dict:
        """{route: (do, flash)}: run on the request's thread (none publishes)."""
        if self.mod is None:
            return {}
        me = self.me(acct)
        mod = self.mod

        def act():
            kind, sid = parse_subject(form.get("subject", ""), self.web.host)
            action = form.get("action", "")
            if kind == "object" and form.get("report"):
                r = mod.get_report(form["report"])
                kind = (r or {}).get("subject", {}).get("kind", kind)
            if kind == "object" and action.endswith("-author"):  # (the account that posted it)
                kind, sid, action = "identity", owner_of(sid), action[:-len("-author")]
            elif kind == "object" and self._is_room(sid):
                kind = "room"
            mod.act(me, action, kind, sid, form.get("reason", ""), report=form.get("report") or None,
                    preserve=form.get("preserve") == "1")

        return {
            "admin/act": (act, "Decided."),
            "admin/lift": (lambda: mod.lift(me, form.get("id", ""), form.get("reason", "")), "Lifted."),
            "admin/dismiss": (lambda: mod.dismiss(me, form.get("id", ""), form.get("note", "")), "Dismissed."),
            "admin/purge-source": (lambda: mod.purge_source(me, form.get("source", ""), form.get("reason", ""),
                                                            block=form.get("block") == "1"), "Deleted."),
            "admin/unblock-source": (lambda: mod.unblock_source(me, form.get("source", "")), "Unblocked."),
            "admin/grant": (lambda: mod.grant(me, parse_identity(form.get("identity", "").strip()),
                                              form.get("role")), "Added."),
            "admin/revoke": (lambda: mod.grant(me, parse_identity(form.get("identity", "")), None), "Removed."),
            "admin/invite": (lambda: self._make_invite(me, sess, form), "Invite made."),
            "admin/uninvite": (lambda: self._revoke_invite(me, form), "Invite revoked."),
            "admin/reset": (lambda: self._start_reset(me, sess, form), "Reset started."),
            "admin/trust-recovery": (lambda: mod.trust_recovery(me, parse_identity(form.get("identity", ""))),
                                     "Trusted."),
            "admin/reset-cancel": (lambda: self._cancel_reset(me, form), "Reset cancelled."),
            "admin/asked-dismiss": (lambda: self._dismiss_asked(me, form), "Dismissed."),
            **(self.limits.actions(me, form) if mod.can(me, "limits") else {}),
            "limits/invite": (lambda: self.limits.make_invite(acct, sess, form), "Invite made."),
            "notices/appeal": (lambda: mod.report("appeal", {"kind": "decision", "decision": form.get("id", "")},
                                                  form.get("text", ""), reporter=me), "Sent."),
            "reports/server": (lambda: mod.report(form.get("kind", "other"),
                                                  {"kind": "object", "id": parse_object(form.get("subject", ""))},
                                                  form.get("text", ""), reporter=me), "Reported."),
        }

    def _is_room(self, oid: bytes) -> bool:
        seq = self.web.roles.get("/sequencer")
        if seq is None:
            return False
        from coulomb.services import _h

        return seq.kv.get(seq.NS, "RH/" + _h(oid)[:16].hex()) is not None
