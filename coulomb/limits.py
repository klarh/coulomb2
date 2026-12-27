"""Limits per account (design C.Q): what this server lets each identity it hosts store and do.

Each limit is an *attribute* (`Attr`), registered with a default by whoever enforces it (the
content host registers "host.bytes" with its configured quota). A value is a whole number (0:
none) or UNLIMITED; an attribute nobody sets is *unset*, which falls through to the next place.

Groups set attributes; every account is in "everyone", and in any group staff add it to, for
good or until a time. An account's value for an attribute is:

  1. its own override, if staff set one (and it hasn't ended);
  2. else the most generous of its groups that set it ("everyone" included): UNLIMITED beats
     any number, a bigger number beats a smaller one;
  3. else the attribute's default.

So groups only ever give more; staff give less with an override. The one exception is "new"
(New accounts): for its first days (the group's "days", 7 unless staff say) an account takes New
accounts' values in place of Everyone's where New accounts sets them, so a server can give a
newcomer less until it's been around a while (`born`: when an account was made, from the host). Owners and admins change
groups (and "everyone"'s values); moderators, owners and admins put accounts in groups and set
overrides. Every change is an entry in the moderation log, about the account (or the group).

Keys, in the namespace "limits": "group/<id>" {"id", "name", "attrs", "at"} ("everyone" is the
group with id "everyone"), "member/<iid>/<id>" and "in/<id>/<iid>" {"at", "by", "until"} (an
account's groups; a group's members), "user/<iid>" {attr: {"value", "until"}}, "ver" and
"uver/<iid>" (counters: a process's cached answers are checked against them), and
"used/<attr>/<iid>/<period>" (what a counted attribute has used this period: a minute, an hour,
a day or a calendar month, UTC).

For staff, "near/<attr>/<iid>" (a standing amount) and "near/<attr>/<period>/<iid>" (counted per
period) list the accounts at NEAR of a limit or past it, or refused by it this month: kept as
they write (`watch`), so the list is read without going through every account.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .codec import decode, encode

NS = "limits"
UNLIMITED = "unlimited"
EVERYONE = "everyone"
NEW = "new"  # (accounts in their first days: see the module's docstring)
NEW_DAYS = 7
DAY_MS = 86_400_000
NAME_MAX = 60
CACHE_MAX = 4096
GROUP_ID = re.compile(r"^[0-9a-f]{16}$")
KB, MB, GB = 1024, 1024 * 1024, 1024 * 1024 * 1024
MONTH_KEEP_MS = 62 * 86400 * 1000  # (a month's count is kept a while past the month)
NEAR = 0.8  # (an account at this share of a limit is listed for staff as near it)


class LimitError(ValueError):
    pass


@dataclass(frozen=True)
class Attr:
    name: str
    label: str  # (what staff and the account are shown)
    kind: str  # "bytes" or "count"
    default: int | str  # a number, or UNLIMITED
    per: str | None = None  # None: a standing amount (bytes stored); else used up each "minute", "hour", "day" or "month"
    hint: str = ""  # (for staff: what it covers)


ATTRS = (
    Attr("host.bytes", "Storage", "bytes", GB,
         hint="Everything the account's site keeps on this server: posts and their records, images and video, "
              "and its published pages."),
    Attr("invites.month", "Invites a month", "count", 0, per="month",
         hint="Invites to sign up here the account may make each calendar month (staff's own aren't counted)."),
    Attr("lookups.text", "Handle lookups a message", "count", 8,
         hint="@handles on other servers (or domains) looked up for one post, caption or message, the first "
              "time each is seen; the rest show unlinked. Unlimited is the 20 mentions a message holds."),
    Attr("lookups.minute", "Handle lookups a minute", "count", 60,
         hint="Lookups of handles elsewhere the account may start in a minute, in posts, messages and "
              "people's pages (a message's worth at once). Answers already known don't count."),
    Attr("host.files", "Files", "count", 100_000,
         hint="Files the account's site keeps here: pages, records, packs, images. Each costs the server "
              "more than its bytes (its index rows), so a gigabyte of tiny files costs far more than one file."),
    Attr("host.writes", "Writes an hour", "count", 1200, per="hour",
         hint="Write requests to the account's site an hour, from all its devices: a publish sends a few, "
              "a client stuck in a loop many."),
    Attr("web.posts", "Posts an hour", "count", 60, per="hour",
         hint="Posts, articles, replies, pictures and comments a web account writes through this server an "
              "hour (the server writes them for it, so it can count them)."),
    Attr("web.media", "Uploads a day", "bytes", 512 * MB, per="day",
         hint="Pictures and files a web account uploads through this server a day."),
    Attr("web.keep", "Kept for it", "bytes", UNLIMITED,
         hint="The most a web account's own folder on this server may keep of the posts and pictures of "
              "those it follows: its keep setting can't go above it."),
    Attr("inbox.items", "Inbox items", "count", 10_000,
         hint="Messages and requests waiting in the account's inbox here until its devices collect them."),
    Attr("room.posts", "Posts in rooms a minute", "count", 120, per="minute",
         hint="Posts the account may point a room's or square's sequencer here at, a minute (each room has "
              "its own limit too)."),
)

PER_WORD = {"minute": "a minute", "hour": "an hour", "day": "a day", "month": "a month"}
THIS = {"minute": "this minute", "hour": "this hour", "day": "today", "month": "this month"}
_KEEP_MS = {"minute": 120_000, "hour": 7_200_000, "day": 2 * DAY_MS}


def _hx(iid: bytes) -> str:
    return iid.hex()


def more(a, b):
    """The more generous of two values (None: unset)."""
    if a is None:
        return b
    if b is None or a == UNLIMITED:
        return a
    return b if b == UNLIMITED or b > a else a


def valid(value) -> bool:
    return value == UNLIMITED or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)


def parse(attr: Attr, text: str):
    """A value as staff type it: "" (unset: None), "unlimited", a number ("0", "5"), and for bytes
    a size ("500 MB", "1.5 GB", "2g")."""
    t = (text or "").strip().lower().replace(",", "")
    if not t:
        return None
    if t in ("unlimited", "∞", "no limit", "none"):
        return UNLIMITED
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?", t) if attr.kind == "bytes" else re.fullmatch(r"(\d+)", t)
    if not m:
        raise LimitError(f"{attr.label}: a number, " + ("a size like 500 MB or 2 GB, " if attr.kind == "bytes" else "")
                         + "or unlimited")
    n = float(m.group(1)) if attr.kind == "bytes" else int(m.group(1))
    unit = {"": 1, "k": KB, "m": MB, "g": GB, "t": GB * 1024}[m.group(2)] if attr.kind == "bytes" else 1
    if attr.kind == "bytes" and m.group(2) == "" and n < KB and n != 0:
        unit = MB  # ("500": megabytes; nobody means 500 bytes)
    return int(n * unit)


def show(attr: Attr, value) -> str:
    """A value for people: "1 GB", "3 a month", "unlimited", "" (unset)."""
    if value is None:
        return ""
    if value == UNLIMITED:
        return "unlimited"
    if attr.kind == "bytes":
        return size(value)
    return f"{value}"


def size(n: int) -> str:
    for unit, m in (("TB", GB * 1024), ("GB", GB), ("MB", MB), ("KB", KB)):
        if n >= m:
            v = n / m
            return f"{v:.1f}".rstrip("0").rstrip(".") + " " + unit
    return f"{n} bytes"


def period(now_ms: int, per: str = "month") -> str:
    """The period `now_ms` is in (UTC): "2027-01", "2027-01-31", "2027-01-31T14", "2027-01-31T14:05"."""
    t = time.gmtime(now_ms / 1000)
    out = f"{t.tm_year:04d}-{t.tm_mon:02d}"
    if per != "month":
        out += f"-{t.tm_mday:02d}"
    if per in ("hour", "minute"):
        out += f"T{t.tm_hour:02d}"
    if per == "minute":
        out += f":{t.tm_min:02d}"
    return out


def keep_ms(per: str | None) -> int:
    """How long a period's count is kept: a while past its end."""
    return _KEEP_MS.get(per or "", MONTH_KEEP_MS)


class Limits:
    """`mod`: the server's moderation (its roles decide who may change what; its log records it).
    None: no checks and no log (tests, tools)."""

    def __init__(self, kv, clock: Callable[[], int], mod=None, attrs=ATTRS):
        self.kv, self.clock, self.mod = kv, clock, mod
        self.attrs: dict[str, Attr] = {a.name: a for a in attrs}
        self._cache: dict[bytes, tuple] = {}  # iid -> (ver, uver, good_until, resolved, sources)
        self._lock = threading.Lock()
        self.born: Callable[[bytes], int | None] | None = None  # (when an account was made: the host's)

    def register(self, attr: Attr):
        """An attribute and its default (the enforcing role's: e.g. the host's configured quota)."""
        self.attrs[attr.name] = attr
        self._cache.clear()

    def attr(self, name: str) -> Attr:
        a = self.attrs.get(name)
        if a is None:
            raise LimitError(f"no limit called {name}")
        return a

    # --- who --------------------------------------------------------------------------------

    def _may(self, actor, what: str):
        if actor is not None and self.mod is not None and not self.mod.can(actor, what):
            raise LimitError("only owners and admins change groups" if what == "groups"
                             else "only staff change an account's limits")

    def _log(self, actor, what: str, subject: dict, reason: str = "", **extra):
        if self.mod is not None:
            self.mod._log(actor, what, subject, (reason or "").strip()[:2000], **extra)

    def _bump(self, key: str = "ver"):
        while True:
            raw = self.kv.get(NS, key)
            n = int(raw) + 1 if raw is not None else 1
            if self.kv.cas(NS, key, str(n).encode(), raw):
                return

    def _ver(self, key: str = "ver") -> int:
        raw = self.kv.get(NS, key)
        return int(raw) if raw is not None else 0

    # --- values -----------------------------------------------------------------------------

    def _values(self, attrs: dict) -> dict:
        """Staff's attrs, checked: {name: value}, unset ones dropped."""
        out = {}
        for k, v in (attrs or {}).items():
            self.attr(k)
            if v is None:
                continue
            if not valid(v):
                raise LimitError(f"{self.attrs[k].label}: a whole number of at least 0, or unlimited")
            out[k] = v
        return out

    @staticmethod
    def _live(entry: dict | None, now: int) -> bool:
        return entry is not None and (entry.get("until") is None or entry["until"] > now)

    def _until(self, until) -> int | None:
        if until is None:
            return None
        if not isinstance(until, int) or until <= self.clock():
            raise LimitError("an end date has to be in the future")
        return until

    # --- groups -----------------------------------------------------------------------------

    def group(self, gid: str) -> dict | None:
        g = self.kv.getc(NS, "group/" + gid)
        if g is None and gid == EVERYONE:
            return {"id": EVERYONE, "name": "Everyone", "attrs": {}, "at": None}
        if gid == NEW:
            return {"id": NEW, "name": "New accounts", "attrs": {}, "at": None, **(g or {}), "days": (g or {}).get("days")
                    or NEW_DAYS}
        return g

    def groups(self) -> list[dict]:
        """Every group but "everyone" and "new", by name."""
        out = [g for _, g in self.kv.scanc(NS, "group/") if g["id"] not in (EVERYONE, NEW)]
        return sorted(out, key=lambda g: g["name"].lower())

    def size_of(self, gid: str) -> int:
        """How many accounts are in a group now (ended memberships that haven't been tidied too)."""
        return self.kv.count(NS, f"in/{gid}/")

    def _name(self, name: str) -> str:
        name = " ".join((name or "").split())
        if not name or len(name) > NAME_MAX:
            raise LimitError(f"a group's name is 1-{NAME_MAX} characters")
        if name.lower() in ("everyone", "new accounts") or any(g["name"].lower() == name.lower() for g in self.groups()):
            raise LimitError(f"there's already a group called {name}")
        return name

    def make_group(self, actor, name: str, attrs: dict, reason: str = "") -> str:
        self._may(actor, "groups")
        g = {"id": os.urandom(8).hex(), "name": self._name(name), "attrs": self._values(attrs), "at": self.clock()}
        self.kv.putc(NS, "group/" + g["id"], g)
        self._bump()
        self._log(actor, "group", {"kind": "group", "id": g["id"].encode(), "name": g["name"]}, reason,
                  attrs=g["attrs"])
        return g["id"]

    def edit_group(self, actor, gid: str, name: str | None, attrs: dict, reason: str = "",
                   days: int | None = None) -> None:
        """Rename a group and set its values (all of them: those left out are unset); "everyone"
        and "new" keep their names. `days`: how long an account counts as new ("new" only)."""
        self._may(actor, "groups")
        g = self.group(gid)
        if g is None:
            raise LimitError("there's no such group")
        new = {**g, "attrs": self._values(attrs)}
        fixed = gid in (EVERYONE, NEW)
        if gid == NEW and days is not None:
            if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
                raise LimitError("an account is new for 1 to 365 days")
            new["days"] = days
        if not fixed and name is not None and " ".join(name.split()).lower() != g["name"].lower():
            new["name"] = self._name(name)
        elif not fixed and name is not None:
            new["name"] = " ".join(name.split())
        if new == g:
            return
        self.kv.putc(NS, "group/" + gid, new)
        self._bump()
        self._log(actor, "group", {"kind": "group", "id": gid.encode(), "name": new["name"]}, reason,
                  attrs=new["attrs"], was=g["attrs"])

    def drop_group(self, actor, gid: str, reason: str = "") -> None:
        """Delete a group; its members leave it."""
        self._may(actor, "groups")
        g = self.kv.getc(NS, "group/" + gid)
        if g is None or gid in (EVERYONE, NEW):
            raise LimitError("there's no such group")
        for k, _ in list(self.kv.scan(NS, f"in/{gid}/")):
            iid_hex = k.rsplit("/", 1)[1]
            self.kv.delete(NS, f"member/{iid_hex}/{gid}")
            self.kv.delete(NS, k)
        self.kv.delete(NS, "group/" + gid)
        self._bump()
        self._log(actor, "ungroup", {"kind": "group", "id": gid.encode(), "name": g["name"]}, reason)

    # --- members ----------------------------------------------------------------------------

    def members(self, gid: str, after: str | None = None, limit: int = 50) -> list[dict]:
        """[{"iid", "at", "by", "until"}], by identity, `limit` at a time (after: the last's hex)."""
        now = self.clock()
        out = []
        for k, m in self.kv.scanc(NS, f"in/{gid}/", after=f"in/{gid}/{after}" if after else None, limit=limit):
            if self._live(m, now):
                out.append({**m, "iid": bytes.fromhex(k.rsplit("/", 1)[1])})
        return out

    def groups_of(self, iid: bytes) -> list[dict]:
        """The account's groups now: [{"id", "name", "attrs", "at", "by", "until"}], by name."""
        now, out = self.clock(), []
        for k, m in self.kv.scanc(NS, f"member/{_hx(iid)}/"):
            g = self.group(k.rsplit("/", 1)[1])
            if g is not None and self._live(m, now):
                out.append({**g, **{x: m.get(x) for x in ("at", "by", "until")}})
        return sorted(out, key=lambda g: g["name"].lower())

    def add(self, actor, gid: str, iid: bytes, until: int | None = None, reason: str = "") -> None:
        """Put an account in a group (again: a new end date), for good or `until` a time."""
        self._may(actor, "limits")
        g = self.group(gid)
        if g is None or gid in (EVERYONE, NEW):
            raise LimitError("there's no such group")
        m = {"at": self.clock(), "by": actor, "until": self._until(until)}
        ttl = m["until"] - self.clock() if m["until"] else None
        self.kv.putc(NS, f"member/{_hx(iid)}/{gid}", m, ttl)
        self.kv.putc(NS, f"in/{gid}/{_hx(iid)}", m, ttl)
        self._bump("uver/" + _hx(iid))
        self._log(actor, "assign", {"kind": "identity", "id": iid}, reason, group=g["name"], until=m["until"])

    def remove(self, actor, gid: str, iid: bytes, reason: str = "") -> bool:
        self._may(actor, "limits")
        g = self.group(gid)
        gone = self.kv.delete(NS, f"member/{_hx(iid)}/{gid}")
        self.kv.delete(NS, f"in/{gid}/{_hx(iid)}")
        if gone:
            self._bump("uver/" + _hx(iid))
            self._log(actor, "unassign", {"kind": "identity", "id": iid}, reason,
                      group=(g or {}).get("name", gid))
        return gone

    # --- overrides --------------------------------------------------------------------------

    def overrides(self, iid: bytes) -> dict:
        """{attr: {"value", "until", "at", "by"}} in force for this account."""
        now = self.clock()
        got = self.kv.getc(NS, "user/" + _hx(iid)) or {}
        return {k: v for k, v in got.items() if self._live(v, now)}

    def set_override(self, actor, iid: bytes, name: str, value, until: int | None = None,
                     reason: str = "") -> None:
        """This account's own value for an attribute (None: take it away), for good or `until`."""
        self._may(actor, "limits")
        a = self.attr(name)
        if value is not None and not valid(value):
            raise LimitError(f"{a.label}: a whole number of at least 0, or unlimited")
        until = self._until(until) if value is not None else None
        while True:
            raw = self.kv.get(NS, "user/" + _hx(iid))
            cur = decode(raw) if raw is not None else {}
            was = cur.get(name)
            new = dict(cur)
            if value is None:
                if name not in new:
                    return
                del new[name]
            else:
                new[name] = {"value": value, "until": until, "at": self.clock(), "by": actor}
            if self.kv.cas(NS, "user/" + _hx(iid), encode(new), raw):
                break
        self._bump("uver/" + _hx(iid))
        self._log(actor, "limit", {"kind": "identity", "id": iid}, reason, attr=name,
                  value=value, until=until, was=(was or {}).get("value"))

    # --- resolving --------------------------------------------------------------------------

    def resolve(self, iid: bytes) -> dict:
        """{attr: value} for this account: every registered attribute, never unset."""
        return self._resolved(iid)[0]

    def explain(self, iid: bytes) -> dict:
        """{attr: (value, where it comes from)}: "override", a group's name, "default" (staff's view)."""
        values, sources = self._resolved(iid)
        return {k: (values[k], sources[k]) for k in values}

    def value(self, iid: bytes, name: str):
        """One attribute's value: a number, or UNLIMITED."""
        return self.resolve(iid)[name]

    def _resolved(self, iid: bytes) -> tuple[dict, dict]:
        now, ver, uver = self.clock(), self._ver(), self._ver("uver/" + _hx(iid))
        hit = self._cache.get(iid)
        if hit and hit[0] == ver and hit[1] == uver and now < hit[2] and hit[5] == len(self.attrs):
            return hit[3], hit[4]
        values, sources, ends = {}, {}, []
        own = self.overrides(iid)
        base = [self.group(EVERYONE)]
        new = self.group(NEW)
        born = self.born(iid) if self.born is not None and new["attrs"] else None
        if born is not None and now < born + new["days"] * DAY_MS:  # (New accounts' values in Everyone's place)
            base = [new, {**base[0], "attrs": {k: v for k, v in base[0]["attrs"].items() if k not in new["attrs"]}}]
            ends.append(born + new["days"] * DAY_MS)
        groups = base + self.groups_of(iid)
        ends += [g["until"] for g in groups if g.get("until")] + [o["until"] for o in own.values() if o.get("until")]
        for name, a in self.attrs.items():
            if name in own:
                values[name], sources[name] = own[name]["value"], "override"
                continue
            best, src = None, None
            for g in groups:
                v = g["attrs"].get(name)
                if v is not None and (best is None or (v != best and more(best, v) == v)):
                    best, src = v, g["name"]
            values[name], sources[name] = (best, src) if best is not None else (a.default, "default")
        good_until = min(ends) if ends else float("inf")
        with self._lock:
            if len(self._cache) >= CACHE_MAX:
                self._cache.pop(next(iter(self._cache)))
            self._cache[iid] = (ver, uver, good_until, values, sources, len(self.attrs))
        return values, sources

    # --- counted per period -----------------------------------------------------------------

    def _used_key(self, a: Attr, iid: bytes) -> str:
        return f"used/{a.name}/{_hx(iid)}/{period(self.clock(), a.per)}"

    def used(self, iid: bytes, name: str) -> int:
        a = self.attr(name)
        raw = self.kv.get(NS, self._used_key(a, iid)) if a.per else None
        return int(raw) if raw is not None else 0

    def left(self, iid: bytes, name: str):
        """What's left this period: a number, or UNLIMITED."""
        v = self.value(iid, name)
        return UNLIMITED if v == UNLIMITED else max(0, v - self.used(iid, name))

    def take(self, iid: bytes, name: str, n: int = 1) -> None:
        """Use `n` of a counted attribute this period, or refuse (LimitError) if that's more than
        is left. Compared and swapped: two at once can't both take the last one."""
        a = self.attr(name)
        if not a.per:
            raise LimitError(f"{name} isn't counted per period")
        limit = self.value(iid, name)
        if limit == UNLIMITED:
            return
        key = self._used_key(a, iid)
        while True:
            raw = self.kv.get(NS, key)
            cur = int(raw) if raw is not None else 0
            if cur + n > limit:
                if limit:
                    self.watch(iid, name, cur, limit, refused=True)
                raise LimitError(f"you've used your {a.label.lower()} ({show(a, limit)} {PER_WORD[a.per]})"
                                 if limit else f"your account can't use this ({a.label.lower()}: none)")
            new = str(cur + n).encode()
            if raw is None:
                if self.kv.add(NS, key, new, keep_ms(a.per)):
                    break
            elif self.kv.cas(NS, key, new, raw):
                break
        if a.per == "month" or self.close(cur + n, limit):  # (a short period's count: listed only near it)
            self.watch(iid, name, cur + n, limit)

    def give_back(self, iid: bytes, name: str, n: int = 1) -> None:
        """Undo a `take` (what it was for didn't happen)."""
        key = self._used_key(self.attr(name), iid)
        while True:
            raw = self.kv.get(NS, key)
            if raw is None:
                return
            if self.kv.cas(NS, key, str(max(0, int(raw) - n)).encode(), raw):
                break
        self.watch(iid, name, max(0, int(raw) - n), self.value(iid, name))

    # --- near their limits (for staff) ------------------------------------------------------

    def _near_key(self, name: str, iid: bytes | None = None) -> str:
        a = self.attr(name)
        base = f"near/{name}/" + (f"{period(self.clock(), a.per)}/" if a.per else "")
        return base + (_hx(iid) if iid is not None else "")

    @staticmethod
    def close(used: int, limit) -> bool:
        """Whether `used` is near `limit` (at NEAR of it or past it)."""
        return limit is not None and limit != UNLIMITED and limit > 0 and used >= NEAR * limit

    def watch(self, iid: bytes, name: str, used: int, limit, refused: bool = False) -> None:
        """Note where an account stands against a limit after it used some (or was refused):
        listed while it's near the limit (or was refused this month), dropped when it isn't."""
        key = self._near_key(name, iid)
        old = self.kv.getc(NS, key)
        now, this = self.clock(), period(self.clock())
        n = (old or {}).get("refused", 0) if (old or {}).get("period") == this else 0
        if refused:
            n += 1
        if not (refused or n or self.close(used, limit)):
            if old is not None:
                self.kv.delete(NS, key)
            return
        entry = {"used": used, "limit": limit, "at": now, "refused": n, "period": this,
                 "refused_at": now if refused else (old or {}).get("refused_at")}
        if old is not None and {**old, "at": now} == entry:
            return
        a = self.attr(name)
        self.kv.putc(NS, key, entry, MONTH_KEEP_MS if a.per == "month" or n else keep_ms(a.per) if a.per else None)

    def near(self, name: str, limit: int = 500) -> list[dict]:
        """Accounts listed as near this limit (this period's, for a counted one): [{"iid",
        "used", "limit", "at", "refused" (this month), "refused_at"}], `limit` at most."""
        prefix, this = self._near_key(name), period(self.clock())
        out = []
        for k, e in self.kv.scanc(NS, prefix, limit=limit):
            if e.get("period") != this:
                e = {**e, "refused": 0}
            out.append({**e, "iid": bytes.fromhex(k.rsplit("/", 1)[1])})
        return out

    def near_count(self, name: str) -> int:
        return self.kv.count(NS, self._near_key(name))
