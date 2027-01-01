"""The web front end's social part (the "Twitter-like" projection): home,
posts and threads, reactions, quotes, images, Everyone (the server's
directory) and people's pages. See hosted.py for the shell."""

from __future__ import annotations

import base64
import re
import urllib.parse
from typing import TYPE_CHECKING

from coulomb.circle import DAY_MS
from coulomb.handles import key as handle_key
from coulomb.ids import identity_text, owner_of, parse_object
from coulomb.sync import subscriptions
from microblog import rank, render
from microblog.look import COLLAPSE, FITS
from microblog.schema import ARTICLE_MAX, FEED_SPAN_MOST, REACTION_MAX, TITLE_MAX
from microblog.text import esc
from microblog.views import post_path

from . import web_look
from .directory import Directory
from .profile_common import _unhidden
from .webpage import (
    ICON,
    SQUARE_ID,
    Part,
    _avatar,
    _back,
    _e,
    _iid,
    _n,
    _pet,
    _text,
    button,
    copyable,
    csrf,
    gear,
    link_button,
    link_fields,
    media_src,
    more_menu,
    nav_link,
    new_tool,
    person_tabs,
    petname_rows,
    pics_alts,
    pics_button,
    pics_list,
    preview_button,
    search_tool,
    short_text,
    square_href,
    stamp,
    view_head,
    webmention_box,
    webmentions_chosen,
    withheld_note,
)

RECENT = 12  # reactions used lately, first in the picker
PAGE = 50  # posts on a page of someone's

if TYPE_CHECKING:
    from .hosted import Account, Session


def _whole(value) -> int | None:
    """A form's whole number (None: left empty; not a number: an error to show)."""
    if value is None or not str(value).strip():
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        raise ValueError("Enter a whole number.") from None


def _pager(base: str, older_page: bool, older: str | None) -> str:
    """A feed's paging: back to its newest (on an older page), and on to older posts."""
    if not (older_page or older):
        return ""
    newest = f"<a href={base}>← newest</a>" if older_page else ""
    on = f"<a href='{base}?before={older}'>older →</a>" if older else ""
    return f"<nav class=pager><span>{newest}</span><span>{on}</span></nav>"


def _tree_ids(nodes: list) -> list[str]:
    return [i for n in nodes for i in (n["card"]["id"], *_tree_ids(n["replies"]))]


class Social(Part):
    name = "social"

    def __init__(self, web):
        super().__init__(web)
        # with this server's own query service, Everyone and people not followed come from it
        # (across servers, for those who consented); else a directory reads every site here
        agg = getattr(web, "aggregator", None)
        # (one of several workers: only one runs them, so each reads every site itself instead)
        self.engine = next((s.agg for s in web.roles.values() if s.kind == "query"), None) \
            if agg and agg.get("query") and web.worker is None else None
        # (one of several workers: a directory of its own, each reading every site; coulomb.placement)
        folder = "_directory" if web.worker is None else f"_directory-{web.worker}"
        self.directory = None if self.engine else Directory(web.base / folder, web.host, web.fetcher,
                                                            gallery="gallery" in getattr(web, "apps", ()))
        # (and finds posts here with ?q=, when nothing else searches: Directory.search)

    def stop(self):
        if self.directory:
            self.directory.close()

    def background(self, wait: bool = False):
        if self.engine:
            if wait:
                self.engine.check_all()
            return
        if wait:
            self.directory.sync()
        else:
            self.directory.sync_soon()

    def nav(self, acct, sess) -> list[str]:
        return [nav_link("/app/", "Home", "home"), nav_link("/app/notifications", "Notifications", "bell", acct.unseen)] + \
            ([nav_link("/app/everyone", "Everyone", "everyone")] if self.engine or self.directory else []) + \
            [nav_link("/app/articles", "Articles", "article")]

    def synced(self, acct):
        acct.unseen = acct.p.unseen()

    def settings(self, acct, sess):
        return [("posts", "Social", self._settings)]

    def _settings(self, acct: Account, sess: Session) -> str:
        """How my posts look where they say nothing, and the formatting my site draws."""
        lk = acct.p.post_look()
        return ("<h2>Posts</h2><form method=post action=/app/post-look class=look-settings>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/posts>"
                "<div class=look-fields>"
                f"<label>Collapsed in feeds {web_look.pick('collapse', COLLAPSE, web_look.COLLAPSE_NAMES, lk['microblog.collapse'] or '')}"
                "</label>"
                f"<label>Pictures {web_look.pick('fit', FITS, web_look.FIT_NAMES, lk['microblog.fit'] or '')}</label>"
                "<label>Articles <select name=articles>"
                f"<option value=in{'' if not lk['articles_in_posts'] else ' selected'}>Among posts</option>"
                f"<option value=apart{' selected' if not lk['articles_in_posts'] else ''}>Only in Articles</option>"
                "</select></label></div>"
                "<fieldset><legend>Feeds hold at least</legend><div class=look-fields>"
                f"<label>Posts <input type=number name=feed_posts min=1 max={FEED_SPAN_MOST['posts']} "
                f"value={lk['feed']['posts']}></label>"
                f"<label>Days <input type=number name=feed_days min=1 max={FEED_SPAN_MOST['days']} "
                f"value={lk['feed']['days']}></label></div></fieldset>"
                f"<fieldset><legend>Formatting</legend><div class=look-fields>{web_look.features_fields(lk['features_off'])}"
                "</div></fieldset><button>Save</button></form>" + self._reading_form(acct, sess)
                + self._top_form(acct, sess) + self._order_form(acct, sess))

    @staticmethod
    def _reading_form(acct: Account, sess: Session) -> str:
        """How I like to read (layer 1 of C.H.2, this device), over what each post says."""
        cur = acct.p.reader_look().get("microblog.collapse", "")
        opts = "".join(f"<option value='{v}'{' selected' if v == cur else ''}>{n}</option>"
                       for v, n in (("", "As each post says"), ("always", "Collapsed"), ("never", "Whole")))
        return (f"<h2 id=reading>Reading</h2><form method=post action=/app/reader-look class=look-settings>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/posts#reading>"
                f"<label>Long posts <select name=collapse>{opts}</select></label><button>Save</button></form>")

    def _top_form(self, acct: Account, sess: Session) -> str:
        """My site's Top section: a weight per axis a site can rank by (design C.RK); all zero: none."""
        w = acct.p.site_rank()
        fields = "".join(f"<label>{_e(rank.AXES[name].label)} <input type=number name=w_{name} min=-1 max=1 "
                         f"step=0.1 value='{w.get(name, 0):g}'></label>" for name in rank.SITE_AXES)
        return (f"<h2 id=top>Top</h2><form method=post action=/app/site-rank class=look-settings>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/posts#top>"
                f"<div class=look-fields>{fields}</div><button>Save</button></form>")

    def _order_form(self, acct: Account, sess: Session) -> str:
        """Home's own order: a weight per axis (design C.RK), on this device."""
        w = acct.p.home_order()["weights"]
        fields = "".join(f"<label>{_e(ax.label)} <input type=number name=w_{name} min=-1 max=1 step=0.1 "
                         f"value='{w.get(name, 0):g}'></label>" for name, ax in rank.AXES.items())
        return (f"<h2 id=order>Home order</h2><form method=post action=/app/home-order class=look-settings>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/settings/posts#order>"
                f"<input type=hidden name=custom value=1><div class=look-fields>{fields}</div><button>Save</button></form>")

    def _order_bar(self, acct: Account, sess: Session, everyone: bool = False) -> str:
        """A feed's order: what it is, and a menu of the presets (Home's: and my own weights)."""
        cur = (acct.p.everyone_order() if everyone else acct.p.home_order())["preset"]
        presets = rank.PRESETS
        label = presets[cur][0] if cur in presets else "Custom"
        action, back = ("everyone-order", "/app/everyone") if everyone else ("home-order", "/app/")
        return (f"<details class=order><summary>{ICON['sort']}<span>{_e(label)}</span></summary><div class=order-menu>"
                + "".join(button(sess, action, _e(text), back, cls="quiet on" if name == cur else "quiet",
                                 preset=name) for name, (text, _) in presets.items())
                + ("" if everyone else
                   f"<a href=/app/settings/posts#order{' class=on' if cur == 'custom' else ''}>Custom…</a>")
                + "</div></details>")

    def _head(self, acct: Account, sess: Session, on: str, q: str = "", order: bool = False, new: str = "") -> str:
        """The posts' tools atop each of their views (their views themselves: the menu's), as the
        gallery's and chat's: search (Everyone's), the order (Home's, Everyone's), `new`
        (Articles: Write), Settings."""
        agg = getattr(acct.p.app, "aggregator", None) or {}
        find = search_tool("/app/everyone", q, "Search posts") if agg.get("search") or self.directory else ""
        return view_head([], on, find + (self._order_bar(acct, sess, on == "everyone") if order else "")
                         + new + gear("posts"))

    @staticmethod
    def _weights(form: dict) -> dict[str, float]:
        weights = {}
        for k, v in form.items():
            if k.startswith("w_") and v.strip():
                try:
                    weights[k[2:]] = float(v)
                except ValueError:
                    raise ValueError(f"a weight is a number from -1 to 1 ({k[2:]})") from None
        return weights

    def _home_order(self, p, form: dict):
        if not form.get("custom"):
            return p.set_home_order(preset=form.get("preset", ""))
        return p.set_home_order(weights=self._weights(form))

    def page(self, parts, arg, acct, sess, query):
        route, page = "/".join(parts), self.web._page
        if route == "":
            return page(sess, "Home", acct.run(self._home, acct, sess, query))
        if route == "notifications":
            return page(sess, "Notifications", acct.run(self._notifications, acct, sess, query))
        if route == "elsewhere":
            return page(sess, "From elsewhere", acct.run(self._elsewhere, acct, sess))
        if route == "write":
            return page(sess, "Article", acct.run(self._write, acct, sess, query))
        if route == "articles":
            return page(sess, "Articles", acct.run(self._articles, acct, sess, query))
        if route == "link":
            return page(sess, "Link", acct.run(self._link, acct, sess, query))
        if parts[0] == "edit" and arg:
            return page(sess, "Edit", acct.run(self._edit_form, acct, sess, arg, query))
        if parts[0] == "post" and arg:
            if acct.run(self._section_of, acct, arg) == "gallery":  # (a picture post, from a tag's page)
                return 303, {"Location": "/app/gallery/p/" + urllib.parse.quote(arg)}, b""
            return page(sess, "Post", acct.run(self._thread, acct, sess, arg))
        if parts[0] == "emoji" and arg:
            return page(sess, "React", acct.run(self._emoji, acct, sess, arg, query))
        if parts[0] == "quote" and arg:
            return page(sess, "Quote", acct.run(self._quote, acct, sess, arg))
        if parts[0] == "label" and arg:
            return page(sess, "Label", acct.run(self._label_form, acct, sess, arg, query))
        if parts[0] == "report" and arg:
            return page(sess, "Report", acct.run(self._report_form, acct, sess, arg, query))
        if parts[0] == "media" and arg:
            return acct.run(self._media, acct, arg)
        if route in ("circles", "spaces"):
            return page(sess, "Circles and squares", acct.run(self._circles, acct, sess))
        if parts[0] == "square" and arg.endswith("/people"):
            return page(sess, "Square", acct.run(self._square_people, acct, sess, arg[:-len("/people")]))
        if parts[0] == "square" and arg:
            return page(sess, "Square", acct.run(self._square, acct, sess, arg, query))
        if parts[0] == "circle" and arg.endswith("/members"):
            return page(sess, "Members", acct.run(self._members, acct, sess, arg[:-len("/members")]))
        if parts[0] == "circle" and arg:
            return page(sess, "Circle", acct.run(self._circle, acct, sess, arg, query))
        if route == "everyone" and (self.engine or self.directory):
            return page(sess, "Everyone", acct.run(self._everyone, acct, sess, query))
        if parts[0] == "people" and arg:
            return page(sess, "People", acct.run(self._person, acct, sess, arg, query))
        return None

    def actions(self, acct, sess, form, files):
        p = lambda: acct.p
        return {
            "post": (lambda: self._do_post(acct, form, files), "Posted."),
            "article": (lambda: self._do_article(acct, form, files), None),
            "react": (lambda: self._react(acct, form), None),
            "repost": (lambda: p().repost(form["id"], True), None),
            "unrepost": (lambda: p().repost(form["id"], False), None),
            "delete": (lambda: p().delete(form["id"]), "Deleted."),
            "edit": (lambda: self._do_edit(acct, form), "Saved."),
            "reader-look": (lambda: web_look.set_reader(p(), "microblog.collapse", form.get("collapse") or None), "Saved."),
            "present": (lambda: self._present(acct, form), "Saved."),
            "post-look": (lambda: p().set_post_look(form.get("collapse") or None, form.get("fit") or None,
                                                    web_look.features_off(form),
                                                    {"in": True, "apart": False}.get(form.get("articles", "")),
                                                    _whole(form.get("feed_posts")), _whole(form.get("feed_days"))) and None,
                          "Saved."),
            "home-order": (lambda: self._home_order(p(), form) and None, None),
            "everyone-order": (lambda: p().set_everyone_order(form.get("preset", "")) and None, None),
            "site-rank": (lambda: [p().set_site_rank(self._weights(form)), None][1], "Saved."),
            "mute": (lambda: p().mute(form["identity"], form.get("on") != "0"), None),
            "label": (lambda: p().label(form["subject"], form.get("value", ""), form.get("on") != "0",
                                        form.get("note") or None), None),
            "report": (lambda: p().report(form["subject"], form.get("reason", ""), form.get("note") or None),
                       "Reported."),
            "fedi-show": (lambda: p().show_fediverse(form["id"], form["item"]) and None, "Shown on your site."),
            "fedi-hide": (lambda: p().hide_fediverse(form["remote"]), "No longer on your site."),
            "fedi-hide-item": (lambda: p().hide_fediverse_item(form["item"], form.get("id") or None,
                                                               form.get("author") == "1", form.get("app") != "1"),
                               "Hidden."),
            "fedi-unhide": (lambda: p().unhide_fediverse(form["key"]), "Shown again."),
            "hide-reply": (lambda: p().hide_reply(form["id"], form.get("on") != "0", form.get("app") != "1"),
                           "Hidden." if form.get("on") != "0" else "Shown again."),
            "elsewhere": (lambda: self._elsewhere_post(acct, form), "Posted."),
            **circle_actions(acct, form),
            **square_actions(acct, form),
            "circles/hide": (lambda: p().circle_hide(form["id"], form.get("on") != "0"),
                             "Hidden for the circle." if form.get("on") != "0" else "Shown again."),
        }

    def acted(self, route, form, acct):
        if acct.identity:  # (so Everyone shows it soon)
            if self.engine:
                self.engine.hint(_iid(acct.identity))
            elif self.directory:
                self.directory.sync_soon(_iid(acct.identity))

    # --- actions (on the account's thread) ----------------------------------------------------

    def _do_post(self, acct: Account, form: dict, files: list):
        from coulomb.media import IMAGE_MAX, IMAGES_PER_POST, sniff

        text = _text(form, "text")
        images = [f for f in files if f[0] == "images"]
        link = (form.get("link") or "").strip() if form.get("link_on") == "1" else ""
        link_as = form.get("link_as") or "quote"
        if form.get("link_on") == "1" and not link:
            raise ValueError("the link's address first (or untick Link)")
        if not text.strip() and not images and not (link and link_as == "quote"):
            raise ValueError("write something first")
        if len(images) > IMAGES_PER_POST:
            raise ValueError(f"at most {IMAGES_PER_POST} images per post")
        for _, fname, data in images:
            if sniff(data) is None or len(data) > IMAGE_MAX:
                raise ValueError(f"{fname}: only PNG, JPEG, GIF and WebP images up to "
                                 f"{IMAGE_MAX // (1024 * 1024)} MB")
        alts = pics_alts(form, len(images))
        looks = web_look.image_looks(form, len(images), feed=True)
        acct.p.post(text, form.get("reply_to") or None, form.get("quote") or None,
                    [{"data": base64.b64encode(d).decode(), "alt": a, **({"look": lk} if lk else {})}
                     for (_, _, d), a, lk in zip(images, alts, looks, strict=True)],
                    circle=form.get("circle") or None, hints=web_look.feed_hints(form) or None,
                    link=link or None, link_as=link_as, square=form.get("square") or None,
                    webmentions=webmentions_chosen(form))

    def _images(self, files: list, most: int) -> list:
        from coulomb.media import IMAGE_MAX, sniff

        images = [f for f in files if f[0] == "images"]
        if len(images) > most:
            raise ValueError(f"at most {most} images")
        for _, fname, data in images:
            if sniff(data) is None or len(data) > IMAGE_MAX:
                raise ValueError(f"{fname}: only PNG, JPEG, GIF and WebP images up to "
                                 f"{IMAGE_MAX // (1024 * 1024)} MB")
        return images

    def _do_article(self, acct: Account, form: dict, files: list):
        from coulomb.media import ARTICLE_IMAGES

        title, text = " ".join(form.get("title", "").split()), _text(form, "text")
        if not title or not text.strip():
            raise ValueError("an article needs a title and some text")
        images = self._images(files, ARTICLE_IMAGES)
        alts, looks = pics_alts(form, len(images)), web_look.image_looks(form, len(images), feed=True)
        circle = form.get("circle") or None
        if circle is not None and not re.fullmatch(r"[0-9a-f]{1,64}", circle):
            raise ValueError("not a circle")
        eid = acct.p.article(title, text, [{"data": base64.b64encode(d).decode(), "alt": a, **({"look": lk} if lk else {})}
                                           for (_, _, d), a, lk in zip(images, alts, looks, strict=True)],
                             web_look.feed_hints(form) or None, circle=circle, square=form.get("square") or None,
                             webmentions=webmentions_chosen(form))
        return {"go": "/app/post/" + urllib.parse.quote(eid), "flash": "Published."}

    def _do_edit(self, acct: Account, form: dict):
        c = acct.p.view(["post", form["id"]])["focus"]
        if not c or c.get("state") != "ok" or not c.get("mine") or c.get("kind") == "repost":
            raise ValueError("not a post of yours")
        n = len(c.get("embeds") or [])
        title = " ".join(form.get("title", "").split()) if c.get("kind") == "article" else None
        acct.p.edit_post(form["id"], _text(form, "text"), web_look.feed_hints(form, c.get("hints")),
                         web_look.image_looks(form, n, feed=True) if n else None, title,
                         webmentions=webmentions_chosen(form))

    def _react(self, acct: Account, form: dict):
        key, on = _reaction(form), form.get("on") == "1"
        acct.p.react(form["id"], key, on)
        if on:  # (first in the picker next time)
            acct.recent = [key, *(k for k in acct.recent if k != key)][:RECENT]

    def _emoji(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        """The whole emoji set to react with: by group, or searched by name,
        in a skin tone. Its bar reacts with the text typed, as the ☺+ one."""
        from microblog import emoji

        back = _back(query)
        g = emoji.group(query.get("g", ""))
        q = query.get("q", "").strip()[:60]
        tone = int(query["tone"]) if query.get("tone", "").isdigit() and int(query["tone"]) < 6 else 0

        def url(**kw):
            args = {"back": back, "g": g["slug"], "q": q, "tone": str(tone), **kw}
            return f"/app/emoji/{urllib.parse.quote(eid)}?" + urllib.parse.urlencode({k: v for k, v in args.items() if v})

        v = acct.p.view(["post", eid])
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
            recent = (f"<h3>Recently used</h3><form method=post action=/app/react class=emoji-grid>{hidden}"
                      f"{grid((k, emoji.NAMES.get(k, k)) for k in acct.recent)}</form>")
        title = f"Results for “{_e(q)}”" if q else _e(g["label"])
        return ((f"<div class=quote>{self._card(v['focus'], sess, back, nested=True, acct=acct)}</div>"
                 if v["focus"] else "")
                # one bar: emoji matching what's typed show as you type (emoji.js), Enter reacts with the text
                + f"<form method=post action=/app/react class='custom bar-form' data-grid=pickgrid data-tone={tone}>"
                f"{hidden}<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"autofocus placeholder='Search emoji' aria-label='Search emoji'><button>React</button><div class='candidates big' data-limit=240></div></form>"
                f"<noscript><form method=get action='/app/emoji/{_e(urllib.parse.quote(eid))}' class=search>"
                f"<input type=hidden name=back value='{_e(back)}'><input type=hidden name=tone value={tone}>"
                f"<input name=q value='{_e(q)}' placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>Search</button></form></noscript>"
                f"<div id=pickgrid><nav class=tabs>{tabs}<span class=tones>{tones}</span></nav>{recent}<h3>{title}</h3>"
                + (f"<form method=post action=/app/react class=emoji-grid>{hidden}{grid(shown)}</form>" if shown
                   else "<p class=muted>No emoji by that name.</p>")
                + "</div>")

    # --- pages (each runs on the account's thread) ------------------------------------------

    def _home(self, acct: Account, sess: Session, query: dict) -> str:
        p = acct.p
        before = query.get("before", "")
        if before and not re.fullmatch(r"[0-9a-f]+", before):
            before = ""
        v = p.view(["home", before] if before else ["home"])
        here = f"/app/?before={before}" if before else "/app/"
        cards = self._feed(v, sess, here, acct)
        pager = _pager("/app/", bool(before), v["older"][1] if v["older"] else None)
        if before:  # (an older page: just the posts)
            return (cards or "<p class=muted>No older posts.</p>") + pager
        status = ""
        if acct.sync_error:
            status = f"<p class=err>Last refresh: {_e(acct.sync_error)}</p>"
        st = p.status()
        if st.get("pending") and any(r.get("error") for r in st.get("destinations", [])):
            status += f"<p class=err>{_e(st['summary'])}</p>"
        # (refreshing: its tab tapped again; when it last was: the tab held down. app.js)
        return (self._head(acct, sess, "home", order=True) + status + self._compose(sess, "/app/")
                + (cards or "<p class=muted>Nothing yet: post something, or follow people (People).</p>") + pager)

    def _articles(self, acct: Account, sess: Session, query: dict) -> str:
        """Everyone's articles (mine and those I follow), newest first, and writing one."""
        before = query.get("before", "")
        if before and not re.fullmatch(r"[0-9a-f]+", before):
            before = ""
        v = acct.p.view(["articles", before] if before else ["articles"])
        here = f"/app/articles?before={before}" if before else "/app/articles"
        cards = self._feed(v, sess, here, acct)
        pager = (f"<nav class=pager><span></span><span><a href='/app/articles?before={v['older'][1]}'>older →</a>"
                 "</span></nav>" if v["older"] else "")
        if before:
            return (cards or "<p class=muted>No older articles.</p>") + pager
        return (self._head(acct, sess, "articles", new=new_tool("/app/write", "Write"))
                + (cards or "<p class=muted>No articles yet.</p>") + pager)

    # --- posts about a page elsewhere (design C.LK) ---------------------------------------------

    def _link(self, acct: Account, sess: Session, query: dict) -> str:
        """A page elsewhere: its card, posts about it (by people followed, or everyone), and a
        box to post about it."""
        from microblog.syndication import canonical_url

        url = canonical_url(query.get("u", ""))
        if url is None:
            return "<p class=muted>That isn't a page's address.</p>"
        app, q = acct.p.app, urllib.parse.quote(url, safe="")
        circle = query.get("circle", "")
        if circle:  # (a circle's posts on it, and a box to post about it there: nothing leaves the circle)
            if not self._mine(acct, circle):
                return "<p class=err>Not a circle of yours.</p>"
            here = f"/app/link?u={q}&circle={circle}"
            got = acct.p.about_link(url, circle=circle, n=PAGE)
            card = next(((c.get("web") or {}).get("card") for c in got if (c.get("web") or {}).get("card")), None)
            head = render.link_card_html({"rel": "", "url": url, **({"card": card} if card else {})}, render.Links())
            name = next((c["name"] for c in acct.p.circles() if c["id"] == circle), "")
            cards = "".join(self._card(c, sess, here, acct=acct) for c in got)
            return (head + f"<p class=muted>Posts about it in <a href='/app/circle/{circle}'>🔒 {_e(name)}</a></p>"
                    + self._compose(sess, here, placeholder=f"What do you think of it? (to {name})", link=url,
                                    circle=circle, text=query.get("t", "")[:5000], link_as=query.get("as", ""))
                    + (cards or "<p class=muted>No posts about it in this circle yet.</p>"))
        here = f"/app/link?u={q}"
        can_all = bool(self.directory or (app.aggregator or {}).get("query"))
        everyone = can_all and query.get("all") == "1"
        if everyone and self.directory:
            got = app.with_mine(self.directory.about_link(url, *self._viewer(acct), PAGE))
        else:
            got = app.about_link(url, PAGE, everyone=everyone)
        # (in the order of the feed it's like: Home's for those I follow, Everyone's for everyone's)
        got = app.ranked_cards(got, (acct.p.everyone_order() if everyone else acct.p.home_order())["weights"])
        card = next(((c.get("web") or {}).get("card") for c in got if (c.get("web") or {}).get("card")), None)
        head = render.link_card_html({"rel": "", "url": url, **({"card": card} if card else {})}, render.Links())
        tabs = ""
        if can_all:
            tabs = ("<nav class=tabs>" + "".join(
                f"<a href='{here}{x}'{' class=on aria-current=page' if on else ''}>{label}</a>"
                for x, label, on in (("", "People you follow", not everyone), ("&all=1", "Everyone", everyone)))
                + "</nav>")
        cards = "".join(self._card(c, sess, here + ("&all=1" if everyone else ""), acct=acct) for c in got)
        shared = (f"&t={urllib.parse.quote(query['t'][:5000], safe='')}" if query.get("t") else "") + \
            ("&as=reply" if query.get("as") == "reply" else "")
        spaces = [c for c in acct.p.circles() if c["status"] == "in"]
        to_circles = ("<p class=muted>Or in a circle: " + ", ".join(  # (what was shared goes along)
            f"<a href='{here}&circle={_e(c['id'])}{shared}'>🔒 {_e(c['name'])}</a>" for c in spaces) + "</p>"
            if spaces else "")
        return (head + self._compose(sess, here, placeholder="What do you think of it?", link=url,
                                     text=query.get("t", "")[:5000], link_as=query.get("as", "")) + to_circles + tabs
                + (cards or "<p class=muted>No posts about it yet.</p>"))

    # --- from elsewhere: other sites, by webmention (design C.AP) --------------------------------

    def _elsewhere_post(self, acct: Account, form: dict):
        what, url = form.get("what", ""), (form.get("url") or "").strip()
        if what not in ("reply", "repost"):  # (no like: coulomb has reactions, which don't carry over to the web)
            raise ValueError("reply or repost")
        if what == "reply" and not _text(form, "text").strip():
            raise ValueError("write something first")
        acct.p.post_elsewhere(what, url, _text(form, "text") if what == "reply" else "",
                              webmentions=webmentions_chosen(form))

    def _item_html(self, x: dict, sess: Session, here: str, mine_post: str = "") -> str:
        """One reply, like, repost or mention from elsewhere, with what I can do with it."""
        who = x["author"].get("name") or "someone"
        name = (f"<a href='{_e(x['author']['url'])}' rel=nofollow>{_e(who)}</a>" if x["author"].get("url")
                else _e(who))
        what = {"reply": "replied", "like": "liked", "repost": "reposted", "mention": "mentioned",
                "bookmark": "bookmarked"}.get(x["kind"], x["kind"])
        target = ""
        if not mine_post:
            m = re.search(r"/post/(c1o[0-9a-z]+)\.html$", x["target"])
            target = (f" <a href='/app/post/{urllib.parse.quote(m.group(1))}'>your post</a>" if m
                      else f" <a href='{_e(x['target'])}' rel=nofollow>{_e(render.short_url(x['target']))}</a>")
        text = f"<div class=text>{render.render_text(x['text'], None)}</div>" if x.get("text") else ""
        acts = [f"<a href='{_e(x['url'])}' rel='nofollow noopener noreferrer'>original</a>"]
        if x.get("hidden"):  # (on my post's page: hidden ones show as a line, to unhide)
            key = x["hidden"]
            return (f"<section class='note elsewhere hidden'><p class=muted>Hidden: {name} {what}</p>"
                    f"<div class=acts>{button(sess, 'fedi-unhide', 'Unhide', here, key=key)}</div></section>")
        if mine_post and x["kind"] == "reply":
            acts.append(button(sess, "fedi-hide", "Take off my site", here, remote=x["shown"]) if x.get("shown")
                        else button(sess, "fedi-show", "Show on my site", here, id=mine_post, item=x["id"]))
        acts.append(button(sess, "fedi-hide-item", "Hide", here, item=x["id"], id=mine_post,
                           tip="Out of the app and off your site (others can see that you hid it)"))
        acts.append(button(sess, "fedi-hide-item", "Hide in my app only", here, item=x["id"], id=mine_post,
                           app="1"))
        if x["author"].get("url"):
            acts.append(button(sess, "fedi-hide-item", "Hide everything from them", here, item=x["id"], id=mine_post,
                               author="1", confirm=f"Hide everything from {who}?"))
        if x["kind"] in ("reply", "mention"):
            acts.append(button(sess, "elsewhere", "Repost", here, what="repost", url=x["url"],
                               tip="A post on your site that reposts this page"))
            acts.append(f"<details class=inline><summary>Reply</summary>{self._elsewhere_form(sess, here, x['url'])}"
                        "</details>")
        when = f" <span class=muted>{stamp(x['at'])}</span>" if x.get("at") else ""
        return (f"<section class='note elsewhere'><p>{name} {what}{target}{when}</p>{text}"
                f"<div class=acts>{' '.join(acts)}</div></section>")

    def _elsewhere_form(self, sess: Session, back: str, url: str = "") -> str:
        """Reply to or repost a post elsewhere (on another site) by its address."""
        fixed = f"<input type=hidden name=url value='{_e(url)}'><input type=hidden name=what value=reply>" if url else (
            "<label>Its address <input name=url required placeholder=https://…></label>"
            "<label>What <select name=what><option value=reply>Reply</option>"
            "<option value=repost>Repost</option></select></label>")
        return (f"<form method=post action=/app/elsewhere class=compose>{csrf(sess)}"
                f"<input type=hidden name=back value='{_e(back)}'>{fixed}"
                "<textarea name=text data-mention rows=2 maxlength=5000 aria-label='Your reply (a repost needs none)' placeholder='Your reply (a repost needs none)'>"
                f"</textarea><div class=compose-bar>{webmention_box(True)}<button>Post</button></div></form>")

    def _elsewhere(self, acct: Account, sess: Session) -> str:
        """Everything that came back from elsewhere, newest first, and a way to answer anything."""
        s = acct.p.app.settings()["syndication"]
        if not s.get("feed"):
            intro = ("<p class=muted>Replies, likes, reposts and mentions from other sites show here once you choose to "
                     "read them under <a href='/app/settings/profile'>Open web</a>.</p>")
            items = []
        else:
            intro = ""
            items = acct.p.fediverse(50)
        here = "/app/elsewhere"
        body = "".join(self._item_html(x, sess, here) for x in items) or (
            "" if intro else "<p class=muted>Nothing yet.</p>")
        hidden = acct.p.fediverse_hidden()
        rows = "".join(f"<tr><td>{'Everything from ' if h['who'] else ''}<a href='{_e(h['key'])}' rel=nofollow>"
                       f"{_e(render.short_url(h['key']))}</a>{'' if h['public'] else ' (in your app only)'}</td>"
                       f"<td>{button(sess, 'fedi-unhide', 'Unhide', here, key=h['key'])}</td></tr>" for h in hidden)
        return (intro + body + "<h2>Reply to or repost a post elsewhere</h2>"
                + self._elsewhere_form(sess, here)
                + (f"<h2>Hidden</h2><table>{rows}</table>" if rows else ""))

    def _notifications(self, acct: Account, sess: Session, query: dict) -> str:
        before = query.get("before", "")
        if before and not re.fullmatch(r"\d+-[0-9a-f]+", before):
            before = ""
        v = acct.p.view(["notifications", before] if before else ["notifications"])
        if not before:
            acct.unseen = 0
        here = "/app/notifications" + (f"?before={before}" if before else "")
        out = []
        for x in v["notes"]:
            who = f"<a href='/app/people/{urllib.parse.quote(x['identity'])}'>{_e(x['name'])}</a>"
            what = render.NOTE[x["kind"]] + (f" {_e(x['key'])}" if x["key"] else "")
            card = ""
            if x["card"] is not None:
                nested = x["kind"] not in ("reply", "quote", "mention")
                card = self._card(x["card"], sess, here, nested=nested, acct=acct)
                if nested:
                    card = f"<div class=quote>{card}</div>"
            out.append(f"<section class=note><p>{who} {what} <span class=muted>{stamp(x['created'], 'ago')}</span></p>"
                       f"{card}</section>")
        pager = (f"<nav class=pager><span></span><span><a href='/app/notifications?before={v['older'][1]}'>"
                 "older →</a></span></nav>" if v["older"] else "")
        elsewhere = ""
        if not before and acct.p.app.settings()["syndication"].get("feed"):
            try:
                got = acct.p.fediverse(5)
            except Exception:  # noqa: BLE001 -- the receiver is someone else's service: never fail the page
                got = []
            if got:
                elsewhere = ("<h2>From elsewhere</h2>" + "".join(self._item_html(x, sess, here) for x in got)
                             + "<p><a href='/app/elsewhere'>All from elsewhere →</a></p><h2>Here</h2>")
        body = elsewhere + ("".join(out) + pager or "<p class=muted>Nothing yet.</p>")
        return body if before else self._head(acct, sess, "notifications") + body

    def _edit_form(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        c = acct.p.view(["post", eid])["focus"]
        if not c or c.get("state") != "ok" or not c.get("mine") or c.get("kind") == "repost":
            return "<p class=err>Not a post of yours.</p>"
        back = _back(query) if query.get("back") else "/app/post/" + urllib.parse.quote(eid)
        links = Links(self, sess, back, acct)
        embeds = c.get("embeds") or []
        article = c.get("kind") == "article"
        pics = web_look.edit_images(embeds, [{k: e[k] for k in ("fit", "focus", "role") if e.get(k)} for e in embeds],
                                    lambda i, e: render._img(c, e, {}, links) or f"<i>{_e(e.get('alt') or '')}</i>",
                                    feed=True, place=article)
        title = (f"<input name=title class=title maxlength={TITLE_MAX} required aria-label=Title "
                 f"value='{_e(c.get('title') or '')}'>" if article else "")
        wm = webmention_box(acct.p.app.webmentions_for(parse_object(eid)))
        return (f"<form method=post action=/app/edit class=compose>{csrf(sess)}"
                f"<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=back value='{_e(back)}'>"
                f"{title}<textarea name=text data-mention rows={16 if article else 5} maxlength={ARTICLE_MAX if article else 5000} "
                f"autofocus>{_e(c.get('text') or '')}</textarea>"
                f"{web_look.feed_fields(c.get('hints'), folded=False, kind=not article)}{pics}"
                f"<div class=compose-bar>{'' if c.get('circle') else wm}{_preview_for(article)}<button>Save</button> "
                f"<a href='{_e(back)}'>Cancel</a></div></form>")

    def _write(self, acct: Account, sess: Session, query: dict) -> str:
        """An article: a title, long text, its pictures (each placed in the text, or after it)."""
        from coulomb.media import ARTICLE_IMAGES

        circle = query.get("circle", "")
        circle = circle if re.fullmatch(r"[0-9a-f]{1,64}", circle) else ""
        square = query.get("square", "")
        square = square if SQUARE_ID.fullmatch(square) else ""
        back = f"/app/circle/{circle}" if circle else f"/app/square/{square}" if square else "/app/"
        hidden = (f"<input type=hidden name=circle value='{circle}'>" if circle else
                  f"<input type=hidden name=square value='{_e(square)}'>" if square else "")
        return (f"<h2>Article</h2><form method=post action=/app/article enctype=multipart/form-data "
                f"class='compose article' data-outbox>{csrf(sess)}<input type=hidden name=back value='{back}'>{hidden}"
                f"<input name=title class=title maxlength={TITLE_MAX} required placeholder=Title aria-label=Title>"
                f"<textarea name=text data-mention rows=16 maxlength={ARTICLE_MAX} aria-label=Text></textarea>"
                f"{pics_list()}{web_look.image_template(feed=True, place=True)}{web_look.feed_fields(kind=False)}"
                f"<div class=compose-bar>{pics_button(most=ARTICLE_IMAGES)}{'' if circle else self._wm_box(sess)}"
                f"{_preview_for(True)}"
                f"<a href='{back}'>Cancel</a><button>Publish</button></div></form>")

    def _compose(self, sess: Session, back: str, reply_to: str = "", quote: str = "",
                 placeholder: str = "What's happening?", circle: str = "", link: str = "", text: str = "",
                 square: str = "", link_as: str = "quote") -> str:
        """`circle`: posts go to that circle; `square`: to that square; `link`: a post about that page
        (Link ticked), quoting it or replying to it (`link_as`); `text`: in the box to start with
        (what was shared with it)."""
        about = not (reply_to or quote)  # (a link post is about its page alone; in a circle, kept in it)
        hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>"
                         for k, v in (("reply_to", reply_to), ("quote", quote), ("back", back), ("circle", circle),
                                      ("square", square))
                         if v)
        return (f"<form method=post action=/app/post enctype=multipart/form-data class=compose id=compose data-outbox>"
                f"{csrf(sess)}{hidden}"
                f"<textarea name=text data-mention rows=3 maxlength=5000 aria-label=\"{_e(placeholder)}\" placeholder=\"{_e(placeholder)}\">{_e(text)}</textarea>"
                f"{link_fields(link, link_as) if about else ''}"
                f"{pics_list()}{web_look.image_template(feed=True)}{'' if reply_to else web_look.feed_fields()}"
                f"<div class=compose-bar>{pics_button()}{link_button(bool(link)) if about else ''}"
                + ("" if reply_to else f"<a class='add-pics write' href='/app/write"
                   f"{'?circle=' + _e(circle) if circle else '?square=' + _e(square) if square else ''}'>"
                   f"{ICON['article']}<span>Article</span></a>")
                + f"{'' if circle else self._wm_box(sess)}{preview_button(True)}"
                f"<button>{'Reply' if reply_to else 'Post'}</button></div></form>")

    def _wm_box(self, sess: Session) -> str:
        acct = self.web.accounts.get(sess.name)
        try:
            on = acct is not None and acct.p.app.webmentions_for()
        except Exception:  # noqa: BLE001 -- (an account whose app isn't here: the box unticked)
            on = False
        return webmention_box(bool(on))

    def _card(self, c: dict, sess: Session, back: str, nested: bool = False, acct: Account | None = None) -> str:
        if acct is not None and acct.p.hidden is not None and _unhidden({"cards": [c]}, acct.p.hidden)["cards"] == []:
            return ""  # (this server doesn't carry it: coulomb.moderation)
        return render.card_html(c, Links(self, sess, back, acct), nested)

    def _feed(self, v: dict, sess: Session, here: str, acct: Account) -> str:
        """A view's posts, each with its replies under it (its "threads")."""
        threads = v.get("threads")
        if threads is None:
            threads = [{"card": c, "replies": [], "rest": 0} for c in v["cards"]]
        links, tree_links = Links(self, sess, here, acct), Links(self, sess, here, acct, thread=True)
        out = []
        for t in threads:
            card = self._card(t["card"], sess, here, acct=acct)
            if card:
                out.append(render.thread_html(t, links, tree_links, card))
        return "".join(out)

    def _viewer(self, acct: Account) -> tuple[bytes, set]:
        return _iid(acct.identity), acct.p.app.muted()

    @staticmethod
    def _section_of(acct: Account, eid: str) -> str | None:
        """The part that draws a record the feed's lists hold (microblog.views.OTHER_PAGES), if not the feed."""
        from microblog.views import OTHER_PAGES

        try:
            e = acct.p.app.store.entity(parse_object(eid))
        except ValueError:
            return None
        other = OTHER_PAGES.get(((e.record or {}) if e is not None else {}).get("type"))
        return other[0] if other else None

    @staticmethod
    def _present(acct: Account, form: dict):
        """How a post shows on my pages (a presentation record, C.H.2's layer 2)."""
        p = acct.p
        h = {k: v for k, v in p.presentation(form["id"]).items() if k not in ("microblog.collapse", "feature")}
        if form.get("collapse") in COLLAPSE:
            h["microblog.collapse"] = form["collapse"]
        if form.get("feature") == "1":
            h["feature"] = True
        p.present(form["id"], h or None)

    @staticmethod
    def _present_form(acct: Account, sess: Session, eid: str, here: str, mine: bool) -> str:
        cur = acct.p.presentation(eid)
        col = cur.get("microblog.collapse", "")
        opts = "".join(f"<option value='{v}'{' selected' if v == col else ''}>{n}</option>"
                       for v, n in (("", "As written"), ("always", "Collapsed"), ("never", "Whole")))
        feature = (f"<label><input type=checkbox name=feature value=1{' checked' if cur.get('feature') else ''}> "
                   "Featured</label>") if mine else ""
        return (f"<details class=present{' open' if cur else ''}><summary>Display on my site</summary>"
                f"<form method=post action=/app/present class=look-settings>{csrf(sess)}"
                f"<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<label>Long text <select name=collapse>{opts}</select></label>{feature}<button>Save</button>"
                "</form></details>")

    def _thread(self, acct: Account, sess: Session, eid: str) -> str:
        app = acct.p.app
        got = False  # (what my post got from elsewhere: read first, so replies deleted there are gone below)
        try:
            mine = owner_of(parse_object(eid)) == app.me
        except ValueError:
            mine = False
        if mine and app.settings()["syndication"].get("feed"):
            try:
                got = acct.p.fediverse_of(eid)
            except Exception:  # noqa: BLE001 -- the receiver is someone else's service: never fail the page
                got = None
        v = acct.p.view(["post", eid])
        if (v["focus"] or {}).get("state") != "ok":  # (someone not followed: the directory may hold it)
            other = app.with_my_replies(app.with_mine(self.directory.thread(eid, *self._viewer(acct)))) \
                if self.directory else {"focus": None}
            if (other["focus"] or {}).get("state") == "ok":
                v = other
                v["more"] = app.more_replies(parse_object(eid), _tree_ids(v["tree"]), app.muted())
            elif app.aggregator:  # (or an aggregator points to it)
                c = app.stranger_card(parse_object(eid))
                if c is not None:
                    v = {**v, "focus": c, "more": app.more_replies(parse_object(eid), (), app.muted())}
        if acct.p.hidden is not None:  # (whichever reader it came from)
            v = _unhidden(v, acct.p.hidden)
        here = "/app/post/" + urllib.parse.quote(eid)
        links = Links(self, sess, here, acct, thread=True)
        anc = "".join(render.card_html(c, links) for c in v["ancestors"])
        focus = render.card_html(v["focus"], Links(self, sess, here, acct), full=True) if v["focus"] else ""
        n = render.tree_size(v["tree"])
        tree = render.tree_html(v["tree"], links)
        elsewhere = ""
        if got:
            elsewhere = ("<section class='replies-section elsewhere'><h2 class=replies-head>From elsewhere</h2>"
                         + "".join(self._item_html(x, sess, here, eid) for x in reversed(got)) + "</section>")
        elif got is None:
            elsewhere = "<p class=muted>Replies from elsewhere can't be read just now.</p>"
        hidden_html = ""
        if v.get("hidden"):
            rows = "".join(
                f"<section class='note hidden'><p class=muted>Hidden"
                f"{'' if c.get('public', True) else ' in your app only'}: {_e(c.get('name') or 'someone')}"
                f"{': ' + _e((c.get('text') or '')[:80]) if c.get('text') else ''}</p><div class=acts>"
                f"{button(sess, 'hide-reply', 'Unhide', here, id=c['id'], on='0')}</div></section>"
                for c in v["hidden"] if c.get("state") == "ok")
            hidden_html = (f"<section class='replies-section hidden'><h2 class=replies-head>Hidden by you</h2>{rows}"
                           "</section>") if rows else ""
        if (v["focus"] or {}).get("state") == "ok":
            focus += self._present_form(acct, sess, eid, here, mine)
        return ((f"<div class=ancestors>{anc}</div>" if anc else "") + f"<div class=focus>{focus}</div>"
                + (self._compose(sess, here, reply_to=eid, placeholder="Write a reply")
                   if (v["focus"] or {}).get("state") == "ok" else "")
                + (f"<section class=replies-section><h2 class=replies-head>{render.plural(n, 'reply', 'replies')}"
                   f"</h2><div class=tree>{tree}</div></section>" if tree else "")
                + ("<section class='replies-section more'><h2 class=replies-head>From others</h2>"
                   + "".join(render.card_html(c, links) for c in v.get("more") or []) + "</section>"
                   if v.get("more") else "") + elsewhere + hidden_html)

    def _label_form(self, acct: Account, sess: Session, subject: str, query: dict) -> str:
        """My labels on a post (c1o…) or an account (c1i…): add one, withdraw one."""
        from coulomb.aggregate import DEFAULT_ACTIONS

        back = _back(query)
        here = f"/app/label/{urllib.parse.quote(subject)}?back={urllib.parse.quote(back)}"
        if subject.startswith("c1i"):
            app = acct.p.app
            shown = f"<p><a href='/app/people/{urllib.parse.quote(subject)}'>{_e(app.stranger_name(_iid(subject)))}</a></p>"
        else:
            focus = self._focus(acct, subject)
            shown = f"<div class=quote>{self._card(focus, sess, back, nested=True, acct=acct)}</div>" \
                if focus else ""
        mine = "".join(f"<li>{_e(x)} "
                       + button(sess, "label", "Withdraw", here, subject=subject, value=x, on="0") + "</li>"
                       for x in acct.p.my_labels(subject))
        values = "".join(f"<option value='{_e(x)}'>" for x in DEFAULT_ACTIONS)
        return (shown + (f"<ul class=labels>{mine}</ul>" if mine else "")
                + f"<form method=post action=/app/label>{csrf(sess)}"
                f"<input type=hidden name=subject value='{_e(subject)}'><input type=hidden name=back value='{_e(here)}'>"
                f"<label>Label <input name=value list=label-values maxlength=64 required></label>"
                f"<datalist id=label-values>{values}</datalist>"
                "<label>Note <input name=note maxlength=500></label><button>Label</button></form>")

    def _report_form(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        from coulomb.aggregate import REASONS

        focus = self._focus(acct, eid)
        card = self._card(focus, sess, "/app/", nested=True, acct=acct) if focus else ""
        out = f"<div class=quote>{card}</div>"
        mod = self.web.host.mod
        if mod is not None:  # (this server's moderators: coulomb.moderation)
            kinds = "".join(f"<option>{k}</option>" for k in mod.kinds if k != "appeal")
            out += (f"<h2>To this server</h2>{self.web.text.html('report')}"
                    f"<form method=post action=/app/reports/server>{csrf(sess)}"
                    f"<input type=hidden name=subject value='{_e(eid)}'>"
                    f"<input type=hidden name=back value='{_e(_back(query))}'>"
                    f"<label>Kind <select name=kind>{kinds}</select></label>"
                    "<label>What's wrong <textarea name=text rows=3 maxlength=2000 required></textarea></label>"
                    "<button>Report</button></form>")
        if acct.p.app.labelers():
            opts = "".join(f"<option>{r}</option>" for r in REASONS)
            out += (("<h2>To your labelers</h2>" if mod is not None else "")
                    + f"<form method=post action=/app/report>{csrf(sess)}"
                    f"<input type=hidden name=subject value='{_e(eid)}'>"
                    f"<input type=hidden name=back value='{_e(_back(query))}'>"
                    f"<label>Reason <select name=reason>{opts}</select></label>"
                    "<label>Note <input name=note maxlength=1000></label><button>Report</button></form>")
        return out

    def _quote(self, acct: Account, sess: Session, eid: str) -> str:
        focus = self._focus(acct, eid)
        return (self._compose(sess, "/app/", quote=eid, placeholder="Add a comment")
                + (f"<div class=quote>{self._card(focus, sess, '/app/', nested=True, acct=acct)}</div>"
                   if focus else ""))

    def _focus(self, acct: Account, eid: str) -> dict | None:
        """A post's card: the account's own, the directory's, or looked up through the aggregator."""
        if acct.p.hidden is not None and acct.p.hidden(parse_object(eid)):
            return None
        focus = acct.p.view(["post", eid])["focus"]
        if (focus or {}).get("state") == "ok":
            return focus
        if self.directory:
            other = acct.p.app.with_mine(self.directory.thread(eid, *self._viewer(acct))["focus"])
            if (other or {}).get("state") == "ok":
                return other
        elif acct.p.app.aggregator:
            return acct.p.app.stranger_card(parse_object(eid)) or focus
        return focus

    def _circles(self, acct: Account, sess: Session) -> str:
        """Every space: circles (closed), then squares (open, design C.SQ)."""
        return (self._head(acct, sess, "circles") + "<h2>Circles</h2>"
                "<p class=muted>Closed: only the people in a circle can read it.</p>"
                + circles_html(self.web, acct, sess) + "<h2>Squares</h2>"
                "<p class=muted>Open: anyone can read a square, and anyone who joins can post in it. "
                "Its team keeps it, and grows itself: moderators name moderators.</p>"
                + squares_html(acct, sess))

    def _square(self, acct: Account, sess: Session, arg: str, query: dict) -> str:
        """A square's threads, newest first, with what to post in it (design C.SQ); `<id>/tag/<t>`:
        its posts with a tag; `<id>/articles`: its articles (as a circle's)."""
        sid, _, rest = arg.partition("/")
        if not SQUARE_ID.fullmatch(sid):
            return "<p class=err>Not a square.</p>"
        sub: list = []
        if rest.startswith("tag/") and rest[4:]:
            sub = ["tag", urllib.parse.unquote(rest[4:])]
        elif rest == "articles":
            sub = ["articles"]
        elif rest:
            return "<p class=err>Not a page of this square.</p>"
        joined = sid in {s["id"] for s in acct.p.squares()}
        if not joined:  # (looked at, from a link: read here without joining)
            at = (query.get("at") or "").strip()
            try:
                ready = acct.p.peek_square(f"{at}#{sid}")["ready"] if at else bool(acct.p.square(sid)["ready"])
            except ValueError:
                return "<p class=err>Not a square you're in.</p>"
            if not ready:
                _read_now(acct, "looking at a square")
                if not acct.p.square(sid)["ready"]:
                    return "<p class=err>Its owner's site can't be read right now.</p>"
        before = query.get("before", "")
        if before and not re.fullmatch(r"[0-9a-f]+", before):
            before = ""
        here = f"/app/square/{sid}" + ("/" + "/".join(urllib.parse.quote(x, safe="") for x in sub) if sub else "")
        v = acct.p.view(["square", sid, *sub, *([before] if before else [])])
        cards = self._feed(v, sess, here, acct)
        pager = (f"<nav class=pager><span></span><span><a href='{here}?before={v['older'][-1]}'>older →</a></span></nav>"
                 if v["older"] else "")
        if before:
            return (cards or "<p class=muted>No older posts.</p>") + pager
        sq = v.get("square") or {}
        if sub:  # (a tag's or the articles: back to the feed)
            return (f"<p class=muted><a href='/app/square/{sid}'>▢ {_e(sq.get('name') or '')}</a></p>"
                    f"<h2>{_e(v['heading'] or '')}</h2>" + (cards or "<p class=muted>Nothing here yet.</p>") + pager)
        about = f"<p class=muted>{_e(sq['about'])}</p>" if sq.get("about") else ""
        about += f"<p class=muted><a href='/app/square/{sid}/articles'>Articles</a></p>" if sq.get("articles") else ""
        if not joined:
            info = acct.p.square(sid)
            head = (f"<h2>▢ {_e(info['name'])}</h2>{about}<p>"
                    + button(sess, "squares/join", "Join", here, "primary", code=info["code"]) + "</p>")
            return head + (cards or "<p class=muted>Nothing here yet.</p>") + pager
        return (about + self._compose(sess, here, square=sid, placeholder=f"Post in {sq.get('name') or 'the square'}")
                + (cards or "<p class=muted>Nothing here yet.</p>") + pager)

    def _square_people(self, acct: Account, sess: Session, sid: str) -> str:
        return square_people_html(acct, sess, sid)

    def _mine(self, acct: Account, cid: str) -> bool:
        return is_mine(acct, cid)

    def _circle(self, acct: Account, sess: Session, arg: str, query: dict) -> str:
        """A circle's feed (its members and settings: `_members`); `<id>/tag/<t>`: its posts
        with a tag; `<id>/articles`: its articles."""
        p = acct.p
        cid, _, rest = arg.partition("/")
        if not self._mine(acct, cid):
            return "<p class=err>Not a circle of yours.</p>"
        before = query.get("before", "")
        if before and not re.fullmatch(r"[0-9a-f]+", before):
            before = ""
        sub: list = []
        if rest.startswith("tag/") and rest[4:]:
            sub = ["tag", urllib.parse.unquote(rest[4:])]
        elif rest == "articles":
            sub = ["articles"]
        elif rest:
            return "<p class=err>Not a page of this circle.</p>"
        here = f"/app/circle/{cid}" + ("/" + "/".join(urllib.parse.quote(x, safe="") for x in sub) if sub else "")
        v = p.view(["circle", cid, *sub, *([before] if before else [])])
        cards = self._feed(v, sess, here, acct)
        pager = (f"<nav class=pager><span></span><span><a href='{here}?before={v['older'][-1]}'>older →</a></span></nav>"
                 if v["older"] else "")
        if before:
            return (cards or "<p class=muted>No older posts.</p>") + pager
        name = (v.get("circle") or {}).get("name") or ""
        if sub:  # (a tag's or the articles: back to the feed)
            head = (f"<p class=muted><a href='/app/circle/{cid}'>🔒 {_e(name)}</a></p>"
                    f"<h2>{_e(v['heading'] or '')}</h2>")
            return head + (cards or "<p class=muted>Nothing here yet.</p>") + pager
        tabs = (f"<p class=muted><a href='/app/circle/{cid}/articles'>Articles</a></p>"
                if (v.get("circle") or {}).get("articles") else "")
        return (self._compose(sess, here, circle=cid, placeholder=f"Share with {name}")
                + tabs + (cards or "<p class=muted>Nothing here yet.</p>") + pager)

    def _members(self, acct: Account, sess: Session, cid: str) -> str:
        return members_html(acct, sess, cid)

    def _media(self, acct: Account, oid: str):
        from coulomb.media import sniff

        if acct.p.hidden is not None and acct.p.hidden(parse_object(oid)):
            return 451, {"Content-Type": "text/plain"}, b"not available on this server"
        data = acct.p.blob(oid, fetch=True)  # (someone else's: fetched from their site the first time)
        raw = base64.b64decode(data) if data is not None else self.directory.blob(oid) if self.directory else None
        if raw is None:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        return 200, {"Content-Type": sniff(raw) or "application/octet-stream",
                     "Cache-Control": "private, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, raw


    def _everyone(self, acct: Account, sess: Session, query: dict | None = None) -> str:
        older = None
        query = query or {}
        app = acct.p.app
        q = query.get("q", "")[:200]
        box = self._head(acct, sess, "everyone", q,
                         order=bool(self.directory) and not q.strip() and not query.get("before"))
        if (app.aggregator or {}).get("search"):
            if q.strip():
                try:
                    created, rid = (int(x) for x in query.get("before", "").split("-"))
                    before = [created, rid]
                except ValueError:
                    before = None
                got, older = app.search(q, PAGE, before)
                cards = "".join(self._card(c, sess, "/app/everyone", acct=acct) for c in got)
                pager = (f"<nav class=pager><span></span><span><a href='/app/everyone?q={urllib.parse.quote(q)}"
                         f"&before={older[0]}-{older[1]}'>older →</a></span></nav>" if older else "")
                return box + ((cards + pager) or "<p class=muted>Nothing found.</p>")
        elif self.directory:  # (posts here, searched by the directory: Directory.search)
            from coulomb.search import SearchError

            if q.strip():
                viewer, muted = self._viewer(acct)
                try:
                    created, rid = (int(x) for x in query.get("before", "").split("-"))
                    before = [created, rid]
                except ValueError:
                    before = None
                try:
                    eids, older = self.directory.search(q, "post", PAGE, before, lambda e: owner_of(e) in muted)
                except SearchError as e:
                    return box + f"<p class=err>{_e(str(e))}</p>"
                here = f"/app/everyone?q={urllib.parse.quote(q)}"
                cards = "".join(self._card(c, sess, here, acct=acct)
                                for c in app.with_mine(self.directory.cards(eids, viewer)))
                pager = (f"<nav class=pager><span></span><span><a href='{_e(here)}&before={older[0]}-{older[1]}'>"
                         "older →</a></span></nav>" if older else "")
                return box + ((cards + pager) or "<p class=muted>Nothing found.</p>")
        try:
            before = bytes.fromhex(query.get("before", "")) or None
        except ValueError:
            before = None
        if self.directory:  # (the posts held here: ordered within each page, as Home is)
            got, older = self.directory.everyone(*self._viewer(acct), PAGE, before, acct.p.everyone_order()["weights"],
                                                 set(acct.p.app.following()))
            app.with_my_replies(app.with_mine(got))  # (what I just did: the directory reads it once it's published)
        else:  # (an aggregator's: newest first)
            got, older = app.everyone(PAGE, before)
            got = app.with_mine(app.threads(got))
        here = "/app/everyone" + (f"?before={before.hex()}" if before else "")
        cards = self._feed({"threads": got}, sess, here, acct)  # (as Home's: each post, its replies under it)
        pager = _pager("/app/everyone", bool(before), older.hex() if older else None)
        return box + ((cards + pager) or ("<p class=muted>No older posts.</p>" + pager if before
                                                 else "<p class=muted>Nothing here yet.</p>"))

    def _reader(self, acct: Account, iid: bytes):
        """`read(fn)`: fn(app) on whichever reader holds them: the directory
        (everyone here) or the account's own (someone followed elsewhere)."""
        if self.directory and self.directory.holds(iid):
            return lambda fn: acct.p.app.with_my_replies(acct.p.app.with_mine(self.directory.run(fn)))
        return lambda fn: fn(acct.p.app)

    def _person(self, acct: Account, sess: Session, arg: str, query: dict) -> str:
        """Someone's site, as our own pages (never their published HTML):
        /app/people/<id> (posts), .../articles, .../tags, .../tags/<tag>; ?before= pages."""
        from coulomb.ids import parse_identity

        ident, _, rest = arg.partition("/")
        view, _, tag = rest.partition("/")
        base = handle = None
        if ident.startswith("@"):  # (/@name, /@name@host, /@domain: see Web.person)
            handle = handle_key(urllib.parse.unquote(ident[1:]))
            iid = self.web.person(handle, acct) if handle else None
            if iid is None:
                return "<p class=err>No one by that name.</p>"
            ident, base = identity_text(iid), "/@" + urllib.parse.quote(handle, safe="@:")
        else:
            try:
                iid = parse_identity(ident)
            except ValueError:
                return "<p class=err>That isn't an identity.</p>"
        if view not in ("", "tags", "articles") or (view == "articles" and tag):
            return "<p class=err>No such page.</p>"
        mod = self.web.host.mod
        if mod is not None and mod.not_carried(iid):
            return "<p class=muted>Not available on this server.</p>"
        me = _iid(acct.identity)
        try:
            before = bytes.fromhex(query.get("before", "")) or None
        except ValueError:
            before = None
        read = self._reader(acct, iid)
        base = base or "/app/people/" + urllib.parse.quote(ident)
        here = base + (f"/tags/{urllib.parse.quote(tag, safe='')}" if tag else f"/{view}" if view else "")
        older = None
        if view == "tags" and not tag:
            prof, tags = read(lambda app: (app.profile_of(iid), app.tags_of(iid)))
            items = "".join(f"<li><a href='{base}/tags/{urllib.parse.quote(t, safe='')}'>#{_e(t)}</a> ({n})</li>"
                            for t, n in tags.items())
            body = f"<ul class=tags>{items}</ul>" if items else "<p class=muted>No tags.</p>"
        elif self.engine and not view and iid != me and iid not in subscriptions(acct.p.app.store):
            app = acct.p.app  # (not followed: their posts through the query service)
            cards, older = app.posts_of(iid, PAGE, before)
            prof = {**app.profile_of(iid), "name": app.stranger_name(iid)}
            body = "".join(self._card(c, sess, here, acct=acct) for c in cards) or \
                "<p class=muted>No posts here.</p>"
        else:
            muted = acct.p.app.muted()

            def go(app):
                eids, nxt = app.page_by(iid, PAGE, before, tag or None, articles=view == "articles")
                return app.profile_of(iid), app.threads([app.card(e, viewer=me) for e in eids], me, muted), nxt
            prof, threads, older = read(go)
            v = {"threads": threads}
            if acct.p.hidden is not None:
                v = _unhidden(v, acct.p.hidden)
            body = self._feed(v, sess, here, acct) or \
                f"<p class=muted>No {'articles' if view == 'articles' else 'posts'} here.</p>"
            if tag:
                body = f"<h2>#{_e(tag)}</h2>" + body
        if older is not None:
            body += f"<nav class=pager><span></span><span><a href='{here}?before={older.hex()}'>older →</a></span></nav>"
        f = acct.p.followed(iid) if iid != me else None  # (that one account's follow, not the whole list)
        site = next((self.web.host.site_url(s["name"]) for s in self.web.host.sites() if s["iid"] == iid), None)
        if iid == me:
            acts = "<a href=/app/settings/profile>Edit profile</a>"
        elif f is not None:
            acts = (button(sess, "unfollow", "Unfollow", base, identity=ident) + " "
                    + button(sess, "mute", "Unmute" if f.get("muted") else "Mute", base, identity=ident,
                             on="0" if f.get("muted") else "1"))
        elif site:
            acts = button(sess, "follow", "Follow", base, "primary", identity=ident, location=site)
        elif handle:  # (someone elsewhere, by their handle: found again, and their site with it)
            acts = button(sess, "follow", "Follow", base, "primary", who=handle)
        else:
            acts = ""
        if iid != me and self.web.has("chat"):
            acts += f" <a href='/app/messages/{urllib.parse.quote(ident)}'>Message</a>"
        if iid != me and acct.p.app.settings()["labeling"]:
            acts += f" <a href='/app/label/{urllib.parse.quote(ident)}?back={urllib.parse.quote(base)}'>Label</a>"
        arts = view == "articles" or read(lambda app: bool(app.page_by(iid, 1, articles=True)[0]))
        tabs = person_tabs(ident, view or "posts", True, self.web.has("gallery"), arts, base)
        if iid == me:
            locs = acct.p.whoami()["locations"]
        else:
            locs = (f["locations"] if f is not None else None) or ([site] if site else [])
        ours = tuple(u for u in (getattr(self.web, "public", ""), getattr(self.web.host, "sites_url", "")) if u)
        where = "".join(_whereabout(u, ours) for u in locs)
        warn, note = self.web.unchecked_banner(acct, sess, iid, base, f is not None,
                                               read(lambda app: app.unchecked(iid)) if iid != me else None)
        body = note + body
        head = (f"<section class='profile{' unchecked' if warn else ''}'><div class=who>{_avatar(prof, ident, 56)}"
                f"<div><h2>{_e(prof['name'])}</h2>"
                + (f"<p class=bio>{_e(prof['bio'])}</p>" if prof["bio"] else "") + "</div></div>"
                + f"<dl class=whereabouts><dt>ID</dt><dd>{copyable(ident)}</dd>"
                + (f"<dt>Publishes to</dt><dd><ul class=plain>{where}</ul></dd>" if where else "")
                + (petname_rows(sess, ident, *_pet(acct, ident), base) if iid != me else "") + "</dl>"
                + f"<div class=profile-acts>{acts}</div></section>{tabs}")
        return head + body


# --- circles (C.H.11): the social part's pages, and the gallery's when the social part is off ----

CIRCLES = {"circle": "/app/circle/", "people": "/app/people/", "home": "/app/circles"}  # (the social part's links)


def is_mine(acct, cid: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32}", cid)) and cid in {c["id"] for c in acct.p.circles()}


def circle_actions(acct, form: dict, links: dict = CIRCLES) -> dict:
    """The circles' actions (circles/create, …), going on to `links`' pages."""
    p = lambda: acct.p
    return {
        "circles/create": (lambda: {"go": links["circle"] + p().circle_create(form.get("name", "")),
                                    "flash": None}, None),
        "circles/add": (lambda: p().circle_add(form["id"], [form.get("identity") or form.get("pick") or ""],
                                               form.get("admin") == "1", form.get("history") == "1"), "Added."),
        "circles/remove": (lambda: p().circle_remove(form["id"], form["identity"]), "Removed."),
        "circles/join": (lambda: p().circle_join(form["id"]), "Joined."),
        "circles/admin": (lambda: p().circle_admin(form["id"], form["identity"], form.get("on") == "1"), None),
        "circles/rotation": (lambda: p().circle_rotation(form["id"], int(form.get("ms") or 0)), "Saved."),
        "circles/log": (lambda: p().circle_log(form["id"], form.get("on") == "1"), "Saved."),
        "circles/leave": (lambda: {"go": links["home"], "flash": p().circle_leave(form["id"]) or "Left."}, None),
    }


def circles_html(web, acct, sess, links: dict = CIRCLES) -> str:
    """My circles (each linked to `links["circle"]`), invitations to join, and a new one."""
    home = links["home"]
    rows = "".join(f"<li><a href='{links['circle']}{_e(c['id'])}'>🔒 {_e(c['name'])}</a> "
                   f"<span class=muted>{c['members']}</span></li>" for c in acct.p.circles())
    invites = "".join(
        f"<li>{esc(v['name'])} <span class=muted>from {esc(web.local_names().get(v['identity']) or v['by'])}"
        f"</span> {button(sess, 'circles/join', 'Join', home, id=v['id'])}</li>"
        for v in acct.p.circle_invites())
    return ((f"<ul class=circles>{invites}</ul>" if invites else "")
            + (f"<ul class=circles>{rows}</ul>" if rows else "")
            + f"<form method=post action=/app/circles/create class=row>{csrf(sess)}"
            f"<input type=hidden name=back value='{_e(home)}'>"
            f"<input name=name maxlength=100 required aria-label='New circle' placeholder='New circle'><button>Create</button></form>")


def members_html(acct, sess, cid: str, links: dict = CIRCLES) -> str:
    """Who's in a circle; for admins, adding, removing, admins and the key's schedule; leaving."""
    p = acct.p
    if not is_mine(acct, cid):
        return "<p class=err>Not a circle of yours.</p>"
    info = p.circle(cid)
    here = f"{links['circle']}{cid}/members"
    home = links["home"]
    admin = info["me_admin"]
    people = []
    for m in info["members"]:
        who = f"<a href='{links['people']}{urllib.parse.quote(m['identity'])}'>{_e(m['name'] or short_text(m['identity']))}</a>"

        tools = ""
        if admin and not m["me"]:
            tools = (button(sess, "circles/admin", "Remove admin" if m["admin"] else "Make admin", here,
                            id=cid, identity=m["identity"], on="" if m["admin"] else "1")
                     + button(sess, "circles/remove", "Remove", here, "danger", id=cid, identity=m["identity"],
                              confirm=f"Remove {m['name'] or 'them'} from the circle?"))
        people.append(f"<li>{who}{' <span class=muted>admin</span>' if m['admin'] else ''} {tools}</li>")
    manage = ""
    if admin:
        inside = {m["identity"] for m in info["members"]}
        picks = "".join(f"<option value='{_e(f['identity'])}'>{_e(f['name'] or short_text(f['identity']))}</option>"
                        for f in p.following() if f["identity"] not in inside)
        every = [("0", "Only when members change"), (str(DAY_MS), "Daily"), (str(7 * DAY_MS), "Weekly"),
                 (str(30 * DAY_MS), "Monthly")]
        opts = "".join(f"<option value={v}{' selected' if int(v) == info['rotate'] else ''}>{t}</option>"
                       for v, t in every)
        manage = (f"<h2>Add</h2><form method=post action=/app/circles/add class=row>{csrf(sess)}"
                  f"<input type=hidden name=id value='{cid}'><input type=hidden name=back value='{here}'>"
                  + (f"<select name=pick><option value=''>Someone you follow…</option>{picks}</select>" if picks
                     else "")
                  + "<input name=identity aria-label='Identity' placeholder='or an identity (c1i…)'>"
                  "<label><input type=checkbox name=history value=1 checked> sees earlier posts</label>"
                  "<label><input type=checkbox name=admin value=1> admin</label><button>Add</button></form>"
                  f"<h2>Key</h2><form method=post action=/app/circles/rotation class=row>{csrf(sess)}"
                  f"<input type=hidden name=id value='{cid}'><input type=hidden name=back value='{here}'>"
                  f"<label>A new key <select name=ms>{opts}</select></label><button>Save</button></form>"
                  + ((f"<form method=post action=/app/circles/log class=row>{csrf(sess)}"
                      f"<input type=hidden name=id value='{cid}'><input type=hidden name=back value='{here}'>"
                      f"<label><input type=checkbox name=on value=1{' checked' if info['log'] else ''}> "
                      "Use this server's log</label><button>Save</button></form>")
                     if info.get("log_offered") or info.get("log") else ""))
    return (f"<h2>{len(info['members'])} members</h2><ul class=members>{''.join(people)}</ul>{manage}"
            f"<p>{button(sess, 'circles/leave', 'Leave this circle', home, 'danger', id=cid, confirm='Leave this circle?')}</p>")





def square_actions(acct, form: dict) -> dict:
    """The squares' actions (design C.SQ)."""
    p = lambda: acct.p
    sq = lambda: form.get("square") or form.get("id") or ""
    on = form.get("on") != "0"
    go = lambda out: {"go": "/app/square/" + urllib.parse.quote(out["id"]), "flash": None}
    return {
        "squares/create": (lambda: go(p().create_square(form.get("name", ""), form.get("about", ""),
                                                        form.get("listed") == "1")), None),
        "squares/join": (lambda: go(_join_square(acct, form.get("code", ""))), None),
        "squares/leave": (lambda: {"go": "/app/spaces", "flash": p().leave_square(sq()) or "You left the square."},
                          None),
        "squares/hide": (lambda: p().square_hide(sq(), form["id"], on), "Hidden." if on else "Shown again."),
        "squares/ban": (lambda: p().square_ban(sq(), form["identity"], on), "Banned." if on else "Unbanned."),
        "squares/mod": (lambda: p().square_mod(sq(), form["identity"], on, form.get("admin") == "1"),
                        "Saved."),
        "squares/show": (lambda: p().show_square(sq(), on), "Saved."),
    }


def _join_square(acct, code: str) -> dict:
    out = acct.p.join_square(code)
    _read_now(acct, "reading a square")
    return out


def _read_now(acct, what: str):
    """A sync now: its owner's site, then its log, so the square shows at once."""
    try:
        acct.p.sync()
    except Exception as e:  # noqa: BLE001 -- the background sync tries again
        import sys

        print(f"web: {what} for {acct.name}: {e}", file=sys.stderr, flush=True)


def squares_html(acct, sess) -> str:
    """My squares, one to make, one to join by its address, and those my sequencer lists."""
    mine = acct.p.squares()
    rows = "".join(f"<li><a href='/app/square/{_e(s['id'])}'>▢ {_e(s['name'] or 'not read yet')}</a> "
                   f"<span class=muted>{_e(s['about'][:80])}</span></li>" for s in mine)
    try:
        listed = [x for x in acct.p.listed_squares() if not x["joined"]]
    except Exception:  # noqa: BLE001 -- the sequencer's list is extra: never fail the page
        listed = []
    found = "".join(f"<li>▢ {_e(x['name'])} <span class=muted>{_e(x['about'][:80])}</span> "
                    + button(sess, "squares/join", "Join", "/app/spaces", "primary", code=x["code"]) + "</li>"
                    for x in listed)
    return ((f"<ul class=circles>{rows}</ul>" if rows else "<p class=muted>You're in no square yet.</p>")
            + (f"<h3>On this server</h3><ul class=circles>{found}</ul>" if found else "")
            + f"<form method=post action=/app/squares/create class=row>{csrf(sess)}"
            "<input type=hidden name=back value=/app/spaces>"
            "<input name=name maxlength=80 required aria-label='New square' placeholder='New square'>"
            "<input name=about maxlength=500 aria-label='What it’s about' placeholder='What it’s about'>"
            "<label class=check><input type=checkbox name=listed value=1 checked> List it on this server</label>"
            "<button>Create</button></form>"
            f"<form method=post action=/app/squares/join class=row>{csrf(sess)}"
            "<input type=hidden name=back value=/app/spaces>"
            "<input name=code required aria-label='Square address' placeholder='A square’s address (https://…#c1o…)'><button>Join</button></form>")


def square_people_html(acct, sess, sid: str) -> str:
    """A square's team and people: its address to share; for its team, naming and taking off
    moderators (and, for admins, admins), banning and unbanning; leaving."""
    if not SQUARE_ID.fullmatch(sid):
        return "<p class=err>Not a square.</p>"
    try:
        info = acct.p.square(sid)
    except ValueError as e:
        return f"<p class=err>{_e(str(e))}</p>"
    here = f"/app/square/{sid}/people"
    who = lambda m: (f"<a href='/app/people/{urllib.parse.quote(m['identity'])}'>"
                     f"{_e(m['name'] or short_text(m['identity']))}</a>")

    def tools(m, team: bool) -> str:
        out = ""
        if info["mod"] and team:
            out += button(sess, "squares/mod", "Take off the team", here, square=sid, identity=m["identity"], on="0")
        elif info["mod"]:
            out += button(sess, "squares/mod", "Make moderator", here, square=sid, identity=m["identity"])
            out += button(sess, "squares/ban", "Ban", here, "danger", square=sid, identity=m["identity"],
                          confirm=f"Ban {m['name'] or 'them'} from the square?")
        if info["admin"] and not m.get("admin"):
            out += button(sess, "squares/mod", "Make admin", here, square=sid, identity=m["identity"], admin="1")
        return out

    owner = (f"<li><a href='/app/people/{urllib.parse.quote(info['owner'])}'>"
             f"{_e(acct.p.app.shown_name(_iid(info['owner'])) or short_text(info['owner']))}</a> "
             "<span class=muted>owner</span></li>")
    team = "".join(f"<li>{who(m)} <span class=muted>{'admin' if m['admin'] else 'moderator'}</span> {tools(m, True)}</li>"
                   for m in info["mods"])
    people = "".join(f"<li>{who(m)} {tools(m, False)}</li>" for m in info["people"])
    banned = "".join(f"<li>{who(m)} " + button(sess, "squares/ban", "Unban", here, square=sid, identity=m["identity"],
                                               on="0") + "</li>" for m in info["banned"])
    return (f"<h2>{_e(info['name'])}</h2>"
            + (f"<p class=muted>{_e(info['about'])}</p>" if info["about"] else "")
            + f"<p>Its address, to share: <code>{_e(info['code'])}</code></p>"
            + (_shown_html(acct, sess, info, here) if info["joined"] else "")
            + f"<h2>Team</h2><p class=muted>The owner and admins name admins; every moderator names moderators. "
            "Taking someone off the team takes off whoever only they named.</p>"
            f"<ul class=members>{owner}{team}</ul>"
            + (f"<h2>People here</h2><ul class=members>{people}</ul>" if people else "")
            + (f"<h2>Banned</h2><ul class=members>{banned}</ul>" if banned else "")
            + (f"<p>{button(sess, 'squares/leave', 'Leave this square', '/app/spaces', 'danger', square=sid, confirm='Leave this square?')}</p>"
               if info["joined"] else ""))


def _shown_html(acct, sess, info: dict, here: str) -> str:
    """Whether the square has pages on my site (read there with no app), and the switch."""
    from microblog.views import square_path

    if info["shown"]:
        url = acct.site + square_path(parse_object(info["id"])) if getattr(acct, "site", None) else None
        where = f"<a href='{_e(url)}'>On your site</a>" if url else "On your site"
        return (f"<p>{where} " + button(sess, "squares/show", "Take it off", here, square=info["id"], on="0")
                + "</p>")
    return "<p>" + button(sess, "squares/show", "Show it on your site", here, square=info["id"]) + "</p>"


def _whereabout(u: str, ours: tuple[str, ...] = ()) -> str:
    """One of the places someone says they publish (theirs to say: any address): https, or
    this server's own addresses (`ours`, http on a test or local server), linked; other plain
    http only shown, not a link to follow off the page; anything else left out."""
    if u.startswith("https://") or (u.startswith("http://") and ours and u.startswith(ours)):
        return f"<li><a href='{_e(u)}' rel='nofollow noopener noreferrer'>{_e(u)}</a></li>"
    if u.startswith("http://"):
        return f"<li><span class=muted>{_e(u)}</span> (not https)</li>"
    return ""


def _preview_for(article: bool) -> str:
    """Preview, for a post (#tags and @mentions linked) or an article (and its formatting)."""
    return preview_button(True).replace("data-preview=post", "data-preview=article", 1) if article else preview_button(True)


class Links(render.Links):
    """Cards on the web front end: links within /app/, images through
    /app/media/, and buttons (reply, react, repost, quote, delete). `thread`:
    on a thread page, where each card can be replied to in place."""

    def __init__(self, web, sess, back: str, acct=None, thread: bool = False):
        self.web, self.sess, self.back, self.acct, self.thread = web, sess, back, acct, thread

    def _here(self, c: dict) -> str:
        return f"{self.back}#p-{c['id']}"

    def unchecked(self, c: dict) -> str:
        u = c.get("unchecked")
        if not u or c.get("mine"):
            return ""
        try:
            owner = _iid(c["owner"])
        except (KeyError, ValueError):
            return ""
        if self.acct is not None and not hasattr(self, "_follows"):
            self._follows = set(self.acct.p.app.following())
        return self.web.web.unchecked_note(self.acct, owner, u, owner in getattr(self, "_follows", ()))

    def unchecked_action(self, c: dict) -> str:
        """Trust it, right on the card (the evidence: the name's title, and their profile)."""
        if self.acct is None or self.sess is None:
            return ""
        return button(self.sess, "trust-recovery", "Trust", self._here(c), digest=c["unchecked"]["digest"],
                      confirm="Trust their recovery without their recovery key?")

    def note(self, c: dict) -> str:
        """On the author's own post that this server withholds (others aren't shown it at all)."""
        if self.acct is None or not c.get("mine") or self.acct.p.withheld is None:
            return ""
        try:
            why = self.acct.p.withheld(parse_object(c["id"]))
        except ValueError:
            return ""
        return withheld_note(why) if why is not None else ""

    def sent(self, c: dict) -> str:
        """How my post's webmentions went (this device's sends): one small mark, the worst of
        them (not sent, sending, sent), with a line per page on hover, or when it's tapped (a
        phone has no hover). None when its pages take no webmentions: nothing was sent."""
        if self.acct is None:
            return ""
        try:
            got = self.acct.p.app.delivery(parse_object(c["id"]))
        except ValueError:
            return ""
        if all(how == "none" for how, _ in got.values()):  # (nothing to say: those pages take none)
            return ""
        lines = []
        for target, (how, why) in got.items():
            host = render.short_url(target).split("/", 1)[0]
            lines.append({"pending": f"Sending a webmention to {host}", "sent": f"Webmention sent to {host}",
                          "none": f"{host} doesn't take webmentions",
                          "failed": f"Couldn't send a webmention to {host}" + (f" ({why})" if why else "")}[how])
        worst = next(h for h in ("failed", "pending", "sent") if any(v[0] == h for v in got.values()))
        mark = {"failed": "!", "pending": "…", "sent": "✓"}[worst]
        say = "\n".join(lines)
        return (f"<details class='wm-st {worst}'><summary title='{_e(say)}' aria-label='{_e(say)}'>{mark}</summary>"
                f"<span class=wm-say>{_e(say)}</span></details>")

    def _public_page(self, c: dict, sealed: bool) -> str:
        """My post's page on my public site (its address, to share or to name in a
        webmention), or "" (someone else's, a circle's, a repost)."""
        if sealed or not c.get("mine") or c.get("kind") == "repost" or self.acct is None or not self.acct.site:
            return ""
        try:
            return self.acct.site + post_path(parse_object(c["id"]))
        except ValueError:
            return ""

    def _can(self) -> dict:
        """What the viewer can do with others' cards (the directory's cards don't say)."""
        if not hasattr(self, "_can_cache"):
            app = self.acct.p.app if self.acct else None
            self._can_cache = {"report": bool(app and app.labelers()) or self.web.web.host.mod is not None,
                               "label": bool(app and app.settings()["labeling"])}
        return self._can_cache

    def when(self, ms):
        return stamp(ms, "ago") if ms is not None else ""

    def about(self, url: str, c: dict | None = None) -> str | None:
        circle = ((c or {}).get("circle") or {}).get("id")  # (a circle's post: the circle's posts on it)
        return "/app/link?u=" + urllib.parse.quote(url, safe="") + (f"&circle={circle}" if circle else "")

    def post(self, cid):
        return "/app/post/" + urllib.parse.quote(cid)

    def person(self, c):
        return "/app/people/" + urllib.parse.quote(c["owner"])

    def circle(self, c):
        return "/app/circle/" + urllib.parse.quote(c["circle"]["id"])

    def square(self, c):
        at = c["square"].get("at")
        return "/app/square/" + urllib.parse.quote(c["square"]["id"]) + (
            "?at=" + urllib.parse.quote(at, safe="") if at else "")

    def square_ref(self, room: str, site: str) -> str:
        """A +name: the square, looked at from its owner's site if I'm not in it."""
        return square_href(room, site)

    def at_href(self, c):
        at = c.get("at") or {}
        return (lambda h: "/app/people/" + urllib.parse.quote(at[h]) if h in at else None) if at else None

    def tag_href(self, c):
        if c.get("circle"):  # (a circle's post: the circle's posts with the tag)
            base = f"/app/circle/{urllib.parse.quote(c['circle']['id'])}/tag/"
            return lambda t: base + urllib.parse.quote(t, safe="")
        if c.get("square"):  # (a square's: the square's posts with the tag)
            base = f"/app/square/{urllib.parse.quote(c['square']['id'])}/tag/"
            return lambda t: base + urllib.parse.quote(t, safe="")
        base = "/app/people/" + urllib.parse.quote(c["owner"]) + "/tags/"
        return lambda t: base + urllib.parse.quote(t, safe="")

    def image(self, c, emb):
        if c.get("circle"):  # (sealed: opened here)
            return "/app/media/" + urllib.parse.quote(emb["id"])
        return media_src(emb["id"])

    def avatar(self, c):
        return _avatar(c, c["owner"], 40)

    def reaction(self, c, key, n, mine):
        return button(self.sess, "react", f"{esc(key)} {n}", self._here(c), "chip mine" if mine else "chip",
                                tip="Take back your " + key if mine else "React with " + key,
                                id=c["id"], key=key, on="" if mine else "1")

    def add_reaction(self, c):
        hidden = (f"{csrf(self.sess)}<input type=hidden name=id value='{_e(c['id'])}'><input type=hidden name=on value=1>"
                  f"<input type=hidden name=back value='{_e(self._here(c))}'>")
        recent = self.acct.recent if self.acct else []
        quick = [*recent, *(k for k in render.REACTIONS if k not in recent)][:len(render.REACTIONS)]
        picks = "".join(f"<button class=quiet name=key value='{_e(k)}' title='React with {_e(k)}'>{_e(k)}</button>"
                        for k in quick)
        more = f"/app/emoji/{urllib.parse.quote(c['id'])}?" + urllib.parse.urlencode({"back": self._here(c)})
        return (f"<details class=add-react><summary title='Add a reaction' aria-label='Add a reaction'>☺ +</summary><div class=palette>"
                f"<form method=post action=/app/react>{hidden}{picks}</form>"
                f"<form method=post action=/app/react class=custom>{hidden}"
                f"<input name=custom maxlength={REACTION_MAX} required data-emoji-search autocomplete=off "
                f"placeholder='Search emoji' aria-label='Search emoji'>"
                f"<button>React</button><div class=candidates data-limit=24></div></form>"
                f"<a class=more-emoji href='{_e(more)}'>All emoji…</a></div></details>")

    def actions(self, c, tree):
        n = c.get("counts") or {}
        cid, sess, here = c["id"], self.sess, self._here(c)
        if self.thread:
            acts = [(f"<details class=reply-box><summary>Reply</summary>"
                     f"<form method=post action=/app/post enctype=multipart/form-data class=compose data-outbox>"
                     f"{csrf(sess)}"
                     f"<input type=hidden name=reply_to value='{_e(cid)}'>"
                     f"<input type=hidden name=back value='{_e(here)}'>"
                     f"<textarea name=text data-mention rows=2 maxlength=5000 aria-label='Reply to {_e(c['name'])}' placeholder='Reply to {_e(c['name'])}'></textarea>"
                     f"{pics_list()}{web_look.image_template(feed=True)}"
                     f"<div class=compose-bar>{pics_button()}{preview_button(True)}<button>Reply</button></div>"
                     f"</form></details>")]
        else:
            k = render.replies(c)
            label = render.plural(k, "reply", "replies") if k else "Reply"
            acts = [f"<a href='{self.post(cid)}{'' if k else '#compose'}'>{label}</a>"]  # (none yet: to write one)
        sealed = bool(c.get("circle"))  # (a circle's: no reposts or labels; it stays in the circle)
        if not sealed:
            acts.append(button(sess, "unrepost" if c.get("reposted") else "repost",
                               ("Reposted" if c.get("reposted") else "Repost") + _n(n.get("repost")), here, id=cid))
        acts.append(f"<a href='/app/quote/{urllib.parse.quote(cid)}'>Quote</a>")
        shown, acts = acts, []  # (the rest: behind ⋯)
        page = self._public_page(c, sealed)
        if page:
            acts.append(f"<a href='{_e(page)}' rel=noopener target=_blank>Public page</a>")
        if c.get("mine"):
            if c.get("kind") != "repost":
                q = f"{urllib.parse.quote(cid)}?back={urllib.parse.quote(here)}"
                acts.append(f"<a href='/app/edit/{q}'>Edit</a>")
            acts.append(button(sess, "delete", "Delete", self.back, id=cid, confirm="Delete this post?"))
        else:
            q = f"{urllib.parse.quote(cid)}?back={urllib.parse.quote(here)}"
            can = self._can()
            if not sealed and (c.get("reportable") or can["report"]):  # (a circle's: never to anyone outside it)
                acts.append(f"<a href='/app/report/{q}'>Report</a>")
            if not sealed and (c.get("labelable") or can["label"]):
                acts.append(f"<a href='/app/label/{q}'>Label</a>")
            team = (c.get("square") or c.get("circle") or {})
            if team.get("mod"):  # (the square's or the circle's team: for everyone in it, design C.SQ)
                hidden = bool(team.get("hidden"))
                if c.get("square"):
                    acts.append(button(sess, "squares/hide", "Show again" if hidden else "Hide for everyone",
                                       self.back, square=c["square"]["id"], id=cid, on="0" if hidden else "1",
                                       tip="Leave it out of the square for everyone in it (it isn't deleted: "
                                           "it's theirs)"))
                    acts.append(button(sess, "squares/ban", "Ban", self.back, "danger", square=c["square"]["id"],
                                       identity=c["owner"], on="1",
                                       confirm=f"Ban {c.get('name') or 'them'} from the square?"))
                else:
                    acts.append(button(sess, "circles/hide", "Show again" if hidden else "Hide for everyone",
                                       self.back, id=cid, on="0" if hidden else "1",
                                       tip="Leave it out of the circle's feed for everyone in it"))
            if self._to_me(c):  # (someone's reply to my post: mine to hide from my pages, or the circle's feed)
                acts.append(button(sess, "hide-reply", "Hide", self.back, id=cid,
                                   tip="Leave it out of the circle for everyone in it (it isn't deleted: it's "
                                       "theirs; members can see that you hid it)" if sealed else
                                       "Leave it out of your site and app (it isn't deleted: it's theirs; "
                                       "others can see that you hid it)"))
                acts.append(button(sess, "hide-reply", "Hide in my app only", self.back, id=cid, app="1"))
        return f"<div class=acts>{''.join(shown)}{more_menu(acts)}</div>"

    def _to_me(self, c: dict) -> bool:
        if self.acct is None or not c.get("reply_to") or c.get("mine"):
            return False
        try:
            return owner_of(parse_object(c["reply_to"])) == self.acct.p.app.me
        except ValueError:
            return False


def _reaction(form: dict) -> str:
    key = (form.get("key") or form.get("custom") or "").strip()
    if not key:
        raise ValueError("choose a reaction")
    return key


class VisitorLinks(Links):
    """Cards for someone not signed in (the public pages, web_public): links only, nothing to
    press; reactions shown as counts."""

    def __init__(self, web, back: str, thread: bool = False):
        super().__init__(web, None, back, None, thread)

    def about(self, url: str, c: dict | None = None) -> str | None:
        return None

    def reaction(self, c, key, n, mine):
        return render.Links.reaction(self, c, key, n, False)

    def add_reaction(self, c):
        return ""

    def note(self, c: dict) -> str:
        return ""

    def actions(self, c, tree):
        if self.thread:
            return ""
        k = render.replies(c)
        return f"<div class=acts><a href='{self.post(c['id'])}'>{render.plural(k, 'reply', 'replies')}</a></div>" if k else ""
