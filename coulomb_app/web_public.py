"""Public pages (`coulomb-serve --public-pages`, `[web] public`): what anyone may read here
without signing in -- Everyone, articles, people's pages, posts and their replies, the
gallery's picture posts, and the rooms this server lists -- read-only, a page at a time.

Everything comes from the server's directory (coulomb_app.directory: a reader of every site
here, which holds only what's public anyway), never from an account: no one's mutes, follows
or circles. What this server doesn't carry (coulomb.moderation) isn't shown. Pages are the
signed-in ones' look, without anything to press; signing in is a link away.

    /app/everyone[?before=]                 everyone's posts, newest first
    /app/articles[?before=]                 everyone's articles
    /app/people/<id>, /@name[/articles, /tags, /tags/<tag>][?before=]
    /app/post/<id>                          a post, what it replies to and its replies
    /app/gallery[?before=], /gallery/p/<id>, /gallery/people/<id>, /gallery/tags, /gallery/tag/<tag>
    /app/rooms, /app/rooms/<id>[?before=]   listed rooms (web_chat's, read by the directory)
"""

from __future__ import annotations

import urllib.parse

from coulomb.ids import identity_text, object_text, parse_identity, parse_object
from coulomb.serve import server_info
from microblog import render

from .directory import Directory
from .profile_common import _unhidden
from .webpage import (
    _avatar,
    _e,
    copyable,
    nav_link,
    person_tabs,
    search_tool,
    stamp,
    view_head,
)

PAGE = 50  # posts on a page
PHOTOS = 30  # picture posts on a page
MEDIA_HEADERS = {"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"}
NOT_FOUND = (404, {"Content-Type": "text/plain"}, b"not found")


def _before(query: dict) -> bytes | None:
    try:
        return bytes.fromhex(query.get("before", "")) or None
    except ValueError:
        return None


class Public:
    def __init__(self, web):
        self.web = web
        gallery = web.has("gallery")
        held = web._directory()
        if held is not None:  # (the one Everyone already reads)
            self.dir, self.own = held, False
            self.dir.with_gallery = self.dir.with_gallery or gallery
        else:
            folder = "_public" if web.worker is None else f"_public-{web.worker}"
            self.dir, self.own = Directory(web.base / folder, web.host, web.fetcher, gallery), True
        self._me: bytes | None = None
        seq = server_info(web.roles, web.public)["roles"].get("sequencer") if web.has("chat") else None
        if seq:  # (the rooms this server lists: the directory joins them)
            self.dir.room_service = (web.net, {"kind": "sequencer", "url": seq, "key": web.host.key.public})

    def background(self, wait: bool = False):
        if not self.own:
            return  # (the social part reads it)
        if wait:
            self.dir.sync()
        else:
            self.dir.sync_soon()

    def stop(self):
        if self.own:
            self.dir.close()

    @property
    def me(self) -> bytes:
        """The directory's own identity: the viewer of its cards (no one's: nothing is "mine")."""
        if self._me is None:
            self._me = self.dir.run(lambda app: app.me)
        return self._me

    def _media_headers(self) -> dict:
        from .hosted import NOINDEX

        return {**MEDIA_HEADERS, **({"X-Robots-Tag": NOINDEX} if self.web.noindex else {})}

    def hidden(self, oid: bytes) -> bool:
        mod = self.web.host.mod
        return mod is not None and mod.withheld_object(oid) is not None

    def _not_carried(self, iid: bytes) -> bool:
        mod = self.web.host.mod
        return mod is not None and mod.not_carried(iid) is not None

    # --- the frame --------------------------------------------------------------------------

    def nav(self) -> list[str]:
        out = []
        if self.web.has("social"):
            out += [nav_link("/app/everyone", "Everyone", "everyone"), nav_link("/app/articles", "Articles", "article")]
        if self.web.has("gallery"):
            out.append(nav_link("/app/gallery", "Gallery", "image"))
        if self.web.has("chat") and self._rooms_here():
            out.append(nav_link("/app/rooms", "Rooms", "chat"))
        return out + [nav_link("/app/people", "People", "people")]

    def page(self, route: str, query: dict):
        """A visitor's page (None: not one of the public pages; they're asked to sign in). Someone's
        own pages, posts and pictures, when they ask not to be indexed, say so to search engines."""
        out = self._page(route, query)
        if out is not None and self._unindexed(route):
            from .hosted import NOINDEX

            out = (out[0], {**out[1], "X-Robots-Tag": NOINDEX}, out[2])
        return out

    def _unindexed(self, route: str) -> bool:
        """Whether this page is someone's who asks not to be indexed (their profile: coulomb.profiles)."""
        from coulomb.ids import owner_of

        parts = route.split("/")
        if parts[0] == "gallery":
            parts = parts[1:]
        if len(parts) < 2 or not self.dir.unlisted:
            return False
        kind, arg = parts[0], urllib.parse.unquote(parts[1])
        if kind == "people":
            return self._who(arg)[0] in self.dir.unlisted
        if kind in ("post", "p", "media"):
            try:
                return owner_of(parse_object(arg)) in self.dir.unlisted
            except ValueError:
                return False
        return False

    def _listed(self, eid: bytes) -> bool:
        from coulomb.ids import owner_of

        return owner_of(eid) not in self.dir.unlisted

    def _page(self, route: str, query: dict):
        parts = route.split("/", 1)
        arg = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
        page = self.web._page
        if route == "media" or parts[0] == "media":
            return self._media(arg)
        if route == "people":
            return page(None, "People", self._people(query))
        if self.web.has("social"):
            if route == "everyone":
                return page(None, "Everyone", self._everyone(query))
            if route == "articles":
                return page(None, "Articles", self._articles(query))
            if parts[0] == "people" and arg:
                return page(None, "People", self._person(parts[1], query))
            if parts[0] == "post" and arg:
                return page(None, "Post", self._thread(arg))
        if parts[0] == "gallery" and self.web.has("gallery"):
            return self._gallery(arg, query)
        if parts[0] == "rooms" and self.web.has("chat") and self._rooms_here():
            return self._room(arg, query) if arg else page(None, "Rooms", self._rooms())
        return None

    # --- posts ------------------------------------------------------------------------------

    def _social(self):
        return self.web._part("social")

    def _cards(self, cards: list[dict], here: str) -> str:
        from .web_social import VisitorLinks

        cards = _unhidden({"cards": cards}, self.hidden)["cards"]
        links = VisitorLinks(self._social(), here)
        return "".join(render.card_html(c, links) for c in cards)

    def _feed(self, v: dict, here: str) -> str:
        from .web_social import VisitorLinks

        v = _unhidden(v, self.hidden)
        social = self._social()
        links, tree = VisitorLinks(social, here), VisitorLinks(social, here, thread=True)
        threads = v.get("threads") or [{"card": c, "replies": [], "rest": 0} for c in v.get("cards") or []]
        return "".join(render.thread_html(t, links, tree, render.card_html(t["card"], links)) for t in threads)

    def _people(self, query: dict) -> str:
        """Who's here, as cards: those in the public index (their profiles' "index") and carried."""
        from .hosted import PEOPLE_PAGE, people_box, people_list
        from .webpage import person_card

        q, after = query.get("q", "")[:100], query.get("after", "")[:200]
        got, more = self.dir.people(q, after, PEOPLE_PAGE, listed=True)
        cards = [person_card(identity_text(x["iid"]), self.web.person_href(x["name"], identity_text(x["iid"])),
                             x["called"], x["name"], x["bio"], x["avatar"])
                 for x in got if not self._not_carried(x["iid"])]
        return "<h2>People</h2>" + people_box(q) + people_list(cards, q, after, more)

    def _skip_quiet(self, eid: bytes) -> bool:
        """Not shown to anyone not signed in: withheld, its owner not carried here, or not in the
        public index."""
        from coulomb.ids import owner_of

        return self._skip_unlisted(eid) or self._not_carried(owner_of(eid))

    def _searches(self):
        """This visitor's address's searches (Web._visitor_rate)."""
        from .hosted import current_peer

        return self.web._visitor_rate(current_peer.get(), "searches")

    @staticmethod
    def _posts_head(on: str, q: str = "") -> str:
        """The posts' views a visitor has, and search (as a member's: web_social)."""
        return view_head([("everyone", "Everyone", "/app/everyone", 0), ("articles", "Articles", "/app/articles", 0)],
                         on, search_tool("/app/everyone", q, "Search posts"))

    def _everyone(self, query: dict) -> str:
        from coulomb.search import SearchError

        from .web_social import _pager

        q = query.get("q", "")[:200]
        box = self._posts_head("everyone", q)
        if q.strip():
            try:
                created, rid = (int(x) for x in query.get("before", "").split("-"))
                at = [created, rid]
            except ValueError:
                at = None
            here = f"/app/everyone?q={urllib.parse.quote(q)}"
            try:
                eids, older = self.dir.search(q, "post", PAGE, at, self._skip_quiet, self._searches())
            except SearchError as e:
                return box + f"<p class=err>{_e(str(e))}</p>"
            pager = (f"<nav class=pager><span></span><span><a href='{_e(here)}&before={older[0]}-{older[1]}'>"
                     "older →</a></span></nav>" if older else "")
            return box + ((self._cards(self.dir.cards(eids, self.me), here) + pager)
                          or "<p class=muted>Nothing found.</p>")
        before = _before(query)
        got, older = self.dir.everyone(self.me, set(self.dir.unlisted), PAGE, before)
        here = "/app/everyone" + (f"?before={before.hex()}" if before else "")
        pager = _pager("/app/everyone", bool(before), older.hex() if older else None)
        return ("" if before else self.web.text.html("visitors") + box) + (self._feed({"threads": got}, here) or (
            "<p class=muted>No older posts.</p>" if before else "<p class=muted>Nothing here yet.</p>")) + pager

    def _articles(self, query: dict) -> str:
        from .web_social import _pager

        before = _before(query)
        me = self.me
        def go(app):
            got, nxt = app.articles_page(PAGE, before)
            cards = [app.card(e, viewer=me) for e in got if self._listed(e)]
            return {"threads": app.threads(cards, me, set())}, nxt
        v, older = self.dir.run(go)
        older = older.hex() if older else None
        here = "/app/articles" + (f"?before={before.hex()}" if before else "")
        return ("" if before else self._posts_head("articles")) + (self._feed(v, here) or (
            "<p class=muted>No older articles.</p>" if before else "<p class=muted>No articles yet.</p>")) \
            + _pager("/app/articles", bool(before), older)

    def _who(self, ident: str) -> tuple[bytes | None, str, str | None]:
        """(identity, its text, its page's address if by name) for /app/people/<ident> or /@name."""
        from coulomb.handles import key

        if ident.startswith("@"):
            h = key(urllib.parse.unquote(ident[1:]))
            iid = self.web.person(h) if h else None
            return iid, identity_text(iid) if iid else "", "/@" + urllib.parse.quote(h, safe="@:") if iid else None
        try:
            iid = parse_identity(urllib.parse.unquote(ident))
        except ValueError:
            return None, "", None
        return iid, identity_text(iid), None

    def _head(self, iid: bytes, ident: str, prof: dict, tabs: str) -> str:
        from .web_social import _whereabout

        site = next((self.web.host.site_url(s["name"]) for s in self.web.host.sites() if s["iid"] == iid), None)
        where = _whereabout(site, (self.web.public, self.web.host.sites_url)) if site else ""
        return (f"<section class=profile><div class=who>{_avatar(prof, ident, 56)}<div><h2>{_e(prof['name'])}</h2>"
                + (f"<p class=bio>{_e(prof['bio'])}</p>" if prof.get("bio") else "") + "</div></div>"
                + f"<dl class=whereabouts><dt>ID</dt><dd>{copyable(ident)}</dd>"
                + (f"<dt>Publishes to</dt><dd><ul class=plain>{where}</ul></dd>" if where else "") + "</dl>"
                + f"</section>{tabs}")

    def _person(self, arg: str, query: dict) -> str:
        """Someone here: their posts, articles, tags, a tag's posts (as web_social's, read-only)."""
        from .web_social import _pager

        ident, _, rest = arg.partition("/")
        view, _, tag = rest.partition("/")
        tag = urllib.parse.unquote(tag)
        iid, ident, base = self._who(ident)
        if iid is None:
            return "<p class=err>No one by that name.</p>"
        if view not in ("", "tags", "articles") or (view == "articles" and tag):
            return "<p class=err>No such page.</p>"
        if self._not_carried(iid):
            return "<p class=muted>Not available on this server.</p>"
        if not self.dir.holds(iid):
            return "<p class=muted>Not someone on this server.</p>"
        base = base or "/app/people/" + urllib.parse.quote(ident)
        here = base + (f"/tags/{urllib.parse.quote(tag, safe='')}" if tag else f"/{view}" if view else "")
        before, me, older = _before(query), self.me, None
        if view == "tags" and not tag:
            prof, tags = self.dir.run(lambda app: (app.profile_of(iid), app.tags_of(iid)))
            items = "".join(f"<li><a href='{base}/tags/{urllib.parse.quote(t, safe='')}'>#{_e(t)}</a> ({n})</li>"
                            for t, n in tags.items())
            body = f"<ul class=tags>{items}</ul>" if items else "<p class=muted>No tags.</p>"
        else:
            def go(app):
                eids, nxt = app.page_by(iid, PAGE, before, tag or None, articles=view == "articles")
                return app.profile_of(iid), app.threads([app.card(e, viewer=me) for e in eids], me, set()), nxt
            prof, threads, older = self.dir.run(go)
            body = self._feed({"threads": threads}, here + (f"?before={before.hex()}" if before else "")) or \
                f"<p class=muted>No {'articles' if view == 'articles' else 'posts'} here.</p>"
            if tag:
                body = f"<h2>#{_e(tag)}</h2>" + body
        body += _pager(here, bool(before), older.hex() if older else None)
        arts = view == "articles" or self.dir.run(lambda app: bool(app.page_by(iid, 1, articles=True)[0]))
        tabs = person_tabs(ident, view or "posts", True, self.web.has("gallery"), arts, base)
        return self._head(iid, ident, prof, tabs) + body

    def _thread(self, eid: str) -> str:
        from .web_social import VisitorLinks

        v = _unhidden(self.dir.thread(eid, self.me, set()), self.hidden)
        if (v.get("focus") or {}).get("state") != "ok":
            return "<p class=muted>This post isn't here (it may be gone, or not from this server).</p>"
        here = "/app/post/" + urllib.parse.quote(eid)
        social = self._social()
        links, flat = VisitorLinks(social, here, thread=True), VisitorLinks(social, here)
        anc = "".join(render.card_html(c, flat) for c in v["ancestors"])
        n = render.tree_size(v["tree"])
        tree = render.tree_html(v["tree"], links)
        return ((f"<div class=ancestors>{anc}</div>" if anc else "")
                + f"<div class=focus>{render.card_html(v['focus'], links, full=True)}</div>"
                + (f"<section class=replies-section><h2 class=replies-head>{render.plural(n, 'reply', 'replies')}"
                   f"</h2><div class=tree>{tree}</div></section>" if tree else ""))

    def _media(self, oid: str):
        from coulomb.media import sniff

        try:
            parsed = parse_object(oid)
        except ValueError:
            return NOT_FOUND
        if self.hidden(parsed):
            return 451, {"Content-Type": "text/plain"}, b"not available on this server"
        raw = self.dir.blob(oid)
        if raw is None:
            return NOT_FOUND
        return 200, {"Content-Type": sniff(raw) or "application/octet-stream", **self._media_headers()}, raw

    # --- the gallery ------------------------------------------------------------------------

    def _photos(self, fn):
        """fn(the directory's gallery) on its thread, the view's ids as text (profile_gallery's)."""
        from .profile_gallery import _texts

        def go(app):
            return _texts(fn(self.dir.gallery))
        return self.dir.run(go)

    def _skip(self, eid: bytes) -> bool:
        return self.hidden(eid)

    def _skip_unlisted(self, eid: bytes) -> bool:
        return self.hidden(eid) or not self._listed(eid)

    def _gallery(self, arg: str, query: dict):
        from .profile_gallery import parse_cursor
        from .web_gallery import HOME, _cursor

        page, part = self.web._page, self.web._part("gallery")
        sub, _, rest = arg.partition("/")
        try:
            before = parse_cursor(_cursor(query))
        except ValueError:
            before = None
        q = query.get("q", "")[:200]
        tabs = view_head([("everyone", "Everyone", HOME, 0), ("tags", "Tags", HOME + "/tags", 0)],
                         "everyone" if sub == "" else "tags" if sub in ("tags", "tag") else "",
                         search_tool(HOME, q, "Search pictures"))
        if sub == "media" and rest:
            return self._media(rest)
        if sub == "" and not rest:
            from coulomb.search import SearchError

            from .web_gallery import _q

            if q.strip():
                try:
                    v = self.dir.photos_found(q, before if isinstance(before, list) else None, PHOTOS,
                                              self._skip_quiet, self._searches())
                    body = part._grid(v, f"{HOME}?q={_q(q)}", "Nothing found.")
                except SearchError as e:
                    body = f"<p class=err>{_e(str(e))}</p>"
                return page(None, "Gallery", tabs + body)
            v = self._photos(lambda g: g.feed(before, PHOTOS, None, self._skip_unlisted, held=True))
            return page(None, "Gallery", ("" if before else tabs) + part._grid(v, HOME, "No pictures here yet."))
        if sub == "tags" and not rest:
            items = "".join(f"<li><a href='{HOME}/tag/{urllib.parse.quote(t['tag'], safe='')}'>#{_e(t['tag'])}</a> "
                            f"({t['n']})</li>" for t in self._photos(lambda g: g.tags()))
            return page(None, "Tags", tabs + (f"<ul class=tags>{items}</ul>" if items else "<p class=muted>No tags yet.</p>"))
        if sub == "tag" and rest:
            tag = rest[:100]
            v = self._photos(lambda g: g.tagged(tag, before, PHOTOS, self._skip_unlisted))
            here = f"{HOME}/tag/{urllib.parse.quote(tag, safe='')}"
            return page(None, "Tag", tabs + f"<h2>#{_e(tag)}</h2>" + part._grid(v, here, "No pictures with this tag."))
        if sub == "people" and rest:
            return page(None, "Gallery", self._gallery_person(rest, before, part))
        if sub == "p" and rest:
            return page(None, "Picture", tabs + self._photo(rest))
        return None

    def _gallery_person(self, ident: str, before, part) -> str:
        from .web_gallery import person_href

        iid, ident, _ = self._who(ident)
        if iid is None:
            return "<p class=err>No one by that name.</p>"
        if self._not_carried(iid) or not self.dir.holds(iid):
            return "<p class=muted>Not available on this server.</p>"
        v = self._photos(lambda g: g.feed(before, PHOTOS, iid, self._skip))
        grid = part._grid(v, person_href(ident), "No picture posts here.", who=False)
        prof, arts = self.dir.run(lambda app: (app.profile_of(iid), bool(app.page_by(iid, 1, articles=True)[0])))
        social = self.web.has("social")
        return self._head(iid, ident, prof, person_tabs(ident, "pictures", social, True, social and arts)) + grid

    def _photo(self, eid: str) -> str:
        from .web_gallery import HOME, _img, _text_html, _why, person_href

        try:
            oid = parse_object(eid)
        except ValueError:
            oid = None
        v = self._photos(lambda g: g.photo(oid, self._skip)) if oid is not None and not self.hidden(oid) else None
        if v is None or v.get("circle"):
            return "<p class=muted>This picture post isn't here (it may be gone, or not from this server).</p>"
        mod = v.get("moderation")
        if mod == "hide":
            return f"<article class='card gone'>Hidden: {_e(_why(v))}</article>"

        def chips(rs):
            return "".join(f"<span class=chip>{_e(r['key'])} {r['n']}</span>" for r in rs)

        def comment(c: dict) -> str:
            if c.get("moderation") == "hide":
                return ""
            subs = "".join(comment(r) for r in c["replies"])
            return (f"<div class=g-comment><span class=who><a href='{_e(person_href(c['owner']))}'>{_e(c['name'])}</a>"
                    f"</span> <span class=muted>{stamp(c['created'])}{' · edited' if c.get('edited') else ''}</span>"
                    f"{_text_html(c['text'], c.get('at'))}"
                    + (f"<div class=reactions>{chips(c['reactions'])}</div>" if c["reactions"] else "")
                    + (f"<div class=g-replies>{subs}</div>" if subs else "") + "</div>")

        figs = "".join(f"<figure>{_img(im, lazy=i > 0)}</figure>" for i, im in enumerate(v["images"]))
        if mod == "blur":
            figs = f"<details class=blur><summary>Media: {_e(_why(v))}</summary>{figs}</details>"
        cap = f"<div class=caption>{_text_html(v['caption'], v.get('at'))}</div>" if v["caption"].strip() else ""
        body = figs + cap
        if mod == "warn":
            body = f"<details class=warn><summary>{_e(_why(v))}</summary>{body}</details>"
        who = (f"<a href='{_e(person_href(v['owner']))}'>{_e(v['name'])}</a> <span class=muted>{stamp(v['created'])}"
               f"</span>" + (" · edited" if v.get("edited") else ""))
        thread = "".join(comment(c) for c in v["thread"])
        newer, older = self._photos(lambda g: g.around(oid, self._skip))
        step = ""
        if newer or older:  # (the same person's pictures either side: ← → as on their site)
            step = ("<nav class=step aria-label=Pictures><span>"
                    + (f"<a rel=prev href='{HOME}/p/{object_text(newer)}'>← newer</a>" if newer else "")
                    + "</span><span>"
                    + (f"<a rel=next href='{HOME}/p/{object_text(older)}'>older →</a>" if older else "")
                    + "</span></nav>")
        return (step + f"<article class=g-photo><p>{who}</p>{body}"
                + (f"<div class=reactions>{chips(v['reactions'])}</div>" if v["reactions"] else "") + "</article>"
                + (f"<section class=replies-section><h2 class=replies-head>"
                   f"{render.plural(v['comments'], 'comment', 'comments')}</h2>{thread}</section>" if thread else ""))

    # --- rooms ------------------------------------------------------------------------------

    def _rooms_here(self) -> bool:
        return self.dir.room_service is not None

    def _room_hidden(self, rid: bytes) -> bool:
        mod = self.web.host.mod
        return mod is not None and mod.withheld_room(rid) is not None

    def _rooms(self) -> str:
        """The rooms this server lists (as the directory last read them)."""
        from coulomb.ids import object_text

        from .web_chat import GLOBE

        rows = "".join(
            f"<tr><td>{GLOBE} <a href='/app/rooms/{urllib.parse.quote(object_text(x['room']))}'>{_e(x['name'])}</a>"
            f"<br><span class=muted>{_e(x['about'][:200])}</span></td></tr>"
            for x in self.dir.listed if not self._room_hidden(x["room"]))
        return f"<table>{rows}</table>" if rows else "<p class=muted>No rooms listed here yet.</p>"

    def _room(self, arg: str, query: dict):
        """A room's messages, a page at a time (?before=: older), read-only; or one's picture."""
        from coulomb.ids import object_text
        from microblog.text import render_text

        from .web_chat import GLOBE

        rid_text, _, rest = arg.partition("/")
        try:
            rid = parse_object(rid_text)
        except ValueError:
            return None
        if rid not in {x["room"] for x in self.dir.listed} or self._room_hidden(rid):
            return self.web._page(None, "Room", "<p class=muted>This room isn't listed here.</p>")
        if rest.startswith("image/"):
            return self._room_image(rid, rest[len("image/"):])
        try:
            at, _, mid = query.get("before", "").partition("-")
            before = (int(at), bytes.fromhex(mid)) if mid else None
        except ValueError:
            before = None
        hidden = self.hidden

        def go(app):
            r = self.dir._rooms(app)
            rec = r.room(rid) or {}
            msgs, more = r.page(rid, PAGE, before)
            names = {m["from"]: app.name(m["from"]) for m in msgs}
            return rec, [m for m in msgs if not hidden(m["id"])], more, names
        rec, msgs, more, names = self.dir.run(go)
        here = "/app/rooms/" + urllib.parse.quote(rid_text)

        def bubble(m):
            name = self.web.who(m["from"], names.get(m["from"]) or "")
            pics = "".join(
                f"<img src='{here}/image/{urllib.parse.quote(object_text(m['id']))}/"
                f"{urllib.parse.quote(object_text(i['id']))}' alt='{_e(i.get('alt') or '')}' loading=lazy>"
                for i in m.get("images") or [])
            reacts = "".join(f"<span class=chip>{_e(k)} {len(v)}</span>" for k, v in (m.get("reactions") or {}).items())
            return (f"<div class=msg><span class=who><a href='/app/people/{urllib.parse.quote(identity_text(m['from']))}'>"
                    f"{_e(name)}</a></span> <span class=muted>{stamp(m['at'])}{' · edited' if m.get('edited') else ''}"
                    f"</span><div class=text>{render_text(m['text'] or '')}</div>{pics}"
                    + (f"<div class=reactions>{reacts}</div>" if reacts else "") + "</div>")

        oldest = min(((m["at"], m["id"]) for m in msgs), default=None)
        nav = ("<nav class=pager><span>"
               + (f"<a href='{here}?before={oldest[0]}-{oldest[1].hex()}'>← older</a>" if more and oldest else "")
               + "</span><span>" + (f"<a href={here}>newest →</a>" if before else "") + "</span></nav>")
        head = (f"<h2>{GLOBE} {_e(rec.get('name') or 'A room')}</h2>"
                + (f"<p class=muted>{_e(rec['about'])}</p>" if rec.get("about") else ""))
        body = "".join(bubble(m) for m in msgs) or "<p class=muted>Nothing said here yet.</p>"
        return self.web._page(None, rec.get("name") or "Room", head + nav + f"<div class=room-log>{body}</div>" + nav)

    def _room_image(self, rid: bytes, rest: str):
        msg, _, oid = rest.partition("/")
        try:
            msg_id, img = parse_object(msg), parse_object(oid)
        except ValueError:
            return NOT_FOUND
        if self.hidden(msg_id):
            return 451, {"Content-Type": "text/plain"}, b"not available on this server"
        got = self.dir.run(lambda app: self.dir._rooms(app).image(rid, msg_id, img))
        if got is None:
            return NOT_FOUND
        data, mime = got
        return 200, {"Content-Type": mime if mime.startswith("image/") else "application/octet-stream",
                     **self._media_headers()}, data
