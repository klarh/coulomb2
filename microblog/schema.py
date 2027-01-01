"""Record types and the link relations they use.

All relationships are core `links` (rel, target), so the core `links` index
answers "replies to X", "likes of my posts", "posts tagged t", "mentions of
me", ... with verified range reads, and selective sync can subscribe to them.

    post     {"text", ?"links", ?"embeds", ?"hints"}  rels: reply, root, quote, mention, tag, syntax, media,
             and at most one of reply-url, quote-url, like-url, repost-url (a page elsewhere, by its
             canonical address); a reply or quote of one may carry ?"web_card" {"title", "site",
             "description", "author", "text"}: the page as the author's device read it when posting
             (design C.LK; "author" and "text" from its microformats, when it marks up a post)
    remote   {"links": [["reply", post], ["root", root]], "url", "source", "who", "text", "at", "via"}
             a reply from elsewhere that I chose to show on my site (design C.AP.3)
    article  {"title", "text", ?"links", ?"embeds", ?"hints"}  long text: the same rels (design C.H.3)
    repost   {"links": [["repost", post]]}
    (a post, an article or a reaction in a square, design C.SQ, has a `room` link to it too: the
    square's readers read what links to it, and its moderators' records apply to it)
    like     {"links": [["like", post]]}
    react    {"links": [["react", post]], "key": emoji}   one per account, post and emoji
    follow   {"links": [["follow", identity]], "locations": [url]}
    profile  {"name", ?"bio", ?"avatar": blob id}   one entity per identity, edited in place

`hints` and each embed's look keys (w, h, fit, focus, role) say how an item looks
(microblog.look, design C.H); `syntax` links name the markdown features its text
uses beyond the base subset (headings, images, footnotes, math), and a `media`
link ("image") marks an item with pictures, so a gallery lists them with one range.

Undo = delete the like/repost/follow entity (deletion is authenticated, so
counts drop everywhere the source is synced).
"""

from __future__ import annotations

import re

from coulomb import mentions as core_mentions
from coulomb import square_refs
from coulomb.codec import encode
from coulomb.follows import FOLLOW  # noqa: F401 (the microblog's views read follows; following is the core's)
from coulomb.ids import is_oid
from coulomb.profiles import PROFILE  # noqa: F401 (profiles are the core's)

NS = "coulomb.microblog"
POST = f"{NS}.post@1"
ARTICLE = f"{NS}.article@1"
WRITTEN = (POST, ARTICLE)  # (what a person writes: shown as cards, listed in the feed, replied to)
REPOST = f"{NS}.repost@1"
SITE = f"{NS}.site@1"  # (public: how my site is laid out, so readers' apps show it alike; one entity, edited)
PRESENTATION = "coulomb.presentation@1"  # how I show an item on my pages (design C.H.3): {"links": [["style", item]], ...}
LIKE = f"{NS}.like@1"
REACT = f"{NS}.react@1"
REMOTE = f"{NS}.remote@1"  # (someone elsewhere's reply, shown on my site because I chose to: C.AP.3)
WEB_RELS = {"reply": "reply-url", "quote": "quote-url", "like": "like-url",
            "repost": "repost-url"}  # (acting on a page elsewhere)
CARDED = ("reply", "quote")  # (the web relations whose post shows the page as a card)
CARD_FIELDS = {"title": 200, "site": 100, "description": 300, "author": 100,
               "text": 500}  # (a web_card's text, at most this long)
REMOTE_TEXT_MAX = 2000
REACTION_MAX = 16  # characters in a reaction key: any emoji (the longest is 10), or a word or two (a poll)

TEXT_MAX = 4000
ARTICLE_MAX = 40000
TITLE_MAX = 200
TAG_RE = re.compile(r"(?<![\w&#])#([\w][\w-]{0,63})", re.UNICODE)


def tags_in(text: str) -> list[str]:
    """Hashtags, lowercased and deduplicated (stored without '#')."""
    return sorted({t.lower() for t in TAG_RE.findall(text)})


def _links(links: list) -> list:
    return sorted({encode(x): x for x in links}.values(), key=encode)


def _written_links(text: str, embeds) -> list:
    from .text import syntax_in

    links = [["tag", t] for t in tags_in(text)] + [["syntax", f] for f in sorted(syntax_in(text))]
    if any(str(e.get("mime") or "").startswith("image/") for e in embeds or ()):
        links.append(["media", "image"])
    return links


def post(text: str, reply_to: bytes | None = None, root: bytes | None = None, quote: bytes | None = None,
         mentions: list[bytes] = (), embeds: list[dict] = (), at: dict[str, bytes] | None = None,
         hints: dict | None = None, web: tuple[str, str] | None = None, card: dict | None = None,
         room: bytes | None = None, squares: dict | None = None) -> dict:
    """`room`: the square it's put in (design C.SQ); `squares`: the squares its +names meant
    (`coulomb.square_refs`);
    `mentions`, `at`: the core's (`coulomb.mentions.attach`); `hints`: how it looks (look.py);
    `web`: (what, url): this post replies to, quotes, likes or reposts ("reply", "quote", "like",
    "repost") a page elsewhere, such as someone's blog post (rendered as u-in-reply-to,
    u-quotation-of, u-like-of or u-repost-of, and sent there as a webmention: design C.AP, C.LK),
    named by its canonical address; `card`: that page's title, site and description, for a reply
    or a quote (`check_card`)."""
    from .look import check_hints
    from .syndication import canonical_url

    if not isinstance(text, str) or len(text) > TEXT_MAX:
        raise ValueError(f"post text must be a string of at most {TEXT_MAX} characters")
    links = _written_links(text, embeds)
    if web is not None:
        what, url = web
        if what not in WEB_RELS or canonical_url(url) is None:
            raise ValueError("a reply, quote, like or repost of a page names it by its http(s) address")
        if reply_to is not None:
            raise ValueError("a post replies to one thing")
        if what == "quote" and quote is not None:
            raise ValueError("a post quotes one thing")
        links.append([WEB_RELS[what], canonical_url(url)])
    if reply_to is not None:
        links.append(["reply", reply_to])
        links.append(["root", root or reply_to])
    if quote is not None:
        links.append(["quote", quote])
    if room is not None:
        links.append(["room", _room(room)])
    rec = {"type": POST, "text": text}
    if links:
        rec["links"] = _links(links)
    if embeds:
        rec["embeds"] = list(embeds)
    if hints:
        rec["hints"] = check_hints(hints)
    card = check_card(card) if web is not None and web[0] in CARDED else None
    if card:
        rec["web_card"] = card
    return square_refs.attach(core_mentions.attach(rec, mentions, at), squares or {})


def check_card(card) -> dict | None:
    """A link card as kept: only `CARD_FIELDS`, each plain text on one line, cut to its length;
    None when nothing is left. Read the same way from others' records, so a card can't be longer."""
    if not isinstance(card, dict):
        return None
    out = {k: _short(card.get(k), most) for k, most in CARD_FIELDS.items()}
    return {k: v for k, v in out.items() if v} or None


def article(title: str, text: str, mentions: list[bytes] = (), embeds: list[dict] = (),
            at: dict[str, bytes] | None = None, hints: dict | None = None, room: bytes | None = None,
            squares: dict | None = None) -> dict:
    """Long text with a title; images in it are placed by `![alt](embed:N)` (N: an index
    into `embeds`), so deleting or erasing one works as for a post's."""
    from .look import check_hints

    if not isinstance(title, str) or not title.strip() or len(title) > TITLE_MAX or "\n" in title:
        raise ValueError(f"an article's title is one line of at most {TITLE_MAX} characters")
    if not isinstance(text, str) or len(text) > ARTICLE_MAX:
        raise ValueError(f"article text must be a string of at most {ARTICLE_MAX} characters")
    rec = {"type": ARTICLE, "title": title.strip(), "text": text}
    links = _written_links(title + "\n" + text, embeds) + ([["room", _room(room)]] if room is not None else [])
    if links:
        rec["links"] = _links(links)
    if embeds:
        rec["embeds"] = list(embeds)
    if hints:
        rec["hints"] = check_hints(hints)
    return square_refs.attach(core_mentions.attach(rec, mentions, at), squares or {})


def presentation(target, hints: dict | None = None, embeds_look: list | None = None) -> dict:
    """How I show `target` (mine or anyone's, or a page elsewhere by its address) on my own
    pages: its hints, and each image's look ({"fit", "focus", "role"}), over the author's
    (look.py's curator layer). {"hidden": true} leaves it out (C.AP.9)."""
    from .look import check_embed_look, check_hints
    from .syndication import web_url

    if not (isinstance(target, bytes) or web_url(target)):
        raise ValueError("a presentation is about an item or an address")

    rec = {"type": PRESENTATION, "links": [["style", target]]}
    if hints:
        rec["hints"] = check_hints(hints)
    if embeds_look:
        rec["embeds_look"] = [check_embed_look(x) for x in embeds_look[:16]]
    return rec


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


def react(target: bytes, key: str, room: bytes | None = None) -> dict:
    k = reaction_key(key)
    if k is None:
        raise ValueError(f"a reaction is an emoji, or a short text (one line, at most {REACTION_MAX} characters)")
    return {"type": REACT, "links": [["react", target]] + ([["room", _room(room)]] if room is not None else []),
            "key": k}


def _room(room) -> bytes:
    if not is_oid(room):
        raise ValueError("a square is named by its room's id")
    return room


def follow(identity: bytes, locations: list[str]) -> dict:
    from coulomb.follows import record

    return record(identity, locations)


def profile(name: str, bio: str | None = None, avatar: bytes | None = None) -> dict:
    from coulomb.profiles import record

    return record(name, bio, avatar)


def web_of(record: dict | None) -> dict | None:
    """{"rel": "reply" | "quote" | "like" | "repost", "url", ?"card"}: the page elsewhere a
    post acts on (and, for a reply or a quote, the card its author kept of it), or None."""
    from .syndication import web_url

    for what, rel in WEB_RELS.items():
        for t in link_targets(record, rel):
            if web_url(t):
                card = check_card((record or {}).get("web_card")) if what in CARDED else None
                return {"rel": what, "url": web_url(t), **({"card": card} if card else {})}
    return None


def _short(value, most: int) -> str:
    return " ".join(value.split())[:most] if isinstance(value, str) else ""


def remote(post_id: bytes, root: bytes | None, item: dict) -> dict:
    """A reply from elsewhere (a received webmention's item: `microblog.fediverse`) to show
    under my post `post_id` on my site. Only its plain text, its author's name and address,
    and where it is: never its markup or pictures (the site's CSP shows only its own)."""
    from .syndication import web_url

    url = web_url(item.get("url")) or web_url(item.get("source"))
    if url is None:
        raise ValueError("a reply from elsewhere needs its address")
    who = item.get("author") if isinstance(item.get("author"), dict) else {}
    text = item.get("text") if isinstance(item.get("text"), str) else ""
    rec = {"type": REMOTE, "links": _links([["reply", post_id], ["root", root or post_id]]), "url": url,
           "who": {"name": _short(who.get("name"), 100) or "someone", **({"url": web_url(who["url"])}
                                                                         if web_url(who.get("url")) else {})},
           "text": text.strip()[:REMOTE_TEXT_MAX]}
    if web_url(item.get("source")):
        rec["source"] = web_url(item["source"])
    if isinstance(item.get("at"), int) and item["at"] > 0:
        rec["at"] = item["at"]
    if isinstance(item.get("via"), str) and item["via"]:
        rec["via"] = _short(item["via"], 100)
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


FEED_SPAN = {"posts": 20, "days": 14}  # (what a site's feeds hold at least, unless its SITE record says)
FEED_MOST = 100  # (entries in a feed at most, whatever the days take in: a burst can't make it huge, nor
#   a device that holds only part of the site read much of it to draw its feeds)
FEED_SPAN_MOST = {"posts": FEED_MOST, "days": 365}  # (the most a site may ask of each)


def feed_span(value) -> dict:
    """A feed span as a SITE record keeps it, checked: {"posts", "days"}, each a whole number from
    1 to FEED_SPAN_MOST's (what's missing or wrong: FEED_SPAN's)."""
    v = value if isinstance(value, dict) else {}
    return {k: v[k] if isinstance(v.get(k), int) and not isinstance(v.get(k), bool)
            and 1 <= v[k] <= FEED_SPAN_MOST[k] else d for k, d in FEED_SPAN.items()}


def site_prefs(record) -> dict:
    """What a SITE record says, checked: {"articles_in_posts" (yes unless it says), "rank":
    {axis: thousandths} of rank.SITE_AXES, each in [-1000, 1000] (empty: no Top), "feed": what
    the site's feeds hold at least (`feed_span`)}."""
    from .rank import SITE_AXES

    rec = record if isinstance(record, dict) else {}
    v, r = rec.get("articles_in_posts"), rec.get("rank")
    weights = {}
    if isinstance(r, dict):
        weights = {a: m for a, m in r.items() if a in SITE_AXES and isinstance(m, int)
                   and not isinstance(m, bool) and -1000 <= m <= 1000 and m}
        if len(weights) != len(r):
            weights = {}  # (anything it doesn't understand: no Top, rather than a part of one)
    return {"articles_in_posts": v if isinstance(v, bool) else True, "rank": weights,
            "feed": feed_span(rec.get("feed"))}


def site_record(articles_in_posts: bool, rank: dict[str, int] | None = None, feed: dict | None = None) -> dict:
    """My site's public choices: whether my articles are among my posts (else only in Articles);
    `rank`: the weights of its Top pages, {axis: thousandths} (design C.RK; none: no Top); `feed`:
    what its feeds hold at least, {"posts", "days"} (as FEED_SPAN: left out)."""
    rec = {"type": SITE, "articles_in_posts": bool(articles_in_posts)}
    if rank:
        rec["rank"] = dict(rank)
    if feed and feed_span(feed) != FEED_SPAN:
        rec["feed"] = feed_span(feed)
    return rec
