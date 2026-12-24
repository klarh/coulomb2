"""Mentions (design II.9): a record of any type names identities.

A mention is the core `mention` link (indexed under the identity, so the
person's apps find it with a range read and `mentions(iid)` answers it), and,
for text that says `@bob`, the record's `"handles": {handle: identity}`: whom the
author's app meant by each handle when it was written, so the text keeps
pointing at that person whatever names change later. `@c1i…` names an
identity outright and needs no entry. The repo refuses a `handles` entry
that isn't also a `mention` link, so the index is never missing one.

Handles are resolved by the author's app, among the people it knows
(`handles`): a name counts only when exactly one person answers to it. A
server's handle (`@alice@host`) or a domain (`@alice.example`) that none of them
answers to is looked up on the network (`coulomb.handles`), a few a text at most.
`[text](@handle)` mentions too, showing its own text (see microblog.text).
"""

from __future__ import annotations

import bisect
import re
import urllib.parse
from collections.abc import Iterable

from . import handles as handles_mod
from .codec import encode
from .ids import entity_of_key, identity_text, parse_identity, prefix_range
from .index import links_prefix

REL = "mention"
# @handle or @name@host. Not after a word character, "@" or "/", so emails and URLs aren't mentions.
MENTION_RE = re.compile(r"(?<![\w@/])@(" + handles_mod.TEXT + ")", re.IGNORECASE)
AT_MAX = 20  # mentions per record
IID_LEN = 33


def is_handle(h) -> bool:
    """A handle as kept (`coulomb.handles.key`): lowercase, a server's host in ASCII."""
    return isinstance(h, str) and handles_mod.key(h) == h


def written(text: str) -> list[str]:
    """The handles a text says, as kept, in order, each once."""
    return list(dict.fromkeys(k for k in map(handles_mod.key, MENTION_RE.findall(text or "")) if k))


def targets(rec: dict) -> list[bytes]:
    return [t for r, t in rec.get("links") or () if r == REL and isinstance(t, bytes)]


def attach(rec: dict, mentions: Iterable[bytes] = (), at: dict[str, bytes] | None = None) -> dict:
    """`rec` with `mention` links to `mentions` and `at` as its `handles`
    (entries for identities not mentioned are dropped)."""
    mentions = list(dict.fromkeys(mentions))[:AT_MAX]
    if not mentions:
        return rec
    out = {**rec}
    links = list(rec.get("links") or []) + [[REL, m] for m in mentions]
    out["links"] = sorted({encode(x): x for x in links}.values(), key=encode)
    at = {h.lower(): i for h, i in sorted((at or {}).items()) if i in mentions and is_handle(h)}
    if at:
        out["handles"] = at
    return out


def check(rec: dict) -> str | None:
    """Why a record's mentions are malformed (None: they're fine)."""
    at = rec.get("handles")
    if at is None:
        return None
    mentioned = set(targets(rec))
    if not isinstance(at, dict) or len(at) > AT_MAX:
        return f"'handles' is a map of at most {AT_MAX} handles"
    for h, i in at.items():
        if not is_handle(h) or h != h.lower():
            return f"'handles': {h!r} isn't a lowercase handle"
        if not (isinstance(i, bytes) and len(i) == IID_LEN) or i not in mentioned:
            return f"'handles': {h} must name an identity the record links as a mention"
    return None


def at_map(rec: dict, text: str | None = None) -> dict[str, bytes]:
    """{handle: identity} for the handles in a record's text (`text`, else its
    "text" field): its `handles` entries and whole identities (@c1i…), each only if
    the record also links it as a mention."""
    mentioned = set(targets(rec))
    out = {}
    at = rec.get("handles")
    for h, i in at.items() if isinstance(at, dict) else ():
        if is_handle(h) and i in mentioned:
            out[h.lower()] = i
    for h in written(str(rec.get("text", "")) if text is None else text):
        if h.startswith("c1i") and h not in out:
            try:
                i = parse_identity(h)
            except ValueError:
                continue
            if i in mentioned:
                out[h] = i
    return out


# --- names for people whose profile isn't held -------------------------------------------

def stand_in(iid: bytes) -> str:
    """What a build calls someone whose profile it doesn't hold (microblog.profile@1,
    gallery.name@1): kept as is, so a page drawn with it is drawn the same; `short_name`
    replaces it where it's shown."""
    return identity_text(iid)[:12] + "…"


def short_id(iid: bytes) -> str:
    """A short tag for an identity: its text's first characters after "c1iae" (the same for
    every identity: the hash's tag), 30 bits. Tells apart the people one reader sees."""
    t = identity_text(iid)
    return t[:3] + "…" + t[5:11]


def location_handle(location: str, here: str | None = None) -> str | None:
    """@name@host for a site at host/…/name/ (@name if `host` is `here`), @host for one at
    its own domain's root; None if it isn't a URL."""
    u = urllib.parse.urlsplit(location or "")
    host = (u.hostname or "").lower()
    if not host:
        return None
    segs = [s for s in u.path.split("/") if s]
    if not segs:
        return "@" + host
    return "@" + segs[-1] + ("" if here and host == here.lower() else "@" + host)


def short_name(iid: bytes, name: str | None, local=None, location=None, here: str | None = None) -> str:
    """The name to show for someone: `name` if it's theirs (not the stand-in); else @name if
    they have a site on this server (`local(iid)`: its name); else from where their site is
    (`location(iid)`, known from following or reading them); else `short_id`. Each step is
    a lookup, only when the one before had nothing."""
    if name and name != stand_in(iid):
        return name
    got = local(iid) if local is not None else None
    if got:
        return "@" + got
    loc = location(iid) if location is not None else None
    return (location_handle(loc, here) if loc else None) or short_id(iid)


# --- resolving handles (the author's app) ---------------------------------------------------

def site_handle(location: str) -> str:
    """The name a site answers to: its location's last path segment, or its host's first label."""
    parts = urllib.parse.urlsplit(location)
    segs = [s for s in parts.path.split("/") if s]
    return segs[-1] if segs else (parts.hostname or "").split(".")[0]


def name_handle(name: str) -> str:
    """The handle a display name answers to: without spaces or punctuation."""
    return re.sub(r"[^\w.-]", "", name or "", flags=re.ASCII)


def handles(people: dict[bytes, tuple[list[str], str | None]],
            directory: dict[str, bytes] | None = None) -> dict[str, set[bytes]]:
    """Who each handle can mean: `people` {identity: (locations, display name)}
    answer to their site's name and their display name's handle; `directory`
    (e.g. a hosted server's own sites) adds {handle: identity}."""
    out: dict[str, set[bytes]] = {}

    def add(h: str, iid: bytes):
        k = handles_mod.key(h)
        if k:
            out.setdefault(k, set()).add(iid)

    for iid, (locs, name) in people.items():
        for loc in locs[:1]:
            add(site_handle(loc), iid)
        if name:
            add(name_handle(name), iid)
    for h, iid in (directory or {}).items():
        add(h, iid)
    return out


def resolve(text: str, known, keep: dict[str, bytes] | None = None,
            lookup=None) -> tuple[list[bytes], dict[str, bytes]]:
    """The identities a text's handles mean, and the `handles` map to store:
    @c1i… is that identity; `keep` (what handles meant before: an edit keeps
    them); otherwise whoever alone answers to the handle in `known()`
    ({handle: {identity}}, called only if needed); otherwise, for a server's
    handle or a domain, `lookup(handle, budget)` (`coulomb.handles.Checker.lookup`:
    at most `lookup.most` for the text, failures included -- LOOKUPS_MAX if it doesn't say, no
    more than AT_MAX if it's None -- those all at once)."""
    table = None
    at: dict[str, bytes] = {}
    asked: list[str] = []
    for h in written(text)[:AT_MAX]:
        if keep and h in keep:
            at[h] = keep[h]
        elif h.startswith("c1i"):
            try:
                at[h] = parse_identity(h)
            except ValueError:
                pass
        else:
            table = known() if table is None else table
            who = table.get(h, ())
            if len(who) == 1:
                at[h] = next(iter(who))
            elif not who and lookup is not None and handles_mod.kind(h) != "local":
                asked.append(h)
    most = getattr(lookup, "most", handles_mod.LOOKUPS_MAX)
    got = _looked_up(asked, lookup, AT_MAX if most is None else most) if asked else {}
    at = {h: at.get(h) or got.get(h) for h in written(text)[:AT_MAX] if at.get(h) or got.get(h)}
    return list(dict.fromkeys(at.values())), {h: i for h, i in at.items() if not h.startswith("c1i")}


_POOL = None


def _looked_up(hs: list[str], lookup, most: int) -> dict[str, bytes]:
    """{handle: identity} of those `lookup` finds: in parallel (a text waits on its slowest,
    not their sum), within the text's budget; one at a time where there are no threads."""
    global _POOL
    budget = handles_mod.Budget(most)
    hs = hs[:most]
    if len(hs) > 1:
        try:
            if _POOL is None:
                from concurrent.futures import ThreadPoolExecutor

                _POOL = ThreadPoolExecutor(max_workers=handles_mod.LOOKUPS_MAX, thread_name_prefix="handles")
            futs = {h: _POOL.submit(lookup, h, budget) for h in hs}
            return {h: i for h, f in futs.items() if (i := f.result()) is not None}
        except RuntimeError:  # (no threads: the browser device's Python)
            pass
    return {h: i for h in hs if (i := lookup(h, budget)) is not None}


class Index:
    """Who an @handle being typed may mean, for a compose box's suggestions: built once from a
    handle table (`handles`: {handle: {identity}}) and names (`name_of(identity)`: their name,
    or None), then each keystroke a range read of two sorted lists (handles, and the words of
    names). Its owner builds it again when what it's built from changes. A handle is offered only
    where the table has it mean one person, as `resolve` would link it."""

    def __init__(self, table: dict[str, set[bytes]], me: bytes, name_of, follows=frozenset()):
        self.table, self.me, self.follows = table, me, set(follows)
        self.by: dict[bytes, list[str]] = {}
        for h, who in table.items():
            if len(who) == 1 and (i := next(iter(who))) != me:
                self.by.setdefault(i, []).append(h)
        self.names = {i: " ".join(str(name_of(i) or "").split()) for i in self.by}
        self._handles = sorted((h, i) for i, hs in self.by.items() for h in hs)
        self._words = sorted({(w, i) for i, name in self.names.items() for w in name.lower().split()})

    @staticmethod
    def _starting(rows: list[tuple[str, bytes]], p: str):
        k = bisect.bisect_left(rows, (p,))
        while k < len(rows) and rows[k][0].startswith(p):
            yield rows[k][1]
            k += 1

    def suggest(self, prefix: str, among: dict[bytes, list[str]] | None = None, name_of=None,
                n: int = 8) -> list[dict]:
        """[{"handle", "name", "identity", "insert"}] whose handle or a word of whose name starts
        with `prefix`. `among` ({identity: their sites}: a chat's members, a few) come first, then
        people I follow, then handles that start so; a member without a handle is offered as
        [their name](@their identity). A bare @ offers those first ones only."""
        p, among = prefix.lower(), {i: v for i, v in (among or {}).items() if i != self.me}

        def called(i):
            return self.names.get(i) or " ".join(str((name_of(i) if name_of else None) or "").split())

        extra: dict[bytes, list[str]] = {}
        if among:  # (their own handles, where nobody else here answers to one)
            for h, who in handles({i: (locs, called(i)) for i, locs in among.items()}).items():
                i = next(iter(who))
                if len(who) == 1 and not self.table.get(h, set()) - {i}:
                    extra.setdefault(i, []).append(h)
        lead = self.follows | set(among)
        if p:
            cand = set(self._starting(self._handles, p)) | set(self._starting(self._words, p)) | set(among)
        else:
            cand = (lead & set(self.by)) | set(among) or {i for _, i in self._handles[:n]}
        got = []
        for i in cand:
            hs = sorted(set(self.by.get(i, [])) | set(extra.get(i, [])))
            name = called(i)
            hit = [h for h in hs if h.startswith(p)]
            if p and not hit and not any(w.startswith(p) for w in name.lower().split()):
                continue
            if hs:
                plain = name_handle(name).lower()  # (the site's own name before the display name's)
                h = min(hit or hs, key=lambda h: ("@" in h, h == plain, len(h), h))
                insert = f"@{h} "
            else:
                h = identity_text(i)
                insert = f"[{_BRACKETS.sub('', name) or 'someone'}](@{h}) "
            got.append(((i not in lead, not hit, h), {"handle": h, "name": name or h, "identity": i, "insert": insert}))
        return [x for _, x in sorted(got, key=lambda g: g[0])[:n]]


_BRACKETS = re.compile(r"[\[\]]")


# --- finding them -----------------------------------------------------------------------------

def mentioning(store, iid: bytes, limit: int | None = None) -> list[bytes]:
    """The live entities this store holds that mention `iid`, oldest first."""
    out = []
    for k, _ in store.range("links", *prefix_range(links_prefix(REL, iid)), limit=limit):
        e = store.entity(entity_of_key(k))
        if e is not None and e.live:
            out.append(e.id)
    return out
