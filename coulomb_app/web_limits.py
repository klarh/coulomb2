"""The web front end's limits pages (coulomb.limits, design C.Q): staff's (everyone's values,
groups, who's in them, one account's limits) under Moderation → Limits, and an account's own
(what it may keep and do here, and the invites it may make) under Settings → Limits.

Nothing here asks staff to paste an identity or pick from a list of every account: accounts are
found by typing the start of their site's name, and added to a group by typing their names. A
list of groups is the one list to choose from (there are few)."""

from __future__ import annotations

import calendar
import re
import time
import urllib.parse
from typing import TYPE_CHECKING

from coulomb.host import invite_link
from coulomb.ids import identity_text, parse_identity
from coulomb.limits import (
    EVERYONE,
    NEAR,
    NEW,
    PER_WORD,
    THIS,
    UNLIMITED,
    LimitError,
    parse,
    show,
    size,
)
from coulomb.mentions import short_id
from coulomb.moderation import ModerationError

from .webpage import _e, button, copyable, csrf, stamp

if TYPE_CHECKING:
    from .hosted import Account, Session
    from .web_admin import Admin

PAGE = 50  # (a group's members, a page at a time)
ADD_MAX = 200  # (names added to a group in one go)
INVITE_DAYS = (1, 7, 30)
DAY_MS = 86400 * 1000
HOME = "/app/admin/limits"


def _until(text: str) -> int | None:
    """A date typed (YYYY-MM-DD) as the end of that day, UTC, in ms (None: no date)."""
    t = (text or "").strip()
    if not t:
        return None
    try:
        day = time.strptime(t, "%Y-%m-%d")
    except ValueError:
        raise LimitError("an end date is a day like 2027-01-31") from None
    return (calendar.timegm(day) + 86400) * 1000


def _day(ms: int | None) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000 - 1)) if ms else ""


class LimitsPages:
    def __init__(self, admin: Admin):
        self.admin = admin
        self.mod = admin.mod
        self.web = admin.web
        self.lim = admin.mod.limits

    @property
    def host(self):
        return self.web.host

    # --- finding accounts -------------------------------------------------------------------

    def _account(self, text: str) -> tuple[bytes, str]:
        """(identity, what to call it) for a site name (any it has had) or an identity."""
        t = (text or "").strip()
        site = self.host._site_of_name(t.lower())
        if site is not None:
            return site["iid"], self.host.site_name(site["iid"]) or t.lower()
        try:
            iid = parse_identity(t)
        except ValueError:
            raise LimitError(f"there's no site here called {t}") from None
        return iid, self.host.site_name(iid) or short_id(iid)

    def _who(self, iid: bytes) -> str:
        """An account as a link to its limits page (or its identity, if it has no site here)."""
        name = self.host.site_name(iid)
        if name is None:
            return f"<code>{_e(identity_text(iid)[:20])}…</code>"
        return f"<a href='{HOME}/account/{urllib.parse.quote(name)}'>{_e(name)}</a>"

    # --- forms ------------------------------------------------------------------------------

    def _inputs(self, values: dict, blank: str) -> str:
        """A text box per attribute (blank: unset, which `blank` explains)."""
        out = ""
        for a in self.lim.attrs.values():
            v = show(a, values.get(a.name))
            eg = "e.g. 2 GB, 500 MB or unlimited" if a.kind == "bytes" else "e.g. 5 or unlimited"
            out += (f"<label>{_e(a.label)}{' (a month)' if a.per == 'month' and 'month' not in a.label else ''} "
                    f"<input name='a.{_e(a.name)}' value='{_e(v)}' placeholder='{_e(blank)}' "
                    f"title='{_e(a.hint)} {eg}' size=14></label>")
        return out

    def _values(self, form: dict) -> dict:
        return {a.name: parse(a, form.get("a." + a.name, "")) for a in self.lim.attrs.values()}

    def _summary(self, attrs: dict) -> str:
        parts = [f"{_e(a.label)}: {_e(show(a, attrs[a.name]))}" for a in self.lim.attrs.values()
                 if attrs.get(a.name) is not None]
        return " · ".join(parts) or "<span class=muted>sets nothing</span>"

    # --- pages ------------------------------------------------------------------------------

    def page(self, route: str, me: bytes | None, sess: Session, query: dict) -> str | None:
        rest = route[len("admin/limits"):].strip("/")
        if rest == "":
            return self._home(me, sess, query.get("q", ""))
        kind, _, arg = rest.partition("/")
        arg = urllib.parse.unquote(arg)
        if kind == "group" and arg:
            return self._group(me, sess, arg, query.get("after"))
        if kind == "account" and arg:
            return self._account_page(me, sess, arg)
        if kind == "near" and not arg:
            return self._near_page()
        return None

    # --- who's near their limits ------------------------------------------------------------

    def _near(self, name: str) -> list[dict]:
        """The accounts listed as near a limit, checked against what holds now (a limit raised
        since, or a site that shrank, drops out), fullest first: [{"iid", "used", "limit",
        "refused", "refused_at", "share"}]."""
        lim, a = self.lim, self.lim.attr(name)
        out = []
        for e in lim.near(name):
            limit = lim.value(e["iid"], name)
            if name in ("host.bytes", "host.files"):
                got = self.host._site_of(e["iid"])
                if got is None:
                    continue
                used = got[1].get("bytes", 0) if name == "host.bytes" else self.host.files_of(*got)
            else:
                used = lim.used(e["iid"], name) if a.per else e["used"]
            if not (e["refused"] or lim.close(used, limit)):
                continue
            share = used / limit if isinstance(limit, int) and limit > 0 else 0.0
            out.append({**e, "used": used, "limit": limit, "share": share})
        return sorted(out, key=lambda x: (-x["share"], -x["refused"]))

    def _near_summary(self) -> str:
        parts = []
        for a in self.lim.attrs.values():
            rows = self._near(a.name)
            if not rows:
                continue
            full = sum(1 for r in rows if r["share"] >= 1)
            refused = sum(1 for r in rows if r["refused"])
            bits = [f"{full} at the limit"] if full else []
            bits += [f"{len(rows) - full} near it"] if len(rows) > full else []
            bits += [f"{refused} refused this month"] if refused else []  # (counted by month whatever the period)
            parts.append(f"<li>{_e(a.label)}: {', '.join(bits)}</li>")
        if not parts:
            return "<h2>Near their limits</h2><p class=muted>No account is near any of its limits.</p>"
        return f"<h2>Near their limits</h2><ul>{''.join(parts)}</ul><p><a href={HOME}/near>See who</a></p>"

    def _near_page(self) -> str:
        out = (f"<p><a href={HOME}>Limits</a></p><p class=muted>Accounts at {int(100 * NEAR)}% of a limit or "
               "more, or refused by one this month (a site too full for a write, invites used up).</p>")
        for a in self.lim.attrs.values():
            rows = self._near(a.name)
            when = " " + THIS[a.per] if a.per else ""
            body = "".join(
                f"<tr><td>{self._who(r['iid'])}</td><td>{_e(show(a, r['used']) if a.kind == 'bytes' else str(r['used']))}"
                f"{when}</td><td>{_e(show(a, r['limit']))}</td>"
                f"<td>{int(100 * r['share'])}%</td><td>{r['refused'] or ''}"
                f"{' (last ' + stamp(r['refused_at']) + ')' if r['refused'] and r.get('refused_at') else ''}</td></tr>"
                for r in rows)
            out += f"<h2>{_e(a.label)}</h2>" + (
                f"<table><tr><th>Account</th><th>Used</th><th>Limit</th><th></th><th>Refused</th></tr>{body}</table>"
                if body else "<p class=muted>None.</p>")
        return out

    def _home(self, me: bytes | None, sess: Session, q: str) -> str:
        admin = self.mod.can(me, "groups")
        lim = self.lim
        every = lim.group(EVERYONE)
        defaults = " · ".join(f"{_e(a.label)} {_e(show(a, a.default))}" for a in lim.attrs.values())
        out = self._near_summary() + ("<p>Every account here has a limit for each of these. An account gets the most generous of its "
               "groups' values (everyone is in Everyone), unless it has its own. Groups only ever give more; to "
               "give one account less, set its own limit.</p>")
        if admin:
            out += (f"<h2>Everyone</h2><form method=post action=/app/admin/limits/everyone>{csrf(sess)}"
                    f"<input type=hidden name=back value={HOME}>{self._inputs(every['attrs'], 'server default')}"
                    "<button>Save</button></form>"
                    f"<p class=muted>Blank: the server's default ({defaults}).</p>")
        else:
            out += f"<h2>Everyone</h2><p>{self._summary(every['attrs'])}</p>"
        new = lim.group(NEW)
        if admin:
            out += (f"<h2>New accounts</h2><form method=post action=/app/admin/limits/new>{csrf(sess)}"
                    f"<input type=hidden name=back value={HOME}>"
                    f"<label>For their first <input name=days type=number min=1 max=365 value={new['days']}> days"
                    f"</label>{self._inputs(new['attrs'], 'as Everyone')}<button>Save</button></form>"
                    "<p class=muted>In place of Everyone's, where set.</p>")
        elif new["attrs"]:
            out += f"<h2>New accounts</h2><p>First {new['days']} days: {self._summary(new['attrs'])}</p>"
        rows = "".join(
            f"<tr><td><a href='{HOME}/group/{g['id']}'>{_e(g['name'])}</a></td><td>{self._summary(g['attrs'])}</td>"
            f"<td>{lim.size_of(g['id'])}</td></tr>" for g in lim.groups())
        out += "<h2>Groups</h2>" + (
            f"<table><tr><th>Group</th><th>Gives</th><th>Accounts</th></tr>{rows}</table>" if rows
            else "<p class=muted>No groups yet.</p>")
        if admin:
            out += (f"<form method=post action=/app/admin/limits/group-new>{csrf(sess)}"
                    f"<input type=hidden name=back value={HOME}>"
                    f"<label>New group <input name=name maxlength=60 required placeholder='e.g. Supporters'></label>"
                    f"{self._inputs({}, 'unset')}<button>Make the group</button></form>")
        out += ("<h2>An account</h2><form method=get action=/app/admin/limits>"
                f"<label>Site name starts with <input name=q value='{_e(q)}' maxlength=32 autocomplete=off></label>"
                "<button>Find</button></form>")
        if q:
            found = self.host.find(q)
            out += ("<ul>" + "".join(
                f"<li><a href='{HOME}/account/{urllib.parse.quote(s['name'])}'>{_e(s['name'])}</a> "
                f"<span class=muted>{size(s['bytes'])}</span></li>" for s in found) + "</ul>") if found \
                else "<p class=muted>No site's name starts with that.</p>"
        return out

    def _group(self, me: bytes | None, sess: Session, gid: str, after: str | None) -> str | None:
        g = self.lim.group(gid)
        if g is None or gid in (EVERYONE, NEW):
            return None
        here = f"{HOME}/group/{gid}"
        out = f"<p><a href={HOME}>Limits</a> · <a href='/app/admin/log?about={gid.encode().hex()}'>History</a></p>"
        if self.mod.can(me, "groups"):
            out += (f"<form method=post action=/app/admin/limits/group-edit>{csrf(sess)}"
                    f"<input type=hidden name=back value={here}><input type=hidden name=group value={gid}>"
                    f"<label>Name <input name=name value='{_e(g['name'])}' maxlength=60 required></label>"
                    f"{self._inputs(g['attrs'], 'unset')}<button>Save</button></form>"
                    + button(sess, "admin/limits/group-drop", "Delete the group", HOME, group=gid,
                             confirm=f"Delete {g['name']}? Its accounts leave it."))
        else:
            out += f"<h2>{_e(g['name'])}</h2><p>{self._summary(g['attrs'])}</p>"
        out += (f"<h2>Add accounts</h2><form method=post action=/app/admin/limits/members-add>{csrf(sess)}"
                f"<input type=hidden name=back value={here}><input type=hidden name=group value={gid}>"
                "<label>Site names <textarea name=names rows=3 required "
                "placeholder='alice bob carol (spaces, commas or lines between them)'></textarea></label>"
                "<label>Until <input type=date name=until></label><span class=muted>(blank: for good)</span>"
                "<button>Add</button></form>")
        members = self.lim.members(gid, after=after, limit=PAGE)
        rows = "".join(
            f"<tr><td>{self._who(m['iid'])}</td><td>{stamp(m['at']) if m.get('at') else ''}</td>"
            f"<td>{'until ' + _e(_day(m['until'])) if m.get('until') else ''}</td><td>"
            + button(sess, "admin/limits/member-remove", "Remove", here, group=gid,
                     identity=identity_text(m["iid"])) + "</td></tr>" for m in members)
        n = self.lim.size_of(gid)
        out += f"<h2>Accounts ({n})</h2>" + (
            f"<table><tr><th>Account</th><th>Added</th><th>Ends</th><th></th></tr>{rows}</table>" if rows
            else "<p class=muted>None.</p>")
        if len(members) == PAGE:
            out += f"<p><a href='{here}?after={members[-1]['iid'].hex()}'>More</a></p>"
        return out

    def _account_page(self, me: bytes | None, sess: Session, name: str) -> str | None:
        try:
            iid, shown = self._account(name)
        except LimitError:
            return None
        here = f"{HOME}/account/{urllib.parse.quote(name)}"
        lim = self.lim
        use = self.host.usage(name)
        out = (f"<p><a href={HOME}>Limits</a> · <a href='/app/admin/log?about={iid.hex()}'>History</a> · "
               f"<a href='/app/people/{urllib.parse.quote(identity_text(iid))}'>Profile</a></p><h2>{_e(shown)}</h2>")
        rows = ""
        for a_name, (value, source) in lim.explain(iid).items():
            a = lim.attr(a_name)
            now = ""
            if a.name == "host.bytes" and use is not None:
                now = f"{size(use['bytes'])} used"
            elif a.name == "host.files" and use is not None:
                now = f"{use['files']:,} kept"
            elif a.per:
                used = lim.used(iid, a.name)
                now = f"{size(used) if a.kind == 'bytes' else used} used {THIS[a.per]}"
            where = {"override": "its own", "default": "server default"}.get(source, source)
            rows += (f"<tr><td>{_e(a.label)}</td><td><b>{_e(show(a, value))}</b></td><td>{_e(now)}</td>"
                     f"<td class=muted>{_e(where)}</td></tr>")
        out += f"<table><tr><th></th><th>Limit</th><th>Now</th><th>From</th></tr>{rows}</table>"
        groups = lim.groups_of(iid)
        grows = "".join(
            f"<li><a href='{HOME}/group/{g['id']}'>{_e(g['name'])}</a>"
            f"{' until ' + _e(_day(g['until'])) if g.get('until') else ''} "
            + button(sess, "admin/limits/member-remove", "Remove", here, group=g["id"],
                     identity=identity_text(iid)) + "</li>" for g in groups)
        out += "<h2>Groups</h2>" + (f"<ul>{grows}</ul>" if grows else "<p class=muted>Only Everyone.</p>")
        mine = {g["id"] for g in groups}
        choices = "".join(f"<option value={g['id']}>{_e(g['name'])}</option>" for g in lim.groups()
                          if g["id"] not in mine)
        if choices:
            out += (f"<form method=post action=/app/admin/limits/join>{csrf(sess)}"
                    f"<input type=hidden name=back value='{_e(here)}'>"
                    f"<input type=hidden name=identity value={identity_text(iid)}>"
                    f"<label>Add to <select name=group>{choices}</select></label>"
                    "<label>Until <input type=date name=until></label><button>Add</button></form>")
        own = lim.overrides(iid)
        ends = sorted({o["until"] for o in own.values() if o.get("until")})
        out += (f"<h2>Its own limits</h2><p class=muted>These win over its groups, more or less generous. "
                f"Blank: none (its groups decide).</p>"
                f"<form method=post action=/app/admin/limits/override>{csrf(sess)}"
                f"<input type=hidden name=back value='{_e(here)}'>"
                f"<input type=hidden name=identity value={identity_text(iid)}>"
                f"{self._inputs({k: v['value'] for k, v in own.items()}, 'none')}"
                f"<label>Until <input type=date name=until value='{_e(_day(ends[0]) if ends else '')}'></label>"
                "<label>Reason <input name=reason maxlength=200></label><button>Save</button></form>")
        return out

    # --- actions ----------------------------------------------------------------------------

    def actions(self, me: bytes | None, form: dict) -> dict:
        lim = self.lim

        def everyone():
            lim.edit_group(me, EVERYONE, None, self._values(form), form.get("reason", ""))

        def new_accounts():
            try:
                days = int(form.get("days", ""))
            except ValueError:
                raise LimitError("an account is new for 1 to 365 days") from None
            lim.edit_group(me, NEW, None, self._values(form), form.get("reason", ""), days=days)

        def edit():
            lim.edit_group(me, form.get("group", ""), form.get("name", ""), self._values(form), form.get("reason", ""))

        def add_members():
            gid = form.get("group", "")
            names = [n for n in re.split(r"[\s,;]+", form.get("names", "")) if n]
            if not names:
                raise LimitError("type the site names to add")
            if len(names) > ADD_MAX:
                raise LimitError(f"at most {ADD_MAX} at a time")
            found, missing = [], []
            for n in dict.fromkeys(names):
                try:
                    found.append(self._account(n)[0])
                except LimitError:
                    missing.append(n)
            if missing:  # (none are added: fix the names and send them again)
                raise LimitError("no site here is called " + ", ".join(missing[:10])
                                 + (f" and {len(missing) - 10} more" if len(missing) > 10 else ""))
            until = _until(form.get("until", ""))
            for iid in found:
                lim.add(me, gid, iid, until, form.get("reason", ""))

        def join():
            lim.add(me, form.get("group", ""), self._account(form.get("identity", ""))[0],
                    _until(form.get("until", "")), form.get("reason", ""))

        def override():
            iid = self._account(form.get("identity", ""))[0]
            until, own = _until(form.get("until", "")), lim.overrides(iid)
            for name, value in self._values(form).items():
                had = own.get(name)
                if value is None and had is None:
                    continue
                if had is not None and had["value"] == value and had.get("until") == until:
                    continue
                lim.set_override(me, iid, name, value, until, form.get("reason", ""))

        return {
            "admin/limits/everyone": (everyone, "Saved."),
            "admin/limits/new": (new_accounts, "Saved."),
            "admin/limits/group-new": (lambda: lim.make_group(me, form.get("name", ""), self._values(form),
                                                              form.get("reason", "")), "Group made."),
            "admin/limits/group-edit": (edit, "Saved."),
            "admin/limits/group-drop": (lambda: lim.drop_group(me, form.get("group", ""), form.get("reason", "")),
                                        "Group deleted."),
            "admin/limits/members-add": (add_members, "Added."),
            "admin/limits/member-remove": (lambda: lim.remove(me, form.get("group", ""),
                                                              self._account(form.get("identity", ""))[0]),
                                           "Removed."),
            "admin/limits/join": (join, "Added."),
            "admin/limits/override": (override, "Saved."),
        }

    # --- the account's own ------------------------------------------------------------------

    def tab(self, acct: Account, sess: Session) -> str:
        """Settings → Limits: what this account may keep and do here (the limits, not where
        they come from), and invites it may make."""
        me = self.admin.me(acct)
        out = "<h2>Your limits here</h2><table>"
        use = self.host.usage(acct.name)
        values = self.lim.resolve(me) if me is not None else {}
        for a in self.lim.attrs.values():
            v = values.get(a.name)
            if a.name == "host.bytes":
                if use is None:
                    continue
                limit = "no limit" if use["limit"] is None else size(use["limit"])
                pct = f" ({100 * use['bytes'] // use['limit']}%)" if use["limit"] else ""
                out += f"<tr><td>{_e(a.label)}</td><td>{size(use['bytes'])} used of {limit}{pct}</td></tr>"
            elif a.name == "host.files":
                if use is not None and v is not None:
                    out += f"<tr><td>{_e(a.label)}</td><td>{use['files']:,} of {_e(show(a, v))}</td></tr>"
            elif a.per and v not in (None, 0):
                n = max(0, v - self.lim.used(me, a.name)) if v != UNLIMITED else 0
                left = f"{size(n) if a.kind == 'bytes' else n} left {THIS[a.per]}"
                out += f"<tr><td>{_e(a.label)}</td><td>{_e(left)} <span class=muted>({_e(show(a, v))} " \
                       f"{PER_WORD[a.per]})</span></td></tr>" if v != UNLIMITED else \
                    f"<tr><td>{_e(a.label)}</td><td>unlimited</td></tr>"
            elif not a.per and v is not None:
                out += f"<tr><td>{_e(a.label)}</td><td>{_e(show(a, v))}</td></tr>"
        out += "</table>"
        out += self._invite_part(acct, sess, me, values.get("invites.month"))
        return out

    def _invite_part(self, acct: Account, sess: Session, me: bytes | None, v) -> str:
        if me is None:
            return ""
        if self.mod.can(me, "invite"):
            return "<p class=muted>You make invites under <a href=/app/admin/invites>Moderation → Invites</a>.</p>"
        if not v:
            return ""
        made, sess.invite = sess.invite, None
        out = "<h2>Invite someone</h2>"
        if made:
            out += ("<section class=mod-item><p>Send this link to the person it's for. It works once, and it "
                    f"can't be shown again.</p>{copyable(made, 'pre')}</section>")
        if v != UNLIMITED and self.lim.used(me, "invites.month") >= v:
            return out + "<p class=muted>You've made all your invites for this month.</p>"
        days = "".join(f"<option value={d}{' selected' if d == INVITE_DAYS[1] else ''}>{d} day{'s' if d > 1 else ''}"
                       "</option>" for d in INVITE_DAYS)
        return out + (f"<form method=post action=/app/limits/invite>{csrf(sess)}"
                      "<input type=hidden name=back value=/app/settings/limits>"
                      "<label>Lasts <select name=days>" + days + "</select></label>"
                      "<label>Note <input name=note maxlength=200 placeholder='Optional: who it’s for'></label>"
                      "<button>Make an invite</button></form>")

    def make_invite(self, acct: Account, sess: Session | None, form: dict) -> None:
        """The account's own invite (counted against its month), its link kept to be shown once."""
        me = self.admin.me(acct)
        if sess is None or me is None:
            raise ModerationError("sign in again")
        try:
            days = int(form.get("days", INVITE_DAYS[1]))
        except ValueError:
            days = 0
        if days not in INVITE_DAYS:
            raise ModerationError(f"an invite lasts {', '.join(map(str, INVITE_DAYS))} days")
        host = self.host
        code = self.mod.invite(me, host, None, days * DAY_MS, form.get("note", ""))
        sess.invite = invite_link(self.web.public, host.key.public, code, None)
