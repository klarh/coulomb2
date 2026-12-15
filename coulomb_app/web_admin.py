"""The web front end's moderation pages (coulomb.moderation): the staff's
(reports, decisions, staff, the log, preserved copies), an author's (what was
decided about their content, and an appeal), and a report form anyone can
use, signed in or not.

Staff act as themselves: their identity is in the log. Nothing here touches
anyone's repository; decisions change what this server carries."""

from __future__ import annotations

import urllib.parse
from typing import TYPE_CHECKING

from coulomb.ids import (
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
)
from coulomb.moderation import ModerationError, parse_subject

from .webpage import _e, button, csrf, stamp

if TYPE_CHECKING:
    from .hosted import Account, Session, Web

ACTIONS = {"object": ("withhold",), "room": ("withhold",), "identity": ("suspend", "block")}
VERBS = {"withhold": "Withheld", "suspend": "Suspended", "block": "Blocked"}
TABS = (("admin", "Reports"), ("admin/decisions", "Decisions"), ("admin/act", "Act"), ("admin/staff", "Staff"),
        ("admin/log", "Log"))


class Admin:
    def __init__(self, web: Web):
        self.web = web
        self.mod = web.host.mod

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
        elif route.startswith("admin/kept/"):
            return self._kept(me, route[len("admin/kept/"):])
        elif route == "admin/server" and self.mod.can(me, "staff"):  # (owners and admins)
            from . import web_metrics

            body = web_metrics.page(self.web.host.kv)
        else:
            return 404, {"Content-Type": "text/plain"}, b"not found"
        shown = TABS + ((("admin/server", "Server"),) if self.mod.can(me, "staff") else ())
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
                "<input name=reason maxlength=2000 required placeholder='Reason, for the author'>"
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
            who = _e(identity_text(r["reporter"])[:16] + "…" if r["reporter"] else "no account")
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
                "<input name=note maxlength=500 placeholder=Note><button class=quiet>Dismiss</button></form></section>")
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
            by = identity_text(d["by"])[:16] + "…" if d["by"] else "operator"
            kept = f" · <a href=/app/admin/kept/{d['id']}>kept copies</a>" \
                if d.get("preserve") and self.mod.can(me, "keep") else ""
            rows.append(
                f"<section class=mod-item><p><b>{VERBS.get(d['action'], d['action'])}</b> · "
                f"{self._link({'kind': d['kind'], 'id': d['subject']}, True)} · {stamp(d['at'])} · {_e(by)}{kept}</p>"
                f"<p>{_e(d['reason'])}</p>"
                f"<form method=post action=/app/admin/lift class=inline>{csrf(sess)}"
                f"<input type=hidden name=id value='{d['id']}'>"
                "<input type=hidden name=back value='/app/admin/decisions'>"
                "<input name=reason maxlength=2000 required placeholder=Reason><button class=quiet>Lift</button>"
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
        rows = "".join(
            f"<tr><td><a href='/app/people/{urllib.parse.quote(identity_text(s['iid']))}'>"
            f"<code>{identity_text(s['iid'])[:24]}…</code></a></td><td>{s['role']}</td><td>"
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

    def _log(self, about: str = "") -> str:
        try:
            subject = bytes.fromhex(about) if about else None
        except ValueError:
            subject = None
        entries = self.mod.log_about(subject) if subject else self.mod.log(newest=True, limit=200)
        rows = "".join(
            f"<tr><td>{e['seq']}</td><td>{stamp(e['at'])}</td><td>{_e(e['what'])}</td>"
            f"<td>{_e(identity_text(e['by'])[:16] + '…' if e['by'] else 'operator')}</td>"
            f"<td>{self._link(e['subject'], subject is None)}</td><td>{_e(e['reason'])}</td></tr>"
            for e in entries)
        if subject is not None:
            same = next((e["subject"] for e in entries if e["subject"].get("id") == subject), None)
            what = self._link(same) if same else f"<code>{about[:24]}…</code>"
            return (f"<p>{what} · <a href=/app/admin/log>All</a></p>"
                    + (f"<table>{rows}</table>" if rows else "<p class=muted>Nothing yet.</p>"))
        ok, n = self.mod.verify_log()
        state = "Intact" if ok else "<b class=err>Broken</b>"
        return f"<p>{n} entries · {state}</p><table>{rows}</table>"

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
                "<textarea name=text rows=2 maxlength=2000 required placeholder='Why this should be reconsidered'>"
                "</textarea><button class=quiet>Appeal</button></form>")
            rows.append(f"<section class=mod-item><p><b>{VERBS.get(n['action'], n['action'])}</b> · {what} · "
                        f"{stamp(n['at'])}</p><p>{_e(n['reason'])}</p>"
                        + (f"<p class=muted>{state}</p>" if state else "") + f"{appeal}</section>")
        return "".join(rows) or "<p class=muted>Nothing decided about your content.</p>"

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

    def actions(self, acct: Account, form: dict) -> dict:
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
