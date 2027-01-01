"""One look for posts wherever they're shown as HTML: the published site
(views.py) and the web front end (coulomb_app.hosted) render the same
cards, reply trees and stylesheet. What differs is behind `Links`: where
links point, which images can be shown, and whether there are buttons (the
published site is read-only; the web front end can reply and react).

A card is App.card-shaped data (text ids): {"id", "owner", "state", "mine",
"kind", "name", "avatar", "created", "edited", "text", "tags", "embeds",
"reply_to", "reply_name", "quote", "target", "counts", "my_reactions", ...}.

Replies nest as a tree (reddit-style): each reply sits under the one it
answers, with a line down its branch and a [–] to fold it, TREE_DEPTH
levels deep; deeper branches continue on the reply's own page. A reply
that's the only one to what it answers isn't indented (a chain a → b → c
reads as a list): the line and the [–] come where replies fork. In a feed,
each post carries its newest replies the same way, FEED_DEPTH levels and
FEED_WIDTH a level (the rest on the post's page). Reactions
are any short emoji, counted per account (Slack-style chips); a like is
shown as a ❤️ reaction."""

from __future__ import annotations

from datetime import UTC, datetime

from .look import classes as look_classes
from .schema import CARDED
from .text import esc, first_paragraph, identicon, render_text

TREE_DEPTH = 8
FEED_DEPTH, FEED_WIDTH = 3, 3  # (a feed's reply trees: levels, and replies a level)
HEART = "❤️"
SQUARE = "▢"  # (a square's mark, beside a circle's 🔒: design C.SQ)
REACTIONS = ("👍", "❤️", "😂", "🎉", "😮", "😢", "🙏", "🔥", "👀", "🤔", "💯", "👎")


NOTE = {"reply": "replied", "quote": "quoted you", "mention": "mentioned you", "like": "liked",
        "repost": "reposted", "react": "reacted", "follow": "followed you"}  # (a notification: "<name> <this>")


WEB_NOTE = {"reply": ("replying to", ""), "like": ("❤️ liked", "u-like-of"),  # (a reply's is its card's)
            "repost": ("↻ reposted", "u-repost-of")}  # (a post acting on a page elsewhere: C.AP)


def link_card_html(web: dict, links: Links, c: dict | None = None) -> str:
    """The page a reply or a quote of a page elsewhere is about (design C.LK): its title, site
    and description as the author's device read them, else its address; its author and words
    when it marks up a post. It's an `h-cite`: the post's `u-quotation-of` or `u-in-reply-to`,
    so a reader shows what it answers (a reply context). Text only. `c`: the post's card (a
    circle's links to the posts about the page in its circle)."""
    url, card = web["url"], web.get("card") or {}
    host = short_url(url).split("/", 1)[0]
    prop = {"quote": "u-quotation-of", "reply": "u-in-reply-to"}.get(web.get("rel"))
    cite = prop is not None  # (else, in a list of posts about it: none, it's no post's)

    def mf(cls: str) -> str:
        return "" if not cite else f' class="{cls}"' if " " in cls else f" class={cls}"

    title, author = card_title(card), card.get("author")
    site = " · ".join(esc(x) for x in ((author,) if author and title else ()) + (card.get("site"), host) if x)
    title = (f'<b{mf("p-name")}>{esc(title)}</b>' if title
             else f'<b{mf("p-author h-card")}>{esc(author)}</b>' if author else f"<b>{esc(short_url(url))}</b>")
    desc = (f'<p{mf("e-content")}>{esc(card["text"])}</p>' if card.get("text")
            else f'<p{mf("p-summary")}>{esc(card["description"])}</p>' if card.get("description") else "")
    about = links.about(url, c)
    more = f'<div class=link-more>{a(about, "Other posts on this link")}</div>' if about else ""
    cls = f"link-card h-cite {prop}" if cite else "link-card"
    return (f'<div class="{cls}"><a{mf("u-url")} href="{esc(url)}" rel="nofollow noopener noreferrer">'
            f'{title}<span class=site>{site}</span></a>{desc}{more}</div>')


def card_title(card: dict) -> str:
    """A link card's title, unless it only repeats the start of the post's text (a note's)."""
    title, text = card.get("title") or "", card.get("text") or ""
    start = " ".join(title.split()).rstrip("…. ")
    return "" if text and start and " ".join(text.split()).startswith(start) else title


def short_url(url: str) -> str:
    """An address as a link's words: its host and path, cut short."""
    rest = url.split("://", 1)[-1].split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return rest if len(rest) <= 60 else rest[:57] + "…"


def remote_html(c: dict, links: Links) -> str:
    """A reply from elsewhere that the site's owner chose to show (design C.AP.3): its
    author's name and link, its plain text, and a link to where it is. No picture, no markup:
    the text is rendered like any post's, from escaped text."""
    r = c.get("remote") or {}
    who = a(r.get("author_url"), esc(c.get("name") or "someone"), "p-author h-card")
    at = r.get("at") or c.get("created")
    meta = [f"<b>{who}</b>", a(r.get("url"), links.when(at) or "original", "u-url"), "from elsewhere"]
    text = render_text(r.get("text") or "", None) if r.get("text") else ""
    body = f'<div class="text e-content">{text}</div>' if text else ""
    return (f'<article class="card remote h-cite" id="p-{esc(c["id"])}">'
            f'{identicon((r.get("author_url") or c.get("name") or "").encode())}'
            f'<div class=body><div class=meta>{" · ".join(meta)}</div>{body}</div></article>')


def when(ms: int | None) -> str:
    """UTC, the same wherever it's shown (a page can't know its reader's zone)."""
    if ms is None:
        return ""
    d = datetime.fromtimestamp(ms / 1000, UTC)
    return f'<time class=dt-published datetime="{d.isoformat()}" title="UTC">{d.strftime("%Y-%m-%d %H:%M")}</time>'


def a(href: str | None, inner: str, cls: str = "") -> str:
    """A link if href is known, else just the (already escaped) inner HTML
    (`cls`: its microformats classes, on a span without a link)."""
    c = f' class="{cls}"' if cls else ""
    if href:
        return f'<a{c} href="{esc(href)}">{inner}</a>'
    return f"<span{c}>{inner}</span>" if cls else inner


def plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class Links:
    """Where a card's links go and what it offers. The defaults are
    read-only and link nowhere; views.py and hosted.py fill them in."""

    def post(self, cid: str) -> str | None:
        return None

    def at_href(self, c: dict):
        """A function handle -> href (or None) for this card's @mentions, or None (not linked)."""
        return

    def square_ref(self, room: bytes, site: str) -> str | None:
        """Where a +name (coulomb.square_refs) links: the square it meant (None: not linked)."""
        return None

    def mention_href(self, c: dict):
        """Its text's @mentions and +names together (text.render_text asks for "+name" too)."""
        at, names = self.at_href(c), c.get("squares") or {}
        if at is None and not names:
            return None

        def href(h: str):
            if h.startswith("+"):
                hit = names.get(h[1:])
                return self.square_ref(hit[0], hit[1]) if hit else None
            return at(h) if at is not None else None
        return href

    def tag_href(self, c: dict):
        """A function tag -> href for this card's #tags, or None (not linked)."""
        return

    def image(self, c: dict, emb: dict) -> str | None:
        return None

    def avatar(self, c: dict) -> str:
        return ""

    def person(self, c: dict) -> str | None:
        """Where the card's author's name links to (None: not linked)."""
        return None

    def unchecked(self, c: dict) -> str:
        """Why the card's author is drawn as unchecked (C.P.7: recovered without their recovery
        key), for this reader; "": not."""
        return ""

    def unchecked_action(self, c: dict) -> str:
        """What the reader may do about it, on the card ("": nothing)."""
        return ""

    def circle(self, c: dict) -> str | None:
        """Where a circle post's circle links to (None: not linked)."""
        return None

    def square(self, c: dict) -> str | None:
        """Where a square's post links to its square (None: not linked; design C.SQ)."""
        return None

    def when(self, ms: int | None) -> str:
        return when(ms)

    def reaction(self, c: dict, key: str, n: int, mine: bool) -> str:
        return f'<span class=chip>{esc(key)} {n}</span>'

    def add_reaction(self, c: dict) -> str:
        return ""

    def note(self, c: dict) -> str:
        """Anything the viewer should know about this post (a server's decision on it)."""
        return ""

    def sent(self, c: dict) -> str:
        """How the webmentions for my post went, as a small mark with its words on hover (the
        app's: "" on a published page)."""
        return ""

    def about(self, url: str, c: dict | None = None) -> str | None:
        """Where other posts on a page elsewhere are listed (None: nowhere; a published site).
        `c`: the card that names the page (a circle's: its circle's posts on it)."""
        return None

    def actions(self, c: dict, tree: bool) -> str:
        n = c.get("counts") or {}
        k = 0 if tree else replies(c)  # (in a tree, they're right below)
        spans = [plural(k, "reply", "replies")] if k else []
        if n.get("repost"):
            spans.append(plural(n["repost"], "repost", "reposts"))
        return "<div class=acts>" + "".join(f"<span>{s}</span>" for s in spans) + "</div>" if spans else ""


def replies(c: dict) -> int:
    """Replies to show for a card: its whole thread (all levels), as the
    thread page counts them."""
    return c.get("thread", (c.get("counts") or {}).get("reply") or 0)


def _img(c: dict, emb: dict, look: dict, links: Links) -> str | None:
    src = links.image(c, emb)
    if not src:
        return None
    shown = {k: v for k, v in look.items() if (k, v) not in (("fit", "original"), ("focus", "c-c")) and k in ("fit", "focus")}
    if shown.get("fit", "original") == "original":
        shown.pop("focus", None)  # (an uncropped picture has no focus)
    cls = " ".join(["embed", "u-photo", *look_classes(shown, "l-")])
    size = f' width={int(look["w"])} height={int(look["h"])}' if look.get("w") and look.get("h") else ""
    return (f'<img class="{cls}" src="{esc(src)}" alt="{esc(emb.get("alt") or "")}" '
            f'title="{esc(emb.get("alt") or "")}"{size} loading=lazy>')


def collapsed(c: dict, full: bool) -> bool:
    """Whether a card shows only its start (an article in a feed, by its `microblog.collapse` look)."""
    how = ((c.get("look") or {}).get("post") or {}).get("microblog.collapse", "auto")
    return not full and (how == "always" or (how == "auto" and c.get("kind") == "article"))


def card_html(c: dict, links: Links, nested: bool = False, tree: bool = False, full: bool = False) -> str:
    """A post (or article, or repost) card. `nested`: inside a quote (no counts or
    buttons); `tree`: in a reply tree (its parent is the branch above); `full`: on the
    item's own page (never collapsed)."""
    if c.get("state") != "ok":
        what = "deleted" if c.get("state") == "deleted" else "not available here"
        href = links.post(c["id"]) if c.get("state") == "missing" else None
        return f'<article class="card gone">Post {what}{" · " + a(href, "view at source") if href else ""}</article>'
    if c.get("kind") == "repost":
        inner = card_html(c["target"], links, nested) if c.get("target") else ""
        return f'<div class=repost><div class=repost-note>↻ {esc(c["name"])} reposted</div>{inner}</div>'
    if c.get("kind") == "remote":
        return remote_html(c, links)
    mod = c.get("moderation")  # (an app's labels: never on a published page)
    why = esc(", ".join(dict.fromkeys(lb["value"] for lb in c.get("labels") or [] if lb["action"] == mod)))
    if mod == "hide":
        return f'<article class="card gone" id="p-{esc(c["id"])}">Hidden: {why}</article>'
    # (microformats2 classes: h-entry, its author, link, time, text and photos, so IndieWeb
    # tools read a page as posts: webmention receivers, feed readers, Brid.gy)
    warn = links.unchecked(c)
    meta = [f'<b{f" title=\"{esc(warn)}\"" if warn else ""}>{a(links.person(c), esc(c["name"]), "p-author h-card")}</b>',
            a(links.post(c["id"]), links.when(c.get("created")), "u-url")]
    if c.get("edited"):
        meta.append("edited")
    if c.get("mine") and (sent := links.sent(c)):
        meta.append(sent)
    if warn and (act := links.unchecked_action(c)):
        meta.append(act)
    if c.get("circle"):
        meta.append(a(links.circle(c), "🔒 " + esc(c["circle"]["name"])))
    if c.get("square"):
        meta.append(a(links.square(c), SQUARE + " " + esc(c["square"]["name"])))
    if (c.get("square") or c.get("circle") or {}).get("hidden"):  # (only its team is shown it)
        meta.append("<span class=muted>hidden by its team</span>")
    parts = [f'<div class=meta>{" · ".join(meta)}</div>', links.note(c)]
    if c.get("reply_to") and not tree:
        parts.append(f'<div class=meta>replying to '
                     f'{a(links.post(c["reply_to"]), esc(c.get("reply_name") or "a post"), "u-in-reply-to")}</div>')
    web = c.get("web") or {}
    if web.get("url") and web.get("rel") in WEB_NOTE:
        parts.append(f'<div class=meta>{WEB_NOTE[web["rel"]][0]} '
                     f'{a(web["url"], esc(short_url(web["url"])), WEB_NOTE[web["rel"]][1])}</div>')
    look = c.get("look") or {}
    embeds = c.get("embeds") or []
    elooks = look.get("embeds") or []
    elook = [{**{k: e[k] for k in ("w", "h") if k in e}, **(elooks[i] if i < len(elooks) else {})}
             for i, e in enumerate(embeds)]
    short = collapsed(c, full)
    if c.get("title"):
        title = esc(c["title"])
        parts.append(f'<h2 class="title p-name">{a(links.post(c["id"]), title) if short else title}</h2>')
    placed: set[int] = set()

    def image(n: int, alt: str) -> str | None:
        if not 0 <= n < len(embeds) or n in placed:
            return None
        got = _img(c, embeds[n], elook[n], links)
        placed.add(n)
        if got is None:
            return None
        said = alt or embeds[n].get("alt")  # (the text's words for it, else its own alt)
        cap = f"<figcaption>{esc(said)}</figcaption>" if said else ""
        return f"<figure class=inline>{got}{cap}</figure>"

    if c.get("text") and short:
        start = first_paragraph(c["text"])
        more = a(links.post(c["id"]), "Read more →") if links.post(c["id"]) else ""
        if start:
            parts.append(f'<div class="text p-summary">{render_text(start, links.tag_href(c), at_href=links.mention_href(c))}'
                         f'</div>')
        if more:
            parts.append(f"<div class=more>{more}</div>")
    elif c.get("text"):
        feats = set(c.get("features") or ()) & set(c.get("syntax") or ())
        body = render_text(c["text"], links.tag_href(c), at_href=links.mention_href(c), features=feats, image=image,
                           anchor=f'n{c["id"][-12:]}-')
        parts.append(f'<div class="text e-content">{body}</div>')
    imgs = []
    order = range(len(embeds))
    if short:  # (a collapsed card shows one picture: its cover, else its first)
        roles = [x.get("role") for x in elook]
        order = [roles.index("cover")] if "cover" in roles else [0] if embeds else []
    for i in order:
        emb = embeds[i]
        if i in placed:
            continue
        got = _img(c, emb, elook[i], links)
        if got:
            imgs.append(got)
        elif emb.get("alt"):
            imgs.append(f'<span class=noimg>[image: {esc(emb["alt"])}]</span>')
    if imgs:
        shown = f'<div class=imgs>{"".join(imgs)}</div>'
        parts.append(f"<details class=blur><summary>Media: {why}</summary>{shown}</details>" if mod == "blur"
                     else shown)
    if web.get("url") and web.get("rel") in CARDED:
        parts.append(link_card_html(web, links, c))
    if c.get("quote") and not nested:
        parts.append(f'<div class=quote>{card_html(c["quote"], links, nested=True)}</div>')
    if mod == "warn":
        parts[1:] = [f"<details class=warn><summary>Warning: {why}</summary>{''.join(parts[1:])}</details>"]
    if not nested:
        mine = set(c.get("my_reactions") or [])
        react = (c.get("counts") or {}).get("react") or {}
        chips = "".join(links.reaction(c, k, n, k in mine) for k, n in react.items())
        add, acts = links.add_reaction(c), links.actions(c, tree)
        if chips:
            parts.append(f"<div class=reactions>{chips}{add}</div>")
        elif add:  # (no reactions yet: the button goes with the others)
            acts = acts.replace("<div class=acts>", "<div class=acts>" + add, 1) if acts else f"<div class=acts>{add}</div>"
        parts.append(acts)
    post = look.get("post") or {}
    shown = {k: v for k, v in post.items() if (k, v) in (("weight", "glance"), ("weight", "article"), ("feature", True))}
    cls = " ".join(["card", *(["mine"] if c.get("mine") else []), *(["unchecked"] if warn else []),
                    *([c["kind"]] if c.get("kind") == "article" else []),
                    *look_classes(shown, "l-"), *(["short"] if short else []), "h-entry"])
    return (f'<article class="{cls}" id="p-{esc(c["id"])}">{links.avatar(c)}'
            f'<div class=body>{"".join(parts)}</div></article>')


FEED_NOTE = {"reply": "In reply to", "like": "Liked", "repost": "Reposted"}  # (a post about a page elsewhere)


def feed_html(c: dict, links: Links, nested: bool = False) -> str:
    """A post as a feed reader shows it (the site's feeds): what it replies to, its text with
    its pictures in place, the rest of its pictures, the page it's about and the post it quotes.
    Plain HTML (a reader drops styles and scripts), every link absolute (`links`: the feed's).
    An article's title is the entry's, not repeated here."""
    parts = []
    if c.get("reply_to"):
        parts.append(f'<p>In reply to {a(links.post(c["reply_to"]), esc(c.get("reply_name") or "a post"))}</p>')
    web = c.get("web") or {}
    if web.get("url") and web.get("rel") in FEED_NOTE:
        parts.append(f'<p>{FEED_NOTE[web["rel"]]} <a href="{esc(web["url"])}">{esc(short_url(web["url"]))}</a></p>')
    embeds = c.get("embeds") or []
    elooks = (c.get("look") or {}).get("embeds") or []
    elook = [{**{k: e[k] for k in ("w", "h") if k in e}, **(elooks[i] if i < len(elooks) else {})}
             for i, e in enumerate(embeds)]
    placed: set[int] = set()

    def picture(n: int, said: str = "") -> str | None:
        src = links.image(c, embeds[n]) if 0 <= n < len(embeds) and n not in placed else None
        if not src:
            return None
        placed.add(n)
        alt = embeds[n].get("alt") or ""
        size = f' width={int(elook[n]["w"])} height={int(elook[n]["h"])}' if elook[n].get("w") and elook[n].get("h") else ""
        return (f'<figure><img src="{esc(src)}" alt="{esc(alt)}"{size}>'
                + (f"<figcaption>{esc(said)}</figcaption>" if said else "") + "</figure>")

    if c.get("text"):
        feats = set(c.get("features") or ()) & set(c.get("syntax") or ())
        parts.append(render_text(c["text"], links.tag_href(c), at_href=links.mention_href(c), features=feats,
                                 image=picture, anchor=f'n{c["id"][-12:]}-'))
    for i in range(len(embeds)):
        got = None if i in placed else picture(i)
        if got:
            parts.append(got)
        elif i not in placed and embeds[i].get("alt"):
            parts.append(f'<p>[image: {esc(embeds[i]["alt"])}]</p>')
    card = web.get("card") or {}
    if web.get("url") and web.get("rel") in CARDED and (web["rel"] == "quote" or card.get("title")
                                                         or card.get("description") or card.get("text")):
        title = esc(card_title(card) or (card.get("author") if card.get("text") else "") or short_url(web["url"]))
        said = card.get("text") or card.get("description")
        desc = f'<br>{esc(said)}' if said else ""
        parts.append(f'<blockquote><p><a href="{esc(web["url"])}">{title}</a>{desc}</p></blockquote>')
    q = c.get("quote")
    if q and not nested:
        if q.get("state") == "ok":
            who = a(links.post(q["id"]), esc(q.get("name") or "a post"))
            parts.append(f"<blockquote><p>{who}:</p>{feed_html(q, links, nested=True)}</blockquote>")
        else:
            parts.append("<blockquote><p>(a post that's gone)</p></blockquote>")
    return "".join(parts)


def branch(card: str, children: str, c: dict, links: Links, more: bool = False, rest: int = 0) -> str:
    """One reply in a tree: its card, then its own replies nested under it;
    [–] folds the branch. `more`: it has replies deeper than the tree goes
    (they continue on its own page); `rest`: replies to it left out."""
    n = replies(c) if c.get("state") == "ok" else 0
    folded = esc(f'{c.get("name") or "deleted"} · {plural(n, "reply", "replies")}' if n
                 else c.get("name") or "deleted")
    cont = ""
    if more:
        href = links.post(c["id"])
        cont = f'<div class=more>{a(href, "Continue this thread →") if href else "More replies"}</div>'
    cont += rest_html(c, rest, links)
    kids = f"<div class=replies>{children}</div>" if children else ""
    return (f'<details class=branch open><summary title="Fold" data-folded="{folded}"></summary>'
            f'{card}{kids}{cont}</details>')


def rest_html(c: dict, rest: int, links: Links) -> str:
    href = links.post(c["id"]) if rest else None
    return f'<div class=more>{a(href, plural(rest, "more reply", "more replies") + " →")}</div>' if href else ""


def newest(ids: list, width: int | None) -> list:
    """The last `width` of ids oldest first (all of them: None)."""
    return ids[-width:] if width else ids


def threaded(cards: list[dict], tree_of) -> list[dict]:
    """A feed's cards as threads, [{"card", "replies", "rest"}]: each post
    with `tree_of(card)` (its reply tree and how many replies it leaves out).
    A reply under a post here isn't shown again on its own (in its tree, or
    behind its "more replies")."""
    out = []
    for c in cards:
        tree, rest = tree_of(c) if c.get("state") == "ok" and c.get("kind") != "repost" else ([], 0)
        out.append({"card": c, "replies": tree, "rest": rest})
    under = {i for t in out for i in _ids(t["replies"])}
    shown = under | {t["card"].get("id") for t in out if t["card"].get("kind") != "repost"}
    grew = True
    while grew:  # (a reply to one of those is under it too)
        grew = False
        for t in out:
            c = t["card"]
            if c.get("kind") != "repost" and c.get("reply_to") in shown and c.get("id") not in under:
                under.add(c.get("id"))
                shown.add(c.get("id"))
                grew = True
    return [t for t in out if t["card"].get("id") not in under]


def _ids(nodes: list):
    for n in nodes:
        yield n["card"].get("id")
        yield from _ids(n["replies"])


def thread_html(t: dict, links: Links, tree_links: Links, card: str | None = None) -> str:
    """A post in a feed with its replies under it (`card`: its card, if
    already drawn)."""
    card = card_html(t["card"], links) if card is None else card
    tree = tree_html(t["replies"], tree_links) + rest_html(t["card"], t.get("rest", 0), links)
    return (f'<div class=post-thread id="t-{esc(t["card"].get("id") or "")}">{card}'
            + (f"<div class=tree>{tree}</div>" if tree else "") + "</div>")


def tree_size(nodes: list) -> int:
    return sum(1 + tree_size(n["replies"]) for n in nodes)


def tree_html(nodes: list, links: Links) -> str:
    """A reply tree from App.view's "tree": [{"card", "replies", "more"}]."""
    return "".join(branch(card_html(n["card"], links, tree=True), tree_html(n["replies"], links), n["card"],
                          links, n.get("more", False), n.get("rest", 0)) for n in nodes)


# A site's sections, as its header's tabs (the same on every part's pages): (key, label, path)
SECTIONS = (("posts", "Posts", "index.html"), ("articles", "Articles", "articles.html"), ("top", "Top", "top.html"),
            ("pictures", "Pictures", "gallery/index.html"), ("squares", "Squares", "squares.html"),
            ("tags", "Tags", "tags.html"))


def site_header(rel: str, name: str, avatar: str, bio: str | None, shown, here: str) -> str:
    """A site page's header (every part's): who it is, then a tab for each section `shown`
    (`here` marked as the current one), and the Atom feed. site.js adds the search box."""
    tabs = "".join(f'<a href="{rel}{path}"{" aria-current=page" if key == here else ""}>{label}</a>'
                   for key, label, path in SECTIONS if key in shown)
    note = f'<p class="bio p-note">{esc(bio)}</p>' if bio else ""
    return (f'<header class="site h-card"><div class=who>{avatar}<div><h1>'
            f'<a class="p-name u-url" href="{rel}index.html">{esc(name)}</a></h1></div></div>{note}'
            f'<nav class=site aria-label=Sections>{tabs}<a class=feed href="{rel}feed.xml">Atom</a></nav></header>')



def my_avatar_css(path: str | None, me: bytes) -> str:
    """How every page draws the site's own picture (`<span class="avatar me">`): the picture of
    the moment, from style.css (a new one changes this file only), or its identicon."""
    from urllib.parse import quote

    if path:
        src = f'url("{path}")'
    else:
        svg = identicon(me, 56).replace("<svg class=avatar ", "<svg ", 1)
        src = f'url("data:image/svg+xml,{quote(svg, safe="")}")'
    return f"span.avatar.me{{background-image:{src}}}"

CSS = """\
:root{--fg:#1d2329;--muted:#66717c;--line:#e3e7eb;--bg:#fff;--accent:#2a6fdb;--card:#f7f9fa;
--chip:#eef2f6;--chip-mine:#dce8fb;--err:#b42318;--ok:#256c37}
@media (prefers-color-scheme:dark){:root{--fg:#e6e9ec;--muted:#98a2ad;--line:#2b3238;--bg:#14181c;
--accent:#6aa5ff;--card:#1b2026;--chip:#222a31;--chip-mine:#1f3557;--err:#ff8a80;--ok:#7bd88f}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main,header.site{max-width:40rem;margin:0 auto;padding:0 1rem}a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}header.site{padding-top:1.5rem;padding-bottom:.5rem;border-bottom:1px solid var(--line)}
.who{display:flex;gap:.75rem;align-items:center}.who h1{font-size:1.3rem;margin:0}.bio{color:var(--muted);margin:.4rem 0}
.who .bio{margin:0;font-size:.9rem}
nav.site{display:flex;gap:1rem;font-size:.9rem;margin-top:.5rem;flex-wrap:wrap;align-items:center}
header.site nav.site{gap:.25rem;font-size:.95rem;margin-top:.7rem}
header.site nav.site a{padding:.3rem .75rem;border-radius:1rem;color:var(--muted)}
header.site nav.site a:hover{background:var(--chip);color:var(--fg);text-decoration:none}
header.site nav.site a[aria-current=page]{background:var(--chip-mine);color:var(--fg);font-weight:600}
header.site nav.site a.feed{font-size:.8rem}
nav.site .end{margin-left:auto}nav.site input[type=search]{margin-left:auto;font:inherit;padding:.2rem .5rem;
border:1px solid var(--line);border-radius:1rem;background:transparent;color:inherit;width:10rem}
form.top-order .look-fields{display:flex;flex-wrap:wrap;gap:.4rem 1rem;margin:.5rem 0}
form.top-order label{font-size:.9rem;color:var(--muted)}form.top-order :is(input,button){font:inherit;color:inherit;
background:transparent;border:1px solid var(--line);border-radius:.4rem;padding:.15rem .4rem}
form.top-order input{width:4.5rem}form.top-order button{margin-right:.5rem;cursor:pointer}
span.avatar.me{display:inline-block;background:center/cover no-repeat var(--line)}
.av40{width:40px;height:40px}.av56{width:56px;height:56px}.av32{width:32px;height:32px}
mark{background:color-mix(in srgb,var(--accent) 25%,transparent);color:inherit}.avatar{border-radius:50%;flex:none;object-fit:cover}
article.card{display:flex;gap:.7rem;padding:.9rem 0;border-bottom:1px solid var(--line)}
article.card .body{min-width:0;flex:1}.meta{color:var(--muted);font-size:.85rem}.meta b{color:var(--fg)}
.text p{margin:.3rem 0;overflow-wrap:anywhere}
.text blockquote,.msg blockquote{margin:.3rem 0;padding-left:.6rem;border-left:3px solid var(--line);color:var(--muted)}
.text pre,.msg pre{margin:.3rem 0;padding:.4rem .5rem;background:var(--card);border-radius:.3rem;overflow-x:auto;font-size:.85rem}
.text pre code,.msg pre code{background:none;padding:0;word-break:normal}
.text ul,.text ol,.msg ul,.msg ol{margin:.3rem 0;padding-left:1.3rem}
.msg p{margin:0 0 .2rem;overflow-wrap:anywhere}.msg p:last-of-type{margin-bottom:0}
.acts{color:var(--muted);font-size:.85rem;display:flex;flex-wrap:wrap;gap:.2rem 1rem;align-items:center;margin-top:.2rem}
.link-card{border:1px solid var(--line);border-radius:.6rem;padding:.45rem .7rem;margin:.4rem 0;background:var(--card)}
.link-card>a{display:block;text-decoration:none;color:inherit}.link-card>a b{display:block}
.link-card .site{display:block;color:var(--muted);font-size:.85em}.link-card p{margin:.3rem 0 0;font-size:.92em}
.link-card .link-more{margin-top:.3rem;font-size:.85em}
.quote{border:1px solid var(--line);border-radius:.6rem;padding:.2rem .7rem;margin:.4rem 0;background:var(--card)}
.quote article.card{border:0;padding:.4rem 0}.repost-note{color:var(--muted);font-size:.85rem;padding-top:.6rem}
.repost article.card{padding-top:.3rem}
.ancestors{border-left:2px solid var(--line);padding-left:.6rem}.focus{font-size:1.1rem}
.replies-head,.page h2{font-size:1rem;color:var(--muted);margin:1rem 0 0}.gone{color:var(--muted);font-style:italic}
nav.pager{display:flex;justify-content:space-between;padding:1rem 0}
.imgs{display:flex;flex-wrap:wrap;gap:.4rem;margin:.4rem 0}img.embed{max-width:100%;max-height:28rem;width:auto;height:auto;align-self:flex-start;object-fit:contain;border-radius:.5rem}
.noimg{color:var(--muted);font-size:.85rem}
ul.tags{columns:2;padding-left:1.2rem}code{background:var(--card);padding:0 .2rem;border-radius:.2rem}
.reactions{display:flex;flex-wrap:wrap;gap:.3rem;margin:.35rem 0 .1rem;align-items:center}
.chip{display:inline-flex;align-items:center;gap:.25rem;background:var(--chip);border:1px solid transparent;
border-radius:1rem;padding:0 .55rem;font-size:.85rem;line-height:1.6rem;color:var(--fg)}
.chip.mine{background:var(--chip-mine);border-color:var(--accent)}
.tree{margin-top:.2rem}
details.warn>summary,details.blur>summary{color:var(--muted);cursor:pointer;font-size:.9rem;margin:.3rem 0}
details.branch{position:relative;padding-left:1.3rem}
details.branch>summary{list-style:none;position:absolute;left:0;top:.95rem;cursor:pointer;color:var(--muted);
font:.75rem/1 ui-monospace,monospace}
details.branch>summary::-webkit-details-marker{display:none}details.branch>summary::before{content:"[–]"}
details.branch:not([open])>summary{position:static;padding:.5rem 0;margin-left:-1.3rem;border-bottom:1px solid var(--line)}
details.branch:not([open])>summary::before{content:"[+] "}
details.branch:not([open])>summary::after{content:attr(data-folded);font:.85rem system-ui,sans-serif}
details.branch .replies{margin-left:.35rem;border-left:2px solid var(--line)}
details.branch .replies>details.branch{padding-left:1.3rem;margin-left:-.1rem}
details.branch article.card{padding:.6rem 0}.more{font-size:.85rem;padding:.2rem 0 .6rem}
details.branch:only-child>summary{display:none}.replies:has(>details.branch:only-child){margin-left:0;border-left:0}
details.branch .replies>details.branch:only-child{padding-left:0;margin-left:0}
.card.unchecked>.avatar,.card.unchecked .p-author,.profile.unchecked .avatar,.profile.unchecked h2{outline:2px solid var(--err);outline-offset:2px;border-radius:.3rem}
.unchecked-note{border:2px solid var(--err);border-radius:.5rem;padding:.4rem .8rem;margin:.6rem 0}
[data-passkey]{display:none}.passkeys [data-passkey]{display:inline-block}
[hidden]{display:none!important}
.post-thread{border-bottom:1px solid var(--line)}.post-thread>article.card,.post-thread>.repost>article.card{border-bottom:none}
.post-thread>.tree{margin:-.5rem 0 .6rem 1.05rem;border-left:2px solid var(--line)}.post-thread>.tree>.more{padding-left:1.3rem}
img.l-fit-square,img.l-fit-4x5,img.l-fit-16x9{object-fit:cover;width:100%;height:auto;max-height:none}
img.l-fit-square{aspect-ratio:1}img.l-fit-4x5{aspect-ratio:4/5;max-width:24rem}img.l-fit-16x9{aspect-ratio:16/9}
.l-focus-l-t{object-position:left top}.l-focus-c-t{object-position:center top}.l-focus-r-t{object-position:right top}.l-focus-l-c{object-position:left center}.l-focus-c-c{object-position:center center}.l-focus-r-c{object-position:right center}.l-focus-l-b{object-position:left bottom}.l-focus-c-b{object-position:center bottom}.l-focus-r-b{object-position:right bottom}
article.card.l-feature{border-left:3px solid var(--accent);padding-left:.6rem}article.card.l-weight-glance .text{font-size:1.05rem}
h2.title{font-size:1.25rem;margin:.3rem 0}.text h2,.text h3,.text h4,.text h5{margin:.8rem 0 .3rem;line-height:1.25}
.text h2{font-size:1.2rem}.text h3{font-size:1.1rem}.text h4,.text h5{font-size:1rem}
figure.inline{margin:.6rem 0}figure.inline img{display:block}figcaption{color:var(--muted);font-size:.85rem}
math[display=block]{margin:.5rem 0;overflow-x:auto}ol.notes{font-size:.85rem;color:var(--muted);border-top:1px solid var(--line);padding-top:.3rem}
sup.fn{font-size:.75rem}article.card.short .text{color:var(--fg)}
a.mention.odd{text-decoration:underline wavy var(--err)}.text .handle{color:var(--muted);font-size:.9em}
"""

# What the web front end adds: forms and buttons.
APP_CSS = """\
.wm-st{display:inline-block;color:var(--muted);font-size:.85em}.wm-st.failed{color:var(--err)}
.wm-st>summary{list-style:none;cursor:pointer;padding:0 .2rem}.wm-st>summary::-webkit-details-marker{display:none}
.meta:has(>.wm-st){position:relative}
.wm-say{position:absolute;left:0;top:100%;z-index:5;width:max-content;max-width:min(20rem,100%);white-space:pre-line;
background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:.4rem;padding:.3rem .5rem;font-size:.85rem}
label{display:block;margin:.5rem 0}label.check{display:flex;gap:.5rem;align-items:center}
label.check input{width:auto;display:inline;margin:0}
input,textarea{display:block;width:100%;font:inherit;padding:.4rem .5rem;margin-top:.15rem;color:var(--fg);
border:1px solid var(--line);border-radius:.4rem;background:var(--bg)}
.profile{padding:.75rem 0 1rem;border-bottom:1px solid var(--line)}.profile h2{margin:0}
.profile-acts{display:flex;gap:1rem;align-items:center;margin-top:.75rem}.profile-acts form{margin:0}
.whereabouts{display:grid;grid-template-columns:auto 1fr;gap:.2rem .8rem;margin:.6rem 0 0;font-size:.85rem}
.whereabouts dt{color:var(--muted)}.whereabouts dd{margin:0;min-width:0;overflow-wrap:anywhere}
.whereabouts ul{list-style:none;margin:0;padding:0}
input[readonly]{border-color:transparent;background:none;padding-left:0;color:var(--muted)}
input[type=file]{border:none;padding:.25rem 0;background:none}
button{font:inherit;padding:.35rem .9rem;border-radius:.4rem;border:1px solid var(--accent);background:var(--accent);
color:#fff;cursor:pointer}
button.quiet{background:none;color:var(--accent);border-color:transparent;padding:0 .2rem;font-size:inherit}
button.quiet:hover{text-decoration:underline}
button.chip{cursor:pointer;font:inherit;font-size:.85rem}button.chip:hover{border-color:var(--accent)}
form.inline{display:inline}
.compose{margin:.6rem 0}.compose button{margin-top:.4rem}
.compose-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:.5rem;margin-top:.4rem}
.compose-bar button{margin:0;min-height:2.5rem}
.add-pics{position:relative;display:inline-flex;align-items:center;gap:.4rem;margin:0;min-height:2.5rem;
min-width:2.5rem;justify-content:center;padding:0 .8rem;border:1px solid var(--line);border-radius:1.25rem;
color:var(--accent);cursor:pointer;user-select:none}
.add-pics:hover,.add-pics:focus-within{border-color:var(--accent)}
.add-pics .icon{width:1.2rem;height:1.2rem}
label.add-pics input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer;margin:0;padding:0}
label.add-pics.full{display:none}.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
label.add-link:has(input:checked){background:var(--chip-mine);border-color:var(--accent)}
.link-fields{display:none;flex-wrap:wrap;gap:.4rem .8rem;align-items:center;margin-top:.4rem}
.compose:has(label.add-link input:checked) .link-fields{display:flex}
.link-fields input[type=url]{flex:1 1 16rem;margin:0}.link-as{display:inline-flex;gap:.8rem}
.compose-bar label.wm{margin:0;font-size:.9em;min-width:0}.compose-bar label.wm[hidden]{display:none}.wm-to{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.link-as label{display:inline-flex;align-items:center;gap:.25rem;margin:0}
.pic-list{display:flex;flex-direction:column;gap:.4rem;margin-top:.4rem}.pic-list:empty{display:none}
.pic{display:flex;align-items:center;gap:.5rem;margin:0}
.pic img{width:4rem;height:4rem;object-fit:cover;border-radius:.4rem;border:1px solid var(--line);flex:none}
.pic>div{flex:1;min-width:0;display:flex;flex-direction:column;gap:.15rem}.pic input{margin:0}
.pic-info{color:var(--muted);font-size:.8rem}
.pic-size{display:flex;flex-wrap:wrap;gap:.3rem}
.pic-size button{margin:0;min-height:2.25rem;padding:0 .8rem;border-radius:1.15rem;background:none;
border-color:var(--line);color:var(--fg);font-size:.9rem}
.pic-size button[aria-pressed=true]{background:var(--accent);border-color:var(--accent);color:#fff}
form.sizing .pic,form.sizing .compose-bar button:not([type]){opacity:.5}
.pic button.pic-x{flex:none;width:2.5rem;height:2.5rem;margin:0;padding:0;border-radius:50%;font-size:1.3rem;
line-height:1;background:none;border-color:var(--line);color:var(--muted)}
.pic button.pic-x:hover{color:var(--err);border-color:var(--err)}
form.dropping{outline:2px dashed var(--accent);outline-offset:4px;border-radius:.4rem}
.chat-compose .pic-list{flex-basis:100%;margin:0 0 .2rem}.chat-compose .pic img{width:3rem;height:3rem}
.chat-compose label.add-pics{border:none;padding:0 .3rem;align-self:flex-end}
.chat-compose label.add-pics .icon{width:1.4rem;height:1.4rem}
details>summary{cursor:pointer;color:var(--accent)}
.acts details.reply-box>summary{list-style:none}
.acts details.reply-box>summary::-webkit-details-marker{display:none}
.acts details.reply-box[open]{flex-basis:100%;order:9}
details.add-react{display:inline-block;position:relative}
details.add-react>summary{list-style:none;padding:0 .5rem;line-height:1.6rem;border-radius:1rem;font-size:.85rem;
border:1px dashed var(--line);color:var(--muted)}
details.add-react>summary::-webkit-details-marker{display:none}
details.more{display:inline-block;position:relative}
details.more>summary{list-style:none;display:inline-flex;align-items:center;justify-content:center;
min-width:2.25rem;min-height:2rem;border-radius:1rem;color:var(--muted);vertical-align:middle}
details.more>summary .icon{width:1.15rem;height:1.15rem}
details.more>summary::-webkit-details-marker{display:none}
details.more>summary:hover,details.more[open]>summary{color:var(--fg);background:var(--card)}
.more-menu{position:absolute;right:0;top:100%;z-index:5;display:flex;flex-direction:column;min-width:11rem;
padding:.3rem;background:var(--bg);border:1px solid var(--line);border-radius:.5rem;box-shadow:0 4px 16px #0003}
details.more.left>.more-menu{right:auto;left:0}
.more-menu form{margin:0;display:block}
.more-menu button,.more-menu a{display:block;width:100%;box-sizing:border-box;text-align:left;margin:0;
padding:.45rem .6rem;border:0;border-radius:.3rem;background:none;color:var(--fg);font:inherit;font-size:.95rem;
white-space:nowrap}
.more-menu button:hover,.more-menu a:hover{background:var(--card);text-decoration:none}
.more-menu button.danger{color:var(--err);background:none}
details.add-react[open]>.palette{position:absolute;z-index:2;left:0;top:1.9rem;background:var(--bg);
border:1px solid var(--line);border-radius:.6rem;padding:.4rem;box-shadow:0 4px 16px #0003;width:15.5rem}
.palette form{display:flex;flex-wrap:wrap;gap:.15rem}.palette button.quiet{font-size:1.25rem;padding:.1rem .25rem}
.palette form.custom{margin-top:.35rem;flex-wrap:nowrap;gap:.3rem}.palette form.custom input{margin:0;padding:.2rem .4rem}
.palette form.custom button{padding:.2rem .6rem}
.bar{display:flex;gap:.6rem;align-items:center;margin:.3rem 0}
.muted{color:var(--muted)}.err{color:var(--err)}.ok{color:var(--ok)}
.flash{padding:.4rem .7rem;border-radius:.4rem;background:var(--card);margin:.6rem 0}
.dot{color:var(--err)}
table{width:100%;border-collapse:collapse}td{padding:.4rem .25rem;border-bottom:1px solid var(--line);vertical-align:top}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(15rem,1fr));gap:1.5rem}
.thread{display:flex;flex-direction:column;gap:.4rem}
.msg{background:var(--card);border-radius:.7rem;padding:.4rem .7rem;max-width:80%;align-self:flex-start;
overflow-wrap:anywhere}
.msg.mine{background:var(--chip-mine);align-self:flex-end}.msg.notice{background:none;color:var(--muted);align-self:center}
.msg .meta{font-size:.75rem}
.qr{display:block;margin:.8rem auto;image-rendering:pixelated;max-width:100%;background:#fff;padding:.5rem}
.request{background:var(--card);border-radius:.5rem;padding:.6rem .8rem;margin:.6rem 0}
.check-words{font:1.25rem/1.4 ui-monospace,monospace;letter-spacing:2px}.emoji{font-size:1.75rem}
code{word-break:break-all;font-size:.85rem}
"""

# The full emoji picker (/app/emoji/<post>).
PICKER_CSS = """\
.palette .more-emoji{display:block;margin-top:.35rem;font-size:.85rem}
.palette form.custom{flex-wrap:wrap}.palette form.custom input{flex:1;min-width:0}
.candidates{display:flex;flex-wrap:wrap;gap:.05rem;flex-basis:100%}.candidates:empty{display:none}
.candidates button.quiet{font-size:1.25rem;line-height:1;padding:.2rem .2rem;border-radius:.3rem}
.candidates button.quiet:hover,.candidates button.quiet:focus{background:var(--chip);text-decoration:none}
form.bar-form{display:flex;flex-wrap:wrap;gap:.4rem;margin:.6rem 0}form.bar-form input{flex:1;margin:0}
.candidates.big{display:grid;grid-template-columns:repeat(auto-fill,minmax(2.6rem,1fr));gap:.1rem}
.candidates.big:empty{display:none}.candidates.big button.quiet{font-size:1.6rem;padding:.3rem 0}
form.search{display:flex;gap:.4rem;margin:.6rem 0}form.search input{margin:0}
nav.tabs{display:flex;flex-wrap:wrap;gap:.1rem;align-items:center;border-bottom:1px solid var(--line);margin:.4rem 0}
nav.tabs a{font-size:1.35rem;padding:.15rem .35rem;border-bottom:2px solid transparent;text-decoration:none}
nav.tabs a.on{border-bottom-color:var(--accent)}nav.tabs .tones{margin-left:auto;display:flex}
nav.tabs .tones a{font-size:1.1rem;padding:.15rem .2rem}
main h3{font-size:.9rem;color:var(--muted);margin:.8rem 0 .3rem;font-weight:600}
form.emoji-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(2.6rem,1fr));gap:.1rem}
form.emoji-grid button.quiet{font-size:1.6rem;line-height:1;padding:.3rem 0;border-radius:.4rem}
form.emoji-grid button.quiet:hover{background:var(--chip);text-decoration:none}
form.inline-form{display:flex;gap:.4rem}form.inline-form input{margin:0;max-width:16rem}
"""
