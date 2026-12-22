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
    at most LOOKUPS_MAX for the text, failures included)."""
    table = None
    budget = handles_mod.Budget()
    at: dict[str, bytes] = {}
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
                got = lookup(h, budget)
                if got is not None:
                    at[h] = got
    return list(dict.fromkeys(at.values())), {h: i for h, i in at.items() if not h.startswith("c1i")}


def suggest(table: dict[str, set[bytes]], prefix: str, me: bytes, name_of, first=frozenset(),
            among=(), n: int = 8) -> list[dict]:
    """Who an @handle being typed may mean, for a compose box's suggestions: [{"handle",
    "name", "identity", "insert"}], whose handle or a word of whose display name starts with
    `prefix` (`name_of(identity)`: their name, or None), never `me`. A handle is offered only
    where `table` ({handle: {identity}}: `handles`) has it mean one person, as `resolve` would
    link it; someone in `among` (a chat's members, say) without one is offered as
    [their name](@their identity). `first` and `among` come first; then handles that start so."""
    p = prefix.lower()
    by: dict[bytes, list[str]] = {}
    for h, who in table.items():
        if len(who) == 1 and (i := next(iter(who))) != me:
            by.setdefault(i, []).append(h)
    for i in among:
        if i != me:
            by.setdefault(i, [])
    lead = set(first) | set(among)
    got = []
    for i, hs in by.items():
        name = " ".join(str(name_of(i) or "").split())
        hit = [h for h in hs if h.startswith(p)]
        if not hit and not any(w.startswith(p) for w in name.lower().split()):
            continue
        if hit or hs:
            plain = name_handle(name).lower()  # (the site's own name before the display name's)
            h = min(hit or hs, key=lambda h: ("@" in h, h == plain, len(h), h))
            insert = f"@{h} "
        else:
            h = identity_text(i)
            label = re.sub(r"[\[\]]", "", name) or "someone"
            insert = f"[{label}](@{h}) "
        got.append(((i not in lead, not hit, h), {"handle": h, "name": name or h, "identity": i, "insert": insert}))
    return [x for _, x in sorted(got, key=lambda g: g[0])[:n]]


# --- finding them -----------------------------------------------------------------------------

def mentioning(store, iid: bytes, limit: int | None = None) -> list[bytes]:
    """The live entities this store holds that mention `iid`, oldest first."""
    out = []
    for k, _ in store.range("links", *prefix_range(links_prefix(REL, iid)), limit=limit):
        e = store.entity(entity_of_key(k))
        if e is not None and e.live:
            out.append(e.id)
    return out
