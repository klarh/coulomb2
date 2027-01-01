"""What the web front end's parts share: HTML bits, forms and small
formatting helpers (see hosted.py for the shell, web_social.py and
web_chat.py for the parts)."""

from __future__ import annotations

import contextvars
import functools
import html
import re
import time
import urllib.parse
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, Protocol

from microblog.text import identicon


class Fragment(str):
    """Pieces of a page, not a page (the answer to an X-Part request)."""


# --- what a part may ask of its shell ----------------------------------------------------------
# Two shells carry the parts: the server's (hosted.Web, Account, Session) and the browser
# device's (page_shell: messages and circles drawn in the page). A part uses only these;
# `missing` says what a shell lacks (the tests check both).

class ShellHost(Protocol):
    mod: Any  # (moderation: what this server withholds; None: nothing)

    def sites(self) -> list: ...
    def site_url(self, name: str) -> str: ...


class ShellWeb(Protocol):
    public: str
    host: ShellHost
    accounts: dict
    fetcher: Any

    def local_names(self) -> dict[str, str]: ...
    def has(self, part: str) -> bool: ...
    def _page(self, sess, title: str, body: str, refresh: int | None = None, wide: bool = False): ...
    def _fragment(self, sess, body: str, extra: dict | None = None): ...


class ShellAccount(Protocol):
    p: Any  # (the Profile)
    name: str
    identity: str
    unread: int
    unseen: int
    dots: dict
    received: float
    sync_error: str | None
    synced: float
    recent: list
    last_group: Any
    chat_mark: Any
    client: Any
    pool: Any

    def changed(self, what: str): ...
    def run(self, fn, *args, **kw): ...


class ShellSession(Protocol):
    csrf: str | None
    flash: tuple[str, str] | None
    name: str


def missing(obj, proto) -> list[str]:
    """What of `proto` (a shell Protocol above) `obj` lacks."""
    names = set(getattr(proto, "__annotations__", {})) | {
        n for n, v in vars(proto).items() if callable(v) and not n.startswith("__")}
    return sorted(n for n in names if not hasattr(obj, n))


def acted(got, msg: str | None, form: dict, sess) -> str:
    """After an action: what to say (`sess.flash`) and where to go. `got` is
    what the action returned: a flash, or {"go": one of our pages, "flash"}."""
    go = _back(form)
    if isinstance(got, dict):
        go, got = _back({"back": got.get("go")}), got.get("flash")
    text = got if isinstance(got, str) else msg
    if text:
        sess.flash = ("ok", text)
    return go


_SVG = ("<svg class=icon viewBox='0 0 24 24' fill=none stroke=currentColor stroke-width=2 stroke-linecap=round "
        "stroke-linejoin=round aria-hidden=true>{}</svg>")
ICON = {  # (drawn, not emoji: the same everywhere)
    "pub": _SVG.format("<circle cx=12 cy=12 r=9 /><path d='M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18'/>"),
    "add": _SVG.format("<path d='M12 5v14M5 12h14'/>"),
    "sort": _SVG.format("<path d='M4 6h16M4 12h11M4 18h6'/>"),
    "gear": _SVG.format("<path d='M19.3 9.8L21.8 10L21.8 14L19.3 14.2L18.7 15.5L20.3 17.5L17.5 20.3L15.5 18.7L14.2 19.3"
                        "L14 21.8L10 21.8L9.8 19.3L8.5 18.7L6.5 20.3L3.7 17.5L5.3 15.5L4.7 14.2L2.2 14L2.2 10L4.7 9.8"
                        "L5.3 8.5L3.7 6.5L6.5 3.7L8.5 5.3L9.8 4.7L10 2.2L14 2.2L14.2 4.7L15.5 5.3L17.5 3.7L20.3 6.5"
                        "L18.7 8.5Z'/><circle cx=12 cy=12 r=3 />"),  # (a cog: 8 teeth)
    "image": _SVG.format("<rect x=3 y=4 width=18 height=16 rx=2 /><circle cx=8.5 cy=9.5 r=1.5 />"
                         "<path d='M21 16l-5-5-9 9'/>"),
    # (the menu's)
    "home": _SVG.format("<path d='M3 11l9-7 9 7'/><path d='M5.5 9.5V20h4.5v-5.5h4V20h4.5V9.5'/>"),
    "bell": _SVG.format("<path d='M6 16v-5a6 6 0 0 1 12 0v5l1.5 2h-15z'/><path d='M10 21h4'/>"),
    "chat": _SVG.format("<path d='M4 5h16v11H10l-6 4z'/>"),
    "people": _SVG.format("<circle cx=9 cy=8 r=3.5 /><path d='M2.5 20a6.5 6.5 0 0 1 13 0'/>"
                          "<path d='M15.5 4.6a3.5 3.5 0 0 1 0 6.8M17.5 13.8a6.5 6.5 0 0 1 4 6.2'/>"),
    "circles": _SVG.format("<circle cx=9 cy=12 r=6 /><circle cx=15 cy=12 r=6 />"),
    "flag": _SVG.format("<path d='M5 21V4h12l-2.5 4 2.5 4H5'/>"),
    "shield": _SVG.format("<path d='M12 3l8 3v6c0 4.5-3.4 8-8 9-4.6-1-8-4.5-8-9V6z'/>"),
    "feed": _SVG.format("<path d='M4 6h16M4 12h16M4 18h10'/>"),
    "article": _SVG.format("<path d='M6 3h9l4 4v14H6z'/><path d='M14 3v5h5M9 12h7M9 16h7'/>"),
    "copy": _SVG.format("<rect x=9 y=9 width=11 height=11 rx=2 /><path d='M5 15V6a2 2 0 0 1 2-2h8'/>"),
    "link": _SVG.format("<path d='M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1 1'/>"
                        "<path d='M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1-1'/>"),
}
ICON["everyone"] = ICON["pub"]
ICON["more"] = _SVG.format("<circle cx=5 cy=12 r=1.6 fill=currentColor /><circle cx=12 cy=12 r=1.6 "
                           "fill=currentColor /><circle cx=19 cy=12 r=1.6 fill=currentColor />")


def copyable(text: str, tag: str = "code", href: str | None = None) -> str:
    """Something to pass on (a link, a code, an ID), with a button that copies it (app.js).
    `tag`: code, pre or textarea (a block: the button after it); `href`: shown as a link."""
    inner = (f"<a href='{_e(href)}'>{_e(text)}</a>" if href is not None else
             f"<textarea readonly rows=4>{_e(text)}</textarea>" if tag == "textarea" else
             f"<{tag}{' class=key' if tag == 'pre' else ''}>{_e(text)}</{tag}>")
    box = "div" if tag in ("pre", "textarea") else "span"
    return (f"<{box} class=copyable>{inner}<button type=button class=copy data-copy title=Copy "
            f"aria-label=Copy>{ICON['copy']}</button></{box}>")


def nav_link(href: str, label: str, icon: str, n: int = 0, key: str | None = None) -> str:
    """A link in the menu: its icon and its name (on a narrow screen, the icon alone), and how many
    there are that are new. `key` (its icon's name unless given): how this browser's arrangement of
    the menu names it (app.js)."""
    dot = f" <b class=dot>{n}</b>" if n else ""
    return f"<a href={href} title='{label}' data-key={key or icon}>{ICON[icon]}<span>{label}</span>{dot}</a>"
PICS_ACCEPT = "image/png,image/jpeg,image/gif,image/webp"


def pics_list() -> str:
    """Where a compose form's chosen images show, each with its alt text (app.js fills it)."""
    return "<div class=pic-list></div>"


def pics_button(label: bool = True, most: int | None = None) -> str:
    """A compose form's button for adding images (its file field, out of sight, holds them);
    `most`: how many it takes (app.js: else a post's)."""
    return (f"<label class=add-pics title='Add images'>{ICON['image']}"
            + ("<span>Images</span>" if label else "<span class=sr>Add images</span>")
            + f"<input type=file name=images multiple accept='{PICS_ACCEPT}'"
            + (f" data-max={int(most)}" if most else "") + "></label>")


def link_button(on: bool = False) -> str:
    """A compose form's Link: makes the post one about a page elsewhere (design C.LK). Ticked,
    it shows `link_fields` (CSS), so it works without scripts."""
    return (f"<label class='add-pics add-link' title='About a link'>{ICON['link']}<span>Link</span>"
            f"<input type=checkbox name=link_on value=1{' checked' if on else ''}></label>")


def link_fields(url: str = "", as_: str = "quote") -> str:
    """The page a link post is about, and whether it quotes it (shared with my followers: the
    other site may list it as a mention) or replies to it (a comment on it there): `as_`."""
    v = f" value='{_e(url)}'" if url else ""
    q, r = (" checked", "") if as_ != "reply" else ("", " checked")
    return ("<div class=link-fields><input type=url name=link maxlength=2000 placeholder='https://… (the page)' "
            f"aria-label='The page this post is about'{v}>"
            "<span class=link-as><label title='Share it with your followers'>"
            f"<input type=radio name=link_as value=quote{q}> Quote</label>"
            "<label title='A comment on that page: its site may show it under the page'>"
            f"<input type=radio name=link_as value=reply{r}> Reply</label></span></div>")


def webmention_box(on: bool) -> str:
    """A compose form's Webmention: whether the pages the post links to are told of it, ticked as
    the settings say. app.js shows it only once a page the draft links to takes them, naming it
    (POST /app/webmention-pages; shown, plain, without scripts or when that isn't known)."""
    return ("<label class='check wm' data-wm title='Tell the pages it links to'><input type=hidden name=wm_asked "
            f"value=1><input type=checkbox name=wm value=1{' checked' if on else ''}> <span class=wm-to>Webmention</span></label>")


def webmentions_chosen(form: dict) -> bool | None:
    """What a compose form chose for its post's webmentions (None: it didn't ask)."""
    return form.get("wm") == "1" if form.get("wm_asked") == "1" else None


def preview_button(post: bool = False) -> str:
    """A compose form's Preview: the draft drawn as it will be (app.js shows it, and asks
    /app/preview; `post`: its #tags and @mentions linked, as a post's are)."""
    return f"<button type=button class=quiet data-preview{'=post' if post else ''} hidden>Preview</button>"


def person_tabs(ident: str, here: str, social: bool, gallery: bool, articles: bool, base: str | None = None) -> str:
    """Someone's sections, as their site's header has them: Posts, Articles (when they have
    some), Pictures (the gallery's page of them), Tags; `here` marked. `base`: their page's
    address, if not /app/people/<id> (/@name)."""
    q = urllib.parse.quote(ident)
    base = base or "/app/people/" + q
    tabs = [("posts", "Posts", base)] if social else []
    if social and articles:
        tabs.append(("articles", "Articles", base + "/articles"))
    if gallery:
        tabs.append(("pictures", "Pictures", "/app/gallery/people/" + q))
    if social:
        tabs.append(("tags", "Tags", base + "/tags"))
    if len(tabs) < 2:
        return ""
    return "<nav class='views person-tabs' aria-label=Sections>" + "".join(
        f"<a href='{h}'{' class=on aria-current=page' if key == here else ''}>{label}</a>" for key, label, h in tabs) + "</nav>"


def pics_alts(form: dict, n: int) -> list[str]:
    """Each chosen image's alt text (alt0, alt1, ...; or one `alt` for them all)."""
    every = form.get("alt", "").strip()
    return [form.get(f"alt{i}", "").strip() or every for i in range(n)]

# Settings (`/app/settings/<tab>`): the core's tabs; a part adds its own (`Part.settings`)
SETTINGS = (("profile", "Profile"), ("sharing", "Discovery"), ("devices", "Devices"), ("sign-in", "Security"),
            ("labels", "Moderation"), ("archive", "Rename & move"), ("limits", "Usage limits"),
            ("app", "This device"))
# (fields that aren't a sign-in -- keys, codes, names, addresses -- say so to password managers too)
NOT_LOGIN = "autocomplete=off data-1p-ignore data-lpignore=true data-bwignore data-form-type=other"
_INPUT = re.compile(r"<(input|textarea)\b([^>]*)>", re.IGNORECASE)


SQUARE_ID = re.compile(r"c1o[a-z2-7]{20,}\.[a-z2-7]{20,}")  # (a square's id: its room's, as text)


def square_href(room: str, site: str) -> str:
    """Where a +name (coulomb.square_refs) leads in the app: the square, looked at from its owner's
    site if I'm not in it."""
    return f"/app/square/{urllib.parse.quote(room)}?at={urllib.parse.quote(site, safe='')}"


def settings_page(tabs, tab: str, body: str) -> str:
    """Settings' tabs ([(slug, label)]: the account's, SETTINGS, then each part's under Apps),
    `tab` shown, above `body` -- in cards, one from each top-level heading to the next."""
    own = {slug for slug, _ in SETTINGS}

    def links(group):
        return "".join(f"<a href=/app/settings/{slug}{' class=on' if slug == tab else ''}>{label}</a>"
                       for slug, label in group)

    rows = [(name, g) for name, g in (("Account", [t for t in tabs if t[0] in own]),
                                      ("Apps", [t for t in tabs if t[0] not in own])) if g]
    nav = "".join(f"<div class=tab-group><span>{name}</span>{links(g)}</div>" for name, g in rows)
    return f"<nav class='tabs settings'>{nav}</nav><div class=settings-body>{_cards(_not_logins(body))}</div>"


def _cards(body: str) -> str:
    """`body` cut into <section class=card-set>s at each <h2> not inside anything else."""
    cuts, depth = [0], 0
    for m in re.finditer(r"<(/?)(div|section|details|form|fieldset|table|ul|ol|dialog)\b|<h2\b", body, re.IGNORECASE):
        if m.group(0).lower().startswith("<h2"):
            if depth == 0 and m.start() > 0:
                cuts.append(m.start())
        else:
            depth += -1 if m.group(1) else 1
            depth = max(depth, 0)
    cuts.append(len(body))
    import itertools

    parts = [body[a:b] for a, b in itertools.pairwise(cuts) if body[a:b].strip()]
    return "".join(f"<section class=card-set>{x}</section>" for x in parts)


def _not_logins(body: str) -> str:
    """Every field one types in, but a password's own (autocomplete current-, new-password,
    username), told it's not a sign-in, so password managers leave it be."""
    def mark(m):
        tag, attrs = m.group(1), m.group(2)
        low = attrs.lower()
        if re.search(r"type=['\"]?(hidden|checkbox|radio|file|submit|button|range|color)\b", low) \
                or re.search(r"\breadonly\b", low) or re.search(r"autocomplete=['\"]?(current-password|new-password|username)", low):
            return m.group(0)
        attrs = re.sub(r"\s+autocomplete=(['\"][^'\"]*['\"]|\S+)", "", attrs)
        closing = "/" if attrs.rstrip().endswith("/") else ""
        attrs = attrs.rstrip().removesuffix("/") if closing else attrs
        return f"<{tag}{attrs} {NOT_LOGIN}{closing}>"
    return _INPUT.sub(mark, body)


def view_head(tabs, here: str, tools: str = "", label: str = "Views") -> str:
    """The row atop every view of a part (social, gallery, chat): its views as tabs, [(key,
    label, href, new)] (`here` marked; `new`: how many new there; none where the menu has them
    already, as the posts' views), then the page's tools
    (`search_tool`, an order menu, `new_tool`, `gear`), in that order, at its end. The same
    row, drawn the same, wherever a part shows its views."""
    links = "".join(f"<a href='{_e(h)}'{' class=on' if key == here else ''}>{text}"
                    + (f" <b class=dot>{n}</b>" if n else "") + "</a>" for key, text, h, n in tabs)
    return ("<div class=view-head>" + (f"<nav class=views aria-label='{_e(label)}'>{links}</nav>" if links else "")
            + (f"<div class=view-tools>{tools}</div>" if tools else "") + "</div>")


def search_tool(action: str, q: str, placeholder: str, hidden: dict | None = None) -> str:
    """A view's search box (Enter searches), as a site's header has one."""
    extra = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in (hidden or {}).items())
    return (f"<form method=get action='{_e(action)}' class=view-search role=search>{extra}"
            f"<input type=search name=q value='{_e(q)}' maxlength=200 placeholder='{_e(placeholder)}' "
            f"aria-label='{_e(placeholder)}'></form>")


def new_tool(href: str, label: str) -> str:
    """A view's one way to make something new there (a chat, an article)."""
    return f"<a class='button new' href='{_e(href)}'>{_e(label)}</a>"


def gear(tab: str) -> str:
    """A link from a page to its settings."""
    return f"<a class=gear href=/app/settings/{tab} title=Settings aria-label=Settings>{ICON['gear']}</a>"


class Part:
    """One projection of an identity on the web front end (social: posts and
    sites; chat: messages). The shell (hosted.Web) owns accounts, sign-in,
    devices, follows and the page around; a part owns its pages and
    actions, by the first segment of /app/<route>. Every method but `name`
    is optional."""

    name = ""
    home = "/app/"  # its front page
    routes: tuple[str, ...] = ()  # (the first segments of its pages' /app/<route>: installed from them, it's
                                  # this projection's app, pwa.APPS)

    def __init__(self, web):
        self.web = web

    def nav(self, acct, sess) -> list[str]:
        """Its links in the page's header (HTML)."""
        return []

    def page(self, parts: list[str], arg: str, acct, sess, query: dict):
        """A response to GET /app/<route>, or None: not this part's."""

    def settings(self, acct, sess) -> list[tuple[str, str, object]]:
        """Its tabs in Settings: [(slug, label, fn(acct, sess) -> HTML)] (on the account's thread)."""
        return []

    def actions(self, acct, sess, form: dict, files: list) -> dict:
        """{route: (do, flash)}: POST /app/<route> runs do() on the
        account's thread; flash (or what do() returns) is shown after."""
        return {}

    def acted(self, route: str, form: dict, acct):
        """After one of its actions (not on the account's thread)."""

    def synced(self, acct):
        """After the account's background sync (on the account's thread). A part with its
        own notifications counts them in `acct.dots[<its nav link>]` (the link's dot, kept up
        to date on open pages by GET /app/events)."""

    def alert(self, acct) -> dict | None:
        """What a push about its new things says ({"title", "body", "url"}: web_notify), when
        `acct.dots` has some of its; None: nothing new."""

    def watching(self, acct, query: dict):
        """A page of the account's is open and waiting for changes (GET
        /app/events?c=<what it shows>; on the request's thread, not the
        account's): a chance to fetch what's new sooner than the background."""

    def background(self, wait: bool = False):
        """Its own background work, at each round of the shell's."""

    def stop(self):
        pass


def csrf(sess) -> str:
    return f"<input type=hidden name=csrf value='{sess.csrf}'>"


def button(sess, action: str, label: str, back: str, cls: str = "quiet", tip: str = "", confirm: str = "",
           **fields) -> str:
    """A one-button form. `label` is HTML (escape what's not yours). `confirm`:
    asked first (app.js), for what can't be undone."""
    title = f" title='{_e(tip)}'" if tip else ""
    ask = f" data-confirm='{_e(confirm)}'" if confirm else ""
    hidden = "".join(f"<input type=hidden name={k} value='{_e(v)}'>" for k, v in fields.items())
    return (f"<form method=post action=/app/{action} class=inline{ask}>{csrf(sess)}{hidden}"
            f"<input type=hidden name=back value='{_e(back)}'><button class='{cls}'{title}>{label}</button></form>")


def more_menu(items: list[str]) -> str:
    """What's done less often to a post (edit, delete, report, hide, ban…): behind a ⋯, out of the
    way of a stray tap."""
    if not items:
        return ""
    return (f"<details class=more><summary title=More aria-label=More>{ICON['more']}</summary><div class=more-menu>"
            + "".join(items) + "</div></details>")


def _avatar(c: dict, identity: str, size: int) -> str:
    """Someone's picture if this server holds it, else their identicon."""
    from coulomb.ids import parse_identity

    if c.get("avatar"):
        return f"<img class=avatar src='{_e(media_src(c['avatar']))}' width={size} height={size} alt=''>"
    try:
        return identicon(parse_identity(identity), size)
    except ValueError:
        return ""


BIO_SHOWN = 200  # (characters of a bio a person's card shows)


def person_card(identity: str, href: str, name: str, handle: str = "", bio: str = "", avatar: str | None = None,
                acts: str = "", where: str = "") -> str:
    """Someone as a card (People): picture, name and @handle, the start of their bio,
    `where` they publish (plain text), and `acts` (HTML: buttons, links)."""
    names = (f"<a href='{_e(href)}'><b>{_e(name)}</b></a>" + (f" <span class=muted>@{_e(handle)}</span>" if handle else "")
             if name else f"<a href='{_e(href)}'><b>{_e('@' + handle if handle else short_text(identity))}</b></a>")
    bio = (bio or "").strip()
    if len(bio) > BIO_SHOWN:
        bio = bio[:BIO_SHOWN].rsplit(" ", 1)[0] + "…"
    return (f"<li class=person-card><a href='{_e(href)}' class=pic>{_avatar({'avatar': avatar}, identity, 48)}</a>"
            f"<div class=about><p class=names>{names}</p>"
            + (f"<p class=bio>{_e(bio)}</p>" if bio else "")
            + (f"<p class=muted>{_e(where)}</p>" if where else "")
            + (f"<div class=acts>{acts}</div>" if acts else "") + "</div></li>")


def petname_rows(sess, ident: str, pet: str | None, theirs: str | None, back: str) -> str:
    """A person's head's rows (in its `whereabouts`) for what I call them (`coulomb.petnames`):
    their own name when I call them otherwise, and the name to call them by."""
    rows = f"<dt>Their name</dt><dd>{_e(theirs)}</dd>" if pet and theirs else ""
    return rows + (f"<dt>You call them</dt><dd><form method=post action=/app/petname class=inline-form>{csrf(sess)}"
                   f"<input type=hidden name=back value='{_e(back)}'><input type=hidden name=identity value='{_e(ident)}'>"
                   f"<input name=name maxlength=64 value='{_e(pet or '')}' placeholder='{_e(theirs or '')}' "
                   "aria-label='You call them'><button class=quiet>Save</button></form></dd>")


def _pet(acct, ident: str) -> tuple[str | None, str | None]:
    """(what I call them, what they call themselves) for `petname_rows`."""
    got = acct.p.profile_of(ident)
    return got.get("petname"), got.get("name")


def short_text(identity: str) -> str:
    """`coulomb.mentions.short_id`, from an identity's text."""
    return identity[:3] + "…" + identity[5:11] if identity.startswith("c1i") else identity[:12] + "…"


def _who(name: str, identity: str, local: dict) -> str:
    """A name to show: theirs if we know it, else @their site here, else a short tag of
    their identity (`coulomb.mentions.short_name`)."""
    if name and name != identity[:12] + "…":  # (the app's stand-in for an unknown name)
        return name
    return "@" + local[identity] if local.get(identity) else short_text(identity)


_SAFE_BACK = re.compile(r"^/app/[A-Za-z0-9._~!$&'()*+,;=:@%/?#-]*$")


def _iid(identity: str) -> bytes:
    from coulomb.ids import parse_identity

    return parse_identity(identity)


def _unb32(code: str) -> bytes | None:
    from coulomb.ids import unb32

    try:
        return unb32(code)
    except ValueError:
        return None


def _back(form: dict) -> str:
    """Where a form returns to: only our own pages (no other site, no line
    breaks into the headers, no "..")."""
    b = form.get("back") or "/app/"
    path = b.split("?")[0].split("#")[0]
    ok = _SAFE_BACK.match(b) and "//" not in path and not any(
        seg in ("..", ".") for seg in urllib.parse.unquote(path).split("/"))
    return b if ok else "/app/"


def _same_origin(headers: dict, public: str) -> bool:
    """A form posted from our own pages: browsers name the page's origin
    (no header: not a browser -- curl, tests -- and so no one's cookies).
    Ours is the public address, or the Host asked for (a proxy may change it)."""
    origin = headers.get("origin")
    if origin is None:
        return headers.get("sec-fetch-site") in (None, "same-origin", "none")
    o, p = urllib.parse.urlsplit(origin), urllib.parse.urlsplit(public)
    return origin != "null" and ((o.scheme, o.netloc) == (p.scheme, p.netloc) or o.netloc == headers.get("host"))


def _text(form: dict, key: str) -> str:
    return form.get(key, "").replace("\r\n", "\n")


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def _body(text: str) -> str:
    return _e(text).replace("\n", "<br>")


def _n(k) -> str:
    return f" {k}" if k else ""


def _short(text: str, n: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1] + "…"


# --- times, in the reader's zone ----------------------------------------------------------------
#
# The page's script names the browser's zone in a cookie (TZ_COOKIE); the server
# groups by day and says "Today" in that zone, and every <time> carries the
# moment (datetime=, UTC) for the script to write in the reader's own format.

TZ_COOKIE = "coulomb_tz"
_TZ_NAME = re.compile(r"^[A-Za-z0-9_+\-]{1,32}(/[A-Za-z0-9_+\-]{1,32}){0,3}$")
reader_zone: contextvars.ContextVar[tzinfo] = contextvars.ContextVar("reader_zone", default=UTC)
# (the request's server: an image's address on its site, where the browser fetches it -- the bucket
# or the CDN in front -- or None: through /app/media/)
site_media: contextvars.ContextVar = contextvars.ContextVar("site_media", default=None)


def media_src(oid: str) -> str:
    """Where a page shows a public image from: its site's address when the sites are served
    from their own (a bucket, a CDN), else this server's /app/media/."""
    at = site_media.get()
    return (at(oid) if at is not None else None) or "/app/media/" + urllib.parse.quote(oid)


@functools.lru_cache(maxsize=128)
def zone(name: str | None) -> tzinfo:
    """The zone of that name (a browser's: "Europe/Paris"), or UTC."""
    if not name or not _TZ_NAME.match(name):
        return UTC
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 -- unknown, or no zone data here
        return UTC


def _cookie(headers: dict, name: str) -> str | None:
    for part in headers.get("cookie", "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return urllib.parse.unquote(v)
    return None


def _local(ms: int) -> datetime:
    return datetime.fromtimestamp((ms or 0) / 1000, UTC).astimezone(reader_zone.get())


FORMATS = {"full": "%Y-%m-%d %H:%M", "hm": "%H:%M", "date": "%Y-%m-%d", "ago": "%Y-%m-%d %H:%M"}


def withheld_note(reason: str, what: str = "Not shown on this server") -> str:
    """On the author's own post, message or room that this server doesn't carry (coulomb.moderation)."""
    return (f"<div class='meta withheld'>{_e(what)}{': ' + _e(reason) if reason else ''} · "
            "<a href=/app/notices>Details</a></div>")


def stamp(ms: int, f: str = "full") -> str:
    """A <time>: in the reader's zone, and rewritten in their format by the script."""
    d = _local(ms)
    return (f'<time datetime="{datetime.fromtimestamp((ms or 0) / 1000, UTC).isoformat()}" data-f={f}>'
            f"{d.strftime(FORMATS[f])}</time>")


def day_of(ms: int) -> str:
    return _local(ms).strftime("%Y-%m-%d")


def day_label(ms: int) -> str:
    """Today, Yesterday, or the day."""
    d, now = _local(ms).date(), datetime.now(reader_zone.get()).date()
    return "Today" if d == now else "Yesterday" if d == now - timedelta(days=1) else stamp(ms, "date")


def at_label(ms: int) -> str:
    """The time today, else the day."""
    return stamp(ms, "hm" if _local(ms).date() == datetime.now(reader_zone.get()).date() else "date")


def _when(ms) -> str:
    return stamp(ms or 0)


def _ago(t: float) -> str:
    if not t:
        return "fetching…"
    s = int(time.time() - t)
    return "updated just now" if s < 10 else f"updated {s}s ago" if s < 120 else f"updated {s // 60} min ago"


def _multipart(ctype: str, body: bytes) -> tuple[dict, list]:
    """(fields, [(field, filename, bytes)]) of a multipart/form-data body. The parts are
    found and sliced out (each file copied once); only their short headers are parsed."""
    from email import policy
    from email.message import Message
    from email.parser import BytesHeaderParser

    m = Message()
    m["Content-Type"] = ctype
    boundary = m.get_param("boundary")
    form, files = {}, []
    if m.get_content_type() != "multipart/form-data" or not isinstance(boundary, str) or not boundary:
        return form, files
    delim = b"\r\n--" + boundary.encode("latin-1")
    pos = -2 if body.startswith(delim[2:]) else body.find(delim)  # (the first needs no line break before it)
    parse = BytesHeaderParser(policy=policy.HTTP).parsebytes
    while pos != -1:
        start = pos + len(delim)
        if body[start:start + 2] == b"--":
            break  # (the closing boundary)
        end = body.find(delim, start)
        if end < 0:
            break
        head_end = body.find(b"\r\n\r\n", start, end)
        if head_end >= 0:
            part = parse(body[start:head_end].lstrip(b" \t").removeprefix(b"\r\n") + b"\r\n\r\n")
            name = part.get_param("name", header="content-disposition")
            if name:
                fname = part.get_filename()
                if fname is not None:
                    if end > head_end + 4:
                        files.append((name, fname, body[head_end + 4:end]))
                else:
                    form[name] = body[head_end + 4:end].decode("utf-8", "replace")
        pos = end
    return form, files
