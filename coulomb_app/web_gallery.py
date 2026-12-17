"""The web front end's gallery part (the "Instagram-like" projection, design C.H.6): picture
posts as a grid, each with its own page of pictures, reactions and comments. Its records are
the gallery's own (gallery.schema): nothing here shows in the feed, nor the feed's posts here.

    /app/gallery                  the grid: mine and the people I follow (?before= pages), and posting
    /app/gallery/p/<id>           a picture post: every picture, reactions, comments (?reply=<comment>)
    /app/gallery/people/<id>      one person's picture posts
    /app/gallery/media/<id>       a picture (as the social part's /app/media/)

A server runs it when its web apps include "gallery" (coulomb-serve --web-apps, or [web]
apps in its config): each account's app then has the gallery part, so its site has gallery/
pages too; without it, neither the tab nor the pages exist. See hosted.py for the shell."""

from __future__ import annotations

import base64
import re
import urllib.parse
from typing import TYPE_CHECKING

from coulomb.ids import parse_object
from microblog.look import FOCUS
from microblog.render import HEART
from microblog.schema import REACTION_MAX
from microblog.text import render_text

from .webpage import (
    Part,
    _e,
    _iid,
    _text,
    button,
    csrf,
    nav_link,
    pics_alts,
    pics_button,
    pics_list,
    site_media,
    stamp,
)

if TYPE_CHECKING:
    from .hosted import Account, Session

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
.g-photo figure{margin:.75rem 0}.g-photo img{display:block;max-width:100%;max-height:80vh;height:auto;margin:0 auto;
border-radius:.3rem}
.g-react{display:flex;gap:.4rem;flex-wrap:wrap;align-items:center;margin:.4rem 0}.g-react button.on{font-weight:600}
.g-comment{margin:.6rem 0}.g-comment .g-replies{margin-left:1.5rem}.g-comment .who{font-weight:600}
""" + "".join(f".g-tile img.g-focus-{f}{{object-position:{_POS[f[0]]} {_POS[f[2]]}}}" for f in FOCUS)



def _src(oid: str) -> str:
    """A picture's address: its site's, when sites are served from their own, else ours."""
    at = site_media.get()
    return (at(oid) if at is not None else None) or "/app/gallery/media/" + urllib.parse.quote(oid)


def _img(im: dict, lazy: bool = True) -> str:
    size = f" width={int(im['w'])} height={int(im['h'])}" if im.get("w") and im.get("h") else ""
    cls = f"g-fit-{im.get('fit', 'square').replace(':', 'x')} g-focus-{im.get('focus', 'c-c')}"
    return (f"<img class='{_e(cls)}' src='{_e(_src(im['id']))}' alt='{_e(im['alt'])}'"
            f"{size}{' loading=lazy' if lazy else ''}>")


class Gallery(Part):
    name = "gallery"
    home = "/app/gallery"

    def nav(self, acct, sess) -> list[str]:
        return [nav_link("/app/gallery", "Gallery", "image")]

    def page(self, parts, arg, acct, sess, query):
        if parts[0] != "gallery":
            return None
        page = self.web._page
        sub, _, rest = arg.partition("/")
        if sub == "media" and rest:
            return acct.run(self._media, acct, rest)
        if not acct.run(lambda: acct.p.gallery_on()):
            return page(sess, "Gallery", "<p class=muted>The gallery isn't turned on for this account.</p>")
        if sub == "":
            return page(sess, "Gallery", acct.run(self._grid, acct, sess, query, None))
        if sub == "p" and rest:
            return page(sess, "Picture", acct.run(self._photo, acct, sess, rest, query))
        if sub == "people" and rest:
            return page(sess, "Gallery", acct.run(self._grid, acct, sess, query, rest))
        return None

    def actions(self, acct, sess, form, files):
        p = lambda: acct.p
        return {
            "gallery/post": (lambda: self._post(acct, form, files), "Posted."),
            "gallery/comment": (lambda: p().photo_comment(form["on"], _text(form, "text"),
                                                          form.get("reply_to") or None), None),
            "gallery/react": (lambda: self._react(acct, form), None),
            "gallery/delete": (lambda: self._delete(acct, form), "Deleted."),
        }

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
        alts = pics_alts(form, len(images))
        return {"go": "/app/gallery/p/" + acct.p.photo_post(
            _text(form, "text"), [{"data": base64.b64encode(d).decode(), "alt": a}
                                  for (_, _, d), a in zip(images, alts, strict=True)]), "flash": "Posted."}

    def _react(self, acct: Account, form: dict):
        key = " ".join((form.get("custom") or form.get("key") or "").split())[:REACTION_MAX]
        acct.p.photo_react(form["id"], key or HEART, form.get("on") == "1")

    def _delete(self, acct: Account, form: dict):
        acct.p.photo_delete(form["id"])
        if form.get("photo") == "1":  # (the picture post itself: its page is gone)
            return {"go": "/app/gallery", "flash": "Deleted."}
        return None

    # --- pages (each runs on the account's thread) ------------------------------------------

    def _media(self, acct: Account, oid: str):
        from coulomb.media import sniff

        try:
            parsed = parse_object(oid)
        except ValueError:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        if acct.p.hidden is not None and acct.p.hidden(parsed):
            return 451, {"Content-Type": "text/plain"}, b"not available on this server"
        data = acct.p.blob(oid, fetch=True)
        if data is None:
            return 404, {"Content-Type": "text/plain"}, b"not here"
        raw = base64.b64decode(data)
        return 200, {"Content-Type": sniff(raw) or "application/octet-stream",
                     "Cache-Control": "private, max-age=31536000, immutable",
                     "X-Content-Type-Options": "nosniff"}, raw

    def _compose(self, sess: Session) -> str:
        return (f"<form method=post action=/app/gallery/post enctype=multipart/form-data class=compose id=compose>"
                f"{csrf(sess)}<input type=hidden name=back value=/app/gallery>"
                f"<textarea name=text rows=2 maxlength=2200 placeholder='Add a caption'></textarea>"
                f"{pics_list()}<div class=compose-bar>{pics_button()}<button>Post</button></div></form>")

    def _grid(self, acct: Account, sess: Session, query: dict, owner: str | None) -> str:
        before = query.get("before", "")
        if before and not re.fullmatch(r"[0-9a-f]+", before):
            before = ""
        try:
            v = acct.p.photos(before or None, owner)
        except ValueError:
            return "<p class=err>That isn't an identity.</p>"
        tiles = []
        for x in v["items"]:
            c = x["cover"]
            if c is None:
                continue
            n = f"<span class=g-n>{x['count']}</span>" if x["count"] > 1 else ""
            who = "" if owner else f"<span class=g-who>{_e(x['name'])}</span>"
            tiles.append(f"<a class='g-tile g-span-{_e(x['span'])}' href='/app/gallery/p/{_e(x['id'])}' "
                         f"title='{_e(x['caption'][:200])}'>{_img(c)}{n}{who}</a>")
        here = "/app/gallery" + (f"/people/{urllib.parse.quote(owner)}" if owner else "")
        pager = (f"<nav class=pager><span></span><span><a href='{here}?before={v['older']}'>older →</a></span></nav>"
                 if v["older"] else "")
        grid = f"<div class=g-grid>{''.join(tiles)}</div>" if tiles else \
            "<p class=muted>No pictures yet" + ("" if owner else ": post one, or follow people (People)") + ".</p>"
        if before:
            return grid + pager
        head = ""
        if owner:
            name = acct.p.app.name(_iid(owner))
            head = (f"<h2>{_e(name)}</h2><p><a href='/app/people/{urllib.parse.quote(owner)}'>Their posts</a></p>"
                    if self.web.has("social") else f"<h2>{_e(name)}</h2>")
        else:
            head = self._compose(sess)
        return head + grid + pager

    def _reactions(self, sess: Session, eid: str, rs: list[dict], back: str) -> str:
        heart = next((r for r in rs if r["key"] == HEART), None)
        out = [button(sess, "gallery/react", f"{HEART} {heart['n'] if heart else ''}".strip(), back,
                      cls="on" if heart and heart["mine"] else "quiet", id=eid, key=HEART,
                      on="0" if heart and heart["mine"] else "1")]
        for r in rs:
            if r["key"] != HEART:
                out.append(button(sess, "gallery/react", f"{_e(r['key'])} {r['n']}", back,
                                  cls="on" if r["mine"] else "quiet", id=eid, key=r["key"],
                                  on="0" if r["mine"] else "1"))
        out.append(f"<form method=post action=/app/gallery/react class=inline>{csrf(sess)}"
                   f"<input type=hidden name=id value='{_e(eid)}'><input type=hidden name=on value=1>"
                   f"<input type=hidden name=back value='{_e(back)}'>"
                   f"<input name=custom maxlength={REACTION_MAX} size=4 placeholder='☺+' aria-label='React with'>"
                   "</form>")
        return f"<div class=g-react>{''.join(out)}</div>"

    def _comment_form(self, sess: Session, on: str, back: str, reply_to: str = "") -> str:
        hidden = f"<input type=hidden name=reply_to value='{_e(reply_to)}'>" if reply_to else ""
        return (f"<form method=post action=/app/gallery/comment class=compose>{csrf(sess)}"
                f"<input type=hidden name=on value='{_e(on)}'><input type=hidden name=back value='{_e(back)}'>{hidden}"
                f"<textarea name=text rows=2 maxlength=2000 required placeholder="
                f"'{'Write an answer' if reply_to else 'Add a comment'}'></textarea>"
                f"<div class=compose-bar><button>{'Answer' if reply_to else 'Comment'}</button></div></form>")

    def _photo(self, acct: Account, sess: Session, eid: str, query: dict) -> str:
        try:
            v = acct.p.photo(eid)
        except ValueError:
            v = None
        if v is None:
            return "<p class=muted>This picture post isn't here (it may be gone, or from someone you don't follow).</p>"
        here = "/app/gallery/p/" + urllib.parse.quote(eid)
        who = (f"<a href='/app/gallery/people/{urllib.parse.quote(v['owner'])}'>{_e(v['name'])}</a> "
               f"<span class=muted>{stamp(v['created'])}</span>")
        figs = "".join(f"<figure>{_img(im, lazy=i > 0)}</figure>" for i, im in enumerate(v["images"]))
        cap = f"<div class=caption>{render_text(v['caption'])}</div>" if v["caption"].strip() else ""
        tools = button(sess, "gallery/delete", "Delete", here, "danger", id=eid, photo="1",
                       confirm="Delete this picture post?") if v["mine"] else ""
        reply = query.get("reply", "")

        def comment(c: dict, top: bool) -> str:
            cid = c["id"]
            acts = []
            if top:
                acts.append(f"<a href='{_e(here)}?reply={_e(cid)}#c-{_e(cid[-12:])}'>Answer</a>")
            if c["mine"]:
                acts.append(button(sess, "gallery/delete", "Delete", here, "quiet", id=cid,
                                   confirm="Delete this comment?"))
            subs = "".join(comment(r, False) for r in c["replies"])
            form = self._comment_form(sess, eid, here, cid) if top and reply == cid else ""
            return (f"<div class=g-comment id='c-{_e(cid[-12:])}'><span class=who>"
                    f"<a href='/app/gallery/people/{urllib.parse.quote(c['owner'])}'>{_e(c['name'])}</a></span> "
                    f"<span class=muted>{stamp(c['created'])}</span>{render_text(c['text'])}"
                    f"{self._reactions(sess, cid, c['reactions'], here)}"
                    f"<div class=muted>{' '.join(acts)}</div>"
                    + (f"<div class=g-replies>{subs}{form}</div>" if subs or form else "") + "</div>")

        thread = "".join(comment(c, True) for c in v["thread"])
        return (f"<article class=g-photo><p>{who} {tools}</p>{figs}{cap}"
                f"{self._reactions(sess, eid, v['reactions'], here)}</article>"
                f"<section class=replies-section><h2 class=replies-head>Comments</h2>{thread}"
                f"{self._comment_form(sess, eid, here)}</section>")


__all__ = ["CSS", "Gallery"]
