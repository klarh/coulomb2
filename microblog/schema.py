"""Record types and the link relations they use.

All relationships are core `links` (rel, target), so the core `links` index
answers "replies to X", "likes of my posts", "posts tagged t", "mentions of
me", ... with verified range reads, and selective sync can subscribe to them.

    post     {"text", ?"links", ?"embeds"}  rels: reply, root, quote, mention, tag
    repost   {"links": [["repost", post]]}
    like     {"links": [["like", post]]}
    react    {"links": [["react", post]], "key": emoji}   one per account, post and emoji
    follow   {"links": [["follow", identity]], "locations": [url]}
    profile  {"name", ?"bio", ?"avatar": blob id}   one entity per identity, edited in place

Undo = delete the like/repost/follow entity (deletion is authenticated, so
counts drop everywhere the source is synced).
"""

from __future__ import annotations

import re

from coulomb import mentions as core_mentions
from coulomb.codec import encode
from coulomb.follows import FOLLOW  # noqa: F401 (the microblog's views read follows; following is the core's)
from coulomb.ids import is_oid

NS = "coulomb.microblog"
POST = f"{NS}.post@1"
REPOST = f"{NS}.repost@1"
LIKE = f"{NS}.like@1"
REACT = f"{NS}.react@1"
REACTION_MAX = 16  # characters in a reaction key: any emoji (the longest is 10), or a word or two (a poll)
PROFILE = "coulomb.profile@1"

TEXT_MAX = 4000
TAG_RE = re.compile(r"(?<![\w&#])#([\w][\w-]{0,63})", re.UNICODE)


def tags_in(text: str) -> list[str]:
    """Hashtags, lowercased and deduplicated (stored without '#')."""
    return sorted({t.lower() for t in TAG_RE.findall(text)})


def _links(links: list) -> list:
    return sorted({encode(x): x for x in links}.values(), key=encode)


def post(text: str, reply_to: bytes | None = None, root: bytes | None = None, quote: bytes | None = None,
         mentions: list[bytes] = (), embeds: list[dict] = (), at: dict[str, bytes] | None = None) -> dict:
    """`mentions`, `at`: the core's (`coulomb.mentions.attach`)."""
    if not isinstance(text, str) or len(text) > TEXT_MAX:
        raise ValueError(f"post text must be a string of at most {TEXT_MAX} characters")
    links = [["tag", t] for t in tags_in(text)]
    if reply_to is not None:
        links.append(["reply", reply_to])
        links.append(["root", root or reply_to])
    if quote is not None:
        links.append(["quote", quote])
    rec = {"type": POST, "text": text}
    if links:
        rec["links"] = _links(links)
    if embeds:
        rec["embeds"] = list(embeds)
    return core_mentions.attach(rec, mentions, at)


def repost(target: bytes) -> dict:
    return {"type": REPOST, "links": [["repost", target]]}


def like(target: bytes) -> dict:
    return {"type": LIKE, "links": [["like", target]]}


def reaction_key(key) -> str | None:
    """A reaction as stored and shown: one line of at most REACTION_MAX
    characters, spaces and line breaks collapsed; None if it isn't one. Emoji sequences
    keep their joiners and tag characters; other invisible and control
    characters (bidi overrides...) aren't allowed."""
    import unicodedata

    if not isinstance(key, str):
        return None
    key = " ".join(key.split())
    if not 0 < len(key) <= REACTION_MAX:
        return None
    for ch in key:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Co", "Cs", "Cn", "Zl", "Zp") or (cat == "Cf" and ch != "\u200d"
                                                            and not 0xE0020 <= ord(ch) <= 0xE007F):
            return None
    return key


def react(target: bytes, key: str) -> dict:
    k = reaction_key(key)
    if k is None:
        raise ValueError(f"a reaction is an emoji, or a short text (one line, at most {REACTION_MAX} characters)")
    return {"type": REACT, "links": [["react", target]], "key": k}


def follow(identity: bytes, locations: list[str]) -> dict:
    from coulomb.follows import record

    return record(identity, locations)


def profile(name: str, bio: str | None = None, avatar: bytes | None = None) -> dict:
    rec = {"type": PROFILE, "name": name}
    if bio:
        rec["bio"] = bio
    if avatar is not None:
        rec["avatar"] = avatar
    return rec


def link_targets(record: dict | None, rel: str) -> list:
    """Targets of `rel` links in a record (tolerant of foreign/malformed records)."""
    out = []
    for link in (record or {}).get("links") or []:
        if isinstance(link, list) and len(link) == 2 and link[0] == rel:
            out.append(link[1])
    return out


def first_oid(record: dict | None, rel: str) -> bytes | None:
    return next((t for t in link_targets(record, rel) if isinstance(t, bytes) and is_oid(t)), None)
