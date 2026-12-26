"""The gallery's own records (design C.H.6): picture posts, comments on them, reactions.

    photo    {"text": caption, "embeds": [image, ...], ?"hints", ?"handles"}   rels: tag, mention, ?room
    comment  {"text", "links": [["gallery.on", photo], ?["gallery.reply", comment]], ?"handles"}   rels: mention, ?room
    react    {"links": [["gallery.react", photo or comment]], "key": emoji}   one per account, item and key; ?room

A picture post in a square (design C.SQ) has a `room` link to it, as the microblog's posts in
one do, and its comments and reactions have it too: the square's readers read them, and its
team's records apply to them.

They are the gallery's alone: the microblog doesn't list, count or notify them, and the
gallery doesn't show the microblog's posts. Its relations have their own names
("gallery.on", "gallery.reply", "gallery.react"), so the microblog's indexes of replies
and reactions never meet them. An image is an embed as the microblog's ({"id", "mime",
"alt", "w", "h", ?"fit", ?"focus", ?"role"}), so a picture's look (microblog.look) works
the same; a photo's `hints` are read through the gallery's look schema (part.GALLERY).
"""

from __future__ import annotations

from coulomb import mentions as core_mentions
from microblog.schema import _links, reaction_key, tags_in

NS = "coulomb.gallery"
PHOTO = f"{NS}.photo@1"
COMMENT = f"{NS}.comment@1"
REACT = f"{NS}.react@1"
TYPES = (PHOTO, COMMENT, REACT)

ON, REPLY, REACTS = "gallery.on", "gallery.reply", "gallery.react"  # (link relations)
CAPTION_MAX = 2200
COMMENT_MAX = 2000
IMAGES_MAX = 10  # pictures in one photo post


def photo(caption: str, embeds: list[dict], hints: dict | None = None, mentions: list[bytes] = (),
          at: dict[str, bytes] | None = None, room: bytes | None = None) -> dict:
    """`mentions`, `at`: whom the caption's @handles name (`coulomb.mentions.attach`)."""
    from microblog.look import check_hints

    if not isinstance(caption, str) or len(caption) > CAPTION_MAX:
        raise ValueError(f"a caption is at most {CAPTION_MAX} characters")
    if not embeds or len(embeds) > IMAGES_MAX:
        raise ValueError(f"a picture post has 1 to {IMAGES_MAX} pictures")
    rec = {"type": PHOTO, "text": caption, "embeds": list(embeds)}
    links = [["tag", t] for t in tags_in(caption)] + ([["room", room]] if room is not None else [])
    if links:
        rec["links"] = _links(links)
    if hints:
        rec["hints"] = check_hints(hints)
    return core_mentions.attach(rec, mentions, at)


def comment(on: bytes, text: str, reply_to: bytes | None = None, mentions: list[bytes] = (),
            at: dict[str, bytes] | None = None, room: bytes | None = None) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > COMMENT_MAX:
        raise ValueError(f"a comment is 1 to {COMMENT_MAX} characters")
    links = [[ON, on]] + ([[REPLY, reply_to]] if reply_to is not None else []) + ([["room", room]] if room else [])
    return core_mentions.attach({"type": COMMENT, "text": text, "links": _links(links)}, mentions, at)


def react(target: bytes, key: str, room: bytes | None = None) -> dict:
    k = reaction_key(key)
    if k is None:
        raise ValueError("a reaction is an emoji, or a short text on one line")
    return {"type": REACT, "links": _links([[REACTS, target]] + ([["room", room]] if room else [])), "key": k}
