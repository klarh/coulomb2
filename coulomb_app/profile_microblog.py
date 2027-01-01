"""The profile's microblog part (`microblog`): posting, the site's views,
labels, drafts, as the UI calls them (`@api`). Mixed into `profile.Profile`."""

from __future__ import annotations

import base64

from coulomb.ids import identity_text, object_text
from microblog import linkcard

from .api import HexBytes, IdentityId, ObjectId, api
from .models import Post
from .profile_common import (
    _cid,
    _subject,
    _subject_text,
    _unb64,
    _unhidden,
    normalize_location,
)


def _images(images) -> list[tuple]:
    return [(_unb64(i.get("data")), "", i.get("alt") or "", *([i["look"]] if i.get("look") else []))
            for i in images or ()]


class MicroblogAPI:
    @api(needs="post")
    def post(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
             images: list[dict] = (), circle: str | None = None, hints: dict | None = None,
             link: str | None = None, link_as: str = "quote", square: ObjectId | None = None,
             webmentions: bool | None = None) -> str:
        """Commit a post on this device (instant, offline-safe); `flush`
        publishes it. images: [{"data": base64, "alt", "look": {"fit", "focus",
        "role"}}] -- checked and stripped of metadata, stored in this identity's
        repo (published to its own destinations like everything else).
        hints: how it looks ({key: value}; `look_schema` lists the keys).
        link: a page elsewhere this post is about, by its address, which it
        quotes (`link_as` "quote": shared with my followers) or replies to ("reply"); its
        title, site and description are read once now and kept on the post (design C.LK); in a
        circle, sealed in the post with the rest. `square`: put in that square (design C.SQ),
        public like any post. `webmentions`: whether the pages it links to or acts on are told
        of it (None: as the settings say; `webmentions_default`, `webmention_pages`)."""
        web = card = None
        if link:
            if link_as not in ("quote", "reply"):
                raise ValueError("a link post quotes or replies to its page")
            if reply_to or (quote and link_as == "quote"):
                raise ValueError("a link post is about its page alone")
            card = linkcard.CARDS.card(link, self.app.me)
            web = (link_as, linkcard.CARDS.address(link, self.app.me))  # (where it leads: what's told of it)
        return object_text(self.app.post(text, reply_to,
                                         quote, _images(images),
                                         circle=_cid(circle) if circle else None, hints=hints or None,
                                         web=web, card=card, square=square,
                                         webmentions=None if webmentions is None else bool(webmentions)))

    @api(needs="post")
    def article(self, title: str, text: str, images: list[dict] = (), hints: dict | None = None,
                circle: str | None = None, square: ObjectId | None = None,
                webmentions: bool | None = None) -> str:
        """Write an article: a titled long text, collapsed in feeds and whole on its own page.
        `![alt](embed:N)` in the text places image N (from 0); images and `webmentions` as in `post`."""
        return object_text(self.app.article(title, text, _images(images), hints or None,
                                            circle=_cid(circle) if circle else None, square=square,
                                            webmentions=None if webmentions is None else bool(webmentions)))

    @api(read_only=True, needs="read")
    def webmentions_default(self, post: ObjectId | None = None) -> bool:
        """Whether a post tells the pages it links to (webmentions): as chosen when it was
        written; with no post, what a new one starts with (the setting)."""
        return self.app.webmentions_for(post)

    @api(read_only=True, needs="post")
    def webmention_pages(self, text: str = "", link: str | None = None) -> list[str]:
        """Of the pages a draft links to (and `link`, a link post's page), those that take
        webmentions, as far as can be told now (looked up, kept a day, limited per account)."""
        from microblog import syndication

        pages = list(dict.fromkeys(([link] if link else []) + syndication.links_in(text)))
        return syndication.ENDPOINTS.which(pages, not getattr(self.app.fetcher, "private_ok", False), self.app.me)

    @api(needs="post")
    def circle_hide(self, post: ObjectId, on: bool = True):
        """(A circle's admins and moderators.) Hide a post or a reply in its circle, for every
        member, or show it again (design C.SQ: as a square's team does)."""
        self.app.circle_posts.hide(post, bool(on))

    @api(read_only=True, needs="read-private")
    def about_link(self, url: str, everyone: bool = False, circle: str | None = None, n: int = 50,
                   ordered: bool = False) -> list[dict]:
        """Posts about a page elsewhere, newest first: by people I follow, everyone's
        (`everyone`, through the aggregator), or one circle's (`circle`: its members').
        `ordered`: in Home's order (Everyone's, for everyone's), as their feeds are (design C.RK)."""
        got = self.app.about_link(url, int(n), everyone=bool(everyone) and not circle,
                                  circle=_cid(circle) if circle else None)
        if ordered and not circle:
            got = self.app.ranked_cards(got, (self.everyone_order() if everyone else self.home_order())["weights"])
        return got

    @api(read_only=True, needs="read-private")
    def view(self, route: list) -> dict:
        v = self.app.view(list(route))
        return _unhidden(v, self.hidden) if self.hidden is not None else v

    @api(read_only=True, needs="read")
    def unseen(self) -> int:
        """Notifications that arrived since they were last looked at."""
        return self.app.unseen()

    @api(read_only=True, needs="read-private")
    def blob(self, oid: ObjectId, fetch: bool = False) -> str | None:
        """An image this device holds, base64 (ours, or a followed account's).
        `fetch`: if it isn't held, from its owner's site."""
        from coulomb.media import IMAGE_MAX

        data = self.app.blob(oid, fetch)
        if data is None or len(data) > IMAGE_MAX:  # someone else's oversized blob isn't shown
            return None
        return base64.b64encode(data).decode()

    @api(needs="post")
    def like(self, eid: ObjectId, on: bool = True):
        (self.app.like if on else self.app.unlike)(eid)

    @api(needs="post")
    def repost(self, eid: ObjectId, on: bool = True):
        (self.app.repost if on else self.app.unrepost)(eid)

    @api(needs="post")
    def delete(self, eid: ObjectId):
        self.app.delete(eid)

    @api(read_only=True, needs="read-private")
    def mentions(self, text: str, typing: bool = False) -> dict:
        """A draft's @handles, as a post of it would link them: {handle: identity}. `typing`: a
        draft being written (a preview): a handle at its very end isn't looked up on the network
        yet (half typed, it would name some other domain)."""
        return {h: identity_text(i) for h, i in self.app.resolve_mentions(text, typing=typing)[1].items()}

    @api(read_only=True, needs="read-private")
    def mention_options(self, prefix: str, among: str = "") -> list:
        """Who an @handle being typed may mean (a compose box's suggestions, in any part):
        [{"handle", "name", "identity", "insert"}]. `among`: the chat it's typed in
        ("identity:…", "group:…" or "room:…"), whose members come first."""
        chat = self.chat if among else None
        members = chat.members(among) if chat is not None else {}
        return [{**x, "identity": identity_text(x["identity"])}
                for x in self.app.mention_options(prefix, members)]

    @api(needs="post")
    def edit_post(self, eid: ObjectId, text: str | None = None, hints: dict | None = None,
                  images: list[dict] | None = None, title: str | None = None, webmentions: bool | None = None):
        """Change a post's text, hints, images' looks ([{"fit", "focus", "role"}], one per
        image), an article's title or whether it tells the pages it links to (`webmentions`);
        what's left out stays."""
        self.app.edit_post(eid, text, hints=hints, images=images, title=title,
                           webmentions=None if webmentions is None else bool(webmentions))

    @api(read_only=True, needs="read")
    def look_schema(self) -> dict:
        """The keys a post's look takes here, and their values (a composer's choices)."""
        from microblog.look import MICROBLOG

        return MICROBLOG.describe()

    @api(needs="post")
    def present(self, eid: ObjectId, hints: dict | None = None, images: list[dict] | None = None) -> str | None:
        """How a post (mine or anyone's) shows on my pages, over its author's look;
        nothing given: as its author wrote it."""
        got = self.app.present(eid, hints or None, images or None)
        return object_text(got) if got is not None else None

    @api(needs="settings")
    def set_look(self, defaults: dict | None = None, features_off: list[str] | None = None):
        """My site's look: hints for my posts that set none, and render features to leave
        off (headings, images, footnotes, math)."""
        self.app.set_look(defaults, features_off)
        return self.preferences()

    @api(read_only=True, needs="read")
    def site_rank(self) -> dict:
        """My site's Top weights ({axis: weight}; none: no Top section), design C.RK."""
        return self.app.site_rank()

    @api(needs="settings")
    def set_site_rank(self, weights: dict | None = None) -> dict:
        """My site's Top section: each month's and year's best by these weights (length, media,
        article, starts, emphasis, reactions, discussion, amplification; -1 to 1); none: no Top."""
        self.app.set_site_rank(weights)
        return self.app.site_rank()

    @api(read_only=True, needs="read")
    def home_order(self) -> dict:
        """How Home orders each page: {"preset", "weights": {axis: weight}} (design C.RK)."""
        return self.app.home_order()

    @api(needs="settings")
    def set_home_order(self, preset: str | None = None, weights: dict | None = None) -> dict:
        """Order Home by a preset (latest, best, close, long, quiet) or my own weights
        ({axis: -1 to 1}), on this device."""
        self.app.set_home_order(preset, weights)
        return self.app.home_order()

    @api(read_only=True, needs="read")
    def everyone_order(self) -> dict:
        """How Everyone (the server's feed) orders each page: {"preset", "weights"}."""
        return self.app.everyone_order()

    @api(needs="settings")
    def set_everyone_order(self, preset: str) -> dict:
        """Order Everyone by a preset (latest, best, close, long, quiet), as it applies to me."""
        self.app.set_everyone_order(preset)
        return self.app.everyone_order()

    @api(read_only=True, needs="read")
    def post_look(self) -> dict:
        """My posts' defaults (those that set none): {"microblog.collapse", "microblog.fit"}
        (None: as the projection guesses), and "features_off" (render features left off)."""
        lk = self.app.settings()["look"]
        d = lk["defaults"]
        return {"microblog.collapse": d.get("microblog.collapse"), "microblog.fit": d.get("microblog.fit"),
                "features_off": lk["features_off"], "articles_in_posts": self.app.articles_in_posts(),
                "feed": self.app.feed_span()}

    @api(needs="settings")
    def set_post_look(self, collapse: str | None = None, fit: str | None = None,
                      features_off: list[str] | None = None, articles_in_posts: bool | None = None,
                      feed_posts: int | None = None, feed_days: int | None = None) -> dict:
        """My posts' defaults: collapsed in feeds, and their pictures' fit (None or "": as
        guessed); `features_off`: render features to leave off (None: unchanged). The gallery's
        defaults are kept. `articles_in_posts`: my articles among my posts, or only in Articles
        (None: unchanged; public, so readers' apps show them alike). `feed_posts`, `feed_days`: my
        feeds hold at least my last so many posts and every post from so many days before my newest
        (MicroblogApp.set_feed_span; None: unchanged)."""
        from microblog.look import COLLAPSE, FITS

        if collapse and collapse not in COLLAPSE:
            raise ValueError(f"collapsed: one of {', '.join(COLLAPSE)}")
        if fit and fit not in FITS:
            raise ValueError(f"fit: one of {', '.join(FITS)}")
        d = {k: v for k, v in self.app.settings()["look"]["defaults"].items()
             if k not in ("microblog.collapse", "microblog.fit")}
        if collapse:
            d["microblog.collapse"] = collapse
        if fit:
            d["microblog.fit"] = fit
        self.app.set_look(d, features_off)
        if articles_in_posts is not None and articles_in_posts != self.app.articles_in_posts():
            self.app.set_articles_in_posts(articles_in_posts)
        if feed_posts is not None or feed_days is not None:
            now = self.app.feed_span()
            span = {"posts": now["posts"] if feed_posts is None else feed_posts,
                    "days": now["days"] if feed_days is None else feed_days}
            if span != now:
                self.app.set_feed_span(span["posts"], span["days"])
        return self.post_look()

    @api(read_only=True, needs="read")
    def presentation(self, eid: ObjectId) -> dict:
        """How I've said a post shows on my pages (its hints; {}: as its author wrote it)."""
        return self.app.presentation(eid)

    @api(read_only=True, needs="read")
    def reader_look(self) -> dict:
        """How I like to read, on this device: hints over everyone's (e.g. "microblog.collapse",
        "gallery.stack")."""
        return self.app.reader_look()

    @api(needs="settings")
    def set_reader_look(self, hints: dict | None = None):
        """How I like to read, on this device (over everyone's hints)."""
        self.app.set_reader_look(hints or None)

    @api(needs="post")
    def react(self, eid: ObjectId, key: str, on: bool = True):
        """React to a post with an emoji (public, like a like)."""
        self.app.react(eid, key, bool(on))

    @api(needs="settings")
    def set_syndication(self, websub: str = "", webmention: str = "",
                        mentions: bool = False, receive: str | None = None, feed: str | None = None,
                        token: str | None = None, display: str | None = None):
        """Open-web pieces (all off by default): a WebSub hub, a webmention
        receiver, and sending webmentions to linked pages. `receive`:
        where replies from other sites are read from ("own":
        the server's receiver, "webmention.io"; none: nothing is read or shown), with its jf2
        `feed` and read `token`; `display`: which my site shows ("choose": those I choose,
        "all": every one but those I hide)."""
        self.app.set_syndication(websub or None, webmention or None, bool(mentions),
                                 receive or None, feed or None, token or None, display or None)
        return self.preferences()

    @api(needs="read-private")
    def fediverse(self, n: int = 50, refresh: bool = True) -> list[dict]:
        """Replies, likes, reposts and mentions from other sites (webmentions), newest first: [{"id", "kind", "target", "source", "url", "author":
        {"name", "url"}, "text", "at", "shown"}]. `refresh`: read the receiver first."""
        if refresh:
            self.app.fediverse.refresh()
        return self.app.fediverse.recent(int(n))

    @api(needs="read-private")
    def fediverse_of(self, eid: ObjectId) -> list[dict] | None:
        """What one of my posts got from elsewhere, oldest first ("shown": the id of the record
        showing it on my site); None if the receiver can't be read now."""
        got = self.app.fediverse.for_post(eid)
        return None if got is None else [{**x, "shown": object_text(x["shown"]) if x["shown"] else None}
                                         for x in got]

    @api(needs="post")
    def show_fediverse(self, eid: ObjectId, item: str) -> str:
        """Show a reply from elsewhere under my post, on my site (deleted again if its sender
        deletes it)."""
        return object_text(self.app.fediverse.show(eid, item))

    @api(needs="post")
    def hide_fediverse(self, remote: ObjectId):
        """Stop showing a reply from elsewhere on my site."""
        self.app.fediverse.hide(remote)

    @api(needs="settings")
    def hide_reply(self, eid: ObjectId, on: bool = True, public: bool = True):
        """Hide someone's reply to one of my posts (it stays theirs): my site and my app leave it
        out (a presentation record of mine saying so, public like any), or (`public` false) my
        app only (kept in the box). `on=False` shows it again."""
        self.app.hide_reply(eid, bool(on), bool(public))

    @api(needs="settings")
    def hide_fediverse_item(self, item: str, eid: ObjectId | None = None, author: bool = False,
                            public: bool = True):
        """Hide a reply, like, repost or mention from elsewhere (`author`: everything from its
        author's address): out of the app, off my site and not shown there again (a public
        presentation record about its address), or (`public` false) out of my app only."""
        f = self.app.fediverse
        f.hide_item(f.find(item, eid), author=bool(author), public=bool(public))

    @api(needs="settings")
    def unhide_fediverse(self, key: str):
        """Show what I hid again (by the key `fediverse_hidden` lists)."""
        self.app.fediverse.unhide(key)

    @api(read_only=True, needs="read-private")
    def fediverse_hidden(self) -> list[dict]:
        """What I hid from elsewhere: [{"key": an address, "who": whether it's an author's,
        "public": whether my site leaves it out too}]."""
        return self.app.fediverse.hidden_list()

    @api(needs="post")
    def post_elsewhere(self, what: str, url: str, text: str = "", webmentions: bool | None = True) -> str:
        """Reply to ("reply"), like ("like") or repost ("repost") a post elsewhere, such as
        someone's blog post, by its address: a public post of mine that names it, sent there as
        a webmention (`webmentions`: False, not; None: as the settings say). It names the page
        where its link leads (`linkcard.Cards.address`: after redirects, or its own address)."""
        card = linkcard.CARDS.card(url, self.app.me)  # (read for a like or a repost too: where it leads)
        url = linkcard.CARDS.address(url, self.app.me)
        return object_text(self.app.post(text, web=(what, url), card=card if what in ("reply", "quote") else None,
                                         webmentions=None if webmentions is None else bool(webmentions)))

    @api(needs="post")
    def save_draft(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
                   draft: HexBytes | None = None, link: str | None = None, link_as: str = "quote",
                   circle: str | None = None) -> str:
        """Keep an unpublished post in the personal box (all your devices), with the page a
        link post is about (`link`, `link_as` as in `post`) and the circle it's for."""
        d = self.app.save_draft(text, reply_to,
                                quote, draft, link or None, link_as, _cid(circle) if circle else None)
        return d.hex()

    @api(read_only=True, needs="post")
    def link_card(self, url: str) -> dict | None:
        """The card a link post about `url` would carry ({"title", "site", "description"}, or
        None), read now as posting would read it (and kept: posting reads it again from there)."""
        return linkcard.CARDS.card(url, self.app.me)

    @api(read_only=True, needs="read-private")
    def drafts(self) -> list[dict]:
        return [{"id": d.hex(), "text": r.get("text", ""),
                 "reply_to": object_text(r["reply_to"]) if isinstance(r.get("reply_to"), bytes) else None,
                 "quote": object_text(r["quote"]) if isinstance(r.get("quote"), bytes) else None,
                 **({"link": r["link"], "link_as": r.get("link_as", "quote")} if isinstance(r.get("link"), str)
                    else {}),
                 **({"circle": r["circle"].hex()} if isinstance(r.get("circle"), bytes) else {})}
                for d, r in self.app.drafts()]

    @api(needs="post")
    def delete_draft(self, draft: HexBytes):
        self.app.delete_draft(draft)

    @api(needs="read-private")
    def labelers(self) -> list[dict]:
        """[{"identity", "name", "location", "actions"}]: whose labels I apply."""
        app = self.app
        return [{"identity": identity_text(i), "name": app.shown_name(i), "location": (v["locations"] or [""])[0],
                 "actions": v["actions"]} for i, v in app.labelers().items()]

    @api(needs="follow")
    def set_labeler(self, identity: IdentityId, location: str | None = None, actions: dict | None = None, on: bool = True):
        """Apply a labeler's labels (C.A.5): {value: hide|warn|blur|show} over the defaults."""
        self.app.set_labeler(identity, normalize_location(location) if location else None,
                             actions, bool(on))
        return self.labelers()

    @api(needs="post")
    def report(self, subject: str, reason: str, note: str | None = None) -> int:
        """Report a post (c1o…) or an account (c1i…) to my labelers, encrypted. Returns how many got it."""
        return len(self.app.report(_subject(subject), reason, note))

    @api(needs="post")
    def label(self, subject: str, value: str, on: bool = True, note: str | None = None) -> list[str]:
        """Label a post or an account (for whoever applies my labels), or
        withdraw it; returns my labels on it."""
        value = value.strip()
        if not 0 < len(value) <= 64:
            raise ValueError("a label is a word or two")
        self.app.label(_subject(subject), value, bool(on), note)
        return self.my_labels(subject)

    @api(needs="read-private")
    def my_labels(self, subject: str) -> list[str]:
        return self.app.my_labels(_subject(subject))

    @api(needs="settings")
    def set_labeling(self, on: bool):
        """Offer a Label action on others' posts and accounts."""
        self.app.set_labeling(bool(on))
        return self.preferences()

    @api(needs="read-private")
    def reports(self) -> list[dict]:
        """Reports sent to me: [{"from", "name", "at", "subject", "reason", "note"}], newest first."""
        from chat.history import of
        from coulomb.aggregate import REPORT

        out, h = [], of(self.repo)
        for conv, _ in h.conversations():
            if not isinstance(conv, bytes):
                continue
            for x in h.messages(conv):
                inner = x["inner"]
                if inner.get("type") == REPORT and x["from"] != self.app.me and isinstance(inner.get("subject"), bytes):
                    out.append({"from": identity_text(x["from"]), "name": self.app.shown_name(x["from"]), "at": x["at"],
                                "subject": _subject_text(inner["subject"]), "reason": str(inner.get("reason", "")),
                                "note": str(inner.get("note", ""))})
        return sorted(out, key=lambda r: r["at"], reverse=True)

    @api(needs="follow")
    def mute(self, identity: IdentityId, on: bool = True):
        """Hide an account from Home and notifications (private, in the box)."""
        self.app.mute(identity, bool(on))

    @api(read_only=True, needs="read-private")
    def timeline(self, n: int = 50) -> list[Post]:
        app = self.app
        out = []
        for e in app.timeline(n):
            rec = e.record or {}
            out.append(Post(object_text(e.id), app.shown_name(e.owner), e.created or 0,
                            str(rec.get("text", "↻ repost")), e.owner == app.me))
        return out
