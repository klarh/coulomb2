"""+name: a record names a square (design C.SQ) as @handle names a person.

A text that says `+gardening` (or `[text](+gardening)`, showing its own text)
carries, in its record, which square its author's app meant:

    "squares": {"gardening": [room, site]}

the square's room and its owner's site (where it's read from, to look at it
without joining), so the text keeps pointing at that square whatever squares
are called later. A name is its letters and digits, lowercased: `+Book-Club`
and `+bookclub` are one name, and a square called "Book Club" answers to it.
It counts only when exactly one square the author's app knows answers to it
(those it's in, looks at, or its server lists: `known`). Every part does this
the same way, for posts, messages and captions alike.
"""

from __future__ import annotations

import re

from .ids import is_oid

FIELD = "squares"
REF_MAX = 10  # squares a record names
NAME_MAX = 64
# +name: a letter first (so +1 and +44 20… aren't names), not after a word character, "+", "@" or "/"
TEXT = r"[^\W\d_][\w-]{1," + str(NAME_MAX - 1) + "}"
REF_RE = re.compile(r"(?<![\w+@/])\+(" + TEXT + ")")


def key(text: str) -> str | None:
    """A square's name as written or as called, as kept: its letters and digits, lowercased."""
    k = "".join(ch for ch in (text or "").casefold() if ch.isalnum())[:NAME_MAX]
    return k if len(k) >= 2 and not k[0].isdigit() else None


def written(text: str) -> list[str]:
    """The names a text says (+name and [text](+name)), as kept, in order, each once."""
    return list(dict.fromkeys(k for k in map(key, REF_RE.findall(text or "")) if k))[:REF_MAX]


def of(rec: dict | None) -> dict[str, tuple[bytes, str]]:
    """A record's names: {name: (room, its owner's site)}, as well-formed."""
    got = (rec or {}).get(FIELD)
    out = {}
    for k, v in (got.items() if isinstance(got, dict) else ()):
        if isinstance(k, str) and key(k) == k and isinstance(v, list) and len(v) == 2 and is_oid(v[0]) \
                and isinstance(v[1], str) and v[1].startswith(("https://", "http://")) and len(v[1]) < 400:
            out[k] = (v[0], v[1])
    return out


def known(host) -> dict[bytes, tuple[str, str]]:
    """The squares an app knows of ({room: (name, its owner's site)}): its parts' rooms'
    (`known_squares`: chat's, where it's attached)."""
    out: dict[bytes, tuple[str, str]] = {}
    for p in getattr(host, "parts", ()):
        rooms = getattr(p, "rooms", None)
        if hasattr(rooms, "known_squares"):
            out.update(rooms.known_squares())
    return out


def resolve(text: str, squares, keep: dict | None = None) -> dict[str, tuple[bytes, str]]:
    """{name: (room, site)} for a text's names: what they meant before (`keep`: an edit keeps
    it), else the one square of `squares()` ({room: (name, site)}, called only if needed)
    that answers to it."""
    out, table = {}, None
    for k in written(text):
        if keep and k in keep:
            out[k] = keep[k]
            continue
        if table is None:
            table = {}
            for rid, (name, site) in squares().items():
                n = key(name)
                if n:
                    table.setdefault(n, []).append((rid, site))
        hits = table.get(k, [])
        if len(hits) == 1:
            out[k] = hits[0]
    return out


def attach(rec: dict, at: dict[str, tuple[bytes, str]]) -> dict:
    """`rec` with its names (`at`, of those its text says) kept; without, if none."""
    out = {k: v for k, v in rec.items() if k != FIELD}
    if at:
        out[FIELD] = {k: [rid, site] for k, (rid, site) in sorted(at.items())}
    return out


def shown(rec: dict | None) -> dict[str, list[str]]:
    """A record's names as a page takes them: {name: [room as text, site]}."""
    from .ids import object_text

    return {k: [object_text(r), site] for k, (r, site) in of(rec).items()}


def href(at_href, names: dict, link):
    """`at_href` (handle -> href, or None) also linking +names (text.render_text asks for "+name"):
    `link(room, site)` for the square a name meant (`names`: {name: [room, site]}), else None."""
    if not names:
        return at_href

    def get(h: str):
        if h.startswith("+"):
            hit = names.get(h[1:])
            return link(hit[0], hit[1]) if hit else None
        return at_href(h) if at_href is not None else None
    return get
