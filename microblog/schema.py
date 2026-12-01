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

from coulomb.codec import encode
from coulomb.ids import is_oid

NS = "coulomb.microblog"
POST = f"{NS}.post@1"
REPOST = f"{NS}.repost@1"
LIKE = f"{NS}.like@1"
REACT = f"{NS}.react@1"
REACTION_MAX = 32  # characters in a reaction key (an emoji, possibly with modifiers)
FOLLOW = "coulomb.follow@1"
PROFILE = "coulomb.profile@1"

TEXT_MAX = 4000
TAG_RE = re.compile(r"(?<![\w&#])#([\w][\w-]{0,63})", re.UNICODE)


def tags_in(text: str) -> list[str]:
    """Hashtags, lowercased and deduplicated (stored without '#')."""
    return sorted({t.lower() for t in TAG_RE.findall(text)})


def _links(links: list) -> list:
    return sorted({encode(x): x for x in links}.values(), key=encode)


def post(text: str, reply_to: bytes | None = None, root: bytes | None = None, quote: bytes | None = None,
         mentions: list[bytes] = (), embeds: list[dict] = ()) -> dict:
    if not isinstance(text, str) or len(text) > TEXT_MAX:
        raise ValueError(f"post text must be a string of at most {TEXT_MAX} characters")
    links = [["tag", t] for t in tags_in(text)]
    if reply_to is not None:
        links.append(["reply", reply_to])
        links.append(["root", root or reply_to])
    if quote is not None:
        links.append(["quote", quote])
    links += [["mention", m] for m in mentions]
    rec = {"type": POST, "text": text}
    if links:
        rec["links"] = _links(links)
    if embeds:
        rec["embeds"] = list(embeds)
    return rec


def repost(target: bytes) -> dict:
    return {"type": REPOST, "links": [["repost", target]]}


def like(target: bytes) -> dict:
    return {"type": LIKE, "links": [["like", target]]}


def react(target: bytes, key: str) -> dict:
    if not isinstance(key, str) or not 0 < len(key.strip()) <= REACTION_MAX:
        raise ValueError("a reaction is a short text (an emoji)")
    return {"type": REACT, "links": [["react", target]], "key": key.strip()}


def follow(identity: bytes, locations: list[str]) -> dict:
    return {"type": FOLLOW, "links": [["follow", identity]], "locations": list(locations)}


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
