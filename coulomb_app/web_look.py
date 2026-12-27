"""How a post looks, as its author picks it (microblog.look): the controls a compose form
and an Edit page carry, for the feed's posts and the gallery's, and reading them back.

A compose form's post-wide choices fold under "Look"; each image chosen gets its own
(app.js copies the form's `template.pic-look` into each image's row, numbered as its alt
text is). Every choice starts at "As usual": the post then says nothing, and the site's
defaults (Settings), or the projection's guess, decide."""

from __future__ import annotations

from microblog.look import COLLAPSE, FITS, FOCUS, ROLES, WEIGHTS

from .webpage import _e

FIT_NAMES = {"original": "Whole picture", "square": "Square", "4:5": "4:5", "16:9": "16:9"}
FOCUS_NAMES = {f"{x}-{y}": f"{yn} {xn}".replace("middle middle", "middle")
               for x, xn in (("l", "left"), ("c", "middle"), ("r", "right"))
               for y, yn in (("t", "top"), ("c", "middle"), ("b", "bottom"))}
ROLE_NAMES = {"cover": "Cover", "gallery": "In the post", "inline": "Not in the grid"}
FEED_ROLES = ("cover", "gallery")  # (the feed shows every picture: "inline" means nothing there)
FEED_ROLE_NAMES = {"cover": "Cover", "gallery": "With the others"}
WEIGHT_NAMES = {"glance": "Short", "note": "Note", "article": "Long read"}
COLLAPSE_NAMES = {"auto": "If it's an article", "always": "Always", "never": "Never"}
SPAN_NAMES = {"1x1": "Square", "2x1": "Wide", "1x2": "Tall", "2x2": "Large"}
STACK_NAMES = {"1": "One tile", "0": "A tile each"}


def pick(name: str, opts, names: dict, now: str = "", usual: str = "As usual") -> str:
    """A select of `opts` (shown by `names`), `now` chosen; its empty choice: say nothing."""
    return (f"<select name={name}><option value=''>{_e(usual)}</option>"
            + "".join(f"<option value='{_e(o)}'{' selected' if o == now else ''}>{_e(names.get(o, o))}</option>"
                      for o in opts) + "</select>")


def _choice(form: dict, name: str, ok, what: str) -> str | None:
    x = form.get(name, "")
    if not x:
        return None
    if x not in ok:
        raise ValueError(f"not a {what}")
    return x


# --- each image -------------------------------------------------------------------------------

def image_fields(suffix: str = "", own: dict | None = None, feed: bool = False) -> str:
    """One image's choices (fit, focus, role), named fit<suffix>...; `own`: as written."""
    own = own or {}
    roles, rnames = (FEED_ROLES, FEED_ROLE_NAMES) if feed else (ROLES, ROLE_NAMES)
    return (f"<label>Fit {pick('fit' + suffix, FITS, FIT_NAMES, own.get('fit', ''))}</label>"
            f"<label>Focus {pick('focus' + suffix, FOCUS, FOCUS_NAMES, own.get('focus', ''))}</label>"
            f"<label>Shown as {pick('role' + suffix, roles, rnames, own.get('role', ''))}</label>")


def image_template(feed: bool = False, place: bool = False) -> str:
    """For a compose form: what app.js puts in each chosen image's row (it numbers the names);
    `place`: a button that puts the image in the text where the cursor is (an article's)."""
    button = "<button type=button class=quiet data-place>Place in text</button>" if place else ""
    return f"<template class=pic-look>{image_fields(feed=feed)}{button}</template>"


def image_looks(form: dict, n: int, feed: bool = False) -> list[dict]:
    """The n images' choices, as the form sent them (fit0, focus0, role0, ...)."""
    roles = FEED_ROLES if feed else ROLES
    out = []
    for i in range(n):
        lk = {}
        for key, ok in (("fit", FITS), ("focus", FOCUS), ("role", roles)):
            x = _choice(form, f"{key}{i}", ok, f"picture's {key}")
            if x:
                lk[key] = x
        out.append(lk)
    return out


def edit_images(images: list, own: list, img, feed: bool = False, place: bool = False) -> str:
    """An Edit page's images, each with its choices (`img(i, image)`: its thumbnail); `place`:
    each can be dragged into the text (an article's)."""
    def drag(i, im):
        return f" data-embed={i} data-alt='{_e(im.get('alt') or '')}'" if place else ""
    return "".join(f"<fieldset class=pic-look{drag(i, im)}><legend>Picture {i + 1}</legend>{img(i, im)}"
                   f"<div class=look-fields>{image_fields(str(i), own[i] if i < len(own) else {}, feed)}</div></fieldset>"
                   for i, im in enumerate(images))


# --- the whole post ---------------------------------------------------------------------------

def _shown(fields: str, folded: bool, open_: bool) -> str:
    fields = f"<div class=look-fields>{fields}</div>"
    return f"<details class=look{' open' if open_ else ''}><summary>Look</summary>{fields}</details>" if folded else fields


def feed_fields(hints: dict | None = None, folded: bool = True, kind: bool = True) -> str:
    """A feed post's choices: its weight (`kind`: not an article's, which is one), featured,
    collapsed in feeds."""
    h = hints or {}
    fields = ((f"<label>Kind {pick('weight', WEIGHTS, WEIGHT_NAMES, h.get('weight', ''))}</label>" if kind else "")
              + f"<label>Collapsed in feeds {pick('collapse', COLLAPSE, COLLAPSE_NAMES, h.get('microblog.collapse', ''))}"
              "</label>"
              f"<label class=check><input type=checkbox name=feature value=1{' checked' if h.get('feature') else ''}>"
              " Featured</label>")
    return _shown(fields, folded, any(k in h for k in ("weight", "microblog.collapse", "feature")))


def feed_hints(form: dict, old: dict | None = None) -> dict:
    """A feed post's hints from the form (`old`: those it had, its other keys kept)."""
    h = {k: v for k, v in (old or {}).items() if k not in ("weight", "microblog.collapse", "feature")}
    if x := _choice(form, "weight", WEIGHTS, "kind of post"):
        h["weight"] = x
    if x := _choice(form, "collapse", COLLAPSE, "way to collapse"):
        h["microblog.collapse"] = x
    if form.get("feature") == "1":
        h["feature"] = True
    return h


def gallery_fields(hints: dict | None = None, folded: bool = True) -> str:
    """A picture post's choices: its tile, one tile or one each, featured."""
    from gallery.part import SPANS

    h = hints or {}
    stack = "" if "gallery.stack" not in h else "1" if h["gallery.stack"] else "0"
    fields = (f"<label>Tile {pick('span', SPANS, SPAN_NAMES, h.get('gallery.span', ''))}</label>"
              f"<label>Several pictures {pick('stack', ('1', '0'), STACK_NAMES, stack)}</label>"
              f"<label class=check><input type=checkbox name=feature value=1{' checked' if h.get('feature') else ''}>"
              " Featured</label>")
    return _shown(fields, folded, any(k in h for k in ("gallery.span", "gallery.stack", "feature")))


def gallery_hints(form: dict, old: dict | None = None) -> dict:
    from gallery.part import SPANS

    h = {k: v for k, v in (old or {}).items() if k not in ("gallery.span", "gallery.stack", "feature")}
    if x := _choice(form, "span", SPANS, "tile's shape"):
        h["gallery.span"] = x
    if x := _choice(form, "stack", ("1", "0"), "choice"):
        h["gallery.stack"] = x == "1"
    if form.get("feature") == "1":
        h["feature"] = True
    return h


FEATURE_NAMES = {"headings": "Headings", "images": "Pictures placed in the text", "footnotes": "Footnotes",
                 "math": "Math"}


def features_fields(off) -> str:
    """The render features, each on or off (checked: drawn)."""
    from microblog.text import FEATURES

    return "".join(f"<label class=check><input type=checkbox name=feature_{f} value=1"
                   f"{'' if f in off else ' checked'}> {FEATURE_NAMES[f]}</label>" for f in FEATURES)


def features_off(form: dict) -> list[str]:
    from microblog.text import FEATURES

    return [f for f in FEATURES if form.get(f"feature_{f}") != "1"]


CSS = (
    "details.look{margin:.3rem 0}details.look summary{cursor:pointer;color:var(--muted);font-size:.85rem}"
    ".look-fields{display:flex;flex-wrap:wrap;gap:.3rem .8rem;"
    "align-items:center;margin:.3rem 0}"
    ".look-fields label{display:flex;gap:.3rem;align-items:center;"
    "font-size:.85rem;margin:0}"
    "form.look-settings fieldset{border:1px solid var(--line);border-radius:.3rem;margin:.6rem 0}"
    "form.look-settings input[type=number]{width:4.5rem}"
    # (Home's order: what it is, and a menu of the rest)
    "details.order{position:relative;margin:.2rem 0 .4rem;display:flex;justify-content:flex-end}"
    "details.order>summary{display:inline-flex;align-items:center;gap:.35rem;list-style:none;cursor:pointer;"
    "color:var(--muted);font-size:.9rem;padding:.25rem .5rem;border-radius:.4rem;user-select:none}"
    "details.order>summary::-webkit-details-marker{display:none}details.order>summary::after{content:'▾'}"
    "details.order>summary:hover,details.order[open]>summary{color:var(--fg);background:var(--card)}"
    "details.order>summary .icon{width:1rem;height:1rem}"
    ".order-menu{position:absolute;right:0;top:100%;z-index:5;display:flex;flex-direction:column;min-width:11rem;"
    "padding:.3rem;background:var(--bg);border:1px solid var(--line);border-radius:.5rem;"
    "box-shadow:0 4px 16px rgb(0 0 0/.18)}.order-menu form{margin:0;display:block}"
    ".order-menu button,.order-menu a{display:block;width:100%;box-sizing:border-box;text-align:left;margin:0;"
    "padding:.45rem .6rem;border:0;border-radius:.3rem;background:none;color:var(--fg);font:inherit;font-size:.95rem}"
    ".order-menu button:hover,.order-menu a:hover{background:var(--card);text-decoration:none}"
    ".order-menu .on{font-weight:600;color:var(--accent)}"
    "form.look-settings legend{font-size:.85rem;color:var(--muted)}"
    ".look-fields select{width:auto;margin:0}.look-fields label.check input{width:auto;display:inline;margin:0}"
    ".compose input.title{font-size:1.15rem;font-weight:600;margin-bottom:.4rem}"
    ".compose-bar a.write{font-size:.9rem;align-self:center;margin-left:.6rem}"
    ".bar a.button{padding:.35rem .9rem;border-radius:.4rem;background:var(--accent);color:#fff}"
    ".bar a.button:hover{text-decoration:none;opacity:.9}"
    ".look-fields button[data-place]{font-size:.85rem}"
    "fieldset.pic-look{border:1px solid var(--line);border-radius:.3rem;margin:.6rem 0}"
    "fieldset.pic-look img{max-width:8rem;max-height:8rem;width:auto;height:auto;object-fit:contain;display:block}"
)


def set_reader(p, key: str, value):
    """One reader preference (`key`: a hint, C.H.2's layer 1) set, or cleared with None; the others kept."""
    h = {k: v for k, v in p.reader_look().items() if k != key}
    if value is not None:
        h[key] = value
    p.set_reader_look(h or None)
