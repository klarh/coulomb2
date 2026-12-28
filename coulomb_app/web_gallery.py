"""The web front end's gallery part (the "Instagram-like" projection, design C.H.6): picture
posts as a grid, each with its own page of pictures, reactions and comments. Its records are
the gallery's own (gallery.schema): nothing here shows in the feed, nor the feed's posts here.
It has what the feed has, for pictures: its own notifications, Everyone and search, #tags,
@mentions, circles, editing, the whole emoji set, labels and reports.

    /app/gallery                       the grid: mine and the people I follow (?before= pages), and posting
    /app/gallery/everyone              everyone's, across the aggregator's set (?q= searches captions)
    /app/gallery/notifications         comments, answers, mentions and reactions (?before=)
    /app/gallery/tags, tag/<t>         the #tags of the pictures held; one tag's (?everyone=1: everyone's)
    /app/gallery/p/<id>                a picture post: every picture, reactions, comments (?reply=, ?edit=)
    /app/gallery/edit/<id>             a picture post of mine: its caption and how it looks
    /app/gallery/emoji/<id>            every emoji, to react with
    /app/gallery/label/<id>, report/<id>
    /app/gallery/people/<id>           someone: their profile and picture posts
    /app/gallery/circles               my circles (and, with the social part off, making one)
    /app/gallery/circle/<cid>          a circle's picture posts, and posting to it; under it, its
                                       posts' pages as above (p/, edit/, emoji/) and members
    /app/gallery/media/<id>            a picture (as the social part's /app/media/)
    /app/gallery/sealed/<id>           a circle's picture, opened

A circle's things live under its circle/<cid>/ (and its pictures under sealed/): a browser
device holds their keys, so it draws those pages itself (page_shell), as it does the social
part's circles; the rest come from the server.

A server runs it when its web apps include "gallery" (coulomb-serve --web-apps, or [web]
apps in its config): each account's app then has the gallery part, so its site has gallery/
pages too; without it, neither the tab nor the pages exist. See hosted.py for the shell."""

from __future__ import annotations

import base64
import re
import urllib.parse
from typing import TYPE_CHECKING

from coulomb import square_refs
from coulomb.ids import owner_of, parse_identity, parse_object
from gallery.schema import IMAGES_MAX
from microblog import render
from microblog.look import FITS, FOCUS
from microblog.render import HEART
from microblog.schema import REACTION_MAX
from microblog.text import render_text

from . import web_look
from .web_look import SPAN_NAMES
from .webpage import (
    SETTINGS,
    SQUARE_ID,
    Part,
    _avatar,
    _back,
    _e,
    _iid,
    _pet,
    _text,
    button,
    copyable,
    csrf,
    gear,
    more_menu,
    nav_link,
    person_tabs,
    petname_rows,
    pics_alts,
    pics_button,
    pics_list,
    preview_button,
    search_tool,
    settings_page,
    site_media,
    square_href,
    stamp,
    view_head,
    withheld_note,
)

if TYPE_CHECKING:
    from .hosted import Account, Session

HOME = "/app/gallery"
CID = re.compile(r"[0-9a-f]{32}")
CURSOR = re.compile(r"[0-9a-f]+|l[ib0-9a-f-]+")  # (profile_gallery.cursor_text)
NOTE = {"comment": "commented on your picture post", "reply": "answered your comment",
        "mention": "mentioned you", "react": "reacted"}
_POS = {"l": "left", "c": "center", "r": "right", "t": "top", "b": "bottom"}
CSS = """
.g-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(9rem,1fr));grid-auto-rows:9rem;grid-auto-flow:dense;
gap:.25rem;margin:1rem 0}
.g-tile{position:relative;display:block;overflow:hidden;border-radius:.3rem;background:var(--line,#e3e7eb)}
.g-tile img{display:block;width:100%;height:100%;object-fit:cover}.g-tile img.g-fit-original{object-fit:contain}
.g-tile.g-span-2x1{grid-column:span 2}.g-tile.g-span-1x2{grid-row:span 2}.g-tile.g-span-2x2{grid-column:span 2;grid-row:span 2}
.g-tile .g-n{position:absolute;right:.3rem;top:.3rem;background:#0009;color:#fff;font-size:.75rem;padding:0 .35rem;
border-radius:.6rem}
.g-tile .g-who{position:absolute;left:0;right:0;bottom:0;padding:.15rem .4rem;background:#0008;color:#fff;font-size:.8rem;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.g-tile img.g-blur{filter:blur(1.2rem)}.g-tile .g-why{position:absolute;left:.3rem;top:.3rem;background:#000b;color:#fff;
font-size:.75rem;padding:0 .35rem;border-radius:.3rem}
.g-tile.g-hidden{display:flex;align-items:center;justify-content:center;padding:.5rem;font-size:.8rem;color:var(--muted,#66717c)}
.g-photo figure{margin:.75rem 0}.g-photo img{display:block;max-width:100%;max-height:80vh;width:auto;height:auto;object-fit:contain;margin:0 auto;
border-radius:.3rem}
.g-react{display:flex;gap:.4rem;flex-wrap:wrap;align-items:center;margin:.4rem 0}.g-react button.on{font-weight:600}
.g-comment{margin:.6rem 0}.g-comment .g-replies{margin-left:1.5rem}.g-comment .who{font-weight:600}
.g-note{display:flex;gap:.6rem;align-items:flex-start;margin:.6rem 0}.g-note .g-thumb{flex:none;width:3.5rem;height:3.5rem}
.g-note .g-thumb img{width:100%;height:100%;object-fit:cover;border-radius:.25rem}
""" + "".join(f".g-tile img.g-focus-{f}{{object-position:{_POS[f[0]]} {_POS[f[2]]}}}" for f in FOCUS)


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def _src(oid: str, sealed: bool = False) -> str:
    """A picture's address: a circle's, opened here; else its site's, when sites are served
    from their own, else ours."""
    if sealed:
        return "/app/gallery/sealed/" + _q(oid)
    at = site_media.get()
    return (at(oid) if at is not None else None) or "/app/gallery/media/" + _q(oid)


def _img(im: dict, lazy: bool = True, blur: bool = False) -> str:
    size = f" width={int(im['w'])} height={int(im['h'])}" if im.get("w") and im.get("h") else ""
    cls = f"g-fit-{im.get('fit', 'square').replace(':', 'x')} g-focus-{im.get('focus', 'c-c')}" + (" g-blur" if blur else "")
    return (f"<img class='{_e(cls)}' src='{_e(_src(im['id'], bool(im.get('sealed'))))}' alt='{_e(im['alt'])}'"
            f"{size}{' loading=lazy' if lazy else ''}>")


def base_of(circle: str | None) -> str:
    """Where a picture post's pages are: a circle's under its circle/<cid>/, else the gallery's."""
    return f"{HOME}/circle/{circle}" if circle else HOME


def photo_href(x: dict) -> str:
    """A picture post's page (x: a summary, or a note's "photo")."""
    c = x.get("circle")
    return base_of(c["id"] if isinstance(c, dict) else c) + "/p/" + _q(x["id"])


def person_href(identity: str) -> str:
    return f"{HOME}/people/{_q(identity)}"


def tag_href(t: str) -> str:
    return f"{HOME}/tag/{_q(t)}"


def _at_href(at: dict):
    return (lambda h: person_href(at[h]) if h in at else None) if at else None


def _text_html(text: str, at: dict | None, squares: dict | None = None) -> str:
    """A caption's or comment's words: #tags to the gallery's tag pages, @mentions to people's,
    +names to squares."""
    return render_text(text, tag_href, at_href=square_refs.href(_at_href(at or {}), squares or {}, square_href))


def _why(x: dict) -> str:
    mod = x.get("moderation")
    return ", ".join(dict.fromkeys(lb["value"] for lb in x.get("labels") or [] if lb["action"] == mod))


def _cursor(query: dict, key: str = "before") -> str:
    v = query.get(key, "")
    return v if CURSOR.fullmatch(v) else ""


def _pager(here: str, older, extra: str = "") -> str:
    if not older:
        return ""
    sep = "&" if "?" in here else "?"
    return (f"<nav class=pager><span></span><span><a href='{_e(here)}{sep}{extra}before={_e(older)}'>older →</a>"
            "</span></nav>")


class Gallery(Part):
    name = "gallery"
    home = HOME
    routes = ("gallery",)

    def __init__(self, web):
        super().__init__(web)
        # (a server without the social part, and without a query service: a directory of its own,
        # every site here read, for Everyone and its search; with it, the social part's)
        agg = getattr(web, "aggregator", None) or {}
        apps = getattr(web, "apps", None) or [p.name for p in getattr(web, "parts", ())]
        self.directory = None
        serving = all(getattr(web, k, None) is not None for k in ("host", "fetcher", "base"))  # (a server's, not a page's)
        if "social" not in apps and not agg.get("query") and serving:
            from .directory import Directory

            worker = getattr(web, "worker", None)
            folder = "_directory" if worker is None else f"_directory-{worker}"
            self.directory = Directory(web.base / folder, web.host, web.fetcher, gallery=True)

    def stop(self):
        if self.directory is not None:
            self.directory.close()

    def background(self, wait: bool = False):
        if self.directory is not None:
            if wait:
                self.directory.sync()
            else:
                self.directory.sync_soon()

    def _held(self):
        """The server's directory, when Everyone reads it (no query service): its gallery's."""
        find = getattr(self.web, "_directory", None)
        d = find() if find is not None else None
        return d if d is not None and d.with_gallery else None

    def nav(self, acct, sess) -> list[str]:
        return [nav_link(HOME, "Gallery", "image", acct.dots.get(HOME, 0))]

    def synced(self, acct):
        acct.dots[HOME] = acct.p.photo_unseen()

    def alert(self, acct) -> dict | None:
        n = acct.dots.get(HOME, 0)
        if not n:
            return None
        return {"title": "Gallery", "body": f"{n} new" if n > 1 else "1 new", "url": HOME + "/notifications"}

    def settings(self, acct, sess):
        return [("gallery", "Gallery", self._settings)] if acct.run(lambda: acct.p.gallery_on()) else []

    def _social(self) -> bool:
        return self.web.has("social")

    def page(self, parts, arg, acct, sess, query):
        if parts == ["settings", "gallery"]:  # (drawn by the browser device for its own settings: page_shell)
            body = acct.run(self._settings, acct, sess)
            return self.web._page(sess, "Settings", settings_page([*SETTINGS, ("gallery", "Gallery")], "gallery", body))
        if parts[0] != "gallery":
            return None
        page = self.web._page
        sub, _, rest = arg.partition("/")
        if sub == "media" and rest:
            return acct.run(self._media, acct, rest)
        if sub == "sealed" and rest:
            return acct.run(self._sealed, acct, rest)
        if not acct.run(lambda: acct.p.gallery_on()):
            return page(sess, "Gallery", "<p class=muted>The gallery isn't turned on for this account.</p>")
        cid = None
        if sub == "square" and rest:  # (a square's pictures: square/<id>)
            return page(sess, "Square", acct.run(self._square, acct, sess, rest, query))
        if sub == "circle":  # (a circle's: circle/<cid>[/p/<id>, /edit/<id>, /emoji/<id>, /members])
            cid, _, rest = rest.partition("/")
            if not CID.fullmatch(cid):
                return None
            sub, _, rest = rest.partition("/")
            if sub == "":
                return page(sess, "Circle", acct.run(self._circle, acct, sess, cid, query))
            if sub == "members" and not rest:
                return page(sess, "Members", acct.run(self._members, acct, sess, cid))
            if sub not in ("p", "edit", "emoji") or not rest:
                return None
        go = {
            "": lambda: ("Gallery", self._home(acct, sess, query)),
            "everyone": lambda: ("Everyone", self._everyone(acct, sess, query)),
            "notifications": lambda: ("Notifications", self._notifications(acct, sess, query)),
            "tags": lambda: ("Tags", self._tags(acct, sess)),
            "circles": lambda: ("Circles", self._circles(acct, sess)),
        }
        with_arg = {
            "p": lambda: ("Picture", self._photo(acct, sess, rest, query, cid)),
            "edit": lambda: ("Edit", self._edit(acct, sess, rest, query, cid)),
            "emoji": lambda: ("React", self._emoji(acct, sess, rest, query, cid)),
            "tag": lambda: ("Tag", self._tag(acct, sess, rest, query)),
            "people": lambda: ("Gallery", self._person(acct, sess, rest, query)),
            "label": lambda: ("Label", self._label_form(acct, sess, rest, query)),
            "report": lambda: ("Report", self._report_form(acct, sess, rest, query)),
        }
        if rest and sub in with_arg:
            fn = with_arg[sub]
        elif not rest and sub in go:
            fn = go[sub]
        else:
            return None
        title, body = acct.run(fn)
        return page(sess, title, body)

    def actions(self, acct, sess, form, files):
        p = lambda: acct.p
        out = {
            "gallery/post": (lambda: self._post(acct, form, files), "Posted."),
            "gallery/comment": (lambda: p().photo_comment(form["on"], _text(form, "text"),
                                                          form.get("reply_to") or None), None),
            "gallery/edit-comment": (lambda: p().photo_edit_comment(form["id"], _text(form, "text")), "Saved."),
            "gallery/edit": (lambda: self._edit_photo(acct, form), "Saved."),
            "gallery/react": (lambda: self._react(acct, form), None),
            "gallery/delete": (lambda: self._delete(acct, form), "Deleted."),
            "gallery/hide": (lambda: p().photo_hide_comment(form["id"], form.get("on") != "0",
                                                            form.get("app") != "1"),
                             "Hidden." if form.get("on") != "0" else "Shown again."),
            "gallery/mute": (lambda: p().mute(form["identity"], form.get("on") != "0"), None),
            "gallery/label": (lambda: p().label(form["subject"], form.get("value", ""), form.get("on") != "0",
                                                form.get("note") or None), None),
            "gallery/report": (lambda: p().report(form["subject"], form.get("reason", ""), form.get("note") or None),
                               "Reported."),
            "gallery/look": (lambda: self._look(acct, form), "Saved."),
            "gallery/reader-look": (lambda: web_look.set_reader(acct.p, "gallery.stack", {"1": True, "0": False}.get(
                form.get("stack", ""))), "Saved."),
        }
        if not self._social():  # (circles are the social part's; without it, made and kept here)
            from .web_social import circle_actions

            out.update(circle_actions(acct, form, self._circle_links()))
        return out

    @staticmethod
    def _circle_links() -> dict:
        return {"circle": HOME + "/circle/", "people": HOME + "/people/", "home": HOME + "/circles"}

    # --- actions (on the account's thread) ----------------------------------------------------

    def _post(self, acct: Account, form: dict, files: list):
        from coulomb.media import IMAGE_MAX, sniff
        from gallery.schema import IMAGES_MAX

        images = [f for f in files if f[0] == "images"]
        if not images:
            raise ValueError("choose a picture first")
        if len(images) > IMAGES_MAX:
            raise ValueError(f"at most {IMAGES_MAX} pictures in one post")
        for _, fname, data in images:
            if sniff(data) is None or len(data) > IMAGE_MAX:
                raise ValueError(f"{fname}: only PNG, JPEG, GIF and WebP images up to "
                                 f"{IMAGE_MAX // (1024 * 1024)} MB")
        circle = form.get("circle") or None
        if circle is not None and not CID.fullmatch(circle):
            raise ValueError("not a circle")
        square = form.get("square") or None
        if square is not None and not SQUARE_ID.fullmatch(square):
            raise ValueError("not a square")
        alts = pics_alts(form, len(images))
        looks = web_look.image_looks(form, len(images))
        eid = acct.p.photo_post(_text(form, "text"),
                                [{"data": base64.b64encode(d).decode(), "alt": a, **({"look": lk} if lk else {})}
                                 for (_, _, d), a, lk in zip(images, alts, looks, strict=True)],
                                web_look.gallery_hints(form) or None, circle=circle, square=square)
        return {"go": base_of(circle) + "/p/" + _q(eid), "flash": "Posted."}

    def _edit_photo(self, acct: Account, form: dict):
        v = acct.p.photo(form["id"])
        if v is None or not v["mine"]:
            raise ValueError("not a picture post of yours")
        acct.p.photo_edit(form["id"], _text(form, "text"), web_look.gallery_hints(form, v["hints"]),
                          web_look.image_looks(form, len(v["images"])))

    def _react(self, acct: Account, form: dict):
        key = " ".join((form.get("key") or form.get("custom") or "").split())[:REACTION_MAX] or HEART
        on = form.get("on") == "1"
        acct.p.photo_react(form["id"], key, on)
        if on:  # (first in the picker next time: the same list as the feed's)
            acct.recent = [key, *(k for k in acct.recent if k != key)][:12]

    def _delete(self, acct: Account, form: dict):
        acct.p.photo_delete(form["id"])
        if form.get("photo") == "1":  # (the picture post itself: its page is gone)
            circle = form.get("circle") or None
            return {"go": base_of(circle if circle and CID.fullmatch(circle) else None), "flash": "Deleted."}
        return None

    def _look(self, acct: Account, form: dict):
        from gallery.part import SPANS

        span = form.get("span") or None
        if span is not None and span not in SPANS:
            raise ValueError("not a tile's shape")
        fit = form.get("fit") or None
        if fit is not None and fit not in FITS:
            raise ValueError("not a picture's fit")
        acct.p.set_photo_look(span, form.get("stack") == "1", fit)

    # --- media --------------------------------------------------------------------------------

    @staticmethod
    def _bytes(raw: bytes):
        from coulomb.media import sniff

        return 200, {"Content-Type": sniff(raw) or "application/octet-stream",
                     "Cache-Control": "private, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, raw

    def _media(self, acct: Account, oid: str):
        try:
            parsed = parse_object(oid)
        except ValueError:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        if acct.p.hidden is not None and acct.p.hidden(parsed):
            return 451, {"Content-Type": "text/plain"}, b"not available on this server"
        data = acct.p.blob(oid, fetch=True)
        if data is None:  # (someone's here the account doesn't follow: the directory holds it)
            d = self._held()
            raw = d.blob(oid) if d is not None else None
            if raw is None:
                return 404, {"Content-Type": "text/plain"}, b"not here"
            return self._bytes(raw)
        return self._bytes(base64.b64decode(data))

    def _sealed(self, acct: Account, oid: str):
        """A circle's picture, opened with the circle's key (only its members hold it)."""
        try:
            data = acct.p.photo_media(oid, fetch=True)
        except ValueError:
            data = None
        if data is None:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return self._bytes(base64.b64decode(data))

    # --- the grid -----------------------------------------------------------------------------

    def _tabs(self, acct: Account, on: str, q: str = "") -> str:
        """The gallery's own views, above each, and its tools: search (Everyone's), Settings."""
        agg = acct.p.app.aggregator or {}
        held = None if agg.get("query") else self._held()
        tabs = [("", "Following", HOME, 0),
                *([("everyone", "Everyone", HOME + "/everyone", 0)] if agg.get("query") or held else []),
                ("tags", "Tags", HOME + "/tags", 0), ("circles", "Circles", HOME + "/circles", 0),
                ("notifications", "Notifications", HOME + "/notifications", acct.dots.get(HOME, 0))]
        find = search_tool(HOME + "/everyone", q, "Search pictures") if agg.get("search") or held else ""
        return view_head(tabs, on, find + gear("gallery"))

    def _tile(self, x: dict, who: bool = True) -> str:
        c = x["cover"]
        if c is None:
            return ""
        href = photo_href(x)
        mod = x.get("moderation")
        if mod == "hide":
            return f"<a class='g-tile g-hidden' href='{_e(href)}'>Hidden: {_e(_why(x))}</a>"
        n = f"<span class=g-n>{x['count']}</span>" if x["count"] > 1 else ""
        name = f"<span class=g-who>{_e(x['name'])}</span>" if who else ""
        why = f"<span class=g-why>{_e(_why(x))}</span>" if mod in ("blur", "warn") else ""
        return (f"<a class='g-tile g-span-{_e(x['span'])}' href='{_e(href)}' title='{_e(x['caption'][:200])}'>"
                f"{_img(c, blur=mod in ('blur', 'warn'))}{n}{name}{why}</a>")

    def _grid(self, v: dict, here: str, empty: str, who: bool = True, extra: str = "") -> str:
        tiles = "".join(self._tile(x, who) for x in v["items"])
        grid = f"<div class=g-grid>{tiles}</div>" if tiles else f"<p class=muted>{empty}</p>"
        return grid + _pager(here, v["older"], extra)

    def _compose(self, acct: Account, sess: Session, circle: str | None = None, name: str = "",
                 square: str | None = None) -> str:
        back = base_of(circle) if square is None else f"{HOME}/square/{square}"  # (made where it's put: its page)
        where = (f"<input type=hidden name=circle value='{_e(circle)}'>" if circle else
                 f"<input type=hidden name=square value='{_e(square)}'>" if square else "")
        place = f"Add a caption for {name}" if circle else f"Post in {name}" if square else "Add a caption"
        return (f"<form method=post action=/app/gallery/post enctype=multipart/form-data class=compose id=compose "
                f"data-outbox>{csrf(sess)}<input type=hidden name=back value='{_e(back)}'>"
                f"<textarea name=text data-mention rows=2 maxlength=2200 aria-label='{_e(place)}' placeholder='{_e(place)}'></textarea>"
                f"{pics_list()}{web_look.image_template()}{web_look.gallery_fields()}"
                f"<div class=compose-bar>{pics_button(most=IMAGES_MAX)}{where}{preview_button_gallery()}"
                "<button>Post</button></div></form>")

    def _home(self, acct: Account, sess: Session, query: dict) -> str:
        before = _cursor(query)
        v = acct.p.photos(before or None)
        grid = self._grid(v, HOME, "No pictures yet: post one, or follow people (People).")
        if before:
            return grid
        return self._tabs(acct, "") + self._compose(acct, sess) + grid

    def _everyone(self, acct: Account, sess: Session, query: dict) -> str:
        p = acct.p
        agg = p.app.aggregator or {}
        q = query.get("q", "")[:200]
        d = None if agg.get("query") else self._held()
        if d is not None:  # (every picture here: the server's directory)
            from coulomb.search import SearchError

            from .profile_gallery import parse_cursor

            muted, hidden = set(p.app.muted()), p.hidden
            skip = lambda eid: (hidden is not None and hidden(eid)) or owner_of(eid) in muted
            try:
                before = parse_cursor(_cursor(query))
            except ValueError:
                before = None
            if q.strip():
                try:
                    v = d.photos_found(q, before if isinstance(before, list) else None, skip=skip)
                    body = self._grid(v, f"{HOME}/everyone?q={_q(q)}", "Nothing found.")
                except SearchError as e:
                    body = f"<p class=err>{_e(str(e))}</p>"
            else:
                v = d.photos(before if isinstance(before, bytes) else None, skip=skip)
                body = self._grid(v, f"{HOME}/everyone", "No pictures here yet.")
            return self._tabs(acct, "everyone", q) + body
        before = _cursor(query)
        if q.strip() and agg.get("search"):
            v = p.photo_search(q, before or None)
            body = self._grid(v, f"{HOME}/everyone?q={_q(q)}", "Nothing found.")
        else:
            v = p.photo_everyone(before or None)
            body = self._grid(v, f"{HOME}/everyone", "No pictures here yet.")
        return self._tabs(acct, "everyone", q) + body

    def _tags(self, acct: Account, sess: Session) -> str:
        items = "".join(f"<li><a href='{_e(tag_href(t['tag']))}'>#{_e(t['tag'])}</a> ({t['n']})</li>"
                        for t in acct.p.photo_tags())
        return self._tabs(acct, "tags") + (f"<ul class=tags>{items}</ul>" if items else "<p class=muted>No tags yet.</p>")

    def _tag(self, acct: Account, sess: Session, tag: str, query: dict) -> str:
        tag = urllib.parse.unquote(tag)[:100]
        everyone = query.get("everyone") == "1" and bool((acct.p.app.aggregator or {}).get("query"))
        before = _cursor(query)
        v = acct.p.photo_tagged(tag, before or None, everyone=everyone)
        here = tag_href(tag) + ("?everyone=1" if everyone else "")
        grid = self._grid(v, here, "No pictures with this tag.")
        if before:
            return grid
        switch = ""
        if (acct.p.app.aggregator or {}).get("query"):
            switch = (f"<p><a href='{_e(tag_href(tag))}'>Following</a> · <b>Everyone</b></p>" if everyone else
                      f"<p><b>Following</b> · <a href='{_e(tag_href(tag))}?everyone=1'>Everyone</a></p>")
        return self._tabs(acct, "tags") + f"<h2>#{_e(tag)}</h2>" + switch + grid

    # --- notifications ------------------------------------------------------------------------

    def _notifications(self, acct: Account, sess: Session, query: dict) -> str:
        before = query.get("before", "")
        if before and not re.fullmatch(r"\d+-[0-9a-f]+", before):
            before = ""
        v = acct.p.photo_notifications(before or None)
        if not before:
            acct.dots[HOME] = 0
        out = []
        for x in v["notes"]:
            who = f"<a href='{_e(person_href(x['owner']))}'>{_e(x['name'])}</a>"
            what = NOTE.get(x["kind"], x["kind"]) + (f" {_e(x['key'])}" if x.get("key") else "")
            ph = x.get("photo")
            thumb = (f"<a class=g-thumb href='{_e(photo_href(ph))}'>{_img(ph['cover'])}</a>"
                     if ph and ph.get("cover") else "")
            text = _text_html(x["text"], x.get("at"), x.get("squares")) if x.get("text") and x["kind"] != "react" else ""
            link = f" · <a href='{_e(photo_href(ph))}'>Open</a>" if ph else ""
            out.append(f"<section class='note g-note'>{thumb}<div><p>{who} {what} "
                       f"<span class=muted>{stamp(x['created'])}</span>{link}</p>{text}</div></section>")
        pager = (f"<nav class=pager><span></span><span><a href='{HOME}/notifications?before={_e(v['older'])}'>"
                 "older →</a></span></nav>" if v["older"] else "")
        body = "".join(out) + pager or "<p class=muted>Nothing yet.</p>"
        return body if before else self._tabs(acct, "notifications") + body

    # --- a picture post -----------------------------------------------------------------------

    def _reactions(self, acct: Account, sess: Session, eid: str, rs: list[dict], back: str, cid: str | None,
                   can: bool = True) -> str:
        heart = next((r for r in rs if r["key"] == HEART), None)
        if not can:  # (someone's not followed, shown: counted, not answered from here)
            return "<div class=g-react>" + "".join(f"<span>{_e(r['key'])} {r['n']}</span>" for r in rs) + "</div>"
        out = [button(sess, "gallery/react", f"{HEART} {heart['n'] if heart else ''}".strip(), back,
                      cls="on" if heart and heart["mine"] else "quiet", id=eid, key=HEART,
                      on="0" if heart and heart["mine"] else "1")]
        for r in rs:
            if r["key"] != HEART:
                out.append(button(sess, "gallery/react", f"{_e(r['key'])} {r['n']}", back,
                                  cls="on" if r["mine"] else "quiet", id=eid, key=r["key"],
                                  on="0" if r["mine"] else "1"))
        out.append(self._add_reaction(acct, sess, eid, back, cid))
        return f"<div class=g-react>{''.join(out)}</div>"

    def _add_reaction(self, acct: Account, sess: Session, eid: str, back: str, cid: str | None) -> str:
        hidden = (f"{csrf(sess)}<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=on value=1>"
                  f"<input type=hidden name=back value='{_e(back)}'>")
        recent = acct.recent or []
        quick = [*recent, *(k for k in render.REACTIONS if k not in recent)][:len(render.REACTIONS)]
        picks = "".join(f"<button class=quiet name=key value='{_e(k)}' title='React with {_e(k)}'>{_e(k)}</button>"
                        for k in quick)
        more = f"{base_of(cid)}/emoji/{_q(eid)}?" + urllib.parse.urlencode({"back": back})
        return (f"<details class=add-react><summary title='Add a reaction' aria-label='Add a reaction'>☺ +</summary><div class=palette>"
                f"<form method=post action=/app/gallery/react>{hidden}{picks}</form>"
                f"<form method=post action=/app/gallery/react class=custom>{hidden}"
                f"<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>React</button><div class=candidates data-limit=24></div></form>"
                f"<a class=more-emoji href='{_e(more)}'>All emoji…</a></div></details>")

    def _comment_form(self, sess: Session, on: str, back: str, reply_to: str = "") -> str:
        hidden = f"<input type=hidden name=reply_to value='{_e(reply_to)}'>" if reply_to else ""
        return (f"<form method=post action=/app/gallery/comment class=compose data-outbox>{csrf(sess)}"
                f"<input type=hidden name=on value='{_e(on)}'><input type=hidden name=back value='{_e(back)}'>{hidden}"
                f"<textarea name=text data-mention rows=2 maxlength=2000 required{' autofocus' if reply_to else ''} "
                f"aria-label='{'Write an answer' if reply_to else 'Add a comment'}' placeholder='{'Write an answer' if reply_to else 'Add a comment'}'></textarea>"
                f"<div class=compose-bar>{preview_button_gallery()}"
                f"<button>{'Answer' if reply_to else 'Comment'}</button></div></form>")

    def _photo(self, acct: Account, sess: Session, eid: str, query: dict, cid: str | None) -> str:
        try:
            v = acct.p.photo(eid)
        except ValueError:
            v = None
        circle = (v or {}).get("circle")
        if v is None or (circle["id"] if circle else None) != cid:
            return "<p class=muted>This picture post isn't here (it may be gone, or from someone you don't follow).</p>"
        here = f"{base_of(cid)}/p/{_q(eid)}"
        mod = v.get("moderation")
        who = (f"<a href='{_e(person_href(v['owner']))}'>{_e(v['name'])}</a> "
               f"<span class=muted>{stamp(v['created'], 'ago')}</span>" + (" · edited" if v.get("edited") else "")
               + (f" · <a href='{_e(base_of(cid))}'>🔒 {_e(circle['name'])}</a>" if circle else "")
               + (f" · <a href='{HOME}/square/{_e(sq['id'])}'>▢ {_e(sq['name'])}</a>" if (sq := v.get("square")) else ""))
        tools = []
        if sq and sq.get("hidden"):
            who += " · <span class=muted>hidden by its team</span>"
        if v["mine"]:
            tools.append(f"<a href='{_e(base_of(cid))}/edit/{_q(eid)}'>Edit</a>")
            tools.append(button(sess, "gallery/delete", "Delete", here, "danger", id=eid, photo="1",
                                circle=cid or "", confirm="Delete this picture post?"))
        elif not circle:
            q = f"{_q(eid)}?back={_q(here)}"
            if v.get("reportable") or self._can_report(acct):
                tools.append(f"<a href='{HOME}/report/{q}'>Report</a>")
            if v.get("labelable"):
                tools.append(f"<a href='{HOME}/label/{q}'>Label</a>")
        if v.get("url") and not v["mine"]:
            tools.append(f"<a href='{_e(v['url'])}' rel='nofollow noopener noreferrer'>At their site</a>")
        tools += self._team_tools(sess, sq, eid, v["owner"], v["mine"], here, bool(sq and sq.get("hidden")))
        note = ""
        if v["mine"] and acct.p.withheld is not None:
            why = acct.p.withheld(parse_object(eid))
            note = withheld_note(why) if why is not None else ""
        if mod == "hide":
            return f"<article class='card gone'>Hidden: {_e(_why(v))}</article>"
        figs = "".join(f"<figure>{_img(im, lazy=i > 0)}</figure>" for i, im in enumerate(v["images"]))
        if mod == "blur":
            figs = f"<details class=blur><summary>Media: {_e(_why(v))}</summary>{figs}</details>"
        cap = (f"<div class=caption>{_text_html(v['caption'], v.get('at'), v.get('squares'))}</div>"
               if v["caption"].strip() else "")
        body = figs + cap
        if mod == "warn":
            body = f"<details class=warn><summary>{_e(_why(v))}</summary>{body}</details>"
        reply, editing = query.get("reply", ""), query.get("edit", "")

        def comment(c: dict, top: bool) -> str:
            ci = c["id"]
            anchor = f"c-{_e(ci[-12:])}"
            if c.get("moderation") == "hide":
                return f"<div class='g-comment gone' id='{anchor}'>Hidden: {_e(_why(c))}</div>"
            team_hid = " · <span class=muted>hidden by its team</span>" if c.get("team_hid") else ""
            acts = []
            far = c.get("stranger")
            if top and not far:
                acts.append(f"<a href='{_e(here)}?reply={_e(ci)}#{anchor}'>Answer</a>")
            if c["mine"]:
                acts.append(f"<a href='{_e(here)}?edit={_e(ci)}#{anchor}'>Edit</a>")
                acts.append(button(sess, "gallery/delete", "Delete", here, "quiet", id=ci,
                                   confirm="Delete this comment?"))
            else:
                q = f"{_q(ci)}?back={_q(here)}"
                if v.get("mine") and not far:  # (on my picture post: mine to hide from my pages, or the circle)
                    acts.append(button(sess, "gallery/hide", "Hide", here, "quiet", id=ci,
                                       tip="Leave it out for everyone in the circle (members can see that you "
                                           "hid it)" if circle else
                                           "Leave it out of your gallery (others can see that you hid it)"))
                if not circle and (c.get("reportable") or self._can_report(acct)):  # (never outside a circle)
                    acts.append(f"<a href='{HOME}/report/{q}'>Report</a>")
                if not circle and c.get("labelable"):
                    acts.append(f"<a href='{HOME}/label/{q}'>Label</a>")
                if not far:
                    acts += self._team_tools(sess, sq, ci, c["owner"], False, here, bool(c.get("team_hid")))
            subs = "".join(comment(r, False) for r in c["replies"])
            form = self._comment_form(sess, eid, here, ci) if top and reply == ci else ""
            if c["mine"] and editing == ci:
                text = (f"<form method=post action=/app/gallery/edit-comment class=compose>{csrf(sess)}"
                        f"<input type=hidden name=id value='{_e(ci)}'><input type=hidden name=back value='{_e(here)}'>"
                        f"<textarea name=text data-mention rows=2 maxlength=2000 required autofocus>{_e(c['text'])}</textarea>"
                        f"<div class=compose-bar>{preview_button_gallery()}<button>Save</button> "
                        f"<a href='{_e(here)}#{anchor}'>Cancel</a></div></form>")
            else:
                text = _text_html(c["text"], c.get("at"), c.get("squares"))
                if c.get("moderation") == "warn":
                    text = f"<details class=warn><summary>{_e(_why(c))}</summary>{text}</details>"
            return (f"<div class=g-comment id='{anchor}'><span class=who>"
                    f"<a href='{_e(person_href(c['owner']))}'>{_e(c['name'])}</a></span> "
                    f"<span class=muted>{stamp(c['created'], 'ago')}{' · edited' if c.get('edited') else ''}</span>{team_hid}{text}"
                    f"{self._reactions(acct, sess, ci, c['reactions'], here, cid, can=not far)}"
                    f"<div class=muted>{' '.join(acts[:1] if top and not far else [])}"
                    f"{more_menu(acts[1:] if top and not far else acts)}</div>"
                    + (f"<div class=g-replies>{subs}{form}</div>" if subs or form else "") + "</div>")

        thread = "".join(comment(c, True) for c in v["thread"])
        hidden = "".join(
            f"<div class='g-comment hidden'><span class=muted>Hidden: {_e(h['name'])}: {_e(h['text'][:80])}</span> "
            f"{button(sess, 'gallery/hide', 'Unhide', here, 'quiet', id=h['id'], on='0')}</div>"
            for h in v.get("hidden") or [])
        step = ""
        if not circle:  # (the same person's pictures either side: ← → as on their site)
            near = acct.p.photo_around(eid)
            if near["newer"] or near["older"]:
                step = ("<nav class=step aria-label=Pictures><span>"
                        + (f"<a rel=prev href='{_e(base_of(None))}/p/{_q(near['newer'])}'>← newer</a>"
                           if near["newer"] else "") + "</span><span>"
                        + (f"<a rel=next href='{_e(base_of(None))}/p/{_q(near['older'])}'>older →</a>"
                           if near["older"] else "") + "</span></nav>")
        return (self._tabs(acct, "circles" if circle else "-") + step
                + f"<article class=g-photo><p>{who}</p>{note}{body}"
                f"{self._reactions(acct, sess, eid, v['reactions'], here, cid)}"
                f"<div class='acts muted'>{more_menu(tools)}</div></article>"
                f"<section class=replies-section><h2 class=replies-head>"
                f"{render.plural(v['comments'], 'comment', 'comments') if v['comments'] else 'Comments'}</h2>"
                f"{thread}{self._comment_form(sess, eid, here) if not sq or sq.get('joined') else ''}</section>"
                + (f"<section class=replies-section><h2 class=replies-head>Hidden by you</h2>{hidden}</section>"
                   if hidden else ""))

    def _can_report(self, acct: Account) -> bool:
        return self.web.host.mod is not None

    def _edit(self, acct: Account, sess: Session, eid: str, query: dict, cid: str | None) -> str:
        """A picture post of mine: its caption, its tile and each picture's look."""
        try:
            v = acct.p.photo(eid)
        except ValueError:
            v = None
        if v is None or not v["mine"] or ((v.get("circle") or {}).get("id")) != cid:
            return "<p class=err>Not a picture post of yours.</p>"
        back = f"{base_of(cid)}/p/{_q(eid)}"
        own = v.get("own") or [{} for _ in v["images"]]
        pics = web_look.edit_images(v["images"], own, lambda i, im: _img(im, lazy=False))
        return (f"<form method=post action=/app/gallery/edit class=compose>{csrf(sess)}"
                f"<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=back value='{_e(back)}'>"
                f"<textarea name=text data-mention rows=3 maxlength=2200 autofocus>{_e(v['caption'])}</textarea>"
                f"{web_look.gallery_fields(v['hints'], folded=False)}{pics}"
                f"<div class=compose-bar>{preview_button_gallery()}<button>Save</button> "
                f"<a href='{_e(back)}'>Cancel</a></div></form>")

    def _emoji(self, acct: Account, sess: Session, eid: str, query: dict, cid: str | None) -> str:
        """The whole emoji set to react with (as the feed's: web_social), by group or searched."""
        from microblog import emoji

        back = _back(query)
        g = emoji.group(query.get("g", ""))
        q = query.get("q", "").strip()[:60]
        tone = int(query["tone"]) if query.get("tone", "").isdigit() and int(query["tone"]) < 6 else 0
        page = f"{base_of(cid)}/emoji/{_q(eid)}"

        def url(**kw):
            args = {"back": back, "g": g["slug"], "q": q, "tone": str(tone), **kw}
            return page + "?" + urllib.parse.urlencode({k: v for k, v in args.items() if v})

        hidden = (f"{csrf(sess)}<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=on value=1>"
                  f"<input type=hidden name=back value='{_e(back)}'>")

        def grid(items):
            return "".join(f"<button class=quiet name=key value='{_e(k)}' title='{_e(name)}'>{_e(k)}</button>"
                           for k, name in items)

        items = emoji.search(q) if q else g["items"]
        shown = [(emoji.with_tone(e, tone, t), name) for e, name, t in items]
        tabs = "".join(f"<a href='{_e(url(g=x['slug'], q=''))}' title='{_e(x['label'])}'"
                       f"{' class=on' if x is g and not q else ''}>{x['icon']}</a>" for x in emoji.GROUPS)
        tones = "".join(f"<a href='{_e(url(tone=str(i)))}' title='{_e(emoji.TONE_NAMES[i])}'"
                        f"{' class=on' if i == tone else ''}>{emoji.with_tone('✋', i)}</a>" for i in range(6))
        recent = ""
        if acct.recent and not q:
            recent = (f"<h3>Recently used</h3><form method=post action=/app/gallery/react class=emoji-grid>{hidden}"
                      f"{grid((k, emoji.NAMES.get(k, k)) for k in acct.recent)}</form>")
        title = f"Results for “{_e(q)}”" if q else _e(g["label"])
        return (f"<form method=post action=/app/gallery/react class='custom bar-form' data-grid=pickgrid "
                f"data-tone={tone}>{hidden}<input name=custom maxlength={REACTION_MAX} required data-emoji-search "
                "autocomplete=off autofocus placeholder='Search emoji' aria-label='Search emoji'><button>React</button>"
                "<div class='candidates big' data-limit=240></div></form>"
                f"<noscript><form method=get action='{_e(page)}' class=search>"
                f"<input type=hidden name=back value='{_e(back)}'><input type=hidden name=tone value={tone}>"
                f"<input name=q value='{_e(q)}' placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>Search</button></form></noscript>"
                f"<div id=pickgrid><nav class=tabs>{tabs}<span class=tones>{tones}</span></nav>{recent}<h3>{title}</h3>"
                + (f"<form method=post action=/app/gallery/react class=emoji-grid>{hidden}{grid(shown)}</form>"
                   if shown else "<p class=muted>No emoji by that name.</p>")
                + "</div>")

    # --- labels and reports (the feed's labelers and this server's moderators) ---------------

    def _subject(self, acct: Account, subject: str) -> str:
        """What a label or report is about, shown above its form."""
        if subject.startswith("c1i"):
            name = acct.p.app.stranger_name(_iid(subject))
            return f"<p><a href='{_e(person_href(subject))}'>{_e(name)}</a></p>"
        try:
            v = acct.p.photo(subject)
        except ValueError:
            return ""
        if v is not None:
            return f"<div class=g-grid>{self._tile(v)}</div>"
        return ""  # (a comment: shown on its picture post's page)

    def _label_form(self, acct: Account, sess: Session, subject: str, query: dict) -> str:
        from coulomb.aggregate import DEFAULT_ACTIONS

        if not re.fullmatch(r"c1[io][0-9a-z.]+", subject):
            return "<p class=err>Not something to label.</p>"
        back = _back(query)
        here = f"{HOME}/label/{_q(subject)}?back={_q(back)}"
        mine = "".join(f"<li>{_e(x)} "
                       + button(sess, "gallery/label", "Withdraw", here, subject=subject, value=x, on="0") + "</li>"
                       for x in acct.p.my_labels(subject))
        values = "".join(f"<option value='{_e(x)}'>" for x in DEFAULT_ACTIONS)
        return (self._subject(acct, subject) + (f"<ul class=labels>{mine}</ul>" if mine else "")
                + f"<form method=post action=/app/gallery/label>{csrf(sess)}"
                f"<input type=hidden name=subject value='{_e(subject)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<label>Label <input name=value list=label-values maxlength=64 required></label>"
                f"<datalist id=label-values>{values}</datalist>"
                "<label>Note <input name=note maxlength=500></label><button>Label</button></form>")

    def _report_form(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        from coulomb.aggregate import REASONS

        if not re.fullmatch(r"c1o[0-9a-z.]+", eid):
            return "<p class=err>Not something to report.</p>"
        back = _back(query)
        out = self._subject(acct, eid)
        mod = self.web.host.mod
        if mod is not None:  # (this server's moderators: coulomb.moderation)
            kinds = "".join(f"<option>{k}</option>" for k in mod.kinds if k != "appeal")
            out += (f"<h2>To this server</h2>{self.web.text.html('report')}"
                    f"<form method=post action=/app/reports/server>{csrf(sess)}"
                    f"<input type=hidden name=subject value='{_e(eid)}'><input type=hidden name=back value='{_e(back)}'>"
                    f"<label>Kind <select name=kind>{kinds}</select></label>"
                    "<label>What's wrong <textarea name=text rows=3 maxlength=2000 required></textarea></label>"
                    "<button>Report</button></form>")
        if acct.p.app.labelers():
            opts = "".join(f"<option>{r}</option>" for r in REASONS)
            out += (("<h2>To your labelers</h2>" if mod is not None else "")
                    + f"<form method=post action=/app/gallery/report>{csrf(sess)}"
                    f"<input type=hidden name=subject value='{_e(eid)}'><input type=hidden name=back value='{_e(back)}'>"
                    f"<label>Reason <select name=reason>{opts}</select></label>"
                    "<label>Note <input name=note maxlength=1000></label><button>Report</button></form>")
        if mod is None and not acct.p.app.labelers():
            out += "<p class=muted>No one to report to: add a labeler in Settings → Labels.</p>"
        return out

    # --- people -------------------------------------------------------------------------------

    def _person(self, acct: Account, sess: Session, ident: str, query: dict) -> str:
        """Someone's profile and picture posts (?before= pages)."""
        try:
            iid = parse_identity(ident)
        except ValueError:
            return "<p class=err>That isn't an identity.</p>"
        mod = self.web.host.mod
        if mod is not None and mod.not_carried(iid):
            return "<p class=muted>Not available on this server.</p>"
        p = acct.p
        before = _cursor(query)
        base = person_href(ident)
        v = p.photos(before or None, ident)
        grid = self._grid(v, base, "No picture posts here.", who=False)
        if before:
            return grid
        who = p.photo_person(ident)
        site = next((self.web.host.site_url(s["name"]) for s in self.web.host.sites() if s["iid"] == iid), None)
        if who["me"]:
            acts = "<a href=/app/settings/profile>Edit profile</a>"
        elif who["followed"]:
            acts = (button(sess, "unfollow", "Unfollow", base, identity=ident) + " "
                    + button(sess, "gallery/mute", "Unmute" if who["muted"] else "Mute", base, identity=ident,
                             on="0" if who["muted"] else "1"))
        elif site:
            acts = button(sess, "follow", "Follow", base, "primary", identity=ident, location=site)
        else:
            acts = ""
        if not who["me"] and self.web.has("chat"):
            acts += f" <a href='/app/messages/{_q(ident)}'>Message</a>"
        if not who["me"] and p.app.settings()["labeling"]:
            acts += f" <a href='{HOME}/label/{_q(ident)}?back={_q(base)}'>Label</a>"
        social = self._social()
        tabs = person_tabs(ident, "pictures", social, True,
                           social and bool(p.app.page_by(iid, 1, articles=True)[0]))
        u = None  # (C.P.7: as held here, else as the server's directory read them)
        if not who["me"]:
            u = p.app.unchecked(iid)
            d = self.web._directory() if u is None and hasattr(self.web, "_directory") else None
            if d is not None:
                u = d.run(lambda app: app.unchecked(iid))
        warn, note = self.web.unchecked_banner(acct, sess, iid, base, bool(who["followed"]), u)
        grid = note + grid
        head = (f"<section class='profile{' unchecked' if warn else ''}'><div class=who>{_avatar(who, ident, 56)}<div><h2>{_e(who['name'])}</h2>"
                + (f"<p class=bio>{_e(who['bio'])}</p>" if who.get("bio") else "") + "</div></div>"
                + f"<dl class=whereabouts><dt>ID</dt><dd>{copyable(ident)}</dd>"
                + (petname_rows(sess, ident, *_pet(acct, ident), base) if not who["me"] else "") + "</dl>"
                + f"<div class=profile-acts>{acts}</div></section>{tabs}")
        return head + grid

    # --- circles ------------------------------------------------------------------------------

    def _circles(self, acct: Account, sess: Session) -> str:
        """My circles, each with its picture posts (and, with no social part, making and joining them)."""
        if not self._social():
            from .web_social import circles_html

            return self._tabs(acct, "circles") + circles_html(self.web, acct, sess, self._circle_links())
        rows = "".join(f"<li><a href='{HOME}/circle/{_e(c['id'])}'>🔒 {_e(c['name'])}</a></li>"
                       for c in acct.p.photo_circles())
        return (self._tabs(acct, "circles")
                + (f"<ul class=circles>{rows}</ul>" if rows else "<p class=muted>You're in no circles yet.</p>")
                + "<p class=muted><a href=/app/circles>Make a circle, or join one</a></p>")

    def _circle(self, acct: Account, sess: Session, cid: str, query: dict) -> str:
        names = {c["id"]: c["name"] for c in acct.p.photo_circles()}
        if cid not in names:
            return "<p class=err>Not a circle of yours.</p>"
        before = _cursor(query)
        here = base_of(cid)
        v = acct.p.photos(before or None, circle=cid)
        grid = self._grid(v, here, "No pictures here yet.")
        if before:
            return grid
        # (its feed, chat and members: the circle's own navigation)
        return (f"<h2>🔒 {_e(names[cid])}</h2>"
                + self._compose(acct, sess, cid, names[cid]) + grid)

    def _square(self, acct: Account, sess: Session, sid: str, query: dict) -> str:
        """A square's picture posts, newest first (design C.SQ): everyone's in it, with what to
        post in it; looked at from a link (?at=its owner's site) without joining, as its feed is."""
        from .web_social import _read_now

        if not SQUARE_ID.fullmatch(sid):
            return "<p class=err>Not a square.</p>"
        p = acct.p
        try:
            if query.get("at"):
                p.peek_square(f"{query['at']}#{sid}")
            info = p.square(sid)
        except ValueError:
            return "<p class=err>Not a square you're in.</p>"
        if not info["ready"]:
            _read_now(acct, "looking at a square")
            info = p.square(sid)
            if not info["ready"]:
                return "<p class=err>Its owner's site can't be read right now.</p>"
        before = _cursor(query)
        here = f"{HOME}/square/{sid}"
        grid = self._grid(p.photos(before or None, square=sid), here, "No pictures here yet.")
        if before:
            return grid
        if not info["joined"]:
            return (f"<h2>▢ {_e(info['name'])}</h2><p>"
                    + button(sess, "squares/join", "Join", here, "primary", code=info["code"]) + "</p>" + grid)
        return f"<h2>▢ {_e(info['name'])}</h2>" + self._compose(acct, sess, name=info["name"], square=sid) + grid

    @staticmethod
    def _team_tools(sess: Session, sq: dict | None, eid: str, owner: str, mine: bool, here: str,
                    hidden: bool = False) -> list[str]:
        """A square's team's buttons on a picture post or a comment in it: hide it for everyone
        (or show it again), and ban its author."""
        if not sq or not sq.get("team"):
            return []
        out = [button(sess, "squares/hide", "Show again" if hidden else "Hide for everyone", here, "quiet",
                      square=sq["id"], id=eid, on="0" if hidden else "1")]
        if not mine:
            out.append(button(sess, "squares/ban", "Ban", here, "danger", square=sq["id"], identity=owner, on="1",
                              confirm="Ban them from this square?"))
        return out

    def _members(self, acct: Account, sess: Session, cid: str) -> str:
        from .web_social import members_html

        if self._social():
            return f"<p><a href='/app/circle/{cid}/members'>Members</a></p>"
        return members_html(acct, sess, cid, self._circle_links())

    # --- settings -----------------------------------------------------------------------------

    def _settings(self, acct: Account, sess: Session) -> str:
        """How my picture posts show in the grid, those that don't say."""
        lk = acct.p.photo_look()
        span = lk["gallery.span"] or ""
        spans = "".join(f"<option value='{s}'{' selected' if s == span else ''}>{SPAN_NAMES[s]}</option>"
                        for s in lk["spans"])
        stack = lk["gallery.stack"] is not False
        return (f"<h2>Gallery</h2><form method=post action=/app/gallery/look>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/gallery>"
                f"<label>My pictures' tiles <select name=span><option value=''>As each cover's shape suggests</option>"
                f"{spans}</select></label>"
                f"<label><input type=checkbox name=stack value=1{' checked' if stack else ''}> "
                "A post with several pictures is one tile</label>"
                f"<label>Pictures in the grid {web_look.pick('fit', FITS, web_look.FIT_NAMES, lk['gallery.fit'] or '', 'Square')}"
                "</label><button>Save</button></form>"
                "<p class=muted>Each post can say otherwise (Edit, on its page).</p>" + self._reading_form(acct, sess))

    @staticmethod
    def _reading_form(acct: Account, sess: Session) -> str:
        """How I like to see others' grids (layer 1 of C.H.2, this device)."""
        cur = {True: "1", False: "0"}.get(acct.p.reader_look().get("gallery.stack"), "")
        opts = "".join(f"<option value='{v}'{' selected' if v == cur else ''}>{n}</option>"
                       for v, n in (("", "As each post says"), ("1", "One tile"), ("0", "A tile for each")))
        return (f"<h2>Reading</h2><form method=post action=/app/gallery/reader-look>{csrf(sess)}"
                "<input type=hidden name=back value=/app/settings/gallery>"
                f"<label>Posts with several pictures <select name=stack>{opts}</select></label>"
                "<button>Save</button></form>")


def preview_button_gallery() -> str:
    """A compose form's Preview, its #tags and @mentions linked as the gallery's are."""
    return preview_button().replace("data-preview", "data-preview=gallery", 1)


__all__ = ["CSS", "Gallery", "base_of", "photo_href"]
